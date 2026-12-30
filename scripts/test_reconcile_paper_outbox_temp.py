"""Deterministic offline tests for scripts/reconcile_paper_outbox_temp.py."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
import typing
import unittest
import urllib.parse
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from scripts import reconcile_paper_outbox_temp as cli
from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
from services.paper_fleet_reconciler.paper_fleet_reconciler import (
    OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
    _binding_state_filename,
    apply_paper_outbox_temp_reconciliation,
)
from services.trade_journey.correlation_envelope import (
    mint_trade_envelope,
    propagate_envelope,
)

# Exact #9517 hosted observation sizes & age.
HOSTED_TEMP_BYTES = 17_416_364
HOSTED_TARGET_BYTES = 17_405_853
HOSTED_DELTA_BYTES = HOSTED_TEMP_BYTES - HOSTED_TARGET_BYTES  # 10,511
HOSTED_AGE_SECONDS = 6_523_020
FIXED_NOW_EPOCH = 1_800_000_000.0
FIXED_NOW_NS = int(FIXED_NOW_EPOCH * 1_000_000_000)
STALE_MTIME_NS = FIXED_NOW_NS - HOSTED_AGE_SECONDS * 10**9
OP_AUTH = "operator-auth-2026-12-30T06:22:37Z"


def _make_event(
    *,
    note: str = "ev",
    now: str = "2026-10-15T00:00:00Z",
    prior: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Any], str, Dict[str, Any]]:
    if prior is None:
        env = mint_trade_envelope(
            {"tenant_id": "default", "environment": "paper"},
            producer="paper_runtime",
            now=now,
        )
        seq = 1
    else:
        parent_env = prior["payload"]["correlation_envelope"]
        env = propagate_envelope(
            parent_env,
            producer="paper_runtime",
            event_id=str(uuid.uuid4()),
            event_time=now,
        )
        seq = int(prior["sequence_no"]) + 1
    payload = {
        "event_id": env["event_id"],
        "aggregate_type": "trade_journey",
        "aggregate_id": env["journey_id"],
        "sequence_no": seq,
        "causal_parent_id": env["causation_event_id"],
        "correlation_envelope": env,
        "note": note,
    }
    checkpoint = {
        "sequence_no": seq,
        "event_id": env["event_id"],
        "correlation_envelope": env,
    }
    return (payload, env["journey_id"], checkpoint)


def _pad_state_to_exact_bytes(state: Dict[str, Any], desired_bytes: int, *, record_index: int = 0) -> bytes:
    """Adjust ``state['pending'][record_index]['payload']['note']`` so JSON is exact bytes."""
    candidate = deepcopy(state)
    candidate["pending"][record_index]["payload"]["note"] = ""
    base = json.dumps(candidate, sort_keys=True, allow_nan=False).encode("utf-8")
    pad_len = desired_bytes - len(base)
    if pad_len < 0:
        raise AssertionError(f"base size {len(base)} exceeds desired {desired_bytes}")
    candidate["pending"][record_index]["payload"]["note"] = "p" * pad_len
    raw = json.dumps(candidate, sort_keys=True, allow_nan=False).encode("utf-8")
    assert len(raw) == desired_bytes
    LifecycleTelemetryOutbox._validate_state(candidate)
    return raw


def _run_cli(argv: List[str]) -> tuple[int, Dict[str, Any]]:
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(argv)
    return (rc, json.loads(buf.getvalue()))


class _MockTelemetryServer:
    def __init__(self, events: Dict[str, Dict[str, Any]], *, status_override: Optional[int] = None) -> None:
        self.events = events
        self.status_override = status_override
        self.requested_paths: List[str] = []
        self.auth_headers: List[Optional[str]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                return

            def do_GET(self) -> None:  # noqa: N802
                parent.requested_paths.append(self.path)
                parent.auth_headers.append(self.headers.get("Authorization"))
                if parent.status_override is not None:
                    self.send_response(parent.status_override)
                    self.end_headers()
                    self.wfile.write(b'{"error":"unavailable"}')
                    return
                prefix = "/api/telemetry/events/"
                if self.path.startswith(prefix):
                    eid = urllib.parse.unquote(self.path[len(prefix):])
                    ev = parent.events.get(eid)
                    if ev is None:
                        body = json.dumps(
                            {
                                "error": {
                                    "code": "TELEMETRY_EVENT_NOT_FOUND",
                                    "message": f"No accepted telemetry event for {eid}",
                                }
                            }
                        ).encode("utf-8")
                        self.send_response(404)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    body = json.dumps(ev).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockTelemetryServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


class _MockRawJsonServer:
    def __init__(self, routes: Dict[str, bytes]) -> None:
        self.routes = routes
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                return

            def do_GET(self) -> None:  # noqa: N802
                body = parent.routes.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"not_found"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockRawJsonServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestReconcilePaperOutboxTempCLI(unittest.TestCase):
    def _write_json(self, path: Path, data: Any) -> Path:
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _build_binding_files(
        self,
        root: Path,
        bid: str,
        *,
        target_bytes: Optional[int] = None,
        temp_bytes: Optional[int] = None,
        mtime_ns: int = STALE_MTIME_NS,
    ) -> tuple[Path, Path, Dict[str, Any], Dict[str, Any]]:
        target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
        temp = root / f"{target.name}.deadbeef.tmp"

        ev1 = _make_event(note="shared-base")
        outbox = LifecycleTelemetryOutbox(target)
        outbox.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
        target_state = json.loads(target.read_text(encoding="utf-8"))
        if target_bytes is not None:
            raw_target = _pad_state_to_exact_bytes(target_state, target_bytes, record_index=0)
            target.write_bytes(raw_target)
            target_state = json.loads(raw_target.decode("utf-8"))

        ev2 = _make_event(note="temp-extra", prior=target_state["pending"][0])
        temp_state = deepcopy(target_state)
        temp_state["pending"].append(
            {
                "admission_no": temp_state["next_admission_no"],
                "journey_id": ev2[1],
                "event_id": ev2[0]["event_id"],
                "sequence_no": ev2[2]["sequence_no"],
                "payload": ev2[0],
            }
        )
        temp_state["next_admission_no"] += 1
        temp_state["chains"][ev2[1]] = ev2[2]
        if temp_bytes is not None:
            raw_temp = _pad_state_to_exact_bytes(temp_state, temp_bytes, record_index=1)
        else:
            raw_temp = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
        temp.write_bytes(raw_temp)
        os.utime(temp, ns=(mtime_ns, mtime_ns))
        return (temp, target, target_state, json.loads(raw_temp.decode("utf-8")))

    def test_exact_17mb_scale_unapplied_merge_dry_run_apply_and_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-9517-merge"
            temp, target, target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            self.assertEqual(target.stat().st_size, HOSTED_TARGET_BYTES)
            self.assertEqual(temp.stat().st_size, HOSTED_TEMP_BYTES)
            self.assertEqual(temp.stat().st_size - target.stat().st_size, HOSTED_DELTA_BYTES)

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            receipt_path = meta / "receipts" / "merge.receipt.json"

            orig_target_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            orig_temp_sha = hashlib.sha256(temp.read_bytes()).hexdigest()

            # 1. Dry-run default makes zero filesystem writes.
            rc, out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out["mode"], "dry_run")
            self.assertEqual(out["status"], "dry_run_eligible")
            res0 = out["results"][0]
            self.assertEqual(res0["action"], "merge_and_unlink")
            self.assertEqual(res0["age_seconds"], HOSTED_AGE_SECONDS)
            self.assertEqual(res0["event_summary"]["already_in_target_count"], 1)
            self.assertEqual(res0["event_summary"]["merged_count"], 1)
            self.assertTrue(temp.exists())
            self.assertFalse(receipt_path.exists())
            self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), orig_target_sha)
            self.assertEqual(hashlib.sha256(temp.read_bytes()).hexdigest(), orig_temp_sha)

            # 2. Explicit --apply merges unapplied event, archives receipt, unlinks temp.
            rc, out_apply = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(receipt_path),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out_apply["status"], "reconciled")
            self.assertFalse(temp.exists())
            self.assertTrue(receipt_path.exists())
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt["schema_version"], OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA)
            self.assertEqual(receipt["unlink_status"], "unlinked")
            self.assertEqual(receipt["temp_before"]["bytes"], HOSTED_TEMP_BYTES)
            self.assertEqual(receipt["target_before"]["bytes"], HOSTED_TARGET_BYTES)
            self.assertEqual(receipt["operator_authorization"], OP_AUTH)

            loaded = LifecycleTelemetryOutbox(target)
            expected_ids = [r["event_id"] for r in temp_state["pending"]]
            self.assertEqual([r["event_id"] for r in loaded.pending()], expected_ids)
            self.assertEqual(len(loaded.pending()), 2)

            # 3. Idempotent rerun reports already_reconciled.
            rc, out_rerun = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(receipt_path),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out_rerun["results"][0]["status"], "already_reconciled")
            self.assertFalse(temp.exists())

    def test_exact_17mb_already_applied_via_http_telemetry_and_file_proof(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-9517-applied"
            temp, target, target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            # Advance target's chain checkpoint cleanly with all events acknowledged
            # (valid LifecycleTelemetryOutbox state: pending=[], chains[jid]=ev2).
            target_acked = deepcopy(temp_state)
            ev1_rec, ev2_rec = target_acked["pending"][0], target_acked["pending"][1]
            target_acked["pending"] = []
            target.write_text(json.dumps(target_acked, sort_keys=True), encoding="utf-8")
            orig_target_bytes = target.read_bytes()

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # Without telemetry proof, historical seq <= target_chain.seq MUST block.
            rc, blocked_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertIn("requires_telemetry_event_id_proof", blocked_out["results"][0]["blocking_reasons"])

            # Via local HTTP mock telemetry server -> exact event-ID already applied -> unlink only.
            receipt_http = meta / "receipt-http.json"
            with _MockTelemetryServer(
                {ev1_rec["event_id"]: ev1_rec["payload"], ev2_rec["event_id"]: ev2_rec["payload"]}
            ) as srv:
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_http),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--telemetry-token", "test-tok",
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(out["results"][0]["action"], "unlink_only_all_accounted")
            self.assertEqual(out["results"][0]["event_summary"]["already_applied_in_telemetry_count"], 2)
            self.assertEqual(target.read_bytes(), orig_target_bytes)
            self.assertFalse(temp.exists())
            self.assertEqual(srv.auth_headers, ["Bearer test-tok", "Bearer test-tok"])

            # Same check via --applied-events-file on a second binding.
            bid2 = "rb-9517-file-proof"
            temp2, target2, _ts2, temp_state2 = self._build_binding_files(root, bid2)
            ev1_rec2, ev2_rec2 = temp_state2["pending"][0], temp_state2["pending"][1]
            target2_acked = deepcopy(temp_state2)
            target2_acked["pending"] = []
            target2.write_text(json.dumps(target2_acked, sort_keys=True), encoding="utf-8")
            desired_file2 = self._write_json(
                meta / "desired2.json",
                {"bindings": [], "excluded": [{"binding_id": bid2, "status": "retired"}]},
            )
            proof_file = self._write_json(
                meta / "applied.json",
                {
                    "complete": True,
                    "events": {
                        ev1_rec2["event_id"]: deepcopy(ev1_rec2["payload"]),
                        ev2_rec2["event_id"]: deepcopy(ev2_rec2["payload"]),
                    },
                },
            )
            receipt_file = meta / "receipt-file.json"
            rc, out2 = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp2),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(receipt_file),
                    "--desired-state-file", str(desired_file2),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(proof_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out2["results"][0]["event_summary"]["already_applied_by_proof_count"], 2)
            self.assertFalse(temp2.exists())

    def test_hybrid_applied_and_unapplied_and_subset_delta(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-hybrid"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.abcdef01.tmp"

            # Initialize empty valid target BEFORE creating the stale .tmp sibling,
            # because LifecycleTelemetryOutbox.__init__ sweeps stale temp siblings.
            outbox_tgt = LifecycleTelemetryOutbox(target)
            outbox_tgt.verify_writable()

            ev1 = _make_event(note="ev1")
            ev2 = _make_event(note="ev2-new-journey")
            outbox_tmp = LifecycleTelemetryOutbox(temp)
            outbox_tmp.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            outbox_tmp.admit(payload=ev2[0], journey_id=ev2[1], checkpoint=ev2[2])
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            receipt_path = meta / "hybrid.receipt.json"

            # ev1 is confirmed applied in telemetry; ev2 returns 404 -> must be merged.
            with _MockTelemetryServer({ev1[0]["event_id"]: ev1[0]}) as srv:
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_path),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 0)
            res = out["results"][0]
            self.assertEqual(res["action"], "merge_and_unlink")
            self.assertEqual(res["event_summary"]["already_applied_in_telemetry_count"], 1)
            self.assertEqual(res["event_summary"]["merged_count"], 1)
            self.assertEqual([r["event_id"] for r in LifecycleTelemetryOutbox(target).pending()], [ev2[0]["event_id"]])
            self.assertFalse(temp.exists())

            # Subset delta: target has [ev1, ev2], temp has [ev1] -> unlink_only_all_accounted.
            bid_sub = "rb-subset"
            target_s = root / f"{_binding_state_filename(bid_sub)}.lifecycle-outbox.json"
            temp_s = root / f"{target_s.name}.01020304.tmp"
            ev_s1 = _make_event(note="s1")
            ts_out = LifecycleTelemetryOutbox(target_s)
            ts_out.admit(payload=ev_s1[0], journey_id=ev_s1[1], checkpoint=ev_s1[2])
            ev_s1_rec = ts_out.pending()[0]
            ev_s2 = _make_event(note="s2", prior=ev_s1_rec)
            ts_out.admit(payload=ev_s2[0], journey_id=ev_s2[1], checkpoint=ev_s2[2])
            tmp_out = LifecycleTelemetryOutbox(temp_s)
            tmp_out.admit(payload=ev_s1[0], journey_id=ev_s1[1], checkpoint=ev_s1[2])
            os.utime(temp_s, ns=(STALE_MTIME_NS, STALE_MTIME_NS))

            desired_s = self._write_json(
                meta / "desired_s.json",
                {"bindings": [], "excluded": [{"binding_id": bid_sub, "status": "retired"}]},
            )
            rc, out_s = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_s),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(meta / "subset.receipt.json"),
                    "--desired-state-file", str(desired_s),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out_s["results"][0]["action"], "unlink_only_all_accounted")
            self.assertEqual(out_s["results"][0]["event_summary"]["already_in_target_count"], 1)
            self.assertFalse(temp_s.exists())

    def test_absent_binding_with_valid_retirement_proof_and_invalid_proof_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-proof-retired"
            temp, target, _ts, _tps = self._build_binding_files(root, bid)
            desired_file = self._write_json(meta / "desired.json", {"bindings": [], "excluded": []})
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            bad_proof = self._write_json(
                meta / "bad_proof.json",
                {"binding_id": "rb-wrong", "status": "retired", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"},
            )
            rc, bad_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(meta / "bad.receipt.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--retirement-proof-file", str(bad_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("unverified_binding_status", bad_out["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())

            good_proof = self._write_json(
                meta / "good_proof.json",
                {"binding_id": bid, "status": "retired", "source": "ops_audit", "verified_at": "2026-12-30T06:22:37Z"},
            )
            rc, good_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(meta / "good.receipt.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--retirement-proof-file", str(good_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(good_out["results"][0]["binding_protection"]["status"], "verified_retired_by_proof")
            self.assertFalse(temp.exists())

    def test_conflicts_telemetry_errors_and_malformed_files_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # 1. Payload conflict for identical event_id
            bid_c = "rb-payload-conflict"
            temp_c, target_c, _ts, temp_st_c = self._build_binding_files(root, bid_c)
            corrupted_t = deepcopy(json.loads(target_c.read_text(encoding="utf-8")))
            corrupted_t["pending"][0]["payload"]["note"] = "conflicting-payload"
            target_c.write_text(json.dumps(corrupted_t), encoding="utf-8")
            des_c = self._write_json(meta / "dc.json", {"bindings": [], "excluded": [{"binding_id": bid_c, "status": "retired"}]})
            rc, out_c = _run_cli(["--state-root", str(root), "--temp-path", str(temp_c), "--desired-state-file", str(des_c), "--fleet-state-file", str(fleet_file), "--now-epoch", str(FIXED_NOW_EPOCH)])
            self.assertEqual(rc, 0)
            self.assertIn("event_payload_conflict", out_c["results"][0]["blocking_reasons"])

            # 2. Chain fork (same seq, different event_id) with telemetry 404
            bid_f = "rb-fork"
            target_f = root / f"{_binding_state_filename(bid_f)}.lifecycle-outbox.json"
            temp_f = root / f"{target_f.name}.12345678.tmp"
            ev_t = _make_event(note="target-ev")
            ev_p = _make_event(note="temp-fork-ev")
            LifecycleTelemetryOutbox(target_f).admit(payload=ev_t[0], journey_id=ev_t[1], checkpoint=ev_t[2])
            ev_p_fork = deepcopy(ev_p[0])
            ev_p_fork["aggregate_id"] = ev_t[1]
            ev_p_fork["correlation_envelope"]["journey_id"] = ev_t[1]
            chk_fork = {"sequence_no": 1, "event_id": ev_p_fork["event_id"], "correlation_envelope": ev_p_fork["correlation_envelope"]}
            LifecycleTelemetryOutbox(temp_f).admit(payload=ev_p_fork, journey_id=ev_t[1], checkpoint=chk_fork)
            os.utime(temp_f, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            des_f = self._write_json(meta / "df.json", {"bindings": [], "excluded": [{"binding_id": bid_f, "status": "retired"}]})
            with _MockTelemetryServer({}) as srv:
                rc, out_f = _run_cli(["--state-root", str(root), "--temp-path", str(temp_f), "--desired-state-file", str(des_f), "--fleet-state-file", str(fleet_file), "--telemetry-url", srv.url, "--now-epoch", str(FIXED_NOW_EPOCH)])
            self.assertIn("chain_divergence_conflict", out_f["results"][0]["blocking_reasons"])

            # 3. Telemetry HTTP 503 & identity mismatch
            bid_t = "rb-tel-err"
            temp_t, target_t, _tst, temp_st_t = self._build_binding_files(root, bid_t)
            acked_t = deepcopy(temp_st_t)
            ev2_t = acked_t["pending"][1]
            acked_t["pending"] = []
            target_t.write_text(json.dumps(acked_t), encoding="utf-8")
            des_t = self._write_json(meta / "dt.json", {"bindings": [], "excluded": [{"binding_id": bid_t, "status": "retired"}]})
            with _MockTelemetryServer({}, status_override=503) as srv:
                rc, out_503 = _run_cli(["--state-root", str(root), "--temp-path", str(temp_t), "--desired-state-file", str(des_t), "--fleet-state-file", str(fleet_file), "--telemetry-url", srv.url, "--now-epoch", str(FIXED_NOW_EPOCH)])
            self.assertIn("telemetry_verification_error", out_503["results"][0]["blocking_reasons"])
            bad_ev = deepcopy(ev2_t["payload"])
            bad_ev["sequence_no"] = 999
            with _MockTelemetryServer({ev2_t["event_id"]: bad_ev}) as srv:
                rc, out_mm = _run_cli(["--state-root", str(root), "--temp-path", str(temp_t), "--desired-state-file", str(des_t), "--fleet-state-file", str(fleet_file), "--telemetry-url", srv.url, "--now-epoch", str(FIXED_NOW_EPOCH)])
            self.assertIn("telemetry_event_identity_mismatch", out_mm["results"][0]["blocking_reasons"])

            # 4. Duplicate keys, NaN, lone surrogate, invalid v1 schema, symlink, recent, absent target
            bid_m = "rb-malformed"
            des_m = self._write_json(meta / "dm.json", {"bindings": [], "excluded": [{"binding_id": bid_m, "status": "retired"}]})
            valid_t = root / f"{_binding_state_filename(bid_m)}.lifecycle-outbox.json"
            LifecycleTelemetryOutbox(valid_t).verify_writable()
            malformed_cases = [
                ("dup", b'{"schema_version":"paper_lifecycle_telemetry_outbox.v1","next_admission_no":1,"chains":{},"pending":[],"pending":[]}', "temp_invalid_json"),
                ("nan", b'{"schema_version":"paper_lifecycle_telemetry_outbox.v1","next_admission_no":1,"chains":{},"pending":[],"x":NaN}', "temp_invalid_json"),
                ("surr", b'{"schema_version":"paper_lifecycle_telemetry_outbox.v1","next_admission_no":1,"chains":{},"pending":[],"note":"\\ud800"}', "temp_invalid_json"),
                ("schema", b'{"schema_version":"paper_lifecycle_telemetry_outbox.v1","next_admission_no":0,"chains":{},"pending":[]}', "temp_invalid_schema"),
                ("corrupt", b'{"broken":', "temp_invalid_json"),
            ]
            for idx, (tag, content, expected) in enumerate(malformed_cases, start=1):
                tm = root / f"{valid_t.name}.{idx:08x}.tmp"
                tm.write_bytes(content)
                os.utime(tm, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                rc, om = _run_cli(["--state-root", str(root), "--temp-path", str(tm), "--desired-state-file", str(des_m), "--fleet-state-file", str(fleet_file), "--now-epoch", str(FIXED_NOW_EPOCH)])
                self.assertIn(expected, om["results"][0]["blocking_reasons"], tag)
                tm.unlink()

            # Symlink temp
            real_src = meta / "real_src.json"
            real_src.write_bytes(valid_t.read_bytes())
            sym_t = root / f"{valid_t.name}.sym00001.tmp"
            sym_t.symlink_to(real_src)
            rc, osym = _run_cli(["--state-root", str(root), "--temp-path", str(sym_t), "--desired-state-file", str(des_m), "--fleet-state-file", str(fleet_file), "--now-epoch", str(FIXED_NOW_EPOCH)])
            self.assertIn("temp_not_regular", osym["results"][0]["blocking_reasons"])
            sym_t.unlink()

            # Recent temp (age <= 86400s)
            rec_t = root / f"{valid_t.name}.rec00001.tmp"
            rec_t.write_bytes(valid_t.read_bytes())
            os.utime(rec_t, ns=(FIXED_NOW_NS - 86400 * 10**9, FIXED_NOW_NS - 86400 * 10**9))
            rc, orec = _run_cli(["--state-root", str(root), "--temp-path", str(rec_t), "--desired-state-file", str(des_m), "--fleet-state-file", str(fleet_file), "--now-epoch", str(FIXED_NOW_EPOCH)])
            self.assertIn("temp_too_recent", orec["results"][0]["blocking_reasons"])
            rec_t.unlink()

            # Absent target
            bid_abs = "rb-absent-target"
            abs_target = root / f"{_binding_state_filename(bid_abs)}.lifecycle-outbox.json"
            abs_temp = root / f"{abs_target.name}.abs00001.tmp"
            abs_temp.write_bytes(valid_t.read_bytes())
            os.utime(abs_temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            rc, oabs = _run_cli(["--state-root", str(root), "--temp-path", str(abs_temp), "--desired-state-file", str(des_m), "--fleet-state-file", str(fleet_file), "--now-epoch", str(FIXED_NOW_EPOCH)])
            self.assertIn("target_not_regular", oabs["results"][0]["blocking_reasons"])

    def test_apply_guardrails_crash_recovery_and_directory_scan_mode(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-cli-guards"
            temp, target, _ts, temp_state = self._build_binding_files(root, bid)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # Missing --operator-authorization
            rc, _ = _run_cli(["--state-root", str(root), "--temp-path", str(temp), "--apply", "--receipt-path", str(meta / "r.json")])
            self.assertEqual(rc, 2)

            # Missing --receipt-path
            rc, _ = _run_cli(["--state-root", str(root), "--temp-path", str(temp), "--apply", "--operator-authorization", OP_AUTH])
            self.assertEqual(rc, 2)

            # Receipt inside --state-root MUST fail closed
            rc, inside_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(root / "inside.receipt.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("receipt_path_inside_state_root", inside_out["results"][0]["blocking_reasons"])

            # Conflicting pre-existing receipt MUST fail closed
            conflict_receipt = meta / "conflict" / "conflict.receipt.json"
            conflict_receipt.parent.mkdir(parents=True, exist_ok=True)
            conflict_receipt.write_text(json.dumps({"schema_version": "other", "unlink_status": "unlinked"}), encoding="utf-8")
            rc, conf_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(conflict_receipt),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("receipt_path_conflict", conf_out["results"][0]["blocking_reasons"])

            # Tampered/stale pending_unlink receipt whose target_after still lacks an
            # unmerged temp event MUST fail closed before unlinking temp.
            temp_raw = temp.read_bytes()
            target_before_raw = target.read_bytes()
            ev1_id = _ts["pending"][0]["event_id"]
            ev2_id = temp_state["pending"][1]["event_id"]
            tampered_receipt = meta / "tampered" / "tampered.receipt.json"
            tampered_receipt.parent.mkdir(parents=True, exist_ok=True)
            tampered_receipt.write_text(
                json.dumps(
                    {
                        "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "operator_authorization": OP_AUTH,
                        "reconciled_at": "2026-12-30T06:22:37Z",
                        "action": "unlink_only_all_accounted",
                        "temp_path": str(temp),
                        "target_path": str(target),
                        "age_seconds": HOSTED_AGE_SECONDS,
                        "binding_protection": {
                            "eligible": True,
                            "status": "verified_retired",
                            "binding_id": bid,
                            "state_filename": _binding_state_filename(bid),
                        },
                        "temp_before": {"bytes": len(temp_raw), "sha256": hashlib.sha256(temp_raw).hexdigest()},
                        "target_before": {"bytes": len(target_before_raw), "sha256": hashlib.sha256(target_before_raw).hexdigest()},
                        "target_after": {"bytes": len(target_before_raw), "sha256": hashlib.sha256(target_before_raw).hexdigest(), "pending_count": 1},
                        "event_summary": {
                            "temp_pending_count": 2,
                            "target_pending_count": 1,
                            "already_in_target_count": 1,
                            "already_applied_in_telemetry_count": 0,
                            "already_applied_by_proof_count": 1,
                            "merged_count": 0,
                            "blocked_count": 0,
                            "already_in_target_event_ids": [ev1_id],
                            "already_applied_event_ids": [ev2_id],
                            "merged_event_ids": [],
                            "proof_refs": {ev2_id: f"applied_events_file:{ev2_id}"},
                        },
                        "unlink_status": "pending_unlink",
                        "unlinked_at": None,
                    }
                ),
                encoding="utf-8",
            )
            rc, tampered_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(tampered_receipt),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("resume_event_verification_failed", tampered_out["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())

            # Crash recovery: pending_unlink receipt with target already merged completes unlink cleanly
            target_after_raw = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(target_after_raw)
            pending_receipt = meta / "crash" / "crash.receipt.json"
            pending_receipt.parent.mkdir(parents=True, exist_ok=True)
            pending_receipt.write_text(
                json.dumps(
                    {
                        "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "operator_authorization": OP_AUTH,
                        "reconciled_at": "2026-12-30T06:22:37Z",
                        "action": "merge_and_unlink",
                        "temp_path": str(temp),
                        "target_path": str(target),
                        "age_seconds": HOSTED_AGE_SECONDS,
                        "binding_protection": {
                            "eligible": True,
                            "status": "verified_retired",
                            "binding_id": bid,
                            "state_filename": _binding_state_filename(bid),
                        },
                        "temp_before": {"bytes": len(temp_raw), "sha256": hashlib.sha256(temp_raw).hexdigest()},
                        "target_before": {"bytes": len(target_before_raw), "sha256": hashlib.sha256(target_before_raw).hexdigest()},
                        "target_after": {"bytes": len(target_after_raw), "sha256": hashlib.sha256(target_after_raw).hexdigest(), "pending_count": 2},
                        "event_summary": {
                            "temp_pending_count": 2,
                            "target_pending_count": 1,
                            "already_in_target_count": 1,
                            "already_applied_in_telemetry_count": 0,
                            "already_applied_by_proof_count": 0,
                            "merged_count": 1,
                            "blocked_count": 0,
                            "already_in_target_event_ids": [ev1_id],
                            "already_applied_event_ids": [],
                            "merged_event_ids": [ev2_id],
                            "proof_refs": {},
                        },
                        "unlink_status": "pending_unlink",
                        "unlinked_at": None,
                    }
                ),
                encoding="utf-8",
            )
            rc, rec_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(pending_receipt),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(rec_out["results"][0]["status"], "reconciled")
            self.assertTrue(rec_out["results"][0].get("resumed_from_pending_unlink"))
            self.assertFalse(temp.exists())
            self.assertEqual(json.loads(pending_receipt.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

            # Directory-scan mode: reconcile one candidate, then noop_no_candidates
            bid_scan = "rb-dir-scan"
            temp_sc, _target_sc, _tss, _tpss = self._build_binding_files(root, bid_scan)
            des_sc = self._write_json(
                meta / "desired_sc.json",
                {"bindings": [], "excluded": [{"binding_id": bid_scan, "status": "retired"}]},
            )
            receipt_dir = meta / "scan_receipts"
            rc, scan1 = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(des_sc),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(scan1["status"], "reconciled")
            self.assertEqual(scan1["candidate_count"], 1)
            self.assertFalse(temp_sc.exists())

            rc, scan2 = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(des_sc),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(scan2["status"], "noop_no_candidates")
            self.assertEqual(scan2["candidate_count"], 0)

    def test_reviewer_finding1_before_unlink_target_revert_preserves_temp(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-finding1"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}
            receipt_path = meta / "finding1.receipt.json"

            def _revert_target() -> None:
                target.write_bytes(orig_target)

            res_apply = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization=OP_AUTH,
                now_ns=FIXED_NOW_NS,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_revert_target,
            )
            self.assertEqual(res_apply["status"], "blocked")
            self.assertIn("target_changed_before_unlink", res_apply["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # Prepare matching pending_unlink receipt and revert target inside resume hook.
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))
            rec["target_after"] = {
                "bytes": len(merged_bytes),
                "sha256": hashlib.sha256(merged_bytes).hexdigest(),
                "pending_count": 2,
            }
            receipt_path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            target.write_bytes(merged_bytes)

            res_resume = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization=OP_AUTH,
                now_ns=FIXED_NOW_NS,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_revert_target,
            )
            self.assertEqual(res_resume["status"], "blocked")
            self.assertIn("target_changed_before_unlink", res_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_reviewer_finding2_rejects_negative_contradictory_or_unknown_proofs(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-finding2"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            orig_temp = temp.read_bytes()
            ev1_rec, ev2_rec = temp_state["pending"][0], temp_state["pending"][1]
            target_acked = deepcopy(temp_state)
            target_acked["pending"] = []
            target.write_text(json.dumps(target_acked, sort_keys=True), encoding="utf-8")
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            bad_entries = [
                ("negative_not_found", [{"event_id": ev2_rec["event_id"], "status": "not_found", "applied": False}]),
                ("contradictory_applied_false", [{"event_id": ev2_rec["event_id"], "status": "applied", "applied": False}]),
                ("contradictory_not_found_true", [{"event_id": ev2_rec["event_id"], "status": "not_found", "applied": True}]),
                ("unknown_status", [{"event_id": ev2_rec["event_id"], "status": "unknown"}]),
                ("pending_status", [{"event_id": ev2_rec["event_id"], "status": "pending"}]),
                ("non_bool_int", [{"event_id": ev2_rec["event_id"], "applied": 1}]),
                ("non_bool_str", [{"event_id": ev2_rec["event_id"], "applied": "true"}]),
                ("bare_event_id", [{"event_id": ev2_rec["event_id"]}]),
                ("has_error_field", [{"event_id": ev2_rec["event_id"], "status": "applied", "applied": True, "error": "timeout"}]),
                ("non_bool_complete", {"complete": "yes", "events": []}),
            ]
            for label, payload in bad_entries:
                pf = self._write_json(meta / f"{label}.json", payload)
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "receipts" / f"{label}.receipt.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc, 1, label)
                self.assertEqual(out["status"], "blocked", label)
                self.assertIn("input_load_error", out["blocking_reasons"], label)
                self.assertTrue(temp.exists(), label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)

            # HTTP 200 carrying negative payload must also fail closed.
            with _MockTelemetryServer(
                {
                    ev1_rec["event_id"]: ev1_rec["payload"],
                    ev2_rec["event_id"]: {"event_id": ev2_rec["event_id"], "status": "not_found", "applied": False},
                }
            ) as srv:
                rc, http_out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "receipts" / "http_neg.receipt.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertEqual(http_out["results"][0]["status"], "blocked")
            self.assertIn("telemetry_verification_error", http_out["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())

            # Valid explicit positive proof succeeds cleanly.
            good_proof = self._write_json(
                meta / "positive_list.json",
                [
                    {
                        "event_id": ev1_rec["event_id"],
                        "applied": True,
                        "status": "applied",
                        "aggregate_id": ev1_rec["journey_id"],
                        "sequence_no": ev1_rec["sequence_no"],
                        "correlation_envelope": ev1_rec["payload"]["correlation_envelope"],
                    },
                    {
                        "event_id": ev2_rec["event_id"],
                        "applied": True,
                        "status": "applied",
                        "aggregate_id": ev2_rec["journey_id"],
                        "sequence_no": ev2_rec["sequence_no"],
                        "correlation_envelope": ev2_rec["payload"]["correlation_envelope"],
                    },
                ],
            )
            rc, ok_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(meta / "receipts" / "positive.receipt.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(good_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(ok_out["results"][0]["event_summary"]["already_applied_by_proof_count"], 2)
            self.assertFalse(temp.exists())

    def test_reviewer_finding3_duplicate_keys_http_and_file_and_type_exact_payload(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-finding3"
            temp, target, target_state, temp_state = self._build_binding_files(root, bid)
            orig_temp = temp.read_bytes()

            dup_desired_bytes = (
                f'{{"bindings":[],"excluded":[{{"binding_id":"{bid}","status":"paused","status":"retired"}}]}}'
            ).encode("utf-8")
            dup_desired_file = meta / "dup_desired.json"
            dup_desired_file.write_bytes(dup_desired_bytes)
            valid_desired_file = self._write_json(
                meta / "valid_desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            dup_fleet_bytes = b'{"workers":[],"workers":[]}'
            dup_fleet_file = meta / "dup_fleet.json"
            dup_fleet_file.write_bytes(dup_fleet_bytes)
            valid_fleet_file = self._write_json(meta / "valid_fleet.json", {"workers": []})
            dup_proof_file = meta / "dup_retire.json"
            dup_proof_file.write_bytes(
                f'{{"binding_id":"{bid}","status":"paused","status":"retired","source":"ops","verified_at":"2026-12-30T06:22:37Z"}}'.encode("utf-8")
            )
            dup_applied_file = meta / "dup_applied.json"
            dup_applied_file.write_bytes(
                f'[{{"event_id":"{temp_state["pending"][1]["event_id"]}","status":"not_found","status":"applied","applied":true}}]'.encode("utf-8")
            )

            file_cases = [
                ("dup_desired_file", ["--desired-state-file", str(dup_desired_file), "--fleet-state-file", str(valid_fleet_file)]),
                ("dup_fleet_file", ["--desired-state-file", str(valid_desired_file), "--fleet-state-file", str(dup_fleet_file)]),
                ("dup_retire_proof", ["--desired-state-file", str(valid_desired_file), "--fleet-state-file", str(valid_fleet_file), "--retirement-proof-file", str(dup_proof_file)]),
                ("dup_applied_file", ["--desired-state-file", str(valid_desired_file), "--fleet-state-file", str(valid_fleet_file), "--applied-events-file", str(dup_applied_file)]),
            ]
            for label, extra in file_cases:
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "receipts" / f"{label}.receipt.json"),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                        *extra,
                    ]
                )
                self.assertEqual(rc, 1, label)
                self.assertIn("input_load_error", out["blocking_reasons"], label)
                self.assertTrue(temp.exists(), label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)

            # Duplicate JSON keys over HTTP (desired-state, fleet-state, telemetry event).
            ev1_id = temp_state["pending"][0]["event_id"]
            ev2_id = temp_state["pending"][1]["event_id"]
            dup_tel_bytes = (
                f'{{"event_id":"{ev2_id}","status":"not_found","status":"applied","applied":true}}'
            ).encode("utf-8")
            with _MockRawJsonServer(
                {
                    "/api/runtime-fleet/desired-state?stage=paper&include_excluded=true": dup_desired_bytes,
                    "/api/fleet/state": dup_fleet_bytes,
                    f"/api/telemetry/events/{ev1_id}": dup_tel_bytes,
                    f"/api/telemetry/events/{ev2_id}": dup_tel_bytes,
                }
            ) as raw_srv:
                rc, http_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "receipts" / "http_dup_desired.receipt.json"),
                        "--runtime-manager-url", raw_srv.url,
                        "--fleet-state-file", str(valid_fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertIn("input_load_error", http_d["blocking_reasons"])

                rc, http_f = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "receipts" / "http_dup_fleet.receipt.json"),
                        "--desired-state-file", str(valid_desired_file),
                        "--reconciler-url", raw_srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertIn("input_load_error", http_f["blocking_reasons"])

                # Telemetry duplicate JSON key fails closed during event verification.
                acked = deepcopy(temp_state)
                acked["pending"] = []
                target.write_text(json.dumps(acked, sort_keys=True), encoding="utf-8")
                rc, http_t = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "receipts" / "http_dup_tel.receipt.json"),
                        "--desired-state-file", str(valid_desired_file),
                        "--fleet-state-file", str(valid_fleet_file),
                        "--telemetry-url", raw_srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertIn("telemetry_verification_error", http_t["results"][0]["blocking_reasons"])
                self.assertTrue(temp.exists())

            # Payload true vs 1 fails closed via CLI with event_payload_conflict.
            t_bool = deepcopy(target_state)
            p_int = deepcopy(temp_state)
            t_bool["pending"][0]["payload"]["flag"] = True
            p_int["pending"][0]["payload"]["flag"] = 1
            target.write_text(json.dumps(t_bool, sort_keys=True), encoding="utf-8")
            temp.write_text(json.dumps(p_int, sort_keys=True), encoding="utf-8")
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            rc, type_out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(meta / "receipts" / "type_exact.receipt.json"),
                    "--desired-state-file", str(valid_desired_file),
                    "--fleet-state-file", str(valid_fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("event_payload_conflict", type_out["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())

    def test_pr9532_reopen_finding1_temp_replaced_during_target_reread(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r2-f1"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            ev3 = _make_event(note="event-3-new", prior=temp_state["pending"][1])
            temp3 = deepcopy(temp_state)
            temp3["pending"].append(
                {
                    "admission_no": temp3["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            temp3["next_admission_no"] += 1
            temp3["chains"][ev3[1]] = ev3[2]
            temp3_bytes = json.dumps(temp3, sort_keys=True, allow_nan=False).encode("utf-8")
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}
            receipt_path = meta / "r2-f1.receipt.json"

            orig_parse = pfr.parse_strict_paper_outbox_file
            armed = {"on": False}

            def _replace_temp(path: Path) -> Dict[str, Any]:
                if armed["on"] and Path(path) == target:
                    armed["on"] = False
                    temp.write_bytes(temp3_bytes)
                    os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                return orig_parse(path)

            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_replace_temp):
                res_apply = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=receipt_path,
                    operator_authorization=OP_AUTH,
                    now_ns=FIXED_NOW_NS,
                    desired_state=desired,
                    fleet_state=fleet,
                    _before_unlink_hook=lambda: armed.__setitem__("on", True),
                )
            self.assertEqual(res_apply["status"], "blocked")
            self.assertIn("temp_changed_before_unlink", res_apply["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), temp3_bytes)

            temp2_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(temp2_bytes)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            target.write_bytes(temp2_bytes)
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))
            rec["temp_before"]["bytes"] = len(temp2_bytes)
            rec["temp_before"]["sha256"] = hashlib.sha256(temp2_bytes).hexdigest()
            rec["target_after"] = {
                "bytes": len(temp2_bytes),
                "sha256": hashlib.sha256(temp2_bytes).hexdigest(),
                "pending_count": 2,
            }
            receipt_path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_replace_temp):
                res_resume = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=receipt_path,
                    operator_authorization=OP_AUTH,
                    now_ns=FIXED_NOW_NS,
                    desired_state=desired,
                    fleet_state=fleet,
                    _before_unlink_hook=lambda: armed.__setitem__("on", True),
                )
            self.assertEqual(res_resume["status"], "blocked")
            self.assertIn("temp_changed_before_unlink", res_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), temp3_bytes)

    def test_pr9532_reopen_finding2_http_payload_sha256_mismatch_and_invalid_type(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import _canonical_json_sha256

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r2-f2"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            orig_temp = temp.read_bytes()
            ev1_rec, ev2_rec = temp_state["pending"][0], temp_state["pending"][1]
            target_acked = deepcopy(temp_state)
            target_acked["pending"] = []
            target.write_text(json.dumps(target_acked, sort_keys=True), encoding="utf-8")
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # HTTP 200 with payload_sha256=64 zeros MUST block and preserve event 2.
            bad_ev2 = {
                "event_id": ev2_rec["event_id"],
                "status": "applied",
                "payload_sha256": "0" * 64,
            }
            with _MockTelemetryServer({ev1_rec["event_id"]: ev1_rec["payload"], ev2_rec["event_id"]: bad_ev2}) as srv:
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "f2-zero.receipt.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertIn("telemetry_event_identity_mismatch", out["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)

            # Invalid payload_sha256 type over HTTP fails closed.
            for idx, bad_val in enumerate((None, 123)):
                typed_bad = {"event_id": ev2_rec["event_id"], "status": "applied", "payload_sha256": bad_val}
                with _MockTelemetryServer({ev1_rec["event_id"]: ev1_rec["payload"], ev2_rec["event_id"]: typed_bad}) as srv:
                    rc_t, out_t = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(meta / f"f2-type-{idx}.receipt.json"),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--telemetry-url", srv.url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(rc_t, 1)
                self.assertIn("telemetry_verification_error", out_t["results"][0]["blocking_reasons"])
                self.assertTrue(temp.exists())

            # Matching exact payload_sha256 over HTTP succeeds.
            good_ev2 = {
                "event_id": ev2_rec["event_id"],
                "status": "applied",
                "aggregate_id": ev2_rec["journey_id"],
                "sequence_no": ev2_rec["sequence_no"],
                "correlation_envelope": ev2_rec["payload"]["correlation_envelope"],
                "payload_sha256": _canonical_json_sha256(ev2_rec["payload"]),
            }
            with _MockTelemetryServer({ev1_rec["event_id"]: ev1_rec["payload"], ev2_rec["event_id"]: good_ev2}) as srv:
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "f2-ok.receipt.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())

    def test_pr9532_reopen_finding3_cli_refreshes_protection_during_telemetry_and_scan(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r2-f3"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired_file = meta / "desired.json"
            fleet_file = meta / "fleet.json"

            class _MutatingTelemetryServer:
                def __init__(self, on_request) -> None:
                    self.on_request = on_request

                    class Handler(BaseHTTPRequestHandler):
                        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                            return

                        def do_GET(self) -> None:  # noqa: N802
                            on_request()
                            eid = urllib.parse.unquote(self.path.removeprefix("/api/telemetry/events/"))
                            body = json.dumps(
                                {
                                    "error": {
                                        "code": "TELEMETRY_EVENT_NOT_FOUND",
                                        "message": f"No accepted telemetry event for {eid}",
                                    }
                                }
                            ).encode("utf-8")
                            self.send_response(404)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    self.server = HTTPServer(("127.0.0.1", 0), Handler)
                    self.url = f"http://127.0.0.1:{self.server.server_port}"
                    self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

                def __enter__(self):
                    self._thread.start()
                    return self

                def __exit__(self, *args: Any) -> None:
                    self.server.shutdown()
                    self.server.server_close()

            # 1. Desired flips retired -> paused and fleet flips empty -> running during telemetry lookup.
            self._write_json(desired_file, {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]})
            self._write_json(fleet_file, {"workers": []})

            def _flip_to_paused_and_running() -> None:
                self._write_json(desired_file, {"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]})
                self._write_json(fleet_file, {"workers": [{"binding_id": bid, "status": "running"}]})

            receipt_apply = meta / "f3-apply.receipt.json"
            with _MutatingTelemetryServer(_flip_to_paused_and_running) as srv:
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_apply),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertEqual(out["status"], "blocked")
            self.assertIn("protected_active_worker", out["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(receipt_apply.exists())

            # 2. Desired-only retired -> paused blocks with protected_paused_binding.
            self._write_json(desired_file, {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]})
            self._write_json(fleet_file, {"workers": []})

            def _flip_to_paused_only() -> None:
                self._write_json(desired_file, {"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]})

            with _MutatingTelemetryServer(_flip_to_paused_only) as srv:
                rc_p, out_p = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "f3-paused.receipt.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_p, 1)
            self.assertIn("protected_paused_binding", out_p["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())

            # 3. Corrupt desired file during telemetry lookup fails closed.
            self._write_json(desired_file, {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]})

            def _corrupt_desired() -> None:
                desired_file.write_text("{broken", encoding="utf-8")

            with _MutatingTelemetryServer(_corrupt_desired) as srv:
                rc_c, out_c = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "f3-corrupt.receipt.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_c, 1)
            self.assertIn("protection_refresh_failed", out_c["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())

            # 4. Pending_unlink resume also blocks when desired flips retired -> paused during telemetry.
            acked_state = deepcopy(temp_state)
            ev1_rec, ev2_rec = acked_state["pending"][0], acked_state["pending"][1]
            acked_state["pending"] = []
            acked_bytes = json.dumps(acked_state, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(acked_bytes)
            self._write_json(desired_file, {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]})
            resume_receipt = meta / "f3-resume.receipt.json"
            resume_receipt.write_text(
                json.dumps(
                    {
                        "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "operator_authorization": OP_AUTH,
                        "reconciled_at": "2026-12-30T06:22:37Z",
                        "action": "unlink_only_all_accounted",
                        "temp_path": str(temp),
                        "target_path": str(target),
                        "age_seconds": HOSTED_AGE_SECONDS,
                        "binding_protection": {
                            "eligible": True,
                            "status": "verified_retired",
                            "binding_id": bid,
                            "state_filename": _binding_state_filename(bid),
                        },
                        "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                        "target_before": {"bytes": len(acked_bytes), "sha256": hashlib.sha256(acked_bytes).hexdigest()},
                        "target_after": {"bytes": len(acked_bytes), "sha256": hashlib.sha256(acked_bytes).hexdigest(), "pending_count": 0},
                        "event_summary": {
                            "temp_pending_count": 2,
                            "target_pending_count": 0,
                            "already_in_target_count": 0,
                            "already_applied_in_telemetry_count": 2,
                            "already_applied_by_proof_count": 0,
                            "merged_count": 0,
                            "blocked_count": 0,
                            "already_in_target_event_ids": [],
                            "already_applied_event_ids": [ev1_rec["event_id"], ev2_rec["event_id"]],
                            "merged_event_ids": [],
                            "proof_refs": {
                                ev1_rec["event_id"]: f"telemetry:{ev1_rec['event_id']}",
                                ev2_rec["event_id"]: f"telemetry:{ev2_rec['event_id']}",
                            },
                        },
                        "unlink_status": "pending_unlink",
                        "unlinked_at": None,
                    }
                ),
                encoding="utf-8",
            )

            class _MutatingAppliedTelemetryServer:
                def __init__(self, events: Dict[str, Dict[str, Any]], on_request) -> None:
                    self.events = events
                    self.on_request = on_request

                    class Handler(BaseHTTPRequestHandler):
                        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                            return

                        def do_GET(self) -> None:  # noqa: N802
                            on_request()
                            eid = urllib.parse.unquote(self.path.removeprefix("/api/telemetry/events/"))
                            ev = events.get(eid)
                            if ev is None:
                                body = json.dumps(
                                    {
                                        "error": {
                                            "code": "TELEMETRY_EVENT_NOT_FOUND",
                                            "message": f"No accepted telemetry event for {eid}",
                                        }
                                    }
                                ).encode("utf-8")
                                self.send_response(404)
                                self.send_header("Content-Type", "application/json")
                                self.send_header("Content-Length", str(len(body)))
                                self.end_headers()
                                self.wfile.write(body)
                                return
                            body = json.dumps(ev).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    self.server = HTTPServer(("127.0.0.1", 0), Handler)
                    self.url = f"http://127.0.0.1:{self.server.server_port}"
                    self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

                def __enter__(self):
                    self._thread.start()
                    return self

                def __exit__(self, *args: Any) -> None:
                    self.server.shutdown()
                    self.server.server_close()

            with _MutatingAppliedTelemetryServer(
                {ev1_rec["event_id"]: ev1_rec["payload"], ev2_rec["event_id"]: ev2_rec["payload"]},
                _flip_to_paused_only,
            ) as srv:
                rc_r, out_r = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(resume_receipt),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_r, 1)
            self.assertIn("protected_paused_binding", out_r["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(resume_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 5. Multi-candidate directory scan refreshes protection per candidate.
            scan_root = meta / "scan_root"
            scan_root.mkdir()
            bid_a = "rb-scan-a"
            bid_b = "rb-scan-b"
            temp_a, _target_a, _tsa, _tpsa = self._build_binding_files(scan_root, bid_a)
            temp_b, _target_b, _tsb, _tpsb = self._build_binding_files(scan_root, bid_b)
            scan_desired = meta / "scan_desired.json"
            self._write_json(
                scan_desired,
                {
                    "bindings": [],
                    "excluded": [
                        {"binding_id": bid_a, "status": "retired"},
                        {"binding_id": bid_b, "status": "retired"},
                    ],
                },
            )
            orig_apply = cli.apply_paper_outbox_temp_reconciliation
            call_count = {"n": 0}

            def _apply_then_pause_b(*args: Any, **kwargs: Any) -> Dict[str, Any]:
                res = orig_apply(*args, **kwargs)
                call_count["n"] += 1
                if call_count["n"] == 1:
                    self._write_json(
                        scan_desired,
                        {
                            "bindings": [],
                            "excluded": [
                                {"binding_id": bid_a, "status": "retired"},
                                {"binding_id": bid_b, "status": "paused"},
                            ],
                        },
                    )
                return res

            from unittest.mock import patch

            with patch.object(cli, "apply_paper_outbox_temp_reconciliation", side_effect=_apply_then_pause_b):
                rc_scan, out_scan = _run_cli(
                    [
                        "--state-root", str(scan_root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(meta / "scan_receipts"),
                        "--desired-state-file", str(scan_desired),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_scan, 1)
            self.assertEqual(out_scan["results"][0]["status"], "reconciled")
            self.assertEqual(out_scan["results"][1]["status"], "blocked")
            self.assertIn("protected_paused_binding", out_scan["results"][1]["blocking_reasons"])
            self.assertFalse(temp_a.exists())
            self.assertTrue(temp_b.exists())

    def test_pr9532_reopen_finding4_cli_preserves_batch_id_on_admission_tie(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r2-f4"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f4000002.tmp"
            ev_t = _make_event(note="target-1")
            LifecycleTelemetryOutbox(target).admit(payload=ev_t[0], journey_id=ev_t[1], checkpoint=ev_t[2])
            ev_b = _make_event(note="temp-batch")
            batch_item = {"payload": ev_b[0], "journey_id": ev_b[1], "checkpoint": ev_b[2]}
            LifecycleTelemetryOutbox(temp).admit_many([batch_item], batch_id="fill-123")
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            self.assertEqual(
                json.loads(target.read_text(encoding="utf-8"))["next_admission_no"],
                json.loads(temp.read_text(encoding="utf-8"))["next_admission_no"],
            )
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            rc, out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(meta / "f4.receipt.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out["status"], "reconciled")
            merged = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("fill-123", merged.get("admitted_batches", []))
            self.assertEqual(len(merged["pending"]), 2)
            LifecycleTelemetryOutbox(target).admit_many([batch_item], batch_id="fill-123")
            self.assertEqual(len(LifecycleTelemetryOutbox(target).pending()), 2)

    def test_pr9532_reopen_finding5_before_lock_foreign_receipt_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r2-f5"
            temp, target, _target_state, _temp_state = self._build_binding_files(root, bid)
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            receipt_path = meta / "f5.receipt.json"
            foreign = b'{"foreign":true}\n'
            res = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization=OP_AUTH,
                now_ns=FIXED_NOW_NS,
                desired_state={"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
                fleet_state={"workers": []},
                _before_lock_hook=lambda: receipt_path.write_bytes(foreign),
            )
            self.assertEqual(res["status"], "blocked")
            self.assertIn("receipt_path_conflict", res["blocking_reasons"])
            self.assertEqual(receipt_path.read_bytes(), foreign)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)

    def test_pr9532_r3_finding1_target_drift_during_staging_fsync_aborts_replace(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r3-f1"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            orig_temp = temp.read_bytes()
            ev3 = _make_event(note="writer-outside-lock", prior=temp_state["pending"][-1])
            drifted_state = deepcopy(temp_state)
            drifted_state["pending"].append(
                {
                    "admission_no": drifted_state["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            drifted_state["next_admission_no"] += 1
            drifted_state["chains"][ev3[1]] = ev3[2]
            drifted_bytes = json.dumps(drifted_state, sort_keys=True, allow_nan=False).encode("utf-8")

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            receipt_path = meta / "r3-f1.receipt.json"

            orig_fsync = os.fsync
            armed = {"done": False}

            def _fsync_with_target_drift(fd: int) -> None:
                orig_fsync(fd)
                if not armed["done"]:
                    armed["done"] = True
                    target.write_bytes(drifted_bytes)

            with patch.object(pfr.os, "fsync", side_effect=_fsync_with_target_drift):
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_path),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertEqual(out["status"], "blocked")
            self.assertIn("stat_changed_before_replace", out["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), drifted_bytes)
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 3)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(receipt_path.exists())
            staging_leftovers = [p for p in root.iterdir() if p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")]
            self.assertEqual(staging_leftovers, [])

    def test_pr9532_r3_finding2_nested_event_proof_rejected_http_and_file(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r3-f2"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            orig_temp = temp.read_bytes()
            ev1_rec, ev2_rec = temp_state["pending"][0], temp_state["pending"][1]
            target_acked = deepcopy(temp_state)
            target_acked["pending"] = []
            target.write_text(json.dumps(target_acked, sort_keys=True), encoding="utf-8")
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            nested_contradictory = {
                "event_id": ev2_rec["event_id"],
                "status": "applied",
                "event": {
                    "event_id": ev2_rec["event_id"],
                    "applied": False,
                    "payload_sha256": "0" * 64,
                },
            }
            nested_positive = {
                "event_id": ev2_rec["event_id"],
                "status": "applied",
                "event": ev2_rec["payload"],
            }
            for label, payload in (("contradictory", nested_contradictory), ("positive_nested", nested_positive)):
                with _MockTelemetryServer({ev1_rec["event_id"]: ev1_rec["payload"], ev2_rec["event_id"]: payload}) as srv:
                    rc_h, out_h = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(meta / f"r3-f2-http-{label}.receipt.json"),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--telemetry-url", srv.url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(rc_h, 1, label)
                self.assertIn("telemetry_verification_error", out_h["results"][0]["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)

                proof_file = self._write_json(
                    meta / f"r3-f2-{label}.json",
                    {"complete": True, "events": [ev1_rec["payload"], payload]},
                )
                rc_f, out_f = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / f"r3-f2-file-{label}.receipt.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(proof_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_f, 1, label)
                self.assertIn("input_load_error", out_f["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)

    def test_pr9532_r3_finding3_payload_binding_null_worker_and_pre_unlink_refresh(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r3-f3"
            other_bid = "rb-other-paused"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            orig_target = target.read_bytes()
            # 1. Temp extra payload naming another paused binding MUST fail closed.
            bad_temp_state = deepcopy(temp_state)
            bad_temp_state["pending"][1]["payload"]["binding_id"] = other_bid
            bad_temp_state["pending"][1]["payload"]["runtime_binding_id"] = other_bid
            bad_temp_bytes = json.dumps(bad_temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(bad_temp_bytes)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            desired_file = self._write_json(
                meta / "desired.json",
                {
                    "bindings": [],
                    "excluded": [
                        {"binding_id": bid, "status": "retired"},
                        {"binding_id": other_bid, "status": "paused"},
                    ],
                },
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            rc_b, out_b = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(meta / "r3-f3-bind.receipt.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_b, 1)
            self.assertIn("payload_binding_identity_mismatch", out_b["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), bad_temp_bytes)

            # 2. Running worker with null binding_id MUST fail closed.
            clean_temp_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(clean_temp_bytes)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            null_fleet_file = self._write_json(
                meta / "fleet-null.json",
                {"workers": [{"binding_id": None, "status": "running"}]},
            )
            rc_w, out_w = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(meta / "r3-f3-worker.receipt.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(null_fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_w, 1)
            self.assertIn("malformed_fleet_state", out_w["results"][0]["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), clean_temp_bytes)

            # 3. Desired state flipping retired -> paused during receipt publication MUST block unlink.
            orig_pub = pfr._publish_receipt_no_clobber
            receipt_path = meta / "r3-f3-pub.receipt.json"

            def _pub_then_pause(*args: Any, **kwargs: Any):
                out = orig_pub(*args, **kwargs)
                self._write_json(
                    desired_file,
                    {"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]},
                )
                return out

            with patch.object(pfr, "_publish_receipt_no_clobber", side_effect=_pub_then_pause):
                rc_p, out_p = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_path),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_p, 1)
            self.assertIn("protected_paused_binding", out_p["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_pr9532_r3_finding4_resume_temp_swap_and_stripped_receipt_blocked(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r3-f4"
            temp, target, target_state, temp_state = self._build_binding_files(root, bid)
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            subset_bytes = json.dumps(target_state, sort_keys=True, allow_nan=False).encode("utf-8")
            ev1_id = target_state["pending"][0]["event_id"]
            ev2_id = temp_state["pending"][1]["event_id"]
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            def _valid_pending_receipt() -> Dict[str, Any]:
                return {
                    "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                    "operator_authorization": OP_AUTH,
                    "reconciled_at": "2026-12-30T06:22:37Z",
                    "action": "merge_and_unlink",
                    "temp_path": str(temp),
                    "target_path": str(target),
                    "age_seconds": HOSTED_AGE_SECONDS,
                    "binding_protection": {
                        "eligible": True,
                        "status": "verified_retired",
                        "binding_id": bid,
                        "state_filename": _binding_state_filename(bid),
                    },
                    "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                    "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                    "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                    "event_summary": {
                        "temp_pending_count": 2,
                        "target_pending_count": 1,
                        "already_in_target_count": 1,
                        "already_applied_in_telemetry_count": 0,
                        "already_applied_by_proof_count": 0,
                        "merged_count": 1,
                        "blocked_count": 0,
                        "already_in_target_event_ids": [ev1_id],
                        "already_applied_event_ids": [],
                        "merged_event_ids": [ev2_id],
                        "proof_refs": {},
                    },
                    "unlink_status": "pending_unlink",
                    "unlinked_at": None,
                }

            # 1. Replace temp with valid subset between initial receipt match and resume_plan.
            target.write_bytes(merged_bytes)
            r_swap = meta / "r3-f4-swap.receipt.json"
            r_swap.write_text(json.dumps(_valid_pending_receipt(), indent=2), encoding="utf-8")
            orig_parse = pfr.parse_strict_paper_outbox_file
            swapped = {"done": False}

            def _swap_after_target_resume_parse(path: Path) -> Dict[str, Any]:
                out = orig_parse(path)
                if not swapped["done"] and Path(path) == target:
                    swapped["done"] = True
                    temp.write_bytes(subset_bytes)
                    os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                return out

            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_swap_after_target_resume_parse):
                res_swap = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_swap,
                    operator_authorization=OP_AUTH,
                    now_ns=FIXED_NOW_NS,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_swap["status"], "blocked")
            self.assertIn("resume_temp_mismatch", res_swap["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), subset_bytes)
            self.assertEqual(json.loads(r_swap.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 2. Pending receipt stripped of required audit fields MUST NOT resume or finalize.
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            stripped = _valid_pending_receipt()
            for key in ("event_summary", "operator_authorization", "action", "target_before"):
                stripped.pop(key, None)
            r_strip = meta / "r3-f4-stripped.receipt.json"
            r_strip.write_text(json.dumps(stripped, indent=2), encoding="utf-8")
            res_strip_resume = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_strip,
                operator_authorization=OP_AUTH,
                now_ns=FIXED_NOW_NS,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_strip_resume["status"], "blocked")
            self.assertIn("receipt_path_conflict", res_strip_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(r_strip.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # Absent-temp finalize also rejects the stripped receipt.
            temp.unlink()
            res_strip_absent = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_strip,
                operator_authorization=OP_AUTH,
                now_ns=FIXED_NOW_NS,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_strip_absent["status"], "blocked")
            self.assertIn("receipt_path_conflict", res_strip_absent["blocking_reasons"])
            self.assertEqual(json.loads(r_strip.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_pr9532_r4_finding1_pwrite_staging_same_len_aborts_before_replace(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r4-f1"
            temp, target, target_state, _temp_state = self._build_binding_files(root, bid)
            orig_temp = temp.read_bytes()

            # Add a unique pending event on an independent journey to target (not present in temp)
            # so temp's ev2 on ev1's journey remains cleanly mergeable via merge_and_unlink.
            unique_note = "unique-target-only-event-payload"
            ev_tgt = _make_event(note=unique_note)
            target_with_unique = deepcopy(target_state)
            target_with_unique["pending"].append(
                {
                    "admission_no": target_with_unique["next_admission_no"],
                    "journey_id": ev_tgt[1],
                    "event_id": ev_tgt[0]["event_id"],
                    "sequence_no": ev_tgt[2]["sequence_no"],
                    "payload": ev_tgt[0],
                }
            )
            target_with_unique["next_admission_no"] += 1
            target_with_unique["chains"][ev_tgt[1]] = ev_tgt[2]
            orig_target = json.dumps(target_with_unique, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(orig_target)

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            receipt_path = meta / "r4-f1.receipt.json"

            # Same-length 1-byte os.pwrite inside the unique target note during first staging fsync.
            needle = unique_note.encode("utf-8")
            orig_fsync = os.fsync
            armed = {"done": False}

            def _fsync_with_pwrite_flip(fd: int) -> None:
                if not armed["done"]:
                    armed["done"] = True
                    st_info = os.fstat(fd)
                    # Find our staging file matching this inode and locate the note byte offset.
                    for cand in root.iterdir():
                        try:
                            cst = os.lstat(cand)
                        except OSError:
                            continue
                        if (cst.st_dev, cst.st_ino) == (st_info.st_dev, st_info.st_ino):
                            data = cand.read_bytes()
                            pos = data.find(needle)
                            self.assertGreaterEqual(pos, 0)
                            os.pwrite(fd, b"X", pos)
                            break
                orig_fsync(fd)

            with patch.object(pfr.os, "fsync", side_effect=_fsync_with_pwrite_flip):
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_path),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertEqual(out["status"], "blocked")
            self.assertIn("staging_changed_before_replace", out["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(receipt_path.exists())
            staging_leftovers = [
                p for p in root.iterdir()
                if p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
            ]
            self.assertEqual(staging_leftovers, [])

            # Receipt finalize staging 1-byte same-length os.pwrite during fsync aborts before os.replace.
            fin_receipt = meta / "r4-f1-fin.receipt.json"
            fin_obj = {
                "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                "operator_authorization": OP_AUTH,
                "reconciled_at": "2026-12-30T06:22:37Z",
                "action": "unlink_only_all_accounted",
                "temp_path": str(temp),
                "target_path": str(target),
                "age_seconds": HOSTED_AGE_SECONDS,
                "binding_protection": {
                    "eligible": True,
                    "status": "verified_retired",
                    "binding_id": bid,
                    "state_filename": _binding_state_filename(bid),
                },
                "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                "target_after": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest(), "pending_count": 2},
                "event_summary": {
                    "temp_pending_count": 2,
                    "target_pending_count": 2,
                    "already_in_target_count": 2,
                    "already_applied_in_telemetry_count": 0,
                    "already_applied_by_proof_count": 0,
                    "merged_count": 0,
                    "blocked_count": 0,
                    "already_in_target_event_ids": [r["event_id"] for r in target_with_unique["pending"]],
                    "already_applied_event_ids": [],
                    "merged_event_ids": [],
                    "proof_refs": {},
                },
                "unlink_status": "pending_unlink",
                "unlinked_at": None,
            }
            orig_fin_bytes = (json.dumps(fin_obj, indent=2, sort_keys=True) + "\n").encode("utf-8")
            fin_receipt.write_bytes(orig_fin_bytes)
            fin_sig = pfr.PaperFleetReconciler._lstat_file_state(fin_receipt)[1]
            self.assertIsNotNone(fin_sig)
            updated_fin = deepcopy(fin_obj)
            updated_fin["unlink_status"] = "unlinked"
            updated_fin["unlinked_at"] = "2026-12-30T06:25:00Z"

            fin_armed = {"done": False}
            auth_needle = OP_AUTH.encode("utf-8")

            def _fsync_receipt_pwrite(fd: int) -> None:
                if not fin_armed["done"]:
                    fin_armed["done"] = True
                    st_info = os.fstat(fd)
                    for cand in meta.iterdir():
                        try:
                            cst = os.lstat(cand)
                        except OSError:
                            continue
                        if (cst.st_dev, cst.st_ino) == (st_info.st_dev, st_info.st_ino):
                            data = cand.read_bytes()
                            pos = data.find(auth_needle)
                            self.assertGreaterEqual(pos, 0)
                            os.pwrite(fd, b"Z", pos)
                            break
                orig_fsync(fd)

            with patch.object(pfr.os, "fsync", side_effect=_fsync_receipt_pwrite):
                ok_fin, fin_code, _fin_err = pfr._finalize_receipt_conditional(
                    fin_receipt,
                    updated_fin,
                    fin_sig,
                    hashlib.sha256(orig_fin_bytes).hexdigest(),
                )
            self.assertFalse(ok_fin)
            self.assertEqual(fin_code, "receipt_finalize_failed")
            self.assertEqual(fin_receipt.read_bytes(), orig_fin_bytes)
            rec_leftovers = [
                p for p in meta.iterdir()
                if p.name.startswith(f".{fin_receipt.name}.") and p.name.endswith(".tmp")
            ]
            self.assertEqual(rec_leftovers, [])

    def test_pr9532_r4_finding2_17mb_retired_to_paused_during_target_reread_before_unlink(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r4-f2"
            temp, target, _target_state, _temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            receipt_path = meta / "r4-f2.receipt.json"

            orig_verify_target = pfr._verify_target_before_unlink
            flipped = {"done": False}

            def _verify_then_pause(*args: Any, **kwargs: Any):
                res = orig_verify_target(*args, **kwargs)
                if not flipped["done"]:
                    flipped["done"] = True
                    self._write_json(
                        desired_file,
                        {"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]},
                    )
                return res

            # 1. First apply: retired -> paused during _verify_target_before_unlink must preserve temp & pending_unlink.
            with patch.object(pfr, "_verify_target_before_unlink", side_effect=_verify_then_pause):
                rc1, out1 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_path),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc1, 1)
            self.assertEqual(out1["status"], "blocked")
            self.assertIn("protected_paused_binding", out1["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            rec1 = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(rec1["unlink_status"], "pending_unlink")

            # 2. Resume pending_unlink: same retired -> paused flip during _verify_target_before_unlink must preserve temp & pending_unlink.
            self._write_json(
                desired_file,
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            flipped["done"] = False
            with patch.object(pfr, "_verify_target_before_unlink", side_effect=_verify_then_pause):
                rc2, out2 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_path),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc2, 1)
            self.assertEqual(out2["status"], "blocked")
            self.assertIn("protected_paused_binding", out2["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            rec2 = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(rec2["unlink_status"], "pending_unlink")

    def test_pr9532_r4_finding3_applied_events_whitespace_proof_ref_and_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r4-f3"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            orig_temp = temp.read_bytes()
            ev1_rec, ev2_rec = temp_state["pending"][0], temp_state["pending"][1]
            target_acked = deepcopy(temp_state)
            target_acked["pending"] = []
            target.write_text(json.dumps(target_acked, sort_keys=True), encoding="utf-8")

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # Reject whitespace-only, empty, non-string, and surrounding-whitespace proof_ref values.
            for idx, bad_ref in enumerate(("   ", "", None, 123, "  ref  ")):
                proof_file = self._write_json(
                    meta / f"bad-ref-{idx}.json",
                    {
                        "complete": True,
                        "events": [
                            {"event_id": ev1_rec["event_id"], "status": "applied"},
                            {"event_id": ev2_rec["event_id"], "status": "applied", "proof_ref": bad_ref},
                        ],
                    },
                )
                rpath = meta / f"bad-ref-{idx}.receipt.json"
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rpath),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(proof_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc, 1, repr(bad_ref))
                self.assertIn("input_load_error", out["blocking_reasons"], repr(bad_ref))
                self.assertTrue(temp.exists(), repr(bad_ref))
                self.assertEqual(temp.read_bytes(), orig_temp, repr(bad_ref))
                self.assertFalse(rpath.exists(), repr(bad_ref))

            # Positive case: valid stripped proof_ref applies cleanly and exact-args rerun succeeds idempotently.
            good_proof = self._write_json(
                meta / "good-ref.json",
                {
                    "complete": True,
                    "events": [
                        {"event_id": ev1_rec["event_id"], "status": "applied"},
                        {"event_id": ev2_rec["event_id"], "status": "applied", "proof_ref": "audit:ev2"},
                    ],
                },
            )
            good_receipt = meta / "good-ref.receipt.json"
            cli_args = [
                "--state-root", str(root),
                "--temp-path", str(temp),
                "--apply",
                "--operator-authorization", OP_AUTH,
                "--receipt-path", str(good_receipt),
                "--desired-state-file", str(desired_file),
                "--fleet-state-file", str(fleet_file),
                "--applied-events-file", str(good_proof),
                "--now-epoch", str(FIXED_NOW_EPOCH),
            ]
            rc_ok, out_ok = _run_cli(cli_args)
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertFalse(temp.exists())
            rec_data = json.loads(good_receipt.read_text(encoding="utf-8"))
            self.assertEqual(rec_data["event_summary"]["proof_refs"][ev2_rec["event_id"]], "audit:ev2")

            rc_rerun, out_rerun = _run_cli(cli_args)
            self.assertEqual(rc_rerun, 0)
            self.assertEqual(out_rerun["results"][0]["status"], "already_reconciled")

    def test_pr9532_r5_finding1_17mb_binding_mismatch_in_http_and_file_proofs(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r5-f1"
            temp, target, target_state, temp_state = self._build_binding_files(root, bid)

            # Set binding_id and runtime_binding_id on ev2 and re-pad to exact #9517 sizes.
            ev2_rec = temp_state["pending"][1]
            ev2_rec["payload"]["binding_id"] = bid
            ev2_rec["payload"]["runtime_binding_id"] = bid
            raw_target = _pad_state_to_exact_bytes(target_state, HOSTED_TARGET_BYTES, record_index=0)
            raw_temp = _pad_state_to_exact_bytes(temp_state, HOSTED_TEMP_BYTES, record_index=1)
            target.write_bytes(raw_target)
            temp.write_bytes(raw_temp)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            temp_state = json.loads(raw_temp.decode("utf-8"))
            ev2_rec = temp_state["pending"][1]

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # HTTP 200 returns same payload with binding_id & runtime_binding_id swapped to other-binding.
            spoofed_ev2 = deepcopy(ev2_rec["payload"])
            spoofed_ev2["binding_id"] = "other-binding"
            spoofed_ev2["runtime_binding_id"] = "other-binding"
            spoofed_ev2["status"] = "applied"
            r_http = meta / "r5-f1-http.receipt.json"
            with _MockTelemetryServer({ev2_rec["event_id"]: spoofed_ev2}) as srv:
                rc_http, out_http = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(r_http),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_http, 1)
            self.assertEqual(out_http["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", out_http["results"][0]["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertFalse(r_http.exists())

            # Small sample --applied-events-file with other-binding also blocks and preserves both files.
            small_temp, small_target, _st_tgt, st_tmp = self._build_binding_files(root, "rb-pr9532-r5-f1-sm")
            sm_bid = "rb-pr9532-r5-f1-sm"
            st_tmp["pending"][1]["payload"]["binding_id"] = sm_bid
            st_tmp["pending"][1]["payload"]["runtime_binding_id"] = sm_bid
            sm_raw_temp = json.dumps(st_tmp, sort_keys=True, allow_nan=False).encode("utf-8")
            sm_raw_target = small_target.read_bytes()
            small_temp.write_bytes(sm_raw_temp)
            os.utime(small_temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            sm_des = self._write_json(
                meta / "sm-desired.json",
                {"bindings": [], "excluded": [{"binding_id": sm_bid, "status": "retired"}]},
            )
            sm_spoof = deepcopy(st_tmp["pending"][1]["payload"])
            sm_spoof["binding_id"] = "other-binding"
            sm_spoof["runtime_binding_id"] = "other-binding"
            sm_spoof["status"] = "applied"
            sm_proof_file = self._write_json(meta / "sm-proof.json", {"complete": True, "events": [sm_spoof]})
            r_file = meta / "r5-f1-file.receipt.json"
            rc_file, out_file = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(small_temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(r_file),
                    "--desired-state-file", str(sm_des),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(sm_proof_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_file, 1)
            self.assertEqual(out_file["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", out_file["results"][0]["blocking_reasons"])
            self.assertEqual(small_temp.read_bytes(), sm_raw_temp)
            self.assertEqual(small_target.read_bytes(), sm_raw_target)
            self.assertFalse(r_file.exists())

            # Positive control: matching binding_id and runtime_binding_id succeeds.
            good_ev = deepcopy(st_tmp["pending"][1]["payload"])
            good_ev["status"] = "applied"
            good_proof = self._write_json(meta / "sm-good.json", {"complete": True, "events": [good_ev]})
            r_good = meta / "r5-f1-good.receipt.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(small_temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(r_good),
                    "--desired-state-file", str(sm_des),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(good_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertFalse(small_temp.exists())

    def test_pr9532_r5_finding2_rejects_dual_protection_sources(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r5-f2"
            temp, target, _target_state, _temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_temp = temp.read_bytes()
            raw_target = target.read_bytes()

            retired_desired = self._write_json(
                meta / "desired-retired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            empty_fleet = self._write_json(meta / "fleet-empty.json", {"workers": []})
            paused_body = json.dumps(
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]}
            ).encode("utf-8")
            running_body = json.dumps(
                {"workers": [{"binding_id": bid, "status": "running"}]}
            ).encode("utf-8")

            routes = {
                "/api/runtime-fleet/desired-state?stage=paper&include_excluded=true": paused_body,
                "/api/fleet/state": running_body,
            }
            with _MockRawJsonServer(routes) as srv:
                # Dual desired-state sources (retired file + paused URL): dry-run and apply reject rc=2.
                for apply_flag in ([], ["--apply", "--operator-authorization", OP_AUTH, "--receipt-path", str(meta / "r-dual-d.json")]):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--desired-state-file", str(retired_desired),
                            "--runtime-manager-url", srv.url,
                            "--fleet-state-file", str(empty_fleet),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                            *apply_flag,
                        ]
                    )
                    self.assertEqual(rc, 2)
                    self.assertEqual(out["status"], "error")
                    self.assertIn("conflicting_protection_sources", out["blocking_reasons"])
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertEqual(target.read_bytes(), raw_target)
                self.assertFalse((meta / "r-dual-d.json").exists())

                # Dual fleet-state sources (empty file + running URL): dry-run and apply reject rc=2.
                for apply_flag in ([], ["--apply", "--operator-authorization", OP_AUTH, "--receipt-path", str(meta / "r-dual-f.json")]):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--desired-state-file", str(retired_desired),
                            "--fleet-state-file", str(empty_fleet),
                            "--reconciler-url", srv.url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                            *apply_flag,
                        ]
                    )
                    self.assertEqual(rc, 2)
                    self.assertEqual(out["status"], "error")
                    self.assertIn("conflicting_protection_sources", out["blocking_reasons"])
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertEqual(target.read_bytes(), raw_target)
                self.assertFalse((meta / "r-dual-f.json").exists())

                # Single URL controls still block properly.
                rc_rm, out_rm = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "r-rm.json"),
                        "--runtime-manager-url", srv.url,
                        "--fleet-state-file", str(empty_fleet),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_rm, 1)
                self.assertIn("protected_paused_binding", out_rm["results"][0]["blocking_reasons"])

                rc_rec, out_rec = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(meta / "r-rec.json"),
                        "--desired-state-file", str(retired_desired),
                        "--reconciler-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_rec, 1)
                self.assertIn("protected_active_worker", out_rec["results"][0]["blocking_reasons"])

                # Direct helper checks reject dual sources.
                ns_d = cli._build_parser().parse_args(
                    ["--desired-state-file", str(retired_desired), "--runtime-manager-url", srv.url]
                )
                self.assertIsNone(cli._load_desired_state(ns_d)[0])
                self.assertIn("conflicting dual", cli._load_desired_state(ns_d)[1] or "")
                ns_f = cli._build_parser().parse_args(
                    ["--fleet-state-file", str(empty_fleet), "--reconciler-url", srv.url]
                )
                self.assertIsNone(cli._load_fleet_state(ns_f)[0])
                self.assertIn("conflicting dual", cli._load_fleet_state(ns_f)[1] or "")

    def test_pr9532_r5_finding3_cli_preserves_admitted_batches_when_all_applied(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        for mode in ("http", "file"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                bid = f"rb-pr9532-r5-f3-{mode}"
                target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
                temp = root / f"{target.name}.deadbeef.tmp"

                ev1 = _make_event(note="base-event")
                ob_target = LifecycleTelemetryOutbox(target)
                ob_target.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
                target_state = json.loads(target.read_text(encoding="utf-8"))
                orig_target = target.read_bytes()

                temp.write_bytes(orig_target)
                ev2 = _make_event(note="batch-fill-123", prior=target_state["pending"][0])
                batch_item = {"payload": ev2[0], "journey_id": ev2[1], "checkpoint": ev2[2]}
                LifecycleTelemetryOutbox(temp).admit_many([batch_item], batch_id="fill-123")
                orig_temp = temp.read_bytes()
                os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))

                desired_file = self._write_json(
                    meta / "desired.json",
                    {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
                )
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                receipt_path = meta / "r5-f3.receipt.json"
                ev2_proof = {**deepcopy(ev2[0]), "status": "applied"}

                def _invoke(extra_args: List[str], *, apply: bool) -> tuple[int, Dict[str, Any]]:
                    argv = [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                        *extra_args,
                    ]
                    if apply:
                        argv.extend(["--apply", "--operator-authorization", OP_AUTH, "--receipt-path", str(receipt_path)])
                    return _run_cli(argv)

                if mode == "http":
                    with _MockTelemetryServer({ev2[0]["event_id"]: ev2_proof}) as srv:
                        proof_args = ["--telemetry-url", srv.url]
                        rc_dry, out_dry = _invoke(proof_args, apply=False)
                        self.assertEqual(rc_dry, 0)
                        self.assertEqual(out_dry["results"][0]["action"], "merge_and_unlink")
                        self.assertEqual(out_dry["results"][0]["event_summary"]["merged_count"], 0)
                        self.assertEqual(out_dry["results"][0]["event_summary"]["merged_admitted_batches"], ["fill-123"])
                        self.assertEqual(target.read_bytes(), orig_target)
                        self.assertEqual(temp.read_bytes(), orig_temp)

                        # Protection flip before replace preserves both temp and target.
                        orig_refresh = pfr._refresh_binding_protection
                        calls = {"n": 0}

                        def _flip_on_replace(*args: Any, **kwargs: Any):
                            calls["n"] += 1
                            if calls["n"] == 2:
                                return (
                                    False,
                                    {"eligible": False, "status": "protected_paused_binding", "binding_id": bid},
                                    "protected_paused_binding",
                                    "paused",
                                )
                            return orig_refresh(*args, **kwargs)

                        with patch.object(pfr, "_refresh_binding_protection", side_effect=_flip_on_replace):
                            rc_blk, out_blk = _invoke(proof_args, apply=True)
                        self.assertEqual(rc_blk, 1)
                        self.assertIn("protected_paused_binding", out_blk["results"][0]["blocking_reasons"])
                        self.assertEqual(temp.read_bytes(), orig_temp)
                        self.assertEqual(target.read_bytes(), orig_target)
                        self.assertFalse(receipt_path.exists())

                        rc_ok, out_ok = _invoke(proof_args, apply=True)
                        rc_rerun, out_rerun = _invoke(proof_args, apply=True)
                else:
                    proof_file = self._write_json(meta / "proof.json", {"complete": True, "events": [ev2_proof]})
                    proof_args = ["--applied-events-file", str(proof_file)]
                    rc_dry, out_dry = _invoke(proof_args, apply=False)
                    self.assertEqual(rc_dry, 0)
                    self.assertEqual(out_dry["results"][0]["action"], "merge_and_unlink")
                    self.assertEqual(out_dry["results"][0]["event_summary"]["merged_admitted_batches"], ["fill-123"])
                    rc_ok, out_ok = _invoke(proof_args, apply=True)
                    rc_rerun, out_rerun = _invoke(proof_args, apply=True)

                self.assertEqual(rc_ok, 0)
                self.assertEqual(out_ok["status"], "reconciled")
                self.assertEqual(out_ok["results"][0]["action"], "merge_and_unlink")
                self.assertFalse(temp.exists())
                updated_target = json.loads(target.read_text(encoding="utf-8"))
                self.assertIn("fill-123", updated_target.get("admitted_batches", []))
                self.assertEqual(len(updated_target["pending"]), 1)

                # Replaying identical admit_many on target MUST keep pending length at 1 (not 2).
                replayed = LifecycleTelemetryOutbox(target)
                replayed.admit_many([batch_item], batch_id="fill-123")
                self.assertEqual(len(replayed.pending()), 1)

                self.assertEqual(rc_rerun, 0)
                self.assertEqual(out_rerun["results"][0]["status"], "already_reconciled")

    def test_pr9532_r6_finding1_17mb_event_content_mismatch_http_and_file(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r6-f1"
            temp, target, target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )

            ev2_rec = temp_state["pending"][1]
            ev2_rec["payload"]["event_type"] = "paper_fill_simulated"
            ev2_rec["payload"]["metrics"] = {"qty": 10}
            ev2_rec["payload"]["metadata"] = {"symbol": "AAPL"}
            raw_target = target.read_bytes()
            raw_temp = _pad_state_to_exact_bytes(temp_state, HOSTED_TEMP_BYTES, record_index=1)
            temp.write_bytes(raw_temp)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            temp_state = json.loads(raw_temp.decode("utf-8"))
            ev2_rec = temp_state["pending"][1]

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # Exact 17 MB HTTP 200 copy differing ONLY in event_type (no payload_sha256).
            bad_http_ev2 = deepcopy(ev2_rec["payload"])
            bad_http_ev2["event_type"] = "order_rejection"
            r_http = meta / "r6-f1-http.receipt.json"
            with _MockTelemetryServer({ev2_rec["event_id"]: bad_http_ev2}) as srv:
                rc_dry, out_dry = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_app, out_app = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(r_http),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_dry, 0)
            self.assertEqual(out_dry["status"], "dry_run_blocked")
            self.assertIn("telemetry_event_identity_mismatch", out_dry["results"][0]["blocking_reasons"])
            self.assertEqual(rc_app, 1)
            self.assertEqual(out_app["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", out_app["results"][0]["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertFalse(r_http.exists())

            # Small fixture file proof mismatches on event_type, causal_parent_id, metrics, metadata.
            sm_temp, sm_target, _sm_tgt_st, sm_tmp_st = self._build_binding_files(root, "rb-pr9532-r6-f1-sm")
            sm_bid = "rb-pr9532-r6-f1-sm"
            sm_tmp_st["pending"][1]["payload"]["event_type"] = "paper_fill_simulated"
            sm_tmp_st["pending"][1]["payload"]["metrics"] = {"qty": 10}
            sm_tmp_st["pending"][1]["payload"]["metadata"] = {"symbol": "AAPL"}
            sm_raw_temp = json.dumps(sm_tmp_st, sort_keys=True, allow_nan=False).encode("utf-8")
            sm_raw_target = sm_target.read_bytes()
            sm_temp.write_bytes(sm_raw_temp)
            os.utime(sm_temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            sm_des = self._write_json(
                meta / "sm-desired.json",
                {"bindings": [], "excluded": [{"binding_id": sm_bid, "status": "retired"}]},
            )
            sm_ev2 = sm_tmp_st["pending"][1]["payload"]
            bad_variants = [
                ("event_type", {**deepcopy(sm_ev2), "event_type": "order_rejection", "status": "applied"}),
                ("causal_parent_id", {**deepcopy(sm_ev2), "causal_parent_id": str(uuid.uuid4()), "status": "applied"}),
                ("metrics", {**deepcopy(sm_ev2), "metrics": {"qty": 99}, "status": "applied"}),
                ("metadata", {**deepcopy(sm_ev2), "metadata": {"symbol": "MSFT"}, "status": "applied"}),
            ]
            for label, bad_entry in bad_variants:
                pf = self._write_json(meta / f"sm-bad-{label}.json", {"complete": True, "events": [bad_entry]})
                rp = meta / f"sm-bad-{label}.receipt.json"
                rc_f, out_f = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(sm_temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(sm_des),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_f, 1, label)
                self.assertIn("telemetry_event_identity_mismatch", out_f["results"][0]["blocking_reasons"], label)
                self.assertEqual(sm_temp.read_bytes(), sm_raw_temp, label)
                self.assertEqual(sm_target.read_bytes(), sm_raw_target, label)
                self.assertFalse(rp.exists(), label)

            # Positive control: exact HTTP 200 payload (plus owner integer ingested_seq) succeeds.
            good_http_ev2 = {**deepcopy(ev2_rec["payload"]), "ingested_seq": 7}
            r_ok = meta / "r6-f1-ok.receipt.json"
            with _MockTelemetryServer({ev2_rec["event_id"]: good_http_ev2}) as srv:
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(r_ok),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), raw_target)

    def test_pr9532_r6_finding2_rejects_dual_applied_proof_sources(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r6-f2"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            raw_temp = temp.read_bytes()
            raw_target = target.read_bytes()
            ev2_rec = temp_state["pending"][1]

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            pos_file = self._write_json(
                meta / "pos-applied.json",
                {"complete": True, "events": [{**deepcopy(ev2_rec["payload"]), "status": "applied"}]},
            )
            neg_ev2 = {"event_id": ev2_rec["event_id"], "status": "not_found", "applied": False}
            r_dual = meta / "dual.receipt.json"

            with _MockTelemetryServer({ev2_rec["event_id"]: neg_ev2}) as srv:
                for apply_flags in ([], ["--apply", "--operator-authorization", OP_AUTH, "--receipt-path", str(r_dual)]):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--applied-events-file", str(pos_file),
                            "--telemetry-url", srv.url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                            *apply_flags,
                        ]
                    )
                    self.assertEqual(rc, 2)
                    self.assertEqual(out["status"], "error")
                    self.assertIn("conflicting_proof_sources", out["blocking_reasons"])
                    self.assertEqual(srv.requested_paths, [])
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertEqual(target.read_bytes(), raw_target)
                self.assertFalse(r_dual.exists())

                # Direct helper checks reject dual sources and empty strings.
                ns_dual = cli._build_parser().parse_args(
                    ["--applied-events-file", str(pos_file), "--telemetry-url", srv.url]
                )
                self.assertIsNone(cli._build_applied_event_checker(ns_dual)[0])
                self.assertIn("conflicting dual", cli._build_applied_event_checker(ns_dual)[1] or "")
                ns_empty_f = cli._build_parser().parse_args(["--applied-events-file", "   "])
                self.assertIsNone(cli._build_applied_event_checker(ns_empty_f)[0])
                ns_empty_u = cli._build_parser().parse_args(["--telemetry-url", "   "])
                self.assertIsNone(cli._build_applied_event_checker(ns_empty_u)[0])

            # Single-source positive control succeeds cleanly.
            r_ok = meta / "single-ok.receipt.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(r_ok),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(pos_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertFalse(temp.exists())

    def test_pr9532_r6_finding3_strict_owner_404_telemetry_event_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r6-f3"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            target_acked = deepcopy(temp_state)
            target_acked["pending"] = []
            raw_target = json.dumps(target_acked, sort_keys=True, allow_nan=False).encode("utf-8")
            raw_temp = temp.read_bytes()
            target.write_bytes(raw_target)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # status_override=404 returns {"error":"unavailable"} -> MUST block without requeue.
            r_unavail = meta / "unavail.receipt.json"
            with _MockTelemetryServer({}, status_override=404) as srv:
                rc_dry, out_dry = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_app, out_app = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(r_unavail),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_dry, 0)
            self.assertEqual(out_dry["status"], "dry_run_blocked")
            self.assertIn("telemetry_verification_error", out_dry["results"][0]["blocking_reasons"])
            self.assertEqual(rc_app, 1)
            self.assertIn("telemetry_verification_error", out_app["results"][0]["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertFalse(r_unavail.exists())

            # Additional non-owner / malformed 404 bodies MUST block.
            class _Raw404Server:
                def __init__(self, body: bytes) -> None:
                    self.body = body

                    class Handler(BaseHTTPRequestHandler):
                        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                            return

                        def do_GET(self) -> None:  # noqa: N802
                            self.send_response(404)
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            if body:
                                self.wfile.write(body)

                    self.server = HTTPServer(("127.0.0.1", 0), Handler)
                    self.url = f"http://127.0.0.1:{self.server.server_port}"
                    self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

                def __enter__(self):
                    self._thread.start()
                    return self

                def __exit__(self, *args: Any) -> None:
                    self.server.shutdown()
                    self.server.server_close()

            bad_404_bodies = [
                ("generic_not_found", b'{"error":"not_found"}'),
                ("empty", b""),
                ("html", b"<html>404 Not Found</html>"),
                (
                    "dup_key",
                    b'{"error":{"code":"OTHER","code":"TELEMETRY_EVENT_NOT_FOUND","message":"No accepted telemetry event for x"}}',
                ),
                (
                    "wrong_event_id",
                    json.dumps(
                        {
                            "error": {
                                "code": "TELEMETRY_EVENT_NOT_FOUND",
                                "message": "No accepted telemetry event for wrong-event-id",
                            }
                        }
                    ).encode("utf-8"),
                ),
                (
                    "durable_order_invalid",
                    json.dumps(
                        {"error": {"code": "DURABLE_ORDER_INVALID", "reason": "tenant_mismatch"}}
                    ).encode("utf-8"),
                ),
            ]
            for label, body in bad_404_bodies:
                rp = meta / f"bad404-{label}.receipt.json"
                with _Raw404Server(body) as srv:
                    rc_b, out_b = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--telemetry-url", srv.url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(rc_b, 1, label)
                self.assertIn("telemetry_verification_error", out_b["results"][0]["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertFalse(rp.exists(), label)

            # Positive control: strict owner 404 TELEMETRY_EVENT_NOT_FOUND merges an unapplied event.
            bid_ok = "rb-pr9532-r6-f3-ok"
            t_ok = root / f"{_binding_state_filename(bid_ok)}.lifecycle-outbox.json"
            p_ok = root / f"{t_ok.name}.01020304.tmp"
            LifecycleTelemetryOutbox(t_ok).verify_writable()
            ev_new = _make_event(note="genuine-unapplied")
            LifecycleTelemetryOutbox(p_ok).admit(payload=ev_new[0], journey_id=ev_new[1], checkpoint=ev_new[2])
            os.utime(p_ok, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            des_ok = self._write_json(
                meta / "des-ok.json",
                {"bindings": [], "excluded": [{"binding_id": bid_ok, "status": "retired"}]},
            )
            r_ok = meta / "ok404.receipt.json"
            with _MockTelemetryServer({}) as srv:
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(p_ok),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(r_ok),
                        "--desired-state-file", str(des_ok),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["results"][0]["action"], "merge_and_unlink")
            self.assertEqual([r["event_id"] for r in LifecycleTelemetryOutbox(t_ok).pending()], [ev_new[0]["event_id"]])
            self.assertFalse(p_ok.exists())

    def test_pr9532_r6_finding4_contradictory_snapshot_counts_initial_and_refresh(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r6-f4"
            temp, target, _target_state, _temp_state = self._build_binding_files(root, bid)
            raw_temp = temp.read_bytes()
            raw_target = target.read_bytes()

            good_desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "active_count": 0, "excluded_count": 1}
            good_fleet = {"workers": [], "worker_count": 0, "running_count": 0}
            desired_file = self._write_json(meta / "desired.json", good_desired)
            fleet_file = self._write_json(meta / "fleet.json", good_fleet)

            bad_fleet_cases = [
                ("both_mismatch", {"workers": [], "worker_count": 1, "running_count": 1}),
                ("worker_count_only", {"workers": [], "worker_count": 1}),
                ("running_count_only", {"workers": [], "running_count": 1}),
                ("stopped_vs_running_count", {"workers": [{"binding_id": "other", "status": "stopped"}], "worker_count": 1, "running_count": 1}),
                ("running_vs_zero_running_count", {"workers": [{"binding_id": "other", "status": "running"}], "worker_count": 1, "running_count": 0}),
                ("bool_worker_count", {"workers": [], "worker_count": False, "running_count": 0}),
            ]
            for label, bad_fleet in bad_fleet_cases:
                self._write_json(fleet_file, bad_fleet)
                self._write_json(desired_file, good_desired)
                rp = meta / f"f4-fl-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertIn("malformed_fleet_state", out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertIn("malformed_fleet_state", out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertFalse(rp.exists(), label)

            bad_desired_cases = [
                ("active_count_mismatch", {**good_desired, "active_count": 1}),
                ("excluded_count_mismatch", {**good_desired, "excluded_count": 2}),
                ("binding_count_mismatch", {**good_desired, "binding_count": 1}),
                ("bool_excluded_count", {**good_desired, "excluded_count": True}),
            ]
            self._write_json(fleet_file, good_fleet)
            for label, bad_desired in bad_desired_cases:
                self._write_json(desired_file, bad_desired)
                rp = meta / f"f4-des-{label}.receipt.json"
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_a, 1, label)
                self.assertIn("malformed_desired_state", out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertFalse(rp.exists(), label)

            # Refresh-time contradiction during apply blocks before mutation.
            self._write_json(desired_file, good_desired)
            self._write_json(fleet_file, good_fleet)
            orig_load = cli._load_fleet_state
            calls = {"n": 0}

            def _flip_fleet_counts(args: Any):
                calls["n"] += 1
                if calls["n"] >= 2:
                    return ({"workers": [], "worker_count": 1, "running_count": 1}, None)
                return orig_load(args)

            r_ref = meta / "f4-refresh.receipt.json"
            with patch.object(cli, "_load_fleet_state", side_effect=_flip_fleet_counts):
                rc_ref, out_ref = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(r_ref),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_ref, 1)
            self.assertIn("malformed_fleet_state", out_ref["results"][0]["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertFalse(r_ref.exists())

            # Consistent counts positive control succeeds.
            r_ok = meta / "f4-ok.receipt.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(r_ok),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "merge_and_unlink")
            self.assertFalse(temp.exists())

    def test_pr9532_r7_finding1_applied_events_file_root_validation_17mb(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r7-f1"
            temp, target, target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()
            ev2_id = temp_state["pending"][1]["event_id"]

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # Exact reviewer reproduction plus additional root failure/contradiction variants.
            bad_roots = [
                (
                    "reviewer_failed_export",
                    {
                        "status": "failed",
                        "verified": False,
                        "error": "unavailable",
                        "events": [{"event_id": ev2_id, "applied": True}],
                    },
                ),
                ("status_failed", {"status": "failed", "events": [{"event_id": ev2_id, "applied": True}]}),
                ("verified_false", {"verified": False, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("error_field", {"error": "unavailable", "complete": True, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("partial_true", {"partial": True, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("truncated_true", {"truncated": True, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("status_complete_false", {"status": "complete", "complete": False, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("total_count_mismatch", {"status": "ok", "complete": True, "total_count": 2, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("canary_scope", {"status": "ok", "fleet_stages": ["canary"], "events": [{"event_id": ev2_id, "applied": True}]}),
            ]
            for label, bad_payload in bad_roots:
                pf = self._write_json(meta / f"r7-f1-{label}.json", bad_payload)
                rp = meta / f"r7-f1-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "blocked", label)
                self.assertIn("input_load_error", out_d["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertEqual(out_a["status"], "blocked", label)
                self.assertIn("input_load_error", out_a["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp.exists(), label)

            # Positive control succeeds cleanly.
            good_pf = self._write_json(
                meta / "r7-f1-good.json",
                {
                    "status": "ok",
                    "verified": True,
                    "complete": True,
                    "total_count": 1,
                    "events": [{"event_id": ev2_id, "applied": True}],
                },
            )
            rp_ok = meta / "r7-f1-good.receipt.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(good_pf),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 1)

    def test_pr9532_r7_finding2_payload_source_collision_17mb(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r7-f2"
            temp, target, _target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            temp_state["pending"][1]["payload"]["source"] = "paper-original"
            raw_target = target.read_bytes()
            raw_temp = _pad_state_to_exact_bytes(temp_state, HOSTED_TEMP_BYTES, record_index=1)
            temp.write_bytes(raw_temp)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            temp_state = json.loads(raw_temp.decode("utf-8"))
            ev2_rec = temp_state["pending"][1]

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # HTTP 200 with differing source="other" or missing source MUST block.
            for label, bad_http in (
                ("source_other", {**deepcopy(ev2_rec["payload"]), "source": "other"}),
                ("source_omitted", {k: v for k, v in ev2_rec["payload"].items() if k != "source"}),
            ):
                rp = meta / f"r7-f2-{label}.receipt.json"
                with _MockTelemetryServer({ev2_rec["event_id"]: bad_http}) as srv:
                    rc_d, out_d = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--telemetry-url", srv.url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    rc_a, out_a = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--telemetry-url", srv.url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn("telemetry_event_identity_mismatch", out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertIn("telemetry_event_identity_mismatch", out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertFalse(rp.exists(), label)

            # File proof with source="other" also blocks.
            bad_pf = self._write_json(
                meta / "r7-f2-file-bad.json",
                {"complete": True, "events": [{**deepcopy(ev2_rec["payload"]), "source": "other"}]},
            )
            rp_f = meta / "r7-f2-file-bad.receipt.json"
            rc_f, out_f = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_f),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(bad_pf),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_f, 1)
            self.assertIn("telemetry_event_identity_mismatch", out_f["results"][0]["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertFalse(rp_f.exists())

            # Positive control: exact matching source="paper-original" reconciles cleanly.
            rp_ok = meta / "r7-f2-ok.receipt.json"
            with _MockTelemetryServer({ev2_rec["event_id"]: deepcopy(ev2_rec["payload"])}) as srv:
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_ok),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv.url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), raw_target)

    def test_pr9532_r7_finding3_tenant_mismatch_404_real_ingest_service_17mb(self) -> None:
        from services.telemetry.ingest_svc import TelemetryIngestService

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r7-f3"
            temp, target, _target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()
            ev2_rec = temp_state["pending"][1]

            # Real TelemetryIngestService returns event for "default" and None for "another".
            svc = TelemetryIngestService(schema={})
            svc._seen_event_ids[ev2_rec["event_id"]] = deepcopy(ev2_rec["payload"])
            self.assertIsNotNone(svc.get_accepted_event(ev2_rec["event_id"], tenant_id="default"))
            self.assertIsNone(svc.get_accepted_event(ev2_rec["event_id"], tenant_id="another"))

            seen_tenants: List[Optional[str]] = []

            class _TenantAwareHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                    return

                def do_GET(self) -> None:  # noqa: N802
                    prefix = "/api/telemetry/events/"
                    eid = urllib.parse.unquote(self.path[len(prefix):])
                    req_tenant = self.headers.get("X-Tenant-Id")
                    seen_tenants.append(req_tenant)
                    ev = svc.get_accepted_event(eid, tenant_id=req_tenant)
                    if ev is None:
                        body = json.dumps(
                            {
                                "error": {
                                    "code": "TELEMETRY_EVENT_NOT_FOUND",
                                    "message": f"No accepted telemetry event for {eid}",
                                }
                            }
                        ).encode("utf-8")
                        self.send_response(404)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    body = json.dumps(ev).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            server = HTTPServer(("127.0.0.1", 0), _TenantAwareHandler)
            srv_url = f"http://127.0.0.1:{server.server_port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                desired_file = self._write_json(
                    meta / "desired.json",
                    {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
                )
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

                # Wrong tenant "another" MUST block without requeue.
                rp_bad = meta / "r7-f3-bad.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv_url,
                        "--telemetry-tenant-id", "another",
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_bad),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv_url,
                        "--telemetry-tenant-id", "another",
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0)
                self.assertEqual(out_d["status"], "dry_run_blocked")
                self.assertIn("event_tenant_mismatch", out_d["results"][0]["blocking_reasons"])
                self.assertEqual(rc_a, 1)
                self.assertIn("event_tenant_mismatch", out_a["results"][0]["blocking_reasons"])
                self.assertEqual(temp.read_bytes(), raw_temp)
                self.assertEqual(target.read_bytes(), raw_target)
                self.assertFalse(rp_bad.exists())

                # Applied-events-file with wrong root tenant_id and complete=true MUST block.
                wrong_tenant_pf = self._write_json(
                    meta / "r7-f3-file-bad.json",
                    {"complete": True, "tenant_id": "another", "events": []},
                )
                rp_fb = meta / "r7-f3-file-bad.receipt.json"
                rc_fb, out_fb = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_fb),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(wrong_tenant_pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_fb, 1)
                self.assertIn("telemetry_verification_error", out_fb["results"][0]["blocking_reasons"])
                self.assertEqual(temp.read_bytes(), raw_temp)
                self.assertEqual(target.read_bytes(), raw_target)
                self.assertFalse(rp_fb.exists())

                # Positive control 1: omitted --telemetry-tenant-id sends event tenant "default".
                seen_tenants.clear()
                rc_dry_ok, out_dry_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv_url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_dry_ok, 0)
                self.assertEqual(out_dry_ok["status"], "dry_run_eligible")
                self.assertEqual(out_dry_ok["results"][0]["action"], "unlink_only_all_accounted")
                self.assertEqual(seen_tenants, ["default"])

                # Positive control 2: explicit --telemetry-tenant-id default accounts without requeue.
                seen_tenants.clear()
                rp_ok = meta / "r7-f3-ok.receipt.json"
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_ok),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--telemetry-url", srv_url,
                        "--telemetry-tenant-id", "default",
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_ok, 0)
                self.assertEqual(out_ok["status"], "reconciled")
                self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
                self.assertEqual(seen_tenants, ["default"])
                self.assertFalse(temp.exists())
                self.assertEqual(target.read_bytes(), raw_target)
                self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_pr9532_r7_finding4_contradictory_retirement_proof_and_non_paper_scope(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r7-f4"
            temp, target, _target_state, _temp_state = self._build_binding_files(root, bid)
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()

            retired_desired = self._write_json(
                meta / "retired_desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "fleet_stages": ["paper"]},
            )
            canary_desired = self._write_json(
                meta / "canary_desired.json",
                {"bindings": [], "excluded": [], "fleet_stages": ["canary"]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            paused_proof = self._write_json(
                meta / "paused_proof.json",
                {"binding_id": bid, "status": "paused", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"},
            )
            retired_proof = self._write_json(
                meta / "retired_proof.json",
                {"binding_id": bid, "status": "retired", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"},
            )

            for label, des_file, proof_file, expected_reason in (
                ("contradictory_paused_proof", retired_desired, paused_proof, "contradictory_retirement_proof"),
                ("canary_fleet_stages", canary_desired, retired_proof, "non_paper_scope"),
            ):
                rp = meta / f"r7-f4-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(des_file),
                        "--fleet-state-file", str(fleet_file),
                        "--retirement-proof-file", str(proof_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(des_file),
                        "--fleet-state-file", str(fleet_file),
                        "--retirement-proof-file", str(proof_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn(expected_reason, out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertIn(expected_reason, out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertFalse(rp.exists(), label)

            # Canary envelope under paper desired state blocks.
            canary_bid = "rb-pr9532-r7-f4-canary"
            canary_target = root / f"{_binding_state_filename(canary_bid)}.lifecycle-outbox.json"
            canary_temp = root / f"{canary_target.name}.deadbeef.tmp"
            canary_env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "canary"},
                producer="paper_runtime",
                now="2026-10-15T00:00:00Z",
            )
            canary_payload = {
                "event_id": canary_env["event_id"],
                "aggregate_type": "trade_journey",
                "aggregate_id": canary_env["journey_id"],
                "sequence_no": 1,
                "causal_parent_id": canary_env["causation_event_id"],
                "correlation_envelope": canary_env,
            }
            canary_cp = {"sequence_no": 1, "event_id": canary_env["event_id"], "correlation_envelope": canary_env}
            LifecycleTelemetryOutbox(canary_target).admit(payload=canary_payload, journey_id=canary_env["journey_id"], checkpoint=canary_cp)
            canary_temp.write_bytes(canary_target.read_bytes())
            os.utime(canary_temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            c_des = self._write_json(
                meta / "c_desired.json",
                {"bindings": [], "excluded": [{"binding_id": canary_bid, "status": "retired"}], "fleet_stages": ["paper"]},
            )
            rp_c = meta / "r7-f4-canary.receipt.json"
            rc_c, out_c = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(canary_temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_c),
                    "--desired-state-file", str(c_des),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_c, 1)
            self.assertIn("non_paper_scope", out_c["results"][0]["blocking_reasons"])
            self.assertTrue(canary_temp.exists())
            self.assertFalse(rp_c.exists())

            # Positive control: paper desired_state + matching retired proof reconciles.
            rp_ok = meta / "r7-f4-ok.receipt.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(retired_desired),
                    "--fleet-state-file", str(fleet_file),
                    "--retirement-proof-file", str(retired_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertFalse(temp.exists())

    def test_pr9532_r7_finding5_overflow_numbers_rejected_cli(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r7-f5"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = _make_event(note="base")
            holder = meta / "holder.json"
            LifecycleTelemetryOutbox(holder).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            base_state = json.loads(holder.read_text(encoding="utf-8"))
            base_state["pending"][0]["payload"]["metrics"] = {"price": "__PRICE_SENTINEL__"}
            template = json.dumps(base_state, sort_keys=True, allow_nan=False)
            raw_target = template.replace('"__PRICE_SENTINEL__"', "1e999").encode("utf-8")
            raw_temp = template.replace('"__PRICE_SENTINEL__"', "2e999").encode("utf-8")
            target.write_bytes(raw_target)
            temp.write_bytes(raw_temp)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            rp_bad = meta / "r7-f5-bad.receipt.json"

            rc_d, out_d = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            rc_a, out_a = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_bad),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_d, 0)
            self.assertEqual(out_d["status"], "dry_run_blocked")
            self.assertIn("temp_invalid_json", out_d["results"][0]["blocking_reasons"])
            self.assertEqual(rc_a, 1)
            self.assertIn("temp_invalid_json", out_a["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertFalse(rp_bad.exists())

            # Positive control: finite price=123.45 reconciles and outbox snapshot is healthy ("ok").
            finite_raw = template.replace('"__PRICE_SENTINEL__"', "123.45").encode("utf-8")
            target.write_bytes(finite_raw)
            temp.write_bytes(finite_raw)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            rp_ok = meta / "r7-f5-ok.receipt.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "unlink_only_identical")
            self.assertFalse(temp.exists())
            self.assertEqual(LifecycleTelemetryOutbox(target).snapshot()["status"], "ok")

    def test_pr9532_r8_finding1_truncated_applied_events_file_rejected_17mb(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r8-f1"
            temp, target, _target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()
            ev2_rec = temp_state["pending"][1]
            ev2_id = ev2_rec["event_id"]
            ev2_payload = ev2_rec["payload"]

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            truncated_4 = {
                "event_id": ev2_id,
                "aggregate_id": ev2_rec["journey_id"],
                "sequence_no": ev2_rec["sequence_no"],
                "correlation_envelope": ev2_payload["correlation_envelope"],
            }
            truncated_6_missing_note = {
                **deepcopy(truncated_4),
                "aggregate_type": ev2_payload["aggregate_type"],
                "causal_parent_id": ev2_payload["causal_parent_id"],
            }

            for label, row, expect_reason in (
                ("truncated_4_fields", truncated_4, "input_load_error"),
                ("truncated_6_missing_note", truncated_6_missing_note, "telemetry_event_identity_mismatch"),
            ):
                pf = self._write_json(
                    meta / f"r8-f1-{label}.json",
                    {"complete": True, "events": [row]},
                )
                rp = meta / f"r8-f1-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(rc_a, 1, label)
                if expect_reason == "input_load_error":
                    self.assertEqual(out_d["status"], "blocked", label)
                    self.assertIn(expect_reason, out_d["blocking_reasons"], label)
                    self.assertIn(expect_reason, out_a["blocking_reasons"], label)
                else:
                    self.assertEqual(out_d["status"], "dry_run_blocked", label)
                    self.assertIn(expect_reason, out_d["results"][0]["blocking_reasons"], label)
                    self.assertIn(expect_reason, out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertFalse(rp.exists(), label)

            # Positive control 1: explicit positive exact-ID assertion succeeds (dry-run).
            pos_explicit = self._write_json(
                meta / "r8-f1-pos-explicit.json",
                {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
            )
            rc_pe, out_pe = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(pos_explicit),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_pe, 0)
            self.assertEqual(out_pe["status"], "dry_run_eligible")
            self.assertEqual(out_pe["results"][0]["action"], "unlink_only_all_accounted")

            # Positive control 2: validated complete persisted event payload reconciles cleanly.
            pos_full = self._write_json(
                meta / "r8-f1-pos-full.json",
                {"complete": True, "events": [deepcopy(ev2_payload)]},
            )
            rp_ok = meta / "r8-f1-ok.receipt.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(pos_full),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), raw_target)

    def test_pr9532_r8_finding2_failed_or_partial_protection_evidence_rejected_17mb(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r8-f2"
            temp, target, _target_state, _temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()

            empty_desired = self._write_json(meta / "empty_desired.json", {"bindings": [], "excluded": []})
            retired_desired = self._write_json(
                meta / "retired_desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            good_fleet = self._write_json(
                meta / "good_fleet.json",
                {
                    "reconciler": "paper_fleet_reconciler",
                    "cycle_count": 1,
                    "is_leader": True,
                    "last_error": None,
                    "worker_count": 0,
                    "running_count": 0,
                    "workers": [],
                },
            )
            bad_proof = self._write_json(
                meta / "bad_proof.json",
                {
                    "binding_id": bid,
                    "status": "retired",
                    "source": "runtime-manager",
                    "verified_at": "2026-12-30T11:00:00Z",
                    "verified": False,
                    "failed": True,
                    "error": "lookup_failed",
                },
            )
            good_proof = self._write_json(
                meta / "good_proof.json",
                {
                    "binding_id": bid,
                    "status": "retired",
                    "source": "runtime-manager",
                    "verified_at": "2026-12-30T11:00:00Z",
                    "verified": True,
                },
            )

            cases = [
                ("failed_retirement_proof_empty_desired", empty_desired, good_fleet, bad_proof, "unverified_binding_status"),
                ("failed_retirement_proof_retired_desired", retired_desired, good_fleet, bad_proof, "contradictory_retirement_proof"),
                ("desired_failed", self._write_json(meta / "d_fail.json", {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "failed": True}), good_fleet, None, "malformed_desired_state"),
                ("desired_partial", self._write_json(meta / "d_part.json", {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "partial": True}), good_fleet, None, "malformed_desired_state"),
                ("desired_status_failed", self._write_json(meta / "d_st.json", {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "status": "failed"}), good_fleet, None, "malformed_desired_state"),
                ("desired_include_excluded_false", self._write_json(meta / "d_inc.json", {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "include_excluded": False}), good_fleet, None, "malformed_desired_state"),
                ("fleet_failed", retired_desired, self._write_json(meta / "f_fail.json", {"workers": [], "failed": True}), None, "malformed_fleet_state"),
                ("fleet_partial", retired_desired, self._write_json(meta / "f_part.json", {"workers": [], "partial": True}), None, "malformed_fleet_state"),
                ("fleet_last_error", retired_desired, self._write_json(meta / "f_lerr.json", {"workers": [], "last_error": "poll_failed"}), None, "malformed_fleet_state"),
                ("fleet_cycle_zero", retired_desired, self._write_json(meta / "f_cyc.json", {"workers": [], "cycle_count": 0}), None, "malformed_fleet_state"),
                ("fleet_not_leader", retired_desired, self._write_json(meta / "f_ldr.json", {"workers": [], "is_leader": False}), None, "malformed_fleet_state"),
            ]
            for label, des_f, flt_f, prf_f, expected_reason in cases:
                rp = meta / f"r8-f2-{label}.receipt.json"
                extra = ["--retirement-proof-file", str(prf_f)] if prf_f else []
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(des_f),
                        "--fleet-state-file", str(flt_f),
                        *extra,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(des_f),
                        "--fleet-state-file", str(flt_f),
                        *extra,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn(expected_reason, out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertIn(expected_reason, out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertFalse(rp.exists(), label)

            # Positive control: healthy reconciler snapshot + verified retired proof reconciles.
            rp_ok = meta / "r8-f2-ok.receipt.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(retired_desired),
                    "--fleet-state-file", str(good_fleet),
                    "--retirement-proof-file", str(good_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "merge_and_unlink")
            self.assertFalse(temp.exists())

    def test_pr9532_r8_finding3_tenant_drift_and_mixed_tenant_outbox_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r8-f3"
            temp, target, _target_state, temp_state = self._build_binding_files(root, bid)
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()
            ev2_id = temp_state["pending"][1]["event_id"]

            # Part A: Dry-run post-telemetry refresh catches metadata.tenant_id flip default -> other-x.
            def _make_des_body(tenant: str) -> bytes:
                return json.dumps(
                    {
                        "bindings": [],
                        "excluded": [
                            {
                                "binding_id": bid,
                                "status": "retired",
                                "metadata": {"tenant_id": tenant},
                            }
                        ],
                    }
                ).encode("utf-8")

            des_seq = [0]

            class _FlipDesiredHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    des_seq[0] += 1
                    tenant = "default" if des_seq[0] == 1 else "other-x"
                    body = _make_des_body(tenant)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = HTTPServer(("127.0.0.1", 0), _FlipDesiredHandler)
            srv_url = f"http://127.0.0.1:{srv.server_port}"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            proof_ev2 = self._write_json(
                meta / "ev2_applied.json",
                {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
            )
            try:
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--runtime-manager-url", srv_url,
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(proof_ev2),
                        "--telemetry-tenant-id", "default",
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0)
                self.assertEqual(out_d["status"], "dry_run_blocked")
                self.assertIn("event_tenant_mismatch", out_d["results"][0]["blocking_reasons"])

                des_seq[0] = 0
                rp_bad = meta / "r8-f3-flip.receipt.json"
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_bad),
                        "--runtime-manager-url", srv_url,
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(proof_ev2),
                        "--telemetry-tenant-id", "default",
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_a, 1)
                self.assertIn("event_tenant_mismatch", out_a["results"][0]["blocking_reasons"])
                self.assertEqual(temp.read_bytes(), raw_temp)
                self.assertEqual(target.read_bytes(), raw_target)
                self.assertFalse(rp_bad.exists())

                # Apply with flip on 3rd refresh leaves pending_unlink receipt (never unlinks, never writes other-x).
                des_seq_r = [0]

                class _FlipOnThirdHandler(BaseHTTPRequestHandler):
                    def log_message(self, format: str, *args: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        des_seq_r[0] += 1
                        tenant = "other-x" if des_seq_r[0] >= 3 else "default"
                        body = _make_des_body(tenant)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                srv3 = HTTPServer(("127.0.0.1", 0), _FlipOnThirdHandler)
                srv3_url = f"http://127.0.0.1:{srv3.server_port}"
                th3 = threading.Thread(target=srv3.serve_forever, daemon=True)
                th3.start()
                try:
                    rp_pu = meta / "r8-f3-pending.receipt.json"
                    rc_pu, out_pu = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp_pu),
                            "--runtime-manager-url", srv3_url,
                            "--fleet-state-file", str(fleet_file),
                            "--applied-events-file", str(proof_ev2),
                            "--telemetry-tenant-id", "default",
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_pu, 1)
                    self.assertIn("event_tenant_mismatch", out_pu["results"][0]["blocking_reasons"])
                    self.assertEqual(out_pu["results"][0].get("unlink_status"), "pending_unlink")
                    self.assertTrue(temp.exists())
                    self.assertEqual(
                        json.loads(rp_pu.read_text(encoding="utf-8"))["tenant_id"],
                        "default",
                    )

                    # Resume with tenant flipped to other-x MUST block before unlink.
                    des_other = self._write_json(
                        meta / "des_other.json",
                        json.loads(_make_des_body("other-x").decode("utf-8")),
                    )
                    rc_rb, out_rb = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp_pu),
                            "--desired-state-file", str(des_other),
                            "--fleet-state-file", str(fleet_file),
                            "--applied-events-file", str(proof_ev2),
                            "--telemetry-tenant-id", "default",
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_rb, 1)
                    self.assertIn("event_tenant_mismatch", out_rb["results"][0]["blocking_reasons"])
                    self.assertTrue(temp.exists())

                    # Resume with consistent tenant default succeeds and receipt records default.
                    des_def = self._write_json(
                        meta / "des_def.json",
                        json.loads(_make_des_body("default").decode("utf-8")),
                    )
                    rc_ok, out_ok = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp_pu),
                            "--desired-state-file", str(des_def),
                            "--fleet-state-file", str(fleet_file),
                            "--applied-events-file", str(proof_ev2),
                            "--telemetry-tenant-id", "default",
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_ok, 0)
                    self.assertEqual(out_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())
                    self.assertEqual(
                        json.loads(rp_pu.read_text(encoding="utf-8"))["tenant_id"],
                        "default",
                    )
                finally:
                    srv3.shutdown()
                    srv3.server_close()
            finally:
                srv.shutdown()
                srv.server_close()

            # Part B: Without explicit --telemetry-tenant-id, ev2+checkpoint other-x after ev1 default blocks.
            bid_m = "rb-pr9532-r8-f3-mixed"
            m_target = root / f"{_binding_state_filename(bid_m)}.lifecycle-outbox.json"
            m_temp = root / f"{m_target.name}.deadbeef.tmp"
            ev1 = _make_event(note="base-default")
            LifecycleTelemetryOutbox(m_target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            m_t_state = json.loads(m_target.read_text(encoding="utf-8"))
            other_env = propagate_envelope(
                ev1[0]["correlation_envelope"],
                producer="paper_runtime",
                event_id=str(uuid.uuid4()),
                event_time="2026-10-15T00:01:00Z",
            )
            other_env["tenant_id"] = "other-x"
            ev2_other_payload = {
                "event_id": other_env["event_id"],
                "aggregate_type": "trade_journey",
                "aggregate_id": ev1[1],
                "sequence_no": 2,
                "causal_parent_id": other_env["causation_event_id"],
                "correlation_envelope": other_env,
                "note": "other-tenant-ev2",
            }
            ev2_other_cp = {
                "sequence_no": 2,
                "event_id": other_env["event_id"],
                "correlation_envelope": other_env,
            }
            m_tmp_state = deepcopy(m_t_state)
            m_tmp_state["pending"].append(
                {
                    "admission_no": m_tmp_state["next_admission_no"],
                    "journey_id": ev1[1],
                    "event_id": other_env["event_id"],
                    "sequence_no": 2,
                    "payload": ev2_other_payload,
                }
            )
            m_tmp_state["next_admission_no"] += 1
            m_tmp_state["chains"][ev1[1]] = ev2_other_cp
            m_raw_target = m_target.read_bytes()
            m_raw_temp = json.dumps(m_tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            m_temp.write_bytes(m_raw_temp)
            os.utime(m_temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            m_des = self._write_json(
                meta / "m_des.json",
                {"bindings": [], "excluded": [{"binding_id": bid_m, "status": "retired"}]},
            )
            rp_m = meta / "r8-f3-mixed.receipt.json"
            rc_md, out_md = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(m_temp),
                    "--desired-state-file", str(m_des),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            rc_ma, out_ma = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(m_temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_m),
                    "--desired-state-file", str(m_des),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_md, 0)
            self.assertEqual(out_md["status"], "dry_run_blocked")
            self.assertIn("event_tenant_mismatch", out_md["results"][0]["blocking_reasons"])
            self.assertEqual(rc_ma, 1)
            self.assertIn("event_tenant_mismatch", out_ma["results"][0]["blocking_reasons"])
            self.assertEqual(m_target.read_bytes(), m_raw_target)
            self.assertEqual(m_temp.read_bytes(), m_raw_temp)
            self.assertFalse(rp_m.exists())

    def test_pr9532_r8_finding4_lossy_json_numeric_conversion_rejected_cli(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r8-f4"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = _make_event(note="base")
            holder = meta / "holder.json"
            LifecycleTelemetryOutbox(holder).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            base_state = json.loads(holder.read_text(encoding="utf-8"))
            base_state["pending"][0]["payload"]["price"] = "__PRICE_SENTINEL__"
            template = json.dumps(base_state, sort_keys=True, allow_nan=False)

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            for label, tgt_num, tmp_num in (
                ("precision_loss", "100.000000000000001", "100.000000000000002"),
                ("underflow", "1e-999", "2e-999"),
            ):
                raw_target = template.replace('"__PRICE_SENTINEL__"', tgt_num).encode("utf-8")
                raw_temp = template.replace('"__PRICE_SENTINEL__"', tmp_num).encode("utf-8")
                target.write_bytes(raw_target)
                temp.write_bytes(raw_temp)
                os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                rp_bad = meta / "receipts" / f"r8-f4-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_bad),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn("temp_invalid_json", out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertIn("temp_invalid_json", out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp_bad.exists(), label)

            # Positive control: exact IEEE-754 representable numbers reconcile cleanly.
            for ok_label, ok_num in (("exact_100_25", "100.25"), ("exact_1_plus_eps", "1.0000000000000002")):
                ok_raw = template.replace('"__PRICE_SENTINEL__"', ok_num).encode("utf-8")
                target.write_bytes(ok_raw)
                temp.write_bytes(ok_raw)
                os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                rp_ok = meta / "receipts" / ok_label / f"r8-f4-{ok_label}.receipt.json"
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_ok),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_ok, 0, ok_label)
                self.assertEqual(out_ok["status"], "reconciled", ok_label)
                self.assertFalse(temp.exists(), ok_label)
                self.assertEqual(target.read_bytes(), ok_raw, ok_label)

    def test_pr9532_r9_finding1_applied_events_file_root_tenant_and_export_health(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            apply_paper_outbox_temp_reconciliation,
        )

        def _assert_blocked_case(
            *,
            label: str,
            root: Path,
            meta: Path,
            temp: Path,
            target: Path,
            raw_target: bytes,
            raw_temp: bytes,
            desired_file: Path,
            fleet_file: Path,
            proof_data: Mapping[str, Any],
            tenant_arg: Optional[str],
            expect_load_error: bool = True,
        ) -> None:
            pf = self._write_json(meta / f"r9-f1-{label}.json", proof_data)
            rp = meta / f"r9-f1-{label}.receipt.json"
            tenant_flags = ["--telemetry-tenant-id", tenant_arg] if tenant_arg is not None else []
            rc_d, out_d = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(pf),
                    *tenant_flags,
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            rc_a, out_a = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(pf),
                    *tenant_flags,
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_d, 0, label)
            self.assertEqual(rc_a, 1, label)
            self.assertEqual(out_a["status"], "blocked", label)
            if expect_load_error:
                self.assertEqual(out_d["status"], "blocked", label)
                self.assertIn("input_load_error", out_d["blocking_reasons"], label)
                self.assertIn("input_load_error", out_a["blocking_reasons"], label)
            else:
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn("telemetry_verification_error", out_d["results"][0]["blocking_reasons"], label)
                self.assertIn("telemetry_verification_error", out_a["results"][0]["blocking_reasons"], label)
            self.assertEqual(target.read_bytes(), raw_target, label)
            self.assertEqual(temp.read_bytes(), raw_temp, label)
            self.assertFalse(rp.exists(), label)

        # Test both exact #9517-scale 17 MB fixture and small fixture.
        for scale_label, t_bytes, tmp_bytes in (
            ("17mb", HOSTED_TARGET_BYTES, HOSTED_TEMP_BYTES),
            ("small", None, None),
        ):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                bid = f"rb-pr9532-r9-f1-{scale_label}"
                temp, target, _target_state, temp_state = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=t_bytes,
                    temp_bytes=tmp_bytes,
                )
                raw_target = target.read_bytes()
                raw_temp = temp.read_bytes()
                ev2_id = temp_state["pending"][1]["event_id"]
                desired_obj = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
                fleet_obj = {"workers": []}
                desired_file = self._write_json(meta / "desired.json", desired_obj)
                fleet_file = self._write_json(meta / "fleet.json", fleet_obj)

                cases = [
                    (
                        f"{scale_label}_root_vs_meta_tenant",
                        {
                            "tenant_id": "default",
                            "metadata": {"tenant_id": "other-x"},
                            "complete": True,
                            "events": [{"event_id": ev2_id, "applied": True}],
                        },
                        "default",
                    ),
                    (
                        f"{scale_label}_meta_only_other_with_arg",
                        {
                            "metadata": {"tenant_id": "other-x"},
                            "complete": True,
                            "events": [{"event_id": ev2_id, "applied": True}],
                        },
                        "default",
                    ),
                    (
                        f"{scale_label}_meta_only_other_no_arg",
                        {
                            "metadata": {"tenant_id": "other-x"},
                            "complete": True,
                            "events": [{"event_id": ev2_id, "applied": True}],
                        },
                        None,
                    ),
                    (
                        f"{scale_label}_failures",
                        {"failures": ["timeout"], "complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                    (
                        f"{scale_label}_last_error",
                        {"last_error": "db_err", "complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                    (
                        f"{scale_label}_has_more",
                        {"has_more": True, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                    (
                        f"{scale_label}_next_cursor",
                        {"next_cursor": "p2", "complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                    (
                        f"{scale_label}_next_page_token",
                        {"next_page_token": "tok", "complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                    (
                        f"{scale_label}_more_available",
                        {"more_available": True, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                    (
                        f"{scale_label}_truncated_count",
                        {"truncated_count": 1, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                    (
                        f"{scale_label}_meta_has_more",
                        {"metadata": {"has_more": True}, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                    (
                        f"{scale_label}_incomplete_has_more",
                        {"complete": False, "has_more": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        "default",
                    ),
                ]
                for label, proof_data, tenant_arg in cases:
                    _assert_blocked_case(
                        label=label,
                        root=root,
                        meta=meta,
                        temp=temp,
                        target=target,
                        raw_target=raw_target,
                        raw_temp=raw_temp,
                        desired_file=desired_file,
                        fleet_file=fleet_file,
                        proof_data=proof_data,
                        tenant_arg=tenant_arg,
                        expect_load_error=not label.endswith("_meta_only_other_no_arg"),
                    )

                if scale_label == "small":
                    # Recovery test: pending_unlink receipt blocks when resumed with bad tenant/pagination/error.
                    rp_rec = meta / "r9-f1-resume.receipt.json"
                    # Use protection_state_provider failure on 2nd (pre-unlink) call to leave a real pending_unlink receipt.
                    p_calls = {"n": 0}

                    def _fail_second() -> Dict[str, Any]:
                        p_calls["n"] += 1
                        if p_calls["n"] >= 2:
                            return {"errors": ["simulated_pre_unlink_failure"]}
                        return {"desired_state": desired_obj, "fleet_state": fleet_obj}

                    res_pu = apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp_rec,
                        operator_authorization=OP_AUTH,
                        now_ns=int(FIXED_NOW_EPOCH * 1_000_000_000),
                        desired_state=desired_obj,
                        fleet_state=fleet_obj,
                        applied_event_checker=lambda rec: (
                            {"status": "applied", "source": "applied_events_file", "event": {"event_id": rec["event_id"], "applied": True}}
                            if rec["event_id"] == ev2_id
                            else {"status": "not_found"}
                        ),
                        protection_state_provider=_fail_second,
                        expected_tenant_id="default",
                    )
                    self.assertEqual(res_pu["status"], "blocked")
                    self.assertEqual(res_pu.get("unlink_status"), "pending_unlink")
                    self.assertTrue(temp.exists())

                    for bad_lbl, bad_proof in (
                        ("resume_meta_other", {"metadata": {"tenant_id": "other-x"}, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]}),
                        ("resume_has_more", {"has_more": True, "complete": True, "events": [{"event_id": ev2_id, "applied": True}]}),
                        ("resume_last_error", {"last_error": "err", "complete": True, "events": [{"event_id": ev2_id, "applied": True}]}),
                    ):
                        bpf = self._write_json(meta / f"{bad_lbl}.json", bad_proof)
                        rc_rb, out_rb = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(rp_rec),
                                "--desired-state-file", str(desired_file),
                                "--fleet-state-file", str(fleet_file),
                                "--applied-events-file", str(bpf),
                                "--telemetry-tenant-id", "default",
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                        self.assertEqual(rc_rb, 1, bad_lbl)
                        self.assertIn("input_load_error", out_rb["blocking_reasons"], bad_lbl)
                        self.assertTrue(temp.exists(), bad_lbl)

                    # Positive control resumes cleanly.
                    pos_proof = self._write_json(
                        meta / "r9-f1-pos.json",
                        {
                            "tenant_id": "default",
                            "metadata": {"tenant_id": "default"},
                            "complete": True,
                            "has_more": False,
                            "next_cursor": None,
                            "events": [{"event_id": ev2_id, "applied": True}],
                        },
                    )
                    rc_ok, out_ok = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp_rec),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--applied-events-file", str(pos_proof),
                            "--telemetry-tenant-id", "default",
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_ok, 0)
                    self.assertEqual(out_ok["status"], "reconciled")
                    self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
                    self.assertFalse(temp.exists())
                else:
                    # Positive control on 17 MB fixture.
                    pos_proof = self._write_json(
                        meta / "r9-f1-17mb-pos.json",
                        {
                            "tenant_id": "default",
                            "metadata": {"tenant_id": "default"},
                            "complete": True,
                            "has_more": False,
                            "next_cursor": None,
                            "events": [{"event_id": ev2_id, "applied": True}],
                        },
                    )
                    rp_ok = meta / "r9-f1-17mb-ok.receipt.json"
                    rc_d, out_d = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--applied-events-file", str(pos_proof),
                            "--telemetry-tenant-id", "default",
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_d, 0)
                    self.assertEqual(out_d["status"], "dry_run_eligible")
                    rc_ok, out_ok = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp_ok),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--applied-events-file", str(pos_proof),
                            "--telemetry-tenant-id", "default",
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_ok, 0)
                    self.assertEqual(out_ok["status"], "reconciled")
                    self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
                    self.assertFalse(temp.exists())
                    self.assertTrue(rp_ok.exists())

    def test_pr9532_r9_finding2_contradictory_retirement_and_worker_evidence_cli(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r9-f2"
            temp, target, _target_state, _temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()

            empty_desired = self._write_json(meta / "empty_desired.json", {"bindings": [], "excluded": []})
            paused_desired = self._write_json(
                meta / "paused_desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]},
            )
            retired_draining = self._write_json(
                meta / "retired_draining.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "exclusion_reason": "draining"}]},
            )
            retired_pe_draining = self._write_json(
                meta / "retired_pe_draining.json",
                {
                    "bindings": [],
                    "excluded": [
                        {
                            "binding_id": bid,
                            "status": "retired",
                            "policy_envelope": {"stage": "paper", "exclusion_reason": "draining"},
                        }
                    ],
                },
            )
            good_retired_obj = {
                "bindings": [],
                "excluded": [
                    {
                        "binding_id": bid,
                        "status": "retired",
                        "exclusion_reason": "terminal_status",
                        "policy_envelope": {
                            "stage": "paper",
                            "fleet_eligible": False,
                            "exclusion_reason": "terminal_status",
                        },
                    }
                ],
            }
            good_retired = self._write_json(meta / "good_retired.json", good_retired_obj)
            good_fleet_obj = {
                "reconciler": "paper_fleet_reconciler",
                "cycle_count": 1,
                "is_leader": True,
                "last_error": None,
                "worker_count": 1,
                "running_count": 0,
                "workers": [
                    {
                        "binding_id": bid,
                        "status": "stopped",
                        "running": False,
                        "last_error": None,
                    }
                ],
            }
            good_fleet = self._write_json(meta / "good_fleet.json", good_fleet_obj)
            worker_running_true = self._write_json(
                meta / "worker_running_true.json",
                {
                    **good_fleet_obj,
                    "workers": [{"binding_id": bid, "status": "stopped", "running": True, "last_error": None}],
                },
            )
            worker_state_running = self._write_json(
                meta / "worker_state_running.json",
                {
                    **good_fleet_obj,
                    "workers": [{"binding_id": bid, "status": "stopped", "state": "running", "last_error": None}],
                },
            )
            proof_state_paused = self._write_json(
                meta / "proof_state_paused.json",
                {
                    "binding_id": bid,
                    "status": "retired",
                    "state": "paused",
                    "source": "runtime-manager",
                    "verified_at": "2026-12-30T11:30:00Z",
                },
            )

            for label, des_f, flt_f, prf_f, expected_reason in (
                ("proof_state_paused", empty_desired, good_fleet, proof_state_paused, "unverified_binding_status"),
                ("excluded_draining", retired_draining, good_fleet, None, "malformed_desired_state"),
                ("excluded_pe_draining", retired_pe_draining, good_fleet, None, "malformed_desired_state"),
                ("worker_running_true", good_retired, worker_running_true, None, "malformed_fleet_state"),
                ("worker_state_running", good_retired, worker_state_running, None, "malformed_fleet_state"),
                ("explicit_paused_control", paused_desired, good_fleet, None, "protected_paused_binding"),
            ):
                rp = meta / f"r9-f2-{label}.receipt.json"
                extra = ["--retirement-proof-file", str(prf_f)] if prf_f else []
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(des_f),
                        "--fleet-state-file", str(flt_f),
                        *extra,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(des_f),
                        "--fleet-state-file", str(flt_f),
                        *extra,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn(expected_reason, out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertIn(expected_reason, out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp.exists(), label)

            # HTTP refresh flipping to worker.running=True on 3rd call leaves pending_unlink receipt & preserves temp.
            flt_calls = [0]

            class _FlipFleetHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    flt_calls[0] += 1
                    payload = (
                        {
                            **good_fleet_obj,
                            "workers": [{"binding_id": bid, "status": "stopped", "running": True, "last_error": None}],
                        }
                        if flt_calls[0] >= 4
                        else good_fleet_obj
                    )
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = HTTPServer(("127.0.0.1", 0), _FlipFleetHandler)
            srv_url = f"http://127.0.0.1:{srv.server_port}"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            rp_ok = meta / "r9-f2-refresh-ok.receipt.json"
            try:
                rc_pu, out_pu = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_ok),
                        "--desired-state-file", str(good_retired),
                        "--reconciler-url", srv_url,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_pu, 1)
                self.assertIn("malformed_fleet_state", out_pu["results"][0]["blocking_reasons"])
                self.assertEqual(out_pu["results"][0].get("unlink_status"), "pending_unlink")
                self.assertTrue(temp.exists())
            finally:
                srv.shutdown()
                srv.server_close()

            # Resume with draining excluded binding blocks and preserves temp.
            rc_rb, out_rb = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(retired_draining),
                    "--fleet-state-file", str(good_fleet),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_rb, 1)
            self.assertIn("malformed_desired_state", out_rb["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())

            # Clean positive control resumes and reconciles merge_and_unlink.
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(good_retired),
                    "--fleet-state-file", str(good_fleet),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "merge_and_unlink")
            self.assertFalse(temp.exists())

    def test_pr9532_r10_finding1_telemetry_scope_fields_17mb(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r10-f1"
            temp, target, _target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()
            ev2_id = temp_state["pending"][1]["event_id"]

            good_retired_obj = {
                "bindings": [],
                "excluded": [
                    {
                        "binding_id": bid,
                        "status": "retired",
                        "deployment_stage": "paper",
                        "execution_mode": "paper",
                    }
                ],
            }
            good_retired = self._write_json(meta / "good_retired.json", good_retired_obj)
            good_fleet = self._write_json(meta / "good_fleet.json", {"workers": []})

            # Proof files with non-paper deployment_stage / execution_mode at root, metadata, event, event.metadata.
            bad_proofs = (
                (
                    "root_execution_mode_live",
                    {"tenant_id": "default", "complete": True, "execution_mode": "live", "events": [{"event_id": ev2_id, "applied": True}]},
                ),
                (
                    "root_deployment_stage_canary",
                    {"tenant_id": "default", "complete": True, "deployment_stage": "canary", "events": [{"event_id": ev2_id, "applied": True}]},
                ),
                (
                    "metadata_both_live",
                    {
                        "tenant_id": "default",
                        "complete": True,
                        "metadata": {"execution_mode": "live", "deployment_stage": "live"},
                        "events": [{"event_id": ev2_id, "applied": True}],
                    },
                ),
                (
                    "metadata_deployment_stage_canary",
                    {
                        "tenant_id": "default",
                        "complete": True,
                        "metadata": {"deployment_stage": "canary"},
                        "events": [{"event_id": ev2_id, "applied": True}],
                    },
                ),
                (
                    "event_execution_mode_live",
                    {"tenant_id": "default", "complete": True, "events": [{"event_id": ev2_id, "applied": True, "execution_mode": "live"}]},
                ),
                (
                    "event_deployment_stage_canary",
                    {"tenant_id": "default", "complete": True, "events": [{"event_id": ev2_id, "applied": True, "deployment_stage": "canary"}]},
                ),
                (
                    "event_metadata_execution_mode_live",
                    {
                        "tenant_id": "default",
                        "complete": True,
                        "events": [{"event_id": ev2_id, "applied": True, "metadata": {"execution_mode": "live"}}],
                    },
                ),
            )
            for label, bad_proof in bad_proofs:
                pf = self._write_json(meta / f"r10-f1-{label}.json", bad_proof)
                rp = meta / f"r10-f1-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(good_retired),
                        "--fleet-state-file", str(good_fleet),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(good_retired),
                        "--fleet-state-file", str(good_fleet),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "blocked", label)
                self.assertIn("input_load_error", out_d["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertEqual(out_a["status"], "blocked", label)
                self.assertIn("input_load_error", out_a["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp.exists(), label)

            # Without proof: live fields on temp-only payload re-padded to exact 17,416,364 B.
            for label, fields in (
                ("payload_both_live", {"deployment_stage": "live", "execution_mode": "live"}),
                ("payload_ds_live", {"deployment_stage": "live"}),
                ("payload_em_live", {"execution_mode": "live"}),
            ):
                bad_state = deepcopy(temp_state)
                bad_state["pending"][1]["payload"].update(fields)
                bad_raw = _pad_state_to_exact_bytes(bad_state, HOSTED_TEMP_BYTES, record_index=1)
                temp.write_bytes(bad_raw)
                os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                rp = meta / f"r10-f1-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(good_retired),
                        "--fleet-state-file", str(good_fleet),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(good_retired),
                        "--fleet-state-file", str(good_fleet),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn("non_paper_scope", out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertIn("non_paper_scope", out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), bad_raw, label)
                self.assertFalse(rp.exists(), label)

            # Restore clean 17 MB temp; verify live fields on retired binding & retirement_proof block.
            temp.write_bytes(raw_temp)
            os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            retired_live = self._write_json(
                meta / "retired_live.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "deployment_stage": "live", "execution_mode": "live"}]},
            )
            retired_em_live = self._write_json(
                meta / "retired_em_live.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "execution_mode": "live"}]},
            )
            proof_em_live = self._write_json(
                meta / "proof_em_live.json",
                {"binding_id": bid, "status": "retired", "execution_mode": "live", "source": "runtime-manager", "verified_at": "2026-12-30T12:00:00Z"},
            )
            for label, des_f, prf_f in (
                ("retired_both_live", retired_live, None),
                ("retired_em_live", retired_em_live, None),
                ("ret_proof_em_live", good_retired, proof_em_live),
            ):
                rp = meta / f"r10-f1-{label}.receipt.json"
                extra = ["--retirement-proof-file", str(prf_f)] if prf_f else []
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(des_f),
                        "--fleet-state-file", str(good_fleet),
                        *extra,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(des_f),
                        "--fleet-state-file", str(good_fleet),
                        *extra,
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn("non_paper_scope", out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertIn("non_paper_scope", out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp.exists(), label)

            # HTTP protection refresh flipping retired binding to execution_mode=live leaves pending_unlink receipt.
            des_calls = [0]

            class _FlipDesiredHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    des_calls[0] += 1
                    payload = (
                        {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "execution_mode": "live"}]}
                        if des_calls[0] >= 3
                        else good_retired_obj
                    )
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = HTTPServer(("127.0.0.1", 0), _FlipDesiredHandler)
            srv_url = f"http://127.0.0.1:{srv.server_port}"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            rp_ok = meta / "r10-f1-refresh.receipt.json"
            pos_proof = self._write_json(
                meta / "r10-f1-pos-proof.json",
                {
                    "tenant_id": "default",
                    "complete": True,
                    "deployment_stage": "paper",
                    "execution_mode": "paper",
                    "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
                    "events": [{"event_id": ev2_id, "applied": True}],
                },
            )
            try:
                rc_pu, out_pu = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_ok),
                        "--runtime-manager-url", srv_url,
                        "--fleet-state-file", str(good_fleet),
                        "--applied-events-file", str(pos_proof),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_pu, 1)
                self.assertIn("non_paper_scope", out_pu["results"][0]["blocking_reasons"])
                self.assertEqual(out_pu["results"][0].get("unlink_status"), "pending_unlink")
                self.assertTrue(temp.exists())
                self.assertEqual(json.loads(rp_ok.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            finally:
                srv.shutdown()
                srv.server_close()

            # Resume blocked on non-paper proof metadata and non-paper retired binding; preserves pending_unlink & temp.
            bad_resume_proof = self._write_json(
                meta / "r10-f1-bad-resume-proof.json",
                {
                    "tenant_id": "default",
                    "complete": True,
                    "metadata": {"execution_mode": "live"},
                    "events": [{"event_id": ev2_id, "applied": True}],
                },
            )
            retired_ds_canary = self._write_json(
                meta / "retired_ds_canary.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "deployment_stage": "canary"}]},
            )
            rc_rp1, out_rp1 = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(good_retired),
                    "--fleet-state-file", str(good_fleet),
                    "--applied-events-file", str(bad_resume_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_rp1, 1)
            self.assertIn("input_load_error", out_rp1["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(rp_ok.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            rc_rp2, out_rp2 = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(retired_ds_canary),
                    "--fleet-state-file", str(good_fleet),
                    "--applied-events-file", str(pos_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_rp2, 1)
            self.assertIn("non_paper_scope", out_rp2["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(rp_ok.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # Positive paper control resumes and reconciles cleanly.
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_ok),
                    "--desired-state-file", str(good_retired),
                    "--fleet-state-file", str(good_fleet),
                    "--applied-events-file", str(pos_proof),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["results"][0]["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), raw_target)

    def test_pr9532_r10_finding2_metadata_count_fields_17mb(self) -> None:
        # Direct unit checks on validate_applied_events_file_root.
        for label, bad_doc in (
            ("meta_total_count_0", {"tenant_id": "default", "complete": True, "metadata": {"total_count": 0}, "events": [{"event_id": "e1", "applied": True}]}),
            ("meta_total_count_2", {"tenant_id": "default", "complete": True, "metadata": {"total_count": 2}, "events": [{"event_id": "e1", "applied": True}]}),
            ("meta_count_0", {"tenant_id": "default", "complete": True, "metadata": {"count": 0}, "events": [{"event_id": "e1", "applied": True}]}),
            ("meta_event_count_2", {"tenant_id": "default", "complete": True, "metadata": {"event_count": 2}, "events": [{"event_id": "e1", "applied": True}]}),
            ("meta_events_count_0", {"tenant_id": "default", "complete": True, "metadata": {"events_count": 0}, "events": [{"event_id": "e1", "applied": True}]}),
            ("meta_total_2", {"tenant_id": "default", "complete": True, "metadata": {"total": 2}, "events": [{"event_id": "e1", "applied": True}]}),
            ("meta_total_count_bool", {"tenant_id": "default", "complete": True, "metadata": {"total_count": True}, "events": [{"event_id": "e1", "applied": True}]}),
            ("meta_total_count_neg", {"tenant_id": "default", "complete": True, "metadata": {"total_count": -1}, "events": [{"event_id": "e1", "applied": True}]}),
            ("root_vs_meta_conflict", {"tenant_id": "default", "complete": True, "total_count": 1, "metadata": {"count": 2}, "events": [{"event_id": "e1", "applied": True}]}),
        ):
            ok, err = cli.validate_applied_events_file_root(bad_doc)
            self.assertFalse(ok, label)
            self.assertIsNotNone(err, label)

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r10-f2"
            temp, target, _target_state, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()
            ev2_id = temp_state["pending"][1]["event_id"]
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # 17 MB fixture: reject inconsistent counts at root and root.metadata on positive and absence proofs.
            bad_proofs = (
                ("meta_total_count_0", {"tenant_id": "default", "complete": True, "metadata": {"total_count": 0}, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("meta_total_count_2", {"tenant_id": "default", "complete": True, "metadata": {"total_count": 2}, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("meta_count_0", {"tenant_id": "default", "complete": True, "metadata": {"count": 0}, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("meta_event_count_2", {"tenant_id": "default", "complete": True, "metadata": {"event_count": 2}, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("meta_events_count_0", {"tenant_id": "default", "complete": True, "metadata": {"events_count": 0}, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("meta_total_2", {"tenant_id": "default", "complete": True, "metadata": {"total": 2}, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("root_total_count_0", {"tenant_id": "default", "complete": True, "total_count": 0, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("root_total_count_2", {"tenant_id": "default", "complete": True, "total_count": 2, "events": [{"event_id": ev2_id, "applied": True}]}),
                ("absence_meta_total_count_1", {"tenant_id": "default", "complete": True, "metadata": {"total_count": 1}, "events": []}),
                ("absence_root_total_count_1", {"tenant_id": "default", "complete": True, "total_count": 1, "events": []}),
            )
            for label, bad_doc in bad_proofs:
                pf = self._write_json(meta / f"r10-f2-{label}.json", bad_doc)
                rp = meta / f"r10-f2-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(pf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "blocked", label)
                self.assertIn("input_load_error", out_d["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertEqual(out_a["status"], "blocked", label)
                self.assertIn("input_load_error", out_a["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp.exists(), label)

            # Positive 17 MB control with consistent root & metadata counts and paper scope fields.
            pos_17mb = self._write_json(
                meta / "r10-f2-17mb-pos.json",
                {
                    "tenant_id": "default",
                    "complete": True,
                    "total_count": 1,
                    "metadata": {"total_count": 1, "count": 1, "deployment_stage": "paper", "execution_mode": "paper"},
                    "events": [{"event_id": ev2_id, "applied": True}],
                },
            )
            rp_17mb = meta / "r10-f2-17mb-pos.receipt.json"
            rc_d, out_d = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(pos_17mb),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_d, 0)
            self.assertEqual(out_d["status"], "dry_run_eligible")
            rc_a, out_a = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_17mb),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(pos_17mb),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_a, 0)
            self.assertEqual(out_a["status"], "reconciled")
            self.assertEqual(out_a["results"][0]["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), raw_target)

            # Small fixture: positive absence-proof control + pending_unlink recovery with bad metadata counts.
            sm_bid = "rb-pr9532-r10-f2-sm"
            sm_temp, sm_target, _sm_tgt, _sm_tmp = self._build_binding_files(root, sm_bid)
            sm_des_obj = {"bindings": [], "excluded": [{"binding_id": sm_bid, "status": "retired"}]}
            sm_des = self._write_json(meta / "sm_desired.json", sm_des_obj)

            sm_abs_ok = self._write_json(
                meta / "sm_abs_ok.json",
                {"tenant_id": "default", "complete": True, "total_count": 0, "metadata": {"total_count": 0}, "events": []},
            )
            sm_rp_abs = meta / "sm_abs_ok.receipt.json"
            rc_ad, out_ad = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(sm_temp),
                    "--desired-state-file", str(sm_des),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(sm_abs_ok),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ad, 0)
            self.assertEqual(out_ad["status"], "dry_run_eligible")
            rc_aa, out_aa = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(sm_temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(sm_rp_abs),
                    "--desired-state-file", str(sm_des),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(sm_abs_ok),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_aa, 0)
            self.assertEqual(out_aa["status"], "reconciled")
            self.assertEqual(out_aa["results"][0]["action"], "merge_and_unlink")
            self.assertEqual(len(json.loads(sm_target.read_text(encoding="utf-8"))["pending"]), 2)
            self.assertFalse(sm_temp.exists())

            # Recovery fixture: force pending_unlink via HTTP desired-state flip, then test bad metadata counts on resume.
            rec_bid = "rb-pr9532-r10-f2-rec"
            rec_temp, _rec_target, _rec_tgt, rec_tmp = self._build_binding_files(root, rec_bid)
            rec_ev2_id = rec_tmp["pending"][1]["event_id"]
            rec_des_obj = {"bindings": [], "excluded": [{"binding_id": rec_bid, "status": "retired"}]}
            rec_des = self._write_json(meta / "rec_desired.json", rec_des_obj)
            rec_pos = self._write_json(
                meta / "rec_pos.json",
                {"tenant_id": "default", "complete": True, "metadata": {"total_count": 1}, "events": [{"event_id": rec_ev2_id, "applied": True}]},
            )
            calls = [0]

            class _FlipPauseHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    calls[0] += 1
                    payload = (
                        {"bindings": [], "excluded": [{"binding_id": rec_bid, "status": "paused"}]}
                        if calls[0] >= 3
                        else rec_des_obj
                    )
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = HTTPServer(("127.0.0.1", 0), _FlipPauseHandler)
            srv_url = f"http://127.0.0.1:{srv.server_port}"
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            rec_rp = meta / "rec_pending.receipt.json"
            try:
                rc_pu, out_pu = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(rec_temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rec_rp),
                        "--runtime-manager-url", srv_url,
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(rec_pos),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_pu, 1)
                self.assertEqual(out_pu["results"][0].get("unlink_status"), "pending_unlink")
                self.assertTrue(rec_temp.exists())
            finally:
                srv.shutdown()
                srv.server_close()

            orig_rec_bytes = rec_rp.read_bytes()
            for bad_cnt in (0, 2):
                bad_rf = self._write_json(
                    meta / f"rec_bad_{bad_cnt}.json",
                    {"tenant_id": "default", "complete": True, "metadata": {"total_count": bad_cnt}, "events": [{"event_id": rec_ev2_id, "applied": True}]},
                )
                rc_rb, out_rb = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(rec_temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rec_rp),
                        "--desired-state-file", str(rec_des),
                        "--fleet-state-file", str(fleet_file),
                        "--applied-events-file", str(bad_rf),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_rb, 1)
                self.assertIn("input_load_error", out_rb["blocking_reasons"])
                self.assertTrue(rec_temp.exists())
                self.assertEqual(rec_rp.read_bytes(), orig_rec_bytes)

            # Clean resume with consistent metadata.total_count=1 succeeds.
            rc_rok, out_rok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(rec_temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rec_rp),
                    "--desired-state-file", str(rec_des),
                    "--fleet-state-file", str(fleet_file),
                    "--applied-events-file", str(rec_pos),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_rok, 0)
            self.assertEqual(out_rok["status"], "reconciled")
            self.assertEqual(out_rok["results"][0]["action"], "unlink_only_all_accounted")
            self.assertFalse(rec_temp.exists())

    def test_pr9532_r11_finding1_contradictory_protection_metadata_17mb(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r11-f1"
            temp, target, _target_state, _temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()

            good_desired_obj = {
                "bindings": [],
                "excluded": [{"binding_id": bid, "status": "retired", "deployment_mode": "paper"}],
            }
            good_fleet_obj = {"workers": []}
            good_desired = self._write_json(meta / "good_desired.json", good_desired_obj)
            good_fleet = self._write_json(meta / "good_fleet.json", good_fleet_obj)

            bad_cases = (
                (
                    "excl_meta_paused",
                    self._write_json(
                        meta / "des_excl_meta_paused.json",
                        {
                            "bindings": [],
                            "excluded": [
                                {
                                    "binding_id": bid,
                                    "status": "retired",
                                    "deployment_mode": "paper",
                                    "metadata": {"binding_status": "paused", "is_paused": True},
                                }
                            ],
                        },
                    ),
                    good_fleet,
                    "malformed_desired_state",
                ),
                (
                    "flt_meta_partial_and_wc",
                    good_desired,
                    self._write_json(
                        meta / "flt_meta_partial_wc.json",
                        {"workers": [], "metadata": {"partial": True, "worker_count": 1}},
                    ),
                    "malformed_fleet_state",
                ),
                (
                    "flt_meta_wc_only",
                    good_desired,
                    self._write_json(
                        meta / "flt_meta_wc_only.json",
                        {"workers": [], "metadata": {"worker_count": 1}},
                    ),
                    "malformed_fleet_state",
                ),
                (
                    "flt_meta_partial_only",
                    good_desired,
                    self._write_json(
                        meta / "flt_meta_partial_only.json",
                        {"workers": [], "metadata": {"partial": True}},
                    ),
                    "malformed_fleet_state",
                ),
                (
                    "des_meta_partial",
                    self._write_json(
                        meta / "des_meta_partial.json",
                        {**good_desired_obj, "metadata": {"partial": True}},
                    ),
                    good_fleet,
                    "malformed_desired_state",
                ),
                (
                    "des_meta_active_count_1",
                    self._write_json(
                        meta / "des_meta_active_count.json",
                        {**good_desired_obj, "metadata": {"active_count": 1}},
                    ),
                    good_fleet,
                    "malformed_desired_state",
                ),
                (
                    "des_meta_include_excluded_false",
                    self._write_json(
                        meta / "des_meta_include_excl_false.json",
                        {**good_desired_obj, "metadata": {"include_excluded": False}},
                    ),
                    good_fleet,
                    "malformed_desired_state",
                ),
            )
            for label, des_f, flt_f, expected_reason in bad_cases:
                rp = meta / f"r11-f1-{label}.receipt.json"
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(des_f),
                        "--fleet-state-file", str(flt_f),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp),
                        "--desired-state-file", str(des_f),
                        "--fleet-state-file", str(flt_f),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 0, label)
                self.assertEqual(out_d["status"], "dry_run_blocked", label)
                self.assertIn(expected_reason, out_d["results"][0]["blocking_reasons"], label)
                self.assertEqual(rc_a, 1, label)
                self.assertEqual(out_a["status"], "blocked", label)
                self.assertIn(expected_reason, out_a["results"][0]["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp.exists(), label)

            # HTTP protection refresh injecting fleet_state.metadata.partial=True on calls 1, 2, and 3
            # (initial CLI load is call 1; inside apply_paper_outbox_temp_reconciliation calls 2/3/4 are refreshes 1/2/3).
            for target_refresh in (1, 2, 3):
                target.write_bytes(raw_target)
                temp.write_bytes(raw_temp)
                os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                fleet_calls = [0]
                fail_on_http_call = 1 + target_refresh

                class _PartialFleetHandler(BaseHTTPRequestHandler):
                    def log_message(self, format: str, *args: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        fleet_calls[0] += 1
                        payload = (
                            {"workers": [], "metadata": {"partial": True}}
                            if fleet_calls[0] == fail_on_http_call
                            else good_fleet_obj
                        )
                        body = json.dumps(payload).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                srv = HTTPServer(("127.0.0.1", 0), _PartialFleetHandler)
                srv_url = f"http://127.0.0.1:{srv.server_port}"
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                rp = meta / f"r11-f1-refresh-{target_refresh}.receipt.json"
                try:
                    rc_r, out_r = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp),
                            "--desired-state-file", str(good_desired),
                            "--reconciler-url", srv_url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_r, 1, f"refresh={target_refresh}")
                    self.assertIn(
                        "malformed_fleet_state",
                        out_r["results"][0]["blocking_reasons"],
                        f"refresh={target_refresh}",
                    )
                    self.assertEqual(temp.read_bytes(), raw_temp, f"refresh={target_refresh}")
                    if target_refresh in (1, 2):
                        self.assertEqual(target.read_bytes(), raw_target, f"refresh={target_refresh}")
                        self.assertFalse(rp.exists(), f"refresh={target_refresh}")
                    else:
                        self.assertEqual(out_r["results"][0].get("unlink_status"), "pending_unlink")
                        self.assertEqual(
                            json.loads(rp.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                        )
                        # Resume blocked on contradictory metadata preserves pending_unlink & temp.
                        bad_flt_resume = self._write_json(
                            meta / "flt_resume_partial.json",
                            {"workers": [], "metadata": {"partial": True}},
                        )
                        rc_rb, out_rb = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(rp),
                                "--desired-state-file", str(good_desired),
                                "--fleet-state-file", str(bad_flt_resume),
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                        self.assertEqual(rc_rb, 1)
                        self.assertIn("malformed_fleet_state", out_rb["results"][0]["blocking_reasons"])
                        self.assertTrue(temp.exists())
                        self.assertEqual(
                            json.loads(rp.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                        )

                        # Clean resume succeeds with consistent metadata.
                        clean_desired = self._write_json(
                            meta / "clean_desired.json",
                            {
                                "bindings": [],
                                "excluded": [
                                    {
                                        "binding_id": bid,
                                        "status": "retired",
                                        "deployment_mode": "paper",
                                        "metadata": {"binding_status": "retired", "is_paused": False},
                                    }
                                ],
                                "metadata": {"active_count": 0, "excluded_count": 1, "partial": False},
                            },
                        )
                        clean_fleet = self._write_json(
                            meta / "clean_fleet.json",
                            {"workers": [], "metadata": {"worker_count": 0, "running_count": 0, "partial": False}},
                        )
                        rc_ok, out_ok = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(rp),
                                "--desired-state-file", str(clean_desired),
                                "--fleet-state-file", str(clean_fleet),
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                        self.assertEqual(rc_ok, 0)
                        self.assertEqual(out_ok["status"], "reconciled")
                        self.assertFalse(temp.exists())
                        self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 2)
                        self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "unlinked")
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_pr9532_r11_finding2_directory_apply_interrupted_receipt_17mb(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            receipt_dir = meta / "scan_receipts"
            bid = "rb-pr9532-r11-f2"
            temp, target, _target_state, _temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "deployment_mode": "paper"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            expected_receipt = cli._deterministic_receipt_path(receipt_dir, temp)

            # 1. Simulate post-unlink receipt finalization failure during directory-scan --apply.
            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated post-unlink finalize error"),
            ):
                rc1, out1 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(receipt_dir),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc1, 1)
            self.assertEqual(out1["status"], "blocked")
            self.assertEqual(out1["results"][0].get("unlink_status"), "unlinked_receipt_pending")
            self.assertFalse(temp.exists())
            merged_target_bytes = target.read_bytes()
            self.assertEqual(len(merged_target_bytes), HOSTED_TEMP_BYTES)
            self.assertEqual(len(json.loads(merged_target_bytes.decode("utf-8"))["pending"]), 2)
            self.assertTrue(expected_receipt.exists())
            self.assertEqual(json.loads(expected_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 2. Dry-run directory scan reports pending_unlink receipt without mutating it.
            rc_dr, out_dr = _run_cli(
                [
                    "--state-root", str(root),
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_dr, 0)
            self.assertEqual(out_dr["status"], "dry_run_blocked")
            self.assertEqual(out_dr["candidate_count"], 1)
            self.assertEqual(out_dr["results"][0]["receipt_path"], str(expected_receipt))
            self.assertIn("pending_unlink_receipt_requires_apply", out_dr["results"][0]["blocking_reasons"])
            self.assertEqual(json.loads(expected_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Repeating identical --receipt-dir --apply while finalize still fails MUST return rc=1
            # with explicit paths and never silently return rc=0 noop_no_candidates.
            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated retry finalize error"),
            ):
                rc2, out2 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(receipt_dir),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc2, 1)
            self.assertEqual(out2["status"], "blocked")
            self.assertEqual(out2["candidate_count"], 1)
            self.assertEqual(out2["results"][0]["temp_path"], str(temp))
            self.assertEqual(out2["results"][0]["target_path"], str(target))
            self.assertEqual(out2["results"][0]["receipt_path"], str(expected_receipt))
            self.assertEqual(out2["results"][0].get("unlink_status"), "unlinked_receipt_pending")
            self.assertEqual(json.loads(expected_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 4. Clean retry of identical --receipt-dir --apply finalizes the pending receipt.
            rc3, out3 = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(out3["status"], "reconciled")
            self.assertEqual(out3["candidate_count"], 1)
            self.assertEqual(out3["results"][0]["status"], "already_reconciled")
            self.assertEqual(out3["results"][0]["unlink_status"], "unlinked")
            finalized = json.loads(expected_receipt.read_text(encoding="utf-8"))
            self.assertEqual(finalized["unlink_status"], "unlinked")
            self.assertTrue(bool(finalized.get("unlinked_at")))
            self.assertEqual(target.read_bytes(), merged_target_bytes)

            # 5. Subsequent clean rerun returns rc=0 noop_no_candidates.
            rc4, out4 = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc4, 0)
            self.assertEqual(out4["status"], "noop_no_candidates")
            self.assertEqual(out4["candidate_count"], 0)
            self.assertEqual(out4["results"], [])

        # Unresolved recovery cases on small fixture.
        with (
            tempfile.TemporaryDirectory() as state_d,
            tempfile.TemporaryDirectory() as other_d,
            tempfile.TemporaryDirectory() as meta_d,
        ):
            root = Path(state_d)
            other_root = Path(other_d)
            meta = Path(meta_d)
            receipt_dir = meta / "shared_receipts"
            receipt_dir.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r11-f2-sm"
            temp, target, _t_state, _tmp_state = self._build_binding_files(root, bid)
            des_file = self._write_json(
                meta / "des.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            flt_file = self._write_json(meta / "flt.json", {"workers": []})
            det_receipt = cli._deterministic_receipt_path(receipt_dir, temp)

            # Unrelated state_root pending receipt in shared receipt_dir is ignored.
            other_temp = other_root / f"{_binding_state_filename('rb-other')}.lifecycle-outbox.json.123456.tmp"
            other_target = other_root / f"{_binding_state_filename('rb-other')}.lifecycle-outbox.json"
            self._write_json(
                receipt_dir / "unrelated-other-root.receipt.json",
                {
                    "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                    "temp_path": str(other_temp),
                    "target_path": str(other_target),
                    "unlink_status": "pending_unlink",
                },
            )

            # (a) Target mutated after unlink -> idempotent_target_mismatch (rc=1).
            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated error"),
            ):
                rc_init, _out_init = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(receipt_dir),
                        "--desired-state-file", str(des_file),
                        "--fleet-state-file", str(flt_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_init, 1)
            orig_merged = target.read_bytes()
            target.write_bytes(orig_merged + b"\n")
            rc_mm, out_mm = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(des_file),
                    "--fleet-state-file", str(flt_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_mm, 1)
            self.assertIn("idempotent_target_mismatch", out_mm["results"][0]["blocking_reasons"])
            self.assertEqual(json.loads(det_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            target.write_bytes(orig_merged)
            # Finalize it cleanly so next checks isolate their own unresolved receipts.
            rc_fin, out_fin = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(des_file),
                    "--fleet-state-file", str(flt_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_fin, 0)
            self.assertEqual(out_fin["status"], "reconciled")

            # (b) Non-deterministic pending_unlink receipt path for this state_root -> unresolved_pending_receipt.
            nondet_receipt = receipt_dir / "custom-manual-name.receipt.json"
            self._write_json(
                nondet_receipt,
                {
                    "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                    "temp_path": str(temp),
                    "target_path": str(target),
                    "unlink_status": "pending_unlink",
                },
            )
            rc_nd, out_nd = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(des_file),
                    "--fleet-state-file", str(flt_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_nd, 1)
            self.assertEqual(out_nd["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", out_nd["results"][0]["blocking_reasons"])
            self.assertEqual(out_nd["results"][0]["receipt_path"], str(nondet_receipt))
            self.assertEqual(out_nd["results"][0]["temp_path"], str(temp))
            nondet_receipt.unlink()

            # (c) Corrupted .receipt.json -> unresolved_pending_receipt with explicit path.
            corrupt_receipt = receipt_dir / "corrupt.receipt.json"
            corrupt_receipt.write_text("{broken json", encoding="utf-8")
            rc_cr, out_cr = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(des_file),
                    "--fleet-state-file", str(flt_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_cr, 1)
            self.assertEqual(out_cr["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", out_cr["results"][0]["blocking_reasons"])
            self.assertEqual(out_cr["results"][0]["receipt_path"], str(corrupt_receipt))
            corrupt_receipt.unlink()

            # (d) Removing unresolved files leaves only finalized + unrelated other-root receipt -> noop_no_candidates.
            rc_clean, out_clean = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(des_file),
                    "--fleet-state-file", str(flt_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_clean, 0)
            self.assertEqual(out_clean["status"], "noop_no_candidates")
            self.assertEqual(out_clean["candidate_count"], 0)

    def test_pr9532_r12_finding1_monitoring_session_17mb(self) -> None:
        from datetime import datetime, timezone

        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            FileFencedLeaderStore,
            PaperFleetReconciler,
        )

        class _StatefulFleetServer:
            def __init__(self, payload_fn) -> None:
                self.payload_fn = payload_fn
                self.calls = 0
                parent = self

                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                        return

                    def do_GET(self) -> None:  # noqa: N802
                        if self.path != "/api/fleet/state":
                            self.send_response(404)
                            self.end_headers()
                            return
                        parent.calls += 1
                        body = json.dumps(parent.payload_fn(parent.calls)).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                self.server = HTTPServer(("127.0.0.1", 0), Handler)
                self.url = f"http://127.0.0.1:{self.server.server_port}"
                self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

            def __enter__(self):
                self._thread.start()
                return self

            def __exit__(self, *args: Any) -> None:
                self.server.shutdown()
                self.server.server_close()

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            bid = "rb-pr9532-r12-f1"
            other_bid = "rb-pr9532-r12-other"
            now_rfc3339 = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            def _build_recon_snapshot(store_name: str, session_bid: str, runtime_id: str, *, end_session: bool = False):
                store_path = meta / store_name
                store_path.write_text(
                    json.dumps(
                        {
                            "monitoring_sessions": [
                                {
                                    "session_id": f"prmon-{session_bid}-1",
                                    "id": f"prmon-{session_bid}-1",
                                    "session_type": "paper_runtime_monitoring",
                                    "binding_id": session_bid,
                                    "runtime_binding_id": session_bid,
                                    "runtime_id": runtime_id,
                                    "deployment_stage": "paper",
                                    "status": "running",
                                    "started_at": now_rfc3339,
                                    "ended_at": None,
                                    "last_heartbeat_at": now_rfc3339,
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                lease = FileFencedLeaderStore(str(meta / f"{store_name}.lease"))

                class _R(PaperFleetReconciler):
                    def _fetch_fleet_state(self):
                        return ([], set())

                    def _fetch_runtime_summaries(self):
                        return {
                            runtime_id: {
                                "runtime_id": runtime_id,
                                "runtime_binding_id": session_bid,
                                "last_heartbeat_at": now_rfc3339,
                                "state": "active",
                            }
                        }

                recon = _R(
                    worker_base_port=9960,
                    poll_interval_seconds=999,
                    monitoring_session_store_path=str(store_path),
                    monitoring_heartbeat_stale_after_seconds=300,
                    drain_timeout_seconds=1,
                    leader_store=lease,
                )
                snap = recon.reconcile_once()
                if end_session:
                    recon._end_monitoring_session(f"prmon-{session_bid}-1", reason="stopped_for_test")
                    snap = recon.snapshot()
                return snap

            active_snap = _build_recon_snapshot("ms_active.json", bid, "rt-r12-1")
            ended_snap = _build_recon_snapshot("ms_ended.json", bid, "rt-r12-2", end_session=True)
            unrelated_snap = _build_recon_snapshot("ms_other.json", other_bid, "rt-r12-3")
            self.assertEqual(active_snap["cycle_count"], 1)
            self.assertEqual(active_snap["workers"], [])
            self.assertEqual(active_snap["active_monitoring_session_count"], 1)
            self.assertEqual(ended_snap["active_monitoring_session_count"], 0)
            self.assertEqual(unrelated_snap["active_monitoring_session_count"], 1)

            temp, target, _target_state, _temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "deployment_mode": "paper"}]},
            )
            active_fleet_file = self._write_json(meta / "fleet_active.json", active_snap)
            ended_fleet_file = self._write_json(meta / "fleet_ended.json", ended_snap)
            unrelated_fleet_file = self._write_json(meta / "fleet_unrelated.json", unrelated_snap)
            rp_init = meta / "r12-f1-init.receipt.json"

            # 1. Active same-binding session blocks dry-run and apply on exact #9517 sizes.
            rc_dr, out_dr = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(active_fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_dr, 0)
            self.assertEqual(out_dr["status"], "dry_run_blocked")
            self.assertIn("protected_active_monitoring_session", out_dr["results"][0]["blocking_reasons"])

            rc_ap, out_ap = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(rp_init),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(active_fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ap, 1)
            self.assertEqual(out_ap["status"], "blocked")
            self.assertIn("protected_active_monitoring_session", out_ap["results"][0]["blocking_reasons"])
            self.assertEqual(target.stat().st_size, HOSTED_TARGET_BYTES)
            self.assertEqual(temp.stat().st_size, HOSTED_TEMP_BYTES)
            self.assertFalse(rp_init.exists())

            # 2. HTTP refresh 1, 2, and 3 introducing active session fail closed.
            for flip_call in (2, 3, 4):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                rp = meta / f"http-{flip_call}" / f"r12-f1-http-{flip_call}.receipt.json"
                with _StatefulFleetServer(
                    lambda n, _fc=flip_call: active_snap if n == _fc else ended_snap
                ) as srv:
                    rc_h, out_h = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp),
                            "--desired-state-file", str(desired_file),
                            "--reconciler-url", srv.url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertGreaterEqual(srv.calls, flip_call)
                self.assertEqual(rc_h, 1, f"http flip {flip_call}")
                self.assertIn("protected_active_monitoring_session", out_h["results"][0]["blocking_reasons"])
                self.assertTrue(temp.exists())
                if flip_call in (2, 3):
                    self.assertEqual(target.stat().st_size, HOSTED_TARGET_BYTES)
                    self.assertFalse(rp.exists())
                else:
                    # Flip on refresh 3 leaves pending_unlink; resume also fails closed while active.
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
                    rc_res_blk, out_res_blk = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(rp),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(active_fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_res_blk, 1)
                    self.assertIn("protected_active_monitoring_session", out_res_blk["results"][0]["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Controls: ended same-binding session and unrelated active session both succeed.
            for label, flt_file in (
                ("ended_same_binding", ended_fleet_file),
                ("unrelated_active", unrelated_fleet_file),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                rp_ok = meta / f"ctrl-{label}" / f"r12-f1-ctrl-{label}.receipt.json"
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(rp_ok),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(flt_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_ok, 0, label)
                self.assertEqual(out_ok["status"], "reconciled", label)
                self.assertEqual(target.stat().st_size, HOSTED_TEMP_BYTES, label)
                self.assertFalse(temp.exists(), label)
                self.assertEqual(json.loads(rp_ok.read_text(encoding="utf-8"))["unlink_status"], "unlinked", label)

    def test_pr9532_r12_finding2_unresolved_manual_receipt_blocks_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            receipt_dir = meta / "receipts"
            receipt_dir.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r12-f2"
            temp1, target, _t_state, temp1_state = self._build_binding_files(root, bid)
            # Create a second valid sibling extending target (ev1) + temp1 (ev2) -> ev3.
            ev3 = _make_event(note="temp-extra-3", prior=temp1_state["pending"][1])
            temp2_state = deepcopy(temp1_state)
            temp2_state["pending"].append(
                {
                    "admission_no": temp2_state["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            temp2_state["next_admission_no"] += 1
            temp2_state["chains"][ev3[1]] = ev3[2]
            temp2 = root / f"{target.name}.feedbeef.tmp"
            temp2.write_bytes(json.dumps(temp2_state, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(temp2, ns=(STALE_MTIME_NS, STALE_MTIME_NS))

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_receipt = receipt_dir / "manual.receipt.json"
            det_receipt1 = cli._deterministic_receipt_path(receipt_dir, temp1)
            det_receipt2 = cli._deterministic_receipt_path(receipt_dir, temp2)

            # Produce a real manual.receipt.json pending_unlink from an interruption before unlink.
            class _InterruptBeforeUnlink(RuntimeError):
                pass

            def _boom() -> None:
                raise _InterruptBeforeUnlink("simulated crash before unlink")

            with self.assertRaises(_InterruptBeforeUnlink):
                apply_paper_outbox_temp_reconciliation(
                    temp1,
                    target,
                    receipt_path=manual_receipt,
                    operator_authorization=OP_AUTH,
                    now_ns=FIXED_NOW_NS,
                    desired_state={"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
                    fleet_state={"workers": []},
                    _before_unlink_hook=_boom,
                )
            self.assertTrue(temp1.exists())
            self.assertTrue(temp2.exists())
            self.assertTrue(manual_receipt.exists())
            self.assertEqual(json.loads(manual_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            merged_2_bytes = target.read_bytes()
            self.assertEqual(len(json.loads(merged_2_bytes.decode("utf-8"))["pending"]), 2)

            # Directory dry-run reports unresolved_pending_receipt and does not mutate anything.
            rc_dr, out_dr = _run_cli(
                [
                    "--state-root", str(root),
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_dr, 0)
            self.assertEqual(out_dr["status"], "dry_run_blocked")
            reasons_dr = [r for entry in out_dr["results"] for r in entry.get("blocking_reasons", [])]
            self.assertIn("unresolved_pending_receipt", reasons_dr)
            self.assertIn("deferred_pending_target_receipt", reasons_dr)
            self.assertTrue(temp1.exists())
            self.assertTrue(temp2.exists())
            self.assertFalse(det_receipt1.exists())
            self.assertFalse(det_receipt2.exists())

            # Directory --apply MUST NOT unlink temp1, MUST NOT create det_receipt1, and MUST defer temp2.
            rc_ap, out_ap = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ap, 1)
            self.assertEqual(out_ap["status"], "blocked")
            reasons_ap = [r for entry in out_ap["results"] for r in entry.get("blocking_reasons", [])]
            self.assertIn("unresolved_pending_receipt", reasons_ap)
            self.assertIn("deferred_pending_target_receipt", reasons_ap)
            self.assertTrue(temp1.exists())
            self.assertTrue(temp2.exists())
            self.assertFalse(det_receipt1.exists())
            self.assertFalse(det_receipt2.exists())
            self.assertEqual(target.read_bytes(), merged_2_bytes)
            self.assertEqual(json.loads(manual_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # Explicit recovery of manual.receipt.json completes cleanly.
            rc_rec, out_rec = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp1),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_receipt),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_rec, 0)
            self.assertEqual(out_rec["results"][0]["status"], "reconciled")
            self.assertTrue(out_rec["results"][0].get("resumed_from_pending_unlink"))
            self.assertFalse(temp1.exists())
            self.assertEqual(json.loads(manual_receipt.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

            # Now directory --apply reconciles remaining sibling temp2 and rerun is noop_no_candidates.
            rc_sib, out_sib = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_sib, 0)
            self.assertEqual(out_sib["status"], "reconciled")
            self.assertFalse(temp2.exists())
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 3)

            rc_noop, out_noop = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_noop, 0)
            self.assertEqual(out_noop["status"], "noop_no_candidates")

        # Unattributable corrupt.receipt.json in receipt_dir blocks mutating live temp.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            receipt_dir = meta / "receipts"
            receipt_dir.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r12-f2-corrupt"
            temp, target, _ts, _tms = self._build_binding_files(root, bid)
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            (receipt_dir / "corrupt.receipt.json").write_text("{broken", encoding="utf-8")
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            rc_c, out_c = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_c, 1)
            self.assertEqual(out_c["status"], "blocked")
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(cli._deterministic_receipt_path(receipt_dir, temp).exists())

    def test_pr9532_r12_finding3_shared_target_siblings_pending_receipt_ordering(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        def _make_sibling(target: Path, base_state: Dict[str, Any], suffix: str, note: str) -> tuple[Path, Dict[str, Any]]:
            ev = _make_event(note=note, prior=base_state["pending"][-1])
            st = deepcopy(base_state)
            st["pending"].append(
                {
                    "admission_no": st["next_admission_no"],
                    "journey_id": ev[1],
                    "event_id": ev[0]["event_id"],
                    "sequence_no": ev[2]["sequence_no"],
                    "payload": ev[0],
                }
            )
            st["next_admission_no"] += 1
            st["chains"][ev[1]] = ev[2]
            path = target.parent / f"{target.name}.{suffix}.tmp"
            path.write_bytes(json.dumps(st, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(path, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            return (path, st)

        # Scenario A: both siblings present on initial run; first finalize fails -> second deferred.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            receipt_dir = meta / "receipts"
            bid = "rb-pr9532-r12-f3-a"
            temp1, target, _ts, temp1_state = self._build_binding_files(root, bid)
            temp2, _temp2_state = _make_sibling(target, temp1_state, "feedbeef", "sib-3")
            r1 = cli._deterministic_receipt_path(receipt_dir, temp1)
            r2 = cli._deterministic_receipt_path(receipt_dir, temp2)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated finalize error"),
            ):
                rc1, out1 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(receipt_dir),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc1, 1)
            self.assertEqual(out1["status"], "blocked")
            self.assertFalse(temp1.exists())
            self.assertTrue(temp2.exists())
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 2)
            self.assertEqual(json.loads(r1.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            self.assertFalse(r2.exists())
            self.assertIn("deferred_pending_target_receipt", out1["results"][1]["blocking_reasons"])

            # Repeat while finalize still fails -> rc=1, temp2 still deferred.
            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated finalize error 2"),
            ):
                rc2, out2 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(receipt_dir),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc2, 1)
            self.assertTrue(temp2.exists())
            self.assertFalse(r2.exists())
            self.assertIn("deferred_pending_target_receipt", out2["results"][1]["blocking_reasons"])

            # Clean retry: Phase 1 finalizes r1 first, Phase 2 merges temp2 (2->3 events).
            rc3, out3 = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(out3["status"], "reconciled")
            self.assertEqual(out3["results"][0]["status"], "already_reconciled")
            self.assertEqual(out3["results"][1]["status"], "reconciled")
            self.assertFalse(temp2.exists())
            self.assertEqual(json.loads(r1.read_text(encoding="utf-8"))["unlink_status"], "unlinked")
            self.assertEqual(json.loads(r2.read_text(encoding="utf-8"))["unlink_status"], "unlinked")
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 3)

            rc4, out4 = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc4, 0)
            self.assertEqual(out4["status"], "noop_no_candidates")

        # Scenario B: second sibling appears only on retry.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            receipt_dir = meta / "receipts"
            bid = "rb-pr9532-r12-f3-b"
            temp1, target, _ts, temp1_state = self._build_binding_files(root, bid)
            r1 = cli._deterministic_receipt_path(receipt_dir, temp1)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated finalize error"),
            ):
                rc1, _out1 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(receipt_dir),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc1, 1)
            self.assertFalse(temp1.exists())
            temp2, _temp2_state = _make_sibling(target, temp1_state, "feedbeef", "sib-retry-3")
            r2 = cli._deterministic_receipt_path(receipt_dir, temp2)

            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated retry error"),
            ):
                rc_fail, out_fail = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(receipt_dir),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_fail, 1)
            self.assertTrue(temp2.exists())
            self.assertFalse(r2.exists())
            self.assertIn("deferred_pending_target_receipt", out_fail["results"][1]["blocking_reasons"])

            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["results"][0]["status"], "already_reconciled")
            self.assertEqual(out_ok["results"][1]["status"], "reconciled")
            self.assertFalse(temp2.exists())
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 3)

            rc_noop, out_noop = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_noop, 0)
            self.assertEqual(out_noop["status"], "noop_no_candidates")

        # Scenario C: strict hash verification preserved when target is externally mutated.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            receipt_dir = meta / "receipts"
            bid = "rb-pr9532-r12-f3-c"
            temp1, target, _ts, temp1_state = self._build_binding_files(root, bid)
            r1 = cli._deterministic_receipt_path(receipt_dir, temp1)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated finalize error"),
            ):
                rc1, _out1 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(receipt_dir),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc1, 1)
            temp2, _temp2_state = _make_sibling(target, temp1_state, "feedbeef", "sib-tamper-3")
            r2 = cli._deterministic_receipt_path(receipt_dir, temp2)
            tampered_bytes = target.read_bytes() + b"\n"
            target.write_bytes(tampered_bytes)

            rc_mm, out_mm = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(receipt_dir),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_mm, 1)
            self.assertIn("idempotent_target_mismatch", out_mm["results"][0]["blocking_reasons"])
            self.assertIn("deferred_pending_target_receipt", out_mm["results"][1]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), tampered_bytes)
            self.assertTrue(temp2.exists())
            self.assertFalse(r2.exists())
            self.assertEqual(json.loads(r1.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_pr9532_r13_unified_manual_json_receipt_discovery_and_sibling_defer_17mb(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r13-17mb"
            temp_a, target, _t_state, temp_a_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "deployment_mode": "paper"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            other_receipt = archive / "other.receipt.json"
            other_json = archive / "other.json"

            # 1. Exact #9517 scale: interrupt os.unlink(tempA) with --receipt-path archive/manual.json.
            real_unlink = os.unlink

            def _fail_unlink_a(path: Any, *args: Any, **kwargs: Any) -> None:
                if Path(path) == temp_a:
                    raise OSError("simulated interrupt on os.unlink(tempA)")
                real_unlink(path, *args, **kwargs)

            with patch("os.unlink", side_effect=_fail_unlink_a):
                rc_int, out_int = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_int, 1)
            self.assertIn("unlink_failed", out_int["results"][0]["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertTrue(manual_json.exists())
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            merged_2_bytes = target.read_bytes()
            self.assertEqual(len(merged_2_bytes), HOSTED_TEMP_BYTES)
            self.assertEqual(len(json.loads(merged_2_bytes.decode("utf-8"))["pending"]), 2)

            # 2. Add sibling tempB extending same target to 3 events.
            ev3 = _make_event(note="temp-b-ev3", prior=temp_a_state["pending"][1])
            temp_b_state = deepcopy(temp_a_state)
            temp_b_state["pending"].append(
                {
                    "admission_no": temp_b_state["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            temp_b_state["next_admission_no"] += 1
            temp_b_state["chains"][ev3[1]] = ev3[2]
            temp_b = root / f"{target.name}.feedbeef.tmp"
            temp_b.write_bytes(json.dumps(temp_b_state, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(temp_b, ns=(STALE_MTIME_NS, STALE_MTIME_NS))

            # 3. Directory dry-run detects manual.json and defers sibling tempB.
            rc_dr, out_dr = _run_cli(
                [
                    "--state-root", str(root),
                    "--receipt-dir", str(archive),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_dr, 0)
            self.assertEqual(out_dr["status"], "dry_run_blocked")
            dr_reasons = [r for entry in out_dr["results"] for r in entry.get("blocking_reasons", [])]
            self.assertIn("unresolved_pending_receipt", dr_reasons)
            self.assertIn("deferred_pending_target_receipt", dr_reasons)
            self.assertTrue(temp_a.exists())
            self.assertTrue(temp_b.exists())
            self.assertEqual(target.read_bytes(), merged_2_bytes)
            self.assertEqual([p.name for p in archive.iterdir()], ["manual.json"])

            # 4. Directory --apply retries fail closed with only one receipt.
            for _attempt in range(2):
                rc_ap, out_ap = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(archive),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_ap, 1)
                self.assertEqual(out_ap["status"], "blocked")
                ap_reasons = [r for entry in out_ap["results"] for r in entry.get("blocking_reasons", [])]
                self.assertIn("unresolved_pending_receipt", ap_reasons)
                self.assertIn("deferred_pending_target_receipt", ap_reasons)
                self.assertTrue(temp_a.exists())
                self.assertTrue(temp_b.exists())
                self.assertEqual(target.read_bytes(), merged_2_bytes)
                self.assertEqual([p.name for p in archive.iterdir()], ["manual.json"])
                self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 5. Explicit sibling tempB with other.receipt.json or other.json is blocked (dry-run and apply).
            for sib_rp in (other_receipt, other_json):
                rc_sdr, out_sdr = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--receipt-path", str(sib_rp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_sdr, 0)
                self.assertEqual(out_sdr["status"], "dry_run_blocked")
                self.assertIn("deferred_pending_target_receipt", out_sdr["results"][0]["blocking_reasons"])

                rc_sap, out_sap = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(sib_rp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_sap, 1)
                self.assertIn("deferred_pending_target_receipt", out_sap["results"][0]["blocking_reasons"])
                self.assertTrue(temp_b.exists())
                self.assertFalse(sib_rp.exists())
                self.assertEqual(target.read_bytes(), merged_2_bytes)

            # 6. Explicit tempA with a DIFFERENT receipt path is blocked to prevent duplicate receipts.
            rc_dup, out_dup = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(other_receipt),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_dup, 1)
            self.assertIn("unresolved_pending_receipt", out_dup["results"][0]["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertFalse(other_receipt.exists())

            # 7. Dry-run of exact original recovery reports pending_unlink_receipt_requires_apply.
            rc_odr, out_odr = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_odr, 0)
            self.assertEqual(out_odr["status"], "dry_run_blocked")
            self.assertIn("pending_unlink_receipt_requires_apply", out_odr["results"][0]["blocking_reasons"])
            self.assertTrue(temp_a.exists())

            # 8. Exact original recovery succeeds, keeping only one receipt.
            rc_rec, out_rec = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_rec, 0)
            self.assertEqual(out_rec["status"], "reconciled")
            self.assertTrue(out_rec["results"][0].get("resumed_from_pending_unlink"))
            self.assertFalse(temp_a.exists())
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "unlinked")
            self.assertEqual([p.name for p in archive.iterdir()], ["manual.json"])

            # 9. Retry directory scan reconciles sibling tempB (2->3 events), then noop_no_candidates.
            rc_sib, out_sib = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(archive),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_sib, 0)
            self.assertEqual(out_sib["status"], "reconciled")
            self.assertFalse(temp_b.exists())
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 3)

            rc_noop, out_noop = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(archive),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_noop, 0)
            self.assertEqual(out_noop["status"], "noop_no_candidates")

    def test_pr9532_r13_manual_receipt_and_deterministic_pending_block_explicit_sibling(self) -> None:
        from unittest.mock import patch

        def _make_sibling(target: Path, base_state: Dict[str, Any], suffix: str, note: str) -> Path:
            ev = _make_event(note=note, prior=base_state["pending"][-1])
            st = deepcopy(base_state)
            st["pending"].append(
                {
                    "admission_no": st["next_admission_no"],
                    "journey_id": ev[1],
                    "event_id": ev[0]["event_id"],
                    "sequence_no": ev[2]["sequence_no"],
                    "payload": ev[0],
                }
            )
            st["next_admission_no"] += 1
            st["chains"][ev[1]] = ev[2]
            path = target.parent / f"{target.name}.{suffix}.tmp"
            path.write_bytes(json.dumps(st, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(path, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            return path

        # Subcase 1: valid manual.receipt.json pending for A blocks explicit B/other.receipt.json,
        # while unrelated pending receipt C in the same archive does not deadlock exact recovery of A.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid_a = "rb-pr9532-r13-man-a"
            bid_c = "rb-pr9532-r13-man-c"
            temp_a, target_a, _ts_a, temp_a_state = self._build_binding_files(root, bid_a)
            temp_b = _make_sibling(target_a, temp_a_state, "feedbeef", "sib-b")
            temp_c, target_c, _ts_c, _temp_c_state = self._build_binding_files(root, bid_c)
            desired_file = self._write_json(
                meta / "desired.json",
                {
                    "bindings": [],
                    "excluded": [
                        {"binding_id": bid_a, "status": "retired"},
                        {"binding_id": bid_c, "status": "retired"},
                    ],
                },
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_a = archive / "manual.receipt.json"
            manual_c = archive / "unrelated-c.receipt.json"
            other_b = archive / "other.receipt.json"

            class _Boom(RuntimeError):
                pass

            def _interrupt() -> None:
                raise _Boom("interrupted before unlink")

            with self.assertRaises(_Boom):
                apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=manual_a,
                    operator_authorization=OP_AUTH,
                    now_ns=FIXED_NOW_NS,
                    desired_state={"bindings": [], "excluded": [{"binding_id": bid_a, "status": "retired"}]},
                    fleet_state={"workers": []},
                    _before_unlink_hook=_interrupt,
                )
            with self.assertRaises(_Boom):
                apply_paper_outbox_temp_reconciliation(
                    temp_c,
                    target_c,
                    receipt_path=manual_c,
                    operator_authorization=OP_AUTH,
                    now_ns=FIXED_NOW_NS,
                    desired_state={"bindings": [], "excluded": [{"binding_id": bid_c, "status": "retired"}]},
                    fleet_state={"workers": []},
                    _before_unlink_hook=_interrupt,
                )

            # Dry-run and apply on sibling B with other.receipt.json are deferred.
            rc_bdr, out_bdr = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_b),
                    "--receipt-path", str(other_b),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_bdr, 0)
            self.assertEqual(out_bdr["status"], "dry_run_blocked")
            self.assertIn("deferred_pending_target_receipt", out_bdr["results"][0]["blocking_reasons"])

            rc_bap, out_bap = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_b),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(other_b),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_bap, 1)
            self.assertIn("deferred_pending_target_receipt", out_bap["results"][0]["blocking_reasons"])
            self.assertTrue(temp_b.exists())
            self.assertFalse(other_b.exists())

            # Exact recovery of A succeeds even while unrelated C remains pending_unlink in archive.
            rc_a, out_a = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_a),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_a, 0)
            self.assertEqual(out_a["status"], "reconciled")
            self.assertFalse(temp_a.exists())
            self.assertTrue(temp_c.exists())
            self.assertEqual(json.loads(manual_c.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # Now sibling B succeeds cleanly (3 events, zero loss).
            rc_b_ok, out_b_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_b),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(other_b),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_b_ok, 0)
            self.assertEqual(out_b_ok["status"], "reconciled")
            self.assertFalse(temp_b.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 3)

        # Subcase 2: deterministic pending_unlink receipt in archive blocks explicit sibling/duplicate receipt.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            bid = "rb-pr9532-r13-det"
            temp_a, target_a, _ts, temp_a_state = self._build_binding_files(root, bid)
            temp_b = _make_sibling(target_a, temp_a_state, "feedbeef", "sib-det-b")
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            det_a = cli._deterministic_receipt_path(archive, temp_a)
            other_rp = archive / "other.receipt.json"

            real_unlink = os.unlink

            def _fail_unlink_a(path: Any, *args: Any, **kwargs: Any) -> None:
                if Path(path) == temp_a:
                    raise OSError("simulated interrupt on det tempA")
                real_unlink(path, *args, **kwargs)

            with patch("os.unlink", side_effect=_fail_unlink_a):
                rc_i, _out_i = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(det_a),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_i, 1)
            self.assertEqual(json.loads(det_a.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            rc_b, out_b = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_b),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(other_rp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_b, 1)
            self.assertIn("deferred_pending_target_receipt", out_b["results"][0]["blocking_reasons"])

            rc_a_dup, out_a_dup = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(other_rp),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_a_dup, 1)
            self.assertIn("unresolved_pending_receipt", out_a_dup["results"][0]["blocking_reasons"])

            # Exact recovery via deterministic receipt path succeeds, then directory scan finishes tempB.
            rc_det_ok, out_det_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(det_a),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_det_ok, 0)
            self.assertEqual(out_det_ok["status"], "reconciled")

            rc_scan, out_scan = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(archive),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_scan, 0)
            self.assertEqual(out_scan["status"], "reconciled")
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 3)

    def test_pr9532_r13_malformed_receipts_strict_target_hash_and_cli_validation(self) -> None:
        from unittest.mock import patch

        # Subcase 1: removed schema_version on manual.receipt.json and manual.json blocks both modes.
        for bad_name in ("manual.receipt.json", "manual.json"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid = "rb-pr9532-r13-badschema"
                temp_a, target, _ts, temp_a_state = self._build_binding_files(root, bid)
                ev3 = _make_event(note="badschema-ev3", prior=temp_a_state["pending"][1])
                temp_b_state = deepcopy(temp_a_state)
                temp_b_state["pending"].append(
                    {
                        "admission_no": temp_b_state["next_admission_no"],
                        "journey_id": ev3[1],
                        "event_id": ev3[0]["event_id"],
                        "sequence_no": ev3[2]["sequence_no"],
                        "payload": ev3[0],
                    }
                )
                temp_b_state["next_admission_no"] += 1
                temp_b_state["chains"][ev3[1]] = ev3[2]
                temp_b = root / f"{target.name}.feedbeef.tmp"
                temp_b.write_bytes(json.dumps(temp_b_state, sort_keys=True, allow_nan=False).encode("utf-8"))
                os.utime(temp_b, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                desired_file = self._write_json(
                    meta / "desired.json",
                    {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
                )
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                bad_receipt = archive / bad_name
                other_rp = archive / "other.receipt.json"

                class _InterruptSchemaTest(RuntimeError):
                    pass

                def _boom_schema() -> None:
                    raise _InterruptSchemaTest("simulated interrupt before unlink")

                with self.assertRaises(_InterruptSchemaTest):
                    apply_paper_outbox_temp_reconciliation(
                        temp_a,
                        target,
                        receipt_path=bad_receipt,
                        operator_authorization=OP_AUTH,
                        now_ns=FIXED_NOW_NS,
                        desired_state={"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
                        fleet_state={"workers": []},
                        _before_unlink_hook=_boom_schema,
                    )
                real_receipt = json.loads(bad_receipt.read_text(encoding="utf-8"))
                self.assertEqual(real_receipt["unlink_status"], "pending_unlink", bad_name)
                real_receipt.pop("schema_version")
                bad_receipt.write_text(json.dumps(real_receipt, sort_keys=True), encoding="utf-8")
                orig_target = target.read_bytes()

                rc_dr, out_dr = _run_cli(
                    [
                        "--state-root", str(root),
                        "--receipt-dir", str(archive),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_dr, 0, bad_name)
                self.assertEqual(out_dr["status"], "dry_run_blocked", bad_name)
                dr_reasons = [r for entry in out_dr["results"] for r in entry.get("blocking_reasons", [])]
                self.assertIn("unresolved_pending_receipt", dr_reasons, bad_name)
                self.assertIn("deferred_pending_target_receipt", dr_reasons, bad_name)

                rc_ap, out_ap = _run_cli(
                    [
                        "--state-root", str(root),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-dir", str(archive),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_ap, 1, bad_name)
                self.assertEqual(out_ap["status"], "blocked", bad_name)
                self.assertTrue(temp_a.exists(), bad_name)
                self.assertTrue(temp_b.exists(), bad_name)
                self.assertEqual(target.read_bytes(), orig_target, bad_name)
                self.assertEqual([p.name for p in archive.iterdir()], [bad_name], bad_name)

                rc_b, out_b = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(other_rp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_b, 1, bad_name)
                self.assertIn("deferred_pending_target_receipt", out_b["results"][0]["blocking_reasons"], bad_name)
                self.assertTrue(temp_b.exists(), bad_name)
                self.assertEqual(target.read_bytes(), orig_target, bad_name)

                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(bad_receipt),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_a, 1, bad_name)
                self.assertIn("receipt_path_conflict", out_a["results"][0]["blocking_reasons"], bad_name)

        # Subcase 2: corrupt JSON in archive/manual.json blocks both scan and explicit sibling.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r13-corrupt"
            temp_a, target, _ts, _tms = self._build_binding_files(root, bid)
            orig_target = target.read_bytes()
            (archive / "manual.json").write_text("{broken", encoding="utf-8")
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            rc_sc, out_sc = _run_cli(
                [
                    "--state-root", str(root),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-dir", str(archive),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_sc, 1)
            self.assertEqual(out_sc["status"], "blocked")
            self.assertTrue(temp_a.exists())
            self.assertEqual(target.read_bytes(), orig_target)

            rc_ex, out_ex = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(archive / "other.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ex, 1)
            self.assertIn("unresolved_pending_receipt", out_ex["results"][0]["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertFalse((archive / "other.json").exists())

        # Subcase 3: strict target hash checks retained when target advances externally.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r13-hash"
            temp_a, target, _ts, temp_a_state = self._build_binding_files(root, bid)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            real_unlink = os.unlink

            def _fail_unlink_hash(path: Any, *args: Any, **kwargs: Any) -> None:
                if Path(path) == temp_a:
                    raise OSError("simulated interrupt")
                real_unlink(path, *args, **kwargs)

            with patch("os.unlink", side_effect=_fail_unlink_hash):
                rc_i, _out_i = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_i, 1)

            # Externally advance target to 3 events.
            ev3 = _make_event(note="external-3", prior=temp_a_state["pending"][1])
            adv_state = deepcopy(temp_a_state)
            adv_state["pending"].append(
                {
                    "admission_no": adv_state["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            adv_state["next_admission_no"] += 1
            adv_state["chains"][ev3[1]] = ev3[2]
            target.write_bytes(json.dumps(adv_state, sort_keys=True, allow_nan=False).encode("utf-8"))

            rc_rm, out_rm = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_rm, 1)
            self.assertIn("resume_target_mismatch", out_rm["results"][0]["blocking_reasons"])
            self.assertTrue(temp_a.exists())

            temp_a.unlink()
            rc_im, out_im = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_im, 1)
            self.assertIn("idempotent_target_mismatch", out_im["results"][0]["blocking_reasons"])

        # Subcase 4: CLI validation rejects non-.json --receipt-path and dual receipt args.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            temp_a, _target, _ts, _tms = self._build_binding_files(root, "rb-pr9532-r13-cli")
            rc_ext, out_ext = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--receipt-path", str(meta / "manual.txt"),
                ]
            )
            self.assertEqual(rc_ext, 2)
            self.assertIn("invalid_receipt_filename", out_ext["blocking_reasons"])

            rc_dual, out_dual = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--receipt-path", str(meta / "manual.json"),
                    "--receipt-dir", str(meta / "archive"),
                ]
            )
            self.assertEqual(rc_dual, 2)
            self.assertIn("conflicting_receipt_locations", out_dual["blocking_reasons"])

    def test_pr9532_r14_empty_and_whitespace_explicit_paths_rejected_before_io(self) -> None:
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid1 = "rb-pr9532-r14-empty-1"
            bid2 = "rb-pr9532-r14-empty-2"
            temp1, target1, _ts1, _tms1 = self._build_binding_files(root, bid1)
            temp2, target2, _ts2, _tms2 = self._build_binding_files(root, bid2)
            raw_temp1, raw_target1 = temp1.read_bytes(), target1.read_bytes()
            raw_temp2, raw_target2 = temp2.read_bytes(), target2.read_bytes()
            desired_file = self._write_json(
                meta / "desired.json",
                {
                    "bindings": [],
                    "excluded": [
                        {"binding_id": bid1, "status": "retired"},
                        {"binding_id": bid2, "status": "retired"},
                    ],
                },
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # Explicit --temp-path "" / "   " / trailing slash MUST return rc=2 before I/O.
            for mode_flags in ([], ["--apply", "--operator-authorization", OP_AUTH]):
                for bad_temp, expected_reason in (
                    ("", "invalid_temp_path"),
                    ("   ", "invalid_temp_path"),
                    (f"{temp1.name}/", "invalid_temp_path"),
                    (".", "invalid_temp_path"),
                    ("..", "invalid_temp_path"),
                ):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", bad_temp,
                            "--receipt-dir", str(archive),
                            *mode_flags,
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc, 2, (mode_flags, bad_temp))
                    self.assertIn(expected_reason, out["blocking_reasons"], (mode_flags, bad_temp))
                    self.assertTrue(temp1.exists())
                    self.assertTrue(temp2.exists())
                    self.assertEqual(temp1.read_bytes(), raw_temp1)
                    self.assertEqual(temp2.read_bytes(), raw_temp2)
                    self.assertEqual(target1.read_bytes(), raw_target1)
                    self.assertEqual(target2.read_bytes(), raw_target2)
                    self.assertEqual(list(archive.iterdir()), [])

                # Empty/whitespace --state-root MUST return rc=2 before I/O.
                for bad_root in ("", "   "):
                    rc, out = _run_cli(
                        [
                            "--state-root", bad_root,
                            "--receipt-dir", str(archive),
                            *mode_flags,
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc, 2, (mode_flags, bad_root))
                    self.assertIn("invalid_state_root", out["blocking_reasons"])
                    self.assertEqual(list(archive.iterdir()), [])

                # Empty/whitespace explicit input file flags MUST return rc=2 before I/O.
                for flag_name, bad_val in (
                    ("--desired-state-file", ""),
                    ("--fleet-state-file", "   "),
                    ("--retirement-proof-file", ""),
                    ("--applied-events-file", "  "),
                    ("--runtime-manager-token-file", ""),
                    ("--telemetry-token-file", " "),
                ):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--receipt-dir", str(archive),
                            *mode_flags,
                            flag_name, bad_val,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc, 2, (mode_flags, flag_name))
                    self.assertIn("invalid_input_path", out["blocking_reasons"])
                    self.assertEqual(list(archive.iterdir()), [])

            # Positive control: omitting --temp-path runs batch mode and reconciles both bindings.
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--receipt-dir", str(archive),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertEqual(out_ok["candidate_count"], 2)
            self.assertFalse(temp1.exists())
            self.assertFalse(temp2.exists())

    def test_pr9532_r14_under_lock_archive_revalidation_blocks_toctou_race_17mb(self) -> None:
        from unittest.mock import patch

        def _build_17mb_pair(root: Path, bid_a: str, bid_c: str) -> Dict[str, Any]:
            temp_a, target_a, _ts_a, temp_a_state = self._build_binding_files(
                root,
                bid_a,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            ev3 = _make_event(note="r14-race-ev3", prior=temp_a_state["pending"][1])
            temp_b_state = deepcopy(temp_a_state)
            temp_b_state["pending"].append(
                {
                    "admission_no": temp_b_state["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            temp_b_state["next_admission_no"] += 1
            temp_b_state["chains"][ev3[1]] = ev3[2]
            temp_b = root / f"{target_a.name}.feedbeef.tmp"
            temp_b.write_bytes(json.dumps(temp_b_state, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(temp_b, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
            temp_c, target_c, _ts_c, _temp_c_state = self._build_binding_files(root, bid_c)
            return {
                "temp_a": temp_a,
                "target_a": target_a,
                "temp_b": temp_b,
                "temp_c": temp_c,
                "target_c": target_c,
            }

        def _run_interrupted_a(
            *,
            root: Path,
            temp_a: Path,
            manual_json: Path,
            desired_file: Path,
            fleet_file: Path,
        ) -> bytes:
            real_unlink = os.unlink

            def _fail_unlink_a(path: Any, *args: Any, **kwargs: Any) -> None:
                if Path(path).resolve(strict=False) == temp_a.resolve(strict=False):
                    raise OSError("simulated interrupt on unlink(tempA)")
                real_unlink(path, *args, **kwargs)

            with patch("os.unlink", side_effect=_fail_unlink_a):
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_a, 1)
            self.assertEqual(out_a["results"][0].get("unlink_status"), "pending_unlink")
            self.assertTrue(temp_a.exists())
            self.assertTrue(manual_json.exists())
            return Path(out_a["results"][0]["target_path"]).read_bytes()

        real_cli_discover = cli._discover_pending_receipt_candidates

        # Subcase A: single-temp sibling B pauses right after CLI archive scan;
        # A runs with manual.json and fails os.unlink(A); B resumes with other.json and MUST block under lock.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid_a, bid_c = "rb-pr9532-r14-race-a", "rb-pr9532-r14-race-c"
            fx = _build_17mb_pair(root, bid_a, bid_c)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid_a, "status": "retired"}, {"binding_id": bid_c, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            other_json = archive / "other.json"
            injected = {"done": False, "merged_2_bytes": b""}

            def _pause_b_then_run_a(*args: Any, **kwargs: Any) -> Dict[str, Any]:
                res = real_cli_discover(*args, **kwargs)
                if not injected["done"]:
                    injected["done"] = True
                    injected["merged_2_bytes"] = _run_interrupted_a(
                        root=root,
                        temp_a=fx["temp_a"],
                        manual_json=manual_json,
                        desired_file=desired_file,
                        fleet_file=fleet_file,
                    )
                return res

            with patch.object(cli, "_discover_pending_receipt_candidates", side_effect=_pause_b_then_run_a):
                rc_b, out_b = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(fx["temp_b"]),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(other_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_b, 1)
            self.assertIn("deferred_pending_target_receipt", out_b["results"][0]["blocking_reasons"])
            self.assertTrue(fx["temp_a"].exists())
            self.assertTrue(fx["temp_b"].exists())
            self.assertFalse(other_json.exists())
            self.assertEqual(fx["target_a"].read_bytes(), injected["merged_2_bytes"])
            self.assertEqual(len(json.loads(fx["target_a"].read_text(encoding="utf-8"))["pending"]), 2)

            # Exact resume of A succeeds, then B succeeds (2->3 events).
            rc_ra, out_ra = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(fx["temp_a"]),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ra, 0)
            self.assertEqual(out_ra["status"], "reconciled")
            self.assertFalse(fx["temp_a"].exists())

            rc_b2, out_b2 = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(fx["temp_b"]),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(other_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_b2, 0)
            self.assertEqual(out_b2["status"], "reconciled")
            self.assertFalse(fx["temp_b"].exists())
            self.assertEqual(len(json.loads(fx["target_a"].read_text(encoding="utf-8"))["pending"]), 3)

        # Subcase B: single-temp B on SAME tempA pauses right after CLI archive scan;
        # A runs with manual.json and fails os.unlink(A); B resumes with other.json and MUST block (1 receipt only).
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid_a, bid_c = "rb-pr9532-r14-same-a", "rb-pr9532-r14-same-c"
            fx = _build_17mb_pair(root, bid_a, bid_c)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid_a, "status": "retired"}, {"binding_id": bid_c, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            other_json = archive / "other.json"
            injected_same = {"done": False}

            def _pause_same_then_run_a(*args: Any, **kwargs: Any) -> Dict[str, Any]:
                res = real_cli_discover(*args, **kwargs)
                if not injected_same["done"]:
                    injected_same["done"] = True
                    _run_interrupted_a(
                        root=root,
                        temp_a=fx["temp_a"],
                        manual_json=manual_json,
                        desired_file=desired_file,
                        fleet_file=fleet_file,
                    )
                return res

            with patch.object(cli, "_discover_pending_receipt_candidates", side_effect=_pause_same_then_run_a):
                rc_dup, out_dup = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(fx["temp_a"]),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(other_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_dup, 1)
            self.assertIn("unresolved_pending_receipt", out_dup["results"][0]["blocking_reasons"])
            self.assertTrue(fx["temp_a"].exists())
            self.assertFalse(other_json.exists())
            self.assertEqual([p.name for p in archive.iterdir()], ["manual.json"])

            rc_ra2, out_ra2 = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(fx["temp_a"]),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ra2, 0)
            self.assertEqual(out_ra2["status"], "reconciled")
            self.assertEqual([p.name for p in archive.iterdir()], ["manual.json"])
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

        # Subcase C: batch --receipt-dir pauses right after CLI archive scan;
        # A runs with manual.json and fails os.unlink(A); batch resumes -> A & B blocked under lock, C succeeds.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid_a, bid_c = "rb-pr9532-r14-batch-a", "rb-pr9532-r14-batch-c"
            fx = _build_17mb_pair(root, bid_a, bid_c)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid_a, "status": "retired"}, {"binding_id": bid_c, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            injected_batch = {"done": False, "merged_2_bytes": b""}

            def _pause_batch_then_run_a(*args: Any, **kwargs: Any) -> Dict[str, Any]:
                res = real_cli_discover(*args, **kwargs)
                if not injected_batch["done"]:
                    injected_batch["done"] = True
                    injected_batch["merged_2_bytes"] = _run_interrupted_a(
                        root=root,
                        temp_a=fx["temp_a"],
                        manual_json=manual_json,
                        desired_file=desired_file,
                        fleet_file=fleet_file,
                    )
                return res

            with patch.object(cli, "_discover_pending_receipt_candidates", side_effect=_pause_batch_then_run_a):
                rc_sc, out_sc = _run_cli(
                    [
                        "--state-root", str(root),
                        "--receipt-dir", str(archive),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_sc, 1)
            self.assertEqual(out_sc["status"], "blocked")
            by_temp = {Path(r["temp_path"]).name: r for r in out_sc["results"]}
            self.assertEqual(by_temp[fx["temp_a"].name]["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", by_temp[fx["temp_a"].name]["blocking_reasons"])
            self.assertEqual(by_temp[fx["temp_b"].name]["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", by_temp[fx["temp_b"].name]["blocking_reasons"])
            self.assertEqual(by_temp[fx["temp_c"].name]["status"], "reconciled")
            self.assertTrue(fx["temp_a"].exists())
            self.assertTrue(fx["temp_b"].exists())
            self.assertFalse(fx["temp_c"].exists())
            self.assertEqual(fx["target_a"].read_bytes(), injected_batch["merged_2_bytes"])

            rc_ra3, out_ra3 = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(fx["temp_a"]),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ra3, 0)
            self.assertEqual(out_ra3["status"], "reconciled")

            rc_sc2, out_sc2 = _run_cli(
                [
                    "--state-root", str(root),
                    "--receipt-dir", str(archive),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_sc2, 0)
            self.assertEqual(out_sc2["status"], "reconciled")
            self.assertFalse(fx["temp_b"].exists())
            self.assertEqual(len(json.loads(fx["target_a"].read_text(encoding="utf-8"))["pending"]), 3)

    def test_pr9532_r14_relative_state_root_stable_identities_and_ambiguous_receipts(self) -> None:
        from unittest.mock import patch

        old_cwd = os.getcwd()
        try:
            # Subcase A: relative --state-root state from parent persists canonical absolute identities
            # so sibling runs from a different cwd see A as same-root and defer properly.
            with tempfile.TemporaryDirectory() as parent_d, tempfile.TemporaryDirectory() as other_cwd_d, tempfile.TemporaryDirectory() as meta_d:
                parent = Path(parent_d)
                other_cwd = Path(other_cwd_d)
                meta = Path(meta_d)
                root = parent / "state"
                root.mkdir(parents=True, exist_ok=True)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)

                bid_a, bid_c = "rb-pr9532-r14-rel-a", "rb-pr9532-r14-rel-c"
                temp_a, target_a, _ts_a, temp_a_state = self._build_binding_files(root, bid_a)
                ev3 = _make_event(note="rel-ev3", prior=temp_a_state["pending"][1])
                temp_b_state = deepcopy(temp_a_state)
                temp_b_state["pending"].append(
                    {
                        "admission_no": temp_b_state["next_admission_no"],
                        "journey_id": ev3[1],
                        "event_id": ev3[0]["event_id"],
                        "sequence_no": ev3[2]["sequence_no"],
                        "payload": ev3[0],
                    }
                )
                temp_b_state["next_admission_no"] += 1
                temp_b_state["chains"][ev3[1]] = ev3[2]
                temp_b = root / f"{target_a.name}.feedbeef.tmp"
                temp_b.write_bytes(json.dumps(temp_b_state, sort_keys=True, allow_nan=False).encode("utf-8"))
                os.utime(temp_b, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                temp_c, target_c, _ts_c, _temp_c_state = self._build_binding_files(root, bid_c)

                desired_file = self._write_json(
                    meta / "desired.json",
                    {"bindings": [], "excluded": [{"binding_id": bid_a, "status": "retired"}, {"binding_id": bid_c, "status": "retired"}]},
                )
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                manual_json = archive / "manual.json"
                other_json = archive / "other.json"

                os.chdir(parent)
                real_unlink = os.unlink

                def _fail_unlink_rel(path: Any, *args: Any, **kwargs: Any) -> None:
                    if Path(path).resolve(strict=False) == temp_a.resolve(strict=False):
                        raise OSError("simulated interrupt")
                    real_unlink(path, *args, **kwargs)

                with patch("os.unlink", side_effect=_fail_unlink_rel):
                    rc_a, out_a = _run_cli(
                        [
                            "--state-root", "state",
                            "--temp-path", temp_a.name,
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(rc_a, 1)
                saved_a = json.loads(manual_json.read_text(encoding="utf-8"))
                self.assertEqual(saved_a["unlink_status"], "pending_unlink")
                self.assertTrue(Path(saved_a["temp_path"]).is_absolute())
                self.assertTrue(Path(saved_a["target_path"]).is_absolute())
                self.assertEqual(saved_a["temp_path"], str(cli._canonicalize_leaf_path(temp_a)))
                self.assertEqual(saved_a["target_path"], str(cli._canonicalize_leaf_path(target_a)))
                merged_2_bytes = target_a.read_bytes()

                # From a completely different cwd with absolute --state-root, sibling B is blocked (single and batch).
                os.chdir(other_cwd)
                rc_bs, out_bs = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(other_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_bs, 1)
                self.assertIn("deferred_pending_target_receipt", out_bs["results"][0]["blocking_reasons"])
                self.assertTrue(temp_b.exists())
                self.assertFalse(other_json.exists())
                self.assertEqual(target_a.read_bytes(), merged_2_bytes)

                rc_bb, out_bb = _run_cli(
                    [
                        "--state-root", str(root),
                        "--receipt-dir", str(archive),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_bb, 1)
                by_temp = {Path(r["temp_path"]).name: r for r in out_bb["results"] if r.get("temp_path")}
                self.assertEqual(by_temp[temp_c.name]["status"], "reconciled")
                self.assertFalse(temp_c.exists())
                self.assertTrue(temp_a.exists())
                self.assertTrue(temp_b.exists())

                # Retry A from original cwd succeeds, then sibling B succeeds (2->3 events).
                os.chdir(parent)
                rc_ra, out_ra = _run_cli(
                    [
                        "--state-root", "state",
                        "--temp-path", temp_a.name,
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_ra, 0)
                self.assertEqual(out_ra["status"], "reconciled")
                self.assertFalse(temp_a.exists())

                os.chdir(other_cwd)
                rc_b_ok, out_b_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(other_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_b_ok, 0)
                self.assertEqual(out_b_ok["status"], "reconciled")
                self.assertFalse(temp_b.exists())
                self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 3)

            # Subcase B: hand-crafted relative-path existing receipts fail closed from any cwd.
            with tempfile.TemporaryDirectory() as parent_d, tempfile.TemporaryDirectory() as other_cwd_d, tempfile.TemporaryDirectory() as meta_d:
                parent = Path(parent_d)
                other_cwd = Path(other_cwd_d)
                meta = Path(meta_d)
                root = parent / "state"
                root.mkdir(parents=True, exist_ok=True)
                bid_a, bid_c = "rb-pr9532-r14-ambig-a", "rb-pr9532-r14-ambig-c"
                temp_a, target_a, _ts_a, _temp_a_state = self._build_binding_files(root, bid_a)
                temp_c, target_c, _ts_c, _temp_c_state = self._build_binding_files(root, bid_c)
                desired_file = self._write_json(
                    meta / "desired.json",
                    {"bindings": [], "excluded": [{"binding_id": bid_a, "status": "retired"}, {"binding_id": bid_c, "status": "retired"}]},
                )
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

                for lbl, rel_temp, rel_target, unlink_st, expect_c_blocked in (
                    ("pending_rel_pair", f"state/{temp_a.name}", f"state/{target_a.name}", "pending_unlink", False),
                    ("unlinked_rel_pair", f"state/{temp_a.name}", f"state/{target_a.name}", "unlinked", False),
                    ("unattributable_rel", "state/opaque.tmp", "state/opaque.json", "pending_unlink", True),
                ):
                    arch = meta / f"arch-{lbl}"
                    arch.mkdir(parents=True, exist_ok=True)
                    self._write_json(
                        arch / "legacy-rel.json",
                        {
                            "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                            "operator_authorization": OP_AUTH,
                            "reconciled_at": "2026-12-30T06:22:37Z",
                            "action": "merge_and_unlink",
                            "temp_path": rel_temp,
                            "target_path": rel_target,
                            "age_seconds": 90000,
                            "unlink_status": unlink_st,
                            "unlinked_at": None if unlink_st == "pending_unlink" else "2026-12-30T06:23:00Z",
                        },
                    )
                    os.chdir(other_cwd)
                    rc_a, out_a = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp_a),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(arch / "other-a.json"),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_a, 1, lbl)
                    self.assertIn("unresolved_pending_receipt", out_a["results"][0]["blocking_reasons"], lbl)
                    self.assertTrue(temp_a.exists(), lbl)

                    rc_c, out_c = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp_c),
                            "--receipt-path", str(arch / "check-c.json"),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_c, 0, lbl)
                    if expect_c_blocked:
                        self.assertEqual(out_c["status"], "dry_run_blocked", lbl)
                        self.assertIn("unresolved_pending_receipt", out_c["results"][0]["blocking_reasons"], lbl)
                    else:
                        self.assertEqual(out_c["status"], "dry_run_eligible", lbl)
        finally:
            os.chdir(old_cwd)

    def test_pr9532_r15_post_archive_identity_revalidation_prevents_event_loss_17mb(self) -> None:
        from unittest.mock import patch
        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr

        def _atomic_write_outbox(dest: Path, state: Dict[str, Any], mtime_ns: int = STALE_MTIME_NS) -> bytes:
            raw = json.dumps(state, sort_keys=True, allow_nan=False).encode("utf-8")
            tmp = dest.parent / f".swap.{dest.name}.{os.getpid()}.tmp"
            tmp.write_bytes(raw)
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
            os.replace(tmp, dest)
            return raw

        def _make_3event_state(base_state: Dict[str, Any], note: str) -> Dict[str, Any]:
            ev3 = _make_event(note=note, prior=base_state["pending"][-1])
            st = deepcopy(base_state)
            st["pending"].append(
                {
                    "admission_no": st["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            st["next_admission_no"] += 1
            st["chains"][ev3[1]] = ev3[2]
            return st

        # Subcase 1: Fresh apply pre-unlink archive scan sees temp atomically replaced with 3-event outbox.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r15-fresh-unlink"
            temp, target, _ts, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            three_event_temp_raw = json.dumps(
                _make_3event_state(temp_state, "r15-fresh-temp-ev3"),
                sort_keys=True,
                allow_nan=False,
            ).encode("utf-8")
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            z_json = archive / "z.json"
            z_json.write_text("{}", encoding="utf-8")
            injected = {"done": False}
            real_inspect = pfr._inspect_receipt

            def _wrap_inspect_fresh(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if (
                    not injected["done"]
                    and Path(path).name == "z.json"
                    and manual_json.exists()
                ):
                    injected["done"] = True
                    swap = temp.parent / f".swap.{temp.name}"
                    swap.write_bytes(three_event_temp_raw)
                    os.utime(swap, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                    os.replace(swap, temp)
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_inspect_fresh):
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertTrue(injected["done"])
            self.assertEqual(rc, 1)
            self.assertIn("temp_changed_before_unlink", out["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), three_event_temp_raw)
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 2)
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

        # Subcase 2: Pre-replace archive scan (merge staging exists) sees target replaced with 3-event outbox.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r15-prereplace"
            temp, target, _ts, temp_state = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            three_event_target_raw = json.dumps(
                _make_3event_state(temp_state, "r15-prereplace-target-ev3"),
                sort_keys=True,
                allow_nan=False,
            ).encode("utf-8")
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            z_json = archive / "z.json"
            z_json.write_text("{}", encoding="utf-8")
            injected = {"done": False}
            real_inspect = pfr._inspect_receipt

            def _wrap_inspect_prereplace(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if not injected["done"] and Path(path).name == "z.json":
                    has_staging = any(
                        p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                        for p in root.iterdir()
                    )
                    if has_staging:
                        injected["done"] = True
                        swap = target.parent / f".swap.{target.name}"
                        swap.write_bytes(three_event_target_raw)
                        os.replace(swap, target)
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_inspect_prereplace):
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertTrue(injected["done"])
            self.assertEqual(rc, 1)
            self.assertIn("stat_changed_before_replace", out["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), three_event_target_raw)
            self.assertTrue(temp.exists())
            self.assertFalse(manual_json.exists())
            self.assertEqual(
                [p for p in root.iterdir() if p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")],
                [],
            )

        # Subcase 3: Resumed pending_unlink final pre-unlink archive scan sees temp replaced with 3-event outbox.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r15-resume-unlink"
            temp, target, _ts, temp_state = self._build_binding_files(root, bid)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            real_unlink = os.unlink

            def _fail_unlink_once(path: Any, *args: Any, **kwargs: Any) -> None:
                if Path(path).resolve(strict=False) == temp.resolve(strict=False):
                    raise OSError("simulated unlink interrupt")
                real_unlink(path, *args, **kwargs)

            with patch("os.unlink", side_effect=_fail_unlink_once):
                rc_init, _out_init = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_init, 1)
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            three_event_temp_raw = json.dumps(
                _make_3event_state(temp_state, "r15-resume-temp-ev3"),
                sort_keys=True,
                allow_nan=False,
            ).encode("utf-8")
            z_json = archive / "z.json"
            z_json.write_text("{}", encoding="utf-8")
            z_hits = {"count": 0}
            real_inspect = pfr._inspect_receipt

            def _wrap_inspect_resume(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if Path(path).name == "z.json":
                    z_hits["count"] += 1
                    # Hit 1: CLI pre-scan, Hit 2: initial under-lock archive scan, Hit 3: final pre-unlink archive scan.
                    if z_hits["count"] == 3:
                        swap = temp.parent / f".swap.{temp.name}"
                        swap.write_bytes(three_event_temp_raw)
                        os.utime(swap, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                        os.replace(swap, temp)
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_inspect_resume):
                rc_res, out_res = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(z_hits["count"], 3)
            self.assertEqual(rc_res, 1)
            self.assertIn("temp_changed_before_unlink", out_res["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), three_event_temp_raw)
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_pr9532_r15_symlink_dotdot_filesystem_order_and_raw_dot_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as base_d, tempfile.TemporaryDirectory() as meta_d:
            base = Path(base_d)
            meta = Path(meta_d)
            a_state = base / "a" / "state"
            b_state = base / "b" / "state"
            a_arch = base / "a" / "archive"
            b_arch = base / "b" / "archive"
            b_nested = base / "b" / "nested"
            for d in (a_state, b_state, a_arch, b_arch, b_nested):
                d.mkdir(parents=True, exist_ok=True)
            link = base / "a" / "link"
            os.symlink(str(b_nested), str(link))
            regfile = base / "a" / "regfile"
            regfile.write_text("not-a-dir", encoding="utf-8")

            bid = "rb-pr9532-r15-symdot"
            temp_a, target_a, _tsa, _tma = self._build_binding_files(a_state, bid)
            temp_b, target_b, _tsb, _tmb = self._build_binding_files(b_state, bid)
            raw_temp_a, raw_target_a = temp_a.read_bytes(), target_a.read_bytes()
            raw_temp_b, raw_target_b = temp_b.read_bytes(), target_b.read_bytes()
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # Batch mode via a/link/../state and a/link/../archive MUST mutate b/state and b/archive ONLY.
            rc_batch, out_batch = _run_cli(
                [
                    "--state-root", str(link / ".." / "state"),
                    "--receipt-dir", str(link / ".." / "archive"),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_batch, 0)
            self.assertEqual(out_batch["status"], "reconciled")
            self.assertFalse(temp_b.exists())
            self.assertTrue(len(list(b_arch.iterdir())) == 1)
            self.assertTrue(temp_a.exists())
            self.assertEqual(temp_a.read_bytes(), raw_temp_a)
            self.assertEqual(target_a.read_bytes(), raw_target_a)
            self.assertEqual(list(a_arch.iterdir()), [])

            # Single-temp mode via a/link/../state and a/link/../archive MUST mutate b/state ONLY.
            bid_s = "rb-pr9532-r15-symdot-single"
            temp_as, target_as, _tsas, _tmas = self._build_binding_files(a_state, bid_s)
            temp_bs, target_bs, _tsbs, _tmbs = self._build_binding_files(b_state, bid_s)
            raw_temp_as, raw_target_as = temp_as.read_bytes(), target_as.read_bytes()
            desired_s = self._write_json(
                meta / "desired_s.json",
                {"bindings": [], "excluded": [{"binding_id": bid_s, "status": "retired"}]},
            )
            rc_single, out_single = _run_cli(
                [
                    "--state-root", str(link / ".." / "state"),
                    "--temp-path", f"{link}/../state/{temp_bs.name}",
                    "--receipt-path", f"{link}/../archive/manual-single.json",
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(desired_s),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_single, 0)
            self.assertEqual(out_single["status"], "reconciled")
            self.assertFalse(temp_bs.exists())
            self.assertTrue((b_arch / "manual-single.json").exists())
            saved_single = json.loads((b_arch / "manual-single.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_single["temp_path"], str(temp_bs.resolve(strict=False)))
            self.assertEqual(saved_single["target_path"], str(target_bs.resolve(strict=False)))
            self.assertTrue(temp_as.exists())
            self.assertEqual(temp_as.read_bytes(), raw_temp_as)
            self.assertEqual(target_as.read_bytes(), raw_target_as)
            self.assertFalse((a_arch / "manual-single.json").exists())

            # Archive scan via a/link/../archive reads b/archive (ignores corrupt file in a/archive).
            bid_ar = "rb-pr9532-r15-symdot-arch"
            temp_bar, target_bar, _tsbar, _tmbar = self._build_binding_files(b_state, bid_ar)
            desired_ar = self._write_json(
                meta / "desired_ar.json",
                {"bindings": [], "excluded": [{"binding_id": bid_ar, "status": "retired"}]},
            )
            (a_arch / "corrupt.json").write_text("{not-json", encoding="utf-8")
            rc_arch_ok, out_arch_ok = _run_cli(
                [
                    "--state-root", str(link / ".." / "state"),
                    "--temp-path", temp_bar.name,
                    "--receipt-path", f"{link}/../archive/arch-ok.json",
                    "--desired-state-file", str(desired_ar),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_arch_ok, 0)
            self.assertEqual(out_arch_ok["status"], "dry_run_eligible")

            (b_arch / "corrupt.json").write_text("{not-json", encoding="utf-8")
            rc_arch_blk, out_arch_blk = _run_cli(
                [
                    "--state-root", str(link / ".." / "state"),
                    "--temp-path", temp_bar.name,
                    "--receipt-path", f"{link}/../archive/arch-blk.json",
                    "--desired-state-file", str(desired_ar),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_arch_blk, 0)
            self.assertEqual(out_arch_blk["status"], "dry_run_blocked")
            self.assertIn("unresolved_pending_receipt", out_arch_blk["results"][0]["blocking_reasons"])
            (b_arch / "corrupt.json").unlink()

            # Leaf symlink preservation through a/link/../state.
            sym_t = b_state / f"{target_bar.name}.sym99999.tmp"
            sym_t.symlink_to(temp_bar)
            rc_sym, out_sym = _run_cli(
                [
                    "--state-root", str(link / ".." / "state"),
                    "--temp-path", f"{link}/../state/{sym_t.name}",
                    "--receipt-path", f"{link}/../archive/sym.json",
                    "--desired-state-file", str(desired_ar),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_sym, 0)
            self.assertIn("temp_not_regular", out_sym["results"][0]["blocking_reasons"])
            self.assertTrue(sym_t.is_symlink())
            self.assertTrue(temp_bar.exists())
            sym_t.unlink()

            # Raw final dot components and invalid traversal prefixes rejected BEFORE I/O (rc=2).
            raw_temp_bar = temp_bar.read_bytes()
            for bad_temp in (f"{temp_bar}/.", f"{temp_bar}/./.", f"{temp_bar}/.."):
                rc_t, out_t = _run_cli(
                    [
                        "--state-root", str(b_state),
                        "--temp-path", bad_temp,
                        "--receipt-path", str(b_arch / "should-not-exist.json"),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--desired-state-file", str(desired_ar),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_t, 2, bad_temp)
                self.assertIn("invalid_temp_path", out_t["blocking_reasons"], bad_temp)
                self.assertTrue(temp_bar.exists())
                self.assertEqual(temp_bar.read_bytes(), raw_temp_bar)
                self.assertFalse((b_arch / "should-not-exist.json").exists())

            for bad_rp in (f"{b_arch}/manual.json/.", f"{b_arch}/manual.json/.."):
                rc_r, out_r = _run_cli(
                    [
                        "--state-root", str(b_state),
                        "--temp-path", str(temp_bar),
                        "--receipt-path", bad_rp,
                        "--desired-state-file", str(desired_ar),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_r, 2, bad_rp)
                self.assertIn("invalid_receipt_filename", out_r["blocking_reasons"], bad_rp)

            for bad_sr in (f"{base}/a/nonexistent/../state", f"{regfile}/../state", f"{b_state}/."):
                rc_sr, out_sr = _run_cli(
                    [
                        "--state-root", bad_sr,
                        "--receipt-dir", str(b_arch),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--desired-state-file", str(desired_ar),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_sr, 2, bad_sr)
                self.assertIn("invalid_state_root", out_sr["blocking_reasons"], bad_sr)
                self.assertTrue(temp_bar.exists())

            for bad_rd in (f"{base}/a/nonexistent/../archive", f"{b_arch}/."):
                rc_rd, out_rd = _run_cli(
                    [
                        "--state-root", str(b_state),
                        "--receipt-dir", bad_rd,
                        "--desired-state-file", str(desired_ar),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_rd, 2, bad_rd)
                self.assertIn("invalid_receipt_dir", out_rd["blocking_reasons"], bad_rd)

            rc_inp, out_inp = _run_cli(
                [
                    "--state-root", str(b_state),
                    "--receipt-dir", str(b_arch),
                    "--desired-state-file", f"{desired_ar}/.",
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_inp, 2)
            self.assertIn("invalid_input_path", out_inp["blocking_reasons"])

    def test_pr9532_r15_missing_temp_pending_finalize_locks_and_drift(self) -> None:
        import fcntl
        from unittest.mock import patch
        from services.foundation.reliable_delivery import atomic_write_guard
        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r15-missing-temp"
            temp, target, _ts, temp_state = self._build_binding_files(root, bid)
            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            z_json = archive / "z.json"
            z_json.write_text("{}", encoding="utf-8")

            # Initial apply unlinks temp but fails conditional finalize -> missing temp + pending_unlink receipt.
            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated post-unlink crash"),
            ):
                rc_init, out_init = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_init, 1)
            self.assertFalse(temp.exists())
            self.assertEqual(out_init["results"][0]["unlink_status"], "unlinked_receipt_pending")
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            two_event_target_raw = target.read_bytes()

            # 1. Contention on atomic_write_guard(target) fails closed; receipt stays pending_unlink.
            with atomic_write_guard(target, blocking=True) as held:
                self.assertTrue(held)
                rc_g, out_g = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_g, 1)
            self.assertIn("directory_lock_contended", out_g["results"][0]["blocking_reasons"])
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 2. Contention on existing target .lock file fails closed; receipt stays pending_unlink.
            lock_file = target.with_name(f"{target.name}.lock")
            lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                rc_l, out_l = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            lock_file.unlink()
            self.assertEqual(rc_l, 1)
            self.assertIn("target_lock_contended", out_l["results"][0]["blocking_reasons"])
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Temp recreated during unrelated archive read (z.json) blocks finalize and preserves temp.
            ev3 = _make_event(note="r15-recreated-temp-ev3", prior=temp_state["pending"][-1])
            three_event_state = deepcopy(temp_state)
            three_event_state["pending"].append(
                {
                    "admission_no": three_event_state["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            three_event_state["next_admission_no"] += 1
            three_event_state["chains"][ev3[1]] = ev3[2]
            three_event_raw = json.dumps(three_event_state, sort_keys=True, allow_nan=False).encode("utf-8")

            z_hits = {"count": 0}
            real_inspect = pfr._inspect_receipt

            def _recreate_temp_on_z(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if Path(path).name == "z.json":
                    z_hits["count"] += 1
                    if z_hits["count"] == 2:
                        temp.write_bytes(three_event_raw)
                        os.utime(temp, ns=(STALE_MTIME_NS, STALE_MTIME_NS))
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_recreate_temp_on_z):
                rc_rt, out_rt = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(z_hits["count"], 2)
            self.assertEqual(rc_rt, 1)
            self.assertIn("temp_recreated_before_finalize", out_rt["results"][0]["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), three_event_raw)
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            temp.unlink()

            # 4. Target mutated during unrelated archive read (z.json) blocks finalize and preserves 3-event target.
            z_hits["count"] = 0

            def _mutate_target_on_z(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if Path(path).name == "z.json":
                    z_hits["count"] += 1
                    if z_hits["count"] == 2:
                        swap = target.parent / f".swap.{target.name}"
                        swap.write_bytes(three_event_raw)
                        os.replace(swap, target)
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_mutate_target_on_z):
                rc_mt, out_mt = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(z_hits["count"], 2)
            self.assertEqual(rc_mt, 1)
            self.assertIn("idempotent_target_mismatch", out_mt["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), three_event_raw)
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 5. Positive control: restore 2-event target with temp absent and no contention -> finalizes cleanly.
            swap = target.parent / f".swap.{target.name}"
            swap.write_bytes(two_event_target_raw)
            os.replace(swap, target)
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["results"][0]["status"], "already_reconciled")
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

    def test_pr9532_r16_symlink_dotdot_broken_chain_and_receipt_dir_creation_17mb(self) -> None:
        with tempfile.TemporaryDirectory() as base_d, tempfile.TemporaryDirectory() as meta_d:
            base = Path(base_d)
            meta = Path(meta_d)
            state = base / "state"
            archive = base / "archive"
            state.mkdir(parents=True, exist_ok=True)
            archive.mkdir(parents=True, exist_ok=True)

            # Symlinks whose expansions traverse through missing directories:
            # old -> missing/../state, old2 -> missing/.., old_arch -> missing/../archive
            old_state = base / "old"
            os.symlink("missing/../state", str(old_state))
            old2 = base / "old2"
            os.symlink("missing/..", str(old2))
            old_arch = base / "old_arch"
            os.symlink("missing/../archive", str(old_arch))
            # Symlink loop: loop_a <-> loop_b
            loop_a = base / "loop_a"
            loop_b = base / "loop_b"
            os.symlink(str(loop_b), str(loop_a))
            os.symlink(str(loop_a), str(loop_b))
            # Valid symlink to archive
            arch_link = base / "arch_link"
            os.symlink(str(archive), str(arch_link))

            bid = "rb-pr9532-r16-symdot-17mb"
            temp, target, _ts, _tms = self._build_binding_files(
                state,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_temp_sig = os.lstat(temp)
            raw_target_bytes = target.read_bytes()
            self.assertEqual(raw_temp_sig.st_size, 17_416_364)
            self.assertEqual(len(raw_target_bytes), 17_405_853)
            self.assertEqual(len(json.loads(raw_target_bytes)["pending"]), 1)

            desired_file = self._write_json(
                meta / "desired.json",
                {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]},
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})

            # 1. old -> missing/../state via --temp-path old/<temp-name>
            rc1, out1 = _run_cli(
                [
                    "--state-root", str(state),
                    "--temp-path", f"{old_state}/{temp.name}",
                    "--receipt-path", str(archive / "a.json"),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc1, 2)
            self.assertIn("invalid_temp_path", out1["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 1)
            self.assertEqual(target.read_bytes(), raw_target_bytes)
            self.assertFalse((archive / "a.json").exists())

            # 2. old2 -> missing/.. via --state-root old2/state + bare temp name
            rc2, out2 = _run_cli(
                [
                    "--state-root", f"{old2}/state",
                    "--temp-path", temp.name,
                    "--receipt-path", str(archive / "a.json"),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc2, 2)
            self.assertIn("invalid_state_root", out2["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(target.read_bytes(), raw_target_bytes)
            self.assertFalse((archive / "a.json").exists())

            # 3. old_arch -> missing/../archive via --receipt-path old_arch/a.json and variants
            for bad_rp, label in (
                (f"{old_arch}/a.json", "old_arch_direct"),
                (f"{old_arch}/new_sub/a.json", "old_arch_new_sub"),
                (f"{archive}/new_sub/../other/a.json", "missing_dir_dotdot"),
                (f"{loop_a}/a.json", "symlink_loop"),
            ):
                rc_r, out_r = _run_cli(
                    [
                        "--state-root", str(state),
                        "--temp-path", temp.name,
                        "--receipt-path", bad_rp,
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_r, 2, label)
                self.assertIn("invalid_receipt_filename", out_r["blocking_reasons"], label)
                self.assertTrue(temp.exists(), label)
                self.assertEqual(target.read_bytes(), raw_target_bytes, label)
                self.assertEqual(list(archive.iterdir()), [], label)

            for bad_rd, label in (
                (str(old_arch), "old_arch_dir"),
                (f"{old_arch}/new_sub", "old_arch_new_sub_dir"),
                (str(loop_a), "loop_dir"),
            ):
                rc_d, out_d = _run_cli(
                    [
                        "--state-root", str(state),
                        "--receipt-dir", bad_rd,
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_d, 2, label)
                self.assertIn("invalid_receipt_dir", out_d["blocking_reasons"], label)
                self.assertTrue(temp.exists(), label)
                self.assertEqual(list(archive.iterdir()), [], label)

            # 4. Leaf symlink under valid symlinked parent still returns temp_not_regular.
            parent_dir = base / "parent_dir"
            parent_nested = base / "nested"
            parent_dir.mkdir(parents=True, exist_ok=True)
            parent_nested.mkdir(parents=True, exist_ok=True)
            parent_link = parent_dir / "link"
            os.symlink(str(parent_nested), str(parent_link))
            sym_leaf = state / f"{target.name}.sym99999.tmp"
            sym_leaf.symlink_to(temp)
            rc_sym, out_sym = _run_cli(
                [
                    "--state-root", str(parent_link / ".." / "state"),
                    "--temp-path", f"{parent_link}/../state/{sym_leaf.name}",
                    "--receipt-path", str(archive / "sym.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_sym, 0)
            self.assertIn("temp_not_regular", out_sym["results"][0]["blocking_reasons"])
            self.assertTrue(sym_leaf.is_symlink())
            sym_leaf.unlink()

            # 5. Genuine new receipt subdirectories are permitted and reachable via supplied name.
            new_rp = archive / "new_sub" / "nested" / "a.json"
            rc_ok, out_ok = _run_cli(
                [
                    "--state-root", str(state),
                    "--temp-path", temp.name,
                    "--receipt-path", str(new_rp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(out_ok["status"], "reconciled")
            self.assertFalse(temp.exists())
            self.assertTrue(new_rp.is_file())
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 2)

            # Also verify genuine new subdir via valid symlinked archive parent (single) and batch.
            bid2 = "rb-pr9532-r16-symdot-2"
            temp2, target2, _ts2, _tms2 = self._build_binding_files(state, bid2)
            bid3 = "rb-pr9532-r16-symdot-3"
            temp3, target3, _ts3, _tms3 = self._build_binding_files(state, bid3)
            des23 = self._write_json(
                meta / "desired23.json",
                {
                    "bindings": [],
                    "excluded": [
                        {"binding_id": bid2, "status": "retired"},
                        {"binding_id": bid3, "status": "retired"},
                    ],
                },
            )
            supplied_link_rp = f"{arch_link}/new_sub2/b.json"
            rc_l, out_l = _run_cli(
                [
                    "--state-root", str(state),
                    "--temp-path", temp2.name,
                    "--receipt-path", supplied_link_rp,
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(des23),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_l, 0)
            self.assertEqual(out_l["status"], "reconciled")
            self.assertTrue(Path(supplied_link_rp).is_file())
            self.assertEqual(
                Path(supplied_link_rp).stat().st_ino,
                (archive / "new_sub2" / "b.json").stat().st_ino,
            )

            new_batch_dir = archive / "new_batch_dir"
            rc_b, out_b = _run_cli(
                [
                    "--state-root", str(state),
                    "--receipt-dir", str(new_batch_dir),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--desired-state-file", str(des23),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_b, 0)
            self.assertEqual(out_b["status"], "reconciled")
            self.assertFalse(temp3.exists())
            self.assertEqual(len(list(new_batch_dir.iterdir())), 1)

    def test_pr9532_r16_archive_receipt_visibility_exclusions_unresolvable_and_contradictory_17mb(
        self,
    ) -> None:
        from unittest.mock import patch
        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr

        def _append_event(base_state: Dict[str, Any], note: str) -> Dict[str, Any]:
            ev = _make_event(note=note, prior=base_state["pending"][-1])
            st = deepcopy(base_state)
            st["pending"].append(
                {
                    "admission_no": st["next_admission_no"],
                    "journey_id": ev[1],
                    "event_id": ev[0]["event_id"],
                    "sequence_no": ev[2]["sequence_no"],
                    "payload": ev[0],
                }
            )
            st["next_admission_no"] += 1
            st["chains"][ev[1]] = ev[2]
            return st

        with (
            tempfile.TemporaryDirectory() as state_d,
            tempfile.TemporaryDirectory() as other_d,
            tempfile.TemporaryDirectory() as meta_d,
        ):
            root = Path(state_d)
            other_root = Path(other_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)

            bid_a = "rb-pr9532-r16-pair-a"
            bid_c = "rb-pr9532-r16-indep-c"
            bid_x = "rb-pr9532-r16-conflict-x"
            temp_a, target_a, t_state_a, temp_a_state = self._build_binding_files(
                root,
                bid_a,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            temp_b_state = _append_event(temp_a_state, "b-unique-ev3")
            temp_b = root / f"{target_a.name}.22222222.tmp"
            temp_b.write_bytes(json.dumps(temp_b_state, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(temp_b, ns=(STALE_MTIME_NS, STALE_MTIME_NS))

            temp_c, target_c, _tc_s, _tc_m = self._build_binding_files(root, bid_c)
            temp_x, target_x, _tx_s, _tx_m = self._build_binding_files(root, bid_x)
            other_temp = other_root / f"{_binding_state_filename('rb-r16-other')}.lifecycle-outbox.json.999999.tmp"
            other_target = other_root / f"{_binding_state_filename('rb-r16-other')}.lifecycle-outbox.json"

            desired_file = self._write_json(
                meta / "desired.json",
                {
                    "bindings": [],
                    "excluded": [
                        {"binding_id": bid_a, "status": "retired"},
                        {"binding_id": bid_c, "status": "retired"},
                        {"binding_id": bid_x, "status": "retired"},
                    ],
                },
            )
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            desired_obj = json.loads(desired_file.read_text(encoding="utf-8"))
            fleet_obj = json.loads(fleet_file.read_text(encoding="utf-8"))

            # 1. Direct service rejects non-discoverable receipt filename before mutation.
            bad_audit_rp = archive / "receipt.audit"
            res_audit = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=bad_audit_rp,
                operator_authorization=OP_AUTH,
                now_ns=int(FIXED_NOW_EPOCH * 10**9),
                desired_state=desired_obj,
                fleet_state=fleet_obj,
            )
            self.assertEqual(res_audit["status"], "blocked")
            self.assertIn("invalid_receipt_filename", res_audit["blocking_reasons"])
            self.assertFalse(bad_audit_rp.exists())
            self.assertTrue(temp_a.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 1)

            # 2. Interrupt unlink(A) leaving normal pending archive/receipt.json (target_a at 2 events).
            pending_json = archive / "receipt.json"
            with patch.object(pfr.os, "unlink", side_effect=OSError("simulated unlink crash")):
                res_int = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=pending_json,
                    operator_authorization=OP_AUTH,
                    now_ns=int(FIXED_NOW_EPOCH * 10**9),
                    desired_state=desired_obj,
                    fleet_state=fleet_obj,
                )
            self.assertEqual(res_int["status"], "blocked")
            self.assertTrue(pending_json.exists())
            self.assertTrue(temp_a.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2)
            pending_raw = pending_json.read_text(encoding="utf-8")

            # Unused --telemetry-token-file and --runtime-manager-token-file MUST NOT hide pending receipt.json.
            for token_flag in ("--telemetry-token-file", "--runtime-manager-token-file"):
                rc_tok, out_tok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(archive / "b-tok.json"),
                        token_flag, str(pending_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_tok, 1, token_flag)
                self.assertIn(
                    "deferred_pending_target_receipt",
                    out_tok["results"][0]["blocking_reasons"],
                    token_flag,
                )
                self.assertTrue(temp_b.exists(), token_flag)
                self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2)

            # Batch mode with unused token-file blocks B while reconciling unrelated C.
            # Also add a verified-foreign-root receipt to prove it does NOT block C.
            foreign_rp = archive / "verified-foreign.receipt.json"
            self._write_json(
                foreign_rp,
                {
                    "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                    "temp_path": str(other_temp),
                    "target_path": str(other_target),
                    "unlink_status": "pending_unlink",
                },
            )
            rc_batch_tok, out_batch_tok = _run_cli(
                [
                    "--state-root", str(root),
                    "--receipt-dir", str(archive),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--telemetry-token-file", str(pending_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_batch_tok, 1)
            by_temp = {
                Path(r["temp_path"]).name: r
                for r in out_batch_tok["results"]
                if r.get("temp_path")
            }
            self.assertEqual(by_temp[temp_c.name]["status"], "reconciled")
            self.assertFalse(temp_c.exists())
            self.assertIn("deferred_pending_target_receipt", by_temp[temp_b.name]["blocking_reasons"])
            self.assertTrue(temp_b.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2)

            # Active --telemetry-token-file pointing to pending_json WITH --telemetry-url
            # (mocked HTTP returning 404 TELEMETRY_EVENT_NOT_FOUND) MUST ALSO NOT hide pending_json.
            with patch.object(
                cli,
                "_http_get_json",
                side_effect=lambda url, **kw: (
                    404,
                    {
                        "error": {
                            "code": "TELEMETRY_EVENT_NOT_FOUND",
                            "message": f"No accepted telemetry event for {urllib.parse.unquote(url.rsplit('/', 1)[-1])}",
                        }
                    },
                    "HTTP 404: Not Found",
                ),
            ):
                rc_active_tok, out_active_tok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(archive / "b-active-tok.json"),
                        "--telemetry-url", "http://127.0.0.1:19999",
                        "--telemetry-token-file", str(pending_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_active_tok, 1)
            self.assertIn(
                "deferred_pending_target_receipt",
                out_active_tok["results"][0]["blocking_reasons"],
            )
            self.assertTrue(temp_b.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2)

            # Direct scanner with excluded_input_paths={pending_json} MUST ALSO NOT hide pending_json.
            disc_excl = pfr._discover_pending_receipt_candidates(
                archive,
                root,
                discovered_temp_paths={temp_b},
                explicit_receipt_path=archive / "b-excl.json",
                excluded_input_paths={pending_json},
            )
            self.assertIn(target_a.resolve(strict=False), disc_excl["unresolved_target_keys"])
            self.assertIsNone(disc_excl["block_all_reason"])

            # 3. Malformed unresolvable receipt ending in /. is NOT misclassified as foreign.
            sub_arch = meta / "sub_arch"
            sub_arch.mkdir(parents=True, exist_ok=True)
            self._write_json(
                sub_arch / "verified-foreign.receipt.json",
                json.loads(foreign_rp.read_text(encoding="utf-8")),
            )
            # Confirm verified-foreign receipt alone yields zero unresolved results and no block_all_reason.
            disc_foreign_only = pfr._discover_pending_receipt_candidates(
                sub_arch,
                root,
                discovered_temp_paths={temp_b},
                explicit_receipt_path=sub_arch / "b-foreign-check.json",
            )
            self.assertEqual(disc_foreign_only["unresolved_results"], [])
            self.assertIsNone(disc_foreign_only["block_all_reason"])
            dot_rp = sub_arch / "dot-malformed.json"
            self._write_json(
                dot_rp,
                {
                    "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                    "temp_path": f"{temp_a}/.",
                    "target_path": f"{target_a}/.",
                    "unlink_status": "pending_unlink",
                },
            )
            temp_c2, target_c2, _tc2s, _tc2m = self._build_binding_files(root, "rb-pr9532-r16-indep-c2")
            desired_obj["excluded"].append({"binding_id": "rb-pr9532-r16-indep-c2", "status": "retired"})
            desired_file.write_text(json.dumps(desired_obj), encoding="utf-8")
            rc_dot, out_dot = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_b),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(sub_arch / "b-dot.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_dot, 1)
            self.assertIn("deferred_pending_target_receipt", out_dot["results"][0]["blocking_reasons"])
            rc_dot_c, out_dot_c = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_c2),
                    "--receipt-path", str(sub_arch / "c2-check.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_dot_c, 0)
            self.assertEqual(out_dot_c["status"], "dry_run_eligible")

            # Unattributable unresolvable .. receipt blocks ALL (including C2).
            dot_rp.write_text(
                json.dumps(
                    {
                        "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "temp_path": f"{root}/nonexistent/..",
                        "target_path": f"{other_root}/nonexistent/..",
                        "unlink_status": "pending_unlink",
                    }
                ),
                encoding="utf-8",
            )
            rc_unattr, out_unattr = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_c2),
                    "--receipt-path", str(sub_arch / "c2-unattr.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_unattr, 0)
            self.assertEqual(out_unattr["status"], "dry_run_blocked")
            self.assertIn("unresolved_pending_receipt", out_unattr["results"][0]["blocking_reasons"])
            dot_rp.unlink()

            # 4. Contradictory receipt: temp_path names A (target_a) while target_path names target_x (and foreign).
            for label, bad_target, unlink_st in (
                ("same_root_conflict", str(target_x), "pending_unlink"),
                ("same_root_conflict_unlinked", str(target_x), "unlinked"),
                ("foreign_root_conflict", str(other_target), "pending_unlink"),
            ):
                conf_arch = meta / f"conf-{label}"
                conf_arch.mkdir(parents=True, exist_ok=True)
                self._write_json(
                    conf_arch / "contradictory.json",
                    {
                        "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "temp_path": str(temp_a),
                        "target_path": bad_target,
                        "unlink_status": unlink_st,
                        "unlinked_at": None if unlink_st == "pending_unlink" else "2026-12-30T06:23:00Z",
                    },
                )
                rc_cb, out_cb = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(conf_arch / "try-b.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_cb, 1, label)
                self.assertIn("deferred_pending_target_receipt", out_cb["results"][0]["blocking_reasons"], label)

                if "same_root" in label:
                    rc_cx, out_cx = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp_x),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(conf_arch / "try-x.json"),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_cx, 1, label)
                    self.assertIn("deferred_pending_target_receipt", out_cx["results"][0]["blocking_reasons"], label)

                rc_cc, out_cc = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_c2),
                        "--receipt-path", str(conf_arch / "check-c2.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_cc, 0, label)
                self.assertEqual(out_cc["status"], "dry_run_eligible", label)

            # 5. Control: exact resume of A succeeds, then B succeeds advancing target_a from 2 -> 3 events.
            foreign_rp.unlink()
            rc_res_a, out_res_a = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_a),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(pending_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_res_a, 0)
            self.assertEqual(out_res_a["status"], "reconciled")
            self.assertFalse(temp_a.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2)

            rc_b_ok, out_b_ok = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp_b),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(archive / "b-ok.json"),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc_b_ok, 0)
            self.assertEqual(out_b_ok["status"], "reconciled")
            self.assertFalse(temp_b.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 3)

    def test_pr9532_r17_post_archive_protection_revalidation_17mb(self) -> None:
        from unittest.mock import patch
        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr

        def _write_desired(path: Path, bid: str, status: str) -> None:
            if status == "active":
                payload = {"bindings": [{"binding_id": bid, "status": status}], "excluded": []}
            else:
                payload = {"bindings": [], "excluded": [{"binding_id": bid, "status": status}]}
            path.write_text(json.dumps(payload), encoding="utf-8")

        # Subcase 1: Initially paused control blocks unchanged with target/temp intact and no receipt.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r17-init-paused"
            temp, target, _ts, _tmp_s = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired_file = meta / "desired.json"
            _write_desired(desired_file, bid, "paused")
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            rc, out = _run_cli(
                [
                    "--state-root", str(root),
                    "--temp-path", str(temp),
                    "--apply",
                    "--operator-authorization", OP_AUTH,
                    "--receipt-path", str(manual_json),
                    "--desired-state-file", str(desired_file),
                    "--fleet-state-file", str(fleet_file),
                    "--now-epoch", str(FIXED_NOW_EPOCH),
                ]
            )
            self.assertEqual(rc, 1)
            self.assertIn("protected_paused_binding", out["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 1)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(manual_json.exists())

        # Subcase 2: Pre-replace archive scan (merge staging exists) flips retired -> paused / active.
        for target_status, expected_reason in (
            ("paused", "protected_paused_binding"),
            ("active", "protected_live_binding"),
        ):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid = f"rb-pr9532-r17-prereplace-{target_status}"
                temp, target, _ts, _tmp_s = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                orig_target = target.read_bytes()
                orig_temp = temp.read_bytes()
                desired_file = meta / "desired.json"
                _write_desired(desired_file, bid, "retired")
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                manual_json = archive / "manual.json"
                z_json = archive / "z.json"
                z_json.write_text("{}", encoding="utf-8")
                injected = {"done": False}
                real_inspect = pfr._inspect_receipt

                def _wrap_inspect_prereplace(
                    path: Path,
                    _status: str = target_status,
                    _bid: str = bid,
                    _df: Path = desired_file,
                    _tgt: Path = target,
                    _root: Path = root,
                    _inj: Dict[str, bool] = injected,
                    _real: Any = real_inspect,
                ) -> Dict[str, Any]:
                    res = _real(path)
                    if not _inj["done"] and Path(path).name == "z.json":
                        has_staging = any(
                            p.name.startswith(f".{_tgt.name}.") and p.name.endswith(".tmp")
                            for p in _root.iterdir()
                        )
                        if has_staging:
                            _inj["done"] = True
                            _write_desired(_df, _bid, _status)
                    return res

                with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_inspect_prereplace):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertTrue(injected["done"], target_status)
                self.assertEqual(rc, 1, target_status)
                self.assertIn(expected_reason, out["results"][0]["blocking_reasons"], target_status)
                self.assertEqual(target.read_bytes(), orig_target, target_status)
                self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 1, target_status)
                self.assertEqual(temp.read_bytes(), orig_temp, target_status)
                self.assertFalse(manual_json.exists(), target_status)
                self.assertEqual(
                    [p for p in root.iterdir() if p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")],
                    [],
                    target_status,
                )

        # Subcase 3: Fresh apply final pre-unlink archive scan (manual.json exists) flips retired -> paused / active.
        for target_status, expected_reason in (
            ("paused", "protected_paused_binding"),
            ("active", "protected_live_binding"),
        ):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid = f"rb-pr9532-r17-fresh-unlink-{target_status}"
                temp, target, _ts, _tmp_s = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                orig_temp = temp.read_bytes()
                desired_file = meta / "desired.json"
                _write_desired(desired_file, bid, "retired")
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                manual_json = archive / "manual.json"
                z_json = archive / "z.json"
                z_json.write_text("{}", encoding="utf-8")
                injected = {"done": False}
                real_inspect = pfr._inspect_receipt

                def _wrap_inspect_fresh_unlink(
                    path: Path,
                    _status: str = target_status,
                    _bid: str = bid,
                    _df: Path = desired_file,
                    _mj: Path = manual_json,
                    _inj: Dict[str, bool] = injected,
                    _real: Any = real_inspect,
                ) -> Dict[str, Any]:
                    res = _real(path)
                    if not _inj["done"] and Path(path).name == "z.json" and _mj.exists():
                        _inj["done"] = True
                        _write_desired(_df, _bid, _status)
                    return res

                with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_inspect_fresh_unlink):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertTrue(injected["done"], target_status)
                self.assertEqual(rc, 1, target_status)
                self.assertIn(expected_reason, out["results"][0]["blocking_reasons"], target_status)
                self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 2, target_status)
                self.assertTrue(temp.exists(), target_status)
                self.assertEqual(temp.read_bytes(), orig_temp, target_status)
                self.assertEqual(
                    json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"],
                    "pending_unlink",
                    target_status,
                )

        # Subcase 4: pending_unlink resume final pre-unlink scan (z.json hit 3) flips retired -> paused / active.
        for target_status, expected_reason in (
            ("paused", "protected_paused_binding"),
            ("active", "protected_live_binding"),
        ):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid = f"rb-pr9532-r17-resume-unlink-{target_status}"
                temp, target, _ts, _tmp_s = self._build_binding_files(root, bid)
                orig_temp = temp.read_bytes()
                desired_file = meta / "desired.json"
                _write_desired(desired_file, bid, "retired")
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                manual_json = archive / "manual.json"
                real_unlink = os.unlink

                def _fail_unlink_once(
                    path: Any,
                    *args: Any,
                    _tp: Path = temp,
                    _ru: Any = real_unlink,
                    **kwargs: Any,
                ) -> None:
                    if Path(path).resolve(strict=False) == _tp.resolve(strict=False):
                        raise OSError("simulated unlink interrupt")
                    _ru(path, *args, **kwargs)

                with patch("os.unlink", side_effect=_fail_unlink_once):
                    rc_init, _out_init = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(rc_init, 1, target_status)
                self.assertEqual(
                    json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"],
                    "pending_unlink",
                    target_status,
                )

                z_json = archive / "z.json"
                z_json.write_text("{}", encoding="utf-8")
                z_hits = {"count": 0}
                real_inspect = pfr._inspect_receipt

                def _wrap_inspect_resume(
                    path: Path,
                    _status: str = target_status,
                    _bid: str = bid,
                    _df: Path = desired_file,
                    _zh: Dict[str, int] = z_hits,
                    _real: Any = real_inspect,
                ) -> Dict[str, Any]:
                    res = _real(path)
                    if Path(path).name == "z.json":
                        _zh["count"] += 1
                        if _zh["count"] == 3:
                            _write_desired(_df, _bid, _status)
                    return res

                with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_inspect_resume):
                    rc_res, out_res = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(z_hits["count"], 3, target_status)
                self.assertEqual(rc_res, 1, target_status)
                self.assertIn(expected_reason, out_res["results"][0]["blocking_reasons"], target_status)
                self.assertTrue(temp.exists(), target_status)
                self.assertEqual(temp.read_bytes(), orig_temp, target_status)
                self.assertEqual(
                    json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"],
                    "pending_unlink",
                    target_status,
                )

                # Restoring retired allows clean resume to succeed.
                _write_desired(desired_file, bid, "retired")
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_ok, 0, target_status)
                self.assertEqual(out_ok["results"][0]["status"], "reconciled", target_status)
                self.assertFalse(temp.exists(), target_status)
                self.assertEqual(
                    json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"],
                    "unlinked",
                    target_status,
                )

    def test_pr9532_r17_deterministic_pending_receipt_validation_and_attribution_17mb(self) -> None:
        from unittest.mock import patch
        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr

        for spelling in ("manual", "deterministic"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid_a = f"rb-pr9532-r17-p2-a-{spelling}"
                bid_b = f"rb-pr9532-r17-p2-b-{spelling}"
                bid_c = f"rb-pr9532-r17-p2-c-{spelling}"
                bid_c2 = f"rb-pr9532-r17-p2-c2-{spelling}"

                temp_a, target_a, _tsa, _tmpa = self._build_binding_files(
                    root,
                    bid_a,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                temp_b, target_b, _tsb, _tmpb = self._build_binding_files(root, bid_b)
                temp_c, target_c, _tsc, _tmpc = self._build_binding_files(root, bid_c)
                temp_c2, target_c2, _tsc2, _tmpc2 = self._build_binding_files(root, bid_c2)
                orig_target_b = target_b.read_bytes()
                orig_temp_b = temp_b.read_bytes()

                desired_file = self._write_json(
                    meta / "desired.json",
                    {
                        "bindings": [],
                        "excluded": [
                            {"binding_id": bid_a, "status": "retired"},
                            {"binding_id": bid_b, "status": "retired"},
                            {"binding_id": bid_c, "status": "retired"},
                            {"binding_id": bid_c2, "status": "retired"},
                        ],
                    },
                )
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                receipt_a = (
                    archive / "manual.json"
                    if spelling == "manual"
                    else cli._deterministic_receipt_path(archive, temp_a)
                )

                real_unlink = os.unlink

                def _fail_unlink_a(
                    path: Any,
                    *args: Any,
                    _ta: Path = temp_a,
                    _ru: Any = real_unlink,
                    **kwargs: Any,
                ) -> None:
                    if Path(path).resolve(strict=False) == _ta.resolve(strict=False):
                        raise OSError("simulated interrupt after receipt publish")
                    _ru(path, *args, **kwargs)

                with patch("os.unlink", side_effect=_fail_unlink_a):
                    rc_int, _out_int = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp_a),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_a),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(rc_int, 1, spelling)
                self.assertTrue(receipt_a.exists(), spelling)
                self.assertTrue(temp_a.exists(), spelling)
                self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2, spelling)

                # Save valid copy, then corrupt binding_protection to name B while paths still name A.
                valid_receipt_text = receipt_a.read_text(encoding="utf-8")
                corrupted = json.loads(valid_receipt_text)
                corrupted["binding_protection"]["binding_id"] = bid_b
                corrupted["binding_protection"]["state_filename"] = _binding_state_filename(bid_b)
                receipt_a.write_text(json.dumps(corrupted, indent=2, sort_keys=True) + "\n", encoding="utf-8")

                ok_val, _val_err = pfr._validate_reconciliation_receipt(
                    corrupted,
                    temp_path=temp_a,
                    target_path=target_a,
                    allowed_unlink_statuses={"pending_unlink"},
                )
                self.assertFalse(ok_val, spelling)

                # Explicit apply B defers (rc=1, B stays 1 pending, temp_b intact, b.json absent).
                b_receipt = archive / "b.json"
                rc_b, out_b = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(b_receipt),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_b, 1, spelling)
                self.assertIn("deferred_pending_target_receipt", out_b["results"][0]["blocking_reasons"], spelling)
                self.assertEqual(target_b.read_bytes(), orig_target_b, spelling)
                self.assertEqual(len(json.loads(target_b.read_text(encoding="utf-8"))["pending"]), 1, spelling)
                self.assertEqual(temp_b.read_bytes(), orig_temp_b, spelling)
                self.assertFalse(b_receipt.exists(), spelling)

                # Explicit apply on unrelated C2 succeeds alongside the malformed receipt.
                c2_receipt = archive / "c2.json"
                rc_c2, out_c2 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_c2),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(c2_receipt),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_c2, 0, spelling)
                self.assertEqual(out_c2["results"][0]["status"], "reconciled", spelling)
                self.assertFalse(temp_c2.exists(), spelling)

                # Batch apply reports malformed receipt unresolved, defers A and B, reconciles unrelated C.
                rc_batch, out_batch = _run_cli(
                    [
                        "--state-root", str(root),
                        "--receipt-dir", str(archive),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_batch, 1, spelling)
                self.assertTrue(
                    any(
                        r.get("receipt_path") == str(receipt_a)
                        and "unresolved_pending_receipt" in r.get("blocking_reasons", [])
                        for r in out_batch["results"]
                    ),
                    spelling,
                )
                self.assertTrue(temp_a.exists(), spelling)
                self.assertTrue(temp_b.exists(), spelling)
                self.assertEqual(target_b.read_bytes(), orig_target_b, spelling)
                self.assertFalse(temp_c.exists(), spelling)
                c_res = [r for r in out_batch["results"] if r.get("temp_path") == str(temp_c)]
                self.assertEqual(len(c_res), 1, spelling)
                self.assertEqual(c_res[0]["status"], "reconciled", spelling)

                # Restore valid receipt for A -> valid resume succeeds, then apply B advances 1 -> 2 pending.
                receipt_a.write_text(valid_receipt_text, encoding="utf-8")
                rc_res_a, out_res_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_a),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_res_a, 0, spelling)
                self.assertEqual(out_res_a["results"][0]["status"], "reconciled", spelling)
                self.assertFalse(temp_a.exists(), spelling)
                self.assertEqual(json.loads(receipt_a.read_text(encoding="utf-8"))["unlink_status"], "unlinked", spelling)
                self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2, spelling)

                rc_b_ok, out_b_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_b),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(b_receipt),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_b_ok, 0, spelling)
                self.assertEqual(out_b_ok["results"][0]["status"], "reconciled", spelling)
                self.assertFalse(temp_b.exists(), spelling)
                self.assertEqual(len(json.loads(target_b.read_text(encoding="utf-8"))["pending"]), 2, spelling)

    def test_pr9532_r18_no_post_protection_scandir_and_final_identity_rechecks_17mb(self) -> None:
        from unittest.mock import patch
        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr
        from services.foundation.reliable_delivery import atomic_write_guard

        self.assertFalse(hasattr(pfr, "_snapshot_archive_dir_fast"))

        def _write_desired(path: Path, bid: str, status: str) -> None:
            if status == "active":
                payload = {"bindings": [{"binding_id": bid, "status": status}], "excluded": []}
            else:
                payload = {"bindings": [], "excluded": [{"binding_id": bid, "status": status}]}
            path.write_text(json.dumps(payload), encoding="utf-8")

        def _atomic_swap(dst: Path, data: bytes, *, mtime_ns: Optional[int] = None) -> None:
            swp = dst.parent / f".swap-{uuid.uuid4().hex}"
            swp.write_bytes(data)
            if mtime_ns is not None:
                os.utime(swp, ns=(mtime_ns, mtime_ns))
            os.replace(swp, dst)

        def _make_3_event_bytes(temp_state: Dict[str, Any], note: str = "third-event") -> tuple[bytes, str]:
            st3 = deepcopy(temp_state)
            ev3 = _make_event(note=note, prior=st3["pending"][-1])
            st3["pending"].append(
                {
                    "admission_no": st3["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            st3["next_admission_no"] += 1
            st3["chains"][ev3[1]] = ev3[2]
            LifecycleTelemetryOutbox._validate_state(st3)
            return (json.dumps(st3, sort_keys=True, allow_nan=False).encode("utf-8"), ev3[0]["event_id"])

        def _has_staging(root: Path, target: Path) -> bool:
            return any(
                p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                for p in root.iterdir()
            )

        # 1. Control clean merge: succeeds and performs zero os.scandir(archive) after final protection refresh.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r18-control"
            temp, target, _ts, _tmp_s = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            desired_file = meta / "desired.json"
            _write_desired(desired_file, bid, "retired")
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            (archive / "z.json").write_text("{}", encoding="utf-8")
            events: List[str] = []
            real_scandir = os.scandir
            real_refresh = pfr._refresh_binding_protection
            arch_resolved = archive.resolve(strict=False)

            def _spy_scandir(path: Any = ".") -> Any:
                if Path(path).resolve(strict=False) == arch_resolved:
                    events.append("scandir")
                return real_scandir(path)

            def _spy_refresh(*args: Any, **kwargs: Any) -> Any:
                events.append("refresh")
                return real_refresh(*args, **kwargs)

            with (
                patch("os.scandir", side_effect=_spy_scandir),
                patch.object(pfr, "_refresh_binding_protection", side_effect=_spy_refresh),
            ):
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(out["results"][0]["status"], "reconciled")
            self.assertFalse(temp.exists())
            self.assertEqual(len(json.loads(target.read_text(encoding="utf-8"))["pending"]), 2)
            self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "unlinked")
            last_refresh = max(i for i, e in enumerate(events) if e == "refresh")
            self.assertNotIn("scandir", events[last_refresh + 1 :])

        # 2. Fresh replace: target swapped for valid 3-event extension during bounded stat OR scandir.
        for hook_kind in ("bounded_stat", "scandir"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid = f"rb-pr9532-r18-rep-swap-{hook_kind}"
                temp, target, _ts, temp_state = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                raw_3, third_id = _make_3_event_bytes(temp_state, note="r18-rep-third")
                orig_temp = temp.read_bytes()
                desired_file = meta / "desired.json"
                _write_desired(desired_file, bid, "retired")
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                manual_json = archive / "manual.json"
                (archive / "z.json").write_text("{}", encoding="utf-8")
                arch_resolved = archive.resolve(strict=False)
                state = {"hits": 0, "swapped": False}
                real_stat_arch = pfr._stat_archive_dir_bounded
                real_scandir = os.scandir

                def _hook_stat(
                    arch: Path,
                    *args: Any,
                    _root: Path = root,
                    _tgt: Path = target,
                    _mj: Path = manual_json,
                    _st: Dict[str, Any] = state,
                    _raw3: bytes = raw_3,
                    _real: Any = real_stat_arch,
                    **kwargs: Any,
                ) -> tuple[Any, ...]:
                    res = _real(arch, *args, **kwargs)
                    if not _mj.exists() and _has_staging(_root, _tgt):
                        _st["hits"] += 1
                        if _st["hits"] == 2 and not _st["swapped"]:
                            _st["swapped"] = True
                            _atomic_swap(_tgt, _raw3)
                    return res

                def _hook_scandir(
                    path: Any = ".",
                    _root: Path = root,
                    _tgt: Path = target,
                    _mj: Path = manual_json,
                    _ar: Path = arch_resolved,
                    _st: Dict[str, Any] = state,
                    _raw3: bytes = raw_3,
                    _real: Any = real_scandir,
                ) -> Any:
                    if Path(path).resolve(strict=False) == _ar and not _mj.exists() and _has_staging(_root, _tgt):
                        if not _st["swapped"]:
                            _st["swapped"] = True
                            _atomic_swap(_tgt, _raw3)
                    return _real(path)

                ctx = (
                    patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_hook_stat)
                    if hook_kind == "bounded_stat"
                    else patch("os.scandir", side_effect=_hook_scandir)
                )
                with ctx:
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertTrue(state["swapped"], hook_kind)
                self.assertEqual(rc, 1, hook_kind)
                self.assertIn("stat_changed_before_replace", out["results"][0]["blocking_reasons"], hook_kind)
                t_pending = json.loads(target.read_text(encoding="utf-8"))["pending"]
                self.assertEqual(len(t_pending), 3, hook_kind)
                self.assertIn(third_id, {r["event_id"] for r in t_pending}, hook_kind)
                self.assertEqual(temp.read_bytes(), orig_temp, hook_kind)
                self.assertFalse(manual_json.exists(), hook_kind)
                self.assertFalse(_has_staging(root, target), hook_kind)

        # 3. Fresh unlink: temp swapped for valid 3-event extension during bounded stat OR scandir.
        for hook_kind in ("bounded_stat", "scandir"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid = f"rb-pr9532-r18-unl-swap-{hook_kind}"
                temp, target, _ts, temp_state = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                raw_3, third_id = _make_3_event_bytes(temp_state, note="r18-unl-third")
                desired_file = meta / "desired.json"
                _write_desired(desired_file, bid, "retired")
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                manual_json = archive / "manual.json"
                (archive / "z.json").write_text("{}", encoding="utf-8")
                arch_resolved = archive.resolve(strict=False)
                state = {"hits": 0, "swapped": False}
                real_stat_arch = pfr._stat_archive_dir_bounded
                real_scandir = os.scandir

                def _hook_stat_unl(
                    arch: Path,
                    *args: Any,
                    _tmp: Path = temp,
                    _mj: Path = manual_json,
                    _st: Dict[str, Any] = state,
                    _raw3: bytes = raw_3,
                    _real: Any = real_stat_arch,
                    **kwargs: Any,
                ) -> tuple[Any, ...]:
                    res = _real(arch, *args, **kwargs)
                    if _mj.exists():
                        _st["hits"] += 1
                        if _st["hits"] == 2 and not _st["swapped"]:
                            _st["swapped"] = True
                            _atomic_swap(_tmp, _raw3, mtime_ns=STALE_MTIME_NS)
                    return res

                def _hook_scandir_unl(
                    path: Any = ".",
                    _tmp: Path = temp,
                    _mj: Path = manual_json,
                    _ar: Path = arch_resolved,
                    _st: Dict[str, Any] = state,
                    _raw3: bytes = raw_3,
                    _real: Any = real_scandir,
                ) -> Any:
                    if Path(path).resolve(strict=False) == _ar and _mj.exists() and not _st["swapped"]:
                        _st["swapped"] = True
                        _atomic_swap(_tmp, _raw3, mtime_ns=STALE_MTIME_NS)
                    return _real(path)

                ctx = (
                    patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_hook_stat_unl)
                    if hook_kind == "bounded_stat"
                    else patch("os.scandir", side_effect=_hook_scandir_unl)
                )
                with ctx:
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertTrue(state["swapped"], hook_kind)
                self.assertEqual(rc, 1, hook_kind)
                self.assertIn("temp_changed_before_unlink", out["results"][0]["blocking_reasons"], hook_kind)
                self.assertTrue(temp.exists(), hook_kind)
                tmp_pending = json.loads(temp.read_text(encoding="utf-8"))["pending"]
                self.assertEqual(len(tmp_pending), 3, hook_kind)
                self.assertIn(third_id, {r["event_id"] for r in tmp_pending}, hook_kind)
                self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink", hook_kind)

        # 4. pending_unlink resume: temp swapped for valid 3-event extension during bounded stat OR scandir.
        for hook_kind in ("bounded_stat", "scandir"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid = f"rb-pr9532-r18-res-swap-{hook_kind}"
                temp, target, _ts, temp_state = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                raw_3, third_id = _make_3_event_bytes(temp_state, note="r18-res-third")
                desired_file = meta / "desired.json"
                _write_desired(desired_file, bid, "retired")
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                manual_json = archive / "manual.json"
                real_unlink = os.unlink

                def _fail_unlink(
                    path: Any,
                    *args: Any,
                    _tp: Path = temp,
                    _ru: Any = real_unlink,
                    **kwargs: Any,
                ) -> None:
                    if Path(path).resolve(strict=False) == _tp.resolve(strict=False):
                        raise OSError("simulated interrupt after receipt publish")
                    _ru(path, *args, **kwargs)

                with patch("os.unlink", side_effect=_fail_unlink):
                    rc_init, _ = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertEqual(rc_init, 1, hook_kind)
                self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink", hook_kind)

                (archive / "z.json").write_text("{}", encoding="utf-8")
                arch_resolved = archive.resolve(strict=False)
                state = {"hits": 0, "swapped": False}
                real_stat_arch = pfr._stat_archive_dir_bounded
                real_scandir = os.scandir

                def _hook_stat_res(
                    arch: Path,
                    *args: Any,
                    _tmp: Path = temp,
                    _st: Dict[str, Any] = state,
                    _raw3: bytes = raw_3,
                    _real: Any = real_stat_arch,
                    **kwargs: Any,
                ) -> tuple[Any, ...]:
                    res = _real(arch, *args, **kwargs)
                    _st["hits"] += 1
                    if _st["hits"] == 2 and not _st["swapped"]:
                        _st["swapped"] = True
                        _atomic_swap(_tmp, _raw3, mtime_ns=STALE_MTIME_NS)
                    return res

                def _hook_scandir_res(
                    path: Any = ".",
                    _tmp: Path = temp,
                    _ar: Path = arch_resolved,
                    _st: Dict[str, Any] = state,
                    _raw3: bytes = raw_3,
                    _real: Any = real_scandir,
                ) -> Any:
                    if Path(path).resolve(strict=False) == _ar:
                        _st["hits"] += 1
                        if _st["hits"] == 3 and not _st["swapped"]:
                            _st["swapped"] = True
                            _atomic_swap(_tmp, _raw3, mtime_ns=STALE_MTIME_NS)
                    return _real(path)

                ctx = (
                    patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_hook_stat_res)
                    if hook_kind == "bounded_stat"
                    else patch("os.scandir", side_effect=_hook_scandir_res)
                )
                with ctx:
                    rc_res, out_res = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertTrue(state["swapped"], hook_kind)
                self.assertEqual(rc_res, 1, hook_kind)
                self.assertIn("temp_changed_before_unlink", out_res["results"][0]["blocking_reasons"], hook_kind)
                self.assertTrue(temp.exists(), hook_kind)
                tmp_pending = json.loads(temp.read_text(encoding="utf-8"))["pending"]
                self.assertEqual(len(tmp_pending), 3, hook_kind)
                self.assertIn(third_id, {r["event_id"] for r in tmp_pending}, hook_kind)
                self.assertEqual(json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink", hook_kind)

        # 5. Active/paused transitions during os.scandir on fresh replace, fresh unlink, and resume unlink.
        for phase in ("fresh_replace", "fresh_unlink", "resume_unlink"):
            for target_status, expected_reason in (
                ("paused", "protected_paused_binding"),
                ("active", "protected_live_binding"),
            ):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    archive = meta / "archive"
                    archive.mkdir(parents=True, exist_ok=True)
                    bid = f"rb-pr9532-r18-prot-{phase}-{target_status}"
                    temp, target, _ts, _tmp_s = self._build_binding_files(root, bid)
                    orig_target = target.read_bytes()
                    orig_temp = temp.read_bytes()
                    desired_file = meta / "desired.json"
                    _write_desired(desired_file, bid, "retired")
                    fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                    manual_json = archive / "manual.json"
                    if phase == "resume_unlink":
                        real_unlink = os.unlink

                        def _fail_unl(
                            path: Any,
                            *args: Any,
                            _tp: Path = temp,
                            _ru: Any = real_unlink,
                            **kwargs: Any,
                        ) -> None:
                            if Path(path).resolve(strict=False) == _tp.resolve(strict=False):
                                raise OSError("simulated interrupt")
                            _ru(path, *args, **kwargs)

                        with patch("os.unlink", side_effect=_fail_unl):
                            rc_i, _ = _run_cli(
                                [
                                    "--state-root", str(root),
                                    "--temp-path", str(temp),
                                    "--apply",
                                    "--operator-authorization", OP_AUTH,
                                    "--receipt-path", str(manual_json),
                                    "--desired-state-file", str(desired_file),
                                    "--fleet-state-file", str(fleet_file),
                                    "--now-epoch", str(FIXED_NOW_EPOCH),
                                ]
                            )
                        self.assertEqual(rc_i, 1, f"{phase}:{target_status}")
                    (archive / "z.json").write_text("{}", encoding="utf-8")
                    arch_resolved = archive.resolve(strict=False)
                    state = {"hits": 0, "flipped": False}
                    real_scandir = os.scandir

                    def _flip_scandir(
                        path: Any = ".",
                        _phase: str = phase,
                        _status: str = target_status,
                        _bid: str = bid,
                        _df: Path = desired_file,
                        _root: Path = root,
                        _tgt: Path = target,
                        _mj: Path = manual_json,
                        _ar: Path = arch_resolved,
                        _st: Dict[str, Any] = state,
                        _real: Any = real_scandir,
                    ) -> Any:
                        if Path(path).resolve(strict=False) == _ar and not _st["flipped"]:
                            if _phase == "fresh_replace" and not _mj.exists() and _has_staging(_root, _tgt):
                                _st["flipped"] = True
                                _write_desired(_df, _bid, _status)
                            elif _phase == "fresh_unlink" and _mj.exists():
                                _st["flipped"] = True
                                _write_desired(_df, _bid, _status)
                            elif _phase == "resume_unlink":
                                _st["hits"] += 1
                                if _st["hits"] == 3:
                                    _st["flipped"] = True
                                    _write_desired(_df, _bid, _status)
                        return _real(path)

                    with patch("os.scandir", side_effect=_flip_scandir):
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(manual_json),
                                "--desired-state-file", str(desired_file),
                                "--fleet-state-file", str(fleet_file),
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    self.assertTrue(state["flipped"], f"{phase}:{target_status}")
                    self.assertEqual(rc, 1, f"{phase}:{target_status}")
                    self.assertIn(expected_reason, out["results"][0]["blocking_reasons"], f"{phase}:{target_status}")
                    self.assertEqual(temp.read_bytes(), orig_temp, f"{phase}:{target_status}")
                    if phase == "fresh_replace":
                        self.assertEqual(target.read_bytes(), orig_target, f"{phase}:{target_status}")
                        self.assertFalse(manual_json.exists(), f"{phase}:{target_status}")
                    else:
                        self.assertEqual(
                            json.loads(manual_json.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                            f"{phase}:{target_status}",
                        )

        # 6. Retry path: benign archive entry forces retry; snap_final swap or retry scandir pause blocks cleanly.
        for phase, mode in (
            ("fresh_replace", "swap"),
            ("fresh_unlink", "swap"),
            ("fresh_replace", "pause"),
            ("fresh_unlink", "pause"),
        ):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid = f"rb-pr9532-r18-retry-{phase}-{mode}"
                temp, target, _ts, temp_state = self._build_binding_files(root, bid)
                raw_3, third_id = _make_3_event_bytes(temp_state, note=f"retry-{phase}-{mode}")
                orig_temp = temp.read_bytes()
                desired_file = meta / "desired.json"
                _write_desired(desired_file, bid, "retired")
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                manual_json = archive / "manual.json"
                benign_json = archive / "benign.json"
                real_refresh = pfr._refresh_binding_protection
                real_stat_arch = pfr._stat_archive_dir_bounded
                real_scandir = os.scandir
                arch_resolved = archive.resolve(strict=False)
                st = {"dropped": False, "stat_hits": 0, "mutated": False}

                def _retry_refresh(
                    tgt_name: str,
                    provider: Any,
                    _phase: str = phase,
                    _root: Path = root,
                    _tgt: Path = target,
                    _mj: Path = manual_json,
                    _bn: Path = benign_json,
                    _st: Dict[str, Any] = st,
                    _real: Any = real_refresh,
                ) -> Any:
                    res = _real(tgt_name, provider)
                    if not _st["dropped"]:
                        in_gate = (
                            (not _mj.exists() and _has_staging(_root, _tgt))
                            if _phase == "fresh_replace"
                            else _mj.exists()
                        )
                        if in_gate:
                            _st["dropped"] = True
                            _bn.write_text("{}", encoding="utf-8")
                    return res

                def _retry_stat(
                    arch: Path,
                    *args: Any,
                    _phase: str = phase,
                    _root: Path = root,
                    _tgt: Path = target,
                    _tmp: Path = temp,
                    _mj: Path = manual_json,
                    _raw3: bytes = raw_3,
                    _st: Dict[str, Any] = st,
                    _real: Any = real_stat_arch,
                    **kwargs: Any,
                ) -> tuple[Any, ...]:
                    res = _real(arch, *args, **kwargs)
                    in_gate = (
                        (not _mj.exists() and _has_staging(_root, _tgt))
                        if _phase == "fresh_replace"
                        else _mj.exists()
                    )
                    if in_gate and _st["dropped"]:
                        _st["stat_hits"] += 1
                        if _st["stat_hits"] == 2 and not _st["mutated"]:
                            _st["mutated"] = True
                            if _phase == "fresh_replace":
                                _atomic_swap(_tgt, _raw3)
                            else:
                                _atomic_swap(_tmp, _raw3, mtime_ns=STALE_MTIME_NS)
                    return res

                def _retry_scandir(
                    path: Any = ".",
                    _bid: str = bid,
                    _df: Path = desired_file,
                    _ar: Path = arch_resolved,
                    _st: Dict[str, Any] = st,
                    _real: Any = real_scandir,
                ) -> Any:
                    if Path(path).resolve(strict=False) == _ar and _st["dropped"] and not _st["mutated"]:
                        _st["mutated"] = True
                        _write_desired(_df, _bid, "paused")
                    return _real(path)

                ctx2 = (
                    patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_retry_stat)
                    if mode == "swap"
                    else patch("os.scandir", side_effect=_retry_scandir)
                )
                with (
                    patch.object(pfr, "_refresh_binding_protection", side_effect=_retry_refresh),
                    ctx2,
                ):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(manual_json),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertTrue(st["dropped"], f"{phase}:{mode}")
                self.assertTrue(st["mutated"], f"{phase}:{mode}")
                self.assertEqual(rc, 1, f"{phase}:{mode}")
                if mode == "swap":
                    expected = (
                        "stat_changed_before_replace"
                        if phase == "fresh_replace"
                        else "temp_changed_before_unlink"
                    )
                    self.assertIn(expected, out["results"][0]["blocking_reasons"], f"{phase}:{mode}")
                    swapped_path = target if phase == "fresh_replace" else temp
                    p_ids = {r["event_id"] for r in json.loads(swapped_path.read_text(encoding="utf-8"))["pending"]}
                    self.assertIn(third_id, p_ids, f"{phase}:{mode}")
                else:
                    self.assertIn("protected_paused_binding", out["results"][0]["blocking_reasons"], f"{phase}:{mode}")
                    self.assertEqual(temp.read_bytes(), orig_temp, f"{phase}:{mode}")

        # 7. Archive directory lock contention fails closed with archive_lock_contended.
        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid = "rb-pr9532-r18-arch-lock"
            temp, target, _ts, _tmp_s = self._build_binding_files(root, bid)
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired_file = meta / "desired.json"
            _write_desired(desired_file, bid, "retired")
            fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
            manual_json = archive / "manual.json"
            with atomic_write_guard(manual_json, blocking=True) as held:
                self.assertTrue(held)
                rc, out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(manual_json),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertIn("archive_lock_contended", out["results"][0]["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(manual_json.exists())

    def test_pr9532_r18_binding_alias_contradictions_and_unhashable_enums_17mb(self) -> None:
        from unittest.mock import patch
        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr

        def _make_pending_receipt_a(
            root: Path,
            archive: Path,
            temp_a: Path,
            receipt_a: Path,
            desired_file: Path,
            fleet_file: Path,
        ) -> str:
            real_unlink = os.unlink

            def _fail_unlink_a(
                path: Any,
                *args: Any,
                _ta: Path = temp_a,
                _ru: Any = real_unlink,
                **kwargs: Any,
            ) -> None:
                if Path(path).resolve(strict=False) == _ta.resolve(strict=False):
                    raise OSError("simulated interrupt after receipt publish")
                _ru(path, *args, **kwargs)

            with patch("os.unlink", side_effect=_fail_unlink_a):
                rc_int, _ = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_a),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
            self.assertEqual(rc_int, 1)
            self.assertTrue(receipt_a.exists())
            return receipt_a.read_text(encoding="utf-8")

        alias_cases = (
            ("bp_runtime_binding_id", lambda d, b: d["binding_protection"].__setitem__("runtime_binding_id", b)),
            ("top_binding_id", lambda d, b: d.__setitem__("binding_id", b)),
            ("top_runtime_binding_id", lambda d, b: d.__setitem__("runtime_binding_id", b)),
            ("top_state_filename", lambda d, b: d.__setitem__("state_filename", _binding_state_filename(b))),
            (
                "bp_metadata_runtime_binding_id",
                lambda d, b: d["binding_protection"].setdefault("metadata", {}).__setitem__("runtime_binding_id", b),
            ),
        )

        # 1. Contradictory binding aliases in both deterministic and manual filenames route through
        #    unresolved attribution for A/B in both batch and single-temp modes.
        for spelling in ("deterministic", "manual"):
            for case_name, mutate in alias_cases:
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    archive = meta / "archive"
                    archive.mkdir(parents=True, exist_ok=True)
                    bid_a = f"rb-r18-alias-a-{spelling}-{case_name}"
                    bid_b = f"rb-r18-alias-b-{spelling}-{case_name}"
                    bid_c = f"rb-r18-alias-c-{spelling}-{case_name}"
                    bid_c2 = f"rb-r18-alias-c2-{spelling}-{case_name}"
                    temp_a, target_a, _tsa, _tmpa = self._build_binding_files(
                        root,
                        bid_a,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    temp_b, target_b, _tsb, _tmpb = self._build_binding_files(root, bid_b)
                    temp_c, _target_c, _tsc, _tmpc = self._build_binding_files(root, bid_c)
                    temp_c2, _target_c2, _tsc2, _tmpc2 = self._build_binding_files(root, bid_c2)
                    orig_target_b = target_b.read_bytes()
                    desired_file = self._write_json(
                        meta / "desired.json",
                        {
                            "bindings": [],
                            "excluded": [
                                {"binding_id": bid_a, "status": "retired"},
                                {"binding_id": bid_b, "status": "retired"},
                                {"binding_id": bid_c, "status": "retired"},
                                {"binding_id": bid_c2, "status": "retired"},
                            ],
                        },
                    )
                    fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                    receipt_a = (
                        archive / "manual.json"
                        if spelling == "manual"
                        else cli._deterministic_receipt_path(archive, temp_a)
                    )
                    valid_raw = _make_pending_receipt_a(root, archive, temp_a, receipt_a, desired_file, fleet_file)
                    corrupted = json.loads(valid_raw)
                    mutate(corrupted, bid_b)
                    receipt_a.write_text(json.dumps(corrupted, indent=2, sort_keys=True) + "\n", encoding="utf-8")

                    ok_val, _err = pfr._validate_reconciliation_receipt(
                        corrupted,
                        temp_path=temp_a,
                        target_path=target_a,
                        allowed_unlink_statuses={"pending_unlink"},
                    )
                    self.assertFalse(ok_val, f"{spelling}:{case_name}")

                    # Single-temp explicit resume A fails closed.
                    rc_a, out_a = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp_a),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_a),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_a, 1, f"{spelling}:{case_name}")
                    self.assertIn("receipt_path_conflict", out_a["results"][0]["blocking_reasons"], f"{spelling}:{case_name}")

                    # Single-temp explicit apply B defers.
                    rc_b, out_b = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp_b),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(archive / "b.json"),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_b, 1, f"{spelling}:{case_name}")
                    self.assertIn("deferred_pending_target_receipt", out_b["results"][0]["blocking_reasons"], f"{spelling}:{case_name}")
                    self.assertEqual(target_b.read_bytes(), orig_target_b, f"{spelling}:{case_name}")

                    # Single-temp unrelated C2 succeeds.
                    rc_c2, out_c2 = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp_c2),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(archive / "c2.json"),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_c2, 0, f"{spelling}:{case_name}")
                    self.assertEqual(out_c2["results"][0]["status"], "reconciled", f"{spelling}:{case_name}")

                    # Batch defers A and B with unresolved_pending_receipt and reconciles independent C.
                    rc_batch, out_batch = _run_cli(
                        [
                            "--state-root", str(root),
                            "--receipt-dir", str(archive),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_batch, 1, f"{spelling}:{case_name}")
                    self.assertTrue(
                        any(
                            r.get("receipt_path") == str(receipt_a)
                            and "unresolved_pending_receipt" in r.get("blocking_reasons", [])
                            for r in out_batch["results"]
                        ),
                        f"{spelling}:{case_name}",
                    )
                    self.assertTrue(temp_a.exists(), f"{spelling}:{case_name}")
                    self.assertTrue(temp_b.exists(), f"{spelling}:{case_name}")
                    self.assertFalse(temp_c.exists(), f"{spelling}:{case_name}")

            # Control: agreeing aliases resume cleanly.
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid_a = f"rb-r18-alias-ok-{spelling}"
                temp_a, _target_a, _tsa, _tmpa = self._build_binding_files(root, bid_a)
                desired_file = self._write_json(
                    meta / "desired.json",
                    {"bindings": [], "excluded": [{"binding_id": bid_a, "status": "retired"}]},
                )
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                receipt_a = (
                    archive / "manual.json"
                    if spelling == "manual"
                    else cli._deterministic_receipt_path(archive, temp_a)
                )
                valid_raw = _make_pending_receipt_a(root, archive, temp_a, receipt_a, desired_file, fleet_file)
                agreed = json.loads(valid_raw)
                agreed["binding_protection"]["runtime_binding_id"] = bid_a
                agreed["binding_id"] = bid_a
                agreed["runtime_binding_id"] = bid_a
                agreed["state_filename"] = _binding_state_filename(bid_a)
                receipt_a.write_text(json.dumps(agreed, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                rc_ok, out_ok = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_a),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_ok, 0, spelling)
                self.assertEqual(out_ok["results"][0]["status"], "reconciled", spelling)
                self.assertFalse(temp_a.exists(), spelling)

        # 2. Malformed unhashable arrays/objects in enum/alias fields return structured invalid receipt (no TypeError).
        malformed_cases = (
            ("action_list", lambda d: d.__setitem__("action", [])),
            ("action_dict", lambda d: d.__setitem__("action", {"x": 1})),
            ("unlink_status_list", lambda d: d.__setitem__("unlink_status", [])),
            ("unlink_status_dict", lambda d: d.__setitem__("unlink_status", {})),
            ("bp_status_list", lambda d: d["binding_protection"].__setitem__("status", [])),
            ("bp_status_dict", lambda d: d["binding_protection"].__setitem__("status", {})),
            ("bp_runtime_binding_id_list", lambda d: d["binding_protection"].__setitem__("runtime_binding_id", [])),
            ("top_binding_id_dict", lambda d: d.__setitem__("binding_id", {})),
        )
        for case_name, mutate in malformed_cases:
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                archive = meta / "archive"
                archive.mkdir(parents=True, exist_ok=True)
                bid_a = f"rb-r18-enum-a-{case_name}"
                bid_c = f"rb-r18-enum-c-{case_name}"
                bid_c2 = f"rb-r18-enum-c2-{case_name}"
                temp_a, target_a, _tsa, _tmpa = self._build_binding_files(root, bid_a)
                temp_c, _target_c, _tsc, _tmpc = self._build_binding_files(root, bid_c)
                temp_c2, _target_c2, _tsc2, _tmpc2 = self._build_binding_files(root, bid_c2)
                desired_file = self._write_json(
                    meta / "desired.json",
                    {
                        "bindings": [],
                        "excluded": [
                            {"binding_id": bid_a, "status": "retired"},
                            {"binding_id": bid_c, "status": "retired"},
                            {"binding_id": bid_c2, "status": "retired"},
                        ],
                    },
                )
                fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                det_a = cli._deterministic_receipt_path(archive, temp_a)
                valid_raw = _make_pending_receipt_a(root, archive, temp_a, det_a, desired_file, fleet_file)
                bad = json.loads(valid_raw)
                mutate(bad)
                det_a.write_text(json.dumps(bad, indent=2, sort_keys=True) + "\n", encoding="utf-8")

                ok_val, _err = pfr._validate_reconciliation_receipt(
                    bad,
                    temp_path=temp_a,
                    target_path=target_a,
                    allowed_unlink_statuses={"pending_unlink"},
                )
                self.assertFalse(ok_val, case_name)

                # Single-temp resume A returns structured receipt_path_conflict; C2 succeeds (before batch reconciles C2).
                rc_a, out_a = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_a),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(det_a),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_a, 1, case_name)
                self.assertIn("receipt_path_conflict", out_a["results"][0]["blocking_reasons"], case_name)
                rc_c2, out_c2 = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp_c2),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(archive / "c2.json"),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_c2, 0, case_name)
                self.assertEqual(out_c2["results"][0]["status"], "reconciled", case_name)

                # Batch mode produces valid JSON audit (no uncaught TypeError) and still reconciles C.
                rc_batch, out_batch = _run_cli(
                    [
                        "--state-root", str(root),
                        "--receipt-dir", str(archive),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(rc_batch, 1, case_name)
                self.assertTrue(
                    any(
                        r.get("receipt_path") == str(det_a)
                        and "unresolved_pending_receipt" in r.get("blocking_reasons", [])
                        for r in out_batch["results"]
                    ),
                    case_name,
                )
                self.assertTrue(temp_a.exists(), case_name)
                self.assertFalse(temp_c.exists(), case_name)

    def test_pr9532_r19_coherent_protection_across_reads_and_gates_17mb(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        import time
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
            tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)

        def _make_desired(bid: str, mode: str) -> Dict[str, Any]:
            if mode == "retired":
                return {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            if mode == "paused":
                return {"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]}
            if mode == "active":
                return {"bindings": [{"binding_id": bid, "status": "active"}], "excluded": []}
            raise AssertionError(f"unexpected mode: {mode}")

        def _start_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, threading.Thread, str]:
            srv = HTTPServer(("127.0.0.1", 0), handler_cls)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            return (srv, th, f"http://127.0.0.1:{srv.server_port}")

        def _stop_server(srv: HTTPServer, th: threading.Thread) -> None:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2)

        def _fleet_body(workers: List[Dict[str, Any]]) -> bytes:
            return json.dumps({"status": "healthy", "workers": workers}).encode("utf-8")

        def _desired_body(bid: str, mode: str) -> bytes:
            return json.dumps(_make_desired(bid, mode)).encode("utf-8")

        # 1. Exact Codex reproducer: --desired-state-file retired + localhost --reconciler-url.
        #    When pending_unlink receipt first exists, fleet HTTP handler atomically replaces
        #    desired.json with paused or active before replying healthy workers=[].
        for drift_mode in ("paused", "active"):
            with self.subTest(f"fresh_pre_unlink_file_desired_http_fleet_{drift_mode}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r19-pu-{drift_mode}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    desired_file = self._write_json(meta / "desired.json", _make_desired(bid, "retired"))
                    receipt_path = meta / "archive" / "r19.receipt.json"
                    triggered = [False]

                    class _DriftOnReceiptHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            if not triggered[0] and receipt_path.exists():
                                triggered[0] = True
                                _atomic_write_json(desired_file, _make_desired(bid, drift_mode))
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv, th, srv_url = _start_server(_DriftOnReceiptHandler)
                    try:
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_file),
                                "--reconciler-url", srv_url,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(srv, th)
                    self.assertTrue(triggered[0])
                    self.assertEqual(rc, 1)
                    self.assertEqual(out["status"], "blocked")
                    self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                    self.assertEqual(out["results"][0].get("unlink_status"), "pending_unlink")
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertEqual(temp.stat().st_size, HOSTED_TEMP_BYTES)
                    self.assertEqual(
                        json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                        "pending_unlink",
                    )

        # 2. Fresh pre-replace: staging sibling detected by fleet HTTP handler -> replaces desired.json.
        for drift_mode in ("paused", "active"):
            with self.subTest(f"fresh_pre_replace_file_desired_http_fleet_{drift_mode}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r19-rep-{drift_mode}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    raw_target = target.read_bytes()
                    desired_file = self._write_json(meta / "desired.json", _make_desired(bid, "retired"))
                    receipt_path = meta / "archive" / "r19-rep.receipt.json"
                    triggered = [False]

                    class _DriftOnStagingHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            has_staging = any(
                                p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                                for p in root.iterdir()
                            )
                            if not triggered[0] and has_staging:
                                triggered[0] = True
                                _atomic_write_json(desired_file, _make_desired(bid, drift_mode))
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv, th, srv_url = _start_server(_DriftOnStagingHandler)
                    try:
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_file),
                                "--reconciler-url", srv_url,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(srv, th)
                    self.assertTrue(triggered[0])
                    self.assertEqual(rc, 1)
                    self.assertEqual(out["status"], "blocked")
                    self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                    self.assertEqual(target.read_bytes(), raw_target)
                    self.assertEqual(target.stat().st_size, HOSTED_TARGET_BYTES)
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertFalse(receipt_path.exists())
                    leftover_staging = [
                        p for p in root.iterdir()
                        if p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                    ]
                    self.assertEqual(leftover_staging, [])

        # 3. Resume unlink: pending_unlink receipt exists -> fleet HTTP handler replaces desired.json
        #    during final pre-unlink gate before replying workers=[].
        for drift_mode in ("paused", "active"):
            with self.subTest(f"resume_pre_unlink_file_desired_http_fleet_{drift_mode}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r19-res-{drift_mode}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    desired_file = self._write_json(meta / "desired.json", _make_desired(bid, "retired"))
                    fleet_file = self._write_json(meta / "fleet.json", {"status": "healthy", "workers": []})
                    receipt_path = meta / "archive" / "r19-res.receipt.json"
                    real_pre_unlink = pfr._verify_pre_unlink_state

                    def _interrupt_once(**kwargs: Any):
                        raise RuntimeError("simulated_crash_before_unlink")

                    with patch.object(pfr, "_verify_pre_unlink_state", side_effect=_interrupt_once):
                        with self.assertRaisesRegex(RuntimeError, "simulated_crash_before_unlink"):
                            _run_cli(
                                [
                                    "--state-root", str(root),
                                    "--temp-path", str(temp),
                                    "--apply",
                                    "--operator-authorization", OP_AUTH,
                                    "--receipt-path", str(receipt_path),
                                    "--desired-state-file", str(desired_file),
                                    "--fleet-state-file", str(fleet_file),
                                    "--now-epoch", str(FIXED_NOW_EPOCH),
                                ]
                            )
                    self.assertTrue(receipt_path.exists())
                    orig_receipt_bytes = receipt_path.read_bytes()
                    self.assertEqual(
                        json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                        "pending_unlink",
                    )

                    seen_pre_unlink = [False]
                    triggered = [False]

                    def _mark_pre_unlink(**kwargs: Any):
                        seen_pre_unlink[0] = True
                        return real_pre_unlink(**kwargs)

                    class _DriftOnResumeFinalHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            if seen_pre_unlink[0] and not triggered[0]:
                                triggered[0] = True
                                _atomic_write_json(desired_file, _make_desired(bid, drift_mode))
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv, th, srv_url = _start_server(_DriftOnResumeFinalHandler)
                    try:
                        with patch.object(pfr, "_verify_pre_unlink_state", side_effect=_mark_pre_unlink):
                            rc, out = _run_cli(
                                [
                                    "--state-root", str(root),
                                    "--temp-path", str(temp),
                                    "--apply",
                                    "--operator-authorization", OP_AUTH,
                                    "--receipt-path", str(receipt_path),
                                    "--desired-state-file", str(desired_file),
                                    "--reconciler-url", srv_url,
                                    "--now-epoch", str(FIXED_NOW_EPOCH),
                                ]
                            )
                    finally:
                        _stop_server(srv, th)
                    self.assertTrue(seen_pre_unlink[0])
                    self.assertTrue(triggered[0])
                    self.assertEqual(rc, 1)
                    self.assertEqual(out["status"], "blocked")
                    self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertEqual(receipt_path.read_bytes(), orig_receipt_bytes)

        # 4. Both HTTP (--runtime-manager-url + --reconciler-url): reconciler flips
        #    runtime-manager state from retired to paused/active during pre-replace and
        #    pre-unlink; plus stable HTTP+HTTP positive control.
        for phase, drift_mode in (
            ("pre_replace", "paused"),
            ("pre_replace", "active"),
            ("pre_unlink", "paused"),
            ("pre_unlink", "active"),
            ("stable", "retired"),
        ):
            with self.subTest(f"http_http_{phase}_{drift_mode}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r19-hh-{phase}-{drift_mode}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    raw_target = target.read_bytes()
                    receipt_path = meta / "archive" / "r19-hh.receipt.json"
                    rm_mode = ["retired"]
                    triggered = [False]

                    class _RmHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            body = _desired_body(bid, rm_mode[0])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    class _RecHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            if not triggered[0]:
                                if phase == "pre_replace":
                                    has_staging = any(
                                        p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                                        for p in root.iterdir()
                                    )
                                    if has_staging:
                                        triggered[0] = True
                                        rm_mode[0] = drift_mode
                                elif phase == "pre_unlink" and receipt_path.exists():
                                    triggered[0] = True
                                    rm_mode[0] = drift_mode
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    rm_srv, rm_th, rm_url = _start_server(_RmHandler)
                    rec_srv, rec_th, rec_url = _start_server(_RecHandler)
                    try:
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--runtime-manager-url", rm_url,
                                "--reconciler-url", rec_url,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(rec_srv, rec_th)
                        _stop_server(rm_srv, rm_th)
                    if phase == "stable":
                        self.assertEqual(rc, 0)
                        self.assertEqual(out["status"], "reconciled")
                        self.assertFalse(temp.exists())
                        self.assertEqual(
                            json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                            "unlinked",
                        )
                    else:
                        self.assertTrue(triggered[0])
                        self.assertEqual(rc, 1)
                        self.assertEqual(out["status"], "blocked")
                        self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                        self.assertEqual(temp.read_bytes(), raw_temp)
                        if phase == "pre_replace":
                            self.assertEqual(target.read_bytes(), raw_target)
                            self.assertFalse(receipt_path.exists())
                        else:
                            self.assertEqual(
                                json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                                "pending_unlink",
                            )

        # 5. Mixed HTTP desired (--runtime-manager-url) + file fleet (--fleet-state-file):
        #    runtime-manager handler replaces fleet.json with running worker before replying retired.
        with self.subTest("mixed_http_desired_file_fleet_drift"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                bid = "rb-r19-mixed-df"
                temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                raw_temp = temp.read_bytes()
                raw_target = target.read_bytes()
                fleet_file = self._write_json(meta / "fleet.json", {"status": "healthy", "workers": []})
                receipt_path = meta / "archive" / "r19-df.receipt.json"
                triggered = [False]

                class _DriftFleetFileHandler(BaseHTTPRequestHandler):
                    def log_message(self, format: str, *args: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        if not triggered[0]:
                            triggered[0] = True
                            _atomic_write_json(
                                fleet_file,
                                {"status": "healthy", "workers": [{"binding_id": bid, "status": "running"}]},
                            )
                        body = _desired_body(bid, "retired")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                srv, th, srv_url = _start_server(_DriftFleetFileHandler)
                try:
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_path),
                            "--runtime-manager-url", srv_url,
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                finally:
                    _stop_server(srv, th)
                self.assertTrue(triggered[0])
                self.assertEqual(rc, 1)
                self.assertEqual(out["status"], "blocked")
                self.assertIn("protection_source_drifted", out["blocking_reasons"])
                self.assertEqual(target.read_bytes(), raw_target)
                self.assertEqual(temp.read_bytes(), raw_temp)
                self.assertFalse(receipt_path.exists())

        # 6. At-mutation drift after _refresh_binding_protection returns (during final
        #    _stat_archive_dir_bounded right before os.replace / os.unlink): caught by O(1)
        #    source-identity gate with zero scandir calls.
        for target_op in ("replace", "unlink"):
            with self.subTest(f"at_mutation_drift_{target_op}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r19-mut-{target_op}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    raw_target = target.read_bytes()
                    desired_file = self._write_json(meta / "desired.json", _make_desired(bid, "retired"))
                    fleet_file = self._write_json(meta / "fleet.json", {"status": "healthy", "workers": []})
                    receipt_path = meta / "archive" / f"r19-mut-{target_op}.receipt.json"
                    real_stat_arch = pfr._stat_archive_dir_bounded
                    real_scandir = os.scandir
                    state = {"fired": False, "post_refresh_scandir": 0, "armed": False}
                    real_refresh = pfr._refresh_binding_protection

                    def _spy_refresh(*args: Any, **kwargs: Any):
                        res = real_refresh(*args, **kwargs)
                        has_staging = any(
                            p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                            for p in root.iterdir()
                        )
                        if (target_op == "replace" and has_staging) or (
                            target_op == "unlink" and receipt_path.exists()
                        ):
                            state["armed"] = True
                            state["post_refresh_scandir"] = 0
                        return res

                    def _spy_stat_arch(archive_dir: Path, **kwargs: Any):
                        if state["armed"] and not state["fired"]:
                            state["fired"] = True
                            _atomic_write_json(desired_file, _make_desired(bid, "paused"))
                        return real_stat_arch(archive_dir, **kwargs)

                    def _spy_scandir(path: Any = "."):
                        if state["armed"]:
                            state["post_refresh_scandir"] += 1
                        return real_scandir(path)

                    with (
                        patch.object(pfr, "_refresh_binding_protection", side_effect=_spy_refresh),
                        patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_spy_stat_arch),
                        patch.object(os, "scandir", side_effect=_spy_scandir),
                    ):
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_file),
                                "--fleet-state-file", str(fleet_file),
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    self.assertTrue(state["fired"])
                    self.assertEqual(state["post_refresh_scandir"], 0)
                    self.assertEqual(rc, 1)
                    self.assertEqual(out["status"], "blocked")
                    self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    if target_op == "replace":
                        self.assertEqual(target.read_bytes(), raw_target)
                        self.assertFalse(receipt_path.exists())
                    else:
                        self.assertEqual(
                            json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                        )

    def test_pr9532_r19_receipt_retired_flags_metadata_tenant_and_huge_age_17mb(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        def _mutate_bp_live(rec: Dict[str, Any]) -> None:
            rec["binding_protection"]["live"] = True

        def _mutate_rec_live(rec: Dict[str, Any]) -> None:
            rec["live"] = True

        def _mutate_bp_meta_tenant(rec: Dict[str, Any]) -> None:
            meta_obj = dict(rec["binding_protection"].get("metadata") or {})
            meta_obj["tenant_id"] = "other"
            rec["binding_protection"]["metadata"] = meta_obj

        def _mutate_rec_meta_tenant(rec: Dict[str, Any]) -> None:
            meta_obj = dict(rec.get("metadata") or {})
            meta_obj["tenant_id"] = "other"
            rec["metadata"] = meta_obj

        def _mutate_huge_age(rec: Dict[str, Any]) -> None:
            rec["age_seconds"] = 10**400

        cases = (
            ("bp_live_true", _mutate_bp_live),
            ("receipt_live_true", _mutate_rec_live),
            ("bp_meta_tenant_other", _mutate_bp_meta_tenant),
            ("receipt_meta_tenant_other", _mutate_rec_meta_tenant),
            ("huge_age_int_10e400", _mutate_huge_age),
        )

        for case_name, mutator in cases:
            with self.subTest(case_name):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    archive = meta / "archive"
                    bid_a = f"rb-r19-a-{case_name}"
                    bid_c = f"rb-r19-c-{case_name}"
                    temp_a, _target_a, _tgt_a, _tmp_a = self._build_binding_files(
                        root,
                        bid_a,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    temp_c, _target_c, _tgt_c, _tmp_c = self._build_binding_files(
                        root,
                        bid_c,
                    )
                    raw_temp_a = temp_a.read_bytes()
                    desired_file = self._write_json(
                        meta / "desired.json",
                        {
                            "bindings": [],
                            "excluded": [
                                {"binding_id": bid_a, "status": "retired"},
                                {"binding_id": bid_c, "status": "retired"},
                            ],
                        },
                    )
                    fleet_file = self._write_json(meta / "fleet.json", {"workers": []})
                    det_a = pfr._deterministic_receipt_path(archive, temp_a)

                    def _interrupt_pre_unlink(**kwargs: Any):
                        raise RuntimeError("stop_at_pre_unlink")

                    with patch.object(pfr, "_verify_pre_unlink_state", side_effect=_interrupt_pre_unlink):
                        with self.assertRaisesRegex(RuntimeError, "stop_at_pre_unlink"):
                            _run_cli(
                                [
                                    "--state-root", str(root),
                                    "--temp-path", str(temp_a),
                                    "--apply",
                                    "--operator-authorization", OP_AUTH,
                                    "--receipt-path", str(det_a),
                                    "--desired-state-file", str(desired_file),
                                    "--fleet-state-file", str(fleet_file),
                                    "--now-epoch", str(FIXED_NOW_EPOCH),
                                ]
                            )
                    self.assertTrue(det_a.exists())
                    rec_obj = json.loads(det_a.read_text(encoding="utf-8"))
                    self.assertEqual(rec_obj["tenant_id"], "default")
                    mutator(rec_obj)
                    det_a.write_text(json.dumps(rec_obj, sort_keys=True), encoding="utf-8")
                    tampered_bytes = det_a.read_bytes()

                    # Batch CLI apply must reject A with structured JSON (no OverflowError),
                    # preserve tampered receipt and temp A, and still reconcile unrelated C.
                    rc_batch, out_batch = _run_cli(
                        [
                            "--state-root", str(root),
                            "--receipt-dir", str(archive),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_batch, 1, case_name)
                    self.assertEqual(out_batch["status"], "blocked", case_name)
                    self.assertTrue(
                        any(
                            r.get("receipt_path") == str(det_a)
                            and "unresolved_pending_receipt" in r.get("blocking_reasons", [])
                            for r in out_batch["results"]
                        ),
                        case_name,
                    )
                    self.assertEqual(temp_a.read_bytes(), raw_temp_a, case_name)
                    self.assertEqual(det_a.read_bytes(), tampered_bytes, case_name)
                    self.assertFalse(temp_c.exists(), case_name)

                    # Single-temp CLI apply also rejects cleanly with receipt_path_conflict.
                    rc_single, out_single = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp_a),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(det_a),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                    self.assertEqual(rc_single, 1, case_name)
                    self.assertIn(
                        "receipt_path_conflict",
                        out_single["results"][0]["blocking_reasons"],
                        case_name,
                    )
                    self.assertEqual(temp_a.read_bytes(), raw_temp_a, case_name)
                    self.assertEqual(det_a.read_bytes(), tampered_bytes, case_name)

    def test_pr9532_r20_parent_symlink_swap_protection_drift_17mb(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        import time
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        def _make_desired(bid: str, mode: str) -> Dict[str, Any]:
            if mode == "retired":
                return {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            if mode == "paused":
                return {"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]}
            if mode == "active":
                return {"bindings": [{"binding_id": bid, "status": "active"}], "excluded": []}
            raise AssertionError(f"unexpected mode: {mode}")

        def _swap_dir_symlink(link_path: Path, target_dir: Path) -> None:
            tmp_link = link_path.with_name(f".{link_path.name}.{os.getpid()}.{time.time_ns()}.lnk")
            tmp_link.symlink_to(target_dir)
            os.replace(tmp_link, link_path)

        def _start_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, threading.Thread, str]:
            srv = HTTPServer(("127.0.0.1", 0), handler_cls)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            return (srv, th, f"http://127.0.0.1:{srv.server_port}")

        def _stop_server(srv: HTTPServer, th: threading.Thread) -> None:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2)

        def _fleet_body(workers: List[Dict[str, Any]]) -> bytes:
            return json.dumps({"status": "healthy", "workers": workers}).encode("utf-8")

        def _setup_symlinked_desired(meta: Path, bid: str, drift_mode: str) -> tuple[Path, Path, Path]:
            retired_dir = meta / "retired"
            drift_dir = meta / drift_mode
            retired_dir.mkdir(parents=True, exist_ok=True)
            drift_dir.mkdir(parents=True, exist_ok=True)
            self._write_json(retired_dir / "desired.json", _make_desired(bid, "retired"))
            self._write_json(drift_dir / "desired.json", _make_desired(bid, drift_mode))
            current_link = meta / "current"
            current_link.symlink_to(retired_dir)
            return (current_link, drift_dir, current_link / "desired.json")

        # 1. Fresh pre-replace: parent symlink swaps on merge staging appearance.
        for drift_mode in ("paused", "active"):
            with self.subTest(f"fresh_pre_replace_parent_symlink_{drift_mode}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r20-sym-rep-{drift_mode}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    raw_target = target.read_bytes()
                    current_link, drift_dir, desired_path = _setup_symlinked_desired(meta, bid, drift_mode)
                    receipt_path = meta / "archive" / "r20-sym-rep.receipt.json"
                    triggered = [False]

                    class _SwapOnStagingHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            has_staging = any(
                                p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                                for p in root.iterdir()
                            )
                            if not triggered[0] and has_staging:
                                triggered[0] = True
                                _swap_dir_symlink(current_link, drift_dir)
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv, th, srv_url = _start_server(_SwapOnStagingHandler)
                    try:
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_path),
                                "--reconciler-url", srv_url,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(srv, th)
                    self.assertTrue(triggered[0])
                    self.assertEqual(rc, 1)
                    self.assertEqual(out["status"], "blocked")
                    self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                    self.assertEqual(target.read_bytes(), raw_target)
                    self.assertEqual(target.stat().st_size, HOSTED_TARGET_BYTES)
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertFalse(receipt_path.exists())
                    self.assertEqual(
                        [
                            p for p in root.iterdir()
                            if p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                        ],
                        [],
                    )

        # 2. Fresh pre-unlink: parent symlink swaps on first receipt appearance.
        for drift_mode in ("paused", "active"):
            with self.subTest(f"fresh_pre_unlink_parent_symlink_{drift_mode}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r20-sym-pu-{drift_mode}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    current_link, drift_dir, desired_path = _setup_symlinked_desired(meta, bid, drift_mode)
                    receipt_path = meta / "archive" / "r20-sym-pu.receipt.json"
                    triggered = [False]

                    class _SwapOnReceiptHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            if not triggered[0] and receipt_path.exists():
                                triggered[0] = True
                                _swap_dir_symlink(current_link, drift_dir)
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv, th, srv_url = _start_server(_SwapOnReceiptHandler)
                    try:
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_path),
                                "--reconciler-url", srv_url,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(srv, th)
                    self.assertTrue(triggered[0])
                    self.assertEqual(rc, 1)
                    self.assertEqual(out["status"], "blocked")
                    self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                    self.assertEqual(out["results"][0].get("unlink_status"), "pending_unlink")
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertEqual(temp.stat().st_size, HOSTED_TEMP_BYTES)
                    self.assertEqual(
                        json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                        "pending_unlink",
                    )

        # 3. Resume pending_unlink after prior 503 at receipt publication; swap parent symlink on 3rd fleet GET.
        for drift_mode in ("paused", "active"):
            with self.subTest(f"resume_3rd_get_parent_symlink_{drift_mode}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r20-sym-res-{drift_mode}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    current_link, drift_dir, desired_path = _setup_symlinked_desired(meta, bid, drift_mode)
                    receipt_path = meta / "archive" / "r20-sym-res.receipt.json"

                    class _Fail503OnReceiptHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            if receipt_path.exists():
                                body = json.dumps({"error": "unavailable"}).encode("utf-8")
                                self.send_response(503)
                            else:
                                body = _fleet_body([])
                                self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv1, th1, url1 = _start_server(_Fail503OnReceiptHandler)
                    try:
                        rc1, out1 = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_path),
                                "--reconciler-url", url1,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(srv1, th1)
                    self.assertEqual(rc1, 1)
                    self.assertEqual(out1["results"][0].get("unlink_status"), "pending_unlink")
                    orig_receipt_bytes = receipt_path.read_bytes()
                    self.assertEqual(temp.read_bytes(), raw_temp)

                    get_count = [0]

                    class _SwapOnThirdGetHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            get_count[0] += 1
                            if get_count[0] == 3:
                                _swap_dir_symlink(current_link, drift_dir)
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv2, th2, url2 = _start_server(_SwapOnThirdGetHandler)
                    try:
                        rc2, out2 = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_path),
                                "--reconciler-url", url2,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(srv2, th2)
                    self.assertGreaterEqual(get_count[0], 3)
                    self.assertEqual(rc2, 1)
                    self.assertEqual(out2["status"], "blocked")
                    self.assertIn("protection_source_drifted", out2["results"][0]["blocking_reasons"])
                    self.assertEqual(out2["results"][0].get("unlink_status"), "pending_unlink")
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertEqual(receipt_path.read_bytes(), orig_receipt_bytes)

        # 4. At-mutation parent symlink swap during final _stat_archive_dir_bounded after
        #    _refresh_binding_protection returns (zero post-refresh scandir calls).
        for target_op in ("replace", "unlink"):
            with self.subTest(f"at_mutation_parent_symlink_{target_op}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r20-sym-mut-{target_op}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    raw_target = target.read_bytes()
                    current_link, drift_dir, desired_path = _setup_symlinked_desired(meta, bid, "paused")
                    fleet_file = self._write_json(meta / "fleet.json", {"status": "healthy", "workers": []})
                    receipt_path = meta / "archive" / f"r20-sym-mut-{target_op}.receipt.json"
                    real_stat_arch = pfr._stat_archive_dir_bounded
                    real_scandir = os.scandir
                    real_refresh = pfr._refresh_binding_protection
                    state = {"fired": False, "armed": False, "post_refresh_scandir": 0}

                    def _spy_refresh(*args: Any, **kwargs: Any):
                        res = real_refresh(*args, **kwargs)
                        has_staging = any(
                            p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                            for p in root.iterdir()
                        )
                        if (target_op == "replace" and has_staging) or (
                            target_op == "unlink" and receipt_path.exists()
                        ):
                            state["armed"] = True
                            state["post_refresh_scandir"] = 0
                        return res

                    def _spy_stat_arch(archive_dir: Path, **kwargs: Any):
                        if state["armed"] and not state["fired"]:
                            state["fired"] = True
                            _swap_dir_symlink(current_link, drift_dir)
                        return real_stat_arch(archive_dir, **kwargs)

                    def _spy_scandir(path: Any = "."):
                        if state["armed"]:
                            state["post_refresh_scandir"] += 1
                        return real_scandir(path)

                    with (
                        patch.object(pfr, "_refresh_binding_protection", side_effect=_spy_refresh),
                        patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_spy_stat_arch),
                        patch.object(os, "scandir", side_effect=_spy_scandir),
                    ):
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_path),
                                "--fleet-state-file", str(fleet_file),
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    self.assertTrue(state["fired"])
                    self.assertEqual(state["post_refresh_scandir"], 0)
                    self.assertEqual(rc, 1)
                    self.assertEqual(out["status"], "blocked")
                    self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    if target_op == "replace":
                        self.assertEqual(target.read_bytes(), raw_target)
                        self.assertFalse(receipt_path.exists())
                    else:
                        self.assertEqual(
                            json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                        )

        # 5. Relative path current/desired.json via cwd (stable succeeds, swapped fails closed).
        for do_swap in (False, True):
            with self.subTest(f"relative_parent_symlink_swap_{do_swap}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r20-rel-sym-{do_swap}"
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    current_link, drift_dir, _desired_abs = _setup_symlinked_desired(meta, bid, "paused")
                    receipt_path = meta / "archive" / "r20-rel-sym.receipt.json"
                    triggered = [False]

                    class _RelSwapHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            if do_swap and not triggered[0] and receipt_path.exists():
                                triggered[0] = True
                                _swap_dir_symlink(current_link, drift_dir)
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv, th, srv_url = _start_server(_RelSwapHandler)
                    old_cwd = os.getcwd()
                    try:
                        os.chdir(meta)
                        rc, out = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", "current/desired.json",
                                "--reconciler-url", srv_url,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        os.chdir(old_cwd)
                        _stop_server(srv, th)
                    if not do_swap:
                        self.assertEqual(rc, 0)
                        self.assertEqual(out["status"], "reconciled")
                        self.assertFalse(temp.exists())
                        self.assertEqual(
                            json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                            "unlinked",
                        )
                    else:
                        self.assertTrue(triggered[0])
                        self.assertEqual(rc, 1)
                        self.assertEqual(out["status"], "blocked")
                        self.assertIn("protection_source_drifted", out["results"][0]["blocking_reasons"])
                        self.assertEqual(temp.read_bytes(), raw_temp)
                        self.assertEqual(
                            json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                        )

    def test_pr9532_r20_applied_events_file_drift_across_planning_and_gates_17mb(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        import time
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
            tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)

        def _swap_dir_symlink(link_path: Path, target_dir: Path) -> None:
            tmp_link = link_path.with_name(f".{link_path.name}.{os.getpid()}.{time.time_ns()}.lnk")
            tmp_link.symlink_to(target_dir)
            os.replace(tmp_link, link_path)

        def _start_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, threading.Thread, str]:
            srv = HTTPServer(("127.0.0.1", 0), handler_cls)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            return (srv, th, f"http://127.0.0.1:{srv.server_port}")

        def _stop_server(srv: HTTPServer, th: threading.Thread) -> None:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2)

        def _fleet_body(workers: List[Dict[str, Any]]) -> bytes:
            return json.dumps({"status": "healthy", "workers": workers}).encode("utf-8")

        def _make_desired(bid: str) -> Dict[str, Any]:
            return {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}

        # 1. Exact Codex repro A: replace proof with complete=true events=[] on 2nd fleet GET before receipt creation.
        with self.subTest("repro_a_2nd_get_before_receipt"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                bid = "rb-r20-proof-a"
                temp, target, _tgt_st, tmp_st = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                raw_temp = temp.read_bytes()
                raw_target = target.read_bytes()
                ev2_id = tmp_st["pending"][1]["event_id"]
                desired_file = self._write_json(meta / "desired.json", _make_desired(bid))
                proof_file = self._write_json(
                    meta / "applied.json",
                    {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                )
                receipt_path = meta / "archive" / "r20-proof-a.receipt.json"
                get_count = [0]

                class _DriftOnSecondGetHandler(BaseHTTPRequestHandler):
                    def log_message(self, format: str, *args: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        get_count[0] += 1
                        if get_count[0] == 2:
                            _atomic_write_json(proof_file, {"complete": True, "events": []})
                        body = _fleet_body([])
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                srv, th, srv_url = _start_server(_DriftOnSecondGetHandler)
                try:
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_path),
                            "--desired-state-file", str(desired_file),
                            "--applied-events-file", str(proof_file),
                            "--reconciler-url", srv_url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                finally:
                    _stop_server(srv, th)
                self.assertGreaterEqual(get_count[0], 2)
                self.assertEqual(rc, 1)
                self.assertEqual(out["status"], "blocked")
                self.assertIn("applied_events_source_drifted", out["results"][0]["blocking_reasons"])
                self.assertFalse(receipt_path.exists())
                self.assertEqual(target.read_bytes(), raw_target)
                self.assertEqual(target.stat().st_size, HOSTED_TARGET_BYTES)
                self.assertEqual(temp.read_bytes(), raw_temp)
                self.assertEqual(temp.stat().st_size, HOSTED_TEMP_BYTES)

        # 2. Exact Codex repro B: replace proof with complete=true events=[] on 1st GET with receipt present.
        with self.subTest("repro_b_1st_get_with_receipt_present"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                bid = "rb-r20-proof-b"
                temp, target, _tgt_st, tmp_st = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                raw_temp = temp.read_bytes()
                ev2_id = tmp_st["pending"][1]["event_id"]
                desired_file = self._write_json(meta / "desired.json", _make_desired(bid))
                proof_file = self._write_json(
                    meta / "applied.json",
                    {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                )
                receipt_path = meta / "archive" / "r20-proof-b.receipt.json"
                triggered = [False]

                class _DriftOnReceiptHandler(BaseHTTPRequestHandler):
                    def log_message(self, format: str, *args: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        if not triggered[0] and receipt_path.exists():
                            triggered[0] = True
                            _atomic_write_json(proof_file, {"complete": True, "events": []})
                        body = _fleet_body([])
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                srv, th, srv_url = _start_server(_DriftOnReceiptHandler)
                try:
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_path),
                            "--desired-state-file", str(desired_file),
                            "--applied-events-file", str(proof_file),
                            "--reconciler-url", srv_url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                finally:
                    _stop_server(srv, th)
                self.assertTrue(triggered[0])
                self.assertEqual(rc, 1)
                self.assertEqual(out["status"], "blocked")
                self.assertIn("applied_events_source_drifted", out["results"][0]["blocking_reasons"])
                self.assertEqual(out["results"][0].get("unlink_status"), "pending_unlink")
                self.assertEqual(temp.read_bytes(), raw_temp)
                self.assertEqual(temp.stat().st_size, HOSTED_TEMP_BYTES)
                self.assertEqual(
                    json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                    "pending_unlink",
                )

        # 3. Resume pending_unlink on unlink_only_all_accounted (after prior 503):
        #    drift proof on 2nd GET, on 3rd GET, and via parent symlink swap.
        for trigger_mode in ("get_2_replace", "get_3_replace", "get_3_parent_symlink"):
            with self.subTest(f"resume_proof_drift_{trigger_mode}"):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    bid = f"rb-r20-proof-res-{trigger_mode}"
                    temp, target, _tgt_st, tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    ev2_id = tmp_st["pending"][1]["event_id"]
                    desired_file = self._write_json(meta / "desired.json", _make_desired(bid))
                    receipt_path = meta / "archive" / "r20-proof-res.receipt.json"
                    if trigger_mode == "get_3_parent_symlink":
                        dir_a = meta / "proof-a"
                        dir_b = meta / "proof-b"
                        dir_a.mkdir(parents=True, exist_ok=True)
                        dir_b.mkdir(parents=True, exist_ok=True)
                        self._write_json(
                            dir_a / "applied.json",
                            {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        )
                        self._write_json(dir_b / "applied.json", {"complete": True, "events": []})
                        proof_link = meta / "current-proof"
                        proof_link.symlink_to(dir_a)
                        proof_path = proof_link / "applied.json"
                    else:
                        proof_link = None
                        dir_b = None
                        proof_path = self._write_json(
                            meta / "applied.json",
                            {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                        )

                    class _Fail503OnReceiptHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            if receipt_path.exists():
                                body = json.dumps({"error": "unavailable"}).encode("utf-8")
                                self.send_response(503)
                            else:
                                body = _fleet_body([])
                                self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv1, th1, url1 = _start_server(_Fail503OnReceiptHandler)
                    try:
                        rc1, out1 = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_file),
                                "--applied-events-file", str(proof_path),
                                "--reconciler-url", url1,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(srv1, th1)
                    self.assertEqual(rc1, 1)
                    self.assertEqual(out1["results"][0].get("unlink_status"), "pending_unlink")
                    orig_receipt_bytes = receipt_path.read_bytes()
                    self.assertEqual(temp.read_bytes(), raw_temp)

                    trigger_n = 2 if trigger_mode == "get_2_replace" else 3
                    get_count = [0]

                    class _ResumeProofDriftHandler(BaseHTTPRequestHandler):
                        def log_message(self, format: str, *args: Any) -> None:
                            return

                        def do_GET(self) -> None:
                            get_count[0] += 1
                            if get_count[0] == trigger_n:
                                if trigger_mode == "get_3_parent_symlink":
                                    assert proof_link is not None and dir_b is not None
                                    _swap_dir_symlink(proof_link, dir_b)
                                else:
                                    _atomic_write_json(proof_path, {"complete": True, "events": []})
                            body = _fleet_body([])
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)

                    srv2, th2, url2 = _start_server(_ResumeProofDriftHandler)
                    try:
                        rc2, out2 = _run_cli(
                            [
                                "--state-root", str(root),
                                "--temp-path", str(temp),
                                "--apply",
                                "--operator-authorization", OP_AUTH,
                                "--receipt-path", str(receipt_path),
                                "--desired-state-file", str(desired_file),
                                "--applied-events-file", str(proof_path),
                                "--reconciler-url", url2,
                                "--now-epoch", str(FIXED_NOW_EPOCH),
                            ]
                        )
                    finally:
                        _stop_server(srv2, th2)
                    self.assertGreaterEqual(get_count[0], trigger_n)
                    self.assertEqual(rc2, 1)
                    self.assertEqual(out2["status"], "blocked")
                    self.assertIn("applied_events_source_drifted", out2["results"][0]["blocking_reasons"])
                    self.assertEqual(out2["results"][0].get("unlink_status"), "pending_unlink")
                    self.assertEqual(temp.read_bytes(), raw_temp)
                    self.assertEqual(receipt_path.read_bytes(), orig_receipt_bytes)

        # 4. merge_and_unlink with applied-events-file complete=true events=[] replaced on staging appearance.
        with self.subTest("merge_and_unlink_proof_drift_on_staging"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                bid = "rb-r20-proof-merge"
                temp, target, _tgt_st, tmp_st = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                raw_temp = temp.read_bytes()
                raw_target = target.read_bytes()
                ev2_id = tmp_st["pending"][1]["event_id"]
                desired_file = self._write_json(meta / "desired.json", _make_desired(bid))
                proof_file = self._write_json(meta / "applied.json", {"complete": True, "events": []})
                receipt_path = meta / "archive" / "r20-proof-merge.receipt.json"
                triggered = [False]

                class _DriftOnStagingHandler(BaseHTTPRequestHandler):
                    def log_message(self, format: str, *args: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        has_staging = any(
                            p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                            for p in root.iterdir()
                        )
                        if not triggered[0] and has_staging:
                            triggered[0] = True
                            _atomic_write_json(
                                proof_file,
                                {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                            )
                        body = _fleet_body([])
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                srv, th, srv_url = _start_server(_DriftOnStagingHandler)
                try:
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_path),
                            "--desired-state-file", str(desired_file),
                            "--applied-events-file", str(proof_file),
                            "--reconciler-url", srv_url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                finally:
                    _stop_server(srv, th)
                self.assertTrue(triggered[0])
                self.assertEqual(rc, 1)
                self.assertEqual(out["status"], "blocked")
                self.assertIn("applied_events_source_drifted", out["results"][0]["blocking_reasons"])
                self.assertEqual(target.read_bytes(), raw_target)
                self.assertEqual(temp.read_bytes(), raw_temp)
                self.assertFalse(receipt_path.exists())
                self.assertEqual(
                    [
                        p for p in root.iterdir()
                        if p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                    ],
                    [],
                )

        # 5. At-mutation proof drift right before os.unlink during final _stat_archive_dir_bounded.
        with self.subTest("at_mutation_proof_drift_before_unlink"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                bid = "rb-r20-proof-mut-unlink"
                temp, target, _tgt_st, tmp_st = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                raw_temp = temp.read_bytes()
                ev2_id = tmp_st["pending"][1]["event_id"]
                desired_file = self._write_json(meta / "desired.json", _make_desired(bid))
                fleet_file = self._write_json(meta / "fleet.json", {"status": "healthy", "workers": []})
                proof_file = self._write_json(
                    meta / "applied.json",
                    {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                )
                receipt_path = meta / "archive" / "r20-proof-mut.receipt.json"
                real_stat_arch = pfr._stat_archive_dir_bounded
                real_scandir = os.scandir
                real_refresh = pfr._refresh_binding_protection
                state = {"fired": False, "armed": False, "post_refresh_scandir": 0}

                def _spy_refresh(*args: Any, **kwargs: Any):
                    res = real_refresh(*args, **kwargs)
                    if receipt_path.exists():
                        state["armed"] = True
                        state["post_refresh_scandir"] = 0
                    return res

                def _spy_stat_arch(archive_dir: Path, **kwargs: Any):
                    if state["armed"] and not state["fired"]:
                        state["fired"] = True
                        _atomic_write_json(proof_file, {"complete": True, "events": []})
                    return real_stat_arch(archive_dir, **kwargs)

                def _spy_scandir(path: Any = "."):
                    if state["armed"]:
                        state["post_refresh_scandir"] += 1
                    return real_scandir(path)

                with (
                    patch.object(pfr, "_refresh_binding_protection", side_effect=_spy_refresh),
                    patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_spy_stat_arch),
                    patch.object(os, "scandir", side_effect=_spy_scandir),
                ):
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_path),
                            "--desired-state-file", str(desired_file),
                            "--fleet-state-file", str(fleet_file),
                            "--applied-events-file", str(proof_file),
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                self.assertTrue(state["fired"])
                self.assertEqual(state["post_refresh_scandir"], 0)
                self.assertEqual(rc, 1)
                self.assertEqual(out["status"], "blocked")
                self.assertIn("applied_events_source_drifted", out["results"][0]["blocking_reasons"])
                self.assertEqual(out["results"][0].get("unlink_status"), "pending_unlink")
                self.assertEqual(temp.read_bytes(), raw_temp)
                self.assertEqual(
                    json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"],
                    "pending_unlink",
                )

        # 6. Stable applied-events-file positive control succeeds with unlink_only_all_accounted.
        with self.subTest("stable_applied_events_file_positive_control"):
            with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                root = Path(state_d)
                meta = Path(meta_d)
                bid = "rb-r20-proof-ok"
                temp, target, _tgt_st, tmp_st = self._build_binding_files(
                    root,
                    bid,
                    target_bytes=HOSTED_TARGET_BYTES,
                    temp_bytes=HOSTED_TEMP_BYTES,
                )
                ev2_id = tmp_st["pending"][1]["event_id"]
                desired_file = self._write_json(meta / "desired.json", _make_desired(bid))
                proof_file = self._write_json(
                    meta / "applied.json",
                    {"complete": True, "events": [{"event_id": ev2_id, "applied": True}]},
                )
                receipt_path = meta / "archive" / "r20-proof-ok.receipt.json"

                class _StableFleetHandler(BaseHTTPRequestHandler):
                    def log_message(self, format: str, *args: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        body = _fleet_body([])
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                srv, th, srv_url = _start_server(_StableFleetHandler)
                try:
                    rc, out = _run_cli(
                        [
                            "--state-root", str(root),
                            "--temp-path", str(temp),
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_path),
                            "--desired-state-file", str(desired_file),
                            "--applied-events-file", str(proof_file),
                            "--reconciler-url", srv_url,
                            "--now-epoch", str(FIXED_NOW_EPOCH),
                        ]
                    )
                finally:
                    _stop_server(srv, th)
                self.assertEqual(rc, 0)
                self.assertEqual(out["status"], "reconciled")
                self.assertEqual(out["results"][0]["action"], "unlink_only_all_accounted")
                self.assertFalse(temp.exists())
                rec = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertEqual(rec["unlink_status"], "unlinked")
                self.assertEqual(
                    rec["event_summary"]["proof_refs"],
                    {ev2_id: f"applied_events_file:{ev2_id}"},
                )

    def test_pr9532_r21_non_trimmed_binding_ids_and_aliases_rejected_17mb(self) -> None:
        bid = "rb-9517-merge"

        def _atomic_write_json(path: Path, payload: Any) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)

        def _retired_entry(binding_id: str, **extra: Any) -> Dict[str, Any]:
            entry: Dict[str, Any] = {
                "binding_id": binding_id,
                "status": "retired",
                "deployment_mode": "paper",
                "exclusion_reason": "terminal_status",
            }
            entry.update(extra)
            return entry

        # 1. Initial dry-run & apply (exact Codex repro + alias/whitespace variants + controls).
        initial_cases = [
            (
                "excluded_trailing_space_codex_repro",
                {"bindings": [], "excluded": [_retired_entry(f"{bid} ")]},
                {"status": "healthy", "workers": []},
                None,
                "malformed_desired_state",
            ),
            (
                "excluded_leading_space",
                {"bindings": [], "excluded": [_retired_entry(f" {bid}")]},
                {"status": "healthy", "workers": []},
                None,
                "malformed_desired_state",
            ),
            (
                "excluded_non_trimmed_runtime_binding_id",
                {"bindings": [], "excluded": [_retired_entry(bid, runtime_binding_id=f"{bid} ")]},
                {"status": "healthy", "workers": []},
                None,
                "malformed_desired_state",
            ),
            (
                "excluded_non_trimmed_metadata_binding_id",
                {"bindings": [], "excluded": [_retired_entry(bid, metadata={"binding_id": f"{bid} "})]},
                {"status": "healthy", "workers": []},
                None,
                "malformed_desired_state",
            ),
            (
                "excluded_wrong_state_filename",
                {"bindings": [], "excluded": [_retired_entry(bid, state_filename=_binding_state_filename("rb-other"))]},
                {"status": "healthy", "workers": []},
                None,
                "malformed_desired_state",
            ),
            (
                "desired_bindings_non_trimmed_id",
                {
                    "bindings": [{"binding_id": f"{bid} ", "status": "active", "deployment_mode": "paper"}],
                    "excluded": [_retired_entry(bid)],
                },
                {"status": "healthy", "workers": []},
                None,
                "malformed_desired_state",
            ),
            (
                "fleet_workers_non_trimmed_id",
                {"bindings": [], "excluded": [_retired_entry(bid)]},
                {"status": "healthy", "workers": [{"binding_id": f" {bid}", "status": "stopped"}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "monitoring_sessions_non_trimmed_id",
                {"bindings": [], "excluded": [_retired_entry(bid)]},
                {
                    "status": "healthy",
                    "workers": [],
                    "monitoring_sessions": [
                        {
                            "binding_id": f"{bid} ",
                            "active": False,
                            "status": "ended",
                            "ended_at": "2026-10-15T00:00:00Z",
                        }
                    ],
                },
                None,
                "malformed_fleet_state",
            ),
            (
                "retirement_proof_standalone_trailing_space",
                {"bindings": [], "excluded": []},
                {"status": "healthy", "workers": []},
                {
                    "binding_id": f"{bid} ",
                    "status": "retired",
                    "deployment_mode": "paper",
                    "source": "runtime_manager_audit",
                    "verified_at": "2026-10-15T00:00:00Z",
                },
                "unverified_binding_status",
            ),
            (
                "retirement_proof_alongside_valid_excluded_non_trimmed_rbid",
                {"bindings": [], "excluded": [_retired_entry(bid)]},
                {"status": "healthy", "workers": []},
                {
                    "binding_id": bid,
                    "runtime_binding_id": f" {bid}",
                    "status": "retired",
                    "deployment_mode": "paper",
                    "source": "runtime_manager_audit",
                    "verified_at": "2026-10-15T00:00:00Z",
                },
                "contradictory_retirement_proof",
            ),
            (
                "control_paused_binding",
                {"bindings": [], "excluded": [_retired_entry(bid, status="paused")]},
                {"status": "healthy", "workers": []},
                None,
                "protected_paused_binding",
            ),
            (
                "control_unrelated_trimmed_binding",
                {"bindings": [], "excluded": [_retired_entry("rb-unrelated-trimmed")]},
                {"status": "healthy", "workers": []},
                None,
                "unverified_binding_status",
            ),
        ]

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                root,
                bid,
                target_bytes=HOSTED_TARGET_BYTES,
                temp_bytes=HOSTED_TEMP_BYTES,
            )
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()

            for label, desired_obj, fleet_obj, proof_obj, expected_prot in initial_cases:
                with self.subTest(phase="initial", case=label):
                    desired_file = self._write_json(meta / f"{label}.desired.json", desired_obj)
                    fleet_file = self._write_json(meta / f"{label}.fleet.json", fleet_obj)
                    receipt_path = meta / "archive" / f"{label}.receipt.json"
                    common_args = [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                    if proof_obj is not None:
                        proof_file = self._write_json(meta / f"{label}.proof.json", proof_obj)
                        common_args.extend(["--retirement-proof-file", str(proof_file)])

                    dry_rc, dry_out = _run_cli(common_args)
                    self.assertEqual(dry_rc, 0, label)
                    self.assertEqual(dry_out["status"], "dry_run_blocked", label)
                    self.assertEqual(dry_out["results"][0]["action"], "blocked", label)
                    self.assertEqual(
                        dry_out["results"][0]["binding_protection"]["status"],
                        expected_prot,
                        label,
                    )
                    self.assertNotEqual(
                        dry_out["results"][0]["binding_protection"]["status"],
                        "verified_retired",
                        label,
                    )

                    app_rc, app_out = _run_cli(
                        common_args
                        + [
                            "--apply",
                            "--operator-authorization", OP_AUTH,
                            "--receipt-path", str(receipt_path),
                        ]
                    )
                    self.assertEqual(app_rc, 1, label)
                    self.assertEqual(app_out["status"], "blocked", label)
                    self.assertEqual(
                        app_out["results"][0]["binding_protection"]["status"],
                        expected_prot,
                        label,
                    )
                    self.assertEqual(target.read_bytes(), raw_target, label)
                    self.assertEqual(temp.read_bytes(), raw_temp, label)
                    self.assertFalse(receipt_path.exists(), label)

            # Positive control: exact trimmed binding_id merges and unlinks cleanly.
            with self.subTest(phase="initial", case="control_exact_trimmed_succeeds"):
                ok_desired = self._write_json(
                    meta / "ok.desired.json",
                    {"bindings": [], "excluded": [_retired_entry(bid)]},
                )
                ok_fleet = self._write_json(meta / "ok.fleet.json", {"status": "healthy", "workers": []})
                ok_receipt = meta / "archive" / "ok.receipt.json"
                ok_rc, ok_out = _run_cli(
                    [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(ok_receipt),
                        "--desired-state-file", str(ok_desired),
                        "--fleet-state-file", str(ok_fleet),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                )
                self.assertEqual(ok_rc, 0)
                self.assertEqual(ok_out["status"], "reconciled")
                self.assertEqual(ok_out["results"][0]["action"], "merge_and_unlink")
                self.assertFalse(temp.exists())
                self.assertEqual(json.loads(ok_receipt.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

        # 2. Pre-replace refresh rejects non-trimmed IDs and aliases with zero mutation.
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        refresh_cases = [
            (
                "excluded_leading_space",
                {"bindings": [], "excluded": [_retired_entry(f" {bid}")]},
                {"status": "healthy", "workers": []},
                None,
                "malformed_desired_state",
            ),
            (
                "excluded_non_trimmed_runtime_binding_id",
                {"bindings": [], "excluded": [_retired_entry(bid, runtime_binding_id=f"{bid} ")]},
                {"status": "healthy", "workers": []},
                None,
                "malformed_desired_state",
            ),
            (
                "monitoring_sessions_non_trimmed_id",
                {"bindings": [], "excluded": [_retired_entry(bid)]},
                {
                    "status": "healthy",
                    "workers": [],
                    "monitoring_sessions": [
                        {
                            "binding_id": f" {bid}",
                            "active": False,
                            "status": "ended",
                            "ended_at": "2026-10-15T00:00:00Z",
                        }
                    ],
                },
                None,
                "malformed_fleet_state",
            ),
            (
                "retirement_proof_non_trimmed_alias",
                {"bindings": [], "excluded": [_retired_entry(bid)]},
                {"status": "healthy", "workers": []},
                {
                    "binding_id": bid,
                    "runtime_binding_id": f"{bid} ",
                    "status": "retired",
                    "deployment_mode": "paper",
                    "source": "runtime_manager_audit",
                    "verified_at": "2026-10-15T00:00:00Z",
                },
                "contradictory_retirement_proof",
            ),
        ]

        for label, bad_desired, bad_fleet, bad_proof, expected_prot in refresh_cases:
            with self.subTest(phase="pre_replace_refresh", case=label):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_target = target.read_bytes()
                    raw_temp = temp.read_bytes()
                    desired_file = self._write_json(
                        meta / "desired.json",
                        {"bindings": [], "excluded": [_retired_entry(bid)]},
                    )
                    fleet_file = self._write_json(meta / "fleet.json", {"status": "healthy", "workers": []})
                    proof_file: Optional[Path] = None
                    if bad_proof is not None:
                        proof_file = self._write_json(
                            meta / "proof.json",
                            {
                                "binding_id": bid,
                                "status": "retired",
                                "deployment_mode": "paper",
                                "source": "runtime_manager_audit",
                                "verified_at": "2026-10-15T00:00:00Z",
                            },
                        )
                    receipt_path = meta / "archive" / f"refresh-{label}.receipt.json"
                    real_stat_arch = pfr._stat_archive_dir_bounded
                    state = {"swapped": False}

                    def _spy_stat_arch(archive_dir: Path, **kwargs: Any):
                        # Only swap on the pre-replace gate after the staging sibling is created.
                        if not state["swapped"] and any(
                            p.name.startswith(f".{target.name}.") and p.name.endswith(".tmp")
                            for p in root.iterdir()
                        ):
                            state["swapped"] = True
                            _atomic_write_json(desired_file, bad_desired)
                            _atomic_write_json(fleet_file, bad_fleet)
                            if proof_file is not None and bad_proof is not None:
                                _atomic_write_json(proof_file, bad_proof)
                        return real_stat_arch(archive_dir, **kwargs)

                    argv = [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_path),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                    if proof_file is not None:
                        argv.extend(["--retirement-proof-file", str(proof_file)])

                    with patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_spy_stat_arch):
                        rc, out = _run_cli(argv)

                    self.assertTrue(state["swapped"], label)
                    self.assertEqual(rc, 1, label)
                    self.assertEqual(out["status"], "blocked", label)
                    self.assertEqual(
                        out["results"][0]["binding_protection"]["status"],
                        expected_prot,
                        label,
                    )
                    self.assertIn(expected_prot, out["results"][0]["blocking_reasons"], label)
                    self.assertEqual(target.read_bytes(), raw_target, label)
                    self.assertEqual(temp.read_bytes(), raw_temp, label)
                    self.assertFalse(receipt_path.exists(), label)

        # 3. pending_unlink resume rejects non-trimmed IDs and aliases, preserving target, temp, and receipt.
        for label, bad_desired, bad_fleet, bad_proof, expected_prot in refresh_cases:
            with self.subTest(phase="pending_unlink_resume", case=label):
                with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
                    root = Path(state_d)
                    meta = Path(meta_d)
                    temp, target, _tgt_st, _tmp_st = self._build_binding_files(
                        root,
                        bid,
                        target_bytes=HOSTED_TARGET_BYTES,
                        temp_bytes=HOSTED_TEMP_BYTES,
                    )
                    raw_temp = temp.read_bytes()
                    ok_desired = {"bindings": [], "excluded": [_retired_entry(bid)]}
                    ok_fleet = {"status": "healthy", "workers": []}
                    receipt_path = meta / "archive" / f"resume-{label}.receipt.json"

                    def _interrupt_before_unlink(**_kwargs: Any) -> None:
                        raise RuntimeError("stop-at-pending-unlink")

                    with self.assertRaisesRegex(RuntimeError, "stop-at-pending-unlink"):
                        apply_paper_outbox_temp_reconciliation(
                            temp_path=temp,
                            target_path=target,
                            receipt_path=receipt_path,
                            operator_authorization=OP_AUTH,
                            now_ns=FIXED_NOW_NS,
                            desired_state=ok_desired,
                            fleet_state=ok_fleet,
                            _before_unlink_hook=_interrupt_before_unlink,
                        )
                    self.assertTrue(receipt_path.exists(), label)
                    raw_target_after_merge = target.read_bytes()
                    raw_receipt = receipt_path.read_bytes()
                    self.assertEqual(
                        json.loads(raw_receipt.decode("utf-8"))["unlink_status"],
                        "pending_unlink",
                        label,
                    )

                    desired_file = self._write_json(meta / "desired.json", bad_desired)
                    fleet_file = self._write_json(meta / "fleet.json", bad_fleet)
                    argv = [
                        "--state-root", str(root),
                        "--temp-path", str(temp),
                        "--apply",
                        "--operator-authorization", OP_AUTH,
                        "--receipt-path", str(receipt_path),
                        "--desired-state-file", str(desired_file),
                        "--fleet-state-file", str(fleet_file),
                        "--now-epoch", str(FIXED_NOW_EPOCH),
                    ]
                    if bad_proof is not None:
                        proof_file = self._write_json(meta / "proof.json", bad_proof)
                        argv.extend(["--retirement-proof-file", str(proof_file)])

                    rc, out = _run_cli(argv)
                    self.assertEqual(rc, 1, label)
                    self.assertEqual(out["status"], "blocked", label)
                    self.assertEqual(
                        out["results"][0]["binding_protection"]["status"],
                        expected_prot,
                        label,
                    )
                    self.assertIn(expected_prot, out["results"][0]["blocking_reasons"], label)
                    self.assertEqual(target.read_bytes(), raw_target_after_merge, label)
                    self.assertEqual(temp.read_bytes(), raw_temp, label)
                    self.assertEqual(receipt_path.read_bytes(), raw_receipt, label)


def _unit_leader_store():
    from services.paper_fleet_reconciler.paper_fleet_reconciler import InMemoryFencedLeaderStore

    return InMemoryFencedLeaderStore()


def _make_binding(
    binding_id: str = "b-001",
    runtime_id: str = "rt-001",
    capital_pool_id: str = "pool-a",
    deployment_mode: str = "paper",
    status: str = "active",
    **kwargs: Any,
) -> Dict[str, Any]:
    return {
        "binding_id": binding_id,
        "runtime_id": runtime_id,
        "capital_pool_id": capital_pool_id,
        "artifact_id": "art-001",
        "artifact_version": "1.0.0",
        "plan_id": "plan-001",
        "persona_capital_binding_id": "pcb-001",
        "deployment_mode": deployment_mode,
        "status": status,
        **kwargs,
    }


class TestPaperOutboxTempReconciliation(unittest.TestCase):
    """Deterministic tests for fail-closed paper outbox temp reconciliation."""

    @staticmethod
    def _make_event_record(
        *,
        note: str = "ev",
        now: str = "2026-10-15T00:00:00Z",
        prior: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], str, Dict[str, Any]]:
        from services.trade_journey.correlation_envelope import (
            mint_trade_envelope,
            propagate_envelope,
        )

        if prior is None:
            env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "paper"},
                producer="paper_runtime",
                now=now,
            )
            seq = 1
        else:
            parent_env = prior["payload"]["correlation_envelope"]
            env = propagate_envelope(
                parent_env,
                producer="paper_runtime",
                event_id=str(uuid.uuid4()),
                event_time=now,
            )
            seq = int(prior["sequence_no"]) + 1
        payload = {
            "event_id": env["event_id"],
            "aggregate_type": "trade_journey",
            "aggregate_id": env["journey_id"],
            "sequence_no": seq,
            "causal_parent_id": env["causation_event_id"],
            "correlation_envelope": env,
            "note": note,
        }
        checkpoint = {
            "sequence_no": seq,
            "event_id": env["event_id"],
            "correlation_envelope": env,
        }
        return (payload, env["journey_id"], checkpoint)

    def _seed_outbox(self, path: Path, items: List[tuple[Dict[str, Any], str, Dict[str, Any]]]) -> Dict[str, Any]:
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        outbox = LifecycleTelemetryOutbox(path)
        for payload, jid, checkpoint in items:
            outbox.admit(payload=payload, journey_id=jid, checkpoint=checkpoint)
        return json.loads(path.read_text(encoding="utf-8"))

    def test_automatic_reconcile_still_keeps_differing_pending_temp(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename

        old_ns = time.time_ns() - 6_523_020 * 10**9
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-diff-auto-keep"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"

            ev1 = self._make_event_record(note="base-event")
            self._seed_outbox(target, [ev1])
            ev1_rec = json.loads(target.read_text(encoding="utf-8"))["pending"][0]
            ev2 = self._make_event_record(note="unapplied-event", prior=ev1_rec)
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))

            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()

            self.assertTrue(temp.exists())
            self.assertTrue(target.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(target.read_bytes(), orig_target)

    def test_merge_unapplied_event_then_drain_allows_reconciler_cleanup(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            PaperFleetReconciler,
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
            plan_paper_outbox_temp_reconciliation,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            receipt_path = Path(rd) / "reconcile.receipt.json"
            bid = "retired-merge-drain"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.11223344.tmp"

            ev1 = self._make_event_record(note="base-event")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="temp-only-event", prior=target_state["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))

            desired_state = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet_state = {"workers": []}

            plan = plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired_state,
                fleet_state=fleet_state,
            )
            self.assertTrue(plan["eligible_for_apply"])
            self.assertEqual(plan["action"], "merge_and_unlink")
            self.assertEqual(plan["event_summary"]["merged_count"], 1)
            self.assertEqual(plan["event_summary"]["already_in_target_count"], 1)

            result = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization="op-auth-2026-12-30T06:22:37Z",
                now_ns=now_ns,
                desired_state=desired_state,
                fleet_state=fleet_state,
            )
            self.assertEqual(result["status"], "reconciled")
            self.assertFalse(temp.exists())
            self.assertTrue(receipt_path.exists())

            loaded = LifecycleTelemetryOutbox(target)
            pending_ids = [r["event_id"] for r in loaded.pending()]
            self.assertEqual(pending_ids, [ev1[0]["event_id"], ev2[0]["event_id"]])

            # Pending target must survive reconciler cleanup until events drain.
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()
            self.assertTrue(target.exists())

            # Once drained, reconciler cleans up the retired outbox normally.
            loaded.acknowledge_many(pending_ids)
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()
            self.assertFalse(target.exists())

    def test_live_paused_active_worker_and_unverified_remain_protected_even_with_proof(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "protected-binding-1"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.aabbccdd.tmp"
            ev1 = self._make_event_record(note="base")
            self._seed_outbox(target, [ev1])
            self._seed_outbox(temp, [ev1])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_bytes = temp.read_bytes()

            proof = {
                "binding_id": bid,
                "status": "retired",
                "source": "operator_audit",
                "verified_at": "2026-12-30T06:22:37Z",
            }
            cases = [
                ("protected_live_binding", {"bindings": [_make_binding(bid, status="active")], "excluded": []}, {"workers": []}, proof),
                ("protected_paused_binding", {"bindings": [], "excluded": [_make_binding(bid, status="paused")]}, {"workers": []}, proof),
                ("protected_active_worker", {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}, {"workers": [{"binding_id": bid, "status": "running"}]}, proof),
                ("protected_non_retired_binding", {"bindings": [], "excluded": [_make_binding(bid, status="draining")]}, {"workers": []}, proof),
                ("unverified_binding_status", {"bindings": [], "excluded": []}, {"workers": []}, None),
            ]
            for idx, (expected_reason, desired, fleet, rproof) in enumerate(cases):
                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / f"receipt-{idx}.json",
                    operator_authorization="op-auth-2026-12-30T06:22:37Z",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    retirement_proof=rproof,
                )
                self.assertEqual(res["status"], "blocked", expected_reason)
                self.assertIn(expected_reason, res["blocking_reasons"])
                self.assertTrue(temp.exists())
                self.assertEqual(temp.read_bytes(), orig_bytes)
                self.assertFalse((Path(rd) / f"receipt-{idx}.json").exists())

    def test_lock_contention_and_toctou_hooks_fail_closed_without_creating_lock(self) -> None:
        import fcntl

        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-lock-toctou"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.55667788.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            # 1. Directory atomic_write_guard contention fails closed and creates no .lock file.
            dir_fd = os.open(root, os.O_RDONLY)
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / "dir-lock.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            finally:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
                os.close(dir_fd)
            self.assertEqual(res["status"], "blocked")
            self.assertIn("directory_lock_contended", res["blocking_reasons"])
            self.assertFalse(target.with_name(f".{target.name}.lock").exists())
            self.assertFalse(target.with_name(f"{target.name}.lock").exists())

            # 2. Existing target .lock contention fails closed.
            lock_path = target.with_name(f"{target.name}.lock")
            lock_path.write_text("", encoding="utf-8")
            lfd = os.open(lock_path, os.O_RDONLY)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                res_lock = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / "file-lock.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)
            self.assertEqual(res_lock["status"], "blocked")
            self.assertIn("target_lock_contended", res_lock["blocking_reasons"])
            lock_path.unlink()

            # 3. _before_lock_hook drift aborts before modifying target or temp.
            def _mutate_target() -> None:
                target.write_bytes(orig_target + b" ")

            res_before_lock = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=Path(rd) / "before-lock.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_lock_hook=_mutate_target,
            )
            self.assertEqual(res_before_lock["status"], "blocked")
            self.assertIn("stat_changed_before_apply", res_before_lock["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            target.write_bytes(orig_target)

            # 4. _before_unlink_hook drift keeps temp and leaves pending_unlink receipt.
            def _touch_temp() -> None:
                os.utime(temp, ns=(old_ns + 1_000_000_000, old_ns + 1_000_000_000))

            unlink_receipt = Path(rd) / "before-unlink.json"
            res_before_unlink = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=unlink_receipt,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_touch_temp,
            )
            self.assertEqual(res_before_unlink["status"], "blocked")
            self.assertIn("temp_changed_before_unlink", res_before_unlink["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(unlink_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_before_unlink_target_revert_fails_closed_on_apply_and_resume(self) -> None:
        import hashlib

        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-target-revert"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.1234abcd.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="second-event", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}
            receipt_path = Path(rd) / "revert.receipt.json"

            # 1. Initial apply: hook rewrites target back to pre-merge valid content.
            def _revert_target() -> None:
                target.write_bytes(orig_target)

            res_apply = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_revert_target,
            )
            self.assertEqual(res_apply["status"], "blocked")
            self.assertIn("target_changed_before_unlink", res_apply["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            self.assertEqual(len(LifecycleTelemetryOutbox(temp).pending()), 2)

            # 2. Subsequent resume while target is still reverted fails closed with resume_target_mismatch.
            res_mismatch = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_mismatch["status"], "blocked")
            self.assertIn("resume_target_mismatch", res_mismatch["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Resume pending_unlink with target matching target_after, then hook reverts target before unlink.
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            receipt_obj = json.loads(receipt_path.read_text(encoding="utf-8"))
            receipt_obj["target_after"] = {
                "bytes": len(merged_bytes),
                "sha256": hashlib.sha256(merged_bytes).hexdigest(),
                "pending_count": 2,
            }
            receipt_path.write_text(json.dumps(receipt_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            target.write_bytes(merged_bytes)

            res_resume = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_revert_target,
            )
            self.assertEqual(res_resume["status"], "blocked")
            self.assertIn("target_changed_before_unlink", res_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_json_type_exact_payload_and_envelope_comparison(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
            plan_paper_outbox_temp_reconciliation,
        )

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-type-exact"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.dead0001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            temp_state = self._seed_outbox(temp, [ev1])
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            for label, t_val, tmp_val in (
                ("bool_vs_int", True, 1),
                ("false_vs_zero", False, 0),
                ("int_vs_float", 1, 1.0),
                ("nested_bool_vs_int", {"a": [True]}, {"a": [1]}),
            ):
                t_mod = deepcopy(target_state)
                p_mod = deepcopy(temp_state)
                t_mod["pending"][0]["payload"]["flag"] = t_val
                p_mod["pending"][0]["payload"]["flag"] = tmp_val
                target.write_text(json.dumps(t_mod, sort_keys=True), encoding="utf-8")
                temp.write_text(json.dumps(p_mod, sort_keys=True), encoding="utf-8")
                os.utime(temp, ns=(old_ns, old_ns))

                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / f"{label}.receipt.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn("event_payload_conflict", res["blocking_reasons"], label)
                self.assertTrue(temp.exists(), label)

            # correlation_envelope True vs 1 mismatch in applied-event proof (_verify_applied_event_result).
            from services.paper_fleet_reconciler.paper_fleet_reconciler import _json_exact_equal, _verify_applied_event_result

            self.assertFalse(_json_exact_equal({"flag": True}, {"flag": 1}))
            self.assertFalse(_json_exact_equal({"flag": False}, {"flag": 0}))
            self.assertFalse(_json_exact_equal({"flag": 1}, {"flag": 1.0}))
            self.assertTrue(_json_exact_equal({"flag": True, "n": [1, 2.0]}, {"flag": True, "n": [1, 2.0]}))

            temp_rec = deepcopy(temp_state["pending"][0])
            temp_rec["payload"]["correlation_envelope"]["ext_flag"] = True
            proof_event = deepcopy(temp_rec["payload"])
            proof_event["correlation_envelope"]["ext_flag"] = 1
            outcome, info, _source = _verify_applied_event_result(
                temp_rec,
                {
                    "status": "applied",
                    "source": "telemetry_http",
                    "event": proof_event,
                },
            )
            self.assertEqual(outcome, "mismatch")
            self.assertIn("correlation_envelope", info)

            # Also verify plan_paper_outbox_temp_reconciliation surfaces mismatch for valid outbox.
            target_acked = deepcopy(target_state)
            target_acked["pending"] = []
            target.write_text(json.dumps(target_acked, sort_keys=True), encoding="utf-8")
            temp.write_text(json.dumps(temp_state, sort_keys=True), encoding="utf-8")
            os.utime(temp, ns=(old_ns, old_ns))
            mismatched_event = deepcopy(temp_state["pending"][0]["payload"])
            mismatched_event["correlation_envelope"]["ext_flag"] = 1
            plan = plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {
                    "status": "applied",
                    "source": "telemetry_http",
                    "event": mismatched_event,
                },
            )
            self.assertEqual(plan["action"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", plan["blocking_reasons"])

    def test_staging_temp_filename_matches_existing_stale_temp_sweep(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            _RETIRED_BINDING_STORE_RE,
            _binding_state_filename,
        )
        from services.foundation.reliable_delivery import (
            _is_stale_temp_candidate,
            extract_stale_temp_target,
        )

        target_name = f"{_binding_state_filename('retired-sweep-name')}.lifecycle-outbox.json"
        staging_name = f".{target_name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        self.assertEqual(
            extract_stale_temp_target(staging_name, _RETIRED_BINDING_STORE_RE),
            target_name,
        )
        self.assertTrue(_is_stale_temp_candidate(target_name, staging_name))

        # Verify legacy .reconcile-<uuid>.tmp would NOT have matched existing sweep naming.
        legacy_bad = f".{target_name}.reconcile-{uuid.uuid4().hex}.tmp"
        self.assertIsNone(extract_stale_temp_target(legacy_bad, _RETIRED_BINDING_STORE_RE))

    def test_finding1_temp_and_lock_replaced_during_target_reread_preserved(self) -> None:
        from copy import deepcopy
        import hashlib

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-f1-reread"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f1000001.tmp"
            ev1 = self._make_event_record(note="ev1")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="ev2", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            ev3 = self._make_event_record(note="ev3", prior=temp_state["pending"][1])
            three_event_state = deepcopy(temp_state)
            three_event_state["pending"].append(
                {
                    "admission_no": three_event_state["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            three_event_state["next_admission_no"] += 1
            three_event_state["chains"][ev3[1]] = ev3[2]
            three_event_bytes = json.dumps(three_event_state, sort_keys=True, allow_nan=False).encode("utf-8")
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}
            receipt_path = Path(rd) / "f1-apply.receipt.json"

            orig_parse = pfr.parse_strict_paper_outbox_file
            armed = {"on": False}

            def _swap_temp_on_target_parse(path: Path) -> Dict[str, Any]:
                if armed["on"] and Path(path) == target:
                    armed["on"] = False
                    temp.write_bytes(three_event_bytes)
                    os.utime(temp, ns=(old_ns, old_ns))
                return orig_parse(path)

            # 1. Initial apply: _verify_target_before_unlink calls parse_strict_paper_outbox_file(target);
            # swapping temp during that read must NOT delete the 3-event replacement.
            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_swap_temp_on_target_parse):
                def _arm_apply() -> None:
                    armed["on"] = True

                res_apply = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=receipt_path,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    _before_unlink_hook=_arm_apply,
                )
            self.assertEqual(res_apply["status"], "blocked")
            self.assertIn("temp_changed_before_unlink", res_apply["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), three_event_bytes)
            self.assertEqual(len(LifecycleTelemetryOutbox(temp).pending()), 3)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 2. Resume pending_unlink: same swap during target reread must preserve 3-event replacement.
            temp_state_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(temp_state_bytes)
            os.utime(temp, ns=(old_ns, old_ns))
            target.write_bytes(temp_state_bytes)
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))
            rec["temp_before"]["bytes"] = len(temp_state_bytes)
            rec["temp_before"]["sha256"] = hashlib.sha256(temp_state_bytes).hexdigest()
            rec["target_after"] = {
                "bytes": len(temp_state_bytes),
                "sha256": hashlib.sha256(temp_state_bytes).hexdigest(),
                "pending_count": 2,
            }
            receipt_path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_swap_temp_on_target_parse):
                def _arm_resume() -> None:
                    armed["on"] = True

                res_resume = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=receipt_path,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    _before_unlink_hook=_arm_resume,
                )
            self.assertEqual(res_resume["status"], "blocked")
            self.assertIn("temp_changed_before_unlink", res_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), three_event_bytes)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Creating a target .lock file during target reread must fail closed with target_lock_changed.
            temp.write_bytes(temp_state_bytes)
            os.utime(temp, ns=(old_ns, old_ns))
            lock_armed = {"on": False}
            lock_path = target.with_name(f"{target.name}.lock")

            def _create_lock_on_target_parse(path: Path) -> Dict[str, Any]:
                if lock_armed["on"] and Path(path) == target:
                    lock_armed["on"] = False
                    lock_path.write_text("", encoding="utf-8")
                return orig_parse(path)

            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_create_lock_on_target_parse):
                def _arm_lock() -> None:
                    lock_armed["on"] = True

                res_lock = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=receipt_path,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    _before_unlink_hook=_arm_lock,
                )
            self.assertEqual(res_lock["status"], "blocked")
            self.assertIn("target_lock_changed", res_lock["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), temp_state_bytes)

    def test_finding2_payload_sha256_nested_outer_and_type_validation(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import _canonical_json_sha256, _verify_applied_event_result

        ev1 = self._make_event_record(note="digest-check")
        temp_rec = {
            "admission_no": 1,
            "journey_id": ev1[1],
            "event_id": ev1[0]["event_id"],
            "sequence_no": ev1[2]["sequence_no"],
            "payload": ev1[0],
        }
        expected_sha = _canonical_json_sha256(ev1[0])
        zero_sha = "0" * 64

        nested_bad = {**ev1[0], "status": "applied", "payload_sha256": zero_sha}
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": nested_bad})[0],
            "mismatch",
        )
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": ev1[0], "payload_sha256": zero_sha})[0],
            "mismatch",
        )
        nested_good = {**ev1[0], "status": "applied", "payload_sha256": expected_sha}
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": nested_good, "payload_sha256": zero_sha})[0],
            "mismatch",
        )
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": nested_bad, "payload_sha256": expected_sha})[0],
            "mismatch",
        )
        for bad_val in (None, 123, "", f"  {expected_sha}"):
            self.assertEqual(
                _verify_applied_event_result(temp_rec, {"status": "applied", "event": ev1[0], "payload_sha256": bad_val})[0],
                "error",
                repr(bad_val),
            )
            self.assertEqual(
                _verify_applied_event_result(temp_rec, {"status": "applied", "event": {**ev1[0], "payload_sha256": bad_val}})[0],
                "error",
                repr(bad_val),
            )
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "event": "not-a-dict"})[0],
            "error",
        )
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": nested_good, "payload_sha256": expected_sha})[0],
            "already_applied_in_telemetry",
        )

    def test_finding3_protection_refresh_under_guard_blocks_apply_and_resume(self) -> None:
        import hashlib

        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-f3-refresh"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f3000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            retired_desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            empty_fleet = {"workers": []}

            cases = [
                ("protected_paused_binding", lambda: {"desired_state": {"bindings": [], "excluded": [_make_binding(bid, status="paused")]}, "fleet_state": empty_fleet}),
                ("protected_active_worker", lambda: {"desired_state": retired_desired, "fleet_state": {"workers": [{"binding_id": bid, "status": "running"}]}}),
                ("protected_live_binding", lambda: {"desired_state": {"bindings": [_make_binding(bid, status="active")], "excluded": []}, "fleet_state": empty_fleet}),
                ("protection_refresh_failed", lambda: {"errors": ["desired-state lookup failed"]}),
                ("protection_refresh_failed", lambda: (_ for _ in ()).throw(RuntimeError("boom"))),
            ]
            for idx, (expected_reason, provider) in enumerate(cases):
                rpath = Path(rd) / f"f3-apply-{idx}.receipt.json"
                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rpath,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=empty_fleet,
                    protection_state_provider=provider,
                )
                self.assertEqual(res["status"], "blocked", expected_reason)
                self.assertIn(expected_reason, res["blocking_reasons"])
                self.assertEqual(target.read_bytes(), orig_target)
                self.assertEqual(temp.read_bytes(), orig_temp)
                self.assertFalse(rpath.exists())

            # Resume path also enforces fresh protection check under guard.
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(merged_bytes)
            resume_receipt = Path(rd) / "f3-resume.receipt.json"
            resume_receipt.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                        "operator_authorization": "op-auth",
                        "reconciled_at": "2026-12-30T06:22:37Z",
                        "action": "merge_and_unlink",
                        "temp_path": str(temp),
                        "target_path": str(target),
                        "age_seconds": 90_000,
                        "binding_protection": {
                            "eligible": True,
                            "status": "verified_retired",
                            "binding_id": bid,
                            "state_filename": _binding_state_filename(bid),
                        },
                        "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                        "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                        "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                        "event_summary": {
                            "temp_pending_count": 2,
                            "target_pending_count": 1,
                            "already_in_target_count": 1,
                            "already_applied_in_telemetry_count": 0,
                            "already_applied_by_proof_count": 0,
                            "merged_count": 1,
                            "blocked_count": 0,
                            "already_in_target_event_ids": [ev1[0]["event_id"]],
                            "already_applied_event_ids": [],
                            "merged_event_ids": [ev2[0]["event_id"]],
                            "proof_refs": {},
                        },
                        "unlink_status": "pending_unlink",
                        "unlinked_at": None,
                    }
                ),
                encoding="utf-8",
            )
            res_resume = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=resume_receipt,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=empty_fleet,
                protection_state_provider=cases[0][1],
            )
            self.assertEqual(res_resume["status"], "blocked")
            self.assertIn("protected_paused_binding", res_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(resume_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_finding4_preserves_admitted_batches_on_tied_and_lower_next_admission_no(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            for label, extra_target_events in (("tied", 0), ("lower", 1)):
                bid = f"retired-f4-{label}"
                target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
                temp = root / f"{target.name}.f4000001.tmp"

                ev_t = self._make_event_record(note=f"target-{label}")
                t_items = [ev_t]
                if extra_target_events:
                    ev_t2 = self._make_event_record(note=f"target2-{label}")
                    t_items.append(ev_t2)
                self._seed_outbox(target, t_items)

                ev_b = self._make_event_record(note=f"batch-{label}")
                batch_item = {"payload": ev_b[0], "journey_id": ev_b[1], "checkpoint": ev_b[2]}
                batch_id = f"fill-123-{label}"
                LifecycleTelemetryOutbox(temp).admit_many([batch_item], batch_id=batch_id)
                os.utime(temp, ns=(old_ns, old_ns))

                if label == "tied":
                    self.assertEqual(
                        json.loads(target.read_text(encoding="utf-8"))["next_admission_no"],
                        json.loads(temp.read_text(encoding="utf-8"))["next_admission_no"],
                    )
                else:
                    self.assertLess(
                        json.loads(temp.read_text(encoding="utf-8"))["next_admission_no"],
                        json.loads(target.read_text(encoding="utf-8"))["next_admission_no"],
                    )

                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / f"f4-{label}.receipt.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state={"bindings": [], "excluded": [_make_binding(bid, status="retired")]},
                    fleet_state={"workers": []},
                )
                self.assertEqual(res["status"], "reconciled", label)
                self.assertFalse(temp.exists(), label)

                merged = json.loads(target.read_text(encoding="utf-8"))
                self.assertIn(batch_id, merged.get("admitted_batches", []), label)
                expected_count = len(t_items) + 1
                self.assertEqual(len(merged["pending"]), expected_count, label)

                # Replaying the exact admitted batch must be an idempotent no-op.
                LifecycleTelemetryOutbox(target).admit_many([batch_item], batch_id=batch_id)
                self.assertEqual(len(LifecycleTelemetryOutbox(target).pending()), expected_count, label)

    def test_finding5_no_clobber_receipt_and_conditional_finalize(self) -> None:
        import hashlib

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-f5-receipt"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f5000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}
            foreign_bytes = b'{"foreign":"do-not-overwrite"}\n'

            # 1. Foreign receipt created in _before_lock_hook during apply is never overwritten.
            r1 = Path(rd) / "r1" / "f5-apply-race.receipt.json"
            r1.parent.mkdir(parents=True, exist_ok=True)

            def _create_foreign_r1() -> None:
                r1.write_bytes(foreign_bytes)

            res1 = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r1,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_lock_hook=_create_foreign_r1,
            )
            self.assertEqual(res1["status"], "blocked")
            self.assertIn("receipt_path_conflict", res1["blocking_reasons"])
            self.assertEqual(r1.read_bytes(), foreign_bytes)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)

            # 2. Replacing pending receipt in _before_unlink_hook during apply preserves temp & foreign receipt.
            r2 = Path(rd) / "r2" / "f5-unlink-race.receipt.json"
            r2.parent.mkdir(parents=True, exist_ok=True)

            def _replace_r2() -> None:
                r2.write_bytes(foreign_bytes)

            res2 = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r2,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_replace_r2,
            )
            self.assertEqual(res2["status"], "blocked")
            self.assertIn("receipt_changed_before_unlink", res2["blocking_reasons"])
            self.assertEqual(r2.read_bytes(), foreign_bytes)
            self.assertEqual(temp.read_bytes(), orig_temp)

            # 3. Replacing pending receipt in _before_lock_hook and _before_unlink_hook during resume.
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(merged_bytes)
            for idx, hook_name in enumerate(("_before_lock_hook", "_before_unlink_hook")):
                rr = Path(rd) / f"resume-{idx}" / f"f5-resume-{idx}.receipt.json"
                rr.parent.mkdir(parents=True, exist_ok=True)
                rr.write_text(
                    json.dumps(
                        {
                            "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                            "operator_authorization": "op-auth",
                            "reconciled_at": "2026-12-30T06:22:37Z",
                            "action": "merge_and_unlink",
                            "temp_path": str(temp),
                            "target_path": str(target),
                            "age_seconds": 90_000,
                            "binding_protection": {
                                "eligible": True,
                                "status": "verified_retired",
                                "binding_id": bid,
                                "state_filename": pfr._binding_state_filename(bid),
                            },
                            "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                            "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                            "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                            "event_summary": {
                                "temp_pending_count": 2,
                                "target_pending_count": 1,
                                "already_in_target_count": 1,
                                "already_applied_in_telemetry_count": 0,
                                "already_applied_by_proof_count": 0,
                                "merged_count": 1,
                                "blocked_count": 0,
                                "already_in_target_event_ids": [ev1[0]["event_id"]],
                                "already_applied_event_ids": [],
                                "merged_event_ids": [ev2[0]["event_id"]],
                                "proof_refs": {},
                            },
                            "unlink_status": "pending_unlink",
                            "unlinked_at": None,
                        }
                    ),
                    encoding="utf-8",
                )

                def _clobber(path: Path = rr) -> None:
                    path.write_bytes(foreign_bytes)

                res_r = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rr,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    **{hook_name: _clobber},
                )
                expected_code = "receipt_path_conflict" if hook_name == "_before_lock_hook" else "receipt_changed_before_unlink"
                self.assertEqual(res_r["status"], "blocked", hook_name)
                self.assertIn(expected_code, res_r["blocking_reasons"], hook_name)
                self.assertEqual(rr.read_bytes(), foreign_bytes, hook_name)
                self.assertEqual(temp.read_bytes(), orig_temp, hook_name)

            # 4. Conditional finalize refuses to overwrite a receipt replaced right after os.unlink(temp).
            rf = Path(rd) / "rf" / "f5-finalize-race.receipt.json"
            rf.parent.mkdir(parents=True, exist_ok=True)
            orig_unlink = os.unlink

            def _swap_receipt_after_temp_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
                orig_unlink(path, *args, **kwargs)
                if Path(path) == temp:
                    rf.write_bytes(foreign_bytes)

            with patch.object(pfr.os, "unlink", side_effect=_swap_receipt_after_temp_unlink):
                res_f = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rf,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_f["status"], "blocked")
            self.assertIn("receipt_finalize_failed", res_f["blocking_reasons"])
            self.assertEqual(rf.read_bytes(), foreign_bytes)
            self.assertFalse(temp.exists())

    def test_finding6_staging_collision_preserves_preexisting_sibling(self) -> None:
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        fixed_uuid = uuid.UUID("11111111-2222-3333-4444-555555555555")
        sentinel = b"preexisting-staging-sibling-do-not-delete"
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-f6-staging"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f6000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            collision_path = root / f".{target.name}.{os.getpid()}.{fixed_uuid.hex}.tmp"
            collision_path.write_bytes(sentinel)

            with patch.object(pfr.uuid, "uuid4", return_value=fixed_uuid):
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / "f6-collision.receipt.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res["status"], "blocked")
            self.assertIn("target_merge_write_failed", res["blocking_reasons"])
            self.assertTrue(collision_path.exists())
            self.assertEqual(collision_path.read_bytes(), sentinel)
            self.assertTrue(temp.exists())

            # When our invocation DOES create the staging file and fails on fsync, it cleans up its own file.
            collision_path.unlink()
            with (
                patch.object(pfr.uuid, "uuid4", return_value=fixed_uuid),
                patch.object(pfr.os, "fsync", side_effect=OSError("disk full")),
            ):
                res_fsync = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / "f6-fsync.receipt.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_fsync["status"], "blocked")
            self.assertIn("target_merge_write_failed", res_fsync["blocking_reasons"])
            self.assertFalse(collision_path.exists())
            self.assertTrue(temp.exists())

    def test_r3_findings_1_to_4_unit_regressions(self) -> None:
        from copy import deepcopy
        import hashlib

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-r3-all"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.r3000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            # Finding 1: target lock created, temp drifted, and foreign receipt created during staging fsync.
            orig_fsync = os.fsync
            lock_path = target.with_name(f"{target.name}.lock")
            for mode, expected_reason in (
                ("lock", "target_lock_changed"),
                ("temp", "stat_changed_before_replace"),
                ("receipt", "receipt_path_conflict"),
            ):
                rpath = Path(rd) / f"r3-f1-{mode}" / f"r3-f1-{mode}.receipt.json"
                rpath.parent.mkdir(parents=True, exist_ok=True)
                armed = {"done": False}

                def _mutate_during_fsync(fd: int, _mode: str = mode, _rp: Path = rpath) -> None:
                    orig_fsync(fd)
                    if not armed["done"]:
                        armed["done"] = True
                        if _mode == "lock":
                            lock_path.write_text("", encoding="utf-8")
                        elif _mode == "temp":
                            temp.write_bytes(orig_temp + b"\n")
                            os.utime(temp, ns=(old_ns, old_ns))
                        elif _mode == "receipt":
                            _rp.write_text('{"foreign":true}\n', encoding="utf-8")

                with patch.object(pfr.os, "fsync", side_effect=_mutate_during_fsync):
                    res = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rpath,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=desired,
                        fleet_state=fleet,
                    )
                self.assertEqual(res["status"], "blocked", mode)
                self.assertIn(expected_reason, res["blocking_reasons"], mode)
                self.assertEqual(target.read_bytes(), orig_target, mode)
                if lock_path.exists():
                    lock_path.unlink()
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))

            # Finding 2: nested 'event' rejected in validator and not_found result.
            temp_rec = {
                "admission_no": 1,
                "journey_id": ev1[1],
                "event_id": ev1[0]["event_id"],
                "sequence_no": ev1[2]["sequence_no"],
                "payload": ev1[0],
            }
            self.assertFalse(
                pfr.validate_positive_applied_event_proof(
                    {"event_id": ev1[0]["event_id"], "status": "applied", "event": ev1[0]}
                )[0]
            )
            self.assertEqual(
                pfr._verify_applied_event_result(
                    temp_rec, {"status": "not_found", "event": ev1[0]}
                )[0],
                "error",
            )
            self.assertEqual(
                pfr._verify_applied_event_result(
                    temp_rec,
                    {
                        "event_id": ev1[0]["event_id"],
                        "status": "applied",
                        "event": {"event_id": ev1[0]["event_id"], "status": "applied", "event": ev1[0]},
                    },
                )[0],
                "error",
            )

            # Finding 3: metadata binding_id mismatch, snapshot null/missing/conflicting binding_id,
            # and resume pre-unlink protection flip.
            meta_bad_state = deepcopy(temp_state)
            meta_bad_state["pending"][1]["payload"]["metadata"] = {"runtime_binding_id": "rb-other-paused"}
            temp.write_bytes(json.dumps(meta_bad_state, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(temp, ns=(old_ns, old_ns))
            res_meta = pfr.plan_paper_outbox_temp_reconciliation(
                temp, target, now_ns=now_ns, desired_state=desired, fleet_state=fleet
            )
            self.assertIn("payload_binding_identity_mismatch", res_meta["blocking_reasons"])
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            self.assertEqual(
                pfr.classify_outbox_binding_protection(
                    target.name,
                    desired_state={"bindings": [{"binding_id": None, "status": "active"}], "excluded": []},
                    fleet_state=fleet,
                )["status"],
                "malformed_desired_state",
            )
            self.assertEqual(
                pfr.classify_outbox_binding_protection(
                    target.name,
                    desired_state={"bindings": [], "excluded": [_make_binding(bid, status="retired", runtime_binding_id="rb-wrong")]},
                    fleet_state=fleet,
                )["status"],
                "malformed_desired_state",
            )
            self.assertEqual(
                pfr.classify_outbox_binding_protection(
                    target.name,
                    desired_state=desired,
                    fleet_state={"workers": [{"binding_id": None, "status": "running"}]},
                )["status"],
                "malformed_fleet_state",
            )

            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(merged_bytes)
            r_resume = Path(rd) / "r3-f3-resume" / "r3-f3-resume.receipt.json"
            r_resume.parent.mkdir(parents=True, exist_ok=True)
            r_resume.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                        "operator_authorization": "op-auth",
                        "reconciled_at": "2026-12-30T06:22:37Z",
                        "action": "merge_and_unlink",
                        "temp_path": str(temp),
                        "target_path": str(target),
                        "age_seconds": 90_000,
                        "binding_protection": {
                            "eligible": True,
                            "status": "verified_retired",
                            "binding_id": bid,
                            "state_filename": pfr._binding_state_filename(bid),
                        },
                        "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                        "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                        "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                        "event_summary": {
                            "temp_pending_count": 2,
                            "target_pending_count": 1,
                            "already_in_target_count": 1,
                            "already_applied_in_telemetry_count": 0,
                            "already_applied_by_proof_count": 0,
                            "merged_count": 1,
                            "blocked_count": 0,
                            "already_in_target_event_ids": [ev1[0]["event_id"]],
                            "already_applied_event_ids": [],
                            "merged_event_ids": [ev2[0]["event_id"]],
                            "proof_refs": {},
                        },
                        "unlink_status": "pending_unlink",
                        "unlinked_at": None,
                    }
                ),
                encoding="utf-8",
            )
            prot_state = {"status": "retired"}

            def _provider() -> Dict[str, Any]:
                return {"desired_state": {"bindings": [], "excluded": [_make_binding(bid, status=prot_state["status"])]}, "fleet_state": fleet}

            res_res_flip = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_resume,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                protection_state_provider=_provider,
                _before_unlink_hook=lambda: prot_state.__setitem__("status", "paused"),
            )
            self.assertEqual(res_res_flip["status"], "blocked")
            self.assertIn("protected_paused_binding", res_res_flip["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(r_resume.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_r4_findings_1_to_3_unit_regressions(self) -> None:
        from copy import deepcopy
        import hashlib

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-r4-all"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.r4000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            orig_t1 = target.read_bytes()
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            # Add a unique target-only pending event on an independent journey BEFORE creating temp
            # (LifecycleTelemetryOutbox(target) sweeps stale temp siblings on init).
            unique_note = "target-unique-note-r4"
            ev_tgt = self._make_event_record(note=unique_note)
            target_with_unique = self._seed_outbox(target, [ev1, ev_tgt])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            # Finding 1: same-length os.pwrite 1-byte mutation during staging fsync aborts
            # before os.replace (merge) and before os.link / os.replace (receipt publish/finalize).
            orig_fsync = os.fsync

            def _make_pwrite_fsync(scan_dir: Path, needle: bytes):
                armed = {"done": False}

                def _fn(fd: int) -> None:
                    if not armed["done"]:
                        armed["done"] = True
                        st_info = os.fstat(fd)
                        for cand in scan_dir.iterdir():
                            try:
                                cst = os.lstat(cand)
                            except OSError:
                                continue
                            if (cst.st_dev, cst.st_ino) == (st_info.st_dev, st_info.st_ino):
                                pos = cand.read_bytes().find(needle)
                                self.assertGreaterEqual(pos, 0)
                                os.pwrite(fd, b"Q", pos)
                                break
                    orig_fsync(fd)

                return _fn

            r_merge = Path(rd) / "r4-f1-merge.receipt.json"
            with patch.object(pfr.os, "fsync", side_effect=_make_pwrite_fsync(root, unique_note.encode("utf-8"))):
                res_m = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_merge,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_m["status"], "blocked")
            self.assertIn("staging_changed_before_replace", res_m["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(r_merge.exists())

            sample_rec = {
                "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                "operator_authorization": "op-auth",
                "reconciled_at": "2026-12-30T06:22:37Z",
                "action": "unlink_only_all_accounted",
                "temp_path": str(temp),
                "target_path": str(target),
                "age_seconds": 90_000,
                "binding_protection": {
                    "eligible": True,
                    "status": "verified_retired",
                    "binding_id": bid,
                    "state_filename": pfr._binding_state_filename(bid),
                },
                "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                "target_after": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest(), "pending_count": 2},
                "event_summary": {
                    "temp_pending_count": 2,
                    "target_pending_count": 2,
                    "already_in_target_count": 2,
                    "already_applied_in_telemetry_count": 0,
                    "already_applied_by_proof_count": 0,
                    "merged_count": 0,
                    "blocked_count": 0,
                    "already_in_target_event_ids": [r["event_id"] for r in target_with_unique["pending"]],
                    "already_applied_event_ids": [],
                    "merged_event_ids": [],
                    "proof_refs": {},
                },
                "unlink_status": "pending_unlink",
                "unlinked_at": None,
            }
            r_pub = Path(rd) / "r4-f1-pub.receipt.json"
            with patch.object(pfr.os, "fsync", side_effect=_make_pwrite_fsync(Path(rd), b"op-auth")):
                ok_p, pub_code, _pub_err, _psig, _psha = pfr._publish_receipt_no_clobber(r_pub, sample_rec)
            self.assertFalse(ok_p)
            self.assertEqual(pub_code, "receipt_write_failed")
            self.assertFalse(r_pub.exists())

            orig_pub_bytes = (json.dumps(sample_rec, indent=2, sort_keys=True) + "\n").encode("utf-8")
            r_pub.write_bytes(orig_pub_bytes)
            r_pub_sig = pfr.PaperFleetReconciler._lstat_file_state(r_pub)[1]
            self.assertIsNotNone(r_pub_sig)
            fin_rec = deepcopy(sample_rec)
            fin_rec["unlink_status"] = "unlinked"
            fin_rec["unlinked_at"] = "2026-12-30T06:25:00Z"
            with patch.object(pfr.os, "fsync", side_effect=_make_pwrite_fsync(Path(rd), b"op-auth")):
                ok_f, fin_code, _fin_err = pfr._finalize_receipt_conditional(
                    r_pub, fin_rec, r_pub_sig, hashlib.sha256(orig_pub_bytes).hexdigest()
                )
            self.assertFalse(ok_f)
            self.assertEqual(fin_code, "receipt_finalize_failed")
            self.assertEqual(r_pub.read_bytes(), orig_pub_bytes)

            # Finding 2: mutation during post-read protection_state_provider aborts before unlink
            # on both first apply and pending_unlink resume, leaving temp and pending_unlink intact.
            target.write_bytes(orig_t1)
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            lock_path = target.with_name(f"{target.name}.lock")
            for mutate_kind, expected_code in (
                ("target", "target_changed_before_unlink"),
                ("temp", "temp_changed_before_unlink"),
                ("receipt", "receipt_changed_before_unlink"),
                ("lock", "target_lock_changed"),
            ):
                # First-apply check (mutate on 4th provider call: after plan/guard, before-replace, and post-read).
                target.write_bytes(orig_t1)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                r_first = Path(rd) / f"first-{mutate_kind}" / f"r4-f2-first-{mutate_kind}.receipt.json"
                r_first.parent.mkdir(parents=True, exist_ok=True)
                calls = {"n": 0}

                def _provider_first(_kind: str = mutate_kind, _rp: Path = r_first, _c: Dict[str, int] = calls) -> Dict[str, Any]:
                    _c["n"] += 1
                    # Call 1: under-guard, Call 2: pre-replace, Call 3: post-read pre-unlink.
                    if _c["n"] == 3:
                        if _kind == "target":
                            target.write_bytes(merged_bytes + b"\n")
                        elif _kind == "temp":
                            temp.write_bytes(orig_temp + b"\n")
                            os.utime(temp, ns=(old_ns, old_ns))
                        elif _kind == "receipt":
                            _rp.write_bytes(b'{"tampered":true}\n')
                        elif _kind == "lock":
                            lock_path.write_text("", encoding="utf-8")
                    return {"desired_state": desired, "fleet_state": fleet}

                res_f2 = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_first,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    protection_state_provider=_provider_first,
                )
                self.assertEqual(res_f2["status"], "blocked", f"first/{mutate_kind}")
                self.assertIn(expected_code, res_f2["blocking_reasons"], f"first/{mutate_kind}")
                self.assertTrue(temp.exists(), f"first/{mutate_kind}")
                self.assertEqual(res_f2.get("unlink_status"), "pending_unlink", f"first/{mutate_kind}")
                if lock_path.exists():
                    lock_path.unlink()

                # Resume check (mutate on 2nd provider call: post-read pre-unlink).
                target.write_bytes(merged_bytes)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                r_res = Path(rd) / f"res-{mutate_kind}" / f"r4-f2-res-{mutate_kind}.receipt.json"
                r_res.parent.mkdir(parents=True, exist_ok=True)
                res_rec = {
                    "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                    "operator_authorization": "op-auth",
                    "reconciled_at": "2026-12-30T06:22:37Z",
                    "action": "merge_and_unlink",
                    "temp_path": str(temp),
                    "target_path": str(target),
                    "age_seconds": 90_000,
                    "binding_protection": {
                        "eligible": True,
                        "status": "verified_retired",
                        "binding_id": bid,
                        "state_filename": pfr._binding_state_filename(bid),
                    },
                    "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                    "target_before": {"bytes": len(orig_t1), "sha256": hashlib.sha256(orig_t1).hexdigest()},
                    "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                    "event_summary": {
                        "temp_pending_count": 2,
                        "target_pending_count": 1,
                        "already_in_target_count": 1,
                        "already_applied_in_telemetry_count": 0,
                        "already_applied_by_proof_count": 0,
                        "merged_count": 1,
                        "blocked_count": 0,
                        "already_in_target_event_ids": [ev1[0]["event_id"]],
                        "already_applied_event_ids": [],
                        "merged_event_ids": [ev2[0]["event_id"]],
                        "proof_refs": {},
                    },
                    "unlink_status": "pending_unlink",
                    "unlinked_at": None,
                }
                r_res.write_text(json.dumps(res_rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                rcalls = {"n": 0}

                def _provider_res(_kind: str = mutate_kind, _rp: Path = r_res, _c: Dict[str, int] = rcalls) -> Dict[str, Any]:
                    _c["n"] += 1
                    # Call 1: under-guard, Call 2: post-read pre-unlink.
                    if _c["n"] == 2:
                        if _kind == "target":
                            target.write_bytes(merged_bytes + b"\n")
                        elif _kind == "temp":
                            temp.write_bytes(orig_temp + b"\n")
                            os.utime(temp, ns=(old_ns, old_ns))
                        elif _kind == "receipt":
                            _rp.write_bytes(b'{"tampered":true}\n')
                        elif _kind == "lock":
                            lock_path.write_text("", encoding="utf-8")
                    return {"desired_state": desired, "fleet_state": fleet}

                res_r2 = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_res,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    protection_state_provider=_provider_res,
                )
                self.assertEqual(res_r2["status"], "blocked", f"resume/{mutate_kind}")
                self.assertIn(expected_code, res_r2["blocking_reasons"], f"resume/{mutate_kind}")
                self.assertTrue(temp.exists(), f"resume/{mutate_kind}")
                self.assertEqual(res_r2.get("unlink_status"), "pending_unlink", f"resume/{mutate_kind}")
                if lock_path.exists():
                    lock_path.unlink()

            # Finding 3: invalid proof_ref/source and receipt_validation_failed gate before mutation.
            temp_rec = {
                "admission_no": 1,
                "journey_id": ev1[1],
                "event_id": ev1[0]["event_id"],
                "sequence_no": ev1[2]["sequence_no"],
                "payload": ev1[0],
            }
            for bad_pref in ("   ", "", None, 42, " padded "):
                self.assertFalse(
                    pfr.validate_positive_applied_event_proof(
                        {"event_id": ev1[0]["event_id"], "status": "applied", "proof_ref": bad_pref}
                    )[0],
                    repr(bad_pref),
                )
                self.assertEqual(
                    pfr._verify_applied_event_result(
                        temp_rec,
                        {"event_id": ev1[0]["event_id"], "status": "applied", "proof_ref": bad_pref},
                    )[0],
                    "error",
                    repr(bad_pref),
                )
            self.assertEqual(
                pfr._verify_applied_event_result(
                    temp_rec,
                    {"event_id": ev1[0]["event_id"], "status": "applied", "source": "   "},
                )[0],
                "error",
            )
            self.assertEqual(
                pfr._verify_applied_event_result(
                    temp_rec,
                    {
                        "event_id": ev1[0]["event_id"],
                        "status": "applied",
                        "proof_ref": "outer:1",
                        "event": {"event_id": ev1[0]["event_id"], "status": "applied", "proof_ref": "inner:2"},
                    },
                )[0],
                "mismatch",
            )

            # apply_paper_outbox_temp_reconciliation fails closed before target write if newly
            # constructed pending_receipt fails _validate_reconciliation_receipt.
            target.write_bytes(orig_t1)
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            r_val = Path(rd) / "r4-f3-val" / "r4-f3-val.receipt.json"
            r_val.parent.mkdir(parents=True, exist_ok=True)
            with patch.object(pfr, "_validate_reconciliation_receipt", return_value=(False, "forced invalid")):
                res_val = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_val,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_val["status"], "blocked")
            self.assertIn("receipt_validation_failed", res_val["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_t1)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(r_val.exists())

    def test_pr9532_r5_finding1_proof_binding_identity_checks(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r5-f1"
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9

            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            ob = LifecycleTelemetryOutbox(target)
            ob.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            target_state = json.loads(target.read_text(encoding="utf-8"))
            ev2_payload, ev2_jid, ev2_cp = self._make_event_record(note="ev2", prior=target_state["pending"][0])
            ev2_payload["binding_id"] = bid
            ev2_payload["runtime_binding_id"] = bid
            ev2_cp["correlation_envelope"] = deepcopy(ev2_payload["correlation_envelope"])
            temp_state = deepcopy(target_state)
            temp_state["pending"].append(
                {
                    "admission_no": temp_state["next_admission_no"],
                    "journey_id": ev2_jid,
                    "event_id": ev2_payload["event_id"],
                    "sequence_no": ev2_cp["sequence_no"],
                    "payload": ev2_payload,
                }
            )
            temp_state["next_admission_no"] += 1
            temp_state["chains"][ev2_jid] = ev2_cp
            orig_target = target.read_bytes()
            orig_temp = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            wrong_payload = deepcopy(ev2_payload)
            wrong_payload["binding_id"] = "other-binding"
            wrong_payload["runtime_binding_id"] = "other-binding"
            wrong_cases = [
                ("both_other_binding", {**wrong_payload, "status": "applied"}, "mismatch"),
                (
                    "outer_ok_event_other",
                    {
                        "status": "applied",
                        "binding_id": bid,
                        "event": {**wrong_payload, "status": "applied"},
                    },
                    "mismatch",
                ),
                (
                    "outer_other_event_ok",
                    {
                        "status": "applied",
                        "binding_id": "other-binding",
                        "event": {**ev2_payload, "status": "applied"},
                    },
                    "mismatch",
                ),
                (
                    "outer_runtime_other_event_ok",
                    {
                        "status": "applied",
                        "runtime_binding_id": "other-binding",
                        "event": {**ev2_payload, "status": "applied"},
                    },
                    "mismatch",
                ),
                (
                    "nested_payload_other",
                    {
                        "status": "applied",
                        "event": {
                            **ev2_payload,
                            "status": "applied",
                            "payload": {"binding_id": "other-binding"},
                        },
                    },
                    "error",
                ),
                (
                    "invalid_null_binding",
                    {"status": "applied", "event": {**ev2_payload, "status": "applied", "binding_id": None}},
                    "error",
                ),
                (
                    "invalid_ws_binding",
                    {"status": "applied", "event": {**ev2_payload, "status": "applied", "binding_id": f" {bid} "}},
                    "error",
                ),
                (
                    "event_contradiction",
                    {
                        "status": "applied",
                        "event": {
                            **ev2_payload,
                            "status": "applied",
                            "binding_id": bid,
                            "runtime_binding_id": "other-binding",
                        },
                    },
                    "error",
                ),
            ]
            ev2_rec = temp_state["pending"][1]
            state_fn = pfr._binding_state_filename(bid)
            for label, result_obj, expected_outcome in wrong_cases:
                outcome, _info, _src = pfr._verify_applied_event_result(
                    ev2_rec,
                    result_obj,
                    expected_state_filename=state_fn,
                    expected_binding_id=bid,
                )
                self.assertEqual(outcome, expected_outcome, label)

            # End-to-end apply blocks on other-binding proof and preserves both files.
            r_bad = meta / "r5-f1-bad.receipt.json"
            res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_bad,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {"status": "applied", "event": wrong_payload},
            )
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", res_bad["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(r_bad.exists())

            # Matching binding_id and runtime_binding_id in both outer and event succeeds.
            r_ok = meta / "r5-f1-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {
                    "status": "applied",
                    "binding_id": bid,
                    "runtime_binding_id": bid,
                    "event": {**ev2_payload, "status": "applied"},
                },
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), orig_target)

    def test_pr9532_r5_finding3_preserves_admitted_batches_without_pending_merge(self) -> None:
        from unittest.mock import patch

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r5-f3"
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9

            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            ob_target = LifecycleTelemetryOutbox(target)
            ob_target.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            orig_target = target.read_bytes()
            target_state = json.loads(orig_target.decode("utf-8"))

            temp.write_bytes(orig_target)
            ev2 = self._make_event_record(note="batch-fill", prior=target_state["pending"][0])
            batch_item = {"payload": ev2[0], "journey_id": ev2[1], "checkpoint": ev2[2]}
            LifecycleTelemetryOutbox(temp).admit_many([batch_item], batch_id="fill-123")
            orig_temp = temp.read_bytes()
            os.utime(temp, ns=(old_ns, old_ns))

            applied_checker = lambda rec: {  # noqa: E731
                "status": "applied",
                "event": {**rec["payload"], "status": "applied"},
            }

            # Validation failure prevents losing admitted_batches and preserves temp & target.
            r_fail = meta / "r5-f3-fail.receipt.json"
            orig_validate = LifecycleTelemetryOutbox._validate_state
            validate_calls = {"n": 0}

            def _fail_on_merged(state: Any) -> None:
                validate_calls["n"] += 1
                if validate_calls["n"] == 3:
                    raise ValueError("bad merged state")
                orig_validate(state)

            with patch.object(LifecycleTelemetryOutbox, "_validate_state", side_effect=_fail_on_merged):
                res_fail = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_fail,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    applied_event_checker=applied_checker,
                )
            self.assertEqual(res_fail["status"], "blocked")
            self.assertIn("merged_state_validation_failed", res_fail["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertFalse(r_fail.exists())

            # Plan upgrades to merge_and_unlink with merged_count=0 and merged_admitted_batches=["fill-123"].
            plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertTrue(plan["eligible_for_apply"])
            self.assertEqual(plan["action"], "merge_and_unlink")
            self.assertEqual(plan["event_summary"]["merged_count"], 0)
            self.assertEqual(plan["event_summary"]["merged_admitted_batches"], ["fill-123"])

            # Apply persists admitted_batches onto target, unlinks temp, and keeps replay idempotent.
            r_ok = meta / "r5-f3-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "merge_and_unlink")
            self.assertFalse(temp.exists())
            updated_target = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(updated_target.get("admitted_batches"), ["fill-123"])
            self.assertEqual(len(updated_target["pending"]), 1)

            # Replaying the same admit_many on target is a no-op (pending stays 1).
            replayed_ob = LifecycleTelemetryOutbox(target)
            replayed_ob.admit_many([batch_item], batch_id="fill-123")
            self.assertEqual(len(replayed_ob.pending()), 1)

            # Idempotent rerun reports already_reconciled.
            res_rerun = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertEqual(res_rerun["status"], "already_reconciled")

            # Crash-recovery resume rejects a tampered target missing fill-123.
            target.write_bytes(orig_target)
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            r_res = meta / "resume" / "r5-f3-resume.receipt.json"
            r_res.parent.mkdir(parents=True, exist_ok=True)
            tampered_rec = json.loads(r_ok.read_text(encoding="utf-8"))
            tampered_rec["unlink_status"] = "pending_unlink"
            tampered_rec["unlinked_at"] = None
            r_res.write_text(json.dumps(tampered_rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            res_resume_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_res,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertEqual(res_resume_bad["status"], "blocked")
            self.assertIn("resume_target_mismatch", res_resume_bad["blocking_reasons"])
            self.assertTrue(temp.exists())

            # With updated_target intact, resume finishes unlink cleanly.
            target.write_text(json.dumps(updated_target, sort_keys=True, allow_nan=False), encoding="utf-8")
            res_resume_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_res,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertEqual(res_resume_ok["status"], "reconciled")
            self.assertFalse(temp.exists())

    def test_pr9532_r6_finding1_immutable_event_content_verification(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r6-f1"
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9

            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            ob = LifecycleTelemetryOutbox(target)
            ob.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            target_state = json.loads(target.read_text(encoding="utf-8"))
            ev2_payload, ev2_jid, ev2_cp = self._make_event_record(note="ev2", prior=target_state["pending"][0])
            ev2_payload["event_type"] = "paper_fill_simulated"
            ev2_payload["metrics"] = {"qty": 10}
            ev2_payload["metadata"] = {"symbol": "AAPL"}
            temp_state = deepcopy(target_state)
            temp_state["pending"].append(
                {
                    "admission_no": temp_state["next_admission_no"],
                    "journey_id": ev2_jid,
                    "event_id": ev2_payload["event_id"],
                    "sequence_no": ev2_cp["sequence_no"],
                    "payload": ev2_payload,
                }
            )
            temp_state["next_admission_no"] += 1
            temp_state["chains"][ev2_jid] = ev2_cp
            orig_target = target.read_bytes()
            orig_temp = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            ev2_rec = temp_state["pending"][1]
            mismatch_cases = [
                ("event_type", {"status": "applied", "event": {**deepcopy(ev2_payload), "event_type": "order_rejection"}}),
                ("causal_parent_mismatch", {"status": "applied", "event": {**deepcopy(ev2_payload), "causal_parent_id": str(uuid.uuid4())}}),
                ("causal_parent_none", {"status": "applied", "event": {**deepcopy(ev2_payload), "causal_parent_id": None, "applied": True}}),
                ("metrics_value", {"status": "applied", "event": {**deepcopy(ev2_payload), "metrics": {"qty": 20}}}),
                ("metrics_int_vs_float", {"status": "applied", "event": {**deepcopy(ev2_payload), "metrics": {"qty": 10.0}}}),
                ("metadata_value", {"status": "applied", "event": {**deepcopy(ev2_payload), "metadata": {"symbol": "MSFT"}}}),
                ("metadata_extra_key", {"status": "applied", "event": {**deepcopy(ev2_payload), "metadata": {"symbol": "AAPL", "extra": 1}}}),
                ("extra_top_key", {"status": "applied", "event": {**deepcopy(ev2_payload), "unexpected": "x"}}),
                ("outer_event_type_mismatch", {"status": "applied", "event_type": "order_rejection", "event": deepcopy(ev2_payload)}),
                ("http_omitted_field_no_sha", {"status": "applied", "source": "telemetry_http", "event": {k: v for k, v in deepcopy(ev2_payload).items() if k != "event_type"}}),
                ("invalid_ingested_seq", {"status": "applied", "source": "telemetry_http", "event": {**deepcopy(ev2_payload), "ingested_seq": -1}}),
                ("bool_ingested_seq", {"status": "applied", "source": "telemetry_http", "event": {**deepcopy(ev2_payload), "ingested_seq": True}}),
            ]
            for label, result_obj in mismatch_cases:
                outcome, _info, _src = pfr._verify_applied_event_result(ev2_rec, result_obj)
                self.assertEqual(outcome, "mismatch", label)
            # Without an explicit positive assertion on the inner event, causal_parent_id=None fails closed as "error".
            cp_none_err, _cp_none_info, _cp_none_src = pfr._verify_applied_event_result(
                ev2_rec,
                {"status": "applied", "event": {**deepcopy(ev2_payload), "causal_parent_id": None}},
            )
            self.assertEqual(cp_none_err, "error")

            # End-to-end apply blocks on event_type mismatch and preserves both files.
            r_bad = meta / "r6-f1-bad.receipt.json"
            bad_ev = {**deepcopy(ev2_payload), "event_type": "order_rejection"}
            res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_bad,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {"status": "applied", "source": "telemetry_http", "event": bad_ev},
            )
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", res_bad["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(r_bad.exists())

            # Positive controls: exact match without and with ingested_seq succeed.
            for label, extra in (("exact", {}), ("with_ingested_seq", {"ingested_seq": 42})):
                outcome, _info, _src = pfr._verify_applied_event_result(
                    ev2_rec,
                    {"status": "applied", "source": "telemetry_http", "event": {**deepcopy(ev2_payload), **extra}},
                )
                self.assertEqual(outcome, "already_applied_in_telemetry", label)

            r_ok = meta / "r6-f1-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {"status": "applied", "source": "telemetry_http", "event": {**deepcopy(ev2_payload), "ingested_seq": 42}},
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), orig_target)

    def test_pr9532_r6_finding4_snapshot_count_contradictions(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r6-f4"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        good_desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "active_count": 0, "excluded_count": 1}
        good_fleet = {"workers": [], "worker_count": 0, "running_count": 0}

        # Direct classification checks.
        ok = pfr.classify_outbox_binding_protection(target_name, desired_state=good_desired, fleet_state=good_fleet)
        self.assertTrue(ok["eligible"])

        bad_fleet_cases = [
            ("workers_empty_both_1", {"workers": [], "worker_count": 1, "running_count": 1}),
            ("workers_empty_worker_count_1", {"workers": [], "worker_count": 1}),
            ("workers_empty_running_count_1", {"workers": [], "running_count": 1}),
            ("stopped_worker_running_count_1", {"workers": [{"binding_id": "other", "status": "stopped"}], "worker_count": 1, "running_count": 1}),
            ("running_worker_running_count_0", {"workers": [{"binding_id": "other", "status": "running"}], "worker_count": 1, "running_count": 0}),
            ("bool_worker_count", {"workers": [], "worker_count": False, "running_count": 0}),
            ("float_running_count", {"workers": [], "worker_count": 0, "running_count": 0.0}),
        ]
        for label, bad_fleet in bad_fleet_cases:
            res = pfr.classify_outbox_binding_protection(target_name, desired_state=good_desired, fleet_state=bad_fleet)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "malformed_fleet_state", label)

        bad_desired_cases = [
            ("active_count_1", {**good_desired, "active_count": 1}),
            ("binding_count_1", {**good_desired, "binding_count": 1}),
            ("bindings_count_1", {**good_desired, "bindings_count": 1}),
            ("excluded_count_2", {**good_desired, "excluded_count": 2}),
            ("bool_active_count", {**good_desired, "active_count": False}),
            ("str_excluded_count", {**good_desired, "excluded_count": "1"}),
        ]
        for label, bad_desired in bad_desired_cases:
            res = pfr.classify_outbox_binding_protection(target_name, desired_state=bad_desired, fleet_state=good_fleet)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "malformed_desired_state", label)

        # Apply & refresh checks (initial, under-guard, pre-replace, pre-unlink, and resume).
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            ob = LifecycleTelemetryOutbox(target)
            ob.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            target_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=target_state["pending"][0])
            temp_state = deepcopy(target_state)
            temp_state["pending"].append(
                {
                    "admission_no": temp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            temp_state["next_admission_no"] += 1
            temp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            # Initial contradictory fleet snapshot blocks without writing receipt.
            r_init = meta / "r6-f4-init.receipt.json"
            res_init = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_init,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=good_desired,
                fleet_state={"workers": [], "worker_count": 1, "running_count": 1},
            )
            self.assertEqual(res_init["status"], "blocked")
            self.assertIn("malformed_fleet_state", res_init["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertFalse(r_init.exists())

            # Refresh-time contradiction on calls 1 (under-guard), 2 (pre-replace), 3 (pre-unlink).
            for fail_call in (1, 2, 3):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r6-f4-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": good_desired, "fleet_state": {"workers": [], "worker_count": 1, "running_count": 1}}
                    return {"desired_state": good_desired, "fleet_state": good_fleet}

                res_ref = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=good_desired,
                    fleet_state=good_fleet,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res_ref["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn("malformed_fleet_state", res_ref["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res_ref.get("unlink_status"), "pending_unlink")
                    # Resume refresh contradiction also blocks and keeps pending_unlink.
                    res_res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=good_fleet,
                        protection_state_provider=lambda: {
                            "desired_state": {**good_desired, "excluded_count": 9},
                            "fleet_state": good_fleet,
                        },
                    )
                    self.assertEqual(res_res_bad["status"], "blocked")
                    self.assertIn("malformed_desired_state", res_res_bad["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    self.assertEqual(res_res_bad.get("unlink_status"), "pending_unlink")

                    # Resume with consistent counts succeeds.
                    res_res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=good_fleet,
                        protection_state_provider=lambda: {"desired_state": good_desired, "fleet_state": good_fleet},
                    )
                    self.assertEqual(res_res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())

    def test_pr9532_r7_finding2_payload_keys_overlapping_proof_metadata(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        ev1 = self._make_event_record(note="base")
        ev1_payload = {
            **deepcopy(ev1[0]),
            "source": "paper-original",
            "status": "filled",
            "verified": False,
            "proof_ref": "orig-ref",
            "payload_sha256": "payload-native-sha",
        }
        rec = {
            "admission_no": 1,
            "journey_id": ev1[1],
            "event_id": ev1_payload["event_id"],
            "sequence_no": ev1[2]["sequence_no"],
            "payload": ev1_payload,
        }

        # Mutated or omitted payload keys that share names with proof metadata MUST fail closed.
        for label, bad_event in (
            ("source_mutated", {**deepcopy(ev1_payload), "source": "other"}),
            ("source_omitted", {k: v for k, v in ev1_payload.items() if k != "source"}),
            ("status_mutated", {**deepcopy(ev1_payload), "status": "other"}),
            ("status_omitted", {k: v for k, v in ev1_payload.items() if k != "status"}),
            ("verified_mutated", {**deepcopy(ev1_payload), "verified": True}),
            ("proof_ref_mutated", {**deepcopy(ev1_payload), "proof_ref": "other-ref"}),
            ("payload_sha256_mutated", {**deepcopy(ev1_payload), "payload_sha256": "other-sha"}),
        ):
            outcome, _msg, _src = pfr._verify_applied_event_result(
                rec,
                {"status": "applied", "source": "telemetry_http", "event": bad_event},
            )
            self.assertEqual(outcome, "mismatch", label)

        # File proof with mutated overlapping source MUST also mismatch.
        file_outcome, _fmsg, _fsrc = pfr._verify_applied_event_result(
            rec,
            {
                "status": "applied",
                "source": "applied_events_file",
                "event": {**deepcopy(ev1_payload), "source": "other"},
            },
        )
        self.assertEqual(file_outcome, "mismatch")

        # Exact matching payload (even with verified=False and status="filled") succeeds.
        ok_outcome, _ok_msg, ok_src = pfr._verify_applied_event_result(
            rec,
            {"status": "applied", "source": "telemetry_http", "event": deepcopy(ev1_payload)},
        )
        self.assertEqual(ok_outcome, "already_applied_in_telemetry")
        self.assertEqual(ok_src, "telemetry_http")

        # End-to-end apply rejects mutated source and succeeds on exact match.
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r7-f2"
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            base_ev = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=base_ev[0], journey_id=base_ev[1], checkpoint=base_ev[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            ev2_payload = {**deepcopy(ev2[0]), "source": "paper-original"}
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2_payload,
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            r_bad = meta / "r7-f2-bad.receipt.json"
            res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_bad,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _r: {
                    "status": "applied",
                    "source": "telemetry_http",
                    "event": {**deepcopy(ev2_payload), "source": "other"},
                },
            )
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", res_bad["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertFalse(r_bad.exists())

            r_ok = meta / "r7-f2-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _r: {
                    "status": "applied",
                    "source": "telemetry_http",
                    "event": deepcopy(ev2_payload),
                },
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), orig_target)

    def test_pr9532_r7_finding3_strict_tenant_matching(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        ev1 = self._make_event_record(note="base")
        payload = deepcopy(ev1[0])
        tid, err = pfr.extract_strict_event_tenant_id(payload)
        self.assertEqual((tid, err), ("default", None))
        self.assertEqual(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "tenant_id": "default"}), ("default", None))
        self.assertEqual(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "metadata": {"tenant_id": "default"}}), ("default", None))
        self.assertIsNotNone(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "tenant_id": "another"})[1])
        self.assertIsNotNone(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "metadata": {"tenant_id": "another"}})[1])
        self.assertIsNotNone(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "tenant_id": " default "})[1])
        self.assertIsNotNone(pfr.extract_strict_event_tenant_id({"event_id": "x"})[1])

        rec = {
            "admission_no": 1,
            "journey_id": ev1[1],
            "event_id": payload["event_id"],
            "sequence_no": ev1[2]["sequence_no"],
            "payload": payload,
        }
        self.assertEqual(pfr._verify_applied_event_result(rec, {"status": "not_found", "lookup_tenant_id": "another"})[0], "error")
        self.assertEqual(pfr._verify_applied_event_result(rec, {"status": "not_found", "tenant_id": "another"})[0], "error")
        self.assertEqual(pfr._verify_applied_event_result(rec, {"status": "not_found", "lookup_tenant_id": "default"})[0], "not_found")
        self.assertEqual(
            pfr._verify_applied_event_result(
                rec,
                {"status": "applied", "lookup_tenant_id": "another", "event": deepcopy(payload)},
            )[0],
            "mismatch",
        )
        other_env = {**deepcopy(payload["correlation_envelope"]), "tenant_id": "another"}
        self.assertEqual(
            pfr._verify_applied_event_result(
                rec,
                {"status": "applied", "event": {**deepcopy(payload), "correlation_envelope": other_env}},
            )[0],
            "mismatch",
        )

        with tempfile.TemporaryDirectory() as sd:
            root = Path(sd)
            bid = "rb-pr9532-r7-f3"
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            temp.write_bytes(target.read_bytes())
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            bad_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                expected_tenant_id="another",
            )
            self.assertFalse(bad_plan["eligible_for_apply"])
            self.assertIn("event_tenant_mismatch", bad_plan["blocking_reasons"])

            blank_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                expected_tenant_id="   ",
            )
            self.assertFalse(blank_plan["eligible_for_apply"])
            self.assertIn("invalid_tenant_id", blank_plan["blocking_reasons"])

            ok_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                expected_tenant_id="default",
            )
            self.assertTrue(ok_plan["eligible_for_apply"])

    def test_pr9532_r7_finding4_contradictory_retirement_proof_and_non_paper_scope(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        bid = "rb-pr9532-r7-f4"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        retired_desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "fleet_stages": ["paper"]}
        empty_desired = {"bindings": [], "excluded": []}
        good_fleet = {"workers": []}
        retired_proof = {"binding_id": bid, "status": "retired", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"}
        paused_proof = {"binding_id": bid, "status": "paused", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"}
        active_proof = {"binding_id": bid, "status": "active", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"}

        # Contradictory same-binding retirement_proof blocks even when desired_state says retired.
        for label, bad_rp in (
            ("paused", paused_proof),
            ("active", active_proof),
            ("non_mapping", "retired"),
            ("missing_source", {"binding_id": bid, "status": "retired", "verified_at": "2026-12-30T06:22:37Z"}),
            ("tenant_conflict", {**retired_proof, "tenant_id": "another"}),
        ):
            des = {
                "bindings": [],
                "excluded": [{"binding_id": bid, "status": "retired", "tenant_id": "default"}],
            }
            res = pfr.classify_outbox_binding_protection(target_name, desired_state=des, fleet_state=good_fleet, retirement_proof=bad_rp)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "contradictory_retirement_proof", label)

        # Reverse case still blocks.
        rev = pfr.classify_outbox_binding_protection(
            target_name,
            desired_state={"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]},
            fleet_state=good_fleet,
            retirement_proof=retired_proof,
        )
        self.assertFalse(rev["eligible"])
        self.assertEqual(rev["status"], "protected_paused_binding")

        # Explicit non-paper fleet_stages / deployment_mode / stage / environment refused.
        for label, bad_des in (
            ("canary_stage", {**empty_desired, "fleet_stages": ["canary"]}),
            ("mixed_stages", {**empty_desired, "fleet_stages": ["paper", "canary"]}),
            ("empty_stages", {**empty_desired, "fleet_stages": []}),
            ("canary_mode", {**retired_desired, "deployment_mode": "canary"}),
        ):
            res = pfr.classify_outbox_binding_protection(target_name, desired_state=bad_des, fleet_state=good_fleet, retirement_proof=retired_proof)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "non_paper_scope", label)

        # Positive control with fleet_stages=["paper"] and matching retired proof succeeds.
        ok = pfr.classify_outbox_binding_protection(target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=retired_proof)
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        # Canary correlation envelope rejected + refresh/resume contradictions rejected.
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"

            canary_env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "canary"},
                producer="paper_runtime",
                now="2026-10-15T00:00:00Z",
            )
            canary_payload = {
                "event_id": canary_env["event_id"],
                "aggregate_type": "trade_journey",
                "aggregate_id": canary_env["journey_id"],
                "sequence_no": 1,
                "causal_parent_id": canary_env["causation_event_id"],
                "correlation_envelope": canary_env,
            }
            canary_cp = {"sequence_no": 1, "event_id": canary_env["event_id"], "correlation_envelope": canary_env}
            LifecycleTelemetryOutbox(target).admit(payload=canary_payload, journey_id=canary_env["journey_id"], checkpoint=canary_cp)
            temp.write_bytes(target.read_bytes())
            os.utime(temp, ns=(old_ns, old_ns))
            canary_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=good_fleet,
            )
            self.assertFalse(canary_plan["eligible_for_apply"])
            self.assertIn("non_paper_scope", canary_plan["blocking_reasons"])

            # Rebuild clean paper outbox for refresh & resume checks.
            target.unlink()
            temp.unlink()
            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            for fail_call, flip_payload, expected_reason in (
                (1, {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": paused_proof}, "contradictory_retirement_proof"),
                (2, {"desired_state": {**retired_desired, "fleet_stages": ["canary"]}, "fleet_state": good_fleet, "retirement_proof": retired_proof}, "non_paper_scope"),
                (3, {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": paused_proof}, "contradictory_retirement_proof"),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r7-f4-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls, _fp: Dict[str, Any] = flip_payload):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return _fp
                    return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": retired_proof}

                res_ref = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    retirement_proof=retired_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res_ref["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn(expected_reason, res_ref["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res_ref.get("unlink_status"), "pending_unlink")
                    # Resume with contradictory paused proof blocks.
                    res_res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=good_fleet,
                        retirement_proof=paused_proof,
                    )
                    self.assertEqual(res_res_bad["status"], "blocked")
                    self.assertIn("contradictory_retirement_proof", res_res_bad["blocking_reasons"])
                    self.assertTrue(temp.exists())

                    # Resume with consistent retired proof succeeds.
                    res_res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=good_fleet,
                        retirement_proof=retired_proof,
                    )
                    self.assertEqual(res_res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())

    def test_pr9532_r7_finding5_non_finite_float_overflow_rejected(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        for raw_num in (b"1e999", b"-1e999", b"1e309", b"1E400"):
            with self.assertRaises(ValueError):
                pfr._strict_json_loads(b'{"price":' + raw_num + b"}")
        self.assertEqual(pfr._strict_json_loads(b'{"price":123.45}'), {"price": 123.45})
        self.assertFalse(pfr._json_exact_equal(float("inf"), float("inf")))
        self.assertFalse(pfr._json_exact_equal(float("-inf"), float("-inf")))
        self.assertTrue(pfr._json_exact_equal(123.45, 123.45))

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r7-f5"
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            base_state_holder = root / "holder.json"
            LifecycleTelemetryOutbox(base_state_holder).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            base_state = json.loads(base_state_holder.read_text(encoding="utf-8"))
            base_state["pending"][0]["payload"]["metrics"] = {"price": "__PRICE_SENTINEL__"}
            template = json.dumps(base_state, sort_keys=True, allow_nan=False)
            raw_target = template.replace('"__PRICE_SENTINEL__"', "1e999").encode("utf-8")
            raw_temp = template.replace('"__PRICE_SENTINEL__"', "2e999").encode("utf-8")
            target.write_bytes(raw_target)
            temp.write_bytes(raw_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            r_bad = meta / "r7-f5-bad.receipt.json"
            plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertFalse(plan["eligible_for_apply"])
            self.assertIn("temp_invalid_json", plan["blocking_reasons"])

            res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_bad,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("temp_invalid_json", res_bad["blocking_reasons"])
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertFalse(r_bad.exists())

            # Non-finite min_age_seconds fails closed.
            inf_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                min_age_seconds=float("inf"),
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertFalse(inf_plan["eligible_for_apply"])
            self.assertIn("invalid_min_age_seconds", inf_plan["blocking_reasons"])

            # Positive control: finite metrics.price=123.45 reconciles and outbox snapshot stays ok.
            finite_raw = template.replace('"__PRICE_SENTINEL__"', "123.45").encode("utf-8")
            target.write_bytes(finite_raw)
            temp.write_bytes(finite_raw)
            os.utime(temp, ns=(old_ns, old_ns))
            r_ok = meta / "r7-f5-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "unlink_only_identical")
            self.assertFalse(temp.exists())
            snap = LifecycleTelemetryOutbox(target).snapshot()
            self.assertEqual(snap["status"], "ok")

    def test_pr9532_r8_finding1_identity_only_proof_rejected(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        ev1 = self._make_event_record(note="base")
        payload = deepcopy(ev1[0])
        temp_rec = {
            "admission_no": 1,
            "journey_id": ev1[1],
            "event_id": payload["event_id"],
            "sequence_no": ev1[2]["sequence_no"],
            "payload": payload,
        }
        truncated_4 = {
            "event_id": payload["event_id"],
            "aggregate_id": payload["aggregate_id"],
            "sequence_no": payload["sequence_no"],
            "correlation_envelope": deepcopy(payload["correlation_envelope"]),
        }
        truncated_6_missing_note = {
            **deepcopy(truncated_4),
            "aggregate_type": payload["aggregate_type"],
            "causal_parent_id": payload["causal_parent_id"],
        }

        self.assertFalse(pfr.validate_positive_applied_event_proof(truncated_4)[0])
        self.assertEqual(
            pfr._verify_applied_event_result(
                temp_rec,
                {"status": "applied", "source": "applied_events_file", "event": truncated_4},
            )[0],
            "error",
        )
        self.assertTrue(pfr.validate_positive_applied_event_proof(truncated_6_missing_note)[0])
        self.assertEqual(
            pfr._verify_applied_event_result(
                temp_rec,
                {"status": "applied", "source": "applied_events_file", "event": truncated_6_missing_note},
            )[0],
            "mismatch",
        )

        # Positive controls: explicit positive flag OR validated complete persisted event.
        self.assertTrue(pfr.validate_positive_applied_event_proof({"event_id": payload["event_id"], "applied": True})[0])
        self.assertEqual(
            pfr._verify_applied_event_result(
                temp_rec,
                {
                    "status": "applied",
                    "source": "applied_events_file",
                    "event": {"event_id": payload["event_id"], "applied": True},
                },
            )[0],
            "already_applied_by_proof",
        )
        self.assertTrue(pfr.validate_positive_applied_event_proof(deepcopy(payload))[0])
        self.assertEqual(
            pfr._verify_applied_event_result(
                temp_rec,
                {
                    "status": "applied",
                    "source": "applied_events_file",
                    "event": deepcopy(payload),
                },
            )[0],
            "already_applied_by_proof",
        )

    def test_pr9532_r8_finding2_protection_health_initial_refresh_and_resume(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r8-f2"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        empty_desired = {"bindings": [], "excluded": []}
        retired_desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
        good_fleet = {
            "reconciler": "paper_fleet_reconciler",
            "cycle_count": 1,
            "is_leader": True,
            "last_error": None,
            "worker_count": 0,
            "running_count": 0,
            "workers": [],
        }
        good_proof = {
            "binding_id": bid,
            "status": "retired",
            "source": "runtime-manager",
            "verified_at": "2026-12-30T11:00:00Z",
            "verified": True,
        }
        bad_proof = {
            **good_proof,
            "verified": False,
            "failed": True,
            "error": "lookup_failed",
        }

        for label, bad_rp in (
            ("combined", bad_proof),
            ("verified_false", {**good_proof, "verified": False}),
            ("failed_true", {**good_proof, "failed": True}),
            ("error_str", {**good_proof, "error": "lookup_failed"}),
            ("partial_true", {**good_proof, "partial": True}),
            ("incomplete_true", {**good_proof, "incomplete": True}),
            ("paused_true", {**good_proof, "paused": True}),
            ("retired_false", {**good_proof, "retired": False}),
        ):
            r_empty = pfr.classify_outbox_binding_protection(
                target_name, desired_state=empty_desired, fleet_state=good_fleet, retirement_proof=bad_rp
            )
            self.assertFalse(r_empty["eligible"], label)
            self.assertEqual(r_empty["status"], "unverified_binding_status", label)

            r_ret = pfr.classify_outbox_binding_protection(
                target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=bad_rp
            )
            self.assertFalse(r_ret["eligible"], label)
            self.assertEqual(r_ret["status"], "contradictory_retirement_proof", label)

        for label, bad_des in (
            ("failed", {**retired_desired, "failed": True}),
            ("partial", {**retired_desired, "partial": True}),
            ("truncated", {**retired_desired, "truncated": True}),
            ("error", {**retired_desired, "error": "boom"}),
            ("status_failed", {**retired_desired, "status": "failed"}),
            ("next_cursor", {**retired_desired, "next_cursor": "p2"}),
            ("include_excluded_false", {**retired_desired, "include_excluded": False}),
            ("entry_verified_false", {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "verified": False}]}),
        ):
            r = pfr.classify_outbox_binding_protection(target_name, desired_state=bad_des, fleet_state=good_fleet)
            self.assertFalse(r["eligible"], label)
            self.assertEqual(r["status"], "malformed_desired_state", label)

        for label, bad_flt in (
            ("failed", {**good_fleet, "failed": True}),
            ("partial", {**good_fleet, "partial": True}),
            ("last_error", {**good_fleet, "last_error": "poll_failed"}),
            ("cycle_zero", {**good_fleet, "cycle_count": 0}),
            ("not_leader", {**good_fleet, "is_leader": False}),
            ("status_degraded", {**good_fleet, "status": "degraded"}),
        ):
            r = pfr.classify_outbox_binding_protection(target_name, desired_state=retired_desired, fleet_state=bad_flt)
            self.assertFalse(r["eligible"], label)
            self.assertEqual(r["status"], "malformed_fleet_state", label)

        ok = pfr.classify_outbox_binding_protection(
            target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=good_proof
        )
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        # Refresh & resume checks.
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            for fail_call in (1, 2, 3):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r8-f2-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": empty_desired, "fleet_state": good_fleet, "retirement_proof": bad_proof}
                    return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    retirement_proof=good_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn("unverified_binding_status", res["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    # Resume with failed/partial fleet_state blocks.
                    res_rb = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state={**good_fleet, "partial": True},
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_rb["status"], "blocked")
                    self.assertIn("malformed_fleet_state", res_rb["blocking_reasons"])
                    self.assertTrue(temp.exists())

    def test_pr9532_r8_finding3_tenant_binding_across_outboxes_refreshes_and_resume(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import propagate_envelope

        bid = "rb-pr9532-r8-f3"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        good_fleet = {"workers": []}

        def _des(tenant: str) -> Dict[str, Any]:
            return {
                "bindings": [],
                "excluded": [{"binding_id": bid, "status": "retired", "metadata": {"tenant_id": tenant}}],
            }

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"

            # Single-journey mixed tenant (ev1 default, ev2+checkpoint other-x) blocked without expected_tenant_id.
            ev1 = self._make_event_record(note="base-default")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            other_env = propagate_envelope(
                ev1[0]["correlation_envelope"],
                producer="paper_runtime",
                event_id=str(uuid.uuid4()),
                event_time="2026-10-15T00:01:00Z",
            )
            other_env["tenant_id"] = "other-x"
            mixed_state = deepcopy(t_state)
            mixed_state["pending"].append(
                {
                    "admission_no": mixed_state["next_admission_no"],
                    "journey_id": ev1[1],
                    "event_id": other_env["event_id"],
                    "sequence_no": 2,
                    "payload": {
                        "event_id": other_env["event_id"],
                        "aggregate_type": "trade_journey",
                        "aggregate_id": ev1[1],
                        "sequence_no": 2,
                        "causal_parent_id": other_env["causation_event_id"],
                        "correlation_envelope": other_env,
                        "note": "other-x",
                    },
                }
            )
            mixed_state["next_admission_no"] += 1
            mixed_state["chains"][ev1[1]] = {
                "sequence_no": 2,
                "event_id": other_env["event_id"],
                "correlation_envelope": other_env,
            }
            temp.write_bytes(json.dumps(mixed_state, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(temp, ns=(old_ns, old_ns))
            for label, des in (
                ("with_des_tenant", _des("default")),
                ("no_des_tenant", {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}),
            ):
                mixed_plan = pfr.plan_paper_outbox_temp_reconciliation(
                    temp, target, now_ns=now_ns, desired_state=des, fleet_state=good_fleet
                )
                self.assertFalse(mixed_plan["eligible_for_apply"], label)
                self.assertIn("event_tenant_mismatch", mixed_plan["blocking_reasons"], label)

            # Rebuild clean default-only files and test tenant drift at apply calls 1/2/3 and resume calls 1/2.
            ev2 = self._make_event_record(note="ev2-default", prior=t_state["pending"][0])
            clean_temp_state = deepcopy(t_state)
            clean_temp_state["pending"].append(
                {
                    "admission_no": clean_temp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            clean_temp_state["next_admission_no"] += 1
            clean_temp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(clean_temp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            for fail_call in (1, 2, 3):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r8-f3-app-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls):
                    _c["n"] += 1
                    tenant = "other-x" if _c["n"] == _fc else "default"
                    return {"desired_state": _des(tenant), "fleet_state": good_fleet}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=_des("default"),
                    fleet_state=good_fleet,
                    expected_tenant_id="default",
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn("event_tenant_mismatch", res["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["tenant_id"], "default")
                    for res_fail_call in (1, 2):
                        rcalls = {"n": 0}

                        def _rprov(_rfc: int = res_fail_call, _rc: Dict[str, int] = rcalls):
                            _rc["n"] += 1
                            tenant = "other-x" if _rc["n"] == _rfc else "default"
                            return {"desired_state": _des(tenant), "fleet_state": good_fleet}

                        res_rb = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=_des("default"),
                            fleet_state=good_fleet,
                            expected_tenant_id="default",
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rb["status"], "blocked", f"resume fail_call={res_fail_call}")
                        self.assertIn("event_tenant_mismatch", res_rb["blocking_reasons"], f"resume fail_call={res_fail_call}")
                        self.assertTrue(temp.exists(), f"resume fail_call={res_fail_call}")

                    # Positive resume control succeeds and records default.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=_des("default"),
                        fleet_state=good_fleet,
                        expected_tenant_id="default",
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["tenant_id"], "default")

                    # already_reconciled with wrong expected_tenant_id blocks.
                    res_ar_bad = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=_des("default"),
                        fleet_state=good_fleet,
                        expected_tenant_id="other-x",
                    )
                    self.assertEqual(res_ar_bad["status"], "blocked")
                    self.assertIn("event_tenant_mismatch", res_ar_bad["blocking_reasons"])

    def test_pr9532_r8_finding4_lossy_float_conversion_rejected(self) -> None:
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        for raw_num in (
            b"100.000000000000001",
            b"100.000000000000002",
            b"1e-999",
            b"2e-999",
            b"-1e-999",
            b"9007199254740993.0",
            b"1.7976931348623158e308",
        ):
            with self.assertRaises(ValueError, msg=raw_num.decode("ascii")):
                pfr._strict_json_loads(b'{"price":' + raw_num + b"}")

        for ok_raw, expected in (
            (b"100.0", 100.0),
            (b"123.45", 123.45),
            (b"0.1", 0.1),
            (b"1.0000000000000002", 1.0000000000000002),
            (b"0.0", 0.0),
            (b"-0.0", -0.0),
            (b"9007199254740992.0", 9007199254740992.0),
        ):
            parsed = pfr._strict_json_loads(b'{"price":' + ok_raw + b"}")
            self.assertTrue(pfr._json_exact_equal(parsed["price"], expected), ok_raw.decode("ascii"))

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r8-f4"
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            holder = meta / "holder.json"
            LifecycleTelemetryOutbox(holder).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            base_state = json.loads(holder.read_text(encoding="utf-8"))
            base_state["pending"][0]["payload"]["price"] = "__PRICE_SENTINEL__"
            template = json.dumps(base_state, sort_keys=True, allow_nan=False)
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            for label, tgt_num, tmp_num in (
                ("precision_loss", "100.000000000000001", "100.000000000000002"),
                ("underflow", "1e-999", "2e-999"),
            ):
                raw_target = template.replace('"__PRICE_SENTINEL__"', tgt_num).encode("utf-8")
                raw_temp = template.replace('"__PRICE_SENTINEL__"', tmp_num).encode("utf-8")
                target.write_bytes(raw_target)
                temp.write_bytes(raw_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r8-f4-{label}.receipt.json"
                plan = pfr.plan_paper_outbox_temp_reconciliation(
                    temp, target, now_ns=now_ns, desired_state=desired, fleet_state=fleet
                )
                self.assertFalse(plan["eligible_for_apply"], label)
                self.assertIn("temp_invalid_json", plan["blocking_reasons"], label)
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn("temp_invalid_json", res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp.exists(), label)

            ok_raw = template.replace('"__PRICE_SENTINEL__"', "100.25").encode("utf-8")
            target.write_bytes(ok_raw)
            temp.write_bytes(ok_raw)
            os.utime(temp, ns=(old_ns, old_ns))
            rp_ok = meta / "r8-f4-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=rp_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), ok_raw)

    def test_pr9532_r9_contradictory_retirement_and_worker_evidence(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r9-contra"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        empty_desired = {"bindings": [], "excluded": []}
        good_excluded_entry = {
            "binding_id": bid,
            "status": "retired",
            "exclusion_reason": "terminal_status",
            "policy_envelope": {
                "stage": "paper",
                "fleet_eligible": False,
                "exclusion_reason": "terminal_status",
            },
        }
        retired_desired = {"bindings": [], "excluded": [good_excluded_entry]}
        good_stopped_worker = {
            "binding_id": bid,
            "status": "stopped",
            "running": False,
            "stopped": True,
            "state": "stopped",
            "last_error": None,
        }
        good_fleet = {
            "reconciler": "paper_fleet_reconciler",
            "cycle_count": 1,
            "is_leader": True,
            "last_error": None,
            "worker_count": 1,
            "running_count": 0,
            "workers": [good_stopped_worker],
        }
        good_proof = {
            "binding_id": bid,
            "status": "retired",
            "state": "retired",
            "retired": True,
            "paused": False,
            "source": "runtime-manager",
            "verified_at": "2026-12-30T11:30:00Z",
            "verified": True,
        }

        # Contradictory retirement_proof shapes rejected on both empty and retired desired states.
        for label, bad_rp in (
            ("state_paused", {**good_proof, "state": "paused"}),
            ("binding_state_paused", {**good_proof, "binding_state": "paused"}),
            ("lifecycle_state_active", {**good_proof, "lifecycle_state": "active"}),
            ("exclusion_reason_draining", {**good_proof, "exclusion_reason": "draining"}),
            ("draining_true", {**good_proof, "draining": True}),
            ("fleet_eligible_true", {**good_proof, "fleet_eligible": True}),
            ("is_retired_false", {**good_proof, "is_retired": False}),
            (
                "policy_envelope_draining",
                {**good_proof, "policy_envelope": {"stage": "paper", "exclusion_reason": "draining"}},
            ),
            (
                "policy_envelope_eligible",
                {**good_proof, "policy_envelope": {"stage": "paper", "fleet_eligible": True}},
            ),
        ):
            r_empty = pfr.classify_outbox_binding_protection(
                target_name, desired_state=empty_desired, fleet_state=good_fleet, retirement_proof=bad_rp
            )
            self.assertFalse(r_empty["eligible"], label)
            self.assertEqual(r_empty["status"], "unverified_binding_status", label)

            r_ret = pfr.classify_outbox_binding_protection(
                target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=bad_rp
            )
            self.assertFalse(r_ret["eligible"], label)
            self.assertEqual(r_ret["status"], "contradictory_retirement_proof", label)

        # Contradictory desired_state.excluded entries rejected.
        for label, bad_entry in (
            ("exclusion_reason_draining", {**good_excluded_entry, "exclusion_reason": "draining"}),
            ("exclusion_reason_non_active", {**good_excluded_entry, "exclusion_reason": "non_active_status"}),
            ("state_paused", {**good_excluded_entry, "state": "paused"}),
            ("draining_true", {**good_excluded_entry, "draining": True}),
            (
                "policy_envelope_draining",
                {**good_excluded_entry, "policy_envelope": {"stage": "paper", "exclusion_reason": "draining"}},
            ),
            (
                "policy_envelope_eligible",
                {**good_excluded_entry, "policy_envelope": {"stage": "paper", "fleet_eligible": True}},
            ),
        ):
            bad_des = {"bindings": [], "excluded": [bad_entry]}
            r = pfr.classify_outbox_binding_protection(
                target_name, desired_state=bad_des, fleet_state=good_fleet
            )
            self.assertFalse(r["eligible"], label)
            self.assertEqual(r["status"], "malformed_desired_state", label)

        # Contradictory matching stopped worker entries rejected.
        for label, bad_worker in (
            ("running_true", {**good_stopped_worker, "running": True}),
            ("active_true", {**good_stopped_worker, "active": True}),
            ("alive_true", {**good_stopped_worker, "alive": True}),
            ("stopped_false", {**good_stopped_worker, "stopped": False}),
            ("state_running", {**good_stopped_worker, "state": "running"}),
            ("state_paused", {**good_stopped_worker, "state": "paused"}),
            ("failed_true", {**good_stopped_worker, "failed": True}),
            ("last_error", {**good_stopped_worker, "last_error": "stop_failed"}),
        ):
            bad_flt = {**good_fleet, "workers": [bad_worker]}
            r = pfr.classify_outbox_binding_protection(
                target_name, desired_state=retired_desired, fleet_state=bad_flt
            )
            self.assertFalse(r["eligible"], label)
            self.assertEqual(r["status"], "malformed_fleet_state", label)

        # Positive control passes.
        ok = pfr.classify_outbox_binding_protection(
            target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=good_proof
        )
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        # Initial, refresh (calls 1, 2, 3), and pending_unlink resume checks.
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            # Initial failures: zero mutation, no receipt.
            bad_proof_paused = {**good_proof, "state": "paused"}
            bad_des_draining = {"bindings": [], "excluded": [{**good_excluded_entry, "exclusion_reason": "draining"}]}
            bad_flt_running = {**good_fleet, "workers": [{**good_stopped_worker, "running": True}]}
            for label, des, flt, prf, expected_reason in (
                ("init_proof_paused", empty_desired, good_fleet, bad_proof_paused, "unverified_binding_status"),
                ("init_excl_draining", bad_des_draining, good_fleet, None, "malformed_desired_state"),
                ("init_worker_running", retired_desired, bad_flt_running, None, "malformed_fleet_state"),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r9-{label}.receipt.json"
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=des,
                    fleet_state=flt,
                    retirement_proof=prf,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn(expected_reason, res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), orig_target, label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)
                self.assertFalse(rp.exists(), label)

            # Refresh calls 1, 2, 3 inject each contradictory shape.
            refresh_faults = (
                (1, empty_desired, good_fleet, bad_proof_paused, "unverified_binding_status"),
                (2, bad_des_draining, good_fleet, good_proof, "malformed_desired_state"),
                (3, retired_desired, bad_flt_running, good_proof, "malformed_fleet_state"),
            )
            for fail_call, f_des, f_flt, f_prf, expected_reason in refresh_faults:
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r9-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls, _d=f_des, _f=f_flt, _p=f_prf):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": _d, "fleet_state": _f, "retirement_proof": _p}
                    return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    retirement_proof=good_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn(expected_reason, res["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    # Initial resume blocked on contradictory evidence.
                    res_ri = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=bad_des_draining,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ri["status"], "blocked")
                    self.assertIn("malformed_desired_state", res_ri["blocking_reasons"])
                    self.assertTrue(temp.exists())

                    # Resume refresh calls 1 and 2 blocked.
                    for r_call, r_des, r_flt, r_prf, r_reason in (
                        (1, empty_desired, good_fleet, bad_proof_paused, "unverified_binding_status"),
                        (2, retired_desired, bad_flt_running, good_proof, "malformed_fleet_state"),
                    ):
                        rcalls = {"n": 0}

                        def _rprov(_rc: int = r_call, _cnt: Dict[str, int] = rcalls, _d=r_des, _f=r_flt, _p=r_prf):
                            _cnt["n"] += 1
                            if _cnt["n"] == _rc:
                                return {"desired_state": _d, "fleet_state": _f, "retirement_proof": _p}
                            return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                        res_rr = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=retired_desired,
                            fleet_state=good_fleet,
                            retirement_proof=good_proof,
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rr["status"], "blocked", f"resume call={r_call}")
                        self.assertIn(r_reason, res_rr["blocking_reasons"], f"resume call={r_call}")
                        self.assertTrue(temp.exists(), f"resume call={r_call}")

                    # Clean resume succeeds.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())

    def test_pr9532_r10_telemetry_scope_fields_deployment_stage_and_execution_mode(self) -> None:
        from copy import deepcopy

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r10-scope"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        empty_desired = {"bindings": [], "excluded": []}
        good_excluded = {
            "binding_id": bid,
            "status": "retired",
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
            "policy_envelope": {"stage": "paper", "deployment_stage": "paper", "execution_mode": "paper"},
        }
        retired_desired = {
            "bindings": [],
            "excluded": [good_excluded],
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
        }
        good_worker = {
            "binding_id": bid,
            "status": "stopped",
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
        }
        good_fleet = {
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
            "workers": [good_worker],
        }
        good_proof = {
            "binding_id": bid,
            "status": "retired",
            "source": "runtime-manager",
            "verified_at": "2026-12-30T12:00:00Z",
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
        }

        # Positive control with paper deployment_stage & execution_mode everywhere.
        ok = pfr.classify_outbox_binding_protection(
            target_name,
            desired_state=retired_desired,
            fleet_state=good_fleet,
            retirement_proof=good_proof,
        )
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        bad_cases = (
            ("des_root_ds_canary", {**retired_desired, "deployment_stage": "canary"}, good_fleet, good_proof),
            ("des_root_em_live", {**retired_desired, "execution_mode": "live"}, good_fleet, good_proof),
            ("des_meta_em_live", {**retired_desired, "metadata": {"execution_mode": "live"}}, good_fleet, good_proof),
            (
                "excl_root_ds_live",
                {**retired_desired, "excluded": [{**good_excluded, "deployment_stage": "live"}]},
                good_fleet,
                good_proof,
            ),
            (
                "excl_root_em_live",
                {**retired_desired, "excluded": [{**good_excluded, "execution_mode": "live"}]},
                good_fleet,
                good_proof,
            ),
            (
                "excl_meta_ds_canary",
                {**retired_desired, "excluded": [{**good_excluded, "metadata": {"deployment_stage": "canary"}}]},
                good_fleet,
                good_proof,
            ),
            (
                "excl_pe_em_live",
                {**retired_desired, "excluded": [{**good_excluded, "policy_envelope": {"stage": "paper", "execution_mode": "live"}}]},
                good_fleet,
                good_proof,
            ),
            ("flt_root_ds_canary", retired_desired, {**good_fleet, "deployment_stage": "canary"}, good_proof),
            ("flt_meta_em_live", retired_desired, {**good_fleet, "metadata": {"execution_mode": "live"}}, good_proof),
            (
                "worker_root_em_live",
                retired_desired,
                {**good_fleet, "workers": [{**good_worker, "execution_mode": "live"}]},
                good_proof,
            ),
            (
                "worker_meta_ds_canary",
                retired_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"deployment_stage": "canary"}}]},
                good_proof,
            ),
            ("proof_empty_ds_canary", empty_desired, good_fleet, {**good_proof, "deployment_stage": "canary"}),
            ("proof_empty_meta_em_live", empty_desired, good_fleet, {**good_proof, "metadata": {"execution_mode": "live"}}),
            ("proof_ret_em_live", retired_desired, good_fleet, {**good_proof, "execution_mode": "live"}),
            ("proof_ret_meta_ds_canary", retired_desired, good_fleet, {**good_proof, "metadata": {"deployment_stage": "canary"}}),
        )
        for label, des, flt, prf in bad_cases:
            res = pfr.classify_outbox_binding_protection(
                target_name,
                desired_state=des,
                fleet_state=flt,
                retirement_proof=prf,
            )
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "non_paper_scope", label)

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"

            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            clean_tmp_state = deepcopy(t_state)
            clean_tmp_state["pending"].append(
                {
                    "admission_no": clean_tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            clean_tmp_state["next_admission_no"] += 1
            clean_tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(clean_tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            # Temp-only payload with non-paper telemetry fields (retaining paper envelope) rejected.
            for label, patch in (
                ("ds_live", {"deployment_stage": "live"}),
                ("em_live", {"execution_mode": "live"}),
                ("both_live", {"deployment_stage": "live", "execution_mode": "live"}),
                ("meta_canary", {"metadata": {"deployment_stage": "canary", "execution_mode": "canary"}}),
            ):
                bad_tmp_state = deepcopy(clean_tmp_state)
                bad_tmp_state["pending"][1]["payload"].update(patch)
                bad_raw = json.dumps(bad_tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")
                target.write_bytes(orig_target)
                temp.write_bytes(bad_raw)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r10-payload-{label}.receipt.json"
                plan = pfr.plan_paper_outbox_temp_reconciliation(
                    temp, target, now_ns=now_ns, desired_state=retired_desired, fleet_state=good_fleet
                )
                self.assertFalse(plan["eligible_for_apply"], label)
                self.assertIn("non_paper_scope", plan["blocking_reasons"], label)
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn("non_paper_scope", res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), orig_target, label)
                self.assertEqual(temp.read_bytes(), bad_raw, label)
                self.assertFalse(rp.exists(), label)

            # Applied-event checker returning non-paper scope on outer/event/metadata or not_found blocked.
            target.write_bytes(orig_target)
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            ev2_id = ev2[0]["event_id"]
            for label, checker_result, expected_reason in (
                (
                    "outer_em_live",
                    {"status": "applied", "source": "applied_events_file", "execution_mode": "live", "event": {"event_id": ev2_id, "applied": True}},
                    "telemetry_event_identity_mismatch",
                ),
                (
                    "event_ds_canary",
                    {"status": "applied", "source": "applied_events_file", "event": {"event_id": ev2_id, "applied": True, "deployment_stage": "canary"}},
                    "telemetry_verification_error",
                ),
                (
                    "event_meta_em_live",
                    {"status": "applied", "source": "applied_events_file", "event": {"event_id": ev2_id, "applied": True, "metadata": {"execution_mode": "live"}}},
                    "telemetry_verification_error",
                ),
                (
                    "not_found_ds_live",
                    {"status": "not_found", "deployment_stage": "live"},
                    "telemetry_verification_error",
                ),
            ):
                rp = meta / f"r10-chk-{label}.receipt.json"
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    applied_event_checker=lambda _r, _res=checker_result: _res,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn(expected_reason, res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), orig_target, label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)
                self.assertFalse(rp.exists(), label)

            # Refresh calls 1, 2, 3 flipping to non-paper deployment_stage / execution_mode.
            bad_des_live = {**retired_desired, "excluded": [{**good_excluded, "execution_mode": "live"}]}
            bad_flt_canary = {**good_fleet, "workers": [{**good_worker, "deployment_stage": "canary"}]}
            bad_prf_live = {**good_proof, "execution_mode": "live"}
            for fail_call, f_des, f_flt, f_prf in (
                (1, bad_des_live, good_fleet, good_proof),
                (2, retired_desired, bad_flt_canary, good_proof),
                (3, retired_desired, good_fleet, bad_prf_live),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r10-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls, _d=f_des, _f=f_flt, _p=f_prf):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": _d, "fleet_state": _f, "retirement_proof": _p}
                    return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    retirement_proof=good_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn("non_paper_scope", res["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    # Resume initial + refresh calls 1 and 2 blocked, preserving pending_unlink receipt & temp.
                    res_ri = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=bad_des_live,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ri["status"], "blocked")
                    self.assertIn("non_paper_scope", res_ri["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    for r_call, r_des, r_flt, r_prf in (
                        (1, retired_desired, bad_flt_canary, good_proof),
                        (2, retired_desired, good_fleet, bad_prf_live),
                    ):
                        rcalls = {"n": 0}

                        def _rprov(_rc: int = r_call, _cnt: Dict[str, int] = rcalls, _d=r_des, _f=r_flt, _p=r_prf):
                            _cnt["n"] += 1
                            if _cnt["n"] == _rc:
                                return {"desired_state": _d, "fleet_state": _f, "retirement_proof": _p}
                            return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                        res_rr = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=retired_desired,
                            fleet_state=good_fleet,
                            retirement_proof=good_proof,
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rr["status"], "blocked", f"resume call={r_call}")
                        self.assertIn("non_paper_scope", res_rr["blocking_reasons"], f"resume call={r_call}")
                        self.assertTrue(temp.exists(), f"resume call={r_call}")
                        self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Clean paper resume succeeds.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())

    def test_pr9532_r11_contradictory_protection_metadata(self) -> None:
        from copy import deepcopy
        import hashlib

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r11-meta"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        empty_desired = {"bindings": [], "excluded": []}
        good_excluded = {
            "binding_id": bid,
            "status": "retired",
            "deployment_mode": "paper",
            "metadata": {"binding_status": "retired", "is_paused": False, "partial": False},
            "policy_envelope": {"stage": "paper", "fleet_eligible": False, "exclusion_reason": "terminal_status"},
        }
        good_desired = {
            "bindings": [],
            "excluded": [good_excluded],
            "active_count": 0,
            "excluded_count": 1,
            "metadata": {"active_count": 0, "excluded_count": 1, "total_count": 1, "include_excluded": True, "partial": False},
        }
        good_worker = {
            "binding_id": bid,
            "status": "stopped",
            "metadata": {"stopped": True, "running": False, "is_paused": False, "partial": False},
        }
        good_fleet = {
            "reconciler": "paper_fleet_reconciler",
            "cycle_count": 2,
            "is_leader": True,
            "worker_count": 1,
            "running_count": 0,
            "workers": [good_worker],
            "metadata": {
                "reconciler": "paper_fleet_reconciler",
                "cycle_count": 2,
                "is_leader": True,
                "worker_count": 1,
                "running_count": 0,
                "stopped_count": 1,
                "partial": False,
            },
        }
        good_proof = {
            "binding_id": bid,
            "status": "retired",
            "source": "runtime-manager",
            "verified_at": "2026-12-30T12:00:00Z",
            "metadata": {"binding_status": "retired", "is_paused": False, "partial": False},
        }

        # Positive control with consistent metadata passes.
        ok = pfr.classify_outbox_binding_protection(
            target_name,
            desired_state=good_desired,
            fleet_state=good_fleet,
            retirement_proof=good_proof,
        )
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        # Unit rejection matrix for contradictory metadata across all protection objects.
        bad_cases = (
            (
                "excl_meta_binding_paused",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"binding_status": "paused", "is_paused": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_status_paused",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"status": "paused"}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_active_true",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"active": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_retired_false",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"retired": False}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_partial_true",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"partial": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_exclusion_draining",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"exclusion_reason": "draining"}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_non_dict",
                {**good_desired, "excluded": [{**good_excluded, "metadata": "paused"}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_pe_is_paused",
                {**good_desired, "excluded": [{**good_excluded, "policy_envelope": {"is_paused": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_pe_status_active",
                {**good_desired, "excluded": [{**good_excluded, "policy_envelope": {"status": "active"}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_pe_partial_true",
                {**good_desired, "excluded": [{**good_excluded, "policy_envelope": {"partial": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "flt_meta_partial_and_wc",
                good_desired,
                {**good_fleet, "metadata": {"partial": True, "worker_count": 2}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_partial_only",
                good_desired,
                {**good_fleet, "metadata": {"partial": True}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_wc_mismatch",
                good_desired,
                {**good_fleet, "metadata": {"worker_count": 2}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_running_mismatch",
                good_desired,
                {**good_fleet, "metadata": {"running_count": 1}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_stopped_mismatch",
                good_desired,
                {**good_fleet, "metadata": {"stopped_count": 0}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_is_leader_false",
                good_desired,
                {**good_fleet, "metadata": {"is_leader": False}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_cycle_zero",
                good_desired,
                {**good_fleet, "metadata": {"cycle_count": 0}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_status_degraded",
                good_desired,
                {**good_fleet, "metadata": {"status": "degraded"}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_bad_reconciler",
                good_desired,
                {**good_fleet, "metadata": {"reconciler": "live_fleet_reconciler"}},
                None,
                "non_paper_scope",
            ),
            (
                "flt_meta_non_dict",
                good_desired,
                {**good_fleet, "metadata": ["partial"]},
                None,
                "malformed_fleet_state",
            ),
            (
                "des_meta_partial_true",
                {**good_desired, "metadata": {"partial": True}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_active_count_1",
                {**good_desired, "metadata": {"active_count": 1}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_excluded_count_0",
                {**good_desired, "metadata": {"excluded_count": 0}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_total_count_5",
                {**good_desired, "metadata": {"total_count": 5}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_include_excluded_false",
                {**good_desired, "metadata": {"include_excluded": False}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_is_paused_true",
                {**good_desired, "metadata": {"is_paused": True}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_non_dict",
                {**good_desired, "metadata": 1},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "worker_meta_running_true",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"running": True}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "worker_meta_worker_status_running",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"worker_status": "running"}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "worker_meta_is_paused_true",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"is_paused": True}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "worker_meta_stopped_false",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"stopped": False}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "worker_meta_partial_true",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"partial": True}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "proof_empty_meta_paused",
                empty_desired,
                good_fleet,
                {**good_proof, "metadata": {"binding_status": "paused", "is_paused": True}},
                "unverified_binding_status",
            ),
            (
                "proof_empty_meta_partial",
                empty_desired,
                good_fleet,
                {**good_proof, "metadata": {"partial": True}},
                "unverified_binding_status",
            ),
            (
                "proof_ret_meta_paused",
                good_desired,
                good_fleet,
                {**good_proof, "metadata": {"binding_status": "paused", "is_paused": True}},
                "contradictory_retirement_proof",
            ),
            (
                "proof_ret_meta_partial",
                good_desired,
                good_fleet,
                {**good_proof, "metadata": {"partial": True}},
                "contradictory_retirement_proof",
            ),
        )
        for label, des, flt, prf, expected_status in bad_cases:
            res = pfr.classify_outbox_binding_protection(
                target_name,
                desired_state=des,
                fleet_state=flt,
                retirement_proof=prf,
            )
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], expected_status, label)

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.r1100001.tmp"

            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            # _validate_reconciliation_receipt rejects contradictory binding_protection.metadata.
            sample_receipt = {
                "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                "operator_authorization": "op-auth",
                "reconciled_at": "2026-12-30T12:00:00Z",
                "action": "merge_and_unlink",
                "temp_path": str(temp),
                "target_path": str(target),
                "age_seconds": 90_000,
                "binding_protection": {
                    "eligible": True,
                    "status": "verified_retired",
                    "binding_id": bid,
                    "state_filename": pfr._binding_state_filename(bid),
                    "metadata": {"binding_status": "paused", "is_paused": True},
                },
                "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                "target_after": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest(), "pending_count": 2},
                "event_summary": {
                    "temp_pending_count": 2,
                    "target_pending_count": 1,
                    "already_in_target_count": 1,
                    "already_applied_in_telemetry_count": 0,
                    "already_applied_by_proof_count": 0,
                    "merged_count": 1,
                    "blocked_count": 0,
                    "already_in_target_event_ids": [ev1[0]["event_id"]],
                    "already_applied_event_ids": [],
                    "merged_event_ids": [ev2[0]["event_id"]],
                    "proof_refs": {},
                },
                "unlink_status": "pending_unlink",
                "unlinked_at": None,
            }
            ok_rec, rec_err = pfr._validate_reconciliation_receipt(
                sample_receipt,
                temp_path=temp,
                target_path=target,
                allowed_unlink_statuses={"pending_unlink"},
            )
            self.assertFalse(ok_rec)
            self.assertIn("receipt.binding_protection.metadata", rec_err or "")

            # Initial plan + apply rejection preserves target/temp and creates no receipt.
            bad_des_paused = {
                **good_desired,
                "excluded": [{**good_excluded, "metadata": {"binding_status": "paused", "is_paused": True}}],
            }
            bad_flt_partial = {**good_fleet, "metadata": {"partial": True}}
            for label, des, flt, expected_reason in (
                ("init_excl_meta_paused", bad_des_paused, good_fleet, "malformed_desired_state"),
                ("init_flt_meta_partial", good_desired, bad_flt_partial, "malformed_fleet_state"),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r11-{label}.receipt.json"
                plan = pfr.plan_paper_outbox_temp_reconciliation(
                    temp, target, now_ns=now_ns, desired_state=des, fleet_state=flt
                )
                self.assertFalse(plan["eligible_for_apply"], label)
                self.assertIn(expected_reason, plan["blocking_reasons"], label)
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=des,
                    fleet_state=flt,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn(expected_reason, res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), orig_target, label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)
                self.assertFalse(rp.exists(), label)

            # Refresh calls 1, 2, and 3 introducing fleet_state.metadata.partial=True
            # and excluded[0].metadata.is_paused=True.
            for fail_call, f_des, f_flt, expected_reason in (
                (1, good_desired, bad_flt_partial, "malformed_fleet_state"),
                (2, good_desired, bad_flt_partial, "malformed_fleet_state"),
                (3, good_desired, bad_flt_partial, "malformed_fleet_state"),
                (1, bad_des_paused, good_fleet, "malformed_desired_state"),
                (2, bad_des_paused, good_fleet, "malformed_desired_state"),
                (3, bad_des_paused, good_fleet, "malformed_desired_state"),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"ref-{fail_call}-{expected_reason}" / f"r11-ref-{fail_call}-{expected_reason}.receipt.json"
                rp.parent.mkdir(parents=True, exist_ok=True)
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls, _d=f_des, _f=f_flt):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": _d, "fleet_state": _f, "retirement_proof": good_proof}
                    return {"desired_state": good_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=good_desired,
                    fleet_state=good_fleet,
                    retirement_proof=good_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"{fail_call}/{expected_reason}")
                self.assertIn(expected_reason, res["blocking_reasons"], f"{fail_call}/{expected_reason}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"{fail_call}/{expected_reason}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"{fail_call}/{expected_reason}")
                    self.assertFalse(rp.exists(), f"{fail_call}/{expected_reason}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Resume initial + refresh calls 1 and 2 blocked, preserving pending_unlink & temp.
                    res_ri = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=f_des,
                        fleet_state=f_flt,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ri["status"], "blocked")
                    self.assertIn(expected_reason, res_ri["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    for r_call in (1, 2):
                        rcalls = {"n": 0}

                        def _rprov(_rc: int = r_call, _cnt: Dict[str, int] = rcalls, _d=f_des, _f=f_flt):
                            _cnt["n"] += 1
                            if _cnt["n"] == _rc:
                                return {"desired_state": _d, "fleet_state": _f, "retirement_proof": good_proof}
                            return {"desired_state": good_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                        res_rr = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=good_desired,
                            fleet_state=good_fleet,
                            retirement_proof=good_proof,
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rr["status"], "blocked", f"resume {r_call}/{expected_reason}")
                        self.assertIn(expected_reason, res_rr["blocking_reasons"], f"resume {r_call}/{expected_reason}")
                        self.assertTrue(temp.exists())
                        self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Clean resume succeeds.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

    def test_pr9532_r12_monitoring_sessions_protection(self) -> None:
        from copy import deepcopy
        from datetime import datetime, timezone

        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.paper_fleet_reconciler.paper_fleet_reconciler import PaperFleetReconciler
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r12-ms"
        other_bid = "rb-pr9532-r12-other"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        now_rfc3339 = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        good_desired = {
            "bindings": [],
            "excluded": [{"binding_id": bid, "status": "retired", "deployment_mode": "paper"}],
        }

        def _make_recon(store_path: Path, *, summary_binding_id: Optional[str] = None, summary_runtime_id: Optional[str] = None):
            class _R(PaperFleetReconciler):
                def _fetch_fleet_state(self):
                    return ([], set())

                def _fetch_runtime_summaries(self):
                    if summary_runtime_id is None:
                        return {}
                    return {
                        summary_runtime_id: {
                            "runtime_id": summary_runtime_id,
                            "runtime_binding_id": summary_binding_id or bid,
                            "last_heartbeat_at": now_rfc3339,
                            "state": "active",
                        }
                    }

            return _R(
                worker_base_port=9970,
                poll_interval_seconds=999,
                monitoring_session_store_path=str(store_path),
                monitoring_heartbeat_stale_after_seconds=300,
                drain_timeout_seconds=1,
                leader_store=_unit_leader_store(),
            )

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as md:
            root = Path(sd)
            meta = Path(md)
            active_store = meta / "active_sessions.json"
            active_store.write_text(
                json.dumps(
                    {
                        "monitoring_sessions": [
                            {
                                "session_id": f"prmon-{bid}-live",
                                "id": f"prmon-{bid}-live",
                                "session_type": "paper_runtime_monitoring",
                                "binding_id": bid,
                                "runtime_binding_id": bid,
                                "runtime_id": "rt-r12-live",
                                "deployment_stage": "paper",
                                "status": "running",
                                "started_at": now_rfc3339,
                                "ended_at": None,
                                "last_heartbeat_at": now_rfc3339,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            recon_active = _make_recon(
                active_store,
                summary_binding_id=bid,
                summary_runtime_id="rt-r12-live",
            )
            active_snap_full = recon_active.reconcile_once()
            active_snap_active_only = recon_active.snapshot(include_ended_monitoring_sessions=False)
            self.assertEqual(active_snap_full["cycle_count"], 1)
            self.assertTrue(active_snap_full["is_leader"])
            self.assertEqual(active_snap_full["workers"], [])
            self.assertEqual(active_snap_full["active_monitoring_session_count"], 1)

            # End the session through real PaperFleetReconciler._end_monitoring_session for control.
            recon_active._end_monitoring_session(
                f"prmon-{bid}-live",
                reason="stale_heartbeat",
                staleness={
                    "status": "stale",
                    "reason": "stale_heartbeat",
                    "last_known_at": now_rfc3339,
                    "age_seconds": 600,
                    "threshold_seconds": 300,
                },
                error="simulated ended session last_error",
            )
            ended_snap_full = recon_active.snapshot(include_ended_monitoring_sessions=True)
            ended_snap_active_only = recon_active.snapshot(include_ended_monitoring_sessions=False)
            self.assertEqual(ended_snap_full["active_monitoring_session_count"], 0)
            self.assertEqual(ended_snap_full["ended_monitoring_session_count"], 1)
            self.assertEqual(ended_snap_active_only["monitoring_sessions"], [])
            self.assertEqual(ended_snap_active_only["ended_monitoring_session_count"], 1)

            # Unrelated binding active session control.
            other_store = meta / "other_sessions.json"
            other_store.write_text(
                json.dumps(
                    {
                        "monitoring_sessions": [
                            {
                                "session_id": f"prmon-{other_bid}-live",
                                "id": f"prmon-{other_bid}-live",
                                "session_type": "paper_runtime_monitoring",
                                "binding_id": other_bid,
                                "runtime_binding_id": other_bid,
                                "runtime_id": "rt-r12-other",
                                "deployment_stage": "paper",
                                "status": "running",
                                "started_at": now_rfc3339,
                                "ended_at": None,
                                "last_heartbeat_at": now_rfc3339,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            recon_other = _make_recon(
                other_store,
                summary_binding_id=other_bid,
                summary_runtime_id="rt-r12-other",
            )
            unrelated_active_snap = recon_other.reconcile_once()
            self.assertEqual(unrelated_active_snap["active_monitoring_session_count"], 1)

            # Active same-binding session fails closed (both snapshot modes).
            for label, snap in (
                ("active_full", active_snap_full),
                ("active_only", active_snap_active_only),
            ):
                chk = pfr.classify_outbox_binding_protection(
                    target_name,
                    desired_state=good_desired,
                    fleet_state=snap,
                )
                self.assertFalse(chk["eligible"], label)
                self.assertEqual(chk["status"], "protected_active_monitoring_session", label)
                self.assertEqual(chk["binding_id"], bid, label)

            # Ended same-binding session and unrelated active session pass.
            for label, snap in (
                ("ended_full", ended_snap_full),
                ("ended_active_only", ended_snap_active_only),
                ("unrelated_active", unrelated_active_snap),
            ):
                chk = pfr.classify_outbox_binding_protection(
                    target_name,
                    desired_state=good_desired,
                    fleet_state=snap,
                )
                self.assertTrue(chk["eligible"], f"{label}: {chk}")
                self.assertEqual(chk["status"], "verified_retired", label)

            # Malformed / contradictory monitoring session matrix.
            base_clean = deepcopy(ended_snap_full)
            bad_matrix = (
                (
                    "monitoring_last_error",
                    {**base_clean, "monitoring_last_error": "load failed"},
                    "malformed_fleet_state",
                ),
                (
                    "active_count_mismatch",
                    {**base_clean, "active_monitoring_session_count": 1},
                    "malformed_fleet_state",
                ),
                (
                    "omitted_sessions_nonzero_active",
                    {"workers": [], "active_monitoring_session_count": 1},
                    "malformed_fleet_state",
                ),
                (
                    "non_list_sessions",
                    {**base_clean, "monitoring_sessions": {}},
                    "malformed_fleet_state",
                ),
                (
                    "contradictory_active_false_running",
                    {
                        "workers": [],
                        "monitoring_sessions": [
                            {
                                "session_id": "s-contra",
                                "binding_id": bid,
                                "status": "running",
                                "active": False,
                                "ended_at": None,
                            }
                        ],
                    },
                    "malformed_fleet_state",
                ),
                (
                    "non_paper_scope_ended_session",
                    {
                        "workers": [],
                        "monitoring_sessions": [
                            {
                                "session_id": "s-live-scope",
                                "binding_id": bid,
                                "status": "ended",
                                "active": False,
                                "ended_at": now_rfc3339,
                                "deployment_stage": "live",
                            }
                        ],
                    },
                    "non_paper_scope",
                ),
                (
                    "runtime_binding_id_only_active",
                    {
                        "workers": [],
                        "monitoring_sessions": [
                            {
                                "session_id": "s-rbid-only",
                                "runtime_binding_id": bid,
                                "status": "running",
                                "ended_at": None,
                            }
                        ],
                    },
                    "protected_active_monitoring_session",
                ),
                (
                    "active_true_overrides_ended_status",
                    {
                        "workers": [],
                        "monitoring_sessions": [
                            {
                                "session_id": "s-active-override",
                                "binding_id": bid,
                                "status": "ended",
                                "active": True,
                                "ended_at": now_rfc3339,
                            }
                        ],
                    },
                    "protected_active_monitoring_session",
                ),
            )
            for label, flt, expected_status in bad_matrix:
                res = pfr.classify_outbox_binding_protection(
                    target_name,
                    desired_state=good_desired,
                    fleet_state=flt,
                )
                self.assertFalse(res["eligible"], label)
                self.assertEqual(res["status"], expected_status, label)

            # Plan, apply, refresh 1/2/3, and pending_unlink resume checks.
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.r1200001.tmp"
            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            target.write_bytes(orig_target)
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            init_rp = meta / "r12-init.receipt.json"
            init_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp, target, now_ns=now_ns, desired_state=good_desired, fleet_state=active_snap_full
            )
            self.assertFalse(init_plan["eligible_for_apply"])
            self.assertIn("protected_active_monitoring_session", init_plan["blocking_reasons"])
            init_apply = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=init_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=good_desired,
                fleet_state=active_snap_full,
            )
            self.assertEqual(init_apply["status"], "blocked")
            self.assertIn("protected_active_monitoring_session", init_apply["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(init_rp.exists())

            for fail_call in (1, 2, 3):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r12-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls):
                    _c["n"] += 1
                    return {
                        "desired_state": good_desired,
                        "fleet_state": active_snap_full if _c["n"] == _fc else ended_snap_full,
                        "retirement_proof": None,
                    }

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=good_desired,
                    fleet_state=ended_snap_full,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"refresh {fail_call}")
                self.assertIn("protected_active_monitoring_session", res["blocking_reasons"], f"refresh {fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"refresh {fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"refresh {fail_call}")
                    self.assertFalse(rp.exists(), f"refresh {fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Resume initial + refresh 1 and 2 blocked while active session exists.
                    res_ri = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=active_snap_full,
                    )
                    self.assertEqual(res_ri["status"], "blocked")
                    self.assertIn("protected_active_monitoring_session", res_ri["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    for r_call in (1, 2):
                        rcalls = {"n": 0}

                        def _rprov(_rc: int = r_call, _cnt: Dict[str, int] = rcalls):
                            _cnt["n"] += 1
                            return {
                                "desired_state": good_desired,
                                "fleet_state": active_snap_full if _cnt["n"] == _rc else ended_snap_full,
                                "retirement_proof": None,
                            }

                        res_rr = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=good_desired,
                            fleet_state=ended_snap_full,
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rr["status"], "blocked", f"resume {r_call}")
                        self.assertIn("protected_active_monitoring_session", res_rr["blocking_reasons"], f"resume {r_call}")
                        self.assertTrue(temp.exists())
                        self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Clean resume succeeds once session is ended.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=ended_snap_full,
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

    def test_pr9532_r14_under_lock_archive_revalidation_and_canonical_paths(self) -> None:
        from copy import deepcopy
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_sibling(target: Path, base_state: Dict[str, Any], suffix: str, note: str) -> Path:
            ev = self._make_event_record(note=note, prior=base_state["pending"][-1])
            st = deepcopy(base_state)
            st["pending"].append(
                {
                    "admission_no": st["next_admission_no"],
                    "journey_id": ev[1],
                    "event_id": ev[0]["event_id"],
                    "sequence_no": ev[2]["sequence_no"],
                    "payload": ev[0],
                }
            )
            st["next_admission_no"] += 1
            st["chains"][ev[1]] = ev[2]
            path = target.parent / f"{target.name}.{suffix}.tmp"
            path.write_bytes(json.dumps(st, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(path, ns=(old_ns, old_ns))
            return path

        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            archive = Path(rd) / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid_a = "retired-r14-a"
            bid_c = "retired-r14-c"
            target_a = root / f"{pfr._binding_state_filename(bid_a)}.lifecycle-outbox.json"
            temp_a = root / f"{target_a.name}.a1111111.tmp"
            ev1 = self._make_event_record(note="r14-ev1")
            target_state_a = self._seed_outbox(target_a, [ev1])
            ev2 = self._make_event_record(note="r14-ev2", prior=target_state_a["pending"][0])
            # Target already holds both ev1 and ev2 so Process A uses unlink_only_all_accounted (target stat unchanged).
            two_event_state = self._seed_outbox(target_a, [ev1, ev2])
            self._seed_outbox(temp_a, [ev1, ev2])
            os.utime(temp_a, ns=(old_ns, old_ns))
            temp_b = _make_sibling(target_a, two_event_state, "b2222222", "r14-ev3")

            target_c = root / f"{pfr._binding_state_filename(bid_c)}.lifecycle-outbox.json"
            temp_c = root / f"{target_c.name}.c3333333.tmp"
            ev_c = self._make_event_record(note="r14-c")
            self._seed_outbox(target_c, [ev_c])
            self._seed_outbox(temp_c, [ev_c])
            os.utime(temp_c, ns=(old_ns, old_ns))

            desired_a = {"bindings": [], "excluded": [_make_binding(bid_a, status="retired")]}
            desired_c = {"bindings": [], "excluded": [_make_binding(bid_c, status="retired")]}
            fleet = {"workers": []}
            manual_a = archive / "manual.json"
            other_rp = archive / "other.json"
            manual_c = archive / "unrelated-c.json"
            orig_target_a = target_a.read_bytes()

            class _Interrupt(RuntimeError):
                pass

            def _boom() -> None:
                raise _Interrupt("simulated unlink interrupt")

            # Sibling B pauses at _before_lock_hook; Process A runs (unlink_only_identical) and leaves pending_unlink.
            def _run_a_in_hook() -> None:
                if not manual_a.exists():
                    with self.assertRaises(_Interrupt):
                        pfr.apply_paper_outbox_temp_reconciliation(
                            temp_a,
                            target_a,
                            receipt_path=manual_a,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=desired_a,
                            fleet_state=fleet,
                            _before_unlink_hook=_boom,
                        )

            # Subcase 1: sibling B fails closed under lock even though target_a stat never changed.
            res_b = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=other_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired_a,
                fleet_state=fleet,
                _before_lock_hook=_run_a_in_hook,
            )
            self.assertEqual(res_b["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertTrue(temp_b.exists())
            self.assertFalse(other_rp.exists())
            self.assertEqual(target_a.read_bytes(), orig_target_a)

            # Subcase 2: same-temp B fails closed under lock; no second receipt is created.
            res_same = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=other_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired_a,
                fleet_state=fleet,
                _before_lock_hook=lambda: None,
            )
            self.assertEqual(res_same["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", res_same["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertFalse(other_rp.exists())

            # Subcase 3: unrelated pending receipt for target C does NOT block exact resume of A.
            with self.assertRaises(_Interrupt):
                pfr.apply_paper_outbox_temp_reconciliation(
                    temp_c,
                    target_c,
                    receipt_path=manual_c,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired_c,
                    fleet_state=fleet,
                    _before_unlink_hook=_boom,
                )
            res_a_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=manual_a,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired_a,
                fleet_state=fleet,
            )
            self.assertEqual(res_a_ok["status"], "reconciled")
            self.assertTrue(res_a_ok.get("resumed_from_pending_unlink"))
            self.assertFalse(temp_a.exists())
            self.assertTrue(temp_c.exists())

            # Subcase 4: direct apply with relative paths persists canonical absolute paths,
            # and _validate_reconciliation_receipt rejects relative paths.
            old_cwd = os.getcwd()
            try:
                rel_parent = Path(d)
                os.chdir(rel_parent)
                bid_rel = "retired-r14-rel"
                target_rel = rel_parent / f"{pfr._binding_state_filename(bid_rel)}.lifecycle-outbox.json"
                temp_rel = rel_parent / f"{target_rel.name}.d4444444.tmp"
                ev_r = self._make_event_record(note="r14-rel")
                self._seed_outbox(target_rel, [ev_r])
                self._seed_outbox(temp_rel, [ev_r])
                os.utime(temp_rel, ns=(old_ns, old_ns))
                rel_receipt = archive / "rel-direct.json"
                res_rel = pfr.apply_paper_outbox_temp_reconciliation(
                    Path(temp_rel.name),
                    Path(target_rel.name),
                    receipt_path=rel_receipt,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state={"bindings": [], "excluded": [_make_binding(bid_rel, status="retired")]},
                    fleet_state=fleet,
                )
                self.assertEqual(res_rel["status"], "reconciled")
                saved = json.loads(rel_receipt.read_text(encoding="utf-8"))
                self.assertTrue(Path(saved["temp_path"]).is_absolute())
                self.assertTrue(Path(saved["target_path"]).is_absolute())
                self.assertEqual(saved["temp_path"], str(pfr._canonicalize_leaf_path(temp_rel)))
                self.assertEqual(saved["target_path"], str(pfr._canonicalize_leaf_path(target_rel)))

                tampered = deepcopy(saved)
                tampered["temp_path"] = temp_rel.name
                tampered["target_path"] = target_rel.name
                ok_val, val_err = pfr._validate_reconciliation_receipt(
                    tampered,
                    temp_path=temp_rel,
                    target_path=target_rel,
                    allowed_unlink_statuses={"unlinked"},
                )
                self.assertFalse(ok_val)
                self.assertIn("absolute", val_err or "")
            finally:
                os.chdir(old_cwd)

    def test_pr9532_r15_direct_service_post_archive_paths_and_missing_temp_finalize(self) -> None:
        from copy import deepcopy
        from unittest.mock import patch
        import fcntl
        from services.foundation.reliable_delivery import atomic_write_guard
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _append_ev(base_state: Dict[str, Any], note: str) -> Dict[str, Any]:
            ev = self._make_event_record(note=note, prior=base_state["pending"][-1])
            st = deepcopy(base_state)
            st["pending"].append(
                {
                    "admission_no": st["next_admission_no"],
                    "journey_id": ev[1],
                    "event_id": ev[0]["event_id"],
                    "sequence_no": ev[2]["sequence_no"],
                    "payload": ev[0],
                }
            )
            st["next_admission_no"] += 1
            st["chains"][ev[1]] = ev[2]
            return st

        with tempfile.TemporaryDirectory() as base_d, tempfile.TemporaryDirectory() as meta_d:
            base = Path(base_d)
            meta = Path(meta_d)
            a_state = base / "a" / "state"
            b_state = base / "b" / "state"
            a_arch = base / "a" / "archive"
            b_arch = base / "b" / "archive"
            b_nested = base / "b" / "nested"
            for d in (a_state, b_state, a_arch, b_arch, b_nested):
                d.mkdir(parents=True, exist_ok=True)
            link = base / "a" / "link"
            os.symlink(str(b_nested), str(link))

            bid = "retired-r15-direct"
            target_a = a_state / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp_a = a_state / f"{target_a.name}.11111111.tmp"
            target_b = b_state / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp_b = b_state / f"{target_b.name}.11111111.tmp"
            ev1 = self._make_event_record(note="r15-d1")
            st1 = self._seed_outbox(target_a, [ev1])
            ev2 = self._make_event_record(note="r15-d2", prior=st1["pending"][0])
            st2 = self._seed_outbox(temp_a, [ev1, ev2])
            self._seed_outbox(target_b, [ev1])
            self._seed_outbox(temp_b, [ev1, ev2])
            os.utime(temp_a, ns=(old_ns, old_ns))
            os.utime(temp_b, ns=(old_ns, old_ns))
            raw_temp_a = temp_a.read_bytes()
            raw_target_a = target_a.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            # 1. Raw trailing dot rejected directly before I/O.
            res_dot = pfr.apply_paper_outbox_temp_reconciliation(
                f"{temp_b}/.",
                target_b,
                receipt_path=b_arch / "dot.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_dot["status"], "blocked")
            self.assertIn("invalid_temp_path", res_dot["blocking_reasons"])
            self.assertTrue(temp_b.exists())
            self.assertFalse((b_arch / "dot.json").exists())

            # 2. Post-archive lock change during final pre-unlink scan blocks unlink and preserves temp.
            z_b = b_arch / "z.json"
            z_b.write_text("{}", encoding="utf-8")
            manual_b = b_arch / "manual.json"
            lock_b = target_b.with_name(f"{target_b.name}.lock")
            lock_injected = {"done": False}
            real_inspect = pfr._inspect_receipt

            def _inject_lock_on_z(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if not lock_injected["done"] and Path(path).name == "z.json" and manual_b.exists():
                    lock_injected["done"] = True
                    lock_b.write_text("", encoding="utf-8")
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_inject_lock_on_z):
                res_lock = pfr.apply_paper_outbox_temp_reconciliation(
                    f"{link}/../state/{temp_b.name}",
                    f"{link}/../state/{target_b.name}",
                    receipt_path=f"{link}/../archive/manual.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertTrue(lock_injected["done"])
            self.assertEqual(res_lock["status"], "blocked")
            self.assertIn("target_lock_changed", res_lock["blocking_reasons"])
            self.assertTrue(temp_b.exists())
            self.assertTrue(manual_b.exists())
            self.assertTrue(temp_a.exists())
            self.assertEqual(temp_a.read_bytes(), raw_temp_a)
            self.assertEqual(target_a.read_bytes(), raw_target_a)
            self.assertFalse((a_arch / "manual.json").exists())
            lock_b.unlink()

            # 3. Complete resumed unlink with failing _finalize_receipt_conditional -> missing temp + pending_unlink.
            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated crash"),
            ):
                res_fin_fail = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_b,
                    target_b,
                    receipt_path=manual_b,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_fin_fail["status"], "blocked")
            self.assertFalse(temp_b.exists())
            self.assertEqual(json.loads(manual_b.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            two_ev_target_raw = target_b.read_bytes()

            # 4. Missing-temp pending finalize blocked by target guard, target .lock, and pre_replace_check target drift.
            with atomic_write_guard(target_b, blocking=True) as held:
                self.assertTrue(held)
                res_guard = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_b,
                    target_b,
                    receipt_path=manual_b,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_guard["status"], "blocked")
            self.assertIn("directory_lock_contended", res_guard["blocking_reasons"])

            lfd = os.open(lock_b, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                res_tlock = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_b,
                    target_b,
                    receipt_path=manual_b,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)
            lock_b.unlink()
            self.assertEqual(res_tlock["status"], "blocked")
            self.assertIn("target_lock_contended", res_tlock["blocking_reasons"])

            st3 = _append_ev(st2, "r15-d3")
            st3_raw = json.dumps(st3, sort_keys=True, allow_nan=False).encode("utf-8")
            real_finalize = pfr._finalize_receipt_conditional

            def _mutate_before_pre_replace(rp, upd, sig, sha, *, pre_replace_check=None, archive_lock_held=False):
                def _wrapped_check():
                    swap = target_b.parent / f".swap.{target_b.name}"
                    swap.write_bytes(st3_raw)
                    os.replace(swap, target_b)
                    return pre_replace_check() if pre_replace_check is not None else (True, None, None)

                return real_finalize(
                    rp,
                    upd,
                    sig,
                    sha,
                    pre_replace_check=_wrapped_check,
                    archive_lock_held=archive_lock_held,
                )

            with patch.object(pfr, "_finalize_receipt_conditional", side_effect=_mutate_before_pre_replace):
                res_drift = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_b,
                    target_b,
                    receipt_path=manual_b,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_drift["status"], "blocked")
            self.assertIn("idempotent_target_mismatch", res_drift["blocking_reasons"])
            self.assertEqual(target_b.read_bytes(), st3_raw)
            self.assertEqual(json.loads(manual_b.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # Restore target_b and confirm missing-temp pending finalize succeeds cleanly.
            swap = target_b.parent / f".swap.{target_b.name}"
            swap.write_bytes(two_ev_target_raw)
            os.replace(swap, target_b)
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_b,
                receipt_path=manual_b,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_ok["status"], "already_reconciled")
            self.assertEqual(json.loads(manual_b.read_text(encoding="utf-8"))["unlink_status"], "unlinked")
            # Confirm a/state stayed untouched throughout.
            self.assertTrue(temp_a.exists())
            self.assertEqual(temp_a.read_bytes(), raw_temp_a)
            self.assertEqual(target_a.read_bytes(), raw_target_a)

    def test_pr9532_r16_direct_service_symlink_traversal_and_receipt_discoverability(self) -> None:
        from copy import deepcopy
        from unittest.mock import patch
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        with tempfile.TemporaryDirectory() as base_d, tempfile.TemporaryDirectory() as other_d:
            base = Path(base_d)
            other_root = Path(other_d)
            state = base / "state"
            archive = base / "archive"
            state.mkdir(parents=True, exist_ok=True)
            archive.mkdir(parents=True, exist_ok=True)
            old_state = base / "old_state"
            os.symlink("missing/../state", str(old_state))
            old_arch = base / "old_arch"
            os.symlink("missing/../archive", str(old_arch))

            bid_a = "retired-r16-a"
            bid_c = "retired-r16-c"
            target_a = state / f"{pfr._binding_state_filename(bid_a)}.lifecycle-outbox.json"
            temp_a = state / f"{target_a.name}.11111111.tmp"
            temp_b = state / f"{target_a.name}.22222222.tmp"
            target_c = state / f"{pfr._binding_state_filename(bid_c)}.lifecycle-outbox.json"
            temp_c = state / f"{target_c.name}.33333333.tmp"
            ev1 = self._make_event_record(note="r16-1")
            st1 = self._seed_outbox(target_a, [ev1])
            ev2 = self._make_event_record(note="r16-2", prior=st1["pending"][0])
            st2 = self._seed_outbox(temp_a, [ev1, ev2])
            ev3 = self._make_event_record(note="r16-3", prior=st2["pending"][1])
            self._seed_outbox(temp_b, [ev1, ev2, ev3])
            evc = self._make_event_record(note="r16-c1")
            self._seed_outbox(target_c, [evc])
            self._seed_outbox(temp_c, [evc])
            for tp in (temp_a, temp_b, temp_c):
                os.utime(tp, ns=(old_ns, old_ns))
            desired = {
                "bindings": [],
                "excluded": [
                    _make_binding(bid_a, status="retired"),
                    _make_binding(bid_c, status="retired"),
                ],
            }
            fleet = {"workers": []}

            # 1. Direct plan/apply reject broken symlink.. traversals and non-.json receipt.
            plan_bad = pfr.plan_paper_outbox_temp_reconciliation(
                f"{old_state}/{temp_a.name}",
                target_a,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertFalse(plan_bad["eligible_for_apply"])
            self.assertIn("invalid_temp_path", plan_bad["blocking_reasons"])

            for bad_kwargs, expected_reason in (
                ({"temp_path": f"{old_state}/{temp_a.name}", "target_path": target_a, "receipt_path": archive / "a.json"}, "invalid_temp_path"),
                ({"temp_path": temp_a, "target_path": f"{old_state}/{target_a.name}", "receipt_path": archive / "a.json"}, "invalid_target_path"),
                ({"temp_path": temp_a, "target_path": target_a, "receipt_path": f"{old_arch}/a.json"}, "invalid_receipt_path"),
                ({"temp_path": temp_a, "target_path": target_a, "receipt_path": archive / "new_sub" / ".." / "other" / "a.json"}, "invalid_receipt_path"),
                ({"temp_path": temp_a, "target_path": target_a, "receipt_path": archive / "receipt.audit"}, "invalid_receipt_filename"),
                ({"temp_path": temp_a, "target_path": target_a, "receipt_path": state / "new_sub" / "a.json"}, "receipt_path_inside_state_root"),
            ):
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    bad_kwargs["temp_path"],
                    bad_kwargs["target_path"],
                    receipt_path=bad_kwargs["receipt_path"],
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
                self.assertEqual(res["status"], "blocked", expected_reason)
                self.assertIn(expected_reason, res["blocking_reasons"], bad_kwargs)
                self.assertTrue(temp_a.exists())
                self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 1)
                self.assertEqual(list(archive.iterdir()), [])

            # 2. Interrupt unlink(A) leaving archive/receipt.json; archive_excluded_paths cannot hide it.
            pending_rp = archive / "receipt.json"
            with patch.object(pfr.os, "unlink", side_effect=OSError("simulated crash")):
                res_int = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=pending_rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_int["status"], "blocked")
            self.assertTrue(pending_rp.exists())
            res_b_excl = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=archive / "b.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                archive_excluded_paths={pending_rp},
            )
            self.assertEqual(res_b_excl["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b_excl["blocking_reasons"])
            self.assertTrue(temp_b.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2)

            # 3. Malformed /. receipt and contradictory target_path block B while allowing C and exact resume of A.
            bad_dot_rp = archive / "bad-dot.json"
            bad_dot_rp.write_text(
                json.dumps(
                    {
                        "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "temp_path": f"{temp_a}/.",
                        "target_path": f"{target_a}/.",
                        "unlink_status": "pending_unlink",
                    }
                ),
                encoding="utf-8",
            )
            res_b_dot = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=archive / "b-dot.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_b_dot["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b_dot["blocking_reasons"])

            # Genuine new receipt subdir works for unrelated target C.
            new_c_rp = archive / "new_sub" / "c.json"
            res_c = pfr.apply_paper_outbox_temp_reconciliation(
                temp_c,
                target_c,
                receipt_path=new_c_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_c["status"], "reconciled")
            self.assertTrue(new_c_rp.is_file())
            self.assertFalse(temp_c.exists())
            bad_dot_rp.unlink()

            # Contradictory receipt pointing temp_a -> foreign target still blocks B.
            bad_conf = archive / "contradictory.json"
            bad_conf.write_text(
                json.dumps(
                    {
                        "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "temp_path": str(temp_a),
                        "target_path": str(other_root / "foreign.lifecycle-outbox.json"),
                        "unlink_status": "pending_unlink",
                    }
                ),
                encoding="utf-8",
            )
            res_b_conf = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=archive / "b-conf.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_b_conf["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b_conf["blocking_reasons"])
            bad_conf.unlink()

            # Exact resume of A succeeds, then B succeeds (2 -> 3 events).
            res_a = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=pending_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_a["status"], "reconciled")
            self.assertFalse(temp_a.exists())

            res_b = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=archive / "b-ok.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_b["status"], "reconciled")
            self.assertFalse(temp_b.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 3)

    def test_pr9532_r17_direct_service_post_archive_protection_and_det_receipt_validation(self) -> None:
        from copy import deepcopy
        from unittest.mock import patch
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_pair(root: Path, bid: str) -> tuple[Path, Path, bytes, bytes]:
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.11223344.tmp"
            ev1 = self._make_event_record(note=f"{bid}-1")
            st1 = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note=f"{bid}-2", prior=st1["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            return (temp, target, target.read_bytes(), temp.read_bytes())

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as arch_d:
            root = Path(state_d)
            archive = Path(arch_d)
            bid_a = "retired-r17-svc-a"
            bid_b = "retired-r17-svc-b"
            bid_c = "retired-r17-svc-c"
            temp_a, target_a, orig_target_a, orig_temp_a = _make_pair(root, bid_a)
            temp_b, target_b, orig_target_b, _orig_temp_b = _make_pair(root, bid_b)
            temp_c, target_c, _orig_target_c, _orig_temp_c = _make_pair(root, bid_c)

            retired_desired = {
                "bindings": [],
                "excluded": [
                    _make_binding(bid_a, status="retired"),
                    _make_binding(bid_b, status="retired"),
                    _make_binding(bid_c, status="retired"),
                ],
            }
            paused_desired_a = {
                "bindings": [],
                "excluded": [
                    _make_binding(bid_a, status="paused"),
                    _make_binding(bid_b, status="retired"),
                    _make_binding(bid_c, status="retired"),
                ],
            }
            fleet_empty = {"workers": []}
            tenant_drift_desired_a = deepcopy(retired_desired)
            tenant_drift_desired_a["excluded"][0]["tenant_id"] = "other-tenant"

            # 1. Pre-replace protection flip and tenant drift during z.json archive scan block before os.replace.
            for label, flipped_desired, expected_reason in (
                ("prereplace_paused", paused_desired_a, "protected_paused_binding"),
                ("prereplace_tenant_drift", tenant_drift_desired_a, "event_tenant_mismatch"),
            ):
                target_a.write_bytes(orig_target_a)
                temp_a.write_bytes(orig_temp_a)
                os.utime(temp_a, ns=(old_ns, old_ns))
                sub_arch = archive / label
                sub_arch.mkdir(parents=True, exist_ok=True)
                (sub_arch / "z.json").write_text("{}", encoding="utf-8")
                rp = sub_arch / "manual.json"
                state = {"flipped": False}
                real_inspect = pfr._inspect_receipt

                def _wrap_pre(
                    path: Path,
                    _st: Dict[str, bool] = state,
                    _real: Any = real_inspect,
                ) -> Dict[str, Any]:
                    res = _real(path)
                    if not _st["flipped"] and Path(path).name == "z.json":
                        if any(
                            p.name.startswith(f".{target_a.name}.") and p.name.endswith(".tmp")
                            for p in root.iterdir()
                        ):
                            _st["flipped"] = True
                    return res

                with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_pre):
                    res = pfr.apply_paper_outbox_temp_reconciliation(
                        temp_a,
                        target_a,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=fleet_empty,
                        protection_state_provider=lambda _st=state, _fd=flipped_desired: {
                            "desired_state": _fd if _st["flipped"] else retired_desired,
                            "fleet_state": fleet_empty,
                        },
                    )
                self.assertTrue(state["flipped"], label)
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn(expected_reason, res["blocking_reasons"], label)
                self.assertEqual(target_a.read_bytes(), orig_target_a, label)
                self.assertEqual(temp_a.read_bytes(), orig_temp_a, label)
                self.assertFalse(rp.exists(), label)

            # 2. Fresh pre-unlink protection flip during z.json archive scan preserves temp and pending receipt.
            sub_fresh = archive / "fresh_unlink"
            sub_fresh.mkdir(parents=True, exist_ok=True)
            (sub_fresh / "z.json").write_text("{}", encoding="utf-8")
            rp_fresh = sub_fresh / "manual.json"
            state_f = {"flipped": False}
            real_inspect = pfr._inspect_receipt

            def _wrap_fresh(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if not state_f["flipped"] and Path(path).name == "z.json" and rp_fresh.exists():
                    state_f["flipped"] = True
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_fresh):
                res_f = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=rp_fresh,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                    protection_state_provider=lambda: {
                        "desired_state": paused_desired_a if state_f["flipped"] else retired_desired,
                        "fleet_state": fleet_empty,
                    },
                )
            self.assertTrue(state_f["flipped"])
            self.assertEqual(res_f["status"], "blocked")
            self.assertIn("protected_paused_binding", res_f["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertEqual(json.loads(rp_fresh.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Resume pre-unlink protection flip during z.json archive scan preserves temp and pending receipt.
            state_r = {"z_hits": 0, "flipped": False}

            def _wrap_resume(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if Path(path).name == "z.json":
                    state_r["z_hits"] += 1
                    if state_r["z_hits"] == 2:
                        state_r["flipped"] = True
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_resume):
                res_r = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=rp_fresh,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                    protection_state_provider=lambda: {
                        "desired_state": paused_desired_a if state_r["flipped"] else retired_desired,
                        "fleet_state": fleet_empty,
                    },
                )
            self.assertEqual(state_r["z_hits"], 2)
            self.assertEqual(res_r["status"], "blocked")
            self.assertIn("protected_paused_binding", res_r["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertEqual(json.loads(rp_fresh.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 4. Concurrent blocking receipt dropped into archive_dir during protection_state_provider
            #    is caught by _stat_archive_dir_bounded before os.replace and before os.unlink.
            target_a.write_bytes(orig_target_a)
            temp_a.write_bytes(orig_temp_a)
            os.utime(temp_a, ns=(old_ns, old_ns))
            sub_conc_rep = archive / "conc_prereplace"
            sub_conc_rep.mkdir(parents=True, exist_ok=True)
            rp_conc_rep = sub_conc_rep / "manual.json"
            conc_rep_calls = {"n": 0}

            def _prov_drop_prereplace() -> Dict[str, Any]:
                conc_rep_calls["n"] += 1
                if conc_rep_calls["n"] == 2:
                    (sub_conc_rep / "concurrent-blocker.json").write_text(
                        json.dumps(
                            {
                                "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                                "temp_path": str(temp_a),
                                "target_path": str(target_a),
                                "unlink_status": "pending_unlink",
                            }
                        ),
                        encoding="utf-8",
                    )
                return {"desired_state": retired_desired, "fleet_state": fleet_empty}

            res_cr = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=rp_conc_rep,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
                protection_state_provider=_prov_drop_prereplace,
            )
            self.assertEqual(res_cr["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", res_cr["blocking_reasons"])
            self.assertEqual(target_a.read_bytes(), orig_target_a)
            self.assertTrue(temp_a.exists())
            self.assertFalse(rp_conc_rep.exists())

            sub_conc_unl = archive / "conc_preunlink"
            sub_conc_unl.mkdir(parents=True, exist_ok=True)
            rp_conc_unl = sub_conc_unl / "manual.json"
            conc_unl_calls = {"n": 0}

            def _prov_drop_preunlink() -> Dict[str, Any]:
                conc_unl_calls["n"] += 1
                if conc_unl_calls["n"] == 3:
                    (sub_conc_unl / "concurrent-blocker.json").write_text(
                        json.dumps(
                            {
                                "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                                "temp_path": str(temp_a),
                                "target_path": str(target_a),
                                "unlink_status": "pending_unlink",
                            }
                        ),
                        encoding="utf-8",
                    )
                return {"desired_state": retired_desired, "fleet_state": fleet_empty}

            res_cu = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=rp_conc_unl,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
                protection_state_provider=_prov_drop_preunlink,
            )
            self.assertEqual(res_cu["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", res_cu["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertEqual(json.loads(rp_conc_unl.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 5. Deterministic pending receipt validation in _discover_pending_receipt_candidates
            #    and direct apply: corrupted deterministic receipt is never queued, blocks both A and B,
            #    allows unrelated C, and valid receipt resumes cleanly.
            sub_p2 = archive / "p2_det"
            sub_p2.mkdir(parents=True, exist_ok=True)
            target_a.write_bytes(orig_target_a)
            temp_a.write_bytes(orig_temp_a)
            os.utime(temp_a, ns=(old_ns, old_ns))
            det_a = pfr._deterministic_receipt_path(sub_p2, temp_a)
            with patch.object(pfr.os, "unlink", side_effect=OSError("simulated unlink interrupt")):
                res_int = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=det_a,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_int["status"], "blocked")
            valid_det_raw = det_a.read_text(encoding="utf-8")
            corrupted = json.loads(valid_det_raw)
            corrupted["binding_protection"]["binding_id"] = bid_b
            corrupted["binding_protection"]["state_filename"] = pfr._binding_state_filename(bid_b)
            det_a.write_text(json.dumps(corrupted, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            disc = pfr._discover_pending_receipt_candidates(
                sub_p2,
                root,
                discovered_temp_paths={temp_a, temp_b, temp_c},
            )
            self.assertEqual(disc["pending_candidates"], [])
            self.assertIn(target_a.resolve(strict=False), disc["unresolved_target_keys"])
            self.assertIn(target_b.resolve(strict=False), disc["unresolved_target_keys"])
            self.assertNotIn(target_c.resolve(strict=False), disc["unresolved_target_keys"])

            res_b = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_b,
                receipt_path=sub_p2 / "b.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
            )
            self.assertEqual(res_b["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b["blocking_reasons"])
            self.assertEqual(target_b.read_bytes(), orig_target_b)

            res_c = pfr.apply_paper_outbox_temp_reconciliation(
                temp_c,
                target_c,
                receipt_path=sub_p2 / "c.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
            )
            self.assertEqual(res_c["status"], "reconciled")
            self.assertFalse(temp_c.exists())

            det_a.write_text(valid_det_raw, encoding="utf-8")
            disc_ok = pfr._discover_pending_receipt_candidates(
                sub_p2,
                root,
                discovered_temp_paths={temp_a, temp_b},
            )
            self.assertEqual(len(disc_ok["pending_candidates"]), 1)
            self.assertEqual(disc_ok["unresolved_results"], [])

            res_a = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=det_a,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
            )
            self.assertEqual(res_a["status"], "reconciled")
            self.assertFalse(temp_a.exists())

    def test_pr9532_r18_direct_service_archive_lock_final_recheck_aliases_and_unhashable_enums(self) -> None:
        from copy import deepcopy
        from unittest.mock import patch
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr
        from services.foundation.reliable_delivery import atomic_write_guard

        self.assertFalse(hasattr(pfr, "_snapshot_archive_dir_fast"))
        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_pair(root: Path, bid: str) -> tuple[Path, Path, bytes, bytes]:
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.11223344.tmp"
            ev1 = self._make_event_record(note=f"{bid}-1")
            st1 = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note=f"{bid}-2", prior=st1["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            return (temp, target, target.read_bytes(), temp.read_bytes())

        def _swap_bytes(dst: Path, data: bytes, *, mtime_ns: Optional[int] = None) -> None:
            swp = dst.parent / f".swap-{uuid.uuid4().hex}"
            swp.write_bytes(data)
            if mtime_ns is not None:
                os.utime(swp, ns=(mtime_ns, mtime_ns))
            os.replace(swp, dst)

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as arch_d:
            root = Path(state_d)
            archive = Path(arch_d)
            bid_a = "retired-r18-svc-a"
            bid_b = "retired-r18-svc-b"
            retired_desired = {
                "bindings": [],
                "excluded": [
                    _make_binding(bid_a, status="retired"),
                    _make_binding(bid_b, status="retired"),
                ],
            }
            fleet_empty = {"workers": []}

            # 1. Post-_stat_archive_dir_bounded swaps of target, staging, temp, receipt, lock (initial & retry).
            for phase in ("fresh_replace", "fresh_unlink", "resume_unlink"):
                for target_obj, expected_code in (
                    (("target", "stat_changed_before_replace"), ("staging", "staging_changed_before_replace"), ("temp", "stat_changed_before_replace"), ("receipt", "receipt_path_conflict"), ("lock", "target_lock_changed"))
                    if phase == "fresh_replace"
                    else (("temp", "temp_changed_before_unlink"), ("target", "target_changed_before_unlink"), ("receipt", "receipt_changed_before_unlink"), ("lock", "target_lock_changed"))
                ):
                    for use_retry in (False, True):
                        sub_s = root / f"{phase}_{target_obj}_{'retry' if use_retry else 'init'}"
                        sub_s.mkdir(parents=True, exist_ok=True)
                        sub_a = archive / f"{phase}_{target_obj}_{'retry' if use_retry else 'init'}"
                        sub_a.mkdir(parents=True, exist_ok=True)
                        temp_a, target_a, orig_target_a, orig_temp_a = _make_pair(sub_s, bid_a)
                        lock_file = target_a.with_name(f".{target_a.name}.lock")
                        lock_file.write_text("", encoding="utf-8")
                        rp = sub_a / "manual.json"
                        if phase == "resume_unlink":
                            with patch.object(pfr.os, "unlink", side_effect=OSError("interrupt")):
                                res_i = pfr.apply_paper_outbox_temp_reconciliation(
                                    temp_a,
                                    target_a,
                                    receipt_path=rp,
                                    operator_authorization="op-auth",
                                    now_ns=now_ns,
                                    desired_state=retired_desired,
                                    fleet_state=fleet_empty,
                                )
                            self.assertEqual(res_i["status"], "blocked")
                        (sub_a / "z.json").write_text("{}", encoding="utf-8")
                        real_stat_arch = pfr._stat_archive_dir_bounded
                        real_refresh = pfr._refresh_binding_protection
                        st = {"dropped": False, "stat_hits": 0, "swapped": False}

                        def _in_gate(
                            _phase: str = phase,
                            _s: Path = sub_s,
                            _t: Path = target_a,
                            _r: Path = rp,
                        ) -> bool:
                            if _phase == "fresh_replace":
                                return (not _r.exists()) and any(
                                    p.name.startswith(f".{_t.name}.") and p.name.endswith(".tmp")
                                    for p in _s.iterdir()
                                )
                            return _r.exists()

                        def _wrap_refresh(
                            tgt_name: str,
                            provider: Any,
                            _st: Dict[str, Any] = st,
                            _sa: Path = sub_a,
                            _ur: bool = use_retry,
                            _ig: Any = _in_gate,
                            _rr: Any = real_refresh,
                        ) -> Any:
                            res = _rr(tgt_name, provider)
                            if _ur and not _st["dropped"] and _ig():
                                _st["dropped"] = True
                                (_sa / "benign.json").write_text("{}", encoding="utf-8")
                            return res

                        def _wrap_stat(
                            arch: Path,
                            *args: Any,
                            _st: Dict[str, Any] = st,
                            _ur: bool = use_retry,
                            _obj: str = target_obj,
                            _s: Path = sub_s,
                            _t: Path = target_a,
                            _tmp: Path = temp_a,
                            _r: Path = rp,
                            _lk: Path = lock_file,
                            _ot: bytes = orig_target_a,
                            _otmp: bytes = orig_temp_a,
                            _ig: Any = _in_gate,
                            _rs: Any = real_stat_arch,
                            **kwargs: Any,
                        ) -> tuple[Any, ...]:
                            res = _rs(arch, *args, **kwargs)
                            if _ig() and (not _ur or _st["dropped"]):
                                _st["stat_hits"] += 1
                                if _st["stat_hits"] == 2 and not _st["swapped"]:
                                    _st["swapped"] = True
                                    if _obj == "target":
                                        _swap_bytes(_t, _ot)
                                    elif _obj == "temp":
                                        _swap_bytes(_tmp, _otmp, mtime_ns=old_ns)
                                    elif _obj == "staging":
                                        stg = next(
                                            p
                                            for p in _s.iterdir()
                                            if p.name.startswith(f".{_t.name}.") and p.name.endswith(".tmp")
                                        )
                                        _swap_bytes(stg, stg.read_bytes())
                                    elif _obj == "receipt":
                                        if _r.exists():
                                            _swap_bytes(_r, _r.read_bytes())
                                        else:
                                            _r.write_text("{}", encoding="utf-8")
                                    elif _obj == "lock":
                                        _swap_bytes(_lk, b"")
                            return res

                        with (
                            patch.object(pfr, "_refresh_binding_protection", side_effect=_wrap_refresh),
                            patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_wrap_stat),
                        ):
                            res = pfr.apply_paper_outbox_temp_reconciliation(
                                temp_a,
                                target_a,
                                receipt_path=rp,
                                operator_authorization="op-auth",
                                now_ns=now_ns,
                                desired_state=retired_desired,
                                fleet_state=fleet_empty,
                                protection_state_provider=lambda: {
                                    "desired_state": retired_desired,
                                    "fleet_state": fleet_empty,
                                },
                            )
                        label = f"{phase}:{target_obj}:retry={use_retry}"
                        self.assertTrue(st["swapped"], label)
                        self.assertEqual(res["status"], "blocked", label)
                        self.assertIn(expected_code, res["blocking_reasons"], label)
                        self.assertTrue(temp_a.exists(), label)

            # 2. _archive_dir_guard contention fails closed on fresh apply, resume apply, and missing-temp finalize.
            sub_lk_s = root / "arch_lock_s"
            sub_lk_s.mkdir(parents=True, exist_ok=True)
            sub_lk_a = archive / "arch_lock_a"
            sub_lk_a.mkdir(parents=True, exist_ok=True)
            temp_l, target_l, orig_target_l, orig_temp_l = _make_pair(sub_lk_s, bid_a)
            rp_l = sub_lk_a / "manual.json"
            with atomic_write_guard(rp_l, blocking=True) as held:
                self.assertTrue(held)
                res_lk_fresh = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_l,
                    target_l,
                    receipt_path=rp_l,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_lk_fresh["status"], "blocked")
            self.assertIn("archive_lock_contended", res_lk_fresh["blocking_reasons"])
            self.assertEqual(target_l.read_bytes(), orig_target_l)
            self.assertEqual(temp_l.read_bytes(), orig_temp_l)

            with patch.object(pfr.os, "unlink", side_effect=OSError("interrupt")):
                res_int_l = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_l,
                    target_l,
                    receipt_path=rp_l,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_int_l["status"], "blocked")
            with atomic_write_guard(rp_l, blocking=True) as held:
                self.assertTrue(held)
                res_lk_res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_l,
                    target_l,
                    receipt_path=rp_l,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_lk_res["status"], "blocked")
            self.assertIn("archive_lock_contended", res_lk_res["blocking_reasons"])
            self.assertTrue(temp_l.exists())

            temp_l.unlink()
            with atomic_write_guard(rp_l, blocking=True) as held:
                self.assertTrue(held)
                res_lk_miss = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_l,
                    target_l,
                    receipt_path=rp_l,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_lk_miss["status"], "blocked")
            self.assertIn("archive_lock_contended", res_lk_miss["blocking_reasons"])
            self.assertEqual(json.loads(rp_l.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. _validate_reconciliation_receipt rejects alias contradictions and unhashable enum values.
            base_rec = json.loads(rp_l.read_text(encoding="utf-8"))
            ok_base, err_base = pfr._validate_reconciliation_receipt(
                base_rec,
                temp_path=temp_l,
                target_path=target_l,
                allowed_unlink_statuses={"pending_unlink"},
            )
            self.assertTrue(ok_base, err_base)

            agreeing = deepcopy(base_rec)
            agreed_sf = pfr._binding_state_filename(bid_a)
            agreeing["binding_protection"]["runtime_binding_id"] = bid_a
            agreeing["binding_protection"]["metadata"] = {
                "binding_id": bid_a,
                "runtime_binding_id": bid_a,
                "state_filename": agreed_sf,
            }
            agreeing["binding_id"] = bid_a
            agreeing["runtime_binding_id"] = bid_a
            agreeing["state_filename"] = agreed_sf
            ok_agree, err_agree = pfr._validate_reconciliation_receipt(
                agreeing,
                temp_path=temp_l,
                target_path=target_l,
                allowed_unlink_statuses={"pending_unlink"},
            )
            self.assertTrue(ok_agree, err_agree)

            sf_b = pfr._binding_state_filename(bid_b)
            for label, mut in (
                ("bp_rbid", lambda d: d["binding_protection"].__setitem__("runtime_binding_id", bid_b)),
                ("bp_sf_non_str", lambda d: d["binding_protection"].__setitem__("state_filename", [agreed_sf])),
                ("top_bid", lambda d: d.__setitem__("binding_id", bid_b)),
                ("top_rbid", lambda d: d.__setitem__("runtime_binding_id", bid_b)),
                ("top_sf", lambda d: d.__setitem__("state_filename", sf_b)),
                ("meta_bid", lambda d: d["binding_protection"].setdefault("metadata", {}).__setitem__("binding_id", bid_b)),
                ("meta_rbid", lambda d: d["binding_protection"].setdefault("metadata", {}).__setitem__("runtime_binding_id", bid_b)),
                ("meta_sf", lambda d: d["binding_protection"].setdefault("metadata", {}).__setitem__("state_filename", sf_b)),
                ("action_list", lambda d: d.__setitem__("action", [])),
                ("action_dict", lambda d: d.__setitem__("action", {})),
                ("unlink_list", lambda d: d.__setitem__("unlink_status", [])),
                ("unlink_dict", lambda d: d.__setitem__("unlink_status", {})),
                ("bp_status_list", lambda d: d["binding_protection"].__setitem__("status", [])),
                ("bp_status_dict", lambda d: d["binding_protection"].__setitem__("status", {})),
            ):
                bad = deepcopy(base_rec)
                mut(bad)
                ok_bad, _ = pfr._validate_reconciliation_receipt(
                    bad,
                    temp_path=temp_l,
                    target_path=target_l,
                    allowed_unlink_statuses={"pending_unlink"},
                )
                self.assertFalse(ok_bad, label)

    def test_pr9532_r19_direct_service_source_identities_receipt_metadata_and_huge_age(self) -> None:
        from copy import deepcopy
        import hashlib
        from unittest.mock import patch
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_pair(pair_root: Path, bid: str, *, identical: bool = False) -> tuple[Path, Path, bytes, bytes]:
            target = pair_root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = pair_root / f"{target.name}.11223344.tmp"
            ev1 = self._make_event_record(note=f"{bid}-1")
            st1 = self._seed_outbox(target, [ev1])
            if identical:
                self._seed_outbox(temp, [ev1])
            else:
                ev2 = self._make_event_record(note=f"{bid}-2", prior=st1["pending"][0])
                self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            return (temp, target, target.read_bytes(), temp.read_bytes())

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            bid = "rb-r19-direct"
            temp, target, raw_target, raw_temp = _make_pair(root, bid, identical=True)
            desired_ok = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet_ok = {"workers": []}
            src_file = meta / "desired.json"
            src_file.write_text(json.dumps(desired_ok), encoding="utf-8")

            # 1. Source identity helpers: regular, symlink-to-regular, missing, mid-read drift.
            parsed, ident, err = pfr._read_json_file_checked(src_file)
            self.assertIsNone(err)
            self.assertEqual(parsed, desired_ok)
            self.assertIsNotNone(ident)
            self.assertEqual(
                pfr._verify_protection_source_file_identities({"desired_state": (src_file, ident)}),
                (True, None),
            )
            sym_file = meta / "desired-link.json"
            sym_file.symlink_to(src_file)
            sym_parsed, sym_ident, sym_err = pfr._read_json_file_checked(sym_file)
            self.assertIsNone(sym_err)
            self.assertEqual(sym_parsed, desired_ok)
            self.assertEqual(
                pfr._verify_protection_source_file_identities({"desired_state": (sym_file, sym_ident)}),
                (True, None),
            )
            missing_id = pfr._stat_protection_source_file_identity(meta / "absent.json")
            self.assertIsNone(missing_id)
            ok_miss, _err_miss = pfr._verify_protection_source_file_identities(
                {"desired_state": (meta / "absent.json", ident)}
            )
            self.assertFalse(ok_miss)
            ok_bad_entry, _err_bad = pfr._verify_protection_source_file_identities(
                {"desired_state": "malformed"}
            )
            self.assertFalse(ok_bad_entry)

            # Atomically replace src_file -> identity check fails closed.
            tmp_replace = meta / "desired.new.json"
            tmp_replace.write_text(
                json.dumps({"bindings": [], "excluded": [_make_binding(bid, status="paused")]}),
                encoding="utf-8",
            )
            os.replace(tmp_replace, src_file)
            ok_drift, drift_msg = pfr._verify_protection_source_file_identities(
                {"desired_state": (src_file, ident)}
            )
            self.assertFalse(ok_drift)
            self.assertIn("changed", drift_msg or "")

            # Restore retired src_file for direct apply tests.
            src_file.write_text(json.dumps(desired_ok), encoding="utf-8")

            # 2. Direct apply: source identity drift at pre-replace, pre-unlink, and resume.
            for mode in ("replace", "unlink", "resume"):
                with self.subTest(f"direct_apply_drift_{mode}"):
                    case_root = meta / f"state-{mode}"
                    case_root.mkdir(parents=True, exist_ok=True)
                    case_arch = meta / f"arch-{mode}"
                    case_temp, case_target, c_raw_target, c_raw_temp = _make_pair(case_root, bid)
                    case_rcpt = case_arch / "direct.receipt.json"
                    case_src = meta / f"src-{mode}.json"
                    case_src.write_text(json.dumps(desired_ok), encoding="utf-8")
                    orig_id = pfr._stat_protection_source_file_identity(case_src)
                    self.assertIsNotNone(orig_id)

                    if mode == "resume":
                        with patch.object(
                            pfr,
                            "_verify_pre_unlink_state",
                            side_effect=RuntimeError("pause_for_resume"),
                        ):
                            with self.assertRaisesRegex(RuntimeError, "pause_for_resume"):
                                pfr.apply_paper_outbox_temp_reconciliation(
                                    case_temp,
                                    case_target,
                                    receipt_path=case_rcpt,
                                    operator_authorization="op-auth-r19",
                                    now_ns=now_ns,
                                    desired_state=desired_ok,
                                    fleet_state=fleet_ok,
                                )
                        self.assertTrue(case_rcpt.exists())

                    call_state = {"n": 0}

                    def _drift_provider():
                        call_state["n"] += 1
                        cur_id = pfr._stat_protection_source_file_identity(case_src)
                        if (mode == "replace" and call_state["n"] == 2) or (
                            mode == "unlink" and call_state["n"] == 3
                        ) or (mode == "resume" and call_state["n"] == 2):
                            tmp_d = case_src.with_name(f".{case_src.name}.new")
                            tmp_d.write_text(
                                json.dumps({"bindings": [], "excluded": [_make_binding(bid, status="paused")]}),
                                encoding="utf-8",
                            )
                            os.replace(tmp_d, case_src)
                        return {
                            "desired_state": desired_ok,
                            "fleet_state": fleet_ok,
                            "retirement_proof": None,
                            "errors": [],
                            "source_file_identities": {"desired_state": (case_src, cur_id)},
                        }

                    res = pfr.apply_paper_outbox_temp_reconciliation(
                        case_temp,
                        case_target,
                        receipt_path=case_rcpt,
                        operator_authorization="op-auth-r19",
                        now_ns=now_ns,
                        desired_state=desired_ok,
                        fleet_state=fleet_ok,
                        protection_state_provider=_drift_provider,
                    )
                    self.assertEqual(res["status"], "blocked", mode)
                    self.assertIn("protection_source_drifted", res["blocking_reasons"], mode)
                    self.assertEqual(case_temp.read_bytes(), c_raw_temp, mode)
                    if mode == "replace":
                        self.assertEqual(case_target.read_bytes(), c_raw_target, mode)
                        self.assertFalse(case_rcpt.exists(), mode)
                    else:
                        self.assertEqual(
                            json.loads(case_rcpt.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                            mode,
                        )

            # 3. _validate_reconciliation_receipt retired flags, metadata tenant agreement,
            #    and huge JSON integer age_seconds=10**400.
            ev1_id = json.loads(raw_target.decode("utf-8"))["pending"][0]["event_id"]
            base_rec = {
                "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                "operator_authorization": "op-auth-r19",
                "reconciled_at": "2026-12-30T00:00:00Z",
                "action": "unlink_only_identical",
                "temp_path": str(temp.resolve()),
                "target_path": str(target.resolve()),
                "tenant_id": "default",
                "age_seconds": 90000.0,
                "unlink_status": "pending_unlink",
                "unlinked_at": None,
                "binding_protection": {
                    "eligible": True,
                    "status": "verified_retired",
                    "binding_id": bid,
                    "tenant_id": "default",
                    "metadata": {"tenant_id": "default", "retired": True, "live": False},
                },
                "temp_before": {"bytes": len(raw_temp), "sha256": hashlib.sha256(raw_temp).hexdigest()},
                "target_before": {"bytes": len(raw_target), "sha256": hashlib.sha256(raw_target).hexdigest()},
                "target_after": {
                    "bytes": len(raw_target),
                    "sha256": hashlib.sha256(raw_target).hexdigest(),
                    "pending_count": 1,
                },
                "event_summary": {
                    "temp_pending_count": 1,
                    "target_pending_count": 1,
                    "already_in_target_count": 1,
                    "already_applied_in_telemetry_count": 0,
                    "already_applied_by_proof_count": 0,
                    "merged_count": 0,
                    "blocked_count": 0,
                    "already_in_target_event_ids": [ev1_id],
                    "already_applied_event_ids": [],
                    "merged_event_ids": [],
                    "proof_refs": {},
                },
            }
            ok_ctrl, err_ctrl = pfr._validate_reconciliation_receipt(
                base_rec,
                temp_path=temp,
                target_path=target,
                allowed_unlink_statuses={"pending_unlink"},
            )
            self.assertTrue(ok_ctrl, err_ctrl)

            for label, fn in (
                ("bp_live_true", lambda r: r["binding_protection"].__setitem__("live", True)),
                ("bp_paused_true", lambda r: r["binding_protection"].__setitem__("paused", True)),
                ("bp_retired_false", lambda r: r["binding_protection"].__setitem__("retired", False)),
                ("bp_binding_status_active", lambda r: r["binding_protection"].__setitem__("binding_status", "active")),
                ("rec_live_true", lambda r: r.__setitem__("live", True)),
                ("rec_meta_live_true", lambda r: r.__setitem__("metadata", {"live": True})),
                ("bp_meta_tenant_other", lambda r: r["binding_protection"]["metadata"].__setitem__("tenant_id", "other")),
                ("bp_pe_tenant_other", lambda r: r["binding_protection"].__setitem__("policy_envelope", {"tenant_id": "other"})),
                ("rec_meta_tenant_other", lambda r: r.__setitem__("metadata", {"tenant_id": "other"})),
                ("rec_lookup_tenant_other", lambda r: r.__setitem__("lookup_tenant_id", "other")),
                ("bp_meta_tenant_null", lambda r: r["binding_protection"]["metadata"].__setitem__("tenant_id", None)),
                ("huge_age_10e400", lambda r: r.__setitem__("age_seconds", 10**400)),
                ("neg_age", lambda r: r.__setitem__("age_seconds", -1)),
                ("bool_age", lambda r: r.__setitem__("age_seconds", True)),
            ):
                bad_rec = deepcopy(base_rec)
                fn(bad_rec)
                ok_bad, bad_err = pfr._validate_reconciliation_receipt(
                    bad_rec,
                    temp_path=temp,
                    target_path=target,
                    allowed_unlink_statuses={"pending_unlink"},
                )
                self.assertFalse(ok_bad, label)
                self.assertIsNotNone(bad_err, label)

            # _discover_pending_receipt_candidates rejects huge age_seconds=10**400 without OverflowError.
            archive.mkdir(parents=True, exist_ok=True)
            det_huge = pfr._deterministic_receipt_path(archive, temp)
            huge_rec = deepcopy(base_rec)
            huge_rec["age_seconds"] = 10**400
            det_huge.write_text(json.dumps(huge_rec), encoding="utf-8")
            discovered = pfr._discover_pending_receipt_candidates(
                archive,
                root,
                discovered_temp_paths={temp},
            )
            self.assertEqual(discovered["pending_candidates"], [])
            self.assertEqual(len(discovered["unresolved_results"]), 1)
            self.assertIn(
                "unresolved_pending_receipt",
                discovered["unresolved_results"][0]["blocking_reasons"],
            )

            # plan_paper_outbox_temp_reconciliation rejects min_age_seconds=10**400 cleanly.
            huge_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                min_age_seconds=10**400,
                now_ns=now_ns,
                desired_state=desired_ok,
                fleet_state=fleet_ok,
            )
            self.assertFalse(huge_plan["eligible_for_apply"])
            self.assertIn("invalid_min_age_seconds", huge_plan["blocking_reasons"])

    def test_pr9532_r20_direct_service_parent_symlink_and_applied_proof_drift(self) -> None:
        from unittest.mock import patch
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_pair(pair_root: Path, bid: str) -> tuple[Path, Path, bytes, bytes, str]:
            target = pair_root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = pair_root / f"{target.name}.11223344.tmp"
            ev1 = self._make_event_record(note=f"{bid}-1")
            st1 = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note=f"{bid}-2", prior=st1["pending"][0])
            st2 = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            return (temp, target, target.read_bytes(), temp.read_bytes(), st2["pending"][1]["event_id"])

        def _swap_dir_symlink(link_path: Path, target_dir: Path) -> None:
            tmp_link = link_path.with_name(f".{link_path.name}.{os.getpid()}.lnk")
            tmp_link.symlink_to(target_dir)
            os.replace(tmp_link, link_path)

        with tempfile.TemporaryDirectory() as meta_d:
            meta = Path(meta_d)
            bid = "rb-r20-direct"
            desired_ok = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet_ok = {"workers": []}

            # 1. Parent symlink swap detected even when leaf file is hardlinked across both directories.
            dir_a = meta / "dir-a"
            dir_b = meta / "dir-b"
            dir_a.mkdir()
            dir_b.mkdir()
            leaf_a = dir_a / "desired.json"
            leaf_a.write_text(json.dumps(desired_ok), encoding="utf-8")
            leaf_b = dir_b / "desired.json"
            os.link(leaf_a, leaf_b)
            sym_dir = meta / "current"
            sym_dir.symlink_to(dir_a)
            sym_path = str(sym_dir / "desired.json")

            parsed, ident, err = pfr._read_json_file_checked(sym_path)
            self.assertIsNone(err)
            self.assertEqual(parsed, desired_ok)
            self.assertIsNotNone(ident)
            assert ident is not None
            self.assertEqual(len(ident), 3)
            self.assertEqual(
                pfr._verify_protection_source_file_identities({"desired_state": (sym_path, ident)}),
                (True, None),
            )
            _swap_dir_symlink(sym_dir, dir_b)
            ok_after_swap, swap_err = pfr._verify_protection_source_file_identities(
                {"desired_state": (sym_path, ident)}
            )
            self.assertFalse(ok_after_swap)
            self.assertIn("changed", swap_err or "")

            # 2. _verify_applied_event_checker_sources detects drifted proof file identity.
            proof_dir_a = meta / "proof-a"
            proof_dir_b = meta / "proof-b"
            proof_dir_a.mkdir()
            proof_dir_b.mkdir()
            proof_a = proof_dir_a / "applied.json"
            proof_a.write_text(json.dumps({"complete": True, "events": []}), encoding="utf-8")
            proof_b = proof_dir_b / "applied.json"
            os.link(proof_a, proof_b)
            proof_link = meta / "proof-current"
            proof_link.symlink_to(proof_dir_a)
            proof_str = str(proof_link / "applied.json")
            _p_data, proof_id, proof_err = pfr._read_json_file_checked(proof_str)
            self.assertIsNone(proof_err)

            def _dummy_checker(_rec):
                return {"status": "not_found"}

            _dummy_checker.source_file_identities = {"applied_events": (proof_str, proof_id)}
            self.assertEqual(pfr._verify_applied_event_checker_sources(_dummy_checker), (True, None))
            _swap_dir_symlink(proof_link, proof_dir_b)
            ok_chk, chk_err = pfr._verify_applied_event_checker_sources(_dummy_checker)
            self.assertFalse(ok_chk)
            self.assertIn("changed", chk_err or "")

            # 3. plan_paper_outbox_temp_reconciliation catches proof drift even when not_found.
            plan_root = meta / "state-plan"
            plan_root.mkdir()
            p_temp, p_target, _p_raw_t, _p_raw_tmp, _p_ev2 = _make_pair(plan_root, bid)
            plan_proof = meta / "plan-proof.json"
            plan_proof.write_text(json.dumps({"complete": True, "events": []}), encoding="utf-8")
            _, plan_proof_id, _ = pfr._read_json_file_checked(plan_proof)

            def _drifting_plan_checker(_rec):
                tmp_p = plan_proof.with_name(".plan-proof.new")
                tmp_p.write_text(json.dumps({"complete": True, "events": [{"x": 1}]}), encoding="utf-8")
                os.replace(tmp_p, plan_proof)
                return {"status": "not_found"}

            _drifting_plan_checker.source_file_identities = {"applied_events": (str(plan_proof), plan_proof_id)}
            drift_plan = pfr.plan_paper_outbox_temp_reconciliation(
                p_temp,
                p_target,
                now_ns=now_ns,
                desired_state=desired_ok,
                fleet_state=fleet_ok,
                applied_event_checker=_drifting_plan_checker,
            )
            self.assertFalse(drift_plan["eligible_for_apply"])
            self.assertIn("applied_events_source_drifted", drift_plan["blocking_reasons"])

            # 4. Direct apply with protection_state_provider=None catches applied_events_source_drifted
            #    at pre_receipt, pre_replace, pre_unlink, and resume_pre_unlink.
            for mode in ("pre_receipt", "pre_replace", "pre_unlink", "resume_pre_unlink"):
                with self.subTest(f"direct_apply_proof_drift_{mode}"):
                    c_root = meta / f"state-{mode}"
                    c_root.mkdir()
                    c_arch = meta / f"arch-{mode}"
                    c_temp, c_target, c_raw_target, c_raw_temp, c_ev2 = _make_pair(c_root, bid)
                    c_rcpt = c_arch / f"{mode}.receipt.json"
                    c_proof = meta / f"proof-{mode}.json"
                    c_proof.write_text(
                        json.dumps({"complete": True, "events": [{"event_id": c_ev2, "applied": True}]}),
                        encoding="utf-8",
                    )
                    _, c_proof_id, _ = pfr._read_json_file_checked(c_proof)
                    fired = {"done": False}

                    def _mutate_proof() -> None:
                        if not fired["done"]:
                            fired["done"] = True
                            tmp_m = c_proof.with_name(f".{c_proof.name}.new")
                            tmp_m.write_text(json.dumps({"complete": True, "events": []}), encoding="utf-8")
                            os.replace(tmp_m, c_proof)

                    def _make_checker(action_applied: bool):
                        def _chk(rec):
                            if action_applied:
                                return {
                                    "status": "applied",
                                    "source": "applied_events_file",
                                    "proof_ref": f"applied_events_file:{rec['event_id']}",
                                    "event": {"event_id": rec["event_id"], "applied": True},
                                }
                            return {"status": "not_found"}

                        _chk.source_file_identities = {"applied_events": (str(c_proof), c_proof_id)}
                        return _chk

                    if mode == "resume_pre_unlink":
                        with patch.object(
                            pfr,
                            "_verify_pre_unlink_state",
                            side_effect=RuntimeError("pause_for_resume"),
                        ):
                            with self.assertRaisesRegex(RuntimeError, "pause_for_resume"):
                                pfr.apply_paper_outbox_temp_reconciliation(
                                    c_temp,
                                    c_target,
                                    receipt_path=c_rcpt,
                                    operator_authorization="op-auth-r20",
                                    now_ns=now_ns,
                                    desired_state=desired_ok,
                                    fleet_state=fleet_ok,
                                    applied_event_checker=_make_checker(True),
                                )
                        self.assertTrue(c_rcpt.exists())

                    real_stat_arch = pfr._stat_archive_dir_bounded

                    def _hook_pre_unlink() -> None:
                        if mode in ("pre_unlink", "resume_pre_unlink"):
                            _mutate_proof()

                    def _hook_stat_arch(arch_dir: Path, **kwargs: Any):
                        if mode == "pre_receipt" and not fired["done"]:
                            _mutate_proof()
                        elif mode == "pre_replace" and not fired["done"]:
                            if any(
                                p.name.startswith(f".{c_target.name}.") and p.name.endswith(".tmp")
                                for p in c_root.iterdir()
                            ):
                                _mutate_proof()
                        return real_stat_arch(arch_dir, **kwargs)

                    with patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_hook_stat_arch):
                        res = pfr.apply_paper_outbox_temp_reconciliation(
                            c_temp,
                            c_target,
                            receipt_path=c_rcpt,
                            operator_authorization="op-auth-r20",
                            now_ns=now_ns,
                            desired_state=desired_ok,
                            fleet_state=fleet_ok,
                            applied_event_checker=_make_checker(mode != "pre_replace"),
                            _before_unlink_hook=_hook_pre_unlink if mode in ("pre_unlink", "resume_pre_unlink") else None,
                        )
                    self.assertTrue(fired["done"], mode)
                    self.assertEqual(res["status"], "blocked", mode)
                    self.assertIn("applied_events_source_drifted", res["blocking_reasons"], mode)
                    self.assertEqual(c_temp.read_bytes(), c_raw_temp, mode)
                    if mode in ("pre_receipt", "pre_replace"):
                        self.assertEqual(c_target.read_bytes(), c_raw_target, mode)
                        self.assertFalse(c_rcpt.exists(), mode)
                    else:
                        self.assertEqual(
                            json.loads(c_rcpt.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                            mode,
                        )

    def test_pr9532_r21_direct_service_binding_id_trimming_aliases_and_type_hints(self) -> None:
        import inspect
        from services.paper_fleet_reconciler import paper_fleet_reconciler as pfr

        # Minor: typing.get_type_hints must resolve cleanly for apply_paper_outbox_temp_reconciliation
        # and every function defined in paper_fleet_reconciler.
        hints = typing.get_type_hints(pfr.apply_paper_outbox_temp_reconciliation)
        self.assertIn("temp_path", hints)
        for name, obj in inspect.getmembers(pfr, inspect.isfunction):
            if obj.__module__ == pfr.__name__:
                with self.subTest(type_hints=name):
                    typing.get_type_hints(obj)

        bid = "rb-9517-direct"
        sf = pfr._binding_state_filename(bid)
        target_name = f"{sf}.lifecycle-outbox.json"

        # Direct helper checks: no stripping allowed.
        for bad_bid in (f"{bid} ", f" {bid}", "\t" + bid, bid + "\n", "", "   ", 123):
            got, err = pfr._extract_snapshot_binding_id(
                {"binding_id": bad_bid},
                field_label="test.excluded",
            )
            self.assertIsNone(got, repr(bad_bid))
            self.assertIsNotNone(err, repr(bad_bid))
            mgot, merr = pfr._extract_monitoring_session_binding_id(
                {"binding_id": bad_bid},
                field_label="test.sessions",
            )
            self.assertIsNone(mgot, repr(bad_bid))
            self.assertIsNotNone(merr, repr(bad_bid))

        # Exact alias agreement checks on snapshot and monitoring session extractors.
        for bad_entry in (
            {"binding_id": bid, "runtime_binding_id": f"{bid} "},
            {"binding_id": bid, "state_filename": f" {sf}"},
            {"binding_id": bid, "metadata": {"binding_id": f" {bid}"}},
            {"binding_id": bid, "metadata": {"runtime_binding_id": "rb-other"}},
            {"binding_id": bid, "policy_envelope": {"state_filename": pfr._binding_state_filename("rb-other")}},
        ):
            self.assertIsNone(pfr._extract_snapshot_binding_id(bad_entry, field_label="test")[0], repr(bad_entry))
            self.assertIsNone(
                pfr._extract_monitoring_session_binding_id(bad_entry, field_label="test")[0],
                repr(bad_entry),
            )

        # Positive control with exact agreeing aliases.
        good_entry = {
            "binding_id": bid,
            "runtime_binding_id": bid,
            "state_filename": sf,
            "metadata": {"binding_id": bid, "runtime_binding_id": bid, "state_filename": sf},
            "policy_envelope": {"binding_id": bid, "state_filename": sf},
        }
        self.assertEqual(pfr._extract_snapshot_binding_id(good_entry, field_label="test"), (bid, None))
        self.assertEqual(pfr._extract_monitoring_session_binding_id(good_entry, field_label="test"), (bid, None))

        # _validate_retirement_proof must return proof_bid=None on non-trimmed/invalid alias IDs
        # so classify_outbox_binding_protection never ignores malformed proofs as unrelated.
        for bad_proof in (
            {
                "binding_id": f"{bid} ",
                "status": "retired",
                "deployment_mode": "paper",
                "source": "rm",
                "verified_at": "2026-10-15T00:00:00Z",
            },
            {
                "binding_id": bid,
                "runtime_binding_id": f" {bid}",
                "status": "retired",
                "deployment_mode": "paper",
                "source": "rm",
                "verified_at": "2026-10-15T00:00:00Z",
            },
            {
                "binding_id": bid,
                "metadata": {"binding_id": f"{bid} "},
                "status": "retired",
                "deployment_mode": "paper",
                "source": "rm",
                "verified_at": "2026-10-15T00:00:00Z",
            },
        ):
            ok_rp, proof_bid, rp_err = pfr._validate_retirement_proof(bad_proof, sf)
            self.assertFalse(ok_rp, repr(bad_proof))
            self.assertIsNone(proof_bid, repr(bad_proof))
            self.assertIsNotNone(rp_err, repr(bad_proof))
            prot = pfr.classify_outbox_binding_protection(
                target_name,
                desired_state={"bindings": [], "excluded": [_make_binding(bid, status="retired")]},
                fleet_state={"workers": []},
                retirement_proof=bad_proof,
            )
            self.assertFalse(prot["eligible"], repr(bad_proof))
            self.assertEqual(prot["status"], "contradictory_retirement_proof", repr(bad_proof))

        # Direct plan/apply regressions: initial, pre-replace refresh, and pending_unlink resume.
        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            target = root / target_name
            temp = root / f"{target.name}.abcdef01.tmp"
            ev1 = self._make_event_record(note="base")
            t_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=t_state["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            raw_target = target.read_bytes()
            raw_temp = temp.read_bytes()

            bad_desired = {"bindings": [], "excluded": [_make_binding(f"{bid} ", status="retired")]}
            ok_desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            ok_fleet = {"workers": []}

            plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp_path=temp,
                target_path=target,
                now_ns=now_ns,
                desired_state=bad_desired,
                fleet_state=ok_fleet,
            )
            self.assertEqual(plan["action"], "blocked")
            self.assertEqual(plan["binding_protection"]["status"], "malformed_desired_state")

            init_rcpt = Path(rd) / "init" / "r21.receipt.json"
            init_res = pfr.apply_paper_outbox_temp_reconciliation(
                temp_path=temp,
                target_path=target,
                receipt_path=init_rcpt,
                operator_authorization="op-auth-r21",
                now_ns=now_ns,
                desired_state=bad_desired,
                fleet_state=ok_fleet,
            )
            self.assertEqual(init_res["status"], "blocked")
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertFalse(init_rcpt.exists())

            # Pre-replace refresh returns leading-space binding_id.
            ref_rcpt = Path(rd) / "refresh" / "r21.receipt.json"
            ref_calls = {"n": 0}

            def _refresh_provider() -> Dict[str, Any]:
                ref_calls["n"] += 1
                if ref_calls["n"] >= 2:
                    return {
                        "desired_state": {"bindings": [], "excluded": [_make_binding(f" {bid}", status="retired")]},
                        "fleet_state": ok_fleet,
                    }
                return {"desired_state": ok_desired, "fleet_state": ok_fleet}

            ref_res = pfr.apply_paper_outbox_temp_reconciliation(
                temp_path=temp,
                target_path=target,
                receipt_path=ref_rcpt,
                operator_authorization="op-auth-r21",
                now_ns=now_ns,
                desired_state=ok_desired,
                fleet_state=ok_fleet,
                protection_state_provider=_refresh_provider,
            )
            self.assertGreaterEqual(ref_calls["n"], 2)
            self.assertEqual(ref_res["status"], "blocked")
            self.assertEqual(ref_res["binding_protection"]["status"], "malformed_desired_state")
            self.assertIn("malformed_desired_state", ref_res["blocking_reasons"])
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertFalse(ref_rcpt.exists())

            # pending_unlink resume with leading-space binding_id preserves target, temp, and receipt.
            res_rcpt = Path(rd) / "resume" / "r21.receipt.json"
            with self.assertRaisesRegex(RuntimeError, "pause-r21"):
                pfr.apply_paper_outbox_temp_reconciliation(
                    temp_path=temp,
                    target_path=target,
                    receipt_path=res_rcpt,
                    operator_authorization="op-auth-r21",
                    now_ns=now_ns,
                    desired_state=ok_desired,
                    fleet_state=ok_fleet,
                    _before_unlink_hook=lambda **_kw: (_ for _ in ()).throw(RuntimeError("pause-r21")),
                )
            merged_target = target.read_bytes()
            saved_rcpt = res_rcpt.read_bytes()
            resume_res = pfr.apply_paper_outbox_temp_reconciliation(
                temp_path=temp,
                target_path=target,
                receipt_path=res_rcpt,
                operator_authorization="op-auth-r21",
                now_ns=now_ns,
                desired_state={"bindings": [], "excluded": [_make_binding(f" {bid}", status="retired")]},
                fleet_state=ok_fleet,
            )
            self.assertEqual(resume_res["status"], "blocked")
            self.assertEqual(resume_res["binding_protection"]["status"], "malformed_desired_state")
            self.assertIn("malformed_desired_state", resume_res["blocking_reasons"])
            self.assertEqual(target.read_bytes(), merged_target)
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertEqual(res_rcpt.read_bytes(), saved_rcpt)


if __name__ == "__main__":
    unittest.main()
