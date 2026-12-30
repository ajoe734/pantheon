"""Bounded Persona tool receipt measurement, deduplication, and reconciliation owner (P3-A).

Reuses the sole Persona write owner (``PersistentPersonaOwner`` via atomic
``try_metadata_cas`` on ``persona.personas`` metadata) to aggregate owner-produced
tool execution receipts from Gateway/Broker, Source, and Research owners.

No second dispatcher, scheduler, catalog, queue, research engine, storage table,
or recurring job is introduced.

Core invariants:
* Owner-sourced receipts only: natural-language claims, model self-reports, and
  Persona self-assessed evidence quality are rejected fail-closed (HTTP 403).
* Privacy preserved: raw parameters, raw market rows, memory text, credentials,
  and secrets are rejected fail-closed; only digests, bounded summaries, and
  authorized canonical refs are persisted.
* Zero-with-source cost semantics: ``0`` cost is accepted ONLY when paired with
  an explicit owner metering source (``billing_kind == "owner_metered"`` and
  non-unknown ``source``); absent or unverified metering stays ``"unknown"``
  with ``is_estimated=True`` and is never silently coerced to ``0``.
* Owner billing vs model estimate separation: model estimates are stored in a
  separate ``model_cost_estimate`` field and never mixed into owner cost totals.
* Replay vs real retry separation:
  - Replaying the same receipt ``(source_event_id, attempt_id, producer,
    producer_revision)`` is an idempotent no-op (never double-counts attempts,
    failures, or costs).
  - A real retry on the same ``work_ref`` with a distinct ``attempt_id`` records
    a second attempt and preserves actual cost of every attempt while computing
    work-level success rate per ``work_ref`` with traceable failure denominators.
  - Concurrent / out-of-order arrivals (e.g. timeout-then-success across
    replicas) converge deterministically via ``try_metadata_cas`` retry and
    monotonic terminal precedence.
* Tool failure vs strategy alpha separation: ``outcome_category`` classifies
  tool execution outcomes separately from ``strategy_alpha_status``.
* Backward compatibility & rollback: legacy Persona records lacking
  ``tool_usage_measurements`` read cleanly as empty; setting
  ``PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED=false`` stops new projection
  writes while preserving owner receipts and existing readback without
  recomputation.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field

TOOL_MEASUREMENTS_METADATA_KEY = "tool_usage_measurements"
TOOL_MEASUREMENTS_SCHEMA_VERSION = "persona_tool_usage_measurements.v1"
TOOL_RECEIPT_MEASUREMENT_SCHEMA_VERSION = "persona_tool_receipt_measurement.v1"
REPLAY_RECEIPT_SCHEMA_VERSION = "persona_tool_replay_receipt.v1"

# Strict bounded caps inside existing persona.personas metadata (0 new tables/jobs).
MAX_RECEIPT_RECORDS_PER_PERSONA = 200
MAX_RECEIPTS_PER_BATCH = 50
MAX_WORK_SUMMARIES_PER_PERSONA = 100
MAX_REPLAY_RECEIPTS_PER_PERSONA = 100
MAX_EVIDENCE_REFS_PER_RECEIPT = 16
MAX_REASON_CHARS = 200
MAX_REF_CHARS = 200

OUTCOME_CATEGORIES = frozenset({
    "success",
    "refused",
    "rate_limited",
    "timeout",
    "upstream_error",
    "no_data",
    "validation_failed",
    "pending",
})
FAILURE_OUTCOME_CATEGORIES = frozenset({
    "refused",
    "rate_limited",
    "timeout",
    "upstream_error",
    "no_data",
    "validation_failed",
})
_OUTCOME_PRECEDENCE = {
    "pending": 0,
    "rate_limited": 1,
    "timeout": 1,
    "upstream_error": 1,
    "no_data": 2,
    "validation_failed": 2,
    "refused": 2,
    "success": 3,
}

STRATEGY_ALPHA_STATUSES = frozenset({
    "not_applicable",
    "strategy_signal_observed",
    "strategy_no_alpha",
    "pending",
    "unknown",
})

REPRODUCIBILITY_STATUSES = frozenset({
    "pending",
    "verified",
    "diverged",
    "unavailable",
})

QUALITY_CHECK_DIMENSIONS = (
    "provenance_traceable",
    "pit_and_entitlement_complete",
    "independent_readback",
    "sample_and_method_fit",
)
QUALITY_CHECK_STATUSES = frozenset({"pass", "fail", "missing", "pending"})

VERIFIED_RECEIPT_SOURCE_KINDS = frozenset({
    "broker_receipt",
    "research_owner_receipt",
    "source_owner_receipt",
    "gateway_runtime_receipt",
    "child_announce_receipt",
    "replay_verifier_receipt",
})
FORBIDDEN_RECEIPT_SOURCE_KINDS = frozenset({
    "natural_language",
    "llm_text",
    "chat_text",
    "model_claim",
    "persona_self_report",
    "unverified_text",
    "free_text",
})

FORBIDDEN_PRIVACY_KEYS = frozenset({
    "raw_params",
    "raw_parameters",
    "params",
    "arguments",
    "raw_rows",
    "rows",
    "memory_text",
    "prompt",
    "response_text",
    "authorization",
    "bearer_token",
    "token",
    "access_token",
    "secret",
    "client_secret",
    "credential",
    "credentials",
    "password",
    "api_key",
    "private_key",
    "cookie",
})

_UNVERIFIED_COST_SOURCES = frozenset({
    "",
    "unknown",
    "none",
    "null",
    "default",
    "inferred",
    "assumed",
    "model_estimate",
    "persona_estimate",
})
_SELF_ASSESSOR_PREFIXES = ("persona:", "model:", "llm:", "agent:", "self")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Identity fields also refuse tabs and line breaks, which trimming would silently remove.
_IDENTITY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def measurement_projection_enabled() -> bool:
    """Rollback switch: disabling stops new measurement projection writes while keeping readback intact."""
    raw = os.getenv("PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class ToolMeasurementError(ValueError):
    """Fail-closed domain error with explicit HTTP status and machine reason."""

    def __init__(
        self,
        reason: str,
        status_code: int = 422,
        detail: str = "",
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or reason)
        self.reason = str(reason or "tool_measurement_error").strip()
        self.status_code = int(status_code)
        self.detail = str(detail or self.reason)
        self.extra = dict(extra or {})


def _utc_now(now_fn: Callable[[], datetime] | None = None) -> str:
    dt = (now_fn or (lambda: datetime.now(timezone.utc)))()
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _sanitize_text(raw: Any, *, max_chars: int = MAX_REASON_CHARS) -> str:
    text = _CONTROL_CHARS_RE.sub(" ", str(raw or "")).strip()
    return text[:max_chars]


def _exact_identity(
    raw: Mapping[str, Any], key: str, max_chars: int, reason: str = "invalid_replay_identity"
) -> str | None:
    """Read an identity field, rejecting values that coercion, truncation or substitution would alias."""
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, str) and not _IDENTITY_CONTROL_RE.search(value):
        text = value.strip(" ")
        # Padding other than ASCII spaces is refused: it renders like the value without it.
        if len(text) <= max_chars and text == text.strip():
            return text
    raise ToolMeasurementError(
        reason,
        422,
        f"{key} must be a string of at most {max_chars} characters without control characters "
        "or surrounding non-ASCII whitespace",
    )


def _require_exact_class_markers(raw: Mapping[str, Any], reason: str) -> None:
    """Refuse simulation markers whose type would silently classify the evidence as real."""
    for key in ("is_simulation", "simulated"):
        if raw.get(key) is not None and not isinstance(raw[key], bool):
            raise ToolMeasurementError(reason, 422, f"{key} must be a boolean")
    _exact_identity(raw, "source_kind", 64, reason)


def _require_exact_replay_values(raw: Mapping[str, Any]) -> None:
    """Refuse tolerance and artifact_refs values that normalization would drop or shorten."""
    tolerance = raw.get("tolerance")
    refs = raw.get("artifact_refs")
    valid = tolerance is None or isinstance(tolerance, Mapping) and all(
        v is None or isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        for v in (tolerance.get("abs_tol"), tolerance.get("rel_tol"))
    )
    if refs is not None:
        valid = valid and isinstance(refs, (list, tuple)) and len(refs) <= MAX_EVIDENCE_REFS_PER_RECEIPT
        valid = valid and all(isinstance(item, str) for item in refs)
    if not valid:
        raise ToolMeasurementError(
            "invalid_replay_identity",
            422,
            f"tolerance values must be finite numbers; artifact_refs at most {MAX_EVIDENCE_REFS_PER_RECEIPT} strings",
        )
    for item in refs or ():
        _exact_identity({"artifact_refs": item}, "artifact_refs", MAX_REF_CHARS)


def _canonical_digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _scan_forbidden_privacy_keys(value: Any, *, path: str = "") -> list[str]:
    violations: list[str] = []
    if isinstance(value, Mapping):
        for k, v in value.items():
            clean_k = str(k).strip().lower()
            loc = f"{path}.{clean_k}" if path else clean_k
            if clean_k in FORBIDDEN_PRIVACY_KEYS:
                violations.append(loc)
            violations.extend(_scan_forbidden_privacy_keys(v, path=loc))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            violations.extend(_scan_forbidden_privacy_keys(item, path=f"{path}[{idx}]"))
    return violations


def classify_tool_outcome(
    *,
    outcome: str = "",
    reason: str = "",
    status_code: int | None = None,
    is_pending: bool = False,
) -> tuple[str, bool]:
    """Normalize broker/owner outcome + reason into (outcome_category, retryable)."""
    if is_pending:
        return "pending", False
    out_l = str(outcome or "").strip().lower()
    rsn_l = str(reason or "").strip().lower()

    if out_l in {"pending", "delegated", "in_progress", "queued", "running"}:
        return "pending", False
    if out_l in {"ok", "recorded", "completed", "success", "announced"}:
        if rsn_l.startswith("recall_unavailable:"):
            return "success", False
        return "success", False

    if (
        status_code == 429
        or "rate_limit" in rsn_l
        or "limit_exceeded" in rsn_l
        or "cap_reached" in rsn_l
        or "quota" in rsn_l
    ):
        return "rate_limited", True

    if (
        status_code == 504
        or "timeout" in rsn_l
        or "timed_out" in rsn_l
        or "deadline_exceeded" in rsn_l
    ):
        return "timeout", True

    if (
        "dataset_records_missing" in rsn_l
        or "symbols_not_in_store" in rsn_l
        or "daily_bars_store_missing" in rsn_l
        or "source_gap" in rsn_l
        or "no_data" in rsn_l
        or "empty_dataset" in rsn_l
    ):
        return "no_data", False

    if (
        status_code == 422
        or "invalid_parameters" in rsn_l
        or "invalid_body" in rsn_l
        or "invalid_cursor" in rsn_l
        or "expired_cursor" in rsn_l
        or "reproducibility_mismatch" in rsn_l
        or "result_unverified" in rsn_l
        or "validation" in rsn_l
        or "snapshot_binding_mismatch" in rsn_l
        or "invalid_research_mode" in rsn_l
    ):
        return "validation_failed", False

    if (
        status_code in {401, 403, 409}
        or out_l in {"refused", "denied", "revoked", "rejected"}
        or "forbidden" in rsn_l
        or "denied" in rsn_l
        or "revoked" in rsn_l
        or "mismatch" in rsn_l
        or "not_approved" in rsn_l
        or "not_authorized" in rsn_l
        or "not_allowed" in rsn_l
        or "outside_profile" in rsn_l
        or "activation_deferred" in rsn_l
        or "approval_required" in rsn_l
        or "unauthorized" in rsn_l
    ):
        return "refused", False

    if (
        out_l in {"unavailable", "error", "failed"}
        or (status_code is not None and (status_code >= 500 or status_code == 0))
        or "unreachable" in rsn_l
        or "unavailable" in rsn_l
        or "unconfigured" in rsn_l
        or "upstream" in rsn_l
        or "invalid_response" in rsn_l
    ):
        return "upstream_error", True

    if out_l in OUTCOME_CATEGORIES:
        return out_l, out_l in {"timeout", "upstream_error", "rate_limited"}

    return "upstream_error", True


def normalize_cost_measurement(raw_cost: Any) -> dict[str, Any]:
    """Normalize owner cost measurement with strict zero-with-source semantics.

    * Free (0) is ONLY preserved as numeric ``0.0`` when ``billing_kind == "owner_metered"``
      and an explicit non-unknown ``source`` is provided by the metering owner.
    * Missing cost data, or ``0`` without an explicit owner source, becomes ``"unknown"``
      with ``is_estimated=True``.
    """
    if not isinstance(raw_cost, Mapping):
        return {
            "unit": "unknown",
            "quantity": "unknown",
            "amount": "unknown",
            "currency": "unknown",
            "source": "unknown",
            "billing_kind": "unknown",
            "is_estimated": True,
            "estimation_basis": "owner_metering_absent",
        }

    raw_amount = raw_cost.get("amount", raw_cost.get("cost"))
    raw_qty = raw_cost.get("quantity")
    unit = _sanitize_text(raw_cost.get("unit") or "unknown", max_chars=40) or "unknown"
    currency = _sanitize_text(raw_cost.get("currency") or "unknown", max_chars=24) or "unknown"
    source = _sanitize_text(raw_cost.get("source") or raw_cost.get("cost_source") or "unknown", max_chars=120) or "unknown"
    billing_kind = _sanitize_text(raw_cost.get("billing_kind") or "", max_chars=40).lower()
    if billing_kind not in {"owner_metered", "model_estimate", "unknown"}:
        billing_kind = "unknown"
    is_estimated = raw_cost.get("is_estimated")
    estimation_basis = _sanitize_text(raw_cost.get("estimation_basis") or raw_cost.get("basis") or "", max_chars=120)

    def _valid_nonneg_num(val: Any) -> float | None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        f = float(val)
        if not math.isfinite(f) or f < 0.0:
            return None
        return round(f, 8)

    num_amount = _valid_nonneg_num(raw_amount)
    num_qty = _valid_nonneg_num(raw_qty)

    if num_amount is None:
        return {
            "unit": unit,
            "quantity": num_qty if num_qty is not None else "unknown",
            "amount": "unknown",
            "currency": currency,
            "source": source if source.lower() not in _UNVERIFIED_COST_SOURCES else "unknown",
            "billing_kind": billing_kind,
            "is_estimated": True,
            "estimation_basis": estimation_basis or "owner_metering_absent",
        }

    # Zero-with-source enforcement: 0 cost requires explicit owner-metered source!
    source_is_explicit = source.lower() not in _UNVERIFIED_COST_SOURCES
    if num_amount == 0.0 and (not source_is_explicit or billing_kind != "owner_metered"):
        return {
            "unit": unit,
            "quantity": num_qty if num_qty is not None else "unknown",
            "amount": "unknown",
            "currency": currency,
            "source": "unknown",
            "billing_kind": "unknown",
            "is_estimated": True,
            "estimation_basis": "zero_without_explicit_owner_source_marked_unknown",
        }

    # Positive metered cost still requires explicit source & currency to be non-estimated owner billing.
    if not source_is_explicit or currency.lower() == "unknown" or unit.lower() == "unknown":
        return {
            "unit": unit,
            "quantity": num_qty if num_qty is not None else "unknown",
            "amount": "unknown",
            "currency": currency,
            "source": "unknown",
            "billing_kind": "unknown",
            "is_estimated": True,
            "estimation_basis": estimation_basis or "incomplete_owner_cost_metadata",
        }

    resolved_estimated = bool(is_estimated) if isinstance(is_estimated, bool) else (billing_kind != "owner_metered")
    return {
        "unit": unit,
        "quantity": num_qty if num_qty is not None else "unknown",
        "amount": num_amount,
        "currency": currency,
        "source": source,
        "billing_kind": billing_kind or "owner_metered",
        "is_estimated": resolved_estimated,
        "estimation_basis": estimation_basis or ("owner_metered" if not resolved_estimated else "estimated"),
    }


def normalize_model_cost_estimate(raw_est: Any) -> dict[str, Any] | str:
    """Keep model pre-call cost estimates strictly separate from owner billing."""
    if not isinstance(raw_est, Mapping):
        return "unknown"
    raw_amount = raw_est.get("amount", raw_est.get("cost"))
    amount: float | str = "unknown"
    if not isinstance(raw_amount, bool) and isinstance(raw_amount, (int, float)) and math.isfinite(float(raw_amount)) and float(raw_amount) >= 0.0:
        amount = round(float(raw_amount), 8)
    return {
        "amount": amount,
        "currency": _sanitize_text(raw_est.get("currency") or "unknown", max_chars=24) or "unknown",
        "unit": _sanitize_text(raw_est.get("unit") or "unknown", max_chars=40) or "unknown",
        "billing_kind": "model_estimate",
        "is_estimated": True,
        "basis": _sanitize_text(raw_est.get("basis") or "model_pre_call_estimate", max_chars=120),
    }


def normalize_reproducibility(raw_repro: Any) -> dict[str, Any]:
    """Normalize reproducibility block with explicit pending/verified/diverged/unavailable states."""
    if not isinstance(raw_repro, Mapping):
        return {
            "status": "unavailable",
            "input_digest": "unknown",
            "result_digest": "unknown",
            "code_digest": "unknown",
            "env_digest": "unknown",
            "verifier": "unknown",
            "replayed_at": None,
            "tolerance": {"abs_tol": None, "rel_tol": None},
            "replay_receipt_ref": None,
            "original_attempt_id": None,
        }

    def _digest_or_unknown(val: Any) -> str:
        text = _sanitize_text(val or "", max_chars=128)
        return text if text and text.lower() != "none" else "unknown"

    input_d = _digest_or_unknown(raw_repro.get("input_digest"))
    result_d = _digest_or_unknown(raw_repro.get("result_digest"))
    code_d = _digest_or_unknown(raw_repro.get("code_digest"))
    env_d = _digest_or_unknown(raw_repro.get("env_digest"))

    raw_status = _sanitize_text(raw_repro.get("status") or "", max_chars=32).lower()
    if raw_status not in REPRODUCIBILITY_STATUSES:
        has_any_digest = any(d != "unknown" for d in (input_d, result_d, code_d, env_d))
        raw_status = "pending" if has_any_digest else "unavailable"

    raw_tol = raw_repro.get("tolerance") if isinstance(raw_repro.get("tolerance"), Mapping) else {}
    abs_tol = raw_tol.get("abs_tol")
    rel_tol = raw_tol.get("rel_tol")
    clean_abs = float(abs_tol) if isinstance(abs_tol, (int, float)) and not isinstance(abs_tol, bool) and math.isfinite(float(abs_tol)) else None
    clean_rel = float(rel_tol) if isinstance(rel_tol, (int, float)) and not isinstance(rel_tol, bool) and math.isfinite(float(rel_tol)) else None

    return {
        "status": raw_status,
        "input_digest": input_d,
        "result_digest": result_d,
        "code_digest": code_d,
        "env_digest": env_d,
        "verifier": _sanitize_text(raw_repro.get("verifier") or "unknown", max_chars=120) or "unknown",
        "replayed_at": _sanitize_text(raw_repro.get("replayed_at") or "", max_chars=64) or None,
        "tolerance": {"abs_tol": clean_abs, "rel_tol": clean_rel},
        "replay_receipt_ref": _sanitize_text(raw_repro.get("replay_receipt_ref") or "", max_chars=MAX_REF_CHARS) or None,
        "original_attempt_id": _sanitize_text(raw_repro.get("original_attempt_id") or "", max_chars=120) or None,
    }


def _clean_evidence_refs(raw_refs: Any) -> list[str]:
    if not isinstance(raw_refs, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_refs:
        ref = _sanitize_text(item, max_chars=MAX_REF_CHARS)
        if ref and ref not in seen:
            seen.add(ref)
            out.append(ref)
            if len(out) >= MAX_EVIDENCE_REFS_PER_RECEIPT:
                break
    return out


def normalize_evidence_quality(raw_eq: Any) -> dict[str, Any]:
    """Validate and normalize owner/verifier-sourced 4-dimension evidence quality.

    Persona self-assessment is strictly forbidden (raises ``ToolMeasurementError`` 403).
    Any missing dimension is explicitly listed in ``missing_dimensions``.
    """
    if raw_eq is None:
        checks = {
            dim: {
                "status": "missing",
                "reason": "owner_quality_assessment_absent",
                "evidence_refs": [],
            }
            for dim in QUALITY_CHECK_DIMENSIONS
        }
        return {
            "assessed_by": "unknown",
            "persona_self_assessment_allowed": False,
            "checks": checks,
            "missing_dimensions": list(QUALITY_CHECK_DIMENSIONS),
            "evidence_refs": [],
            "overall_status": "incomplete",
        }

    if not isinstance(raw_eq, Mapping):
        raise ToolMeasurementError("invalid_evidence_quality", 422, "evidence_quality must be an object")

    if raw_eq.get("persona_self_assessment_allowed") is True:
        raise ToolMeasurementError(
            "persona_self_assessment_forbidden",
            403,
            "evidence quality must be supplied by owner/verifier, never Persona self-assessment",
        )

    assessed_by = _sanitize_text(raw_eq.get("assessed_by") or "unknown", max_chars=120) or "unknown"
    low_assessor = assessed_by.lower()
    if any(low_assessor == p or low_assessor.startswith(p) for p in _SELF_ASSESSOR_PREFIXES):
        raise ToolMeasurementError(
            "persona_self_assessment_forbidden",
            403,
            f"evidence quality assessor {assessed_by!r} cannot be Persona/model self-assessment",
        )

    raw_checks = raw_eq.get("checks") if isinstance(raw_eq.get("checks"), Mapping) else raw_eq
    checks: dict[str, dict[str, Any]] = {}
    all_refs: list[str] = _clean_evidence_refs(raw_eq.get("evidence_refs"))
    missing_dims: list[str] = []
    failed_dims: list[str] = []
    pending_dims: list[str] = []

    for dim in QUALITY_CHECK_DIMENSIONS:
        entry = raw_checks.get(dim) if isinstance(raw_checks, Mapping) else None
        if isinstance(entry, Mapping):
            st = _sanitize_text(entry.get("status") or "missing", max_chars=24).lower()
            if st not in QUALITY_CHECK_STATUSES:
                st = "missing"
            rsn = _sanitize_text(entry.get("reason") or f"{dim}_{st}", max_chars=MAX_REASON_CHARS)
            refs = _clean_evidence_refs(entry.get("evidence_refs"))
        elif isinstance(entry, str) and entry.strip().lower() in QUALITY_CHECK_STATUSES:
            st = entry.strip().lower()
            rsn = f"{dim}_{st}"
            refs = []
        else:
            st = "missing"
            rsn = f"{dim}_not_reported_by_owner"
            refs = []
        checks[dim] = {"status": st, "reason": rsn, "evidence_refs": refs}
        for r in refs:
            if r not in all_refs and len(all_refs) < MAX_EVIDENCE_REFS_PER_RECEIPT:
                all_refs.append(r)
        if st == "missing":
            missing_dims.append(dim)
        elif st == "fail":
            failed_dims.append(dim)
        elif st == "pending":
            pending_dims.append(dim)

    if failed_dims:
        overall = "failed"
    elif missing_dims:
        overall = "incomplete"
    elif pending_dims:
        overall = "pending"
    else:
        overall = "verified"

    return {
        "assessed_by": assessed_by,
        "persona_self_assessment_allowed": False,
        "checks": checks,
        "missing_dimensions": missing_dims,
        "evidence_refs": all_refs[:MAX_EVIDENCE_REFS_PER_RECEIPT],
        "overall_status": overall,
    }


def normalize_timing(raw_timing: Any, *, outcome_category: str, default_retryable: bool) -> dict[str, Any]:
    """Normalize timing fields with explicit monotonic duration and unknown/pending handling."""
    if not isinstance(raw_timing, Mapping):
        return {
            "queued_at": None,
            "started_at": None,
            "completed_at": None,
            "monotonic_duration_ms": "unknown",
            "owner_duration_ms": "unknown",
            "queue_wait_ms": "unknown",
            "retryable": default_retryable,
            "terminal": outcome_category != "pending",
        }

    def _ms_or_unknown(val: Any) -> int | str:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return "unknown"
        f = float(val)
        if not math.isfinite(f) or f < 0.0:
            return "unknown"
        return int(round(f))

    queued_at = _sanitize_text(raw_timing.get("queued_at") or "", max_chars=64) or None
    started_at = _sanitize_text(raw_timing.get("started_at") or "", max_chars=64) or None
    completed_at = _sanitize_text(raw_timing.get("completed_at") or "", max_chars=64) or None
    if outcome_category == "pending":
        completed_at = None

    raw_retryable = raw_timing.get("retryable")
    retryable = raw_retryable if isinstance(raw_retryable, bool) else default_retryable
    return {
        "queued_at": queued_at,
        "started_at": started_at,
        "completed_at": completed_at,
        "monotonic_duration_ms": _ms_or_unknown(raw_timing.get("monotonic_duration_ms", raw_timing.get("duration_ms"))),
        "owner_duration_ms": _ms_or_unknown(raw_timing.get("owner_duration_ms")),
        "queue_wait_ms": _ms_or_unknown(raw_timing.get("queue_wait_ms")),
        "retryable": retryable,
        "terminal": outcome_category != "pending",
    }


def validate_and_normalize_receipt(
    raw: Mapping[str, Any],
    *,
    expected_tenant_id: str,
    expected_persona_id: str,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Validate producer, tenant, persona, privacy, cost, timing, reproducibility, and quality."""
    if not isinstance(raw, Mapping):
        raise ToolMeasurementError("invalid_receipt", 422, "receipt payload must be an object")

    violations = _scan_forbidden_privacy_keys(raw)
    if violations:
        raise ToolMeasurementError(
            "privacy_violation_forbidden_field",
            403,
            f"receipt contains forbidden raw/secret field(s): {', '.join(violations[:5])}",
            extra={"forbidden_fields": violations[:10]},
        )

    _require_exact_class_markers(raw, "invalid_receipt_identity")
    raw_cost = raw.get("cost") if isinstance(raw.get("cost"), Mapping) else {}
    for key in ("source", "cost_source"):
        _exact_identity(raw_cost, key, 120, "invalid_receipt_identity")

    source_kind = _sanitize_text(raw.get("source_kind") or "", max_chars=64).lower()
    if source_kind in FORBIDDEN_RECEIPT_SOURCE_KINDS:
        raise ToolMeasurementError(
            "unverified_receipt_provenance",
            403,
            f"receipt source_kind {source_kind!r} is forbidden; never infer tool calls from natural language",
        )
    if source_kind not in VERIFIED_RECEIPT_SOURCE_KINDS:
        raise ToolMeasurementError(
            "unverified_receipt_provenance",
            403,
            f"receipt source_kind must be a verified owner receipt kind, got {source_kind!r}",
        )

    tenant_id = _exact_identity(raw, "tenant_id", 120, "invalid_receipt_identity")
    persona_id = _exact_identity(raw, "persona_id", 120, "invalid_receipt_identity")
    if not tenant_id or tenant_id != str(expected_tenant_id or "").strip():
        raise ToolMeasurementError("tenant_mismatch", 403, "receipt tenant_id does not match authenticated tenant scope")
    if not persona_id or persona_id != str(expected_persona_id or "").strip():
        raise ToolMeasurementError("persona_mismatch", 403, "receipt persona_id does not match target persona")

    source_event_id = _exact_identity(raw, "source_event_id", 160, "invalid_receipt_identity") or ""
    attempt_id = _exact_identity(raw, "attempt_id", 160, "invalid_receipt_identity") or ""
    work_ref = _exact_identity(raw, "work_ref", 200, "invalid_receipt_identity") or ""
    run_ref = _sanitize_text(raw.get("run_ref") or "", max_chars=160)
    producer = _exact_identity(raw, "producer", 120, "invalid_receipt_identity") or ""
    producer_revision = _exact_identity(raw, "producer_revision", 120, "invalid_receipt_identity") or "unknown"
    effective_tool = _sanitize_text(raw.get("effective_tool") or raw.get("tool") or "", max_chars=120)
    tool_version = _sanitize_text(raw.get("tool_version") or "unknown", max_chars=80) or "unknown"
    profile_revision = _sanitize_text(raw.get("profile_revision") or "unknown", max_chars=120) or "unknown"

    if not source_event_id or not attempt_id or not work_ref or not producer or not effective_tool:
        raise ToolMeasurementError(
            "receipt_identity_incomplete",
            422,
            "source_event_id, attempt_id, work_ref, producer, and effective_tool are required",
        )
    if any(producer.lower().startswith(p) for p in _SELF_ASSESSOR_PREFIXES):
        raise ToolMeasurementError(
            "unverified_receipt_provenance",
            403,
            f"receipt producer {producer!r} cannot be Persona/model self-report",
        )

    raw_outcome_cat = _sanitize_text(raw.get("outcome_category") or "", max_chars=40).lower()
    raw_outcome = _sanitize_text(raw.get("outcome") or "", max_chars=40)
    raw_reason = _sanitize_text(raw.get("reason") or "", max_chars=MAX_REASON_CHARS)
    raw_status_code = raw.get("status_code")
    status_code_int = raw_status_code if isinstance(raw_status_code, int) and not isinstance(raw_status_code, bool) else None
    if raw_outcome_cat in OUTCOME_CATEGORIES:
        outcome_category = raw_outcome_cat
        default_retryable = outcome_category in {"timeout", "upstream_error", "rate_limited"}
    else:
        outcome_category, default_retryable = classify_tool_outcome(
            outcome=raw_outcome,
            reason=raw_reason,
            status_code=status_code_int,
        )

    raw_alpha = _sanitize_text(raw.get("strategy_alpha_status") or "", max_chars=40).lower()
    if raw_alpha not in STRATEGY_ALPHA_STATUSES:
        raw_alpha = "unknown" if outcome_category in FAILURE_OUTCOME_CATEGORIES else "not_applicable"
    # Never conflate a tool execution failure with strategy having no alpha.
    if outcome_category in FAILURE_OUTCOME_CATEGORIES and raw_alpha == "strategy_no_alpha":
        raw_alpha = "unknown"

    cost = normalize_cost_measurement(raw.get("cost"))
    model_cost_estimate = normalize_model_cost_estimate(raw.get("model_cost_estimate"))
    timing = normalize_timing(
        raw.get("timing"),
        outcome_category=outcome_category,
        default_retryable=default_retryable,
    )
    reproducibility = normalize_reproducibility(raw.get("reproducibility"))
    evidence_quality = normalize_evidence_quality(raw.get("evidence_quality"))

    normalized: dict[str, Any] = {
        "schema_version": TOOL_RECEIPT_MEASUREMENT_SCHEMA_VERSION,
        "source_event_id": source_event_id,
        "attempt_id": attempt_id,
        "work_ref": work_ref,
        "run_ref": run_ref or "unknown",
        "run_id": _sanitize_text(raw.get("run_id") or "", max_chars=160) or None,
        "tool_call_id": _sanitize_text(raw.get("tool_call_id") or "", max_chars=160) or None,
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "producer": producer,
        "producer_revision": producer_revision,
        "source_kind": source_kind,
        "effective_tool": effective_tool,
        "tool_version": tool_version,
        "server_id": _sanitize_text(raw.get("server_id") or "unknown", max_chars=120) or "unknown",
        "schema_digest": _sanitize_text(raw.get("schema_digest") or "unknown", max_chars=128) or "unknown",
        "profile_revision": profile_revision,
        "param_digest": _sanitize_text(raw.get("param_digest") or "unknown", max_chars=128) or "unknown",
        "trace_id": _sanitize_text(raw.get("trace_id") or "", max_chars=160) or None,
        "governance_decision_id": _sanitize_text(raw.get("governance_decision_id") or "", max_chars=160) or None,
        "outcome": raw_outcome or outcome_category,
        "outcome_category": outcome_category,
        "reason": raw_reason,
        "strategy_alpha_status": raw_alpha,
        "cost": cost,
        "model_cost_estimate": model_cost_estimate,
        "timing": timing,
        "reproducibility": reproducibility,
        "evidence_quality": evidence_quality,
        "artifact_refs": _clean_evidence_refs(raw.get("artifact_refs")),
        "recorded_at": _utc_now(now_fn),
    }
    _keep_simulation_class(raw, normalized)
    # Deterministic content digest over the immutable receipt identity + metrics (excluding recorded_at).
    digest_body = {k: v for k, v in normalized.items() if k != "recorded_at"}
    normalized["receipt_digest"] = _canonical_digest(digest_body)
    return normalized


