#!/usr/bin/env python3
"""Fail-closed, idempotent, auditable reconciliation CLI for stale paper outbox temps.

Defaults strictly to read-only dry-run mode (zero filesystem writes). Apply mode
requires explicit ``--apply``, non-empty ``--operator-authorization``, and a
receipt path/directory outside ``--state-root``.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Union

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
    _RECEIPT_SIGNATURE_KEYS,
    _RETIRED_BINDING_STORE_RE,
    _binding_state_filename,
    _canonicalize_leaf_path,
    _canonicalize_leaf_path_strict,
    _collect_binding_identity_entries,
    _collect_state_filename_entries,
    _deterministic_receipt_path,
    _discover_pending_receipt_candidates,
    _extract_optional_tenant_ids,
    _inspect_receipt,
    _is_accepted_receipt_filename,
    _is_finite_non_negative_number,
    _is_path_within,
    _iter_scope_containers,
    _json_exact_equal,
    _path_parent_matches_root,
    _raw_dir_has_final_dot_component,
    _raw_path_has_final_dot_or_sep,
    _read_json_file_checked,
    _resolve_dir_path_filesystem_order,
    _stat_protection_source_file_identity,
    _strict_json_loads,
    _validate_paper_scope_fields,
    _validate_reconciliation_receipt,
    _validate_refreshed_protection_binding,
    _validate_strict_binding_id_value,
    _validate_strict_state_filename_value,
    _validate_strict_tenant_id_value,
    _verify_applied_event_checker_sources,
    _verify_protection_source_file_identities,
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


_READ_IDENTITY_CAPTURE = threading.local()


def _load_json_file(path: str) -> Any:
    raw_path = os.fspath(path)
    data, ident, err = _read_json_file_checked(raw_path)
    if err is not None:
        raise ValueError(err)
    capture = getattr(_READ_IDENTITY_CAPTURE, "identities", None)
    if isinstance(capture, dict):
        capture.setdefault(raw_path, []).append(ident)
    return data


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


def _load_protection_inputs(
    args: argparse.Namespace,
    *,
    source_paths: Optional[Mapping[str, Union[str, Path]]] = None,
) -> Dict[str, Any]:
    dual_desired = args.desired_state_file is not None and args.runtime_manager_url is not None
    dual_fleet = args.fleet_state_file is not None and args.reconciler_url is not None
    if dual_desired or dual_fleet:
        desired_state, desired_err = _load_desired_state(args)
        fleet_state, fleet_err = _load_fleet_state(args)
        retirement_proof, proof_err = _load_retirement_proof(args)
        return {
            "desired_state": desired_state,
            "fleet_state": fleet_state,
            "retirement_proof": retirement_proof,
            "errors": [e for e in (desired_err, fleet_err, proof_err) if e],
            "error_code": None,
            "source_file_identities": {},
        }

    file_sources: Dict[str, str] = {}
    sp = source_paths or {}
    if args.desired_state_file is not None and args.desired_state_file.strip():
        file_sources["desired_state"] = (
            os.fspath(sp["desired_state"])
            if "desired_state" in sp
            else os.fspath(args.desired_state_file)
        )
    if args.fleet_state_file is not None and args.fleet_state_file.strip():
        file_sources["fleet_state"] = (
            os.fspath(sp["fleet_state"])
            if "fleet_state" in sp
            else os.fspath(args.fleet_state_file)
        )
    if args.retirement_proof_file is not None and args.retirement_proof_file.strip():
        file_sources["retirement_proof"] = (
            os.fspath(sp["retirement_proof"])
            if "retirement_proof" in sp
            else os.fspath(args.retirement_proof_file)
        )

    pre_identities = {
        label: _stat_protection_source_file_identity(src_path)
        for label, src_path in file_sources.items()
    }

    desired_is_http = args.runtime_manager_url is not None
    fleet_is_http = args.reconciler_url is not None

    desired_state: Optional[Mapping[str, Any]] = None
    desired_err: Optional[str] = None
    fleet_state: Optional[Mapping[str, Any]] = None
    fleet_err: Optional[str] = None
    retirement_proof: Optional[Mapping[str, Any]] = None
    proof_err: Optional[str] = None
    error_code: Optional[str] = None
    drift_errors: List[str] = []

    prev_capture = getattr(_READ_IDENTITY_CAPTURE, "identities", None)
    capture: Dict[str, List[Any]] = {}
    _READ_IDENTITY_CAPTURE.identities = capture
    try:
        if desired_is_http and not fleet_is_http:
            # Read file-backed fleet/proof first, then fetch authoritative desired-state HTTP last.
            fleet_state, fleet_err = _load_fleet_state(args)
            retirement_proof, proof_err = _load_retirement_proof(args)
            desired_state, desired_err = _load_desired_state(args)
        elif desired_is_http and fleet_is_http:
            # Revalidate authoritative desired-state HTTP after slow fleet/proof lookups.
            desired_state, desired_err = _load_desired_state(args)
            fleet_state, fleet_err = _load_fleet_state(args)
            retirement_proof, proof_err = _load_retirement_proof(args)
            if desired_err is None and fleet_err is None and proof_err is None:
                desired_reval, desired_reval_err = _load_desired_state(args)
                if desired_reval_err is not None or desired_reval is None:
                    desired_err = (
                        desired_reval_err
                        or "desired-state HTTP revalidation returned empty response"
                    )
                elif not _json_exact_equal(desired_state, desired_reval):
                    error_code = "protection_source_drifted"
                    drift_errors.append(
                        "desired-state HTTP response changed during protection snapshot load"
                    )
        else:
            desired_state, desired_err = _load_desired_state(args)
            fleet_state, fleet_err = _load_fleet_state(args)
            retirement_proof, proof_err = _load_retirement_proof(args)
    finally:
        _READ_IDENTITY_CAPTURE.identities = prev_capture

    load_errs_by_label = {
        "desired_state": desired_err,
        "fleet_state": fleet_err,
        "retirement_proof": proof_err,
    }
    verified_identities: Dict[str, tuple[str, Any]] = {}
    for label, src_path in file_sources.items():
        pre_id = pre_identities.get(label)
        post_id = _stat_protection_source_file_identity(src_path)
        load_err = load_errs_by_label.get(label)
        if load_err is not None:
            err_text = str(load_err)
            if pre_id is not None and (
                post_id is None
                or post_id != pre_id
                or "changed during" in err_text
                or "changed after" in err_text
            ):
                error_code = "protection_source_drifted"
            continue
        read_ids = capture.get(src_path)
        if read_ids:
            ok_ident = (
                pre_id is not None
                and post_id is not None
                and all(rid is not None and rid == pre_id and rid == post_id for rid in read_ids)
            )
            bound_id = read_ids[-1]
        else:
            ok_ident = pre_id is not None and post_id is not None and post_id == pre_id
            bound_id = post_id
        if not ok_ident:
            error_code = "protection_source_drifted"
            drift_errors.append(
                f"protection source {label} ({src_path}) changed during protection snapshot load"
            )
        else:
            verified_identities[label] = (src_path, bound_id)

    errors = [e for e in (desired_err, fleet_err, proof_err, *drift_errors) if e]
    return {
        "desired_state": desired_state,
        "fleet_state": fleet_state,
        "retirement_proof": retirement_proof,
        "errors": errors,
        "error_code": error_code if (drift_errors or error_code == "protection_source_drifted") else None,
        "source_file_identities": {} if errors else verified_identities,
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
    "paused",
    "is_paused",
    "draining",
    "is_draining",
    "pending_pause",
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
    """Validate all supplied count fields across root and nested scope containers."""
    containers, container_err = _iter_scope_containers(
        raw,
        label="--applied-events-file root",
        include_correlation=True,
    )
    if container_err is not None:
        return container_err
    seen_counts: List[tuple[str, int]] = []
    for mapping_obj, src_label, _is_corr in containers:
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
    """Extract and reconcile tenant_id, lookup_tenant_id, nested scope tenants, and tenant lists."""
    root_tenant, tid_err = _extract_optional_tenant_ids(
        raw,
        label="--applied-events-file root",
        include_lookup=True,
    )
    if tid_err is not None:
        return (None, None, tid_err)
    containers, container_err = _iter_scope_containers(
        raw,
        label="--applied-events-file root",
        include_correlation=True,
    )
    if container_err is not None:
        return (None, None, container_err)
    allowed_sets: List[frozenset[str]] = []
    for mapping_obj, src_label, _is_corr in containers:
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
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Extract and reconcile binding_id, runtime_binding_id, and state_filename across scope containers."""
    containers, container_err = _iter_scope_containers(
        raw,
        label="--applied-events-file root",
        include_correlation=True,
    )
    if container_err is not None:
        return (None, None, container_err)
    found_bids: List[tuple[str, str]] = []
    found_sfs: List[tuple[str, str]] = []
    for mapping_obj, src_label, _is_corr in containers:
        for bkey in ("binding_id", "runtime_binding_id"):
            if bkey in mapping_obj:
                bid_val, bid_err = _validate_strict_binding_id_value(
                    mapping_obj[bkey],
                    label=f"{src_label}.{bkey}",
                )
                if bid_err is not None or bid_val is None:
                    return (None, None, bid_err or f"{src_label} has invalid {bkey}: {mapping_obj[bkey]!r}")
                found_bids.append((f"{src_label}.{bkey}", bid_val))
        if "state_filename" in mapping_obj:
            sf_val, sf_err = _validate_strict_state_filename_value(
                mapping_obj["state_filename"],
                label=f"{src_label}.state_filename",
            )
            if sf_err is not None or sf_val is None:
                return (
                    None,
                    None,
                    sf_err or f"{src_label} has invalid state_filename: {mapping_obj['state_filename']!r}",
                )
            found_sfs.append((f"{src_label}.state_filename", sf_val))
    distinct_bids = {val for _path, val in found_bids}
    if len(distinct_bids) > 1:
        return (None, None, f"--applied-events-file root has conflicting binding identities: {found_bids!r}")
    distinct_sfs = {val for _path, val in found_sfs}
    if len(distinct_sfs) > 1:
        return (None, None, f"--applied-events-file root has conflicting state_filename values: {found_sfs!r}")
    resolved_bid = next(iter(distinct_bids)) if distinct_bids else None
    resolved_sf = next(iter(distinct_sfs)) if distinct_sfs else None
    if resolved_bid is not None and resolved_sf is not None and _binding_state_filename(resolved_bid) != resolved_sf:
        return (
            None,
            None,
            f"--applied-events-file root state_filename {resolved_sf!r} conflicts with binding_id {resolved_bid!r}",
        )
    return (resolved_bid, resolved_sf, None)


