#!/usr/bin/env python3
"""Fail-closed, idempotent, auditable reconciliation CLI for stale paper outbox temps.

Defaults strictly to read-only dry-run mode (zero filesystem writes). Apply mode
requires explicit ``--apply``, non-empty ``--operator-authorization``, and a
receipt path/directory outside ``--state-root``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Set

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from services.foundation.reliable_delivery import (  # noqa: E402
    ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
    extract_stale_temp_target,
)
from services.paper_fleet_reconciler.paper_fleet_reconciler import (  # noqa: E402
    OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
    PaperFleetReconciler,
    _RETIRED_BINDING_STORE_RE,
    _extract_optional_tenant_ids,
    _inspect_receipt,
    _is_path_within,
    _strict_json_loads,
    _validate_paper_scope_fields,
    _validate_reconciliation_receipt,
    _validate_refreshed_protection_binding,
    _validate_strict_tenant_id_value,
    apply_paper_outbox_temp_reconciliation,
    classify_outbox_binding_protection,
    extract_strict_event_tenant_id,
    parse_strict_paper_outbox_file,
    plan_paper_outbox_temp_reconciliation,
    validate_positive_applied_event_proof,
)

DEFAULT_STATE_ROOT = "/data/runtime/paper-performance"
DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0


def _read_token_file(path: str) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


def _resolve_bearer_token(explicit: Optional[str], token_file: Optional[str]) -> Optional[str]:
    if explicit and explicit.strip():
        return explicit.strip()
    if token_file and token_file.strip():
        return _read_token_file(token_file.strip())
    return None


def _http_get_json(
    url: str,
    *,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> tuple[int, Any, Optional[str]]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            raw = resp.read()
            try:
                parsed = _strict_json_loads(raw)
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                return (status, None, f"invalid strict JSON: {exc}")
            return (status, parsed, None)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except Exception as read_exc:  # noqa: BLE001
            return (int(exc.code), None, f"HTTP {exc.code}: {exc.reason} (body read failed: {read_exc})")
        finally:
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
        if not raw:
            return (int(exc.code), None, f"HTTP {exc.code}: {exc.reason} (empty body)")
        try:
            parsed = _strict_json_loads(raw)
        except (UnicodeDecodeError, ValueError, TypeError) as parse_exc:
            return (int(exc.code), None, f"HTTP {exc.code}: {exc.reason} (invalid strict JSON: {parse_exc})")
        return (int(exc.code), parsed, f"HTTP {exc.code}: {exc.reason}")
    except Exception as exc:  # noqa: BLE001
        return (0, None, f"{type(exc).__name__}: {exc}")


def _load_json_file(path: str) -> Any:
    return _strict_json_loads(Path(path).read_bytes())


def _load_desired_state(args: argparse.Namespace) -> tuple[Optional[Mapping[str, Any]], Optional[str]]:
    if args.desired_state_file is not None and args.runtime_manager_url is not None:
        return (
            None,
            "conflicting dual desired-state sources: specify only one of --desired-state-file or --runtime-manager-url",
        )
    if args.desired_state_file is not None:
        if not args.desired_state_file.strip():
            return (None, "--desired-state-file must be non-empty")
        try:
            data = _load_json_file(args.desired_state_file)
        except Exception as exc:  # noqa: BLE001
            return (None, f"failed to load --desired-state-file: {type(exc).__name__}: {exc}")
        if not isinstance(data, Mapping):
            return (None, "--desired-state-file root must be a JSON object")
        return (data, None)
    if args.runtime_manager_url is not None:
        if not args.runtime_manager_url.strip():
            return (None, "--runtime-manager-url must be non-empty")
        try:
            token = _resolve_bearer_token(args.runtime_manager_token, args.runtime_manager_token_file)
        except Exception as exc:  # noqa: BLE001
            return (None, f"failed to read runtime-manager token: {type(exc).__name__}: {exc}")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        base = args.runtime_manager_url.rstrip("/")
        url = f"{base}/api/runtime-fleet/desired-state?stage=paper&include_excluded=true"
        status, data, err = _http_get_json(url, headers=headers, timeout=args.http_timeout_seconds)
        if status != 200 or not isinstance(data, Mapping):
            return (None, f"desired-state HTTP lookup failed ({url}): {err or f'status={status}'}")
        return (data, None)
    return (None, None)


def _load_fleet_state(args: argparse.Namespace) -> tuple[Optional[Mapping[str, Any]], Optional[str]]:
    if args.fleet_state_file is not None and args.reconciler_url is not None:
        return (
            None,
            "conflicting dual fleet-state sources: specify only one of --fleet-state-file or --reconciler-url",
        )
    if args.fleet_state_file is not None:
        if not args.fleet_state_file.strip():
            return (None, "--fleet-state-file must be non-empty")
        try:
            data = _load_json_file(args.fleet_state_file)
        except Exception as exc:  # noqa: BLE001
            return (None, f"failed to load --fleet-state-file: {type(exc).__name__}: {exc}")
        if not isinstance(data, Mapping):
            return (None, "--fleet-state-file root must be a JSON object")
        return (data, None)
    if args.reconciler_url is not None:
        if not args.reconciler_url.strip():
            return (None, "--reconciler-url must be non-empty")
        base = args.reconciler_url.rstrip("/")
        url = f"{base}/api/fleet/state"
        status, data, err = _http_get_json(url, timeout=args.http_timeout_seconds)
        if status != 200 or not isinstance(data, Mapping):
            return (None, f"fleet-state HTTP lookup failed ({url}): {err or f'status={status}'}")
        return (data, None)
    return (None, None)


def _load_retirement_proof(args: argparse.Namespace) -> tuple[Optional[Mapping[str, Any]], Optional[str]]:
    if args.retirement_proof_file is None:
        return (None, None)
    if not args.retirement_proof_file.strip():
        return (None, "--retirement-proof-file must be non-empty")
    try:
        data = _load_json_file(args.retirement_proof_file)
    except Exception as exc:  # noqa: BLE001
        return (None, f"failed to load --retirement-proof-file: {type(exc).__name__}: {exc}")
    if not isinstance(data, Mapping):
        return (None, "--retirement-proof-file root must be a JSON object")
    return (data, None)


def _load_protection_inputs(args: argparse.Namespace) -> Dict[str, Any]:
    desired_state, desired_err = _load_desired_state(args)
    fleet_state, fleet_err = _load_fleet_state(args)
    retirement_proof, proof_err = _load_retirement_proof(args)
    return {
        "desired_state": desired_state,
        "fleet_state": fleet_state,
        "retirement_proof": retirement_proof,
        "errors": [e for e in (desired_err, fleet_err, proof_err) if e],
    }


_APPLIED_FILE_POSITIVE_STATUSES = frozenset(
    {"ok", "healthy", "complete", "completed", "verified", "applied", "accepted", "success", "succeeded", "ready"}
)
_APPLIED_FILE_NEGATIVE_BOOL_KEYS = (
    "failed",
    "partial",
    "truncated",
    "degraded",
    "incomplete",
    "stale",
    "unverified",
    "missing",
    "unavailable",
    "offline",
    "errored",
    "has_more",
    "more_available",
)
_APPLIED_FILE_POSITIVE_BOOL_KEYS = (
    "verified",
    "ok",
    "valid",
    "success",
    "succeeded",
    "applied",
    "found",
    "exists",
    "persisted",
    "committed",
    "completed",
    "ready",
    "healthy",
    "authoritative",
)
_APPLIED_FILE_COUNT_KEYS = ("count", "event_count", "events_count", "total", "total_count")


def _validate_applied_events_health_mapping(
    obj: Mapping[str, Any],
    *,
    label: str,
) -> Optional[str]:
    """Reject failed, partial, truncated, paginated, or non-paper export metadata."""
    for bad_key in ("error", "errors", "failure", "failures", "not_found", "last_error"):
        if bad_key in obj:
            return f"{label} contains {bad_key!r} field"
    for neg_key in _APPLIED_FILE_NEGATIVE_BOOL_KEYS:
        if neg_key in obj and obj[neg_key] is not False:
            return f"{label} has non-false {neg_key!r}: {obj[neg_key]!r}"
    for pos_key in _APPLIED_FILE_POSITIVE_BOOL_KEYS:
        if pos_key in obj and obj[pos_key] is not True:
            return f"{label} has non-true {pos_key!r}: {obj[pos_key]!r}"
    for cursor_key in ("next_cursor", "next_page_token"):
        if cursor_key in obj and obj[cursor_key] not in (None, ""):
            return f"{label} is incomplete (non-empty {cursor_key!r}: {obj[cursor_key]!r})"
    for trunc_key in ("truncated_count", "omitted_count", "dropped_count"):
        if trunc_key in obj:
            val = obj[trunc_key]
            if type(val) is not int or val != 0:
                return f"{label} has non-zero or invalid {trunc_key!r}: {val!r}"
    for status_key in ("status", "health", "state"):
        if status_key in obj:
            raw_status = obj[status_key]
            if not isinstance(raw_status, str) or raw_status not in _APPLIED_FILE_POSITIVE_STATUSES:
                return f"{label} has non-positive {status_key!r}: {raw_status!r}"
    scope_err = _validate_paper_scope_fields(obj, label=label)
    if scope_err is not None:
        return scope_err
    return None


def _validate_applied_events_file_counts(
    raw: Mapping[str, Any],
    *,
    expected_count: Optional[int] = None,
) -> Optional[str]:
    """Validate all supplied count fields at root and root.metadata."""
    sources: List[tuple[Mapping[str, Any], str]] = [(raw, "--applied-events-file root")]
    meta_obj = raw.get("metadata")
    if isinstance(meta_obj, Mapping):
        sources.append((meta_obj, "--applied-events-file root.metadata"))
    seen_counts: List[tuple[str, int]] = []
    for mapping_obj, src_label in sources:
        for count_key in _APPLIED_FILE_COUNT_KEYS:
            if count_key in mapping_obj:
                count_val = mapping_obj[count_key]
                if type(count_val) is not int or count_val < 0:
                    return (
                        f"{src_label} {count_key}={count_val!r} must be a non-negative integer"
                    )
                if expected_count is not None and count_val != expected_count:
                    return (
                        f"{src_label} {count_key}={count_val!r} does not match len(events)={expected_count}"
                    )
                seen_counts.append((f"{src_label}.{count_key}", count_val))
    if len({val for _path, val in seen_counts}) > 1:
        return f"--applied-events-file has conflicting count fields: {seen_counts!r}"
    return None


def _extract_applied_events_file_root_tenants(
    raw: Mapping[str, Any],
) -> tuple[Optional[str], Optional[frozenset[str]], Optional[str]]:
    """Extract and reconcile tenant_id, lookup_tenant_id, metadata tenant, and tenant lists."""
    root_tenant, tid_err = _extract_optional_tenant_ids(
        raw,
        label="--applied-events-file root",
        include_lookup=True,
    )
    if tid_err is not None:
        return (None, None, tid_err)
    meta_obj = raw.get("metadata")
    if "metadata" in raw and meta_obj is not None:
        if not isinstance(meta_obj, Mapping):
            return (None, None, "--applied-events-file root 'metadata' must be a JSON object")
        if "lookup_tenant_id" in meta_obj:
            meta_lookup, meta_lookup_err = _validate_strict_tenant_id_value(
                meta_obj["lookup_tenant_id"],
                label="--applied-events-file root.metadata.lookup_tenant_id",
            )
            if meta_lookup_err is not None or meta_lookup is None:
                return (None, None, meta_lookup_err or "invalid metadata.lookup_tenant_id")
            if root_tenant is not None and meta_lookup != root_tenant:
                return (
                    None,
                    None,
                    f"--applied-events-file root.metadata.lookup_tenant_id {meta_lookup!r} conflicts with {root_tenant!r}",
                )
            root_tenant = meta_lookup
    allowed_sets: List[frozenset[str]] = []
    sources: List[tuple[Mapping[str, Any], str]] = [(raw, "--applied-events-file root")]
    if isinstance(meta_obj, Mapping):
        sources.append((meta_obj, "--applied-events-file root.metadata"))
    for mapping_obj, src_label in sources:
        for tlist_key in ("tenants", "tenant_ids"):
            if tlist_key in mapping_obj:
                tlist = mapping_obj[tlist_key]
                if (
                    not isinstance(tlist, list)
                    or not tlist
                    or any(not isinstance(t, str) or not t.strip() or t != t.strip() for t in tlist)
                ):
                    return (None, None, f"{src_label} has invalid {tlist_key}: {tlist!r}")
                allowed_sets.append(frozenset(tlist))
    intersected: Optional[frozenset[str]] = None
    if allowed_sets:
        acc = allowed_sets[0]
        for s in allowed_sets[1:]:
            acc = acc & s
        if not acc:
            return (None, None, "--applied-events-file root tenant lists have empty intersection")
        if root_tenant is not None and root_tenant not in acc:
            return (
                None,
                None,
                f"--applied-events-file root tenant_id {root_tenant!r} not in allowed tenants {sorted(acc)!r}",
            )
        intersected = acc
    return (root_tenant, intersected, None)


def _extract_applied_events_file_root_binding(
    raw: Mapping[str, Any],
) -> tuple[Optional[str], Optional[str]]:
    """Extract and reconcile binding_id / runtime_binding_id from root and root.metadata."""
    found: List[tuple[str, str]] = []
    sources: List[tuple[Mapping[str, Any], str]] = [(raw, "--applied-events-file root")]
    meta_obj = raw.get("metadata")
    if isinstance(meta_obj, Mapping):
        sources.append((meta_obj, "--applied-events-file root.metadata"))
    for mapping_obj, src_label in sources:
        for bkey in ("binding_id", "runtime_binding_id"):
            if bkey in mapping_obj:
                raw_bid = mapping_obj[bkey]
                if not isinstance(raw_bid, str) or not raw_bid.strip() or raw_bid != raw_bid.strip():
                    return (None, f"{src_label} has invalid {bkey}: {raw_bid!r}")
                found.append((f"{src_label}.{bkey}", raw_bid))
    distinct = {val for _path, val in found}
    if len(distinct) > 1:
        return (None, f"--applied-events-file root has conflicting binding identities: {found!r}")
    return (next(iter(distinct)) if distinct else None, None)


def validate_applied_events_file_root(raw: Mapping[str, Any]) -> tuple[bool, Optional[str]]:
    """Reject failed, contradictory, paginated, non-paper, or malformed applied-events-file roots."""
    health_err = _validate_applied_events_health_mapping(raw, label="--applied-events-file root")
    if health_err is not None:
        return (False, health_err)
    if "complete" in raw:
        if not isinstance(raw["complete"], bool):
            return (False, "--applied-events-file 'complete' must be a boolean")
        if raw["complete"] is False and (
            raw.get("status") in ("complete", "completed")
            or raw.get("state") in ("complete", "completed")
            or raw.get("completed") is True
        ):
            return (False, "--applied-events-file root contradicts completion status with complete=false")
    meta_obj = raw.get("metadata")
    if "metadata" in raw and meta_obj is not None:
        if not isinstance(meta_obj, Mapping):
            return (False, "--applied-events-file root 'metadata' must be a JSON object")
        meta_health_err = _validate_applied_events_health_mapping(
            meta_obj,
            label="--applied-events-file root.metadata",
        )
        if meta_health_err is not None:
            return (False, meta_health_err)
        if "complete" in meta_obj:
            if not isinstance(meta_obj["complete"], bool):
                return (False, "--applied-events-file root.metadata 'complete' must be a boolean")
            if "complete" in raw and meta_obj["complete"] != raw["complete"]:
                return (
                    False,
                    "--applied-events-file root 'complete' conflicts with root.metadata 'complete'",
                )
            if meta_obj["complete"] is False and (
                raw.get("status") in ("complete", "completed")
                or raw.get("state") in ("complete", "completed")
                or raw.get("completed") is True
            ):
                return (
                    False,
                    "--applied-events-file root contradicts completion status with root.metadata.complete=false",
                )
    _root_bid, bid_err = _extract_applied_events_file_root_binding(raw)
    if bid_err is not None:
        return (False, bid_err)
    _root_tid, _root_allowed, t_err = _extract_applied_events_file_root_tenants(raw)
    if t_err is not None:
        return (False, t_err)
    events_field = raw.get("events")
    expected_count = len(events_field) if isinstance(events_field, (list, Mapping)) else None
    count_err = _validate_applied_events_file_counts(raw, expected_count=expected_count)
    if count_err is not None:
        return (False, count_err)
    return (True, None)


def _build_file_applied_checker(
    applied_events_file: str,
    *,
    tenant_id: Optional[str] = None,
) -> tuple[Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]], Optional[str]]:
    if tenant_id is not None and (
        not isinstance(tenant_id, str) or not tenant_id.strip() or tenant_id != tenant_id.strip()
    ):
        return (None, "--telemetry-tenant-id must be a non-empty trimmed string")
    try:
        raw = _load_json_file(applied_events_file)
    except Exception as exc:  # noqa: BLE001
        return (None, f"failed to load --applied-events-file: {type(exc).__name__}: {exc}")

    complete = False
    file_tenant_id: Optional[str] = None
    file_allowed_tenants: Optional[frozenset[str]] = None
    file_binding_id: Optional[str] = None
    events_map: Dict[str, Mapping[str, Any]] = {}

    def _validate_and_register(eid: str, entry: Mapping[str, Any]) -> Optional[str]:
        if eid in events_map:
            return f"--applied-events-file contains duplicate event_id {eid!r}"
        ok_proof, proof_err = validate_positive_applied_event_proof(entry)
        if not ok_proof:
            return f"--applied-events-file entry for {eid!r} is not a valid positive applied proof: {proof_err}"
        entry_tid, entry_tid_err = _extract_optional_tenant_ids(
            entry,
            label=f"--applied-events-file entry {eid!r}",
            include_lookup=True,
        )
        if entry_tid_err is not None:
            return entry_tid_err
        if entry_tid is not None:
            if file_tenant_id is not None and entry_tid != file_tenant_id:
                return (
                    f"--applied-events-file entry {eid!r} tenant_id {entry_tid!r} "
                    f"conflicts with file root tenant_id {file_tenant_id!r}"
                )
            if file_allowed_tenants is not None and entry_tid not in file_allowed_tenants:
                return (
                    f"--applied-events-file entry {eid!r} tenant_id {entry_tid!r} "
                    f"is not in file root allowed tenants {sorted(file_allowed_tenants)!r}"
                )
        if "payload_sha256" in entry:
            psha = entry["payload_sha256"]
            if not isinstance(psha, str) or not psha.strip():
                return f"--applied-events-file entry for {eid!r} has invalid payload_sha256"
        events_map[eid] = entry
        return None

    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, Mapping):
                return (None, "--applied-events-file list entries must be objects")
            raw_eid = entry.get("event_id")
            if not isinstance(raw_eid, str) or not raw_eid.strip():
                return (None, "--applied-events-file entry missing event_id")
            eid = raw_eid.strip()
            err = _validate_and_register(eid, entry)
            if err:
                return (None, err)
    elif isinstance(raw, Mapping):
        ok_root, root_err = validate_applied_events_file_root(raw)
        if not ok_root:
            return (None, root_err or "--applied-events-file root failed validation")
        if "complete" in raw:
            complete = raw["complete"]
        file_binding_id, bid_err = _extract_applied_events_file_root_binding(raw)
        if bid_err is not None:
            return (None, bid_err)
        file_tenant_id, file_allowed_tenants, t_err = _extract_applied_events_file_root_tenants(raw)
        if t_err is not None:
            return (None, t_err)
        if tenant_id is not None:
            if file_tenant_id is not None and tenant_id != file_tenant_id:
                return (
                    None,
                    f"--telemetry-tenant-id {tenant_id!r} conflicts with --applied-events-file tenant_id {file_tenant_id!r}",
                )
            if file_allowed_tenants is not None and tenant_id not in file_allowed_tenants:
                return (
                    None,
                    f"--telemetry-tenant-id {tenant_id!r} is not in --applied-events-file allowed tenants {sorted(file_allowed_tenants)!r}",
                )
        events_field = raw.get("events")
        if isinstance(events_field, Mapping):
            for eid_key, entry in events_field.items():
                if not isinstance(entry, Mapping):
                    return (None, f"--applied-events-file events[{eid_key!r}] must be an object")
                if "event_id" in entry:
                    raw_eid = entry["event_id"]
                    if not isinstance(raw_eid, str) or not raw_eid.strip():
                        return (None, f"--applied-events-file events[{eid_key!r}] has invalid event_id")
                    eid = raw_eid.strip()
                else:
                    eid = str(eid_key).strip()
                if eid != str(eid_key).strip():
                    return (
                        None,
                        f"--applied-events-file key {eid_key!r} mismatches event_id {eid!r}",
                    )
                err = _validate_and_register(eid, entry)
                if err:
                    return (None, err)
        elif isinstance(events_field, list):
            for entry in events_field:
                if not isinstance(entry, Mapping):
                    return (None, "--applied-events-file events entries must be objects")
                raw_eid = entry.get("event_id")
                if not isinstance(raw_eid, str) or not raw_eid.strip():
                    return (None, "--applied-events-file events entry missing event_id")
                eid = raw_eid.strip()
                err = _validate_and_register(eid, entry)
                if err:
                    return (None, err)
        else:
            return (None, "--applied-events-file must contain 'events' object or list")
        count_err = _validate_applied_events_file_counts(raw, expected_count=len(events_map))
        if count_err is not None:
            return (None, count_err)
    else:
        return (None, "--applied-events-file root must be a JSON object or list")

    def _check(record: Mapping[str, Any]) -> Mapping[str, Any]:
        eid = str(record["event_id"])
        payload = record["payload"]
        record_tenant, tid_err = extract_strict_event_tenant_id(payload)
        if tid_err is not None or record_tenant is None:
            return {
                "status": "error",
                "reason": f"pending event tenant_id invalid: {tid_err}",
            }
        if tenant_id is not None and tenant_id != record_tenant:
            return {
                "status": "error",
                "reason": f"lookup tenant_id {tenant_id!r} does not match pending event tenant_id {record_tenant!r}",
            }
        if file_tenant_id is not None and file_tenant_id != record_tenant:
            return {
                "status": "error",
                "reason": f"--applied-events-file tenant_id {file_tenant_id!r} does not match pending event tenant_id {record_tenant!r}",
            }
        if file_allowed_tenants is not None and record_tenant not in file_allowed_tenants:
            return {
                "status": "error",
                "reason": f"pending event tenant_id {record_tenant!r} not in --applied-events-file tenants {sorted(file_allowed_tenants)!r}",
            }
        explicit_proof_tenant = tenant_id if tenant_id is not None else file_tenant_id
        entry = events_map.get(eid)
        if entry is not None:
            payload_keys = frozenset(payload.keys())
            ok_proof, proof_err = validate_positive_applied_event_proof(
                entry,
                payload_keys=payload_keys,
            )
            if not ok_proof:
                return {
                    "status": "error",
                    "reason": f"invalid positive applied proof for {eid!r}: {proof_err}",
                }
            if "proof_ref" in entry and "proof_ref" not in payload_keys:
                raw_pref = entry["proof_ref"]
                if not isinstance(raw_pref, str) or not raw_pref.strip() or raw_pref != raw_pref.strip():
                    return {
                        "status": "error",
                        "reason": f"invalid proof_ref for {eid!r}: {raw_pref!r}",
                    }
                proof_ref = raw_pref
            else:
                proof_ref = f"applied_events_file:{eid}"
            out: Dict[str, Any] = {
                "status": "applied",
                "source": "applied_events_file",
                "proof_ref": proof_ref,
                "event": entry,
            }
            if explicit_proof_tenant is not None:
                out["lookup_tenant_id"] = explicit_proof_tenant
            if file_binding_id is not None:
                out["binding_id"] = file_binding_id
            if "payload_sha256" in entry and "payload_sha256" not in payload_keys:
                out["payload_sha256"] = entry["payload_sha256"]
            return out
        if complete:
            nf_out: Dict[str, Any] = {
                "status": "not_found",
            }
            if explicit_proof_tenant is not None:
                nf_out["lookup_tenant_id"] = explicit_proof_tenant
            if file_binding_id is not None:
                nf_out["binding_id"] = file_binding_id
            return nf_out
        return {
            "status": "error",
            "reason": "event_id absent from incomplete --applied-events-file",
        }

    return (_check, None)


def _validate_owner_telemetry_not_found_404(
    data: Any,
    expected_event_id: str,
) -> tuple[bool, Optional[str]]:
    """Strictly verify owner 404 TELEMETRY_EVENT_NOT_FOUND body (services/telemetry/main.py)."""
    if not isinstance(data, Mapping) or set(data.keys()) != {"error"}:
        return (False, "404 body must be a JSON object containing only 'error'")
    err_obj = data.get("error")
    if not isinstance(err_obj, Mapping) or set(err_obj.keys()) != {"code", "message"}:
        return (False, "404 error object must contain only 'code' and 'message'")
    if err_obj.get("code") != "TELEMETRY_EVENT_NOT_FOUND":
        return (False, f"unexpected 404 error code: {err_obj.get('code')!r}")
    expected_message = f"No accepted telemetry event for {expected_event_id}"
    if err_obj.get("message") != expected_message:
        return (False, f"unexpected 404 error message: {err_obj.get('message')!r}")
    return (True, None)


def _build_http_applied_checker(
    *,
    telemetry_url: str,
    telemetry_token: Optional[str],
    tenant_id: Optional[str],
    timeout: float,
) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    base = telemetry_url.rstrip("/")

    def _check(record: Mapping[str, Any]) -> Mapping[str, Any]:
        eid = str(record["event_id"])
        payload = record["payload"]
        record_tenant, tid_err = extract_strict_event_tenant_id(payload)
        if tid_err is not None or record_tenant is None:
            return {
                "status": "error",
                "reason": f"pending event tenant_id invalid: {tid_err}",
            }
        if tenant_id is not None and tenant_id != record_tenant:
            return {
                "status": "error",
                "reason": (
                    f"telemetry lookup tenant_id {tenant_id!r} does not match "
                    f"pending event tenant_id {record_tenant!r}"
                ),
            }
        lookup_tenant = tenant_id if tenant_id is not None else record_tenant
        encoded_eid = urllib.parse.quote(eid, safe="")
        url = f"{base}/api/telemetry/events/{encoded_eid}"
        headers: Dict[str, str] = {"X-Tenant-Id": lookup_tenant}
        if telemetry_token:
            headers["Authorization"] = f"Bearer {telemetry_token}"
        status, data, err = _http_get_json(url, headers=headers, timeout=timeout)
        if status == 404:
            ok_nf, nf_err = _validate_owner_telemetry_not_found_404(data, eid)
            if ok_nf:
                return {"status": "not_found", "lookup_tenant_id": lookup_tenant}
            return {
                "status": "error",
                "reason": (
                    "telemetry HTTP 404 failed strict TELEMETRY_EVENT_NOT_FOUND validation: "
                    f"{nf_err or err}"
                ),
            }
        if status != 200 or not isinstance(data, Mapping):
            return {
                "status": "error",
                "reason": err or f"unexpected telemetry HTTP status {status}",
            }
        payload_keys = frozenset(payload.keys())
        ok_proof, proof_err = validate_positive_applied_event_proof(
            data,
            payload_keys=payload_keys,
        )
        if not ok_proof:
            return {
                "status": "error",
                "reason": f"telemetry response failed positive proof validation: {proof_err}",
            }
        out: Dict[str, Any] = {
            "status": "applied",
            "source": "telemetry_http",
            "proof_ref": f"telemetry:{eid}",
            "lookup_tenant_id": lookup_tenant,
            "event": data,
        }
        if "payload_sha256" in data and "payload_sha256" not in payload_keys:
            out["payload_sha256"] = data["payload_sha256"]
        return out

    return _check


def _build_applied_event_checker(
    args: argparse.Namespace,
) -> tuple[Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]], Optional[str]]:
    if args.telemetry_tenant_id is not None and (
        not isinstance(args.telemetry_tenant_id, str)
        or not args.telemetry_tenant_id.strip()
        or args.telemetry_tenant_id != args.telemetry_tenant_id.strip()
    ):
        return (None, "--telemetry-tenant-id must be a non-empty trimmed string")

    if args.applied_events_file is not None and args.telemetry_url is not None:
        return (
            None,
            "conflicting dual applied-event proof sources: specify only one of --applied-events-file or --telemetry-url",
        )

    if args.applied_events_file is not None:
        if not args.applied_events_file.strip():
            return (None, "--applied-events-file must be non-empty")
        return _build_file_applied_checker(
            args.applied_events_file,
            tenant_id=args.telemetry_tenant_id,
        )

    if args.telemetry_url is not None:
        if not args.telemetry_url.strip():
            return (None, "--telemetry-url must be non-empty")
        try:
            tok = _resolve_bearer_token(args.telemetry_token, args.telemetry_token_file)
        except Exception as exc:  # noqa: BLE001
            return (None, f"failed to read telemetry token: {type(exc).__name__}: {exc}")
        return (
            _build_http_applied_checker(
                telemetry_url=args.telemetry_url,
                telemetry_token=tok,
                tenant_id=args.telemetry_tenant_id,
                timeout=args.http_timeout_seconds,
            ),
            None,
        )

    return (None, None)


def _discover_outbox_temp_candidates(state_root: Path) -> List[tuple[Path, Path]]:
    candidates: List[tuple[Path, Path]] = []
    with os.scandir(state_root) as entries:
        for entry in entries:
            if not entry.name.endswith(".tmp"):
                continue
            target_name = extract_stale_temp_target(entry.name, _RETIRED_BINDING_STORE_RE)
            if (
                not target_name
                or target_name.startswith(".")
                or target_name.startswith("paper-account-")
                or not target_name.endswith(".lifecycle-outbox.json")
            ):
                continue
            try:
                info = os.lstat(entry.path)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            candidates.append((Path(entry.path), state_root / target_name))
    candidates.sort(key=lambda pair: pair[0].name)
    return candidates


def _deterministic_receipt_path(receipt_dir: Path, temp_path: Path) -> Path:
    digest = hashlib.sha256(str(temp_path).encode("utf-8")).hexdigest()[:12]
    safe_name = temp_path.name.replace(os.sep, "_")
    return receipt_dir / f"{safe_name}.{digest}.receipt.json"


_SAME_TARGET_DEFER_REASONS = frozenset(
    {
        "receipt_finalize_failed",
        "receipt_write_failed",
        "receipt_path_conflict",
        "unlink_failed",
        "post_merge_verification_failed",
        "target_merge_write_failed",
        "target_changed_before_unlink",
        "idempotent_target_mismatch",
        "resume_target_mismatch",
        "resume_temp_mismatch",
        "resume_event_verification_failed",
        "resume_receipt_audit_mismatch",
    }
)


def _should_defer_same_target(res: Mapping[str, Any], receipt_path: Path) -> bool:
    if res.get("unlink_status") in ("pending_unlink", "unlinked_receipt_pending"):
        return True
    reasons = res.get("blocking_reasons") or ()
    if any(r in _SAME_TARGET_DEFER_REASONS for r in reasons):
        return True
    inspected = _inspect_receipt(receipt_path)
    if inspected.get("status") != "absent":
        payload = inspected.get("payload")
        if not (isinstance(payload, Mapping) and payload.get("unlink_status") == "unlinked"):
            return True
    return False


_RECEIPT_SIGNATURE_KEYS = frozenset(
    {
        "temp_path",
        "target_path",
        "unlink_status",
        "unlinked_at",
        "temp_before",
        "target_before",
        "target_after",
        "event_summary",
        "binding_protection",
        "operator_authorization",
        "reconciled_at",
    }
)


def _is_accepted_receipt_filename(name: str) -> bool:
    if not name or name in (".", "..") or os.sep in name:
        return False
    if os.altsep and os.altsep in name:
        return False
    return name.endswith(".json") and name != ".json"


def _path_parent_matches_root(path: Path, state_root: Path, resolved_state_root: Path) -> bool:
    return (
        path.parent == state_root
        or path.parent.resolve(strict=False) == resolved_state_root
    )


def _discover_pending_receipt_candidates(
    receipt_dir: Path,
    state_root: Path,
    *,
    discovered_temp_paths: Set[Path],
    explicit_receipt_path: Optional[Path] = None,
    excluded_input_paths: Optional[Set[Path]] = None,
) -> Dict[str, Any]:
    """Scan ``receipt_dir`` for pending, malformed, or contradictory receipts.

    Uses the unified accepted receipt filename predicate (``*.json``) and does
    NOT skip leading-dot filenames because sweep-compatible staging temp names
    start with ``.`` and their deterministic receipt names match.
    """
    pending_candidates: List[tuple[Path, Path, Path, bool]] = []
    pending_temp_keys: Dict[Path, str] = {}
    pending_target_keys: Dict[Path, str] = {}
    unresolved_results: List[Dict[str, Any]] = []
    unresolved_temp_keys: Dict[Path, str] = {}
    unresolved_target_keys: Dict[Path, str] = {}
    block_all_reason: Optional[str] = None
    block_all_code: Optional[str] = None
    explicit_receipt_info: Optional[Dict[str, Any]] = None

    def _result() -> Dict[str, Any]:
        pending_candidates.sort(
            key=lambda item: (1 if item[3] else 0, str(item[1]), item[2].name)
        )
        return {
            "pending_candidates": pending_candidates,
            "pending_temp_keys": pending_temp_keys,
            "pending_target_keys": pending_target_keys,
            "unresolved_results": unresolved_results,
            "unresolved_temp_keys": unresolved_temp_keys,
            "unresolved_target_keys": unresolved_target_keys,
            "block_all_reason": block_all_reason,
            "block_all_code": block_all_code,
            "explicit_receipt_info": explicit_receipt_info,
        }

    def _record_block_all(code: str, msg: str) -> None:
        nonlocal block_all_reason, block_all_code
        if block_all_reason is None:
            block_all_reason = msg
            block_all_code = code

    if _is_path_within(receipt_dir, state_root):
        msg = f"receipt_dir {receipt_dir} must be outside state root {state_root}"
        _record_block_all("receipt_path_inside_state_root", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_path_inside_state_root"],
                "details": {"receipt_path_inside_state_root": msg},
            }
        )
        return _result()

    try:
        linfo = os.lstat(receipt_dir)
    except FileNotFoundError:
        return _result()
    except OSError as exc:
        msg = f"cannot stat --receipt-dir {receipt_dir}: {exc}"
        _record_block_all("receipt_dir_invalid", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_dir_invalid"],
                "details": {"receipt_dir_invalid": msg},
            }
        )
        return _result()

    if stat.S_ISLNK(linfo.st_mode):
        try:
            dinfo = os.stat(receipt_dir)
        except OSError as exc:
            msg = f"cannot stat --receipt-dir {receipt_dir}: {exc}"
            _record_block_all("receipt_dir_invalid", msg)
            unresolved_results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "receipt_path": str(receipt_dir),
                    "blocking_reasons": ["receipt_dir_invalid"],
                    "details": {"receipt_dir_invalid": msg},
                }
            )
            return _result()
    else:
        dinfo = linfo

    if not stat.S_ISDIR(dinfo.st_mode):
        msg = f"--receipt-dir is not a directory: {receipt_dir}"
        _record_block_all("receipt_dir_invalid", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_dir_invalid"],
                "details": {"receipt_dir_invalid": msg},
            }
        )
        return _result()

    resolved_state_root = state_root.resolve(strict=False)
    discovered_resolved = {p.resolve(strict=False) for p in discovered_temp_paths}
    explicit_resolved = (
        explicit_receipt_path.resolve(strict=False)
        if explicit_receipt_path is not None
        else None
    )
    excluded = excluded_input_paths or set()

    try:
        with os.scandir(receipt_dir) as entries:
            sorted_entries = sorted(entries, key=lambda e: e.name)
    except OSError as exc:
        msg = f"cannot scan --receipt-dir {receipt_dir}: {exc}"
        _record_block_all("receipt_dir_invalid", msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_dir),
                "blocking_reasons": ["receipt_dir_invalid"],
                "details": {"receipt_dir_invalid": msg},
            }
        )
        return _result()

    for entry in sorted_entries:
        if not _is_accepted_receipt_filename(entry.name):
            continue
        receipt_path = receipt_dir / entry.name
        receipt_resolved = receipt_path.resolve(strict=False)
        if explicit_resolved is not None and receipt_resolved == explicit_resolved:
            explicit_receipt_info = _inspect_receipt(receipt_path)
            continue
        if receipt_resolved in excluded:
            continue

        inspected = _inspect_receipt(receipt_path)
        payload = inspected.get("payload")
        if inspected.get("status") != "ok" or not isinstance(payload, Mapping):
            msg = inspected.get("error") or f"invalid receipt file at {receipt_path}"
            _record_block_all(
                "unresolved_pending_receipt",
                f"unattributable invalid receipt {receipt_path}: {msg}",
            )
            unresolved_results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "receipt_path": str(receipt_path),
                    "blocking_reasons": ["unresolved_pending_receipt"],
                    "details": {"unresolved_pending_receipt": msg},
                }
            )
            continue

        raw_temp_path = payload.get("temp_path")
        raw_target_path = payload.get("target_path")
        has_temp_str = isinstance(raw_temp_path, str) and bool(raw_temp_path.strip())
        has_target_str = isinstance(raw_target_path, str) and bool(raw_target_path.strip())
        cand_temp = Path(raw_temp_path) if has_temp_str else None
        cand_target = Path(raw_target_path) if has_target_str else None
        temp_in_root = cand_temp is not None and _path_parent_matches_root(
            cand_temp, state_root, resolved_state_root
        )
        target_in_root = cand_target is not None and _path_parent_matches_root(
            cand_target, state_root, resolved_state_root
        )
        inferred_target: Optional[Path] = None
        if temp_in_root and cand_temp is not None and not target_in_root:
            inferred_name = extract_stale_temp_target(cand_temp.name, _RETIRED_BINDING_STORE_RE)
            if inferred_name and inferred_name.endswith(".lifecycle-outbox.json"):
                inferred_target = cand_temp.parent / inferred_name

        has_receipt_schema = payload.get("schema_version") == OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA
        has_receipt_filename = (
            entry.name.endswith(".receipt.json") or ".lifecycle-outbox.json." in entry.name
        )
        has_receipt_keys = bool(set(payload.keys()) & _RECEIPT_SIGNATURE_KEYS)
        is_receipt_like = (
            has_receipt_schema
            or has_receipt_filename
            or has_receipt_keys
            or temp_in_root
            or target_in_root
        )
        if not is_receipt_like:
            continue

        unambiguously_foreign = (
            has_temp_str and has_target_str and not temp_in_root and not target_in_root
        )
        if unambiguously_foreign:
            continue

        if not has_receipt_schema:
            msg = (
                f"malformed receipt {receipt_path} with unexpected or missing "
                f"schema_version {payload.get('schema_version')!r}"
            )
            eff_target = cand_target if target_in_root else inferred_target
            temp_key = cand_temp.resolve(strict=False) if temp_in_root and cand_temp is not None else None
            target_key = eff_target.resolve(strict=False) if eff_target is not None else None
            if temp_key is not None:
                unresolved_temp_keys.setdefault(temp_key, msg)
            if target_key is not None:
                unresolved_target_keys.setdefault(target_key, msg)
            else:
                _record_block_all(
                    "unresolved_pending_receipt",
                    f"unattributable receipt {receipt_path}: {msg}",
                )
            diag: Dict[str, Any] = {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_path),
                "blocking_reasons": ["unresolved_pending_receipt"],
                "details": {"unresolved_pending_receipt": msg},
            }
            if temp_in_root and cand_temp is not None:
                diag["temp_path"] = str(cand_temp)
            if eff_target is not None:
                diag["target_path"] = str(eff_target)
            unresolved_results.append(diag)
            continue

        if not (has_temp_str and has_target_str) or not (temp_in_root or target_in_root):
            msg = f"receipt {receipt_path} missing valid string temp_path/target_path for state root {state_root}"
            eff_target = cand_target if target_in_root else inferred_target
            temp_key = cand_temp.resolve(strict=False) if temp_in_root and cand_temp is not None else None
            target_key = eff_target.resolve(strict=False) if eff_target is not None else None
            if temp_key is not None:
                unresolved_temp_keys.setdefault(temp_key, msg)
            if target_key is not None:
                unresolved_target_keys.setdefault(target_key, msg)
            else:
                _record_block_all(
                    "unresolved_pending_receipt",
                    f"unattributable pending receipt {receipt_path}: {msg}",
                )
            diag = {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "receipt_path": str(receipt_path),
                "unlink_status": payload.get("unlink_status"),
                "blocking_reasons": ["unresolved_pending_receipt"],
                "details": {"unresolved_pending_receipt": msg},
            }
            if temp_in_root and cand_temp is not None:
                diag["temp_path"] = str(cand_temp)
            if eff_target is not None:
                diag["target_path"] = str(eff_target)
            unresolved_results.append(diag)
            continue

        assert cand_temp is not None and cand_target is not None
        temp_key = cand_temp.resolve(strict=False)
        target_key = cand_target.resolve(strict=False)
        temp_disk_kind, _temp_disk_sig = PaperFleetReconciler._lstat_file_state(cand_temp)
        temp_exists_on_disk = temp_disk_kind != "absent"
        is_live_temp = (
            cand_temp in discovered_temp_paths
            or temp_key in discovered_resolved
            or temp_exists_on_disk
        )
        unlink_status = payload.get("unlink_status")

        if unlink_status == "unlinked":
            ok_unlinked, unlinked_err = _validate_reconciliation_receipt(
                payload,
                temp_path=cand_temp,
                target_path=cand_target,
                allowed_unlink_statuses={"unlinked"},
            )
            if ok_unlinked and not temp_exists_on_disk:
                continue
            if not ok_unlinked:
                msg = (
                    f"malformed unlinked receipt {receipt_path} for {cand_temp}: "
                    f"{unlinked_err}"
                )
            else:
                msg = (
                    f"contradictory receipt {receipt_path}: unlink_status='unlinked' "
                    f"while temp file {cand_temp} still exists on disk"
                )
            unresolved_temp_keys.setdefault(temp_key, msg)
            unresolved_target_keys.setdefault(target_key, msg)
            unresolved_results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "temp_path": str(cand_temp),
                    "target_path": str(cand_target),
                    "receipt_path": str(receipt_path),
                    "unlink_status": unlink_status,
                    "blocking_reasons": ["unresolved_pending_receipt"],
                    "details": {"unresolved_pending_receipt": msg},
                }
            )
            continue

        is_deterministic_valid = (
            unlink_status == "pending_unlink"
            and cand_temp.parent == state_root
            and cand_target.parent == state_root
            and extract_stale_temp_target(cand_temp.name, _RETIRED_BINDING_STORE_RE) == cand_target.name
            and cand_target.name.endswith(".lifecycle-outbox.json")
            and _deterministic_receipt_path(receipt_dir, cand_temp) == receipt_path
        )

        if is_deterministic_valid:
            pending_candidates.append((cand_temp, cand_target, receipt_path, is_live_temp))
            pending_msg = (
                f"pending deterministic receipt {receipt_path} for {cand_temp} "
                f"must be finalized before mutating {cand_target}"
            )
            pending_temp_keys.setdefault(temp_key, pending_msg)
            pending_target_keys.setdefault(target_key, pending_msg)
            continue

        msg = (
            f"unresolved pending receipt {receipt_path} (unlink_status={unlink_status!r}) "
            f"for {cand_temp}; reconcile explicitly with --temp-path and --receipt-path"
        )
        unresolved_temp_keys.setdefault(temp_key, msg)
        unresolved_target_keys.setdefault(target_key, msg)
        unresolved_results.append(
            {
                "status": "blocked",
                "action": "blocked",
                "eligible_for_apply": False,
                "temp_path": str(cand_temp),
                "target_path": str(cand_target),
                "receipt_path": str(receipt_path),
                "unlink_status": unlink_status,
                "blocking_reasons": ["unresolved_pending_receipt"],
                "details": {"unresolved_pending_receipt": msg},
            }
        )

    return _result()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Fail-closed reconciliation tool for stale paper_lifecycle_telemetry_outbox.v1 "
            ".tmp files under /data/runtime/paper-performance (dry-run by default)."
        )
    )
    parser.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    parser.add_argument(
        "--temp-path",
        help="Single .tmp file path to reconcile; omit to scan --state-root non-recursively.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Execute merge/archive/unlink. Default is read-only dry-run.",
    )
    parser.add_argument(
        "--operator-authorization",
        default="",
        help="Required non-empty authorization reference when --apply is set.",
    )
    parser.add_argument(
        "--receipt-path",
        help="Receipt output path for single --temp-path --apply (must be outside --state-root).",
    )
    parser.add_argument(
        "--receipt-dir",
        help="Receipt directory for directory-scan --apply (must be outside --state-root).",
    )
    parser.add_argument(
        "--min-age-seconds",
        type=float,
        default=ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
    )
    parser.add_argument(
        "--now-epoch",
        type=float,
        help="Optional epoch seconds override for deterministic replay/testing.",
    )
    parser.add_argument("--runtime-manager-url")
    parser.add_argument("--runtime-manager-token")
    parser.add_argument("--runtime-manager-token-file")
    parser.add_argument("--desired-state-file")
    parser.add_argument("--reconciler-url")
    parser.add_argument("--fleet-state-file")
    parser.add_argument("--retirement-proof-file")
    parser.add_argument("--telemetry-url")
    parser.add_argument("--telemetry-token")
    parser.add_argument("--telemetry-token-file")
    parser.add_argument("--telemetry-tenant-id")
    parser.add_argument("--applied-events-file")
    parser.add_argument(
        "--http-timeout-seconds",
        type=float,
        default=DEFAULT_HTTP_TIMEOUT_SECONDS,
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.desired_state_file is not None and args.runtime_manager_url is not None:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["conflicting_protection_sources"],
                    "error": "--desired-state-file and --runtime-manager-url are mutually exclusive",
                }
            )
        )
        return 2
    if args.fleet_state_file is not None and args.reconciler_url is not None:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["conflicting_protection_sources"],
                    "error": "--fleet-state-file and --reconciler-url are mutually exclusive",
                }
            )
        )
        return 2
    if args.applied_events_file is not None and args.telemetry_url is not None:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["conflicting_proof_sources"],
                    "error": "--applied-events-file and --telemetry-url are mutually exclusive",
                }
            )
        )
        return 2

    if args.receipt_path is not None and args.receipt_dir is not None:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["conflicting_receipt_locations"],
                    "error": "--receipt-path and --receipt-dir are mutually exclusive",
                }
            )
        )
        return 2
    if args.receipt_path is not None:
        if not args.receipt_path.strip() or not _is_accepted_receipt_filename(
            Path(args.receipt_path).name
        ):
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "blocking_reasons": ["invalid_receipt_filename"],
                        "error": (
                            "--receipt-path must use an accepted receipt filename ending in "
                            f".json: {args.receipt_path!r}"
                        ),
                    }
                )
            )
            return 2
    if args.receipt_dir is not None and not args.receipt_dir.strip():
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["invalid_receipt_dir"],
                    "error": "--receipt-dir must be non-empty",
                }
            )
        )
        return 2

    if args.apply:
        if not args.operator_authorization or not args.operator_authorization.strip():
            print(
                json.dumps(
                    {
                        "mode": "apply",
                        "status": "error",
                        "error": "--apply requires non-empty --operator-authorization",
                    }
                )
            )
            return 2
        if args.temp_path and not args.receipt_path:
            print(
                json.dumps(
                    {
                        "mode": "apply",
                        "status": "error",
                        "error": "--apply with --temp-path requires --receipt-path outside --state-root",
                    }
                )
            )
            return 2
        if not args.temp_path and not args.receipt_dir:
            print(
                json.dumps(
                    {
                        "mode": "apply",
                        "status": "error",
                        "error": "--apply without --temp-path requires --receipt-dir outside --state-root",
                    }
                )
            )
            return 2

    state_root = Path(args.state_root)
    if args.temp_path:
        temp_path = Path(args.temp_path)
        if not temp_path.is_absolute():
            temp_path = state_root / temp_path
        target_name = extract_stale_temp_target(temp_path.name, _RETIRED_BINDING_STORE_RE)
        if target_name is None or not target_name.endswith(".lifecycle-outbox.json"):
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "blocked",
                        "results": [
                            {
                                "status": "blocked",
                                "action": "blocked",
                                "temp_path": str(temp_path),
                                "blocking_reasons": ["invalid_temp_target_pair"],
                            }
                        ],
                    }
                )
            )
            return 1 if args.apply else 0
        if temp_path.parent != state_root:
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "error": "--temp-path must reside directly inside --state-root",
                    }
                )
            )
            return 2
        candidates = [(temp_path, state_root / target_name)]
    else:
        try:
            root_info = os.lstat(state_root)
        except OSError as exc:
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "error": f"cannot stat --state-root {state_root}: {exc}",
                    }
                )
            )
            return 2
        if not stat.S_ISDIR(root_info.st_mode):
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "error": f"--state-root is not a directory: {state_root}",
                    }
                )
            )
            return 2
        candidates = _discover_outbox_temp_candidates(state_root)

    pending_receipt_candidates: List[tuple[Path, Path, Path, bool]] = []
    pending_temp_keys: Dict[Path, str] = {}
    pending_target_keys: Dict[Path, str] = {}
    unresolved_receipt_results: List[Dict[str, Any]] = []
    unresolved_temp_keys: Dict[Path, str] = {}
    unresolved_target_keys: Dict[Path, str] = {}
    block_all_reason: Optional[str] = None
    block_all_code: Optional[str] = None
    explicit_receipt_info: Optional[Dict[str, Any]] = None
    explicit_receipt_path = Path(args.receipt_path) if args.receipt_path is not None else None
    archive_dir = (
        Path(args.receipt_dir)
        if args.receipt_dir is not None
        else (explicit_receipt_path.parent if explicit_receipt_path is not None else None)
    )
    excluded_input_paths: Set[Path] = {
        Path(p).resolve(strict=False)
        for p in (
            args.desired_state_file,
            args.fleet_state_file,
            args.retirement_proof_file,
            args.applied_events_file,
            args.runtime_manager_token_file,
            args.telemetry_token_file,
        )
        if isinstance(p, str) and p.strip()
    }
    if explicit_receipt_path is not None and _is_path_within(explicit_receipt_path, state_root):
        block_all_code = "receipt_path_inside_state_root"
        block_all_reason = (
            f"receipt_path {explicit_receipt_path} must be outside state root {state_root}"
        )
        if not args.temp_path:
            unresolved_receipt_results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "receipt_path": str(explicit_receipt_path),
                    "blocking_reasons": ["receipt_path_inside_state_root"],
                    "details": {"receipt_path_inside_state_root": block_all_reason},
                }
            )
    elif archive_dir is not None:
        discovered_pending = _discover_pending_receipt_candidates(
            archive_dir,
            state_root,
            discovered_temp_paths={tp for tp, _tgt in candidates},
            explicit_receipt_path=explicit_receipt_path,
            excluded_input_paths=excluded_input_paths,
        )
        pending_receipt_candidates = (
            discovered_pending["pending_candidates"] if not args.temp_path else []
        )
        pending_temp_keys = discovered_pending["pending_temp_keys"]
        pending_target_keys = discovered_pending["pending_target_keys"]
        unresolved_receipt_results = discovered_pending["unresolved_results"]
        unresolved_temp_keys = discovered_pending["unresolved_temp_keys"]
        unresolved_target_keys = discovered_pending["unresolved_target_keys"]
        block_all_reason = discovered_pending["block_all_reason"]
        block_all_code = discovered_pending["block_all_code"]
        explicit_receipt_info = discovered_pending["explicit_receipt_info"]

    has_work = bool(
        candidates
        or (not args.temp_path and (pending_receipt_candidates or unresolved_receipt_results))
    )

    initial_protection = _load_protection_inputs(args)
    applied_checker, checker_err = _build_applied_event_checker(args)

    load_errors = [*initial_protection["errors"], *([checker_err] if checker_err else [])]
    if load_errors and (args.apply or has_work):
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "blocked",
                    "blocking_reasons": ["input_load_error"],
                    "errors": load_errors,
                    "results": [],
                }
            )
        )
        return 1 if args.apply else 0

    if not has_work:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "noop_no_candidates",
                    "state_root": str(state_root),
                    "candidate_count": 0,
                    "results": [],
                }
            )
        )
        return 0

    now_ns = int(float(args.now_epoch) * 1_000_000_000) if args.now_epoch is not None else None
    results: List[Dict[str, Any]] = []
    any_blocked = False
    prot_used_count = 0
    blocked_targets: Dict[Path, str] = dict(unresolved_target_keys)
    pending_live_temp_keys: Set[Path] = {
        ct.resolve(strict=False)
        for ct, _tgt, _rp, is_live in pending_receipt_candidates
        if is_live
    }

    def _refresh_protection() -> Dict[str, Any]:
        return _load_protection_inputs(args)

    # Phase 1: Recover deterministic pending_unlink receipts BEFORE any fresh candidate
    # mutation so shared targets never advance ahead of receipt finalization.
    for cand_temp, cand_target, receipt_path, _is_live_temp in pending_receipt_candidates:
        temp_key = cand_temp.resolve(strict=False)
        target_key = cand_target.resolve(strict=False)
        if temp_key in unresolved_temp_keys:
            blocked_targets.setdefault(
                target_key,
                f"unresolved receipt blocks candidate {cand_temp}; reconcile explicitly",
            )
            any_blocked = True
            continue
        if block_all_reason is not None:
            reason_code = block_all_code or "unresolved_pending_receipt"
            results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "temp_path": str(cand_temp),
                    "target_path": str(cand_target),
                    "receipt_path": str(receipt_path),
                    "unlink_status": "pending_unlink",
                    "blocking_reasons": [reason_code],
                    "details": {reason_code: block_all_reason},
                }
            )
            any_blocked = True
            continue
        if target_key in blocked_targets:
            results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "temp_path": str(cand_temp),
                    "target_path": str(cand_target),
                    "receipt_path": str(receipt_path),
                    "unlink_status": "pending_unlink",
                    "blocking_reasons": ["deferred_pending_target_receipt"],
                    "details": {
                        "deferred_pending_target_receipt": blocked_targets[target_key]
                    },
                }
            )
            any_blocked = True
            continue
        if not args.apply:
            results.append(
                {
                    "status": "blocked",
                    "action": "finalize_pending_receipt",
                    "eligible_for_apply": False,
                    "temp_path": str(cand_temp),
                    "target_path": str(cand_target),
                    "receipt_path": str(receipt_path),
                    "unlink_status": "pending_unlink",
                    "blocking_reasons": ["pending_unlink_receipt_requires_apply"],
                    "details": {
                        "pending_unlink_receipt_requires_apply": (
                            f"receipt {receipt_path} remains pending_unlink; rerun with --apply "
                            "or explicit --temp-path/--receipt-path to finalize"
                        )
                    },
                }
            )
            blocked_targets[target_key] = (
                f"pending receipt {receipt_path} requires finalization before mutating {cand_target}"
            )
            any_blocked = True
            continue
        prot = initial_protection if prot_used_count == 0 else _refresh_protection()
        prot_used_count += 1
        if prot["errors"]:
            results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "temp_path": str(cand_temp),
                    "target_path": str(cand_target),
                    "receipt_path": str(receipt_path),
                    "unlink_status": "pending_unlink",
                    "blocking_reasons": ["protection_refresh_failed"],
                    "details": {"protection_refresh_failed": "; ".join(prot["errors"])},
                }
            )
            blocked_targets[target_key] = (
                f"pending receipt {receipt_path} could not be finalized due to protection_refresh_failed"
            )
            any_blocked = True
            continue
        res = apply_paper_outbox_temp_reconciliation(
            cand_temp,
            cand_target,
            receipt_path=receipt_path,
            operator_authorization=args.operator_authorization,
            min_age_seconds=args.min_age_seconds,
            now_ns=now_ns,
            desired_state=prot["desired_state"],
            fleet_state=prot["fleet_state"],
            retirement_proof=prot["retirement_proof"],
            applied_event_checker=applied_checker,
            protection_state_provider=_refresh_protection,
            expected_tenant_id=args.telemetry_tenant_id,
        )
        results.append(res)
        if res.get("status") not in ("reconciled", "already_reconciled"):
            any_blocked = True
            blocked_targets[target_key] = (
                f"pending receipt {receipt_path} failed to finalize ({res.get('blocking_reasons')!r})"
            )

    # Phase 2: Process fresh candidates only when not blocked by unresolved/pending receipts.
    for temp_path, target_path in candidates:
        temp_key = temp_path.resolve(strict=False)
        target_key = target_path.resolve(strict=False)
        if args.temp_path:
            if block_all_reason is not None:
                reason_code = block_all_code or "unresolved_pending_receipt"
                results.append(
                    {
                        "status": "blocked",
                        "action": "blocked",
                        "eligible_for_apply": False,
                        "temp_path": str(temp_path),
                        "target_path": str(target_path),
                        "blocking_reasons": [reason_code],
                        "details": {reason_code: block_all_reason},
                    }
                )
                any_blocked = True
                continue
            temp_blocker_msg = unresolved_temp_keys.get(temp_key) or pending_temp_keys.get(temp_key)
            if temp_blocker_msg is not None:
                results.append(
                    {
                        "status": "blocked",
                        "action": "blocked",
                        "eligible_for_apply": False,
                        "temp_path": str(temp_path),
                        "target_path": str(target_path),
                        "blocking_reasons": ["unresolved_pending_receipt"],
                        "details": {"unresolved_pending_receipt": temp_blocker_msg},
                    }
                )
                any_blocked = True
                continue
            target_blocker_msg = (
                unresolved_target_keys.get(target_key)
                or pending_target_keys.get(target_key)
                or blocked_targets.get(target_key)
            )
            if target_blocker_msg is not None:
                results.append(
                    {
                        "status": "blocked",
                        "action": "blocked",
                        "eligible_for_apply": False,
                        "temp_path": str(temp_path),
                        "target_path": str(target_path),
                        "blocking_reasons": ["deferred_pending_target_receipt"],
                        "details": {"deferred_pending_target_receipt": target_blocker_msg},
                    }
                )
                any_blocked = True
                continue
            if not args.apply and explicit_receipt_path is not None:
                exp_info = (
                    explicit_receipt_info
                    if explicit_receipt_info is not None
                    else _inspect_receipt(explicit_receipt_path)
                )
                exp_status = exp_info.get("status")
                if exp_status != "absent":
                    exp_payload = exp_info.get("payload")
                    if exp_status != "ok" or not isinstance(exp_payload, Mapping):
                        err_msg = exp_info.get("error") or f"invalid receipt at {explicit_receipt_path}"
                        results.append(
                            {
                                "status": "blocked",
                                "action": "blocked",
                                "eligible_for_apply": False,
                                "temp_path": str(temp_path),
                                "target_path": str(target_path),
                                "receipt_path": str(explicit_receipt_path),
                                "blocking_reasons": ["receipt_path_conflict"],
                                "details": {"receipt_path_conflict": err_msg},
                            }
                        )
                        any_blocked = True
                        continue
                    ok_exp, exp_err = _validate_reconciliation_receipt(
                        exp_payload,
                        temp_path=temp_path,
                        target_path=target_path,
                        allowed_unlink_statuses={"pending_unlink", "unlinked"},
                    )
                    if not ok_exp:
                        results.append(
                            {
                                "status": "blocked",
                                "action": "blocked",
                                "eligible_for_apply": False,
                                "temp_path": str(temp_path),
                                "target_path": str(target_path),
                                "receipt_path": str(explicit_receipt_path),
                                "blocking_reasons": ["receipt_path_conflict"],
                                "details": {
                                    "receipt_path_conflict": (
                                        f"existing receipt failed audit validation: {exp_err}"
                                    )
                                },
                            }
                        )
                        any_blocked = True
                        continue
                    exp_unlink = exp_payload.get("unlink_status")
                    if exp_unlink == "pending_unlink":
                        results.append(
                            {
                                "status": "blocked",
                                "action": "finalize_pending_receipt",
                                "eligible_for_apply": False,
                                "temp_path": str(temp_path),
                                "target_path": str(target_path),
                                "receipt_path": str(explicit_receipt_path),
                                "unlink_status": "pending_unlink",
                                "blocking_reasons": ["pending_unlink_receipt_requires_apply"],
                                "details": {
                                    "pending_unlink_receipt_requires_apply": (
                                        f"receipt {explicit_receipt_path} remains pending_unlink; "
                                        "rerun with --apply to finalize"
                                    )
                                },
                            }
                        )
                        any_blocked = True
                        continue
                    temp_disk_kind, _sig = PaperFleetReconciler._lstat_file_state(temp_path)
                    if temp_disk_kind != "absent":
                        results.append(
                            {
                                "status": "blocked",
                                "action": "blocked",
                                "eligible_for_apply": False,
                                "temp_path": str(temp_path),
                                "target_path": str(target_path),
                                "receipt_path": str(explicit_receipt_path),
                                "unlink_status": "unlinked",
                                "blocking_reasons": ["receipt_path_conflict"],
                                "details": {
                                    "receipt_path_conflict": (
                                        f"receipt {explicit_receipt_path} is already unlinked "
                                        f"while temp file {temp_path} still exists"
                                    )
                                },
                            }
                        )
                        any_blocked = True
                        continue
                    parsed_target = parse_strict_paper_outbox_file(target_path)
                    rec_target_after = exp_payload["target_after"]
                    if (
                        parsed_target["status"] != "ok"
                        or parsed_target["sha256"] != rec_target_after["sha256"]
                        or parsed_target["bytes"] != rec_target_after["bytes"]
                        or len(parsed_target["payload"]["pending"]) != rec_target_after["pending_count"]
                    ):
                        results.append(
                            {
                                "status": "blocked",
                                "action": "blocked",
                                "eligible_for_apply": False,
                                "temp_path": str(temp_path),
                                "target_path": str(target_path),
                                "receipt_path": str(explicit_receipt_path),
                                "unlink_status": "unlinked",
                                "blocking_reasons": ["idempotent_target_mismatch"],
                                "details": {
                                    "idempotent_target_mismatch": (
                                        "existing receipt target_after snapshot does not match current target file"
                                    )
                                },
                            }
                        )
                        any_blocked = True
                        continue
                    results.append(
                        {
                            "status": "already_reconciled",
                            "action": exp_payload.get("action"),
                            "eligible_for_apply": False,
                            "temp_path": str(temp_path),
                            "target_path": str(target_path),
                            "receipt_path": str(explicit_receipt_path),
                            "unlink_status": "unlinked",
                            "event_summary": exp_payload.get("event_summary"),
                            "temp_before": exp_payload.get("temp_before"),
                            "target_before": exp_payload.get("target_before"),
                            "target_after": exp_payload.get("target_after"),
                            "binding_protection": exp_payload.get("binding_protection"),
                        }
                    )
                    continue
        else:
            if temp_key in pending_live_temp_keys:
                continue
            if temp_key in unresolved_temp_keys:
                any_blocked = True
                continue
            if block_all_reason is not None:
                reason_code = block_all_code or "unresolved_pending_receipt"
                results.append(
                    {
                        "status": "blocked",
                        "action": "blocked",
                        "eligible_for_apply": False,
                        "temp_path": str(temp_path),
                        "target_path": str(target_path),
                        "blocking_reasons": [reason_code],
                        "details": {reason_code: block_all_reason},
                    }
                )
                any_blocked = True
                continue
            if target_key in blocked_targets:
                results.append(
                    {
                        "status": "blocked",
                        "action": "blocked",
                        "eligible_for_apply": False,
                        "temp_path": str(temp_path),
                        "target_path": str(target_path),
                        "blocking_reasons": ["deferred_pending_target_receipt"],
                        "details": {
                            "deferred_pending_target_receipt": blocked_targets[target_key]
                        },
                    }
                )
                any_blocked = True
                continue
        prot = initial_protection if prot_used_count == 0 else _refresh_protection()
        prot_used_count += 1
        if prot["errors"]:
            results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "temp_path": str(temp_path),
                    "target_path": str(target_path),
                    "blocking_reasons": ["protection_refresh_failed"],
                    "details": {"protection_refresh_failed": "; ".join(prot["errors"])},
                }
            )
            any_blocked = True
            continue
        if not args.apply:
            plan = plan_paper_outbox_temp_reconciliation(
                temp_path,
                target_path,
                min_age_seconds=args.min_age_seconds,
                now_ns=now_ns,
                desired_state=prot["desired_state"],
                fleet_state=prot["fleet_state"],
                retirement_proof=prot["retirement_proof"],
                applied_event_checker=applied_checker,
                expected_tenant_id=args.telemetry_tenant_id,
            )
            if applied_checker is not None and plan["eligible_for_apply"]:
                orig_binding = plan.get("binding_protection") if isinstance(plan.get("binding_protection"), Mapping) else {}
                orig_binding_id = orig_binding.get("binding_id")
                orig_prot_tenant = orig_binding.get("tenant_id")
                bound_tenant = args.telemetry_tenant_id or plan.get("tenant_id")
                refreshed = _refresh_protection()
                if refreshed["errors"]:
                    plan["eligible_for_apply"] = False
                    plan["action"] = "blocked"
                    plan["blocking_reasons"].append("protection_refresh_failed")
                    plan["details"]["protection_refresh_failed"] = "; ".join(refreshed["errors"])
                else:
                    fresh_binding = classify_outbox_binding_protection(
                        target_path.name,
                        desired_state=refreshed["desired_state"],
                        fleet_state=refreshed["fleet_state"],
                        retirement_proof=refreshed["retirement_proof"],
                    )
                    plan["binding_protection"] = fresh_binding
                    if not fresh_binding["eligible"]:
                        plan["eligible_for_apply"] = False
                        plan["action"] = "blocked"
                        plan["blocking_reasons"].append(fresh_binding["status"])
                        if fresh_binding.get("reason"):
                            plan["details"][fresh_binding["status"]] = fresh_binding["reason"]
                    else:
                        ok_bind, drift_reason, drift_err = _validate_refreshed_protection_binding(
                            fresh_binding,
                            expected_binding_id=orig_binding_id,
                            bound_tenant_id=bound_tenant,
                            initial_protection_tenant_id=orig_prot_tenant,
                        )
                        if not ok_bind:
                            plan["eligible_for_apply"] = False
                            plan["action"] = "blocked"
                            reason_key = drift_reason or "ambiguous_binding_identity"
                            if reason_key not in plan["blocking_reasons"]:
                                plan["blocking_reasons"].append(reason_key)
                            if drift_err:
                                plan["details"][reason_key] = drift_err
            results.append(plan)
            if not plan["eligible_for_apply"]:
                any_blocked = True
        else:
            receipt_path = (
                Path(args.receipt_path)
                if args.temp_path and args.receipt_path
                else _deterministic_receipt_path(Path(args.receipt_dir), temp_path)
            )
            res = apply_paper_outbox_temp_reconciliation(
                temp_path,
                target_path,
                receipt_path=receipt_path,
                operator_authorization=args.operator_authorization,
                min_age_seconds=args.min_age_seconds,
                now_ns=now_ns,
                desired_state=prot["desired_state"],
                fleet_state=prot["fleet_state"],
                retirement_proof=prot["retirement_proof"],
                applied_event_checker=applied_checker,
                protection_state_provider=_refresh_protection,
                expected_tenant_id=args.telemetry_tenant_id,
            )
            results.append(res)
            if res.get("status") not in ("reconciled", "already_reconciled"):
                any_blocked = True
                if _should_defer_same_target(res, receipt_path):
                    blocked_targets[target_key] = (
                        f"candidate {temp_path} left unresolved receipt/state at {receipt_path} "
                        f"({res.get('blocking_reasons')!r})"
                    )

    # Phase 3: Append unresolved receipt diagnostics in directory-scan mode.
    if not args.temp_path and unresolved_receipt_results:
        results.extend(unresolved_receipt_results)
        any_blocked = True

    candidate_count = len(results)
    overall_status = (
        ("blocked" if any_blocked else "reconciled")
        if args.apply
        else ("dry_run_blocked" if any_blocked else "dry_run_eligible")
    )
    print(
        json.dumps(
            {
                "mode": "apply" if args.apply else "dry_run",
                "status": overall_status,
                "state_root": str(state_root),
                "candidate_count": candidate_count,
                "results": results,
            },
            indent=2,
            sort_keys=True,
        )
    )
    if args.apply:
        return 1 if any_blocked else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