def validate_and_normalize_replay_receipt(
    raw: Mapping[str, Any],
    *,
    expected_tenant_id: str,
    expected_persona_id: str,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Validate an independent replay verification receipt linked to an original attempt."""
    if not isinstance(raw, Mapping):
        raise ToolMeasurementError("invalid_replay_receipt", 422, "replay receipt must be an object")
    violations = _scan_forbidden_privacy_keys(raw)
    if violations:
        raise ToolMeasurementError(
            "privacy_violation_forbidden_field",
            403,
            f"replay receipt contains forbidden field(s): {', '.join(violations[:5])}",
        )
    _require_exact_class_markers(raw, "invalid_replay_identity")
    _require_exact_replay_values(raw)
    tenant_id = _exact_identity(raw, "tenant_id", 120)
    persona_id = _exact_identity(raw, "persona_id", 120)
    if not tenant_id or tenant_id != str(expected_tenant_id or "").strip():
        raise ToolMeasurementError("tenant_mismatch", 403, "replay receipt tenant_id mismatch")
    if not persona_id or persona_id != str(expected_persona_id or "").strip():
        raise ToolMeasurementError("persona_mismatch", 403, "replay receipt persona_id mismatch")

    replay_receipt_id = _exact_identity(raw, "replay_receipt_id", 160)
    original_attempt_id = _exact_identity(raw, "original_attempt_id", 160)
    original_source_event_id = _exact_identity(raw, "original_source_event_id", 160)
    # Only an absent or null source means omitted; a blank one is not a request to resolve it.
    if original_source_event_id == "":
        raise ToolMeasurementError("invalid_replay_identity", 422, "original_source_event_id must not be blank")
    work_ref = _exact_identity(raw, "work_ref", 200)
    verifier = _exact_identity(raw, "verifier", 120)
    status_val = (_exact_identity(raw, "status", 32) or "").lower()
    replayed_at = _exact_identity(raw, "replayed_at", 64)
    # A blank time would be server-stamped yet compared as supplied, so a retry would conflict.
    if replayed_at == "":
        raise ToolMeasurementError("invalid_replay_identity", 422, "replayed_at must not be blank")
    digests = {
        key: _exact_identity(raw, key, 128) or "unknown"
        for key in ("input_digest", "result_digest", "code_digest", "env_digest")
    }
    replay_receipt_ref = _exact_identity(raw, "replay_receipt_ref", MAX_REF_CHARS)
    if replay_receipt_ref == "" and raw["replay_receipt_ref"]:
        raise ToolMeasurementError("invalid_replay_identity", 422, "replay_receipt_ref must not be blank")
    if not replay_receipt_id or not original_attempt_id or not work_ref or not verifier:
        raise ToolMeasurementError(
            "replay_receipt_identity_incomplete",
            422,
            "replay_receipt_id, original_attempt_id, work_ref, and verifier are required",
        )
    if any(verifier.lower().startswith(p) for p in _SELF_ASSESSOR_PREFIXES):
        raise ToolMeasurementError(
            "persona_self_assessment_forbidden",
            403,
            f"replay verifier {verifier!r} cannot be Persona/model self-report",
        )
    if status_val not in REPRODUCIBILITY_STATUSES:
        raise ToolMeasurementError(
            "invalid_reproducibility_status",
            422,
            f"reproducibility status must be one of {sorted(REPRODUCIBILITY_STATUSES)}",
        )
    raw_tol = raw.get("tolerance") if isinstance(raw.get("tolerance"), Mapping) else {}
    abs_tol = raw_tol.get("abs_tol")
    rel_tol = raw_tol.get("rel_tol")
    normalized = {
        "schema_version": REPLAY_RECEIPT_SCHEMA_VERSION,
        "replay_receipt_id": replay_receipt_id,
        "original_attempt_id": original_attempt_id,
        "original_source_event_id": original_source_event_id,
        "work_ref": work_ref,
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "verifier": verifier,
        "status": status_val,
        "replayed_at": replayed_at or _utc_now(now_fn),
        **digests,
        "tolerance": {
            "abs_tol": float(abs_tol) if isinstance(abs_tol, (int, float)) and not isinstance(abs_tol, bool) else None,
            "rel_tol": float(rel_tol) if isinstance(rel_tol, (int, float)) and not isinstance(rel_tol, bool) else None,
        },
        "replay_receipt_ref": replay_receipt_ref or f"replay_receipt:{replay_receipt_id}"[:MAX_REF_CHARS],
        "artifact_refs": _clean_evidence_refs(raw.get("artifact_refs")),
        "recorded_at": _utc_now(now_fn),
    }
    _keep_simulation_class(raw, normalized)
    return normalized


def _receipt_dedup_key(receipt: Mapping[str, Any]) -> str:
    return "|".join((
        str(receipt.get("source_event_id") or ""),
        str(receipt.get("attempt_id") or ""),
        str(receipt.get("producer") or ""),
        str(receipt.get("producer_revision") or "unknown"),
    ))


def _is_simulated_evidence(evidence: Mapping[str, Any]) -> bool:
    """Classify a receipt or replay as simulated, using the P03 consumer's definition."""
    # Imported lazily: tool_experience imports this module.
    from services.persona.tool_experience import _SIMULATION_PRODUCER_TOKENS, _is_simulated_receipt

    verifier_tokens = re.split(r"[-_:/.\s]+", str(evidence.get("verifier") or "").strip().lower())
    cost = evidence.get("cost") if isinstance(evidence.get("cost"), Mapping) else {}
    # ``cost.cost_source`` is an accepted alias, and incomplete billing clears it on normalization.
    return (
        _is_simulated_receipt(evidence)
        or _is_simulated_receipt({"cost": {"source": cost.get("cost_source")}})
        or any(t in _SIMULATION_PRODUCER_TOKENS for t in verifier_tokens)
    )


def _keep_simulation_class(raw: Mapping[str, Any], normalized: dict[str, Any]) -> None:
    """Persist ``is_simulation`` when normalization would otherwise turn simulated evidence into real."""
    if _is_simulated_evidence(raw) and not _is_simulated_evidence(normalized):
        normalized["is_simulation"] = True


def _replay_identifies_receipt(replay: Mapping[str, Any], receipt: Mapping[str, Any]) -> bool:
    """True when the replay names this receipt: tenant, persona, work, attempt and source event."""
    for replay_key, receipt_key in (
        ("tenant_id", "tenant_id"),
        ("persona_id", "persona_id"),
        ("work_ref", "work_ref"),
        ("original_attempt_id", "attempt_id"),
        ("original_source_event_id", "source_event_id"),
    ):
        value = str(replay.get(replay_key) or "")
        if not value or value != str(receipt.get(receipt_key) or ""):
            return False
    return True


def _has_unattributed_backfill(receipt: Mapping[str, Any]) -> bool:
    """True for a replay verdict written onto a receipt without binding it to that source event.

    Ingested evidence still matches the receipt digest, and the replay writer records the event it
    bound. Anything else came from the older attempt-wide backfill and proves nothing on its own.
    """
    repro = receipt.get("reproducibility") or {}
    written_by_replay = repro.get("replay_receipt_ref") or repro.get("original_attempt_id")
    if not written_by_replay or repro.get("bound_source_event_id") == receipt.get("source_event_id"):
        return False
    body = {k: v for k, v in receipt.items() if k not in ("recorded_at", "receipt_digest")}
    return _canonical_digest(body) != receipt.get("receipt_digest")


def _default_measurement_state() -> dict[str, Any]:
    return {
        "schema_version": TOOL_MEASUREMENTS_SCHEMA_VERSION,
        "receipts": [],
        "replay_receipts": [],
        "work_summaries": {},
        "updated_at": None,
    }


def _recompute_work_summary(
    work_ref: str,
    receipts: Sequence[Mapping[str, Any]],
    replays: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Deterministically derive work-level summary from deduplicated receipts & linked replays."""
    sorted_receipts = sorted(
        receipts,
        key=lambda r: (
            str((r.get("timing") or {}).get("started_at") or r.get("recorded_at") or ""),
            str(r.get("attempt_id") or ""),
            str(r.get("source_event_id") or ""),
        ),
    )
    distinct_attempts: dict[str, dict[str, Any]] = {}
    for rec in sorted_receipts:
        aid = str(rec.get("attempt_id") or "")
        prev = distinct_attempts.get(aid)
        if prev is None:
            distinct_attempts[aid] = dict(rec)
        else:
            # Prefer higher terminal precedence for the same attempt_id (e.g. pending -> success).
            prev_p = _OUTCOME_PRECEDENCE.get(str(prev.get("outcome_category") or "pending"), 0)
            curr_p = _OUTCOME_PRECEDENCE.get(str(rec.get("outcome_category") or "pending"), 0)
            if curr_p >= prev_p:
                distinct_attempts[aid] = dict(rec)

    ordered_attempts = list(distinct_attempts.values())
    # Converge work terminal outcome monotonically: success overrides earlier timeout/pending.
    best_attempt = max(
        ordered_attempts,
        key=lambda r: (
            _OUTCOME_PRECEDENCE.get(str(r.get("outcome_category") or "pending"), 0),
            str((r.get("timing") or {}).get("completed_at") or r.get("recorded_at") or ""),
            str(r.get("attempt_id") or ""),
        ),
    )
    work_outcome = str(best_attempt.get("outcome_category") or "pending")

    # Cost aggregation across distinct attempts (zero-with-source vs unknown preserved!).
    metered_totals_by_currency: dict[str, float] = {}
    metered_cost_attempts = 0
    zero_with_source_attempts = 0
    unknown_cost_attempts = 0
    cost_units: list[str] = []
    cost_sources: list[str] = []

    by_outcome: dict[str, int] = {}
    durations_ms: list[int] = []
    tool_versions: list[str] = []
    producers: list[str] = []
    alpha_statuses: list[str] = []

    for att in ordered_attempts:
        oc = str(att.get("outcome_category") or "pending")
        by_outcome[oc] = by_outcome.get(oc, 0) + 1

        cost = att.get("cost") if isinstance(att.get("cost"), Mapping) else {}
        amt = cost.get("amount")
        curr = str(cost.get("currency") or "unknown")
        unit = str(cost.get("unit") or "unknown")
        src = str(cost.get("source") or "unknown")
        if isinstance(amt, (int, float)) and not isinstance(amt, bool) and cost.get("billing_kind") == "owner_metered":
            metered_cost_attempts += 1
            if float(amt) == 0.0:
                zero_with_source_attempts += 1
            metered_totals_by_currency[curr] = round(metered_totals_by_currency.get(curr, 0.0) + float(amt), 8)
            if unit not in cost_units:
                cost_units.append(unit)
            if src not in cost_sources:
                cost_sources.append(src)
        else:
            unknown_cost_attempts += 1

        timing = att.get("timing") if isinstance(att.get("timing"), Mapping) else {}
        dur = timing.get("monotonic_duration_ms")
        if isinstance(dur, int) and not isinstance(dur, bool):
            durations_ms.append(dur)

        tv = str(att.get("tool_version") or "unknown")
        if tv not in tool_versions:
            tool_versions.append(tv)
        prod = str(att.get("producer") or "unknown")
        if prod not in producers:
            producers.append(prod)
        ast = str(att.get("strategy_alpha_status") or "not_applicable")
        if ast not in alpha_statuses:
            alpha_statuses.append(ast)

    # Link independent replay receipts for this work without adding attempts or cost.
    # Only replays of the same class as the receipt deciding this work may speak for it.
    decided_simulated = _is_simulated_evidence(best_attempt)
    same_class = [r for r in sorted_receipts if _is_simulated_evidence(r) == decided_simulated]
    linked_replays = [
        dict(rp)
        for rp in replays
        if _is_simulated_evidence(rp) == decided_simulated
        and any(_replay_identifies_receipt(rp, rec) for rec in same_class)
    ]
    repro_status = str((best_attempt.get("reproducibility") or {}).get("status") or "unavailable")
    latest_replay_ref: str | None = None
    if not linked_replays and _has_unattributed_backfill(best_attempt):
        repro = best_attempt["reproducibility"]
        digests = [repro.get(f"{k}_digest") for k in ("input", "result", "code", "env")]
        repro_status = "pending" if any(d not in (None, "", "unknown") for d in digests) else "unavailable"
    if linked_replays:
        # Diverged overrides verified if any independent replay diverged; verified overrides pending/unavailable.
        statuses = {str(rp.get("status") or "pending") for rp in linked_replays}
        if "diverged" in statuses:
            repro_status = "diverged"
        elif "verified" in statuses:
            repro_status = "verified"
        elif "pending" in statuses:
            repro_status = "pending"
        else:
            repro_status = "unavailable"
        latest_replay_ref = str(linked_replays[-1].get("replay_receipt_ref") or "") or None

    eq = best_attempt.get("evidence_quality") if isinstance(best_attempt.get("evidence_quality"), Mapping) else {}
    return {
        "work_ref": work_ref,
        "tenant_id": best_attempt.get("tenant_id"),
        "persona_id": best_attempt.get("persona_id"),
        "effective_tool": best_attempt.get("effective_tool"),
        "tool_versions": tool_versions,
        "producers": producers,
        "profile_revision": best_attempt.get("profile_revision", "unknown"),
        "work_outcome": work_outcome,
        "terminal": work_outcome != "pending",
        "strategy_alpha_status": best_attempt.get("strategy_alpha_status", "not_applicable"),
        "strategy_alpha_statuses": alpha_statuses,
        "receipt_count": len(sorted_receipts),
        "attempt_count": len(ordered_attempts),
        "retry_count": max(0, len(ordered_attempts) - 1),
        "attempt_ids": [str(a.get("attempt_id") or "") for a in ordered_attempts],
        "outcome_counts": by_outcome,
        "cost_summary": {
            "owner_metered_totals_by_currency": metered_totals_by_currency,
            "metered_cost_attempts": metered_cost_attempts,
            "zero_with_source_attempts": zero_with_source_attempts,
            "unknown_cost_attempts": unknown_cost_attempts,
            "units": cost_units or ["unknown"],
            "sources": cost_sources or ["unknown"],
            "has_unknown_cost": unknown_cost_attempts > 0,
        },
        "timing_summary": {
            "total_monotonic_duration_ms": sum(durations_ms) if durations_ms else "unknown",
            "latest_monotonic_duration_ms": durations_ms[-1] if durations_ms else "unknown",
            "measured_attempts": len(durations_ms),
        },
        "reproducibility_status": repro_status,
        "replay_count": len(linked_replays),
        "latest_replay_receipt_ref": latest_replay_ref,
        "evidence_quality_status": str(eq.get("overall_status") or "incomplete"),
        "evidence_quality_missing_dimensions": list(eq.get("missing_dimensions") or []),
        "evidence_quality_assessed_by": str(eq.get("assessed_by") or "unknown"),
        "updated_at": str(best_attempt.get("recorded_at") or ""),
    }


def _prune_bounded_measurement_state(state: dict[str, Any]) -> dict[str, Any]:
    """Enforce hard in-record caps synchronously on write (0 unbounded growth)."""
    receipts = list(state.get("receipts") or [])
    if len(receipts) > MAX_RECEIPT_RECORDS_PER_PERSONA:
        # Evict oldest terminal receipts first; keep pending receipts if possible.
        pending = [r for r in receipts if str(r.get("outcome_category") or "") == "pending"]
        terminal = [r for r in receipts if str(r.get("outcome_category") or "") != "pending"]
        keep_terminal = max(0, MAX_RECEIPT_RECORDS_PER_PERSONA - len(pending))
        if keep_terminal > 0:
            receipts = (terminal[-keep_terminal:] + pending)[-MAX_RECEIPT_RECORDS_PER_PERSONA:]
        else:
            receipts = pending[-MAX_RECEIPT_RECORDS_PER_PERSONA:]

    replays = list(state.get("replay_receipts") or [])
    if len(replays) > MAX_REPLAY_RECEIPTS_PER_PERSONA:
        replays = replays[-MAX_REPLAY_RECEIPTS_PER_PERSONA:]

    # Rebuild work summaries strictly from retained receipts, capped at MAX_WORK_SUMMARIES_PER_PERSONA.
    by_work: dict[str, list[dict[str, Any]]] = {}
    for rec in receipts:
        wref = str(rec.get("work_ref") or "")
        if wref:
            by_work.setdefault(wref, []).append(rec)

    work_summaries = {
        wref: _recompute_work_summary(wref, recs, replays)
        for wref, recs in by_work.items()
    }
    if len(work_summaries) > MAX_WORK_SUMMARIES_PER_PERSONA:
        ordered_keys = sorted(
            work_summaries.keys(),
            key=lambda k: (
                0 if work_summaries[k].get("terminal") else 1,
                str(work_summaries[k].get("updated_at") or ""),
                k,
            ),
        )
        drop_count = len(work_summaries) - MAX_WORK_SUMMARIES_PER_PERSONA
        for k in ordered_keys[:drop_count]:
            work_summaries.pop(k, None)

    return {
        "schema_version": TOOL_MEASUREMENTS_SCHEMA_VERSION,
        "receipts": receipts,
        "replay_receipts": replays,
        "work_summaries": work_summaries,
        "updated_at": state.get("updated_at"),
    }


def build_aggregate_metrics(
    receipts: Sequence[Mapping[str, Any]],
    work_summaries: Mapping[str, Mapping[str, Any]],
    replays: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute work-level success rate with traceable attempt and failure denominators."""
    total_works = len(work_summaries)
    terminal_works = sum(1 for w in work_summaries.values() if w.get("terminal"))
    pending_works = total_works - terminal_works
    successful_works = sum(1 for w in work_summaries.values() if w.get("work_outcome") == "success")
    failed_works = sum(
        1 for w in work_summaries.values() if str(w.get("work_outcome") or "") in FAILURE_OUTCOME_CATEGORIES
    )
    work_success_rate: float | str = (
        round(successful_works / terminal_works, 6) if terminal_works > 0 else "unknown"
    )

    attempt_outcome_counts: dict[str, int] = {cat: 0 for cat in sorted(OUTCOME_CATEGORIES)}
    work_outcome_counts: dict[str, int] = {cat: 0 for cat in sorted(OUTCOME_CATEGORIES)}
    strategy_alpha_counts: dict[str, int] = {}
    repro_counts: dict[str, int] = {st: 0 for st in sorted(REPRODUCIBILITY_STATUSES)}
    metered_totals: dict[str, float] = {}
    unknown_cost_attempts = 0
    zero_with_source_attempts = 0
    total_attempts = 0

    for w in work_summaries.values():
        wo = str(w.get("work_outcome") or "pending")
        work_outcome_counts[wo] = work_outcome_counts.get(wo, 0) + 1
        total_attempts += int(w.get("attempt_count") or 0)
        for cat, cnt in (w.get("outcome_counts") or {}).items():
            attempt_outcome_counts[cat] = attempt_outcome_counts.get(cat, 0) + int(cnt)
        cs = w.get("cost_summary") if isinstance(w.get("cost_summary"), Mapping) else {}
        for curr, amt in (cs.get("owner_metered_totals_by_currency") or {}).items():
            metered_totals[curr] = round(metered_totals.get(curr, 0.0) + float(amt), 8)
        unknown_cost_attempts += int(cs.get("unknown_cost_attempts") or 0)
        zero_with_source_attempts += int(cs.get("zero_with_source_attempts") or 0)
        rs = str(w.get("reproducibility_status") or "unavailable")
        repro_counts[rs] = repro_counts.get(rs, 0) + 1
        sa = str(w.get("strategy_alpha_status") or "not_applicable")
        strategy_alpha_counts[sa] = strategy_alpha_counts.get(sa, 0) + 1

    return {
        "work_denominator": total_works,
        "terminal_work_denominator": terminal_works,
        "pending_works": pending_works,
        "successful_works": successful_works,
        "failed_works": failed_works,
        "work_success_rate": work_success_rate,
        "attempt_denominator": total_attempts,
        "receipt_count": len(receipts),
        "replay_receipt_count": len(replays),
        "work_outcome_counts": work_outcome_counts,
        "attempt_outcome_counts": attempt_outcome_counts,
        "strategy_alpha_counts": strategy_alpha_counts,
        "reproducibility_counts": repro_counts,
        "owner_metered_cost_by_currency": metered_totals,
        "zero_with_source_attempts": zero_with_source_attempts,
        "unknown_cost_attempts": unknown_cost_attempts,
    }


def reconcile_tool_measurements(
    *,
    producer_receipts: Sequence[Mapping[str, Any]],
    persona_measurement_view: Mapping[str, Any],
    expected_tenant_id: str,
    expected_persona_id: str,
) -> dict[str, Any]:
    """Independently reconcile Gateway/Research producer receipts against Persona owner readback.

    Verifies per work_ref and overall:
    * tool_version agreement
    * monotonic duration_ms agreement
    * cost amount / unit / currency / zero-with-source / unknown agreement
    * terminal outcome agreement
    * deduplicated receipt_count, attempt_count, and work_count
    """
    mismatches: list[str] = []
    if str(persona_measurement_view.get("tenant_id") or "") != expected_tenant_id:
        mismatches.append("tenant_id_mismatch")
    if str(persona_measurement_view.get("persona_id") or "") != expected_persona_id:
        mismatches.append("persona_id_mismatch")

    # Deduplicate producer receipts the same way by canonical identity key.
    expected_by_key: dict[str, dict[str, Any]] = {}
    for raw in producer_receipts:
        norm = validate_and_normalize_receipt(
            raw,
            expected_tenant_id=expected_tenant_id,
            expected_persona_id=expected_persona_id,
        )
        key = _receipt_dedup_key(norm)
        if key not in expected_by_key:
            expected_by_key[key] = norm

    expected_by_work: dict[str, list[dict[str, Any]]] = {}
    for rec in expected_by_key.values():
        expected_by_work.setdefault(rec["work_ref"], []).append(rec)

    persona_works = persona_measurement_view.get("works")
    if not isinstance(persona_works, Mapping):
        persona_works = {}
    persona_receipts = persona_measurement_view.get("receipts")
    if not isinstance(persona_receipts, list):
        persona_receipts = []
    persona_replays = persona_measurement_view.get("replay_receipts")
    if not isinstance(persona_replays, list):
        persona_replays = []

    work_reports: dict[str, dict[str, Any]] = {}
    for wref, exp_recs in sorted(expected_by_work.items()):
        exp_summary = _recompute_work_summary(wref, exp_recs, persona_replays)
        got = persona_works.get(wref)
        if not isinstance(got, Mapping):
            mismatches.append(f"work_missing_in_persona_owner:{wref}")
            work_reports[wref] = {"matched": False, "reason": "missing_in_persona_owner"}
            continue
        w_diffs: list[str] = []
        if list(got.get("tool_versions") or []) != list(exp_summary["tool_versions"]):
            w_diffs.append(f"tool_versions:{got.get('tool_versions')}!={exp_summary['tool_versions']}")
        if got.get("work_outcome") != exp_summary["work_outcome"]:
            w_diffs.append(f"work_outcome:{got.get('work_outcome')}!={exp_summary['work_outcome']}")
        if int(got.get("receipt_count") or 0) != int(exp_summary["receipt_count"]):
            w_diffs.append(f"receipt_count:{got.get('receipt_count')}!={exp_summary['receipt_count']}")
        if int(got.get("attempt_count") or 0) != int(exp_summary["attempt_count"]):
            w_diffs.append(f"attempt_count:{got.get('attempt_count')}!={exp_summary['attempt_count']}")
        got_cost = got.get("cost_summary") if isinstance(got.get("cost_summary"), Mapping) else {}
        exp_cost = exp_summary["cost_summary"]
        if (
            got_cost.get("owner_metered_totals_by_currency") != exp_cost["owner_metered_totals_by_currency"]
            or got_cost.get("units") != exp_cost["units"]
            or got_cost.get("unknown_cost_attempts") != exp_cost["unknown_cost_attempts"]
            or got_cost.get("zero_with_source_attempts") != exp_cost["zero_with_source_attempts"]
        ):
            w_diffs.append(f"cost_summary:{got_cost}!={exp_cost}")
        got_timing = got.get("timing_summary") if isinstance(got.get("timing_summary"), Mapping) else {}
        exp_timing = exp_summary["timing_summary"]
        if got_timing.get("total_monotonic_duration_ms") != exp_timing["total_monotonic_duration_ms"]:
            w_diffs.append(
                f"duration_ms:{got_timing.get('total_monotonic_duration_ms')}!={exp_timing['total_monotonic_duration_ms']}"
            )
        if w_diffs:
            mismatches.extend(f"{wref}:{d}" for d in w_diffs)
        work_reports[wref] = {
            "matched": len(w_diffs) == 0,
            "work_outcome": got.get("work_outcome"),
            "tool_versions": got.get("tool_versions"),
            "receipt_count": got.get("receipt_count"),
            "attempt_count": got.get("attempt_count"),
            "cost_summary": got_cost,
            "timing_summary": got_timing,
            "reproducibility_status": got.get("reproducibility_status"),
            "evidence_quality_status": got.get("evidence_quality_status"),
            "diffs": w_diffs,
        }

    if len(persona_receipts) < len(expected_by_key):
        mismatches.append(f"receipt_count_underreported:{len(persona_receipts)}<{len(expected_by_key)}")

    return {
        "schema_version": "persona_tool_reconciliation_report.v1",
        "passed": len(mismatches) == 0,
        "tenant_id": expected_tenant_id,
        "persona_id": expected_persona_id,
        "expected_deduplicated_receipts": len(expected_by_key),
        "expected_work_count": len(expected_by_work),
        "persona_receipt_count": len(persona_receipts),
        "persona_work_count": len(persona_works),
        "works": work_reports,
        "mismatches": mismatches,
    }


class PersistentToolMeasurementOwner:
    """Single Persona-owner aggregator for tool usage receipts via atomic metadata CAS."""

    def __init__(
        self,
        persona_owner: Any,
        *,
        now_fn: Callable[[], datetime] | None = None,
        max_cas_retries: int = 16,
    ) -> None:
        self._persona_owner = persona_owner
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._max_cas_retries = max(1, int(max_cas_retries))

    def _load_persona(self, persona_id: str, tenant_id: str) -> dict[str, Any]:
        from services.persona.write_owner import PersonaNotFound

        try:
            persona = self._persona_owner.get(persona_id).model_dump(mode="json")
        except PersonaNotFound as exc:
            raise ToolMeasurementError("persona_not_found", 404, f"Persona {persona_id!r} not found") from exc
        if str(persona.get("tenant_id") or "").strip() != str(tenant_id or "").strip():
            # Strict tenant isolation: cross-tenant readback never reveals existence or data.
            raise ToolMeasurementError("persona_not_found", 404, "Persona not found")
        return persona

    @staticmethod
    def _extract_state(persona: Mapping[str, Any]) -> dict[str, Any]:
        meta = persona.get("metadata") if isinstance(persona.get("metadata"), Mapping) else {}
        raw = meta.get(TOOL_MEASUREMENTS_METADATA_KEY)
        if not isinstance(raw, Mapping):
            return _default_measurement_state()
        receipts = [dict(r) for r in (raw.get("receipts") or []) if isinstance(r, Mapping)]
        replays = [dict(r) for r in (raw.get("replay_receipts") or []) if isinstance(r, Mapping)]
        by_work: dict[str, list[dict[str, Any]]] = {}
        for rec in receipts:
            by_work.setdefault(str(rec.get("work_ref") or ""), []).append(rec)
        return {
            "schema_version": str(raw.get("schema_version") or TOOL_MEASUREMENTS_SCHEMA_VERSION),
            "receipts": receipts,
            "replay_receipts": replays,
            # Stored summaries may carry replay links made by older matching rules, so only their
            # keys (the capped work set) are trusted; content comes from the retained evidence.
            "work_summaries": {
                str(k): _recompute_work_summary(str(k), by_work[str(k)], replays)
                for k in (raw.get("work_summaries") or {})
                if str(k) in by_work
            },
            "updated_at": raw.get("updated_at"),
        }

    def record_receipts(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        receipts: Sequence[Mapping[str, Any]],
        actor_id: str,
    ) -> dict[str, Any]:
        """Idempotently ingest one or more verified owner receipts with atomic CAS convergence."""
        if not measurement_projection_enabled():
            raise ToolMeasurementError(
                "measurement_projection_disabled",
                503,
                "Tool measurement projection is disabled by PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED=false; "
                "owner receipts and historical readback remain intact.",
            )
        if not receipts:
            raise ToolMeasurementError("empty_receipts", 422, "at least one owner receipt is required")
        if len(receipts) > MAX_RECEIPTS_PER_BATCH:
            raise ToolMeasurementError("batch_too_large", 422, f"maximum {MAX_RECEIPTS_PER_BATCH} receipts per request")

        normalized_batch = [
            validate_and_normalize_receipt(
                r,
                expected_tenant_id=tenant_id,
                expected_persona_id=persona_id,
                now_fn=self._now_fn,
            )
            for r in receipts
        ]

        for _attempt in range(self._max_cas_retries):
            persona = self._load_persona(persona_id, tenant_id)
            state = self._extract_state(persona)
            existing_receipts = list(state["receipts"])
            existing_by_key = {_receipt_dedup_key(r): r for r in existing_receipts}
            existing_by_event = {str(r.get("source_event_id") or ""): r for r in existing_receipts}

            added = 0
            deduplicated = 0
            affected_works: list[str] = []
            results: list[dict[str, Any]] = []

            for norm in normalized_batch:
                key = _receipt_dedup_key(norm)
                ev_id = norm["source_event_id"]
                prior = existing_by_key.get(key)
                if prior is not None:
                    if str(prior.get("receipt_digest") or "") != norm["receipt_digest"]:
                        raise ToolMeasurementError(
                            "receipt_conflict",
                            409,
                            f"conflicting receipt payload for source_event_id={ev_id!r}, attempt_id={norm['attempt_id']!r}",
                        )
                    deduplicated += 1
                    results.append({
                        "source_event_id": ev_id,
                        "attempt_id": norm["attempt_id"],
                        "work_ref": norm["work_ref"],
                        "deduplicated": True,
                        "counted_as_new_attempt": False,
                    })
                    continue
                prior_ev = existing_by_event.get(ev_id)
                if prior_ev is not None:
                    raise ToolMeasurementError(
                        "receipt_conflict",
                        409,
                        f"source_event_id={ev_id!r} already recorded with different attempt or producer identity",
                    )
                # A retained replay outlives an evicted receipt: only that exact content may take it back.
                if any(
                    rp.get("original_receipt_digest") not in (None, norm["receipt_digest"])
                    and _replay_identifies_receipt(rp, norm)
                    for rp in state["replay_receipts"]
                ):
                    raise ToolMeasurementError(
                        "receipt_conflict",
                        409,
                        f"source_event_id={ev_id!r} differs from the receipt a retained replay verified",
                    )
                existing_receipts.append(norm)
                existing_by_key[key] = norm
                existing_by_event[ev_id] = norm
                added += 1
                if norm["work_ref"] not in affected_works:
                    affected_works.append(norm["work_ref"])
                results.append({
                    "source_event_id": ev_id,
                    "attempt_id": norm["attempt_id"],
                    "work_ref": norm["work_ref"],
                    "deduplicated": False,
                    "counted_as_new_attempt": True,
                })

            if added == 0:
                return {
                    "schema_version": TOOL_MEASUREMENTS_SCHEMA_VERSION,
                    "persona_id": persona_id,
                    "tenant_id": tenant_id,
                    "added": 0,
                    "deduplicated": deduplicated,
                    "results": results,
                    "affected_works": {
                        w: state["work_summaries"][w]
                        for w in {r["work_ref"] for r in normalized_batch}
                        if w in state["work_summaries"]
                    },
                }

            expected_state = copy.deepcopy(state)
            state["receipts"] = existing_receipts
            state["updated_at"] = _utc_now(self._now_fn)
            bounded = _prune_bounded_measurement_state(state)

            from services.persona.write_owner import PersonaConcurrentUpdate

            try:
                committed, _ = self._persona_owner.try_metadata_cas(
                    persona_id,
                    guard=lambda snap: (
                        snap.tenant_id == tenant_id
                        and self._extract_state(snap.model_dump(mode="json")) == expected_state
                    ),
                    metadata_updates={TOOL_MEASUREMENTS_METADATA_KEY: bounded},
                    actor_id=actor_id,
                )
            except PersonaConcurrentUpdate:
                continue
            if committed:
                return {
                    "schema_version": TOOL_MEASUREMENTS_SCHEMA_VERSION,
                    "persona_id": persona_id,
                    "tenant_id": tenant_id,
                    "added": added,
                    "deduplicated": deduplicated,
                    "results": results,
                    "affected_works": {
                        w: bounded["work_summaries"][w]
                        for w in affected_works
                        if w in bounded["work_summaries"]
                    },
                }

        raise ToolMeasurementError("concurrent_update_conflict", 409, "measurement CAS conflict after retries")

    def record_replay_receipt(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        replay_receipt: Mapping[str, Any],
        actor_id: str,
    ) -> dict[str, Any]:
        """Attach an independent replay verification receipt without double-counting attempts or cost."""
        if not measurement_projection_enabled():
            raise ToolMeasurementError(
                "measurement_projection_disabled",
                503,
                "Tool measurement projection is disabled by PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED=false",
            )
        norm_replay = validate_and_normalize_replay_receipt(
            replay_receipt,
            expected_tenant_id=tenant_id,
            expected_persona_id=persona_id,
            now_fn=self._now_fn,
        )
        replay_simulated = _is_simulated_evidence(norm_replay)
        supplied_source = norm_replay["original_source_event_id"]
        # A retry must repeat every supplied field; server-stamped times are not compared.
        unstable_keys = {"recorded_at"} | (set() if replay_receipt.get("replayed_at") else {"replayed_at"})

        for _attempt in range(self._max_cas_retries):
            persona = self._load_persona(persona_id, tenant_id)
            meta = copy.deepcopy(dict(persona.get("metadata") or {}))
            expected_meta = copy.deepcopy(meta)
            state = self._extract_state(persona)

            existing_replays = list(state["replay_receipts"])
            prior = next(
                (r for r in existing_replays if str(r.get("replay_receipt_id") or "") == norm_replay["replay_receipt_id"]),
                None,
            )
            if prior is not None:
                # A resolved source was not part of a request that omitted it.
                requested = (
                    {**prior, "original_source_event_id": None}
                    if prior.get("original_source_event_id_omitted")
                    else prior
                )
                if _is_simulated_evidence(prior) != replay_simulated or any(
                    requested.get(k) != v for k, v in norm_replay.items() if k not in unstable_keys
                ):
                    raise ToolMeasurementError(
                        "replay_receipt_conflict",
                        409,
                        f"replay_receipt_id={norm_replay['replay_receipt_id']!r} already recorded with different content",
                    )
                return {
                    "schema_version": REPLAY_RECEIPT_SCHEMA_VERSION,
                    "persona_id": persona_id,
                    "tenant_id": tenant_id,
                    "deduplicated": True,
                    "replay_receipt": prior,
                    "work_summary": state["work_summaries"].get(norm_replay["work_ref"]),
                }

            # The replay must identify exactly one original receipt of the same provenance.
            # An omitted source may resolve only to a match that is unique right now.
            targets = [
                r
                for r in state["receipts"]
                if _replay_identifies_receipt(
                    {**norm_replay, "original_source_event_id": supplied_source or r.get("source_event_id")}, r
                )
            ]
            if not targets:
                raise ToolMeasurementError(
                    "original_attempt_not_found",
                    404,
                    f"no receipt matches work_ref, original_attempt_id={norm_replay['original_attempt_id']!r} "
                    f"and source event for persona {persona_id!r}",
                )
            if len(targets) > 1:
                raise ToolMeasurementError(
                    "original_attempt_ambiguous",
                    409,
                    "several receipts share this work_ref and attempt; original_source_event_id must select one",
                )
            if _is_simulated_evidence(targets[0]) != replay_simulated:
                raise ToolMeasurementError(
                    "replay_provenance_mismatch",
                    409,
                    "simulated and real evidence cannot verify each other",
                )

            # Bind the replay to its resolved receipt so later or surviving events cannot inherit it.
            stored_replay = dict(norm_replay)
            stored_replay["original_receipt_digest"] = targets[0].get("receipt_digest")
            if not supplied_source:
                stored_replay["original_source_event_id"] = targets[0]["source_event_id"]
                stored_replay["original_source_event_id_omitted"] = True

            # Update the original receipt's reproducibility block in place (never adding a new attempt!).
            updated_receipts: list[dict[str, Any]] = []
            for rec in state["receipts"]:
                r_copy = dict(rec)
                if rec is targets[0]:
                    repro = dict(r_copy.get("reproducibility") or {})
                    repro.update({
                        "status": norm_replay["status"],
                        "verifier": norm_replay["verifier"],
                        "replayed_at": norm_replay["replayed_at"],
                        "tolerance": norm_replay["tolerance"],
                        "replay_receipt_ref": norm_replay["replay_receipt_ref"],
                        "original_attempt_id": norm_replay["original_attempt_id"],
                        "bound_source_event_id": targets[0]["source_event_id"],
                    })
                    r_copy["reproducibility"] = repro
                updated_receipts.append(r_copy)

            expected_state = copy.deepcopy(state)
            existing_replays.append(stored_replay)
            state["receipts"] = updated_receipts
            state["replay_receipts"] = existing_replays
            state["updated_at"] = _utc_now(self._now_fn)
            bounded = _prune_bounded_measurement_state(state)

            from services.persona.write_owner import PersonaConcurrentUpdate

            try:
                committed, _ = self._persona_owner.try_metadata_cas(
                    persona_id,
                    guard=lambda snap: self._extract_state(snap.model_dump(mode="json")) == expected_state,
                    metadata_updates={TOOL_MEASUREMENTS_METADATA_KEY: bounded},
                    actor_id=actor_id,
                )
            except PersonaConcurrentUpdate:
                continue
            if committed:
                return {
                    "schema_version": REPLAY_RECEIPT_SCHEMA_VERSION,
                    "persona_id": persona_id,
                    "tenant_id": tenant_id,
                    "deduplicated": False,
                    "replay_receipt": stored_replay,
                    "work_summary": bounded["work_summaries"].get(norm_replay["work_ref"]),
                }

        raise ToolMeasurementError("concurrent_update_conflict", 409, "replay receipt CAS conflict after retries")

    def get_measurements(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        work_ref: str | None = None,
        effective_tool: str | None = None,
        run_ref: str | None = None,
    ) -> dict[str, Any]:
        """Authorized tenant-scoped readback (handles legacy personas without measurement metadata)."""
        persona = self._load_persona(persona_id, tenant_id)
        meta = persona.get("metadata") if isinstance(persona.get("metadata"), Mapping) else {}
        legacy_record = TOOL_MEASUREMENTS_METADATA_KEY not in meta
        state = self._extract_state(persona)
        receipts = list(state["receipts"])
        replays = list(state["replay_receipts"])

        clean_work = str(work_ref or "").strip(" ") or None
        clean_tool = str(effective_tool or "").strip() or None
        clean_run = str(run_ref or "").strip() or None

        if clean_work:
            receipts = [r for r in receipts if str(r.get("work_ref") or "") == clean_work]
            replays = [r for r in replays if str(r.get("work_ref") or "") == clean_work]
        if clean_tool:
            receipts = [r for r in receipts if str(r.get("effective_tool") or "") == clean_tool]
        if clean_run:
            receipts = [r for r in receipts if str(r.get("run_ref") or "") == clean_run]

        if clean_work or clean_tool or clean_run:
            by_work: dict[str, list[dict[str, Any]]] = {}
            for rec in receipts:
                by_work.setdefault(str(rec.get("work_ref") or ""), []).append(rec)
            works = {w: _recompute_work_summary(w, recs, replays) for w, recs in by_work.items()}
        else:
            works = dict(state["work_summaries"])

        return {
            "schema_version": TOOL_MEASUREMENTS_SCHEMA_VERSION,
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "projection_enabled": measurement_projection_enabled(),
            "legacy_record_without_measurements": legacy_record,
            "aggregates": build_aggregate_metrics(receipts, works, replays),
            "works": works,
            "receipts": receipts,
            "replay_receipts": replays,
            "updated_at": state.get("updated_at"),
        }

    def get_work_summary(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        work_ref: str,
    ) -> dict[str, Any]:
        """Authorized tenant-scoped single-work reconciliation readback."""
        clean_work = str(work_ref or "").strip(" ")
        if not clean_work:
            raise ToolMeasurementError("work_ref_required", 422, "work_ref is required")
        view = self.get_measurements(persona_id=persona_id, tenant_id=tenant_id, work_ref=clean_work)
        work = view["works"].get(clean_work)
        if work is None:
            raise ToolMeasurementError("work_not_found", 404, f"work_ref {clean_work!r} not found")
        return {
            "schema_version": TOOL_MEASUREMENTS_SCHEMA_VERSION,
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "work": work,
            "receipts": view["receipts"],
            "replay_receipts": view["replay_receipts"],
        }


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecordToolReceiptsRequest(_StrictModel):
    receipts: list[dict[str, Any]] = Field(min_length=1, max_length=50)


class RecordToolReplayRequest(_StrictModel):
    replay_receipt: dict[str, Any]


def build_tool_measurement_owner(
    persona_owner: Any,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> PersistentToolMeasurementOwner:
    return PersistentToolMeasurementOwner(persona_owner, now_fn=now_fn)


def register_tool_measurement_routes(
    app: Any,
    measurement_owner: PersistentToolMeasurementOwner,
) -> None:
    """Mount tenant-scoped tool receipt measurement routes on the existing Persona owner FastAPI app."""
    from fastapi import Header, HTTPException, Query
    from fastapi.responses import JSONResponse
    from services.persona.write_owner import (
        PersonaAuthorityError,
        _AUTHENTICATED_MUTATION_ROLES,
        _AUTHENTICATED_READ_ROLES,
        _require_persona_plane_owner,
        resolve_persona_tenant_scope,
    )

    @app.post("/api/personas/{persona_id}/tool-measurements/receipts", status_code=201)
    def record_persona_tool_receipts(
        persona_id: str,
        body: RecordToolReceiptsRequest,
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        try:
            authority, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_MUTATION_ROLES
            )
            _require_persona_plane_owner(authority)
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        if not idempotency_key or not idempotency_key.strip():
            raise HTTPException(422, detail={"reason": "idempotency_key_required"})
        try:
            res = measurement_owner.record_receipts(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                receipts=body.receipts,
                actor_id=authority.actor_id,
            )
        except ToolMeasurementError as exc:
            raise HTTPException(
                exc.status_code,
                detail={"reason": exc.reason, "message": exc.detail, **exc.extra},
            ) from exc
        return JSONResponse(status_code=201 if res["added"] > 0 else 200, content=res)

    @app.post("/api/personas/{persona_id}/tool-measurements/replays", status_code=201)
    def record_persona_tool_replay(
        persona_id: str,
        body: RecordToolReplayRequest,
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        try:
            authority, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_MUTATION_ROLES
            )
            _require_persona_plane_owner(authority)
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        if not idempotency_key or not idempotency_key.strip():
            raise HTTPException(422, detail={"reason": "idempotency_key_required"})
        try:
            res = measurement_owner.record_replay_receipt(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                replay_receipt=body.replay_receipt,
                actor_id=authority.actor_id,
            )
        except ToolMeasurementError as exc:
            raise HTTPException(
                exc.status_code,
                detail={"reason": exc.reason, "message": exc.detail, **exc.extra},
            ) from exc
        return JSONResponse(status_code=200 if res["deduplicated"] else 201, content=res)

    @app.get("/api/personas/{persona_id}/tool-measurements")
    def get_persona_tool_measurements(
        persona_id: str,
        work_ref: str | None = Query(default=None),
        effective_tool: str | None = Query(default=None),
        run_ref: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            _, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_READ_ROLES
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        try:
            return measurement_owner.get_measurements(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                work_ref=work_ref,
                effective_tool=effective_tool,
                run_ref=run_ref,
            )
        except ToolMeasurementError as exc:
            raise HTTPException(
                exc.status_code,
                detail={"reason": exc.reason, "message": exc.detail, **exc.extra},
            ) from exc

    @app.get("/api/personas/{persona_id}/tool-measurements/works/{work_ref:path}")
    def get_persona_tool_measurement_work(
        persona_id: str,
        work_ref: str,
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            _, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_READ_ROLES
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        try:
            return measurement_owner.get_work_summary(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                work_ref=work_ref,
            )
        except ToolMeasurementError as exc:
            raise HTTPException(
                exc.status_code,
                detail={"reason": exc.reason, "message": exc.detail, **exc.extra},
            ) from exc


def probe_p3a_tool_measurements(
    *,
    persona_url: str,
    persona_id: str,
    tenant_id: str,
    auth_token: str = "",
    other_tenant_id: str = "",
    other_tenant_auth_token: str = "",
    research_url: str = "",
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Executable read-only acceptance probe for P3-A tool measurement readback (mutates zero state)."""
    root = str(persona_url or "").rstrip("/")
    if not root or not persona_id or not tenant_id:
        raise ValueError("persona_url, persona_id, and tenant_id are required")

    def _get_json(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        req = urllib.request.Request(url, headers=dict(headers), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8") or "{}")
            except Exception:  # noqa: BLE001
                body = {}
            return exc.code, body

    base_headers: dict[str, str] = {"Accept": "application/json", "X-Tenant-Id": tenant_id}
    if auth_token:
        base_headers["Authorization"] = f"Bearer {auth_token}"

    health_status, health_body = _get_json(f"{root}/health", {"Accept": "application/json"})
    enc_pid = urllib.parse.quote(persona_id, safe="")
    meas_status, meas_body = _get_json(f"{root}/api/personas/{enc_pid}/tool-measurements", base_headers)

    checks: dict[str, Any] = {
        "persona_health_ok": health_status == 200 and isinstance(health_body, Mapping),
        "measurements_readback_ok": (
            meas_status == 200
            and isinstance(meas_body, Mapping)
            and meas_body.get("schema_version") == TOOL_MEASUREMENTS_SCHEMA_VERSION
            and meas_body.get("tenant_id") == tenant_id
            and meas_body.get("persona_id") == persona_id
        ),
        "privacy_clean": (
            len(_scan_forbidden_privacy_keys(meas_body)) == 0 if isinstance(meas_body, Mapping) else False
        ),
    }

    if other_tenant_id:
        cross_headers: dict[str, str] = {"Accept": "application/json", "X-Tenant-Id": other_tenant_id}
        if other_tenant_auth_token:
            cross_headers["Authorization"] = f"Bearer {other_tenant_auth_token}"
        elif auth_token:
            cross_headers["Authorization"] = f"Bearer {auth_token}"
        cross_status, _ = _get_json(f"{root}/api/personas/{enc_pid}/tool-measurements", cross_headers)
        checks["cross_tenant_denied"] = cross_status in {401, 403, 404}

    if research_url:
        r_status, r_body = _get_json(f"{research_url.rstrip('/')}/health", {"Accept": "application/json"})
        checks["research_health_ok"] = r_status == 200 and isinstance(r_body, Mapping)

    return {
        "schema_version": "p3a_tool_measurements_probe.v1",
        "ok": all(bool(v) for v in checks.values()),
        "read_only": True,
        "persona_url": root,
        "persona_id": persona_id,
        "tenant_id": tenant_id,
        "aggregates": meas_body.get("aggregates") if isinstance(meas_body, Mapping) else None,
        "checks": checks,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P3-A Tool Usage Measurements read-only acceptance probe.")
    parser.add_argument("--probe", action="store_true", help="Run read-only probe against Persona owner.")
    parser.add_argument("--persona-url", default="http://127.0.0.1:8105", help="Persona owner base URL.")
    parser.add_argument("--persona-id", default="", help="Target Persona ID.")
    parser.add_argument("--tenant-id", default="", help="Authenticated tenant ID.")
    parser.add_argument("--auth-token", default="", help="Optional bearer token.")
    parser.add_argument("--other-tenant-id", default="", help="Optional second tenant ID to verify isolation.")
    parser.add_argument("--other-tenant-auth-token", default="", help="Optional bearer token for second tenant.")
    parser.add_argument("--research-url", default="", help="Optional Research Authority base URL.")
    parser.add_argument("--timeout", type=float, default=5.0, help="HTTP timeout seconds.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.probe:
        parser.print_help()
        return 2
    try:
        report = probe_p3a_tool_measurements(
            persona_url=args.persona_url,
            persona_id=args.persona_id,
            tenant_id=args.tenant_id,
            auth_token=args.auth_token,
            other_tenant_id=args.other_tenant_id,
            other_tenant_auth_token=args.other_tenant_auth_token,
            research_url=args.research_url,
            timeout_seconds=args.timeout,
        )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "FAILURE_OUTCOME_CATEGORIES",
    "FORBIDDEN_PRIVACY_KEYS",
    "FORBIDDEN_RECEIPT_SOURCE_KINDS",
    "MAX_EVIDENCE_REFS_PER_RECEIPT",
    "MAX_REASON_CHARS",
    "MAX_RECEIPT_RECORDS_PER_PERSONA",
    "MAX_RECEIPTS_PER_BATCH",
    "MAX_REPLAY_RECEIPTS_PER_PERSONA",
    "MAX_WORK_SUMMARIES_PER_PERSONA",
    "OUTCOME_CATEGORIES",
    "QUALITY_CHECK_DIMENSIONS",
    "QUALITY_CHECK_STATUSES",
    "REPLAY_RECEIPT_SCHEMA_VERSION",
    "REPRODUCIBILITY_STATUSES",
    "STRATEGY_ALPHA_STATUSES",
    "TOOL_MEASUREMENTS_METADATA_KEY",
    "TOOL_MEASUREMENTS_SCHEMA_VERSION",
    "TOOL_RECEIPT_MEASUREMENT_SCHEMA_VERSION",
    "VERIFIED_RECEIPT_SOURCE_KINDS",
    "PersistentToolMeasurementOwner",
    "RecordToolReceiptsRequest",
    "RecordToolReplayRequest",
    "ToolMeasurementError",
    "build_aggregate_metrics",
    "build_tool_measurement_owner",
    "classify_tool_outcome",
    "measurement_projection_enabled",
    "normalize_cost_measurement",
    "normalize_evidence_quality",
    "normalize_model_cost_estimate",
    "normalize_reproducibility",
    "normalize_timing",
    "probe_p3a_tool_measurements",
    "reconcile_tool_measurements",
    "register_tool_measurement_routes",
    "validate_and_normalize_receipt",
    "validate_and_normalize_replay_receipt",
]
