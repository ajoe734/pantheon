"""Deterministic offline tests for scripts/reconcile_paper_outbox_temp.py."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
import uuid
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from scripts import reconcile_paper_outbox_temp as cli
from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
from services.paper_fleet_reconciler.paper_fleet_reconciler import (
    OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
    _binding_state_filename,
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
                    eid = self.path[len(prefix):]
                    ev = parent.events.get(eid)
                    if ev is None:
                        self.send_response(404)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b'{"error":"not_found"}')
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
                        ev1_rec2["event_id"]: {
                            "event_id": ev1_rec2["event_id"],
                            "aggregate_id": ev1_rec2["journey_id"],
                            "sequence_no": ev1_rec2["sequence_no"],
                            "correlation_envelope": ev1_rec2["payload"]["correlation_envelope"],
                        },
                        ev2_rec2["event_id"]: {
                            "event_id": ev2_rec2["event_id"],
                            "aggregate_id": ev2_rec2["journey_id"],
                            "sequence_no": ev2_rec2["sequence_no"],
                            "correlation_envelope": ev2_rec2["payload"]["correlation_envelope"],
                        },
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
            conflict_receipt = meta / "conflict.receipt.json"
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
            tampered_receipt = meta / "tampered.receipt.json"
            tampered_receipt.write_text(
                json.dumps(
                    {
                        "schema_version": OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "operator_authorization": OP_AUTH,
                        "reconciled_at": "2026-12-30T06:22:37Z",
                        "action": "merge_and_unlink",
                        "temp_path": str(temp),
                        "target_path": str(target),
                        "age_seconds": HOSTED_AGE_SECONDS,
                        "binding_protection": {"eligible": True, "status": "verified_retired"},
                        "temp_before": {"bytes": len(temp_raw), "sha256": hashlib.sha256(temp_raw).hexdigest()},
                        "target_before": {"bytes": len(target_before_raw), "sha256": hashlib.sha256(target_before_raw).hexdigest()},
                        "target_after": {"bytes": len(target_before_raw), "sha256": hashlib.sha256(target_before_raw).hexdigest(), "pending_count": 1},
                        "event_summary": {"merged_count": 0},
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
            pending_receipt = meta / "crash.receipt.json"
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
                        "binding_protection": {"eligible": True, "status": "verified_retired"},
                        "temp_before": {"bytes": len(temp_raw), "sha256": hashlib.sha256(temp_raw).hexdigest()},
                        "target_before": {"bytes": len(target_before_raw), "sha256": hashlib.sha256(target_before_raw).hexdigest()},
                        "target_after": {"bytes": len(target_after_raw), "sha256": hashlib.sha256(target_after_raw).hexdigest(), "pending_count": 2},
                        "event_summary": {"merged_count": 1},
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


if __name__ == "__main__":
    unittest.main()