def validate_applied_events_file_root(raw: Mapping[str, Any]) -> tuple[bool, Optional[str]]:
    """Reject failed, contradictory, paginated, non-paper, or malformed applied-events-file roots."""
    containers, container_err = _iter_scope_containers(
        raw,
        label="--applied-events-file root",
        include_correlation=True,
    )
    if container_err is not None:
        return (False, container_err)
    complete_values: List[tuple[str, bool]] = []
    any_completion_claimed = False
    for cur, cur_label, _is_corr in containers:
        health_err = _validate_applied_events_health_mapping(cur, label=cur_label)
        if health_err is not None:
            return (False, health_err)
        if "complete" in cur:
            if not isinstance(cur["complete"], bool):
                return (False, f"{cur_label} 'complete' must be a boolean")
            complete_values.append((cur_label, cur["complete"]))
        if (
            cur.get("status") in ("complete", "completed")
            or cur.get("state") in ("complete", "completed")
            or cur.get("completed") is True
        ):
            any_completion_claimed = True
    distinct_completes = {val for _lbl, val in complete_values}
    if len(distinct_completes) > 1:
        return (
            False,
            f"--applied-events-file root has conflicting 'complete' flags: {complete_values!r}",
        )
    if False in distinct_completes and any_completion_claimed:
        return (
            False,
            "--applied-events-file root contradicts completion status with complete=false",
        )
    _root_bid, _root_sf, bid_err = _extract_applied_events_file_root_binding(raw)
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
    proof_path = os.fspath(applied_events_file)
    raw, proof_ident, read_err = _read_json_file_checked(proof_path)
    if read_err is not None or proof_ident is None:
        return (
            None,
            f"failed to load --applied-events-file: {read_err or 'unable to verify file identity'}",
        )

    complete = False
    file_tenant_id: Optional[str] = None
    file_allowed_tenants: Optional[frozenset[str]] = None
    file_binding_id: Optional[str] = None
    file_state_filename: Optional[str] = None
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
        for path_label, _key, raw_bid in _collect_binding_identity_entries(
            entry,
            source_label=f"--applied-events-file entry {eid!r}",
        ):
            bid_val, bid_err = _validate_strict_binding_id_value(raw_bid, label=path_label)
            if bid_err is not None or bid_val is None:
                return bid_err or f"{path_label} has invalid binding identity: {raw_bid!r}"
            if file_binding_id is not None and bid_val != file_binding_id:
                return (
                    f"{path_label} {bid_val!r} conflicts with file root binding_id {file_binding_id!r}"
                )
            if file_state_filename is not None and _binding_state_filename(bid_val) != file_state_filename:
                return (
                    f"{path_label} {bid_val!r} conflicts with file root state_filename {file_state_filename!r}"
                )
        for path_label, _key, raw_sf in _collect_state_filename_entries(
            entry,
            source_label=f"--applied-events-file entry {eid!r}",
        ):
            sf_val, sf_err = _validate_strict_state_filename_value(raw_sf, label=path_label)
            if sf_err is not None or sf_val is None:
                return sf_err or f"{path_label} has invalid state_filename: {raw_sf!r}"
            if file_state_filename is not None and sf_val != file_state_filename:
                return (
                    f"{path_label} {sf_val!r} conflicts with file root state_filename {file_state_filename!r}"
                )
            if file_binding_id is not None and sf_val != _binding_state_filename(file_binding_id):
                return (
                    f"{path_label} {sf_val!r} conflicts with file root binding_id {file_binding_id!r}"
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
        file_binding_id, file_state_filename, bid_err = _extract_applied_events_file_root_binding(raw)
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
        current_ident = _stat_protection_source_file_identity(proof_path)
        if current_ident is None or current_ident != proof_ident:
            return {
                "status": "error",
                "error_code": "applied_events_source_drifted",
                "reason": f"--applied-events-file ({proof_path}) changed since load",
            }
        eid = str(record["event_id"])
        payload = record["payload"]
        record_tenant, tid_err = extract_strict_event_tenant_id(payload)
        if tid_err is not None or record_tenant is None:
            return {
                "status": "error",
                "reason": f"pending event tenant_id invalid: {tid_err}",
            }
        wrap_tenant, wrap_tid_err = _extract_optional_tenant_ids(
            record,
            label="pending event",
            include_lookup=True,
        )
        if wrap_tid_err is not None:
            return {
                "status": "error",
                "reason": f"pending event wrapper tenant_id invalid: {wrap_tid_err}",
            }
        if wrap_tenant is not None and wrap_tenant != record_tenant:
            return {
                "status": "error",
                "reason": f"pending event wrapper tenant_id {wrap_tenant!r} does not match payload tenant_id {record_tenant!r}",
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
            if file_state_filename is not None:
                out["state_filename"] = file_state_filename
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
            if file_state_filename is not None:
                nf_out["state_filename"] = file_state_filename
            return nf_out
        return {
            "status": "error",
            "reason": "event_id absent from incomplete --applied-events-file",
        }

    _check.source_file_identities = {"applied_events": (proof_path, proof_ident)}  # type: ignore[attr-defined]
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
        wrap_tenant, wrap_tid_err = _extract_optional_tenant_ids(
            record,
            label="pending event",
            include_lookup=True,
        )
        if wrap_tid_err is not None:
            return {
                "status": "error",
                "reason": f"pending event wrapper tenant_id invalid: {wrap_tid_err}",
            }
        if wrap_tenant is not None and wrap_tenant != record_tenant:
            return {
                "status": "error",
                "reason": (
                    f"pending event wrapper tenant_id {wrap_tenant!r} does not match "
                    f"payload tenant_id {record_tenant!r}"
                ),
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


_SAME_TARGET_DEFER_REASONS = frozenset(
    {
        "archive_lock_contended",
        "receipt_finalize_failed",
        "receipt_write_failed",
        "receipt_path_conflict",
        "unresolved_pending_receipt",
        "deferred_pending_target_receipt",
        "unlink_failed",
        "post_merge_verification_failed",
        "target_merge_write_failed",
        "target_changed_before_unlink",
        "temp_recreated_before_finalize",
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

    is_single_temp = args.temp_path is not None

    if (
        not isinstance(args.state_root, str)
        or not args.state_root.strip()
        or _raw_dir_has_final_dot_component(args.state_root)
    ):
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["invalid_state_root"],
                    "error": f"--state-root must be a non-empty directory path without trailing dot component: {args.state_root!r}",
                }
            )
        )
        return 2
    state_root, state_root_err = _resolve_dir_path_filesystem_order(
        args.state_root,
        allow_missing_tail=False,
    )
    if state_root_err is not None or state_root is None:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["invalid_state_root"],
                    "error": state_root_err or f"invalid --state-root: {args.state_root!r}",
                }
            )
        )
        return 2
    if is_single_temp:
        raw_temp_arg = args.temp_path
        if _raw_path_has_final_dot_or_sep(raw_temp_arg):
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "blocking_reasons": ["invalid_temp_path"],
                        "error": f"--temp-path must be a non-empty file path: {raw_temp_arg!r}",
                    }
                )
            )
            return 2

    startup_cwd = os.getcwd()
    excluded_input_paths: Set[Path] = set()
    operator_source_paths: Dict[str, str] = {}
    for flag_name, flag_val, should_exclude, src_key, attr_name in (
        ("--desired-state-file", args.desired_state_file, True, "desired_state", "desired_state_file"),
        ("--fleet-state-file", args.fleet_state_file, True, "fleet_state", "fleet_state_file"),
        ("--retirement-proof-file", args.retirement_proof_file, True, "retirement_proof", "retirement_proof_file"),
        ("--applied-events-file", args.applied_events_file, True, "applied_events", "applied_events_file"),
        ("--runtime-manager-token-file", args.runtime_manager_token_file, False, None, None),
        ("--telemetry-token-file", args.telemetry_token_file, False, None, None),
    ):
        if flag_val is not None:
            if _raw_path_has_final_dot_or_sep(flag_val):
                print(
                    json.dumps(
                        {
                            "mode": "apply" if args.apply else "dry_run",
                            "status": "error",
                            "blocking_reasons": ["invalid_input_path"],
                            "error": f"{flag_name} must be a non-empty leaf file path: {flag_val!r}",
                        }
                    )
                )
                return 2
            canon_input, input_err = _canonicalize_leaf_path_strict(
                flag_val,
                allow_missing_parent=False,
            )
            if input_err is not None or canon_input is None:
                print(
                    json.dumps(
                        {
                            "mode": "apply" if args.apply else "dry_run",
                            "status": "error",
                            "blocking_reasons": ["invalid_input_path"],
                            "error": f"{flag_name} is invalid: {input_err or flag_val!r}",
                        }
                    )
                )
                return 2
            if should_exclude:
                excluded_input_paths.add(canon_input)
            if src_key is not None and attr_name is not None:
                anchored_path = (
                    flag_val if os.path.isabs(flag_val) else os.path.join(startup_cwd, flag_val)
                )
                operator_source_paths[src_key] = anchored_path
                setattr(args, attr_name, anchored_path)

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
    explicit_receipt_path: Optional[Path] = None
    if args.receipt_path is not None:
        raw_receipt_arg = args.receipt_path
        norm_receipt_arg = (
            raw_receipt_arg.replace(os.altsep, os.sep)
            if isinstance(raw_receipt_arg, str) and os.altsep
            else raw_receipt_arg
        )
        raw_receipt_leaf = (
            norm_receipt_arg.rsplit(os.sep, 1)[-1]
            if isinstance(norm_receipt_arg, str)
            else ""
        )
        if _raw_path_has_final_dot_or_sep(raw_receipt_arg) or not _is_accepted_receipt_filename(
            raw_receipt_leaf
        ):
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "blocking_reasons": ["invalid_receipt_filename"],
                        "error": (
                            "--receipt-path must use an accepted receipt filename ending in "
                            f".json: {raw_receipt_arg!r}"
                        ),
                    }
                )
            )
            return 2
        explicit_receipt_path, receipt_path_err = _canonicalize_leaf_path_strict(
            raw_receipt_arg,
            allow_missing_parent=True,
        )
        if receipt_path_err is not None or explicit_receipt_path is None:
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "blocking_reasons": ["invalid_receipt_filename"],
                        "error": receipt_path_err or f"invalid --receipt-path: {raw_receipt_arg!r}",
                    }
                )
            )
            return 2
    resolved_receipt_dir: Optional[Path] = None
    if args.receipt_dir is not None:
        if (
            not isinstance(args.receipt_dir, str)
            or not args.receipt_dir.strip()
            or _raw_dir_has_final_dot_component(args.receipt_dir)
        ):
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "blocking_reasons": ["invalid_receipt_dir"],
                        "error": f"--receipt-dir must be a non-empty directory path without trailing dot component: {args.receipt_dir!r}",
                    }
                )
            )
            return 2
        raw_receipt_dir_for_lstat = args.receipt_dir.rstrip(os.sep) or os.sep
        if os.altsep:
            raw_receipt_dir_for_lstat = raw_receipt_dir_for_lstat.rstrip(os.altsep) or os.sep
        try:
            rd_linfo = os.lstat(raw_receipt_dir_for_lstat)
        except FileNotFoundError:
            rd_linfo = None
        except OSError as exc:
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "blocking_reasons": ["invalid_receipt_dir"],
                        "error": f"cannot stat --receipt-dir {args.receipt_dir}: {exc}",
                    }
                )
            )
            return 2
        if rd_linfo is not None and stat.S_ISLNK(rd_linfo.st_mode):
            try:
                os.stat(raw_receipt_dir_for_lstat)
            except OSError as exc:
                print(
                    json.dumps(
                        {
                            "mode": "apply" if args.apply else "dry_run",
                            "status": "error",
                            "blocking_reasons": ["invalid_receipt_dir"],
                            "error": f"dangling symlink --receipt-dir {args.receipt_dir}: {exc}",
                        }
                    )
                )
                return 2
        resolved_receipt_dir, receipt_dir_err = _resolve_dir_path_filesystem_order(
            args.receipt_dir,
            allow_missing_tail=True,
        )
        if receipt_dir_err is not None or resolved_receipt_dir is None:
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "blocking_reasons": ["invalid_receipt_dir"],
                        "error": receipt_dir_err or f"invalid --receipt-dir: {args.receipt_dir!r}",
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
        if is_single_temp and args.receipt_path is None:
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
        if not is_single_temp and args.receipt_dir is None:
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

    raw_state_root_for_lstat = args.state_root.rstrip(os.sep) or os.sep
    if os.altsep:
        raw_state_root_for_lstat = raw_state_root_for_lstat.rstrip(os.altsep) or os.sep
    try:
        root_info = os.lstat(raw_state_root_for_lstat)
    except OSError as exc:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["invalid_state_root"],
                    "error": f"cannot stat --state-root {args.state_root}: {exc}",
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
                    "blocking_reasons": ["invalid_state_root"],
                    "error": f"--state-root is not a directory: {args.state_root}",
                }
            )
        )
        return 2
    try:
        resolved_root_info = os.lstat(state_root)
    except OSError as exc:
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["invalid_state_root"],
                    "error": f"cannot verify resolved --state-root {state_root}: {exc}",
                }
            )
        )
        return 2
    if (root_info.st_dev, root_info.st_ino) != (
        resolved_root_info.st_dev,
        resolved_root_info.st_ino,
    ):
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "error",
                    "blocking_reasons": ["invalid_state_root"],
                    "error": f"--state-root resolution mismatch: {args.state_root}",
                }
            )
        )
        return 2
    if is_single_temp:
        raw_temp_arg = args.temp_path
        has_sep = os.sep in raw_temp_arg or (bool(os.altsep) and os.altsep in raw_temp_arg)
        if not has_sep:
            temp_path = state_root / raw_temp_arg
        else:
            temp_path, temp_path_err = _canonicalize_leaf_path_strict(
                raw_temp_arg,
                allow_missing_parent=False,
            )
            if temp_path_err is not None or temp_path is None:
                print(
                    json.dumps(
                        {
                            "mode": "apply" if args.apply else "dry_run",
                            "status": "error",
                            "blocking_reasons": ["invalid_temp_path"],
                            "error": temp_path_err or f"invalid --temp-path: {raw_temp_arg!r}",
                        }
                    )
                )
                return 2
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
    archive_dir = (
        resolved_receipt_dir
        if resolved_receipt_dir is not None
        else (explicit_receipt_path.parent if explicit_receipt_path is not None else None)
    )
    if explicit_receipt_path is not None and _is_path_within(explicit_receipt_path, state_root):
        block_all_code = "receipt_path_inside_state_root"
        block_all_reason = (
            f"receipt_path {explicit_receipt_path} must be outside state root {state_root}"
        )
        if not is_single_temp:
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
            discovered_pending["pending_candidates"] if not is_single_temp else []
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
        or (not is_single_temp and (pending_receipt_candidates or unresolved_receipt_results))
    )

    initial_protection = _load_protection_inputs(
        args,
        source_paths=operator_source_paths,
    )
    applied_checker, checker_err = _build_applied_event_checker(args)

    load_errors = [*initial_protection["errors"], *([checker_err] if checker_err else [])]
    if load_errors and (args.apply or has_work):
        load_blocking_reasons: List[str] = []
        if initial_protection["errors"]:
            load_blocking_reasons.append(
                initial_protection.get("error_code") or "input_load_error"
            )
        if checker_err and "input_load_error" not in load_blocking_reasons:
            load_blocking_reasons.append("input_load_error")
        print(
            json.dumps(
                {
                    "mode": "apply" if args.apply else "dry_run",
                    "status": "blocked",
                    "blocking_reasons": load_blocking_reasons,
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

    now_ns: Optional[int] = None
    if args.now_epoch is not None:
        if not _is_finite_non_negative_number(args.now_epoch) or not math.isfinite(
            float(args.now_epoch) * 1_000_000_000
        ):
            print(
                json.dumps(
                    {
                        "mode": "apply" if args.apply else "dry_run",
                        "status": "error",
                        "blocking_reasons": ["invalid_now_epoch"],
                        "error": f"--now-epoch must be a finite non-negative number: {args.now_epoch!r}",
                    }
                )
            )
            return 2
        now_ns = int(float(args.now_epoch) * 1_000_000_000)
    results: List[Dict[str, Any]] = []
    any_blocked = False
    prot_used_count = 0
    blocked_targets: Dict[Path, str] = dict(unresolved_target_keys)
    pending_live_temp_keys: Set[Path] = {
        _canonicalize_leaf_path(ct)
        for ct, _tgt, _rp, is_live in pending_receipt_candidates
        if is_live
    }

    def _refresh_protection() -> Dict[str, Any]:
        return _load_protection_inputs(args, source_paths=operator_source_paths)

    # Phase 1: Recover deterministic pending_unlink receipts BEFORE any fresh candidate
    # mutation so shared targets never advance ahead of receipt finalization.
    for cand_temp, cand_target, receipt_path, _is_live_temp in pending_receipt_candidates:
        temp_key = _canonicalize_leaf_path(cand_temp)
        target_key = _canonicalize_leaf_path(cand_target)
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
            err_code = prot.get("error_code") or "protection_refresh_failed"
            results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "temp_path": str(cand_temp),
                    "target_path": str(cand_target),
                    "receipt_path": str(receipt_path),
                    "unlink_status": "pending_unlink",
                    "blocking_reasons": [err_code],
                    "details": {err_code: "; ".join(prot["errors"])},
                }
            )
            blocked_targets[target_key] = (
                f"pending receipt {receipt_path} could not be finalized due to {err_code}"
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
            archive_excluded_paths=excluded_input_paths,
        )
        results.append(res)
        if res.get("status") not in ("reconciled", "already_reconciled"):
            any_blocked = True
            blocked_targets[target_key] = (
                f"pending receipt {receipt_path} failed to finalize ({res.get('blocking_reasons')!r})"
            )

    # Phase 2: Process fresh candidates only when not blocked by unresolved/pending receipts.
    for temp_path, target_path in candidates:
        temp_key = _canonicalize_leaf_path(temp_path)
        target_key = _canonicalize_leaf_path(target_path)
        if is_single_temp:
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
            err_code = prot.get("error_code") or "protection_refresh_failed"
            results.append(
                {
                    "status": "blocked",
                    "action": "blocked",
                    "eligible_for_apply": False,
                    "temp_path": str(temp_path),
                    "target_path": str(target_path),
                    "blocking_reasons": [err_code],
                    "details": {err_code: "; ".join(prot["errors"])},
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
                    err_code = refreshed.get("error_code") or "protection_refresh_failed"
                    plan["eligible_for_apply"] = False
                    plan["action"] = "blocked"
                    plan["blocking_reasons"].append(err_code)
                    plan["details"][err_code] = "; ".join(refreshed["errors"])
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
                        else:
                            ok_src, src_err = _verify_protection_source_file_identities(
                                refreshed.get("source_file_identities")
                            )
                            if not ok_src:
                                plan["eligible_for_apply"] = False
                                plan["action"] = "blocked"
                                if "protection_source_drifted" not in plan["blocking_reasons"]:
                                    plan["blocking_reasons"].append("protection_source_drifted")
                                plan["details"]["protection_source_drifted"] = (
                                    src_err or "protection source drifted during dry-run refresh"
                                )
                            else:
                                ok_proof, proof_err = _verify_applied_event_checker_sources(
                                    applied_checker
                                )
                                if not ok_proof:
                                    plan["eligible_for_apply"] = False
                                    plan["action"] = "blocked"
                                    if "applied_events_source_drifted" not in plan["blocking_reasons"]:
                                        plan["blocking_reasons"].append("applied_events_source_drifted")
                                    plan["details"]["applied_events_source_drifted"] = (
                                        proof_err or "applied-events proof source drifted during dry-run refresh"
                                    )
            elif plan["eligible_for_apply"]:
                ok_src, src_err = _verify_protection_source_file_identities(
                    prot.get("source_file_identities")
                )
                if not ok_src:
                    plan["eligible_for_apply"] = False
                    plan["action"] = "blocked"
                    if "protection_source_drifted" not in plan["blocking_reasons"]:
                        plan["blocking_reasons"].append("protection_source_drifted")
                    plan["details"]["protection_source_drifted"] = (
                        src_err or "protection source drifted during dry-run planning"
                    )
            results.append(plan)
            if not plan["eligible_for_apply"]:
                any_blocked = True
        else:
            receipt_path = (
                explicit_receipt_path
                if is_single_temp and explicit_receipt_path is not None
                else _deterministic_receipt_path(archive_dir, temp_path)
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
                archive_excluded_paths=excluded_input_paths,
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
    if not is_single_temp and unresolved_receipt_results:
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
