#!/usr/bin/env python3
"""Read-only independent recount verifier for Evolution Journal, Qualification, and Programs.

Verifies tenant-consistent, window-aligned, deduplicated owner and BFF data from
existing read-only HTTP endpoints or a captured JSON snapshot:

1. Independently recounts Evolution Journal ``auto_proposal_counts``
   (``threshold``, ``incident_followup``, ``incident_severity``, ``other``,
   ``infrastructure``, ``total``) and separate ``postmortem_draft`` count from
   raw decisions, linked incidents/personas, and postmortem draft reads, never
   treating BFF summary totals as expected values.
2. Independently recounts Qualification Report ``evaluated``, ``qualified``,
   ``drafted``, ``excluded_infrastructure``, ``counts_by_first_failing_criterion``,
   and per-row ``qualified`` / ``first_failing_criterion`` from the 6-criterion
   details.
3. Verifies zero Evolution Programs link to unqualified decisions,
   ``incident_followup_required`` decisions, or ``severity1_incident_count``
   decisions across all pages.
4. Fails closed on incomplete pagination, unavailable/missing sources, tenant
   mismatch, observation window drift, conflicting duplicates, or empty
   unverifiable samples.

Read-only only: performs no Evolution/Programs/BFF mutations, never triggers
``daily-sweep``, prints no credentials, and creates no persistent state.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

CRITERIA: Tuple[str, ...] = (
    "real_threshold_signal",
    "real_target",
    "persistent_breach",
    "fresh_evidence",
    "executable_action",
    "no_open_duplicate",
)
ALLOWED_CRITERION_RESULTS: frozenset[str] = frozenset({"passed", "failed", "not_evaluated"})
ALLOWED_DECISION_STATES: frozenset[str] = frozenset(
    {
        "proposed",
        "reviewed",
        "approved",
        "executed",
        "rejected",
        "canceled",
        "superseded",
    }
)
ALLOWED_EVIDENCE_CLASSES: frozenset[str] = frozenset(
    {
        "threshold_signal",
        "incident_followup",
        "incident_severity",
        "unclassified",
    }
)
ALLOWED_SUBJECT_CLASSES: frozenset[str] = frozenset(
    {
        "strategy",
        "infrastructure",
        "deployment",
        "test",
        "unclassified",
    }
)
METRIC_FIELD_ALIASES: Tuple[str, ...] = ("metric_name", "metricName", "metric")

AUTO_PROPOSAL_PARTS: Tuple[str, ...] = (
    "threshold",
    "incident_followup",
    "incident_severity",
    "other",
    "infrastructure",
)
AUTO_PROPOSAL_COUNT_KEYS: Tuple[str, ...] = (*AUTO_PROPOSAL_PARTS, "total", "postmortem_draft")

THRESHOLD_SIGNAL_TYPES: frozenset[str] = frozenset(
    {
        "performance_degradation",
        "execution_drift",
        "feature_drift",
        "human_correction",
    }
)
DENIED_INCIDENT_METRICS: frozenset[str] = frozenset(
    {
        "incident_followup_required",
        "severity1_incident_count",
    }
)
KNOWN_POLICY_METRIC_ALLOWLISTS: Dict[str, frozenset[str]] = {
    "2026-11-05.1": frozenset({"rolling_drawdown_multiple"}),
}


def _policy_metric_allowlist(policy_version: Optional[str]) -> Optional[frozenset[str]]:
    if not isinstance(policy_version, str):
        return None
    ver = policy_version.strip()
    if not ver:
        return None
    return KNOWN_POLICY_METRIC_ALLOWLISTS.get(ver)
TEST_DATA_SCOPES: frozenset[str] = frozenset({"test", "acceptance", "fixture", "synthetic"})
TEST_FLAG_KEYS: Tuple[str, ...] = ("is_test", "test_data", "acceptance_run", "is_acceptance")
TRUTHY_STRINGS: frozenset[str] = frozenset({"1", "true", "yes"})

INFRA_BINDING_PREFIX = "infra-subject-"
INFRA_PLAN_PREFIX = "infra-plan-"
INFRA_AUTHORITY_PREFIX = "infra-authority-"
INFRA_CLUSTER_PREFIX = "infrastructure:"
MAX_INCIDENT_CLASS_READS = 100
DEFAULT_MAX_WINDOW_SKEW_SECONDS = 300
DEFAULT_PAGE_SIZE = 200
DEFAULT_MAX_PAGES = 100
JOURNAL_ITEM_SUB_KEYS: Tuple[str, ...] = (
    "decision",
    "record",
    "mutation_review",
    "mutationReview",
    "postmortem",
    "freeze_order",
    "freezeOrder",
    "rollback",
    "discovery",
    "target",
    "provenance",
)
HAPPENED_EVENT_TIMESTAMP_FIELDS: Tuple[str, ...] = (
    "created_at",
    "createdAt",
    "updated_at",
    "updatedAt",
    "evaluated_at",
    "evaluatedAt",
    "latest_evaluated_at",
    "latestEvaluatedAt",
    "latest_at",
    "latestAt",
    "timestamp",
    "executed_at",
    "executedAt",
    "occurred_at",
    "occurredAt",
    "recorded_at",
    "recordedAt",
    "observed_at",
    "observedAt",
    "assessed_at",
    "assessedAt",
    "started_at",
    "startedAt",
    "completed_at",
    "completedAt",
    "resolved_at",
    "resolvedAt",
    "first_seen_at",
    "firstSeenAt",
    "last_seen_at",
    "lastSeenAt",
    "published_at",
    "publishedAt",
    "issued_at",
    "issuedAt",
    "initiated_at",
    "initiatedAt",
    "triggered_at",
    "triggeredAt",
    "linked_at",
    "linkedAt",
    "submitted_at",
    "submittedAt",
    "activated_at",
    "activatedAt",
    "rejected_at",
    "rejectedAt",
    "approved_at",
    "approvedAt",
    "acted_at",
    "actedAt",
    "decided_at",
    "decidedAt",
    "reviewed_at",
    "reviewedAt",
    "frozen_at",
    "frozenAt",
    "unfrozen_at",
    "unfrozenAt",
    "promoted_at",
    "promotedAt",
)


# ---------------------------------------------------------------------------
# Basic parsing & normalization helpers
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _safe_nonneg_int(value: Any) -> Optional[int]:
    return int(value) if _is_int(value) and value >= 0 else None


def _safe_criteria_counts(value: Any) -> Optional[Dict[str, int]]:
    if not isinstance(value, Mapping):
        return None
    sanitized: Dict[str, int] = {}
    for ck, cv in value.items():
        if not isinstance(ck, str) or ck not in CRITERIA or not _is_int(cv) or cv < 0:
            return None
        sanitized[ck] = int(cv)
    return sanitized


def _safe_format_scalar(value: Any) -> str:
    if value is None or isinstance(value, bool) or _is_int(value):
        return str(value)
    return f"<{type(value).__name__}>"


def _safe_format_criteria_counts(value: Any) -> str:
    if not isinstance(value, Mapping):
        return "<invalid>"
    sanitized: Dict[str, Any] = {}
    for ck, cv in value.items():
        if not isinstance(ck, str) or ck not in CRITERIA or not (isinstance(cv, bool) or _is_int(cv)):
            return "<invalid>"
        sanitized[ck] = cv
    return str(sanitized)


def _strict_json_equal(a: Any, b: Any) -> bool:
    """Deep equality that never treats bool as int (e.g. True != 1, False != 0)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, Mapping) or isinstance(b, Mapping):
        if not (isinstance(a, Mapping) and isinstance(b, Mapping)):
            return False
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_strict_json_equal(a[k], b[k]) for k in a.keys())
    if isinstance(a, (list, tuple)) or isinstance(b, (list, tuple)):
        if not (isinstance(a, (list, tuple)) and isinstance(b, (list, tuple))):
            return False
        if len(a) != len(b):
            return False
        return all(_strict_json_equal(x, y) for x, y in zip(a, b))
    return a == b


_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_REF_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?:\[\d+\])?$")
_SENSITIVE_SUBSTRING_RE = re.compile(
    r"(?i)(?:bearer|basic|authorization|secret|password|passwd|private[_-]?key|api[_-]?key|apikey|"
    r"(?<![a-z0-9])(?:access|refresh|session|auth|id)[_-]?token(?![a-z0-9])|"
    r"cookie|credential|x-api-key|gh[pousr]_|github_pat_|eyj[a-z0-9_-]{8,}|sk-[a-z0-9_-]{12,}|aiza[a-z0-9_-]{16,})"
)
_INTERNAL_SAFE_LABELS = frozenset(
    {"<missing>", "<program_qualification>", "<redacted>", "<invalid>"}
)
_DIAG_RFC3339_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})"
)
_DIAG_CRITERIA_TAIL_RE = re.compile(r"reported=\{[^}]*\}!=recounted=\{[^}]*\}")
_DIAG_SAFE_CRITERIA_TAIL_RE = re.compile(r"^[A-Za-z0-9_',: {}<>!=.-]+$")
_DIAG_INLINE_SCHEME_RE = re.compile(
    r"(?i)\b(?:bearer|basic|token|apikey)\s+[^:,!=;\"'\]\}\)\n\r]+"
)
_DIAG_INLINE_KV_RE = re.compile(
    r"(?i)\b(?:authorization|x-api-key|api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|"
    r"session[_-]?token|auth[_-]?token|id[_-]?token|private[_-]?key|secret|password|passwd|cookie)\b"
    r"\s*[:=]\s*[^:,!=;\"'\]\}\)\n\r]+"
)
_DIAG_SPLIT_RE = re.compile(r"([:,!=<>]+)")


def _sanitize_identifier(value: Any, *, allow_index: bool = False) -> str:
    """Return safe identifier/tenant token or '<redacted>' if untrusted or sensitive."""
    if value is None:
        return "<missing>"
    s = str(value).strip()
    if not s:
        return "<missing>"
    if s in _INTERNAL_SAFE_LABELS:
        return s
    pattern = _SAFE_REF_SEGMENT_RE if allow_index else _SAFE_IDENTIFIER_RE
    if not pattern.fullmatch(s):
        return "<redacted>"
    if _SENSITIVE_SUBSTRING_RE.search(s):
        return "<redacted>"
    return s


def _sanitize_journal_id(value: Any) -> str:
    """Return colon-delimited safe journal identifier or '<redacted>'."""
    if value is None:
        return "<missing>"
    s = str(value).strip()
    if not s:
        return "<missing>"
    parts = s.split(":")
    if 1 <= len(parts) <= 3:
        return ":".join(_sanitize_identifier(part) for part in parts)
    return "<redacted>"


def _sanitize_diagnostic_string(msg: str) -> str:
    """Redact credentials, whitespace/control chars, and sensitive tokens from diagnostics."""
    if not isinstance(msg, str):
        return "<redacted>"
    saved_tails: List[str] = []

    def _save_tail(match: re.Match[str]) -> str:
        tail = match.group(0)
        if _SENSITIVE_SUBSTRING_RE.search(tail) or not _DIAG_SAFE_CRITERIA_TAIL_RE.fullmatch(tail):
            return "<redacted>"
        token = f"__PANTHEON_TAIL_{len(saved_tails)}__"
        saved_tails.append(tail)
        return token

    work = _DIAG_CRITERIA_TAIL_RE.sub(_save_tail, msg)
    saved_ts: List[str] = []

    def _save_ts(match: re.Match[str]) -> str:
        token = f"__PANTHEON_TS_{len(saved_ts)}__"
        saved_ts.append(match.group(0))
        return token

    work = _DIAG_RFC3339_RE.sub(_save_ts, work)
    work = _DIAG_INLINE_SCHEME_RE.sub("<redacted>", work)
    work = _DIAG_INLINE_KV_RE.sub("<redacted>", work)

    parts = _DIAG_SPLIT_RE.split(work)
    cleaned: List[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            cleaned.append(part)
        elif not part:
            cleaned.append(part)
        elif _SENSITIVE_SUBSTRING_RE.search(part) or any(ch.isspace() or ord(ch) < 32 for ch in part):
            cleaned.append("<redacted>")
        else:
            cleaned.append(part)
    out = "".join(cleaned)
    for idx, ts in enumerate(saved_ts):
        out = out.replace(f"__PANTHEON_TS_{idx}__", ts)
    for idx, tail in enumerate(saved_tails):
        out = out.replace(f"__PANTHEON_TAIL_{idx}__", tail)
    return out


def _sanitize_report(report: Dict[str, Any]) -> Dict[str, Any]:
    """Centrally sanitize IDs, tenant values, link details, and failures in output report."""
    if report.get("tenant_id") is not None:
        report["tenant_id"] = _sanitize_identifier(report.get("tenant_id"))
    journal_recount = report.get("journal_recount")
    if isinstance(journal_recount, dict) and isinstance(journal_recount.get("unresolved_incident_refs"), list):
        journal_recount["unresolved_incident_refs"] = [
            _sanitize_identifier(ref) for ref in journal_recount["unresolved_incident_refs"]
        ]
    fpl = report.get("forbidden_program_links")
    if isinstance(fpl, dict):
        for list_key in (
            "unqualified_links",
            "incident_followup_links",
            "incident_severity_links",
            "untraceable_decision_links",
        ):
            entries = fpl.get(list_key)
            if isinstance(entries, list):
                sanitized_entries: List[Dict[str, str]] = []
                for item in entries:
                    if isinstance(item, Mapping):
                        sanitized_entries.append(
                            {
                                "program_id": _sanitize_identifier(item.get("program_id")),
                                "decision_id": _sanitize_identifier(item.get("decision_id")),
                                "via": _sanitize_identifier(item.get("via")),
                            }
                        )
                fpl[list_key] = sanitized_entries
    failures_list = report.get("failures")
    if isinstance(failures_list, list):
        report["failures"] = [_sanitize_diagnostic_string(str(f)) for f in failures_list]
    return report


def _sanitize_status_token(
    value: str,
    *,
    allowed_values: Optional[frozenset[str]] = None,
) -> str:
    if allowed_values is not None:
        return value if value in allowed_values else "<invalid>"
    if value.isascii() and value.replace("_", "").replace("-", "").isalnum() and len(value) <= 32:
        return value
    return "<invalid>"


def _extract_explicit_statuses(
    obj: Mapping[str, Any],
    *,
    fields: Sequence[str],
    prefix: str,
    allowed_values: Optional[frozenset[str]] = None,
    require_non_empty: bool = False,
) -> Tuple[List[Tuple[str, str]], List[str]]:
    """Extract all explicit status fields and reject blank, invalid, or conflicting values."""
    found: List[Tuple[str, str]] = []
    errs: List[str] = []
    for field in fields:
        if field not in obj or obj.get(field) is None:
            continue
        val = obj.get(field)
        if not isinstance(val, str):
            errs.append(f"malformed_status:{prefix}.{field}:not_string")
            continue
        stripped = val.strip().lower()
        if not stripped:
            errs.append(f"malformed_status:{prefix}.{field}:blank_status")
            continue
        found.append((field, stripped))
    if len({v for _, v in found}) > 1:
        detail = ",".join(
            f"{f}={_sanitize_status_token(v, allowed_values=allowed_values)}"
            for f, v in found
        )
        errs.append(f"conflicting_status:{prefix}:{detail}")
    if require_non_empty and not found and not errs:
        errs.append(f"malformed_status:{prefix}:missing_status")
    if allowed_values is not None and found:
        if any(v == "unknown" for _, v in found):
            errs.append(f"malformed_status:{prefix}:unknown_status")
        elif any(v not in allowed_values for _, v in found):
            errs.append(f"malformed_status:{prefix}:invalid_status")
    return found, errs


def _extract_explicit_metrics(
    obj: Mapping[str, Any],
    *,
    prefix: str,
) -> Tuple[List[Tuple[str, str]], List[str]]:
    """Extract all supported metric alias fields and reject non-string, blank, or conflicting values."""
    found: List[Tuple[str, str]] = []
    errs: List[str] = []
    for mk in METRIC_FIELD_ALIASES:
        if mk not in obj or obj.get(mk) is None:
            continue
        val = obj.get(mk)
        if not isinstance(val, str):
            errs.append(f"malformed_metric:{prefix}:invalid_{mk}")
            continue
        stripped = val.strip().lower()
        if not stripped:
            errs.append(f"malformed_metric:{prefix}:blank_{mk}")
            continue
        found.append((mk, stripped))
    if len({v for _, v in found}) > 1:
        errs.append(f"conflicting_metric:{prefix}")
    return found, errs


def _extract_real_threshold_signal_metrics(
    criteria: Any,
    *,
    prefix: str,
) -> Tuple[List[str], List[str], bool]:
    """Extract explicit metric_name aliases from real_threshold_signal.observed."""
    if not isinstance(criteria, list):
        return [], [], False
    metrics: List[str] = []
    errs: List[str] = []
    rts_passed = False
    for entry in criteria:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("criterion") or "").strip() != "real_threshold_signal":
            continue
        raw_res = entry.get("result")
        if isinstance(raw_res, str) and raw_res.strip().lower() == "passed":
            rts_passed = True
        if "observed" in entry and entry.get("observed") is not None:
            obs = entry.get("observed")
            if not isinstance(obs, Mapping):
                errs.append(f"malformed_metric:{prefix}:real_threshold_signal_observed_not_object")
                continue
            found_m, m_errs = _extract_explicit_metrics(
                obs, prefix=f"{prefix}:real_threshold_signal.observed"
            )
            errs.extend(m_errs)
            if not found_m and not m_errs:
                errs.append(f"malformed_metric:{prefix}:real_threshold_signal.observed:missing_metric_name")
            for _, val in found_m:
                metrics.append(val)
    unique_metrics = sorted(set(metrics))
    if len(unique_metrics) > 1 and not any(
        err.startswith(f"conflicting_metric:{prefix}:real_threshold_signal.observed")
        for err in errs
    ):
        errs.append(f"conflicting_metric:{prefix}:real_threshold_signal.observed")
    return unique_metrics, errs, rts_passed


def _collect_meta_observation_timestamps(
    obj: Mapping[str, Any],
    *,
    ts_prefix: str,
    unavailable_prefix: str,
    snapshot_timestamps: List[Tuple[str, Any]],
    failures: List[str],
    relevant_surfaces: Optional[Sequence[str]] = None,
    check_unavailable_surfaces: Optional[Sequence[str]] = None,
) -> bool:
    """Collect explicit snapshot_at/staleness timestamps from envelope, meta, metadata, and meta.surfaces."""
    unavailable_hit = False

    def _collect_staleness_timestamps(container: Mapping[str, Any], prefix: str) -> None:
        if "staleness" not in container or container.get("staleness") is None:
            return
        staleness = container.get("staleness")
        if not isinstance(staleness, Mapping):
            snapshot_timestamps.append((f"{prefix}.staleness", None))
            return
        for lk_key in ("last_known_at", "lastKnownAt"):
            if lk_key in staleness and staleness.get(lk_key) is not None:
                snapshot_timestamps.append((f"{prefix}.staleness.{lk_key}", staleness.get(lk_key)))

    for snap_key in ("snapshot_at", "snapshotAt"):
        if snap_key in obj and obj.get(snap_key) is not None:
            snapshot_timestamps.append((f"{ts_prefix}.{snap_key}", obj.get(snap_key)))
    md = obj.get("metadata")
    if isinstance(md, Mapping):
        for snap_key in ("snapshot_at", "snapshotAt"):
            if snap_key in md and md.get(snap_key) is not None:
                snapshot_timestamps.append((f"{ts_prefix}.metadata.{snap_key}", md.get(snap_key)))
    meta = obj.get("meta")
    if isinstance(meta, Mapping):
        for snap_key in ("snapshot_at", "snapshotAt"):
            if snap_key in meta and meta.get(snap_key) is not None:
                snapshot_timestamps.append((f"{ts_prefix}.meta.{snap_key}", meta.get(snap_key)))
        _collect_staleness_timestamps(meta, f"{ts_prefix}.meta")
        surfaces = meta.get("surfaces")
        if isinstance(surfaces, Mapping):
            for surf_key, surf in surfaces.items():
                if not isinstance(surf, Mapping):
                    continue
                surf_status = surf.get("status")
                is_unavailable = isinstance(surf_status, str) and surf_status.strip().lower() == "unavailable"
                if (
                    check_unavailable_surfaces is None or surf_key in check_unavailable_surfaces
                ) and is_unavailable:
                    failures.append(f"source_unavailable:{unavailable_prefix}:{surf_key}")
                    unavailable_hit = True
                if relevant_surfaces is None or surf_key in relevant_surfaces:
                    for snap_key in ("snapshot_at", "snapshotAt"):
                        if snap_key in surf and surf.get(snap_key) is not None:
                            snapshot_timestamps.append(
                                (f"{ts_prefix}.meta.surfaces.{surf_key}.{snap_key}", surf.get(snap_key))
                            )
                    _collect_staleness_timestamps(surf, f"{ts_prefix}.meta.surfaces.{surf_key}")
    return unavailable_hit


def _first_non_empty(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _record_id(record: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        val = record.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


_RFC3339_RE = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"[Tt ]"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<frac>\d+))?"
    r"(?P<tz>[Zz]|[+-]\d{2}:\d{2})$"
)


def _parse_rfc3339(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    m = _RFC3339_RE.fullmatch(value)
    if m is None:
        return None
    year = int(m.group("year"))
    month = int(m.group("month"))
    day = int(m.group("day"))
    hour = int(m.group("hour"))
    minute = int(m.group("minute"))
    second = int(m.group("second"))
    frac = m.group("frac")
    microsecond = int(frac[:6].ljust(6, "0")) if frac else 0
    tz_raw = m.group("tz")
    if tz_raw in ("Z", "z"):
        tzinfo = timezone.utc
    else:
        sign = 1 if tz_raw[0] == "+" else -1
        tz_h = int(tz_raw[1:3])
        tz_m = int(tz_raw[4:6])
        if tz_h > 23 or tz_m > 59:
            return None
        tzinfo = timezone(timedelta(hours=tz_h, minutes=tz_m) * sign)
    try:
        parsed = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=tzinfo)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc)


def _normalize_timestamp_key(value: Any) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    parsed = _parse_rfc3339(value)
    if parsed is not None:
        return parsed.isoformat()
    return f"INVALID:{value!r}"


def _min_valid_rfc3339(entries: Sequence[Tuple[str, Any]]) -> Optional[datetime]:
    parsed = [dt for _, raw in entries if (dt := _parse_rfc3339(raw)) is not None]
    return min(parsed) if parsed else None


def _parse_offset_token(token: str) -> Optional[int]:
    if not token or not token.isascii() or not token.isdigit():
        return None
    val = int(token)
    if str(val) != token:
        return None
    return val


def _meta_dict(record: Mapping[str, Any]) -> Dict[str, Any]:
    meta = record.get("metadata")
    return dict(meta) if isinstance(meta, Mapping) else {}


def _resolve_decision_status(
    decision: Mapping[str, Any],
    *,
    prefix: str = "decision",
) -> Tuple[str, List[Tuple[str, str]], List[str]]:
    """Return (normalized_status, explicit_fields, errors) using one unified path."""
    found, errs = _extract_explicit_statuses(
        decision,
        fields=("status", "decision_state", "state"),
        prefix=prefix,
        allowed_values=ALLOWED_DECISION_STATES,
        require_non_empty=True,
    )
    uniq = sorted({v for _, v in found})
    if len(uniq) == 1:
        norm = uniq[0]
    elif len(uniq) > 1:
        norm = "conflict"
    else:
        norm = "unknown"
    return norm, found, errs


def _decision_status(decision: Mapping[str, Any]) -> str:
    norm, _, _ = _resolve_decision_status(decision)
    return norm


def _extract_explicit_tenants(
    obj: Mapping[str, Any],
    *,
    prefix: str,
    include_meta: bool = True,
    include_metadata: bool = True,
) -> Tuple[List[Tuple[str, str]], List[str]]:
    """Extract all explicit tenant fields from an object and detect internal conflicts."""
    candidates: List[Tuple[str, Any]] = [
        ("tenant_id", obj.get("tenant_id")),
        ("tenantId", obj.get("tenantId")),
    ]
    if include_metadata:
        md = obj.get("metadata")
        if isinstance(md, Mapping):
            candidates.append(("metadata.tenant_id", md.get("tenant_id")))
            candidates.append(("metadata.tenantId", md.get("tenantId")))
    if include_meta:
        m = obj.get("meta")
        if isinstance(m, Mapping):
            candidates.append(("meta.tenant_id", m.get("tenant_id")))
            candidates.append(("meta.tenantId", m.get("tenantId")))
            surfaces = m.get("surfaces")
            if isinstance(surfaces, Mapping):
                for s_key, s_val in surfaces.items():
                    if isinstance(s_val, Mapping):
                        candidates.append((f"meta.surfaces.{s_key}.tenant_id", s_val.get("tenant_id")))
                        candidates.append((f"meta.surfaces.{s_key}.tenantId", s_val.get("tenantId")))
                        s_meta = s_val.get("metadata")
                        if isinstance(s_meta, Mapping):
                            candidates.append(
                                (f"meta.surfaces.{s_key}.metadata.tenant_id", s_meta.get("tenant_id"))
                            )
                            candidates.append(
                                (f"meta.surfaces.{s_key}.metadata.tenantId", s_meta.get("tenantId"))
                            )

    found: List[Tuple[str, str]] = []
    errs: List[str] = []
    for field, val in candidates:
        if val is None:
            continue
        if not isinstance(val, str):
            errs.append(f"malformed_tenant:{prefix}.{field}:not_string")
            continue
        stripped = val.strip()
        if stripped:
            found.append((field, stripped))
    if len({v for _, v in found}) > 1:
        detail = ",".join(f"{f}={_sanitize_identifier(v)}" for f, v in found)
        errs.append(f"tenant_mismatch:{prefix}:conflicting_fields:{detail}")
    return found, errs


def _record_tenant(record: Mapping[str, Any]) -> str:
    meta = _meta_dict(record)
    val = _first_non_empty(
        record.get("tenant_id"),
        record.get("tenantId"),
        meta.get("tenant_id"),
        meta.get("tenantId"),
    )
    return str(val).strip() if val is not None else ""


def _decision_tenant(decision: Mapping[str, Any]) -> str:
    return _record_tenant(decision)


def _decision_program_ref(decision: Mapping[str, Any]) -> str:
    meta = _meta_dict(decision)
    val = _first_non_empty(
        decision.get("program_id"),
        decision.get("programId"),
        meta.get("program_id"),
        meta.get("programId"),
    )
    return str(val).strip() if val is not None else ""


def _program_id(program: Mapping[str, Any]) -> str:
    return _record_id(program, "program_id", "id")


def _program_tenant(program: Mapping[str, Any]) -> str:
    return _record_tenant(program)


def _postmortem_id(pm: Mapping[str, Any]) -> str:
    return _record_id(pm, "postmortem_id", "report_id", "id")


def _postmortem_tenant(pm: Mapping[str, Any]) -> str:
    return _record_tenant(pm)


def _postmortem_status(pm: Mapping[str, Any]) -> str:
    found, _ = _extract_explicit_statuses(pm, fields=("status", "state"), prefix="postmortem")
    uniq = sorted({v for _, v in found})
    if len(uniq) == 1:
        return uniq[0]
    if len(uniq) > 1:
        return "conflict"
    return "unknown"


def _decision_metrics(decision: Mapping[str, Any]) -> Set[str]:
    metrics: Set[str] = set()
    raw_snapshots = decision.get("threshold_snapshots")
    if isinstance(raw_snapshots, list):
        for snap in raw_snapshots:
            if isinstance(snap, Mapping):
                for mk in METRIC_FIELD_ALIASES:
                    val = snap.get(mk)
                    if isinstance(val, str) and val.strip():
                        metrics.add(val.strip().lower())
    ra = decision.get("risk_assessment")
    if isinstance(ra, Mapping):
        raw_triggers = ra.get("threshold_triggers")
        if isinstance(raw_triggers, list):
            for trig in raw_triggers:
                if isinstance(trig, Mapping):
                    for mk in METRIC_FIELD_ALIASES:
                        val = trig.get(mk)
                        if isinstance(val, str) and val.strip():
                            metrics.add(val.strip().lower())
    for mk in METRIC_FIELD_ALIASES:
        val = decision.get(mk)
        if isinstance(val, str) and val.strip():
            metrics.add(val.strip().lower())
    return metrics


def _decision_snapshot_metrics(decision: Mapping[str, Any]) -> Set[str]:
    """Collect metric names strictly from decision.threshold_snapshots entries."""
    metrics: Set[str] = set()
    raw_snapshots = decision.get("threshold_snapshots")
    if isinstance(raw_snapshots, list):
        for snap in raw_snapshots:
            if isinstance(snap, Mapping):
                for mk in METRIC_FIELD_ALIASES:
                    val = snap.get(mk)
                    if isinstance(val, str) and val.strip():
                        metrics.add(val.strip().lower())
    return metrics


def _extract_decision_target_id(decision: Mapping[str, Any]) -> Tuple[str, List[str]]:
    """Extract decision target_id (falling back to artifact_id when target_id is absent/null)."""
    errs: List[str] = []
    primary_keys = ("target_id", "targetId")
    primary_present = [k for k in primary_keys if k in decision and decision.get(k) is not None]
    keys = primary_keys if primary_present else ("artifact_id", "artifactId")
    vals: List[str] = []
    for k in keys:
        if k in decision and decision.get(k) is not None:
            raw = decision.get(k)
            if not isinstance(raw, str) or not raw.strip():
                errs.append(f"invalid_{k}")
            else:
                vals.append(raw.strip())
    if len(set(vals)) > 1:
        errs.append("conflicting_target_id")
    return (vals[0] if vals and not errs else ""), errs


def _extract_decision_action_type(decision: Mapping[str, Any]) -> Tuple[str, List[str]]:
    """Extract normalized decision action_type across aliases."""
    errs: List[str] = []
    vals: List[str] = []
    for k in ("action_type", "actionType"):
        if k in decision and decision.get(k) is not None:
            raw = decision.get(k)
            if not isinstance(raw, str) or not raw.strip():
                errs.append(f"invalid_{k}")
            else:
                vals.append(raw.strip().lower())
    if len(set(vals)) > 1:
        errs.append("conflicting_action_type")
    return (vals[0] if vals and not errs else ""), errs


def _decision_evidence_class(decision: Mapping[str, Any]) -> str:
    """Independently classify an EvolutionDecision into its evidence class."""
    explicit = str(decision.get("evidence_class") or "").strip().lower()
    if explicit in {"threshold_signal", "incident_followup", "incident_severity"}:
        return explicit

    raw_snapshots = decision.get("threshold_snapshots")
    snapshots = (
        [s for s in raw_snapshots if isinstance(s, Mapping)]
        if isinstance(raw_snapshots, list)
        else []
    )
    for snap in snapshots:
        breached_raw = snap.get("breached")
        is_breached = True if breached_raw is None else bool(breached_raw)
        sig = str(snap.get("signal_type") or snap.get("signal") or "").strip().lower()
        if is_breached and sig in THRESHOLD_SIGNAL_TYPES:
            return "threshold_signal"

    metrics: Set[str] = set()
    for snap in snapshots:
        for mk in METRIC_FIELD_ALIASES:
            val = snap.get(mk)
            if isinstance(val, str) and val.strip():
                metrics.add(val.strip().lower())

    if not snapshots:
        top_breached_raw = decision.get("breached")
        top_breached = True if top_breached_raw is None else bool(top_breached_raw)
        top_sig = str(decision.get("signal_type") or decision.get("signal") or "").strip().lower()
        if top_breached and top_sig in THRESHOLD_SIGNAL_TYPES:
            return "threshold_signal"
        for mk in METRIC_FIELD_ALIASES:
            val = decision.get(mk)
            if isinstance(val, str) and val.strip():
                metrics.add(val.strip().lower())

    if metrics == {"incident_followup_required"}:
        return "incident_followup"
    if metrics == {"severity1_incident_count"}:
        return "incident_severity"

    risk_assessment = decision.get("risk_assessment")
    if isinstance(risk_assessment, Mapping) and not snapshots and not metrics:
        triggers = risk_assessment.get("threshold_triggers")
        if isinstance(triggers, list):
            for trig in triggers:
                if isinstance(trig, Mapping):
                    trig_type = str(trig.get("trigger_type") or trig.get("signal_type") or "").strip().lower()
                    if trig_type in THRESHOLD_SIGNAL_TYPES:
                        return "threshold_signal"

    return "unclassified"


def _incident_ref(decision: Mapping[str, Any]) -> str:
    meta = _meta_dict(decision)
    return str(
        decision.get("linked_incident_id")
        or decision.get("incident_ref")
        or meta.get("incident_id")
        or ""
    ).strip()


def _is_qualifier_infrastructure_decision(decision: Mapping[str, Any]) -> bool:
    """Matches ProgramQualifier._is_infrastructure_decision (metadata.runtime_binding_id only)."""
    binding = str(_meta_dict(decision).get("runtime_binding_id") or "").strip()
    return binding.startswith(INFRA_BINDING_PREFIX)


def _incident_subject_class(incident: Mapping[str, Any]) -> str:
    cluster = str(incident.get("incident_cluster_id") or "")
    binding = str(incident.get("binding_id") or incident.get("runtime_binding_id") or "")
    plan = str(incident.get("deployment_plan_id") or "")
    authority = str(incident.get("persona_capital_binding_id") or "")
    if (
        cluster.startswith(INFRA_CLUSTER_PREFIX)
        or ":monitor-agent:agent-finding-" in cluster
        or binding.startswith(INFRA_BINDING_PREFIX)
        or plan.startswith(INFRA_PLAN_PREFIX)
        or authority.startswith(INFRA_AUTHORITY_PREFIX)
    ):
        return "infrastructure"
    if cluster.startswith("deployment:"):
        return "deployment"
    return "strategy"


def _persona_text(record: Mapping[str, Any], *keys: str) -> str:
    metadata = _meta_dict(record)
    for key in keys:
        for source in (metadata, record):
            value = source.get(key)
            if value not in (None, ""):
                return str(value).strip().lower()
    return ""


def _persona_truthy(record: Mapping[str, Any], *keys: str) -> bool:
    metadata = _meta_dict(record)
    for key in keys:
        for source in (metadata, record):
            value = source.get(key)
            if value is True or (value is not None and str(value).strip().lower() in TRUTHY_STRINGS):
                return True
    return False


def _classify_persona_data_scope(record: Mapping[str, Any]) -> str:
    """Independent replica of persona data_scope classification (metadata-first)."""
    explicit = _persona_text(record, "data_scope", "dataScope")
    if explicit in TEST_DATA_SCOPES:
        return "test"
    if explicit == "regular":
        return "regular"
    if _persona_truthy(record, *TEST_FLAG_KEYS):
        return "test"
    return "unknown"


def _decision_persona_id(decision: Mapping[str, Any]) -> str:
    persona_id = ""
    if str(decision.get("target_type") or "").strip().lower() == "persona":
        persona_id = str(decision.get("target_id") or "").strip()
    meta = _meta_dict(decision)
    return persona_id or str(decision.get("persona_id") or meta.get("persona_id") or "").strip()


def _needs_persona_classification(decisions: Sequence[Any]) -> List[str]:
    needed: List[str] = []
    for dec in decisions:
        if not isinstance(dec, Mapping) or _decision_status(dec) != "proposed":
            continue
        meta = _meta_dict(dec)
        binding = str(meta.get("runtime_binding_id") or dec.get("runtime_binding_id") or "")
        if binding.startswith(INFRA_BINDING_PREFIX):
            continue
        persona_id = _decision_persona_id(dec)
        if not persona_id:
            continue
        raw_scope = str(meta.get("data_scope") or dec.get("data_scope") or "").strip().lower()
        if raw_scope in TEST_DATA_SCOPES:
            continue
        if persona_id not in needed:
            needed.append(persona_id)
    return needed


def _own_subject_class(
    decision: Mapping[str, Any],
    personas_by_id: Mapping[str, Mapping[str, Any]],
) -> Optional[str]:
    meta = _meta_dict(decision)
    binding = str(meta.get("runtime_binding_id") or decision.get("runtime_binding_id") or "")
    if binding.startswith(INFRA_BINDING_PREFIX):
        return "infrastructure"

    persona_id = _decision_persona_id(decision)
    persona = personas_by_id.get(persona_id) if persona_id else None
    if isinstance(persona, Mapping):
        if _classify_persona_data_scope(persona) == "test":
            return "test"

    raw_scope = str(meta.get("data_scope") or decision.get("data_scope") or "").strip().lower()
    if raw_scope in TEST_DATA_SCOPES:
        return "test"
    return None


def _decision_subject_class(
    decision: Mapping[str, Any],
    *,
    personas_by_id: Mapping[str, Mapping[str, Any]],
    incidents_by_id: Mapping[str, Optional[Mapping[str, Any]]],
) -> Tuple[str, Optional[str]]:
    """Return (subject_class, unresolved_incident_ref_if_any)."""
    own = _own_subject_class(decision, personas_by_id)
    if own is not None:
        return own, None
    ref = _incident_ref(decision)
    if ref:
        inc = incidents_by_id.get(ref)
        if isinstance(inc, Mapping) and inc:
            return _incident_subject_class(inc), None
        return "unclassified", ref
    return "strategy", None


_THRESHOLD_COMPARATORS: Dict[str, Callable[[float, float], bool]] = {
    "gt": lambda a, b: a > b,
    "gte": lambda a, b: a >= b,
    "lt": lambda a, b: a < b,
    "lte": lambda a, b: a <= b,
    "eq": lambda a, b: a == b,
    "neq": lambda a, b: a != b,
}


def _norm_threshold_scalar(val: Any) -> Tuple[Any, ...]:
    """Normalize a threshold/observed value without confusing bools for numbers."""
    if val is None:
        return ("NULL",)
    if isinstance(val, bool):
        return ("BOOL", val)
    if isinstance(val, (int, float)):
        fval = float(val)
        if not math.isfinite(fval):
            return ("NONFINITE", str(val))
        return ("NUM", fval)
    if isinstance(val, str):
        return ("STR", val.strip())
    return ("OTHER", type(val).__name__, repr(val))


def _extract_snap_scalar_alias(obj: Mapping[str, Any], keys: Tuple[str, ...]) -> Tuple[Any, ...]:
    """Extract normalized scalar across snake/camelCase aliases, detecting conflicts."""
    vals: List[Tuple[Any, ...]] = []
    for k in keys:
        if k in obj:
            vals.append(_norm_threshold_scalar(obj.get(k)))
    if not vals:
        return ("ABSENT",)
    if len(set(vals)) > 1:
        return ("CONFLICT", tuple(vals))
    return vals[0]


def _extract_snap_comparator(obj: Mapping[str, Any]) -> Tuple[Any, ...]:
    if "comparator" not in obj:
        return ("ABSENT",)
    raw = obj.get("comparator")
    if raw is None:
        return ("NULL",)
    if not isinstance(raw, str) or not raw.strip():
        return ("INVALID", type(raw).__name__, repr(raw))
    return ("STR", raw.strip().lower())


def _extract_snap_signal_type(obj: Mapping[str, Any]) -> Tuple[Any, ...]:
    vals: List[Tuple[Any, ...]] = []
    for k in ("signal_type", "signal"):
        if k in obj and obj.get(k) is not None:
            raw = obj.get(k)
            if not isinstance(raw, str) or not raw.strip():
                vals.append(("INVALID", k, type(raw).__name__, repr(raw)))
            else:
                vals.append(("STR", raw.strip().lower()))
    if not vals:
        return ("ABSENT",)
    if len(set(vals)) > 1:
        return ("CONFLICT", tuple(vals))
    return vals[0]


def _extract_snap_breached(obj: Mapping[str, Any]) -> Tuple[Any, ...]:
    if "breached" not in obj:
        return ("ABSENT",)
    raw = obj.get("breached")
    if raw is None:
        return ("NULL",)
    if isinstance(raw, bool):
        return ("BOOL", raw)
    return ("INVALID", type(raw).__name__, repr(raw))


def _snapshot_numeric_value(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    return fval if math.isfinite(fval) else None


def _snapshot_breaches_threshold(
    snap: Mapping[str, Any],
    *,
    expected_metrics: Optional[Set[str]] = None,
    policy_version: Optional[str] = None,
) -> bool:
    """Return True iff snapshot records breached=True, allowed signal/metric, and comparator holds."""
    if snap.get("breached") is not True:
        return False
    sig = _extract_snap_signal_type(snap)
    if sig[0] != "STR" or sig[1] not in THRESHOLD_SIGNAL_TYPES:
        return False
    snap_metrics, snap_m_errs = _extract_explicit_metrics(snap, prefix="rts_breach")
    if snap_m_errs or not snap_metrics:
        return False
    snap_metric_set = {m for _, m in snap_metrics}
    if snap_metric_set & DENIED_INCIDENT_METRICS:
        return False
    if expected_metrics is not None and (not expected_metrics or snap_metric_set != expected_metrics):
        return False
    allowlist = _policy_metric_allowlist(policy_version)
    if allowlist is not None and not snap_metric_set.issubset(allowlist):
        return False
    comp_sig = _extract_snap_comparator(snap)
    if comp_sig[0] != "STR":
        return False
    compare = _THRESHOLD_COMPARATORS.get(comp_sig[1])
    if compare is None:
        return False
    obs_sig = _extract_snap_scalar_alias(snap, ("observed_value", "observedValue"))
    thr_sig = _extract_snap_scalar_alias(snap, ("threshold_value", "thresholdValue"))
    if obs_sig[0] != "NUM" or thr_sig[0] != "NUM":
        return False
    return compare(obs_sig[1], thr_sig[1])


def _check_rts_against_decision_snapshots(
    criteria: Any,
    dec_obj: Mapping[str, Any],
    *,
    mismatch_prefix: str,
    expected_metrics: Optional[Set[str]] = None,
    policy_version: Optional[str] = None,
) -> List[str]:
    """Verify real_threshold_signal observed/threshold evidence and breach against decision.threshold_snapshots."""
    if not isinstance(criteria, list):
        return []
    raw_snaps = dec_obj.get("threshold_snapshots")
    snap_maps = [s for s in raw_snaps if isinstance(s, Mapping)] if isinstance(raw_snaps, list) else []
    bound_metrics = (
        {m.strip().lower() for m in expected_metrics if isinstance(m, str) and m.strip()}
        if expected_metrics
        else set()
    )
    allowlist = _policy_metric_allowlist(policy_version)

    errs: List[str] = []
    for entry in criteria:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("criterion") or "").strip() != "real_threshold_signal":
            continue
        raw_res = entry.get("result")
        is_passed = isinstance(raw_res, str) and raw_res.strip().lower() == "passed"
        obs = entry.get("observed") if isinstance(entry.get("observed"), Mapping) else {}
        thr = entry.get("threshold") if isinstance(entry.get("threshold"), Mapping) else {}

        has_expected_fields = False
        exp_signal: Optional[str] = None
        if isinstance(obs.get("signal_type"), str) and obs.get("signal_type").strip():
            exp_signal = obs.get("signal_type").strip().lower()
            has_expected_fields = True
        obs_metrics, obs_m_errs = _extract_explicit_metrics(obs, prefix=f"{mismatch_prefix}:rts_obs")
        exp_metric = obs_metrics[0][1] if obs_metrics and not obs_m_errs else None
        if exp_metric is not None:
            has_expected_fields = True
        exp_obs_val: Optional[Tuple[Any, ...]] = None
        if any(k in obs for k in ("observed_value", "observedValue")):
            exp_obs_val = _extract_snap_scalar_alias(obs, ("observed_value", "observedValue"))
            has_expected_fields = True
        exp_comp: Optional[Tuple[Any, ...]] = None
        if "comparator" in thr and thr.get("comparator") is not None:
            exp_comp = _extract_snap_comparator(thr)
            has_expected_fields = True
        exp_thr_val: Optional[Tuple[Any, ...]] = None
        if any(k in thr for k in ("threshold_value", "thresholdValue")):
            exp_thr_val = _extract_snap_scalar_alias(thr, ("threshold_value", "thresholdValue"))
            has_expected_fields = True

        allowlist_failed = False
        if is_passed:
            if exp_metric is not None and bound_metrics and bound_metrics != {exp_metric}:
                errs.append(f"{mismatch_prefix}:real_threshold_signal_metric_mismatch")
            effective_metrics: Optional[Set[str]] = (
                {exp_metric} if exp_metric is not None else (bound_metrics or None)
            )
            if (
                allowlist is not None
                and effective_metrics is not None
                and not effective_metrics.issubset(allowlist)
            ):
                errs.append(f"{mismatch_prefix}:metric_not_in_policy_allowlist")
                allowlist_failed = True
        else:
            effective_metrics = {exp_metric} if exp_metric is not None else None

        if not snap_maps:
            if is_passed:
                errs.append(f"{mismatch_prefix}:real_threshold_signal_passed_without_threshold_snapshots")
            elif has_expected_fields:
                errs.append(f"{mismatch_prefix}:real_threshold_signal_snapshot_mismatch")
            continue

        matched_snaps: List[Mapping[str, Any]] = []
        for snap in snap_maps:
            if exp_signal is not None and _extract_snap_signal_type(snap) != ("STR", exp_signal):
                continue
            if effective_metrics is not None:
                s_metrics, s_m_errs = _extract_explicit_metrics(snap, prefix="rts_snap")
                if s_m_errs or {m for _, m in s_metrics} != effective_metrics:
                    continue
            if exp_obs_val is not None and _extract_snap_scalar_alias(snap, ("observed_value", "observedValue")) != exp_obs_val:
                continue
            if exp_comp is not None and _extract_snap_comparator(snap) != exp_comp:
                continue
            if exp_thr_val is not None and _extract_snap_scalar_alias(snap, ("threshold_value", "thresholdValue")) != exp_thr_val:
                continue
            matched_snaps.append(snap)

        if has_expected_fields and not matched_snaps:
            errs.append(f"{mismatch_prefix}:real_threshold_signal_snapshot_mismatch")
        elif is_passed:
            candidates = matched_snaps if (has_expected_fields or effective_metrics is not None) else snap_maps
            if not any(
                _snapshot_breaches_threshold(
                    s,
                    expected_metrics=effective_metrics,
                    policy_version=policy_version,
                )
                for s in candidates
            ) and not allowlist_failed:
                errs.append(f"{mismatch_prefix}:real_threshold_signal_not_breached")
    return errs


def _extract_rts_signal_evidence(
    criteria: Any,
) -> Optional[Dict[str, Tuple[Any, ...]]]:
    """Extract normalized explicit real_threshold_signal observed/threshold evidence."""
    if not isinstance(criteria, list):
        return None
    for entry in criteria:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("criterion") or "").strip() != "real_threshold_signal":
            continue
        ev: Dict[str, Tuple[Any, ...]] = {}
        raw_obs = entry.get("observed")
        raw_thr = entry.get("threshold")
        if raw_obs is not None and not isinstance(raw_obs, Mapping):
            ev["observed_raw"] = ("NON_MAP", type(raw_obs).__name__, repr(raw_obs))
            obs: Mapping[str, Any] = {}
        else:
            obs = raw_obs if isinstance(raw_obs, Mapping) else {}
        if raw_thr is not None and not isinstance(raw_thr, Mapping):
            ev["threshold_raw"] = ("NON_MAP", type(raw_thr).__name__, repr(raw_thr))
            thr: Mapping[str, Any] = {}
        else:
            thr = raw_thr if isinstance(raw_thr, Mapping) else {}
        sig = _extract_snap_signal_type(obs)
        if sig[0] not in ("ABSENT", "NULL"):
            ev["signal_type"] = sig
        obs_metrics, obs_m_errs = _extract_explicit_metrics(obs, prefix="rts_ev")
        if obs_metrics and not obs_m_errs:
            ev["metric_name"] = ("STR", obs_metrics[0][1])
        elif obs_m_errs:
            ev["metric_name"] = ("ERR", len(obs_m_errs))
        if any(k in obs for k in ("observed_value", "observedValue")):
            obs_val = _extract_snap_scalar_alias(obs, ("observed_value", "observedValue"))
            if obs_val[0] not in ("ABSENT", "NULL"):
                ev["observed_value"] = obs_val
        if "comparator" in thr and thr.get("comparator") is not None:
            comp = _extract_snap_comparator(thr)
            if comp[0] not in ("ABSENT", "NULL"):
                ev["comparator"] = comp
        if any(k in thr for k in ("threshold_value", "thresholdValue")):
            thr_val = _extract_snap_scalar_alias(thr, ("threshold_value", "thresholdValue"))
            if thr_val[0] not in ("ABSENT", "NULL"):
                ev["threshold_value"] = thr_val
        return ev
    return None


def _decision_threshold_snapshot_sig(decision: Mapping[str, Any]) -> Tuple[Any, ...]:
    """Return canonical normalized threshold_snapshots signature for decision comparison."""
    if "threshold_snapshots" not in decision:
        return (("MISSING",),)
    snaps = decision["threshold_snapshots"]
    if snaps is None:
        return (("NULL",),)
    if not isinstance(snaps, list):
        return (("INVALID", type(snaps).__name__),)
    norm_snaps: List[Tuple[Any, ...]] = []
    for s in snaps:
        if isinstance(s, Mapping):
            found_m, m_errs = _extract_explicit_metrics(s, prefix="snap_eq")
            norm_snaps.append(
                (
                    _extract_snap_signal_type(s),
                    tuple(sorted({v for _, v in found_m})),
                    bool(m_errs),
                    _extract_snap_breached(s),
                    _extract_snap_comparator(s),
                    _extract_snap_scalar_alias(s, ("observed_value", "observedValue")),
                    _extract_snap_scalar_alias(s, ("threshold_value", "thresholdValue")),
                )
            )
        else:
            norm_snaps.append(("INVALID_ITEM", type(s).__name__))
    return tuple(norm_snaps)


def _extract_risk_assessment_triggers(
    obj: Mapping[str, Any],
    *,
    prefix: str,
) -> Tuple[Optional[List[Mapping[str, Any]]], Set[str], List[str]]:
    """Extract and validate risk_assessment.threshold_triggers entries and metric aliases."""
    if "risk_assessment" not in obj or obj.get("risk_assessment") is None:
        return None, set(), []
    ra = obj.get("risk_assessment")
    if not isinstance(ra, Mapping):
        return None, set(), [f"malformed_decision:{prefix}:risk_assessment_not_object"]
    if "threshold_triggers" not in ra:
        return None, set(), []
    raw_trigs = ra.get("threshold_triggers")
    if not isinstance(raw_trigs, list):
        return None, set(), [f"malformed_decision:{prefix}:threshold_triggers_not_list"]

    valid_trigs: List[Mapping[str, Any]] = []
    metrics: Set[str] = set()
    errs: List[str] = []
    for t_idx, trig in enumerate(raw_trigs):
        if not isinstance(trig, Mapping):
            errs.append(f"malformed_decision:{prefix}:threshold_trigger_{t_idx}_not_object")
            continue
        valid_trigs.append(trig)
        found_m, m_errs = _extract_explicit_metrics(
            trig,
            prefix=f"{prefix}:risk_assessment.threshold_triggers[{t_idx}]",
        )
        errs.extend(m_errs)
        for _, m_val in found_m:
            metrics.add(m_val)
        tt_vals: List[str] = []
        for tk in ("trigger_type", "signal_type"):
            if tk in trig and trig.get(tk) is not None:
                raw_tt = trig.get(tk)
                if not isinstance(raw_tt, str) or not raw_tt.strip():
                    errs.append(
                        f"malformed_decision:{prefix}:threshold_trigger_{t_idx}_invalid_{tk}"
                    )
                else:
                    tt_vals.append(raw_tt.strip().lower())
        if len(set(tt_vals)) > 1:
            errs.append(
                f"malformed_decision:{prefix}:threshold_trigger_{t_idx}_conflicting_trigger_type"
            )
        obs_sig = _extract_snap_scalar_alias(trig, ("observed_value", "observedValue"))
        if obs_sig[0] == "CONFLICT":
            errs.append(
                f"malformed_decision:{prefix}:threshold_trigger_{t_idx}_conflicting_observed_value"
            )
        thr_sig = _extract_snap_scalar_alias(trig, ("threshold_value", "thresholdValue"))
        if thr_sig[0] == "CONFLICT":
            errs.append(
                f"malformed_decision:{prefix}:threshold_trigger_{t_idx}_conflicting_threshold_value"
            )
    return valid_trigs, metrics, errs


def _normalize_trigger_scalar(val: Any, *, numeric_strings: bool) -> Tuple[Any, ...]:
    """Normalize threshold_triggers observed/threshold scalars without confusing bools for numbers."""
    if val is None:
        return ("NULL",)
    if isinstance(val, bool):
        return ("BOOL", val)
    if isinstance(val, (int, float)):
        fval = float(val)
        return ("NUM", fval) if math.isfinite(fval) else ("NONFINITE", str(val))
    if isinstance(val, str):
        s = val.strip()
        if numeric_strings:
            if s == "None":
                return ("NULL",)
            if s.lower() not in ("nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
                try:
                    fval = float(s)
                except ValueError:
                    pass
                else:
                    if math.isfinite(fval):
                        return ("NUM", fval)
        return ("STR", s)
    return ("OTHER", type(val).__name__, repr(val))


def _threshold_triggers_sig(
    triggers: Sequence[Mapping[str, Any]],
    *,
    numeric_strings: bool = False,
) -> Tuple[Any, ...]:
    """Return canonical normalized signature for risk_assessment.threshold_triggers."""
    sig_items: List[Tuple[Any, ...]] = []
    for trig in triggers:
        raw_tt = _first_non_empty(trig.get("trigger_type"), trig.get("signal_type"))
        tt = raw_tt.strip().lower() if isinstance(raw_tt, str) else ""
        found_m, m_errs = _extract_explicit_metrics(trig, prefix="trig_eq")
        obs_present = any(k in trig for k in ("observed_value", "observedValue"))
        if obs_present:
            obs_raw = (
                trig.get("observed_value")
                if "observed_value" in trig
                else trig.get("observedValue")
            )
            obs_sig = _normalize_trigger_scalar(obs_raw, numeric_strings=numeric_strings)
        else:
            obs_sig = ("ABSENT",)
        thr_present = any(k in trig for k in ("threshold_value", "thresholdValue"))
        if thr_present:
            thr_raw = (
                trig.get("threshold_value")
                if "threshold_value" in trig
                else trig.get("thresholdValue")
            )
            thr_sig = _normalize_trigger_scalar(thr_raw, numeric_strings=numeric_strings)
        else:
            thr_sig = ("ABSENT",)
        raw_src = _first_non_empty(trig.get("threshold_source"), trig.get("policy_source"))
        if raw_src is None:
            src_sig: Tuple[Any, ...] = ("NULL",)
        elif isinstance(raw_src, str):
            src_sig = ("STR", raw_src.strip())
        else:
            src_sig = _normalize_trigger_scalar(raw_src, numeric_strings=False)
        sig_items.append(
            (
                tt,
                tuple(sorted({m for _, m in found_m})),
                bool(m_errs),
                obs_sig,
                thr_sig,
                src_sig,
            )
        )
    return tuple(sig_items)


def _expected_mutation_threshold_triggers(dec: Mapping[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """Mirror GovernanceService._mutation_threshold_triggers (explicit triggers or snapshot-derived)."""
    ra = dec.get("risk_assessment")
    if isinstance(ra, Mapping) and isinstance(ra.get("threshold_triggers"), list):
        return (
            "explicit",
            [dict(t) for t in ra["threshold_triggers"] if isinstance(t, Mapping)],
        )
    triggers: List[Dict[str, Any]] = []
    raw_snaps = dec.get("threshold_snapshots")
    if isinstance(raw_snaps, list):
        for snap in raw_snaps:
            if not isinstance(snap, Mapping):
                continue
            obs_val = snap.get("observed_value") if "observed_value" in snap else snap.get("observedValue")
            thr_val = snap.get("threshold_value") if "threshold_value" in snap else snap.get("thresholdValue")
            triggers.append(
                {
                    "trigger_type": _first_non_empty(snap.get("signal_type"), snap.get("signal")),
                    "metric": _first_non_empty(
                        snap.get("metric_name"), snap.get("metricName"), snap.get("metric")
                    ),
                    "observed_value": str(obs_val),
                    "threshold_value": str(thr_val),
                    "threshold_source": snap.get("policy_source"),
                }
            )
    return ("derived", triggers)


def _iter_mutation_review_nested_mappings(
    mr_obj: Mapping[str, Any],
    *,
    include_provenance: bool = True,
) -> Iterable[Tuple[str, str, Mapping[str, Any]]]:
    """Yield (dot_path, index_suffix, mapping) for nested objects inside a mutation_review projection."""
    if include_provenance and isinstance(mr_obj.get("provenance"), Mapping):
        yield ("provenance", "", mr_obj["provenance"])
    app_dec = mr_obj.get("approval_decision")
    if isinstance(app_dec, Mapping):
        yield ("approval_decision", "", app_dec)
        if isinstance(app_dec.get("evidence_refs"), list):
            for idx, eref in enumerate(app_dec["evidence_refs"]):
                if isinstance(eref, Mapping):
                    yield ("approval_decision.evidence_ref", f"[{idx}]", eref)
    prop_chg = mr_obj.get("proposed_changes")
    if isinstance(prop_chg, Mapping):
        yield ("proposed_changes", "", prop_chg)
        if isinstance(prop_chg.get("change_details"), list):
            for idx, detail in enumerate(prop_chg["change_details"]):
                if isinstance(detail, Mapping):
                    yield ("proposed_changes.change_detail", f"[{idx}]", detail)
    ra = mr_obj.get("risk_assessment")
    if isinstance(ra, Mapping):
        yield ("risk_assessment", "", ra)
        if isinstance(ra.get("threshold_triggers"), list):
            for idx, trig in enumerate(ra["threshold_triggers"]):
                if isinstance(trig, Mapping):
                    yield ("risk_assessment.threshold_trigger", f"[{idx}]", trig)
    if isinstance(mr_obj.get("required_approvals"), list):
        for idx, req_app in enumerate(mr_obj["required_approvals"]):
            if isinstance(req_app, Mapping):
                yield ("required_approval", f"[{idx}]", req_app)
    if isinstance(mr_obj.get("review_chain"), list):
        for idx, step in enumerate(mr_obj["review_chain"]):
            if isinstance(step, Mapping):
                yield ("review_step", f"[{idx}]", step)
    if isinstance(mr_obj.get("evidence_refs"), list):
        for idx, eref in enumerate(mr_obj["evidence_refs"]):
            if isinstance(eref, Mapping):
                yield ("evidence_ref", f"[{idx}]", eref)
    if isinstance(mr_obj.get("rollback_followthrough"), Mapping):
        yield ("rollback_followthrough", "", mr_obj["rollback_followthrough"])


def _is_embedded_decision_record(j_item: Mapping[str, Any], rec: Mapping[str, Any]) -> bool:
    """Return True when a journal item's ``record`` sub-object represents an EvolutionDecision."""
    entry_type = str(j_item.get("entry_type") or j_item.get("entryType") or "").strip().lower()
    if entry_type:
        return entry_type == "evolution_decision"
    if isinstance(j_item.get("decision"), Mapping):
        return True
    return any(
        k in rec
        for k in (
            "decision_id",
            "evolution_decision_id",
            "decision_state",
            "threshold_snapshots",
            "review_chain",
            "execution_result",
        )
    )


def _journal_item_embedded_decisions(
    j_item: Mapping[str, Any],
) -> List[Tuple[str, Mapping[str, Any]]]:
    """Extract embedded (sub_key, decision_mapping) pairs from a journal history item."""
    out: List[Tuple[str, Mapping[str, Any]]] = []
    dec_obj = j_item.get("decision")
    if isinstance(dec_obj, Mapping):
        out.append(("decision", dec_obj))
    rec_obj = j_item.get("record")
    if isinstance(rec_obj, Mapping) and _is_embedded_decision_record(j_item, rec_obj):
        out.append(("record", rec_obj))
    return out


def _journal_item_mutation_reviews(
    j_item: Mapping[str, Any],
) -> List[Tuple[str, Any]]:
    """Return present non-null (sub_key, value) pairs for nested mutation_review projections."""
    out: List[Tuple[str, Any]] = []
    for sub_key in ("mutation_review", "mutationReview"):
        if sub_key in j_item and j_item.get(sub_key) is not None:
            out.append((sub_key, j_item[sub_key]))
    return out


def _collect_decision_nested_observation_timestamps(
    dec: Mapping[str, Any],
    *,
    ts_prefix: str,
    unavailable_prefix: str,
    snapshot_timestamps: List[Tuple[str, Any]],
    failures: List[str],
    relevant_surfaces: Optional[Sequence[str]] = None,
    check_unavailable_surfaces: Optional[Sequence[str]] = None,
) -> None:
    """Collect explicit observation timestamps from nested EvolutionDecision evidence."""
    if isinstance(dec.get("threshold_snapshots"), list):
        for ts_idx, ts_item in enumerate(dec["threshold_snapshots"]):
            if isinstance(ts_item, Mapping):
                _collect_meta_observation_timestamps(
                    ts_item,
                    ts_prefix=f"{ts_prefix}.threshold_snapshots[{ts_idx}]",
                    unavailable_prefix=unavailable_prefix,
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                    relevant_surfaces=relevant_surfaces,
                    check_unavailable_surfaces=check_unavailable_surfaces,
                )
    if isinstance(dec.get("risk_assessment"), Mapping):
        ra = dec["risk_assessment"]
        _collect_meta_observation_timestamps(
            ra,
            ts_prefix=f"{ts_prefix}.risk_assessment",
            unavailable_prefix=unavailable_prefix,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            relevant_surfaces=relevant_surfaces,
            check_unavailable_surfaces=check_unavailable_surfaces,
        )
        if isinstance(ra.get("threshold_triggers"), list):
            for t_idx, trig in enumerate(ra["threshold_triggers"]):
                if isinstance(trig, Mapping):
                    _collect_meta_observation_timestamps(
                        trig,
                        ts_prefix=f"{ts_prefix}.risk_assessment.threshold_triggers[{t_idx}]",
                        unavailable_prefix=unavailable_prefix,
                        snapshot_timestamps=snapshot_timestamps,
                        failures=failures,
                        relevant_surfaces=relevant_surfaces,
                        check_unavailable_surfaces=check_unavailable_surfaces,
                    )
    if isinstance(dec.get("evidence_refs"), list):
        for e_idx, eref in enumerate(dec["evidence_refs"]):
            if isinstance(eref, Mapping):
                _collect_meta_observation_timestamps(
                    eref,
                    ts_prefix=f"{ts_prefix}.evidence_refs[{e_idx}]",
                    unavailable_prefix=unavailable_prefix,
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                    relevant_surfaces=relevant_surfaces,
                    check_unavailable_surfaces=check_unavailable_surfaces,
                )
    if isinstance(dec.get("review_chain"), list):
        for r_idx, rstep in enumerate(dec["review_chain"]):
            if isinstance(rstep, Mapping):
                _collect_meta_observation_timestamps(
                    rstep,
                    ts_prefix=f"{ts_prefix}.review_chain[{r_idx}]",
                    unavailable_prefix=unavailable_prefix,
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                    relevant_surfaces=relevant_surfaces,
                    check_unavailable_surfaces=check_unavailable_surfaces,
                )
    if isinstance(dec.get("execution_result"), Mapping):
        _collect_meta_observation_timestamps(
            dec["execution_result"],
            ts_prefix=f"{ts_prefix}.execution_result",
            unavailable_prefix=unavailable_prefix,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            relevant_surfaces=relevant_surfaces,
            check_unavailable_surfaces=check_unavailable_surfaces,
        )
    if isinstance(dec.get("required_approvals"), list):
        for a_idx, astep in enumerate(dec["required_approvals"]):
            if isinstance(astep, Mapping):
                _collect_meta_observation_timestamps(
                    astep,
                    ts_prefix=f"{ts_prefix}.required_approvals[{a_idx}]",
                    unavailable_prefix=unavailable_prefix,
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                    relevant_surfaces=relevant_surfaces,
                    check_unavailable_surfaces=check_unavailable_surfaces,
                )
    if isinstance(dec.get("proposed_changes"), Mapping):
        pc = dec["proposed_changes"]
        _collect_meta_observation_timestamps(
            pc,
            ts_prefix=f"{ts_prefix}.proposed_changes",
            unavailable_prefix=unavailable_prefix,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            relevant_surfaces=relevant_surfaces,
            check_unavailable_surfaces=check_unavailable_surfaces,
        )
        if isinstance(pc.get("change_details"), list):
            for c_idx, cdet in enumerate(pc["change_details"]):
                if isinstance(cdet, Mapping):
                    _collect_meta_observation_timestamps(
                        cdet,
                        ts_prefix=f"{ts_prefix}.proposed_changes.change_details[{c_idx}]",
                        unavailable_prefix=unavailable_prefix,
                        snapshot_timestamps=snapshot_timestamps,
                        failures=failures,
                        relevant_surfaces=relevant_surfaces,
                        check_unavailable_surfaces=check_unavailable_surfaces,
                    )
    if isinstance(dec.get("rollback_followthrough"), Mapping):
        _collect_meta_observation_timestamps(
            dec["rollback_followthrough"],
            ts_prefix=f"{ts_prefix}.rollback_followthrough",
            unavailable_prefix=unavailable_prefix,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            relevant_surfaces=relevant_surfaces,
            check_unavailable_surfaces=check_unavailable_surfaces,
        )
    if isinstance(dec.get("approval_decision"), Mapping):
        app_dec = dec["approval_decision"]
        _collect_meta_observation_timestamps(
            app_dec,
            ts_prefix=f"{ts_prefix}.approval_decision",
            unavailable_prefix=unavailable_prefix,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            relevant_surfaces=relevant_surfaces,
            check_unavailable_surfaces=check_unavailable_surfaces,
        )
        if isinstance(app_dec.get("evidence_refs"), list):
            for e_idx, eref in enumerate(app_dec["evidence_refs"]):
                if isinstance(eref, Mapping):
                    _collect_meta_observation_timestamps(
                        eref,
                        ts_prefix=f"{ts_prefix}.approval_decision.evidence_refs[{e_idx}]",
                        unavailable_prefix=unavailable_prefix,
                        snapshot_timestamps=snapshot_timestamps,
                        failures=failures,
                        relevant_surfaces=relevant_surfaces,
                        check_unavailable_surfaces=check_unavailable_surfaces,
                    )


def _decision_equivalence_key(decision: Mapping[str, Any]) -> Tuple[Any, ...]:
    """Canonical tuple used to detect conflicting duplicate decision IDs."""
    meta = _meta_dict(decision)
    norm_snaps = _decision_threshold_snapshot_sig(decision)
    explicit_tenants, _ = _extract_explicit_tenants(
        decision, prefix="decision_eq", include_meta=True, include_metadata=True
    )
    norm_status, explicit_statuses, status_errs = _resolve_decision_status(
        decision, prefix="decision_eq"
    )
    status_sig = (
        norm_status,
        tuple(sorted({v for _, v in explicit_statuses})) or ("unknown",),
        bool(status_errs),
    )
    _, top_m_errs = _extract_explicit_metrics(decision, prefix="dec_eq")
    return (
        _decision_tenant(decision),
        tuple(explicit_tenants),
        status_sig,
        _decision_evidence_class(decision),
        norm_snaps,
        tuple(sorted(_decision_metrics(decision))),
        bool(top_m_errs),
        str(meta.get("runtime_binding_id") or decision.get("runtime_binding_id") or "").strip(),
        _incident_ref(decision),
        _decision_program_ref(decision),
        str(decision.get("target_type") or "").strip().lower(),
        str(decision.get("persona_id") or meta.get("persona_id") or "").strip(),
        str(meta.get("data_scope") or decision.get("data_scope") or "").strip().lower(),
        str(decision.get("target_id") or decision.get("artifact_id") or "").strip(),
        str(decision.get("action_type") or "").strip().lower(),
        _normalize_timestamp_key(decision.get("created_at")),
        _normalize_timestamp_key(decision.get("updated_at")),
    )


def _extract_string_alias_field(
    obj: Mapping[str, Any],
    keys: Tuple[str, ...],
    *,
    prefix: str,
) -> Tuple[Optional[str], List[str], bool]:
    """Extract an optional string field across aliases, rejecting non-string, blank, or conflict."""
    vals: List[str] = []
    errs: List[str] = []
    saw_present = False
    for k in keys:
        if k in obj and obj.get(k) is not None:
            saw_present = True
            raw_v = obj.get(k)
            if not isinstance(raw_v, str) or not raw_v.strip():
                errs.append(f"malformed_program_link:{prefix}:invalid_{k}")
            else:
                vals.append(raw_v.strip())
    if len(set(vals)) > 1:
        errs.append(f"malformed_program_link:{prefix}:conflicting_{keys[0]}")
    val = vals[0] if vals and not errs else None
    return val, errs, saw_present


def _extract_string_list_aliases(
    obj: Mapping[str, Any],
    keys: Tuple[str, ...],
    *,
    prefix: str,
    allow_null_or_absent: bool,
) -> Tuple[Optional[List[str]], Tuple[Any, ...], List[str]]:
    """Extract and validate a string list across alias keys."""
    if allow_null_or_absent:
        present = [k for k in keys if k in obj and obj.get(k) is not None]
        if not present:
            return None, (), []
    else:
        present = [k for k in keys if k in obj]
        if not present:
            return None, ("ABSENT",), []

    errs: List[str] = []
    all_vals: List[str] = []
    key_sets: List[Tuple[str, ...]] = []
    for k in present:
        raw_val = obj.get(k)
        if raw_val is None:
            errs.append(f"malformed_program_link:{prefix}:{k}_null")
            return None, ("NULL", k), errs
        if not isinstance(raw_val, list):
            errs.append(f"malformed_program_link:{prefix}:{k}_not_list")
            return None, ("INVALID", k, type(raw_val).__name__), errs
        items: List[str] = []
        for idx, elem in enumerate(raw_val):
            if not isinstance(elem, str) or not elem.strip():
                errs.append(f"malformed_program_link:{prefix}:invalid_{k}[{idx}]")
            else:
                stripped = elem.strip()
                items.append(stripped)
                all_vals.append(stripped)
        key_sets.append(tuple(sorted(set(items))))
    if len(set(key_sets)) > 1:
        errs.append(f"malformed_program_link:{prefix}:conflicting_{keys[0]}")
        return list(dict.fromkeys(all_vals)), ("CONFLICT", tuple(key_sets)), errs
    if errs:
        return list(dict.fromkeys(all_vals)), ("INVALID_ITEMS", key_sets[0] if key_sets else (), len(errs)), errs
    return list(dict.fromkeys(all_vals)), key_sets[0], []


def _extract_decision_summary_entries(
    raw_entries: Any,
    *,
    prefix: str,
) -> Tuple[List[str], Tuple[Any, ...], List[str]]:
    """Validate formal decision summary list entries (approval.decisions, rejection.decisions, receipt details)."""
    if raw_entries is None:
        return [], ("NULL",), [f"malformed_program_link:{prefix}_null"]
    if not isinstance(raw_entries, list):
        return [], ("INVALID", type(raw_entries).__name__), [f"malformed_program_link:{prefix}_not_list"]

    dec_ids: List[str] = []
    sig_entries: List[Tuple[Any, ...]] = []
    errs: List[str] = []
    allowed_hist_states = ALLOWED_DECISION_STATES | {"executing"}

    for idx, item in enumerate(raw_entries):
        if not isinstance(item, Mapping):
            errs.append(f"malformed_program_link:{prefix}[{idx}]:item_not_object")
            if isinstance(item, str) and item.strip():
                dec_ids.append(item.strip())
                sig_entries.append(("NON_OBJECT_STR", item.strip()))
            else:
                sig_entries.append(("INVALID_ITEM", type(item).__name__))
            continue

        d_vals: List[str] = []
        d_err = False
        for dk in ("decision_id", "decisionId"):
            if dk in item and item.get(dk) is not None:
                raw_d = item.get(dk)
                if not isinstance(raw_d, str) or not raw_d.strip():
                    errs.append(f"malformed_program_link:{prefix}[{idx}]:invalid_{dk}")
                    d_err = True
                else:
                    d_vals.append(raw_d.strip())
        if not d_vals and not d_err:
            errs.append(f"malformed_program_link:{prefix}[{idx}]:missing_decision_id")
            d_err = True
        elif len(set(d_vals)) > 1:
            errs.append(f"malformed_program_link:{prefix}[{idx}]:conflicting_decision_id")
            d_err = True
        for dv in dict.fromkeys(d_vals):
            dec_ids.append(dv)

        st_found, st_errs = _extract_explicit_statuses(
            item,
            fields=("decision_state", "status", "state"),
            prefix=f"{prefix}[{idx}]",
            allowed_values=allowed_hist_states,
            require_non_empty=False,
        )
        errs.extend(st_errs)
        norm_st = st_found[0][1] if st_found and not st_errs else ("ERR" if st_errs else "")

        app_dec = _first_non_empty(item.get("approval_decision_id"), item.get("approvalDecisionId"))
        outbox = _first_non_empty(item.get("outbox_id"), item.get("outboxId"))
        sig_entries.append(
            (
                tuple(sorted(set(d_vals))) if d_vals else ("MISSING",),
                norm_st,
                str(app_dec).strip() if isinstance(app_dec, str) else (None if app_dec is None else repr(app_dec)),
                str(outbox).strip() if isinstance(outbox, str) else (None if outbox is None else repr(outbox)),
                bool(d_err or st_errs),
            )
        )

    return dec_ids, tuple(sig_entries), errs


def _normalize_program_lifecycle_sigs(program: Mapping[str, Any]) -> Tuple[Any, ...]:
    """Return canonical equivalence signatures for formal program lifecycle fields."""
    _, run_ids_sig, _ = _extract_string_list_aliases(
        program,
        ("run_ids", "runIds"),
        prefix="program_eq",
        allow_null_or_absent=True,
    )

    def _norm_run_links(raw_links: Any) -> Tuple[Any, ...]:
        if raw_links is None:
            return ()
        if not isinstance(raw_links, list):
            return ("INVALID", type(raw_links).__name__)
        entries: List[Tuple[Any, ...]] = []
        for item in raw_links:
            if not isinstance(item, Mapping):
                entries.append(("INVALID_ITEM", type(item).__name__, repr(item) if isinstance(item, str) else ""))
                continue
            r_id, r_errs, _ = _extract_string_alias_field(item, ("run_id", "runId"), prefix="program_eq.rl")
            d_id, d_errs, _ = _extract_string_alias_field(item, ("decision_id", "decisionId"), prefix="program_eq.rl")
            k_id, k_errs, _ = _extract_string_alias_field(item, ("downstream_kind", "downstreamKind"), prefix="program_eq.rl")
            raw_lat = item.get("linked_at") if "linked_at" in item else item.get("linkedAt")
            entries.append(
                (
                    r_id or ("ERR" if r_errs else ""),
                    d_id or ("ERR" if d_errs else ""),
                    k_id or ("ERR" if k_errs else ""),
                    _normalize_timestamp_key(raw_lat),
                    bool(r_errs or d_errs or k_errs),
                )
            )
        return tuple(sorted(entries, key=repr))

    present_rl = [k for k in ("run_links", "runLinks") if k in program and program.get(k) is not None]
    if not present_rl:
        run_links_sig: Any = ()
    else:
        rl_sigs = [_norm_run_links(program.get(k)) for k in present_rl]
        run_links_sig = ("CONFLICT", tuple(rl_sigs)) if len(set(rl_sigs)) > 1 else rl_sigs[0]

    raw_review = program.get("review")
    if raw_review is None:
        review_sig: Any = None
    elif not isinstance(raw_review, Mapping):
        review_sig = ("INVALID", type(raw_review).__name__)
    else:
        rev_aid = _first_non_empty(raw_review.get("approval_id"), raw_review.get("approvalId"))
        rev_arevision = _first_non_empty(raw_review.get("approval_revision"), raw_review.get("approvalRevision"))
        rev_sub_by = _first_non_empty(raw_review.get("submitted_by"), raw_review.get("submittedBy"))
        rev_sub_at = raw_review.get("submitted_at") if "submitted_at" in raw_review else raw_review.get("submittedAt")
        review_sig = (
            str(rev_aid).strip() if isinstance(rev_aid, str) else rev_aid,
            rev_arevision if _is_int(rev_arevision) else repr(rev_arevision),
            str(rev_sub_by).strip() if isinstance(rev_sub_by, str) else rev_sub_by,
            _normalize_timestamp_key(rev_sub_at),
        )

    def _norm_decision_block(block: Any, ts_keys: Tuple[str, str], extra_keys: Tuple[str, ...]) -> Any:
        if block is None:
            return None
        if not isinstance(block, Mapping):
            return ("INVALID", type(block).__name__)
        if "decisions" in block:
            _, decs_sig, _ = _extract_decision_summary_entries(block.get("decisions"), prefix="program_eq")
        else:
            decs_sig = ("ABSENT",)
        raw_ts = block.get(ts_keys[0]) if ts_keys[0] in block else block.get(ts_keys[1])
        extras = tuple(
            str(block.get(ek)).strip() if isinstance(block.get(ek), str) else block.get(ek)
            for ek in extra_keys
        )
        return (extras, _normalize_timestamp_key(raw_ts), decs_sig)

    approval_sig = _norm_decision_block(
        program.get("approval"),
        ("activated_at", "activatedAt"),
        ("approval_id", "approved_by", "activated_by"),
    )
    rejection_sig = _norm_decision_block(
        program.get("rejection"),
        ("rejected_at", "rejectedAt"),
        ("reason", "rejected_by"),
    )

    def _norm_receipts(raw_rcpts: Any) -> Tuple[Any, ...]:
        if raw_rcpts is None:
            return ()
        if not isinstance(raw_rcpts, list):
            return ("INVALID", type(raw_rcpts).__name__)
        r_sigs: List[Tuple[Any, ...]] = []
        for r in raw_rcpts:
            if not isinstance(r, Mapping):
                r_sigs.append(("INVALID_ITEM", type(r).__name__))
                continue
            r_id, r_id_errs, _ = _extract_string_alias_field(r, ("receipt_id", "receiptId"), prefix="program_eq.rcpt")
            p_id, p_id_errs, _ = _extract_string_alias_field(r, ("program_id", "programId"), prefix="program_eq.rcpt")
            a_id, a_id_errs, _ = _extract_string_alias_field(r, ("action_id", "actionId"), prefix="program_eq.rcpt")
            raw_ex = r.get("executed_at") if "executed_at" in r else r.get("executedAt")
            raw_det = r.get("details")
            if raw_det is None:
                det_sig: Any = None
            elif not isinstance(raw_det, Mapping):
                det_sig = ("INVALID", type(raw_det).__name__)
            else:
                _, d_src_sig, _ = _extract_string_list_aliases(
                    raw_det, ("source_decision_ids", "sourceDecisionIds"), prefix="program_eq.det", allow_null_or_absent=False
                )
                if "decisions" in raw_det:
                    _, d_dec_sig, _ = _extract_decision_summary_entries(raw_det.get("decisions"), prefix="program_eq.det")
                else:
                    d_dec_sig = ("ABSENT",)
                present_rej = [k for k in ("rejected_decisions", "rejectedDecisions") if k in raw_det]
                if not present_rej:
                    d_rej_sig: Any = ("ABSENT",)
                else:
                    rej_sigs = [
                        _extract_decision_summary_entries(raw_det.get(rk), prefix="program_eq.det")[1]
                        for rk in present_rej
                    ]
                    d_rej_sig = ("CONFLICT", tuple(rej_sigs)) if len(set(rej_sigs)) > 1 else rej_sigs[0]
                d_ts_sig = tuple(
                    (ts_f, _normalize_timestamp_key(raw_det.get(ts_f)))
                    for ts_f in HAPPENED_EVENT_TIMESTAMP_FIELDS
                    if ts_f in raw_det and raw_det.get(ts_f) is not None
                )
                det_sig = (
                    d_src_sig,
                    d_dec_sig,
                    d_rej_sig,
                    d_ts_sig,
                    str(raw_det.get("approval_id") or "").strip(),
                    str(raw_det.get("reason") or "").strip(),
                )
            r_sigs.append(
                (
                    r_id or ("ERR" if r_id_errs else ""),
                    p_id or ("ERR" if p_id_errs else ""),
                    (a_id or "").lower(),
                    str(r.get("status") or "").strip().lower(),
                    str(_first_non_empty(r.get("prior_status"), r.get("priorStatus")) or "").strip().lower(),
                    str(_first_non_empty(r.get("new_status"), r.get("newStatus")) or "").strip().lower(),
                    r.get("revision") if _is_int(r.get("revision")) else repr(r.get("revision")),
                    _normalize_timestamp_key(raw_ex),
                    det_sig,
                    bool(r_id_errs or p_id_errs or a_id_errs),
                )
            )
        return tuple(r_sigs)

    present_rcpts = [k for k in ("action_receipts", "actionReceipts") if k in program and program.get(k) is not None]
    if not present_rcpts:
        receipts_sig: Any = ()
    else:
        rcpt_sigs = [_norm_receipts(program.get(k)) for k in present_rcpts]
        receipts_sig = ("CONFLICT", tuple(rcpt_sigs)) if len(set(rcpt_sigs)) > 1 else rcpt_sigs[0]

    return (
        run_ids_sig,
        run_links_sig,
        review_sig,
        approval_sig,
        rejection_sig,
        receipts_sig,
    )


def _extract_program_link_sets(
    program: Mapping[str, Any],
) -> Tuple[Set[str], Set[str], Set[str], Set[str]]:
    """Return (source_decision_ids, qualification_decision_ids, top_decision_ids, lifecycle_decision_ids) for a program."""
    source_ids: Set[str] = set()
    for src_key in ("source_decision_ids", "sourceDecisionIds"):
        raw_src = program.get(src_key)
        if isinstance(raw_src, list):
            for sid in raw_src:
                if isinstance(sid, str) and sid.strip():
                    source_ids.add(sid.strip())

    qual_ids: Set[str] = set()
    qual_block = program.get("qualification")
    if isinstance(qual_block, Mapping):
        for qk in ("decision_id", "decisionId"):
            q_val = qual_block.get(qk)
            if isinstance(q_val, str) and q_val.strip():
                qual_ids.add(q_val.strip())

    top_ids: Set[str] = set()
    for dk in ("decision_id", "decisionId"):
        d_val = program.get(dk)
        if isinstance(d_val, str) and d_val.strip():
            top_ids.add(d_val.strip())

    lifecycle_ids: Set[str] = set()
    for rl_key in ("run_links", "runLinks"):
        raw_rl = program.get(rl_key)
        if isinstance(raw_rl, list):
            for item in raw_rl:
                if isinstance(item, Mapping):
                    for dk in ("decision_id", "decisionId"):
                        d_val = item.get(dk)
                        if isinstance(d_val, str) and d_val.strip():
                            lifecycle_ids.add(d_val.strip())
                elif isinstance(item, str) and item.strip():
                    lifecycle_ids.add(item.strip())

    for blk_key in ("approval", "rejection"):
        blk = program.get(blk_key)
        if isinstance(blk, Mapping) and "decisions" in blk:
            d_ids, _, _ = _extract_decision_summary_entries(blk.get("decisions"), prefix="link_set")
            lifecycle_ids.update(d_ids)

    for rcpt_key in ("action_receipts", "actionReceipts"):
        raw_rcpts = program.get(rcpt_key)
        if isinstance(raw_rcpts, list):
            for rcpt in raw_rcpts:
                if not isinstance(rcpt, Mapping):
                    continue
                det = rcpt.get("details")
                if not isinstance(det, Mapping):
                    continue
                for src_k in ("source_decision_ids", "sourceDecisionIds"):
                    raw_ds = det.get(src_k)
                    if isinstance(raw_ds, list):
                        for sid in raw_ds:
                            if isinstance(sid, str) and sid.strip():
                                lifecycle_ids.add(sid.strip())
                for dec_k in ("decisions", "rejected_decisions", "rejectedDecisions"):
                    if dec_k in det:
                        d_ids, _, _ = _extract_decision_summary_entries(det.get(dec_k), prefix="link_set")
                        lifecycle_ids.update(d_ids)

    return source_ids, qual_ids, top_ids, lifecycle_ids


def _program_equivalence_key(program: Mapping[str, Any]) -> Tuple[Any, ...]:
    raw_rev = program.get("revision")
    if "revision" not in program or raw_rev is None:
        prog_revision: Any = ("NULL",) if "revision" in program else None
    elif _is_int(raw_rev) and raw_rev >= 0:
        prog_revision = int(raw_rev)
    else:
        prog_revision = ("INVALID", type(raw_rev).__name__, repr(raw_rev))

    qual = program.get("qualification")
    if qual is None:
        qual_dec: Any = ""
        qual_metric: Any = ""
        qual_criteria: Any = ()
        qual_evaluated_at: Any = ""
        qual_policy_version: Any = ""
        qual_target_id: Any = ""
    elif isinstance(qual, Mapping):
        qd_vals: List[str] = []
        qd_err: Any = None
        for qk in ("decision_id", "decisionId"):
            if qk in qual and qual.get(qk) is not None:
                raw_qd = qual.get(qk)
                if isinstance(raw_qd, str):
                    if raw_qd.strip():
                        qd_vals.append(raw_qd.strip())
                else:
                    qd_err = ("INVALID", type(raw_qd).__name__, repr(raw_qd))
        if qd_err is not None:
            qual_dec = qd_err
        elif len(set(qd_vals)) > 1:
            qual_dec = ("CONFLICT", tuple(qd_vals))
        else:
            qual_dec = qd_vals[0] if qd_vals else ""

        qm_vals: List[str] = []
        qm_err: Any = None
        for mk in ("metric_name", "metricName", "metric"):
            if mk in qual and qual.get(mk) is not None:
                raw_qm = qual.get(mk)
                if isinstance(raw_qm, str):
                    if raw_qm.strip():
                        qm_vals.append(raw_qm.strip().lower())
                else:
                    qm_err = ("INVALID", type(raw_qm).__name__, repr(raw_qm))
        if qm_err is not None:
            qual_metric = qm_err
        elif len(set(qm_vals)) > 1:
            qual_metric = ("CONFLICT", tuple(qm_vals))
        else:
            qual_metric = qm_vals[0] if qm_vals else ""

        qe_vals: List[str] = []
        qe_err: Any = None
        for ek in ("evaluated_at", "evaluatedAt"):
            if ek in qual:
                raw_qe = qual.get(ek)
                if raw_qe is None:
                    qe_err = ("NULL", ek)
                    break
                if not isinstance(raw_qe, str) or not raw_qe.strip():
                    qe_err = ("INVALID", ek, type(raw_qe).__name__, repr(raw_qe))
                    break
                parsed_qe = _parse_rfc3339(raw_qe)
                if parsed_qe is None:
                    qe_err = ("INVALID_TS", ek, repr(raw_qe))
                    break
                qe_vals.append(parsed_qe.isoformat())
        if qe_err is not None:
            qual_evaluated_at = qe_err
        elif len(set(qe_vals)) > 1:
            qual_evaluated_at = ("CONFLICT", tuple(qe_vals))
        else:
            qual_evaluated_at = qe_vals[0] if qe_vals else ""

        qp_vals: List[str] = []
        qp_err: Any = None
        for pk in ("policy_version", "policyVersion"):
            if pk in qual:
                raw_qp = qual.get(pk)
                if raw_qp is None:
                    qp_err = ("NULL", pk)
                    break
                if not isinstance(raw_qp, str) or not raw_qp.strip():
                    qp_err = ("INVALID", pk, type(raw_qp).__name__, repr(raw_qp))
                    break
                qp_vals.append(raw_qp.strip())
        if qp_err is not None:
            qual_policy_version = qp_err
        elif len(set(qp_vals)) > 1:
            qual_policy_version = ("CONFLICT", tuple(qp_vals))
        else:
            qual_policy_version = qp_vals[0] if qp_vals else ""

        qt_vals: List[str] = []
        qt_err: Any = None
        for tk in ("target_id", "targetId"):
            if tk in qual:
                raw_qt = qual.get(tk)
                if raw_qt is None:
                    qt_err = ("NULL", tk)
                    break
                if not isinstance(raw_qt, str) or not raw_qt.strip():
                    qt_err = ("INVALID", tk, type(raw_qt).__name__, repr(raw_qt))
                    break
                qt_vals.append(raw_qt.strip())
        if qt_err is not None:
            qual_target_id = qt_err
        elif len(set(qt_vals)) > 1:
            qual_target_id = ("CONFLICT", tuple(qt_vals))
        else:
            qual_target_id = qt_vals[0] if qt_vals else ""

        raw_qc = qual.get("criteria")
        if raw_qc is None:
            qual_criteria = ()
        elif isinstance(raw_qc, list) and all(isinstance(c, Mapping) for c in raw_qc):
            crit_sig: List[Tuple[Any, ...]] = []
            for c in raw_qc:
                c_name = str(c.get("criterion") or "").strip()
                c_res = str(c.get("result") or "").strip().lower()
                if c_name == "real_threshold_signal":
                    rts_m, rts_errs, _ = _extract_real_threshold_signal_metrics(
                        [c], prefix="program_eq"
                    )
                    rts_ev_sig = tuple(sorted((_extract_rts_signal_evidence([c]) or {}).items()))
                    crit_sig.append((c_name, c_res, tuple(rts_m), bool(rts_errs), rts_ev_sig))
                else:
                    crit_sig.append((c_name, c_res))
            qual_criteria = tuple(crit_sig)
        else:
            qual_criteria = ("INVALID", type(raw_qc).__name__, repr(raw_qc))
    else:
        qual_dec = ("INVALID", type(qual).__name__, repr(qual))
        qual_metric = qual_dec
        qual_criteria = qual_dec
        qual_evaluated_at = qual_dec
        qual_policy_version = qual_dec
        qual_target_id = qual_dec

    present_src_keys = [k for k in ("source_decision_ids", "sourceDecisionIds") if k in program]
    src_groups: List[Tuple[Any, ...]] = []
    src_err: Any = None
    if not present_src_keys:
        src_err = ("MISSING",)
    else:
        for src_key in present_src_keys:
            raw_src = program.get(src_key)
            if raw_src is None:
                src_err = ("NULL", src_key)
                break
            if isinstance(raw_src, list) and all(isinstance(x, str) and x.strip() for x in raw_src):
                src_groups.append(tuple(sorted(x.strip() for x in raw_src)))
            else:
                src_err = ("INVALID", src_key, type(raw_src).__name__)
                break
    if src_err is not None:
        src_ids: Tuple[Any, ...] = src_err
    elif len(set(src_groups)) > 1:
        src_ids = ("CONFLICT", tuple(src_groups))
    else:
        src_ids = src_groups[0]

    td_vals: List[str] = []
    td_err: Any = None
    for dk in ("decision_id", "decisionId"):
        if dk in program and program.get(dk) is not None:
            raw_td = program.get(dk)
            if isinstance(raw_td, str):
                if raw_td.strip():
                    td_vals.append(raw_td.strip())
            else:
                td_err = ("INVALID", type(raw_td).__name__, repr(raw_td))
    if td_err is not None:
        top_dec: Any = td_err
    elif len(set(td_vals)) > 1:
        top_dec = ("CONFLICT", tuple(td_vals))
    else:
        top_dec = td_vals[0] if td_vals else ""

    explicit_tenants, _ = _extract_explicit_tenants(
        program, prefix="program_eq", include_meta=True, include_metadata=True
    )
    return (
        _program_tenant(program),
        tuple(explicit_tenants),
        str(program.get("status") or "").strip().lower(),
        str(program.get("origin") or "").strip().lower(),
        prog_revision,
        src_ids,
        qual_dec,
        qual_metric,
        qual_evaluated_at,
        qual_policy_version,
        qual_target_id,
        qual_criteria,
        top_dec,
        _normalize_timestamp_key(program.get("created_at")),
        _normalize_timestamp_key(program.get("updated_at")),
        _normalize_program_lifecycle_sigs(program),
    )


# ---------------------------------------------------------------------------
# Pagination & envelope extraction
# ---------------------------------------------------------------------------


def _extract_page_tenant(
    page: Mapping[str, Any],
    *,
    source_name: str,
    idx: int,
    failures: List[str],
    page_tenants: Optional[List[Tuple[str, str]]],
) -> str:
    found, errs = _extract_explicit_tenants(
        page,
        prefix=f"{source_name}[{idx}]",
        include_meta=True,
        include_metadata=True,
    )
    failures.extend(errs)
    if page_tenants is not None:
        for field, val in found:
            page_tenants.append((f"{source_name}[{idx}].{field}", val))
    unique_vals = {val for _, val in found}
    if len(unique_vals) == 1 and not errs:
        return next(iter(unique_vals))
    return ""


def _validate_page_offset_and_size(
    page: Mapping[str, Any],
    pinfo: Mapping[str, Any],
    *,
    source_name: str,
    idx: int,
    expected_offset: int,
    observed_page_size: Optional[int],
    failures: List[str],
    meta: Any = None,
    extra_containers: Sequence[Mapping[str, Any]] = (),
    raw_items_len: Optional[int] = None,
) -> Tuple[Optional[int], bool]:
    """Validate explicit offset and page_size/limit signals across page, page_info, meta, and extra containers."""
    containers: List[Mapping[str, Any]] = [page, pinfo]
    if isinstance(meta, Mapping):
        containers.append(meta)
    for extra in extra_containers:
        if isinstance(extra, Mapping):
            containers.append(extra)

    valid_offsets: List[int] = []
    offset_invalid = False
    for container in containers:
        if "offset" in container and container.get("offset") is not None:
            raw_off = container.get("offset")
            if not _is_int(raw_off) or raw_off < 0:
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_unexpected_offset:invalid_offset"
                )
                offset_invalid = True
            else:
                valid_offsets.append(int(raw_off))
    offset_conflict = len(set(valid_offsets)) > 1
    if offset_conflict:
        failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_offset")
    for off_val in sorted(set(valid_offsets)):
        if off_val != expected_offset:
            failures.append(
                f"pagination_incomplete:{source_name}:page_{idx}_unexpected_offset:{off_val}!={expected_offset}"
            )
    has_valid_explicit_offset = (
        bool(valid_offsets)
        and not offset_invalid
        and not offset_conflict
        and all(v == expected_offset for v in valid_offsets)
    )

    valid_page_sizes: List[int] = []
    ps_invalid = False
    for container in containers:
        for ps_key in ("page_size", "pageSize", "limit"):
            if ps_key in container and container.get(ps_key) is not None:
                raw_ps = container.get(ps_key)
                if not _is_int(raw_ps) or raw_ps < 1:
                    failures.append(f"malformed_source:{source_name}:invalid_page_size")
                    ps_invalid = True
                else:
                    valid_page_sizes.append(int(raw_ps))
    if len(set(valid_page_sizes)) > 1:
        failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_page_size")
    elif valid_page_sizes and not ps_invalid:
        page_ps = valid_page_sizes[0]
        if raw_items_len is not None and raw_items_len > page_ps:
            failures.append(
                f"pagination_incomplete:{source_name}:page_{idx}_exceeds_page_size:got={raw_items_len}>page_size={page_ps}"
            )
        if observed_page_size is None:
            observed_page_size = page_ps
        elif observed_page_size != page_ps:
            failures.append(f"window_drift:{source_name}:page_size_changed_across_pages")
    return observed_page_size, has_valid_explicit_offset


def _validate_page_request_meta(
    page: Mapping[str, Any],
    *,
    source_name: str,
    idx: int,
    expected_offset: int,
    expected_request_token: Optional[str],
    raw_items_len: int,
    observed_request_page_size: Optional[int],
    failures: List[str],
    allow_token: bool = True,
) -> Tuple[bool, Optional[int]]:
    """Validate optional HTTP-captured _request provenance on a page."""
    if "_request" not in page or page.get("_request") is None:
        return False, observed_request_page_size
    req = page.get("_request")
    if not isinstance(req, Mapping):
        failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_request_meta")
        return False, observed_request_page_size

    req_ps = req.get("page_size")
    if req_ps is not None:
        if not _is_int(req_ps) or req_ps < 1:
            failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_request_page_size")
        else:
            if observed_request_page_size is None:
                observed_request_page_size = int(req_ps)
            elif observed_request_page_size != int(req_ps):
                failures.append(f"window_drift:{source_name}:request_page_size_changed_across_pages")
            if raw_items_len > int(req_ps):
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_exceeds_request_page_size:got={raw_items_len}>req={req_ps}"
                )

    has_pos = False
    pos_ok = True
    if allow_token and "page_token" in req:
        has_pos = True
        req_tok = req.get("page_token")
        if idx == 0:
            if req_tok is not None and (not isinstance(req_tok, str) or req_tok.strip() != ""):
                pos_ok = False
                failures.append(
                    f"pagination_incomplete:{source_name}:page_0_nonzero_request_token"
                )
        else:
            if not isinstance(req_tok, str) or not req_tok.strip() or req_tok.strip() != (expected_request_token or ""):
                pos_ok = False
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_request_token_mismatch"
                )
            else:
                tok_off = _parse_offset_token(req_tok.strip())
                if tok_off is None:
                    pos_ok = False
                    failures.append(
                        f"pagination_incomplete:{source_name}:page_{idx}_request_token_offset_mismatch:non_offset"
                    )
                elif tok_off != expected_offset:
                    pos_ok = False
                    failures.append(
                        f"pagination_incomplete:{source_name}:page_{idx}_request_token_offset_mismatch:tok={tok_off}!=offset={expected_offset}"
                    )

    if "offset" in req and req.get("offset") is not None:
        has_pos = True
        req_off = req.get("offset")
        if not _is_int(req_off) or req_off < 0:
            pos_ok = False
            failures.append(
                f"pagination_incomplete:{source_name}:page_{idx}_request_offset_mismatch:invalid_offset"
            )
        elif req_off != expected_offset:
            pos_ok = False
            failures.append(
                f"pagination_incomplete:{source_name}:page_{idx}_request_offset_mismatch:got={int(req_off)}!=expected={expected_offset}"
            )

    return has_pos and pos_ok, observed_request_page_size


def _advance_offset_token_page(
    *,
    source_name: str,
    idx: int,
    token_str: str,
    raw_items_len: int,
    expected_offset: int,
    observed_page_size: Optional[int],
    has_more_pages: bool,
    total_pages: int,
    max_pages: int,
    seen_tokens: Set[str],
    failures: List[str],
    enforce_offset_continuity: bool,
) -> Tuple[int, Optional[int], bool]:
    if token_str:
        if token_str in seen_tokens:
            failures.append(f"pagination_incomplete:{source_name}:token_cycle")
            return expected_offset, observed_page_size, True
        seen_tokens.add(token_str)
        if enforce_offset_continuity:
            if raw_items_len == 0:
                failures.append(f"pagination_incomplete:{source_name}:page_{idx}_empty_non_terminal_page")
            next_offset = _parse_offset_token(token_str)
            if next_offset is None:
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_non_offset_next_page_token"
                )
            else:
                computed_end = expected_offset + raw_items_len
                if next_offset != computed_end:
                    failures.append(
                        f"pagination_incomplete:{source_name}:page_{idx}_offset_gap:expected={computed_end}!=actual={next_offset}"
                    )
                if observed_page_size is None:
                    observed_page_size = raw_items_len
                elif raw_items_len != observed_page_size:
                    failures.append(
                        f"pagination_incomplete:{source_name}:page_{idx}_page_size_mismatch:got={raw_items_len}!=expected={observed_page_size}"
                    )
                expected_offset = next_offset
        if not has_more_pages:
            if total_pages >= max_pages:
                failures.append(f"pagination_incomplete:{source_name}:max_pages_exceeded")
            else:
                failures.append(f"pagination_incomplete:{source_name}:next_page_token_unfetched")
    else:
        if has_more_pages:
            failures.append(f"pagination_incomplete:{source_name}:extra_pages_after_terminal_token")
        if enforce_offset_continuity:
            if idx > 0 and raw_items_len == 0:
                failures.append(f"pagination_incomplete:{source_name}:page_{idx}_empty_terminal_page_after_token")
            if observed_page_size is not None and raw_items_len > observed_page_size:
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_terminal_exceeds_page_size:got={raw_items_len}>expected={observed_page_size}"
                )
            expected_offset += raw_items_len
    return expected_offset, observed_page_size, False


def _validate_page_envelope_signals(
    *,
    page: Mapping[str, Any],
    pinfo: Mapping[str, Any],
    meta: Any,
    source_name: str,
    idx: int,
    has_more_pages: bool,
    reported_total: Optional[int],
    invalid_total_prefix: str,
    enforce_has_more_token: bool,
    failures: List[str],
    expected_next_offset: Optional[int] = None,
    extra_containers: Sequence[Mapping[str, Any]] = (),
) -> Tuple[Optional[int], bool, str, bool]:
    """Validate truncated, total, next_page_token, has_more, and next_offset across page, page_info, and meta."""
    meta_map: Mapping[str, Any] = meta if isinstance(meta, Mapping) else {}
    total_containers = (page, pinfo, meta_map)
    signal_containers: Tuple[Mapping[str, Any], ...] = (*total_containers, *extra_containers)

    for container in signal_containers:
        if "truncated" in container and container.get("truncated") is not None:
            t_flag = container.get("truncated")
            if not isinstance(t_flag, bool):
                failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_truncated")
            elif t_flag is True:
                failures.append(f"pagination_incomplete:{source_name}:truncated_flag")

    page_totals: List[int] = []
    total_invalid = False
    for container in total_containers:
        if "total" in container and container.get("total") is not None:
            t_val = container.get("total")
            if not _is_int(t_val) or t_val < 0:
                failures.append(f"{invalid_total_prefix}:{source_name}:invalid_total")
                total_invalid = True
            else:
                page_totals.append(int(t_val))

    page_has_valid_total = False
    if len(set(page_totals)) > 1:
        failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_total")
        total_invalid = True
    elif page_totals and not total_invalid:
        page_has_valid_total = True
        page_total = page_totals[0]
        if reported_total is None:
            reported_total = page_total
        elif reported_total != page_total:
            failures.append(f"window_drift:{source_name}:total_changed_across_pages")

    norm_tokens: List[str] = []
    for container in signal_containers:
        for tok_key in ("next_page_token", "nextPageToken"):
            if tok_key in container:
                raw_tok = container.get(tok_key)
                if raw_tok is None:
                    norm_tokens.append("")
                elif isinstance(raw_tok, str):
                    norm_tokens.append(raw_tok.strip())
                else:
                    failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_next_page_token")
    if len(set(norm_tokens)) > 1:
        failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_next_page_token")
    token_str = next((t for t in norm_tokens if t), "")

    has_more_vals: List[bool] = []
    for container in signal_containers:
        for hm_key in ("has_more", "hasMore"):
            if hm_key in container and container.get(hm_key) is not None:
                hm_val = container.get(hm_key)
                if not isinstance(hm_val, bool):
                    failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_{hm_key}")
                else:
                    has_more_vals.append(hm_val)
    if len(set(has_more_vals)) > 1:
        failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_has_more")
    elif has_more_vals:
        hm_bool = has_more_vals[0]
        if hm_bool is True and not has_more_pages:
            failures.append(f"pagination_incomplete:{source_name}:page_{idx}_has_more_true_on_terminal_page")
        if hm_bool is True and not token_str and enforce_has_more_token:
            failures.append(f"pagination_incomplete:{source_name}:page_{idx}_has_more_without_next_token")
        if (
            hm_bool is True
            and reported_total is not None
            and expected_next_offset is not None
            and expected_next_offset >= reported_total
        ):
            failures.append(f"pagination_incomplete:{source_name}:page_{idx}_has_more_contradicts_total")
        if hm_bool is False and token_str:
            failures.append(f"malformed_source:{source_name}:page_{idx}_has_more_false_with_next_token")
        if hm_bool is False and has_more_pages:
            failures.append(f"malformed_source:{source_name}:page_{idx}_has_more_false_with_more_pages")
        if (
            hm_bool is False
            and reported_total is not None
            and expected_next_offset is not None
            and expected_next_offset < reported_total
        ):
            failures.append(f"malformed_source:{source_name}:page_{idx}_has_more_false_before_total")
    if (
        token_str
        and reported_total is not None
        and expected_next_offset is not None
        and expected_next_offset >= reported_total
    ):
        failures.append(f"pagination_incomplete:{source_name}:page_{idx}_next_page_token_contradicts_total")

    norm_next_offsets: List[Optional[int]] = []
    for container in signal_containers:
        for no_key in ("next_offset", "nextOffset"):
            if no_key in container:
                no_val = container.get(no_key)
                if no_val is None:
                    norm_next_offsets.append(None)
                elif not _is_int(no_val) or no_val < 0:
                    failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_{no_key}")
                else:
                    norm_next_offsets.append(int(no_val))
    if len(set(norm_next_offsets)) > 1:
        failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_next_offset")
    next_offset_val = next((v for v in norm_next_offsets if v is not None), None)
    if next_offset_val is not None:
        if not has_more_pages:
            failures.append(f"pagination_incomplete:{source_name}:page_{idx}_next_offset_unfetched")
        elif expected_next_offset is not None and next_offset_val != expected_next_offset:
            failures.append(
                f"pagination_incomplete:{source_name}:page_{idx}_unexpected_next_offset:{next_offset_val}!={expected_next_offset}"
            )
        if has_more_vals and has_more_vals[0] is False:
            failures.append(f"malformed_source:{source_name}:page_{idx}_has_more_false_with_next_offset")
        if token_str:
            tok_off = _parse_offset_token(token_str)
            if tok_off is not None and tok_off != next_offset_val:
                failures.append(
                    f"malformed_source:{source_name}:page_{idx}_next_offset_conflicts_with_next_token"
                )
        elif norm_tokens:
            failures.append(
                f"malformed_source:{source_name}:page_{idx}_next_offset_conflicts_with_terminal_token"
            )
        if reported_total is not None and expected_next_offset is not None and expected_next_offset >= reported_total:
            failures.append(f"pagination_incomplete:{source_name}:page_{idx}_next_offset_contradicts_total")
    elif norm_next_offsets and token_str:
        failures.append(f"malformed_source:{source_name}:page_{idx}_next_offset_conflicts_with_next_token")

    return reported_total, page_has_valid_total, token_str, total_invalid


def _collect_token_pages(
    pages: Sequence[Any],
    *,
    source_name: str,
    max_pages: int,
    failures: List[str],
    snapshot_timestamps: List[Tuple[str, Any]],
    page_tenants: Optional[List[Tuple[str, str]]] = None,
    item_page_tenants: Optional[List[str]] = None,
    require_pagination_proof: bool = True,
    has_complete_owner_cross_check: bool = False,
    require_snapshot_at: bool = False,
    item_page_snapshots: Optional[List[Tuple[str, Optional[datetime]]]] = None,
) -> List[Dict[str, Any]]:
    """Validate and flatten token-paginated responses (decisions / programs)."""
    if not pages:
        failures.append(f"missing_source:{source_name}")
        return []

    collected: List[Dict[str, Any]] = []
    seen_tokens: Set[str] = set()
    reported_total: Optional[int] = None
    all_pages_have_total = True
    expected_offset = 0
    observed_page_size: Optional[int] = None
    observed_request_page_size: Optional[int] = None
    expected_request_token: Optional[str] = None
    all_pages_have_position_proof = True

    for idx, page in enumerate(pages):
        if not isinstance(page, Mapping):
            failures.append(f"malformed_source:{source_name}:page_{idx}_not_object")
            return []

        page_tenant = _extract_page_tenant(
            page,
            source_name=source_name,
            idx=idx,
            failures=failures,
            page_tenants=page_tenants,
        )
        meta = page.get("meta")
        if "meta" in page and meta is not None and not isinstance(meta, Mapping):
            failures.append(f"malformed_source:{source_name}:page_{idx}_meta_not_object")
        if require_snapshot_at and (not isinstance(meta, Mapping) or meta.get("snapshot_at") in (None, "")):
            failures.append(f"window_drift:missing_snapshot_at:{source_name}[{idx}]")
        ts_start = len(snapshot_timestamps)
        _collect_meta_observation_timestamps(
            page,
            ts_prefix=f"{source_name}[{idx}]",
            unavailable_prefix=source_name,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
        )
        page_snap_dt = _min_valid_rfc3339(snapshot_timestamps[ts_start:])

        raw_items = page.get("items")
        if not isinstance(raw_items, list):
            failures.append(f"malformed_source:{source_name}:page_{idx}_items_not_list")
            return []
        for item_idx, item in enumerate(raw_items):
            if not isinstance(item, Mapping):
                failures.append(f"malformed_source:{source_name}:page_{idx}_item_not_object")
            else:
                item_dict = dict(item)
                item_ts_start = len(snapshot_timestamps)
                _collect_meta_observation_timestamps(
                    item_dict,
                    ts_prefix=f"{source_name}[{idx}].items[{item_idx}]",
                    unavailable_prefix=source_name,
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                )
                item_snap_dt = _min_valid_rfc3339(snapshot_timestamps[item_ts_start:])
                eff_snap_dt = min(
                    [dt for dt in (page_snap_dt, item_snap_dt) if dt is not None],
                    default=None,
                )
                collected.append(item_dict)
                if item_page_tenants is not None:
                    item_page_tenants.append(page_tenant)
                if item_page_snapshots is not None:
                    item_page_snapshots.append((f"{source_name}[{idx}]", eff_snap_dt))

        page_info = page.get("page_info")
        if page_info is None:
            if require_pagination_proof:
                failures.append(f"pagination_incomplete:{source_name}:page_{idx}_missing_page_info")
            pinfo: Mapping[str, Any] = {}
        elif not isinstance(page_info, Mapping):
            failures.append(f"malformed_source:{source_name}:page_{idx}_page_info_not_object")
            return collected
        else:
            pinfo = page_info
            if require_pagination_proof and "next_page_token" not in pinfo:
                failures.append(f"pagination_incomplete:{source_name}:page_{idx}_missing_next_page_token")

        has_more_pages = idx + 1 < len(pages)
        reported_total, page_has_valid_total, token_str, _ = _validate_page_envelope_signals(
            page=page,
            pinfo=pinfo,
            meta=meta,
            source_name=source_name,
            idx=idx,
            has_more_pages=has_more_pages,
            reported_total=reported_total,
            invalid_total_prefix="pagination_incomplete",
            enforce_has_more_token=require_pagination_proof,
            failures=failures,
            expected_next_offset=expected_offset + len(raw_items),
        )
        if not page_has_valid_total:
            all_pages_have_total = False

        observed_page_size, has_explicit_offset = _validate_page_offset_and_size(
            page,
            pinfo,
            source_name=source_name,
            idx=idx,
            expected_offset=expected_offset,
            observed_page_size=observed_page_size,
            failures=failures,
            meta=meta,
            raw_items_len=len(raw_items),
        )
        has_req_pos, observed_request_page_size = _validate_page_request_meta(
            page,
            source_name=source_name,
            idx=idx,
            expected_offset=expected_offset,
            expected_request_token=expected_request_token,
            raw_items_len=len(raw_items),
            observed_request_page_size=observed_request_page_size,
            failures=failures,
            allow_token=True,
        )
        if not (has_req_pos or has_explicit_offset):
            all_pages_have_position_proof = False

        expected_offset, observed_page_size, should_break = _advance_offset_token_page(
            source_name=source_name,
            idx=idx,
            token_str=token_str,
            raw_items_len=len(raw_items),
            expected_offset=expected_offset,
            observed_page_size=observed_page_size,
            has_more_pages=has_more_pages,
            total_pages=len(pages),
            max_pages=max_pages,
            seen_tokens=seen_tokens,
            failures=failures,
            enforce_offset_continuity=require_pagination_proof,
        )
        expected_request_token = token_str if token_str else None
        if should_break:
            break

    if reported_total is not None and len(collected) != reported_total:
        failures.append(
            f"pagination_incomplete:{source_name}:total_mismatch:{len(collected)}!={reported_total}"
        )
    elif (
        require_pagination_proof
        and not all_pages_have_total
        and not all_pages_have_position_proof
        and not has_complete_owner_cross_check
    ):
        failures.append(f"pagination_incomplete:{source_name}:unverifiable_page_positions")

    return collected


def _unwrap_qualification_page(page: Any) -> Tuple[Optional[Dict[str, Any]], Optional[Any], Optional[str]]:
    if not isinstance(page, Mapping):
        return None, None, None
    meta = page.get("meta") if isinstance(page.get("meta"), Mapping) else {}
    snap = meta.get("snapshot_at")
    m_tenant = _first_non_empty(meta.get("tenant_id"), meta.get("tenantId"))
    m_tenant_str = str(m_tenant).strip() if m_tenant is not None and str(m_tenant).strip() else None
    if isinstance(page.get("data"), Mapping) and "items" in page["data"]:
        data = dict(page["data"])
        if page.get("truncated") is True:
            data["truncated"] = True
        return data, snap, m_tenant_str
    return dict(page), snap, m_tenant_str


def _collect_qualification_pages(
    pages: Sequence[Any],
    *,
    source_name: str,
    max_pages: int,
    failures: List[str],
    snapshot_timestamps: List[Tuple[str, Any]],
    page_tenants: Optional[List[Tuple[str, str]]] = None,
    require_snapshot_at: bool = False,
    page_snapshots: Optional[List[Tuple[str, Optional[datetime]]]] = None,
    item_page_snapshots: Optional[List[Tuple[str, Optional[datetime]]]] = None,
) -> Optional[Dict[str, Any]]:
    """Validate and merge offset-paginated qualification report pages into one full report."""
    if not pages:
        failures.append(f"missing_source:{source_name}")
        return None

    merged_items: List[Dict[str, Any]] = []
    header: Optional[Dict[str, Any]] = None
    expected_offset = 0
    total_expected: Optional[int] = None
    observed_limit: Optional[int] = None
    observed_request_page_size: Optional[int] = None
    envelope_header_fields = (
        "sweep_id",
        "policy_version",
        "evaluated_at",
        "evaluated",
        "qualified",
        "drafted",
        "excluded_infrastructure",
        "counts_by_first_failing_criterion",
        "failure_reason",
    )
    page_excluded_keys = {
        "items",
        "limit",
        "offset",
        "page_size",
        "has_more",
        "hasMore",
        "next_page_token",
        "nextPageToken",
        "next_offset",
        "nextOffset",
    }

    for idx, raw_page in enumerate(pages):
        if not isinstance(raw_page, Mapping):
            failures.append(f"malformed_source:{source_name}:page_{idx}_not_object")
            return None

        if "data" in raw_page:
            raw_data = raw_page.get("data")
            if not isinstance(raw_data, Mapping):
                failures.append(f"malformed_source:{source_name}:page_{idx}_data_not_object")
                return None
            is_wrapped = True
            report: Dict[str, Any] = dict(raw_data)
            if "items" in raw_page and raw_page.get("items") is not None:
                if not _strict_json_equal(raw_page.get("items"), report.get("items")):
                    failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_envelope_items")
            for h_field in envelope_header_fields:
                if h_field in raw_page and raw_page.get(h_field) is not None:
                    if not _strict_json_equal(raw_page.get(h_field), report.get(h_field)):
                        failures.append(
                            f"malformed_source:{source_name}:page_{idx}_envelope_data_conflict:{h_field}"
                        )
        else:
            is_wrapped = False
            report = dict(raw_page)

        ts_start = len(snapshot_timestamps)
        if require_snapshot_at:
            raw_meta = raw_page.get("meta")
            if not isinstance(raw_meta, Mapping) or raw_meta.get("snapshot_at") in (None, ""):
                failures.append(f"window_drift:missing_snapshot_at:{source_name}[{idx}]")
        _collect_meta_observation_timestamps(
            raw_page,
            ts_prefix=f"{source_name}[{idx}]",
            unavailable_prefix=source_name,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
        )
        outer_found, outer_errs = _extract_explicit_tenants(
            raw_page,
            prefix=f"{source_name}[{idx}]",
            include_meta=True,
            include_metadata=True,
        )
        failures.extend(outer_errs)
        if page_tenants is not None:
            for field, val in outer_found:
                page_tenants.append((f"{source_name}[{idx}].{field}", val))
        if is_wrapped:
            _collect_meta_observation_timestamps(
                report,
                ts_prefix=f"{source_name}[{idx}].data",
                unavailable_prefix=source_name,
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
            )
            inner_found, inner_errs = _extract_explicit_tenants(
                report,
                prefix=f"{source_name}[{idx}].data",
                include_meta=True,
                include_metadata=True,
            )
            failures.extend(inner_errs)
            if page_tenants is not None:
                for field, val in inner_found:
                    page_tenants.append((f"{source_name}[{idx}].data.{field}", val))
            if outer_found and inner_found and {v for _, v in outer_found} != {v for _, v in inner_found}:
                failures.append(f"tenant_mismatch:{source_name}[{idx}]:envelope_data_conflict")

        signal_containers: List[Mapping[str, Any]] = [raw_page]
        holder_pairs: List[Tuple[str, Mapping[str, Any]]] = [("envelope", raw_page)]
        if is_wrapped:
            holder_pairs.append(("data", report))
        for owner_label, holder in holder_pairs:
            for sub_key in ("meta", "page_info"):
                sub_val = holder.get(sub_key)
                if sub_val is not None:
                    if not isinstance(sub_val, Mapping):
                        failures.append(
                            f"malformed_source:{source_name}:page_{idx}_{owner_label}_{sub_key}_not_object"
                        )
                    else:
                        signal_containers.append(sub_val)
        if is_wrapped:
            signal_containers.append(report)

        for container in signal_containers:
            if "truncated" in container and container.get("truncated") is not None:
                t_flag = container.get("truncated")
                if not isinstance(t_flag, bool):
                    failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_truncated")
                elif t_flag is True:
                    failures.append(f"pagination_incomplete:{source_name}:truncated_flag")

        raw_failure_reason = report.get("failure_reason")
        if raw_failure_reason is not None:
            if not isinstance(raw_failure_reason, str):
                failures.append(f"qualification_report_failed:{source_name}:malformed_failure_reason")
            elif raw_failure_reason != "":
                failures.append(f"qualification_report_failed:{source_name}:failure_reason_present")

        raw_items = report.get("items")
        if not isinstance(raw_items, list):
            failures.append(f"malformed_source:{source_name}:page_{idx}_items_not_list")
            return None

        total_val = report.get("total")
        if not _is_int(total_val) or total_val < 0:
            failures.append(f"pagination_incomplete:{source_name}:missing_or_invalid_total")
            return None

        explicit_totals: List[int] = []
        for container in signal_containers:
            if "total" in container and container.get("total") is not None:
                c_total = container.get("total")
                if not _is_int(c_total) or c_total < 0:
                    failures.append(f"pagination_incomplete:{source_name}:invalid_total")
                else:
                    explicit_totals.append(int(c_total))
        if len(set(explicit_totals)) > 1:
            failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_total")

        if "offset" in report and report.get("offset") is None:
            failures.append(f"pagination_incomplete:{source_name}:invalid_offset")
            return None
        explicit_offsets: List[int] = []
        for container in signal_containers:
            if "offset" in container and container.get("offset") is not None:
                c_off = container.get("offset")
                if not _is_int(c_off) or c_off < 0:
                    failures.append(f"pagination_incomplete:{source_name}:invalid_offset")
                    return None
                explicit_offsets.append(int(c_off))
        if len(set(explicit_offsets)) > 1:
            failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_offset")

        if "offset" in report:
            offset_val = int(report["offset"])
        elif explicit_offsets:
            offset_val = explicit_offsets[0]
        else:
            offset_val = 0

        if offset_val != expected_offset:
            failures.append(
                f"pagination_incomplete:{source_name}:unexpected_offset:{offset_val}!={expected_offset}"
            )

        if "limit" in report and report.get("limit") is None:
            failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_limit")
        explicit_limits: List[int] = []
        limit_invalid = False
        for container in signal_containers:
            for lim_key in ("limit", "page_size"):
                if lim_key in container and container.get(lim_key) is not None:
                    lim_val = container.get(lim_key)
                    if not _is_int(lim_val) or lim_val < 1:
                        failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_limit")
                        limit_invalid = True
                    else:
                        explicit_limits.append(int(lim_val))
        if len(set(explicit_limits)) > 1:
            failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_limit")
        elif explicit_limits and not limit_invalid:
            page_limit = explicit_limits[0]
            if len(raw_items) > page_limit:
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_exceeds_limit:got={len(raw_items)}>limit={page_limit}"
                )
            if observed_limit is None:
                observed_limit = page_limit
            elif page_limit != observed_limit:
                failures.append(f"window_drift:{source_name}:limit_changed_across_pages")
            if (offset_val + len(raw_items)) < total_val and len(raw_items) < page_limit:
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_short_page_before_total:got={len(raw_items)}<limit={page_limit}"
                )

        has_more_pages = idx + 1 < len(pages)
        more_by_total = (offset_val + len(raw_items)) < total_val

        has_more_vals: List[bool] = []
        for container in signal_containers:
            for hm_key in ("has_more", "hasMore"):
                if hm_key in container and container.get(hm_key) is not None:
                    hm_val = container.get(hm_key)
                    if not isinstance(hm_val, bool):
                        failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_{hm_key}")
                    else:
                        has_more_vals.append(hm_val)
        if len(set(has_more_vals)) > 1:
            failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_has_more")
        elif has_more_vals:
            hm_bool = has_more_vals[0]
            if hm_bool is True and not has_more_pages:
                failures.append(f"pagination_incomplete:{source_name}:page_{idx}_has_more_true_on_terminal_page")
            if hm_bool is True and not more_by_total:
                failures.append(f"pagination_incomplete:{source_name}:page_{idx}_has_more_contradicts_total")
            if hm_bool is False and (has_more_pages or more_by_total):
                failures.append(f"malformed_source:{source_name}:page_{idx}_has_more_false_with_more_pages")

        norm_tokens: List[str] = []
        for container in signal_containers:
            for tok_key in ("next_page_token", "nextPageToken"):
                if tok_key in container:
                    raw_tok = container.get(tok_key)
                    if raw_tok is None:
                        norm_tokens.append("")
                    elif isinstance(raw_tok, str):
                        norm_tokens.append(raw_tok.strip())
                    else:
                        failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_next_page_token")
        if len(set(norm_tokens)) > 1:
            failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_next_page_token")
        token_str = next((t for t in norm_tokens if t), "")
        if token_str:
            if not has_more_pages:
                failures.append(f"pagination_incomplete:{source_name}:next_page_token_unfetched")
            if not more_by_total:
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_next_page_token_contradicts_total"
                )
            if has_more_vals and has_more_vals[0] is False:
                failures.append(f"malformed_source:{source_name}:page_{idx}_has_more_false_with_next_token")
            if has_more_pages:
                tok_off = _parse_offset_token(token_str)
                if tok_off is None:
                    failures.append(
                        f"pagination_incomplete:{source_name}:page_{idx}_unexpected_next_page_token:non_offset"
                    )
                elif tok_off != offset_val + len(raw_items):
                    failures.append(
                        f"pagination_incomplete:{source_name}:page_{idx}_unexpected_next_page_token:{tok_off}!={offset_val + len(raw_items)}"
                    )
        elif norm_tokens and has_more_pages:
            failures.append(f"pagination_incomplete:{source_name}:extra_pages_after_terminal_token")

        norm_next_offsets: List[Optional[int]] = []
        for container in signal_containers:
            for no_key in ("next_offset", "nextOffset"):
                if no_key in container:
                    no_val = container.get(no_key)
                    if no_val is None:
                        norm_next_offsets.append(None)
                    elif not _is_int(no_val) or no_val < 0:
                        failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_next_offset")
                    else:
                        norm_next_offsets.append(int(no_val))
        if len(set(norm_next_offsets)) > 1:
            failures.append(f"malformed_source:{source_name}:page_{idx}_inconsistent_next_offset")
        no_int = next((v for v in norm_next_offsets if v is not None), None)
        if no_int is not None:
            if not has_more_pages or not more_by_total:
                failures.append(f"pagination_incomplete:{source_name}:page_{idx}_next_offset_unfetched")
            elif no_int != offset_val + len(raw_items):
                failures.append(
                    f"pagination_incomplete:{source_name}:page_{idx}_unexpected_next_offset:{no_int}"
                )
            if has_more_vals and has_more_vals[0] is False:
                failures.append(f"malformed_source:{source_name}:page_{idx}_has_more_false_with_next_offset")
            if token_str:
                tok_off = _parse_offset_token(token_str)
                if tok_off is not None and tok_off != no_int:
                    failures.append(
                        f"malformed_source:{source_name}:page_{idx}_next_offset_conflicts_with_next_token"
                    )
            elif norm_tokens:
                failures.append(
                    f"malformed_source:{source_name}:page_{idx}_next_offset_conflicts_with_terminal_token"
                )
        elif norm_next_offsets and token_str:
            failures.append(
                f"malformed_source:{source_name}:page_{idx}_next_offset_conflicts_with_next_token"
            )

        for cnt_field in ("evaluated", "qualified", "drafted", "excluded_infrastructure"):
            if cnt_field not in report or not _is_int(report.get(cnt_field)) or report[cnt_field] < 0:
                failures.append(f"malformed_source:{source_name}:page_{idx}_invalid_{cnt_field}")
        raw_cbf = report.get("counts_by_first_failing_criterion")
        if not isinstance(raw_cbf, Mapping):
            failures.append(
                f"malformed_source:{source_name}:page_{idx}_invalid_counts_by_first_failing_criterion"
            )
        else:
            for ck, cv in raw_cbf.items():
                if not isinstance(ck, str) or ck not in CRITERIA:
                    failures.append(
                        f"malformed_source:{source_name}:page_{idx}_invalid_counts_by_first_failing_criterion:unknown_key"
                    )
                elif not _is_int(cv) or cv < 0:
                    failures.append(
                        f"malformed_source:{source_name}:page_{idx}_invalid_counts_by_first_failing_criterion:{ck}"
                    )

        if header is None:
            header = {k: v for k, v in report.items() if k not in page_excluded_keys}
            total_expected = total_val
        else:
            current_header = {k: v for k, v in report.items() if k not in page_excluded_keys}
            for field in (
                "tenant_id",
                "sweep_id",
                "policy_version",
                "evaluated_at",
                "evaluated",
                "qualified",
                "drafted",
                "excluded_infrastructure",
                "counts_by_first_failing_criterion",
                "failure_reason",
                "total",
            ):
                if not _strict_json_equal(header.get(field), current_header.get(field)):
                    failures.append(f"window_drift:{source_name}:header_changed_across_pages:{field}")
                    break

        if not raw_items and offset_val < total_val:
            failures.append(f"pagination_incomplete:{source_name}:empty_page_before_total")
            break

        page_snap_dt = _min_valid_rfc3339(snapshot_timestamps[ts_start:])
        for row_idx, item in enumerate(raw_items):
            if not isinstance(item, Mapping):
                failures.append(f"malformed_source:{source_name}:page_{idx}_row_not_object")
            else:
                row_ts_start = len(snapshot_timestamps)
                _collect_meta_observation_timestamps(
                    item,
                    ts_prefix=f"{source_name}[{idx}].items[{row_idx}]",
                    unavailable_prefix=source_name,
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                )
                row_snap_dt = _min_valid_rfc3339(snapshot_timestamps[row_ts_start:])
                eff_row_snap_dt = min(
                    [dt for dt in (page_snap_dt, row_snap_dt) if dt is not None],
                    default=None,
                )
                row_id = str(item.get("decision_id") or f"page_{idx}_idx_{row_idx}").strip()
                if "qualified" not in item or not isinstance(item.get("qualified"), bool):
                    failures.append(
                        f"malformed_qualification_row:{source_name}:{row_id}:missing_or_invalid_qualified_flag"
                    )
                if "drafted" not in item or not isinstance(item.get("drafted"), bool):
                    failures.append(
                        f"malformed_qualification_row:{source_name}:{row_id}:missing_or_invalid_drafted_flag"
                    )
                merged_items.append(dict(item))
                if item_page_snapshots is not None:
                    item_page_snapshots.append((f"{source_name}[{idx}]", eff_row_snap_dt))
        if page_snapshots is not None:
            page_snapshots.append((f"{source_name}[{idx}]", _min_valid_rfc3339(snapshot_timestamps[ts_start:])))

        _, observed_request_page_size = _validate_page_request_meta(
            raw_page,
            source_name=source_name,
            idx=idx,
            expected_offset=expected_offset,
            expected_request_token=None,
            raw_items_len=len(raw_items),
            observed_request_page_size=observed_request_page_size,
            failures=failures,
            allow_token=False,
        )

        expected_offset = offset_val + len(raw_items)
        if not has_more_pages and expected_offset < total_val:
            if len(pages) >= max_pages:
                failures.append(f"pagination_incomplete:{source_name}:max_pages_exceeded")
            else:
                failures.append(
                    f"pagination_incomplete:{source_name}:incomplete_offset:{expected_offset}<{total_val}"
                )

    if total_expected is not None and len(merged_items) != total_expected:
        failures.append(
            f"pagination_incomplete:{source_name}:total_mismatch:{len(merged_items)}!={total_expected}"
        )

    if header is None:
        return None
    if (
        "excluded_infrastructure" not in header
        or not _is_int(header.get("excluded_infrastructure"))
        or header["excluded_infrastructure"] < 0
    ):
        failures.append(f"malformed_source:{source_name}:missing_or_invalid_excluded_infrastructure")
    header["items"] = merged_items
    header["total"] = total_expected
    return header


def _recount_postmortem_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    source_name: str,
    reported_total: Optional[int],
    failures: List[str],
) -> Tuple[Optional[int], Set[str], List[Dict[str, Any]]]:
    dedup: Dict[str, Dict[str, Any]] = {}
    eq_keys: Dict[str, Tuple[str, str, str]] = {}
    raw_rows: List[Dict[str, Any]] = []

    for row in rows:
        row_dict = dict(row)
        raw_rows.append(row_dict)
        pid = _postmortem_id(row_dict)
        if not pid:
            failures.append(f"malformed_source:{source_name}:missing_postmortem_id")
            return None, set(), raw_rows
        explicit_statuses, st_errs = _extract_explicit_statuses(
            row_dict, fields=("status", "state"), prefix=f"{source_name}:postmortem:{pid}"
        )
        failures.extend(st_errs)
        status = _postmortem_status(row_dict)
        status_sig = (
            tuple(sorted({v for _, v in explicit_statuses})) or ("unknown",),
            bool(st_errs),
        )
        key = (
            _postmortem_tenant(row_dict),
            status_sig,
            str(row_dict.get("incident_id") or "").strip(),
        )
        if pid in dedup:
            if eq_keys[pid] != key:
                failures.append(f"conflicting_duplicate_postmortem:{source_name}:{pid}")
            continue
        dedup[pid] = row_dict
        eq_keys[pid] = key
        if status != "draft":
            safe_pm_status = _sanitize_status_token(status)
            failures.append(f"non_draft_postmortem_in_draft_source:{source_name}:{pid}:{safe_pm_status}")

    draft_ids = {pid for pid, row_dict in dedup.items() if _postmortem_status(row_dict) == "draft"}
    recounted_count = len(draft_ids)
    if reported_total is not None and recounted_count != reported_total:
        failures.append(
            f"postmortem_draft_total_mismatch:{source_name}:recounted={recounted_count}!=reported_total={reported_total}"
        )
    return recounted_count, draft_ids, raw_rows


def _collect_postmortem_drafts(
    source: Any,
    *,
    source_name: str,
    max_pages: int,
    failures: List[str],
    snapshot_timestamps: List[Tuple[str, Any]],
    page_tenants: Optional[List[Tuple[str, str]]] = None,
    allow_unpaged_list: bool = False,
    item_page_snapshots: Optional[List[Tuple[str, Optional[datetime]]]] = None,
) -> Tuple[Optional[int], Set[str], List[Dict[str, Any]]]:
    """Validate paginated (or optional unpaged owner) postmortem draft source and recount items."""
    if source is None:
        failures.append(f"missing_source:{source_name}")
        return None, set(), []

    if isinstance(source, list):
        if not source:
            if allow_unpaged_list:
                return 0, set(), []
            failures.append(f"missing_source:{source_name}")
            return None, set(), []
        if allow_unpaged_list and all(
            isinstance(item, Mapping)
            and "page_info" not in item
            and not (isinstance(item.get("data"), list) or isinstance(item.get("items"), list))
            for item in source
        ):
            for item_idx, item in enumerate(source):
                item_ts_start = len(snapshot_timestamps)
                _collect_meta_observation_timestamps(
                    item,
                    ts_prefix=f"{source_name}[{item_idx}]",
                    unavailable_prefix=source_name,
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                )
                if item_page_snapshots is not None:
                    item_page_snapshots.append(
                        (f"{source_name}[unpaged]", _min_valid_rfc3339(snapshot_timestamps[item_ts_start:]))
                    )
            return _recount_postmortem_rows(
                source,
                source_name=source_name,
                reported_total=None,
                failures=failures,
            )
        pages: Sequence[Any] = source
        if not allow_unpaged_list and any(
            not isinstance(item, Mapping)
            or ("items" not in item and "data" not in item and "page_info" not in item)
            for item in source
        ):
            failures.append(f"pagination_incomplete:{source_name}:missing_pagination_envelope")
            return None, set(), []
    elif isinstance(source, Mapping):
        pages = [source]
    else:
        failures.append(f"malformed_source:{source_name}:invalid_type")
        return None, set(), []

    collected_items: List[Dict[str, Any]] = []
    seen_tokens: Set[str] = set()
    reported_total: Optional[int] = None
    summary_reported_total: Optional[int] = None
    summary_total_seen_pages = 0
    summary_total_missing_pages = 0
    expected_offset = 0
    observed_page_size: Optional[int] = None
    observed_request_page_size: Optional[int] = None
    expected_request_token: Optional[str] = None

    for idx, page in enumerate(pages):
        if not isinstance(page, Mapping):
            failures.append(f"malformed_source:{source_name}:page_{idx}_not_object")
            return None, set(), collected_items

        _extract_page_tenant(
            page,
            source_name=source_name,
            idx=idx,
            failures=failures,
            page_tenants=page_tenants,
        )
        meta = page.get("meta")
        if "meta" in page and meta is not None and not isinstance(meta, Mapping):
            failures.append(f"malformed_source:{source_name}:page_{idx}_meta_not_object")
        ts_start = len(snapshot_timestamps)
        if _collect_meta_observation_timestamps(
            page,
            ts_prefix=f"{source_name}[{idx}]",
            unavailable_prefix=source_name,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            check_unavailable_surfaces=("postmortems",),
        ):
            return None, set(), collected_items
        page_snap_dt = _min_valid_rfc3339(snapshot_timestamps[ts_start:])

        has_items = "items" in page and page.get("items") is not None
        has_data = "data" in page and page.get("data") is not None
        if has_items and not isinstance(page.get("items"), list):
            failures.append(f"malformed_source:{source_name}:page_{idx}_items_not_list")
            return None, set(), collected_items
        if has_data and not isinstance(page.get("data"), list):
            failures.append(f"malformed_source:{source_name}:page_{idx}_data_not_list")
            return None, set(), collected_items
        if has_items and has_data and page.get("items") != page.get("data"):
            failures.append(f"malformed_source:{source_name}:page_{idx}_items_data_mismatch")
            return None, set(), collected_items

        raw_items = page.get("items") if has_items else (page.get("data") if has_data else None)
        if raw_items is None:
            failures.append(f"malformed_source:{source_name}:page_{idx}_missing_items")
            return None, set(), collected_items
        for item_idx, item in enumerate(raw_items):
            if not isinstance(item, Mapping):
                failures.append(f"malformed_source:{source_name}:page_{idx}_item_not_object")
                return None, set(), collected_items
            item_dict = dict(item)
            item_ts_start = len(snapshot_timestamps)
            _collect_meta_observation_timestamps(
                item_dict,
                ts_prefix=f"{source_name}[{idx}].items[{item_idx}]",
                unavailable_prefix=source_name,
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
            )
            item_snap_dt = _min_valid_rfc3339(snapshot_timestamps[item_ts_start:])
            eff_snap_dt = min(
                [dt for dt in (page_snap_dt, item_snap_dt) if dt is not None],
                default=None,
            )
            collected_items.append(item_dict)
            if item_page_snapshots is not None:
                item_page_snapshots.append((f"{source_name}[{idx}]", eff_snap_dt))

        page_info = page.get("page_info")
        if page_info is None:
            failures.append(f"pagination_incomplete:{source_name}:page_{idx}_missing_page_info")
            pinfo: Mapping[str, Any] = {}
        elif not isinstance(page_info, Mapping):
            failures.append(f"malformed_source:{source_name}:page_{idx}_page_info_not_object")
            return None, set(), collected_items
        else:
            pinfo = page_info
            if "next_page_token" not in pinfo:
                failures.append(f"pagination_incomplete:{source_name}:page_{idx}_missing_next_page_token")

        has_more_pages = idx + 1 < len(pages)
        reported_total, _, token_str, total_invalid = _validate_page_envelope_signals(
            page=page,
            pinfo=pinfo,
            meta=meta,
            source_name=source_name,
            idx=idx,
            has_more_pages=has_more_pages,
            reported_total=reported_total,
            invalid_total_prefix="malformed_source",
            enforce_has_more_token=True,
            failures=failures,
            expected_next_offset=expected_offset + len(raw_items),
        )
        if total_invalid:
            return None, set(), collected_items

        observed_page_size, _ = _validate_page_offset_and_size(
            page,
            pinfo,
            source_name=source_name,
            idx=idx,
            expected_offset=expected_offset,
            observed_page_size=observed_page_size,
            failures=failures,
            meta=meta,
            raw_items_len=len(raw_items),
        )
        _, observed_request_page_size = _validate_page_request_meta(
            page,
            source_name=source_name,
            idx=idx,
            expected_offset=expected_offset,
            expected_request_token=expected_request_token,
            raw_items_len=len(raw_items),
            observed_request_page_size=observed_request_page_size,
            failures=failures,
            allow_token=True,
        )

        expected_offset, observed_page_size, should_break = _advance_offset_token_page(
            source_name=source_name,
            idx=idx,
            token_str=token_str,
            raw_items_len=len(raw_items),
            expected_offset=expected_offset,
            observed_page_size=observed_page_size,
            has_more_pages=has_more_pages,
            total_pages=len(pages),
            max_pages=max_pages,
            seen_tokens=seen_tokens,
            failures=failures,
            enforce_offset_continuity=True,
        )
        expected_request_token = token_str if token_str else None
        if should_break:
            break

    if reported_total is None:
        failures.append(f"pagination_incomplete:{source_name}:missing_total")
    elif len(collected_items) != reported_total:
        if len(collected_items) > reported_total:
            failures.append(f"malformed_source:{source_name}:total_lt_items")
        else:
            failures.append(
                f"pagination_incomplete:{source_name}:total_mismatch:{len(collected_items)}!={reported_total}"
            )

    return _recount_postmortem_rows(
        collected_items,
        source_name=source_name,
        reported_total=reported_total,
        failures=failures,
    )


def _collect_journal_pages(
    pages: Sequence[Any],
    *,
    max_pages: int,
    failures: List[str],
    snapshot_timestamps: List[Tuple[str, Any]],
    page_tenants: List[Tuple[str, str]],
    journal_summaries: Optional[List[Tuple[str, Mapping[str, Any], Optional[datetime]]]] = None,
) -> Tuple[
    Dict[str, Any],
    Optional[Mapping[str, Any]],
    Optional[Dict[str, int]],
    List[Tuple[str, int, Mapping[str, Any], Optional[datetime]]],
]:
    """Validate paginated or single-page BFF Evolution Journal responses and embedded observation metadata."""
    if not pages:
        failures.append("missing_source:bff_journal")
        return {}, None, None, []

    first_journal_data: Dict[str, Any] = {}
    raw_bff_auto_counts: Optional[Mapping[str, Any]] = None
    bff_auto_counts: Optional[Dict[str, int]] = None
    journal_items: List[Tuple[str, int, Mapping[str, Any], Optional[datetime]]] = []

    seen_tokens: Set[str] = set()
    reported_total: Optional[int] = None
    summary_reported_total: Optional[int] = None
    summary_total_seen_pages = 0
    summary_total_missing_pages = 0
    summary_reported_decision_count: Optional[int] = None
    summary_decision_count_seen_pages = 0
    summary_decision_count_missing_pages = 0
    summary_reported_by_type_decision_count: Optional[int] = None
    all_pages_have_total = True
    all_pages_have_position_proof = True
    expected_offset = 0
    observed_page_size: Optional[int] = None
    observed_request_page_size: Optional[int] = None
    expected_request_token: Optional[str] = None
    total_raw_items = 0
    total_decision_items = 0
    single_page = len(pages) == 1
    seen_journal_ids: Dict[str, int] = {}
    seen_entry_source_keys: Dict[Tuple[str, str], int] = {}
    seen_journal_decision_ids: Dict[str, int] = {}
    unique_actual_identities: Set[Tuple[str, str]] = set()
    has_duplicate_journal_item = False

    relevant_surfaces = (
        "evolution_decisions",
        "postmortems",
        "incidents",
        "personas",
        "management_evolution_journal",
    )
    unavailable_surfaces = (
        "evolution_decisions",
        "postmortems",
        "management_evolution_journal",
    )

    def _collect_journal_item_timestamps(obj: Mapping[str, Any], ts_prefix: str) -> None:
        _collect_meta_observation_timestamps(
            obj,
            ts_prefix=ts_prefix,
            unavailable_prefix="bff_journal",
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            relevant_surfaces=relevant_surfaces,
            check_unavailable_surfaces=unavailable_surfaces,
        )
        for sub_key in JOURNAL_ITEM_SUB_KEYS:
            sub_obj = obj.get(sub_key)
            if isinstance(sub_obj, Mapping):
                _collect_meta_observation_timestamps(
                    sub_obj,
                    ts_prefix=f"{ts_prefix}.{sub_key}",
                    unavailable_prefix="bff_journal",
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                    relevant_surfaces=relevant_surfaces,
                    check_unavailable_surfaces=unavailable_surfaces,
                )
                if isinstance(sub_obj.get("provenance"), Mapping):
                    _collect_meta_observation_timestamps(
                        sub_obj["provenance"],
                        ts_prefix=f"{ts_prefix}.{sub_key}.provenance",
                        unavailable_prefix="bff_journal",
                        snapshot_timestamps=snapshot_timestamps,
                        failures=failures,
                        relevant_surfaces=relevant_surfaces,
                        check_unavailable_surfaces=unavailable_surfaces,
                    )
                if sub_key in ("mutation_review", "mutationReview"):
                    for rel_path, idx_suffix, nested_map in _iter_mutation_review_nested_mappings(
                        sub_obj, include_provenance=False
                    ):
                        _collect_meta_observation_timestamps(
                            nested_map,
                            ts_prefix=f"{ts_prefix}.{sub_key}.{rel_path}{idx_suffix}",
                            unavailable_prefix="bff_journal",
                            snapshot_timestamps=snapshot_timestamps,
                            failures=failures,
                            relevant_surfaces=relevant_surfaces,
                            check_unavailable_surfaces=unavailable_surfaces,
                        )
        for sub_key, dec_obj in _journal_item_embedded_decisions(obj):
            _collect_decision_nested_observation_timestamps(
                dec_obj,
                ts_prefix=f"{ts_prefix}.{sub_key}",
                unavailable_prefix="bff_journal",
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
                relevant_surfaces=relevant_surfaces,
                check_unavailable_surfaces=unavailable_surfaces,
            )

    for idx, j_page in enumerate(pages):
        page_label = "bff_journal" if single_page else f"bff_journal[{idx}]"
        if not isinstance(j_page, Mapping):
            failures.append(
                "malformed_source:bff_journal:not_object"
                if single_page
                else f"malformed_source:bff_journal:page_{idx}_not_object"
            )
            return first_journal_data, raw_bff_auto_counts, bff_auto_counts, journal_items

        j_meta = j_page.get("meta")
        if "meta" in j_page and j_meta is not None and not isinstance(j_meta, Mapping):
            failures.append(f"malformed_source:bff_journal:page_{idx}_meta_not_object")
        if not isinstance(j_meta, Mapping) or j_meta.get("snapshot_at") in (None, ""):
            failures.append(f"window_drift:missing_snapshot_at:{page_label}")

        j_found, j_errs = _extract_explicit_tenants(
            j_page,
            prefix=page_label,
            include_meta=True,
            include_metadata=True,
        )
        failures.extend(j_errs)
        for field, val in j_found:
            page_tenants.append((f"{page_label}.{field}", val))
        page_ts_start = len(snapshot_timestamps)
        _collect_meta_observation_timestamps(
            j_page,
            ts_prefix=page_label,
            unavailable_prefix="bff_journal",
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            relevant_surfaces=relevant_surfaces,
            check_unavailable_surfaces=unavailable_surfaces,
        )

        raw_jdata = j_page.get("data")
        if not isinstance(raw_jdata, Mapping):
            failures.append(f"malformed_source:{page_label}:missing_data")
            return first_journal_data, raw_bff_auto_counts, bff_auto_counts, journal_items

        if idx == 0:
            first_journal_data = dict(raw_jdata)
        _collect_meta_observation_timestamps(
            raw_jdata,
            ts_prefix=f"{page_label}.data",
            unavailable_prefix="bff_journal",
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
            relevant_surfaces=relevant_surfaces,
            check_unavailable_surfaces=unavailable_surfaces,
        )
        page_snap_dt = _min_valid_rfc3339(snapshot_timestamps[page_ts_start:])
        jd_found, jd_errs = _extract_explicit_tenants(
            raw_jdata,
            prefix=f"{page_label}.data",
            include_meta=True,
            include_metadata=True,
        )
        failures.extend(jd_errs)
        for field, val in jd_found:
            page_tenants.append((f"{page_label}.data.{field}", val))
        summary_map: Mapping[str, Any] = {}
        page_summary_total: Optional[int] = None
        page_summary_returned: Optional[int] = None
        raw_summary = raw_jdata.get("summary")
        if "summary" in raw_jdata and raw_summary is not None and not isinstance(raw_summary, Mapping):
            failures.append(f"malformed_source:bff_journal:page_{idx}_summary_not_object")
        elif isinstance(raw_summary, Mapping):
            summary_map = raw_summary
            js_found, js_errs = _extract_explicit_tenants(
                summary_map,
                prefix=f"{page_label}.data.summary",
                include_meta=True,
                include_metadata=True,
            )
            failures.extend(js_errs)
            for field, val in js_found:
                page_tenants.append((f"{page_label}.data.summary.{field}", val))
            _collect_meta_observation_timestamps(
                summary_map,
                ts_prefix=f"{page_label}.data.summary",
                unavailable_prefix="bff_journal",
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
                relevant_surfaces=relevant_surfaces,
                check_unavailable_surfaces=unavailable_surfaces,
            )
            if journal_summaries is not None:
                summary_snap_dt = _min_valid_rfc3339(snapshot_timestamps[page_ts_start:])
                journal_summaries.append((page_label, summary_map, summary_snap_dt))

            page_summary_totals: List[int] = []
            summary_total_invalid = False
            for st_key in ("total_items", "totalItems"):
                if st_key in summary_map:
                    st_val = summary_map.get(st_key)
                    if st_val is None or not _is_int(st_val) or st_val < 0:
                        failures.append(
                            f"malformed_source:bff_journal:page_{idx}_invalid_summary_total_items"
                        )
                        summary_total_invalid = True
                    else:
                        page_summary_totals.append(int(st_val))
            if len(set(page_summary_totals)) > 1:
                failures.append(
                    f"malformed_source:bff_journal:page_{idx}_inconsistent_summary_total_items"
                )
                summary_total_invalid = True
            elif page_summary_totals and not summary_total_invalid:
                page_summary_total = page_summary_totals[0]
                summary_total_seen_pages += 1
                if summary_reported_total is None:
                    summary_reported_total = page_summary_total
                elif summary_reported_total != page_summary_total:
                    failures.append("window_drift:bff_journal:summary_total_items_changed_across_pages")
            elif not summary_total_invalid:
                summary_total_missing_pages += 1

            page_summary_returned_vals: List[int] = []
            summary_returned_invalid = False
            for sr_key in ("returned_items", "returnedItems"):
                if sr_key in summary_map:
                    sr_val = summary_map.get(sr_key)
                    if sr_val is None or not _is_int(sr_val) or sr_val < 0:
                        failures.append(
                            f"malformed_source:bff_journal:page_{idx}_invalid_summary_returned_items"
                        )
                        summary_returned_invalid = True
                    else:
                        page_summary_returned_vals.append(int(sr_val))
            if len(set(page_summary_returned_vals)) > 1:
                failures.append(
                    f"malformed_source:bff_journal:page_{idx}_inconsistent_summary_returned_items"
                )
            elif page_summary_returned_vals and not summary_returned_invalid:
                page_summary_returned = page_summary_returned_vals[0]

            page_summary_decision_count: Optional[int] = None
            page_summary_decision_vals: List[int] = []
            summary_decision_invalid = False
            for sdc_key in ("decision_count", "decisionCount"):
                if sdc_key in summary_map:
                    sdc_val = summary_map.get(sdc_key)
                    if sdc_val is None or not _is_int(sdc_val) or sdc_val < 0:
                        failures.append(
                            f"malformed_source:bff_journal:page_{idx}_invalid_summary_decision_count"
                        )
                        summary_decision_invalid = True
                    else:
                        page_summary_decision_vals.append(int(sdc_val))
            if len(set(page_summary_decision_vals)) > 1:
                failures.append(
                    f"malformed_source:bff_journal:page_{idx}_inconsistent_summary_decision_count"
                )
                summary_decision_invalid = True
            elif page_summary_decision_vals and not summary_decision_invalid:
                page_summary_decision_count = page_summary_decision_vals[0]
                summary_decision_count_seen_pages += 1
                if summary_reported_decision_count is None:
                    summary_reported_decision_count = page_summary_decision_count
                elif summary_reported_decision_count != page_summary_decision_count:
                    failures.append(
                        "window_drift:bff_journal:summary_decision_count_changed_across_pages"
                    )
                if page_summary_total is not None and page_summary_decision_count > page_summary_total:
                    failures.append(
                        f"malformed_source:bff_journal:page_{idx}_summary_decision_count_gt_total:"
                        f"{page_summary_decision_count}>{page_summary_total}"
                    )
            elif not summary_decision_invalid:
                summary_decision_count_missing_pages += 1

            page_by_type_decision_vals: List[int] = []
            by_type_decision_invalid = False
            for bt_key in ("by_type", "byType"):
                if bt_key in summary_map and summary_map.get(bt_key) is not None:
                    bt_map = summary_map.get(bt_key)
                    if not isinstance(bt_map, Mapping):
                        failures.append(
                            f"malformed_source:bff_journal:page_{idx}_summary_{bt_key}_not_object"
                        )
                        by_type_decision_invalid = True
                    elif "evolution_decision" in bt_map:
                        btd_val = bt_map.get("evolution_decision")
                        if btd_val is None or not _is_int(btd_val) or btd_val < 0:
                            failures.append(
                                f"malformed_source:bff_journal:page_{idx}_invalid_summary_by_type_decision_count"
                            )
                            by_type_decision_invalid = True
                        else:
                            page_by_type_decision_vals.append(int(btd_val))
            if len(set(page_by_type_decision_vals)) > 1:
                failures.append(
                    f"malformed_source:bff_journal:page_{idx}_inconsistent_summary_by_type_decision_count"
                )
                by_type_decision_invalid = True
            elif page_by_type_decision_vals and not by_type_decision_invalid:
                page_bt_dec = page_by_type_decision_vals[0]
                if page_summary_decision_count is not None and page_bt_dec != page_summary_decision_count:
                    failures.append(
                        f"malformed_source:bff_journal:page_{idx}_summary_by_type_decision_count_mismatch:"
                        f"{page_bt_dec}!={page_summary_decision_count}"
                    )
                if summary_reported_by_type_decision_count is None:
                    summary_reported_by_type_decision_count = page_bt_dec
                elif summary_reported_by_type_decision_count != page_bt_dec:
                    failures.append(
                        "window_drift:bff_journal:summary_by_type_decision_count_changed_across_pages"
                    )

        raw_counts = raw_jdata.get("auto_proposal_counts")
        if isinstance(raw_counts, Mapping):
            jac_found, jac_errs = _extract_explicit_tenants(
                raw_counts,
                prefix=f"{page_label}.data.auto_proposal_counts",
                include_meta=True,
                include_metadata=True,
            )
            failures.extend(jac_errs)
            for field, val in jac_found:
                page_tenants.append((f"{page_label}.data.auto_proposal_counts.{field}", val))
            _collect_meta_observation_timestamps(
                raw_counts,
                ts_prefix=f"{page_label}.data.auto_proposal_counts",
                unavailable_prefix="bff_journal",
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
                relevant_surfaces=relevant_surfaces,
                check_unavailable_surfaces=unavailable_surfaces,
            )
            if journal_summaries is not None:
                counts_snap_dt = _min_valid_rfc3339(snapshot_timestamps[page_ts_start:])
                journal_summaries.append((f"{page_label}_auto_proposal_counts", raw_counts, counts_snap_dt))
        if idx == 0:
            if not isinstance(raw_counts, Mapping):
                failures.append("malformed_source:bff_journal:missing_auto_proposal_counts")
            else:
                raw_bff_auto_counts = raw_counts
                bff_auto_counts = {
                    key: int(raw_counts[key])
                    for key in AUTO_PROPOSAL_COUNT_KEYS
                    if key in raw_counts and _is_int(raw_counts[key]) and raw_counts[key] >= 0
                }
        else:
            if not isinstance(raw_counts, Mapping):
                failures.append(f"malformed_source:bff_journal:page_{idx}_missing_auto_proposal_counts")
            elif raw_bff_auto_counts is not None and not _strict_json_equal(raw_bff_auto_counts, raw_counts):
                failures.append("window_drift:bff_journal:auto_proposal_counts_changed_across_pages")

        page_info = j_page.get("page_info")
        if page_info is None:
            failures.append(f"pagination_incomplete:bff_journal:page_{idx}_missing_page_info")
            pinfo: Mapping[str, Any] = {}
        elif not isinstance(page_info, Mapping):
            failures.append(f"malformed_source:bff_journal:page_{idx}_page_info_not_object")
            return first_journal_data, raw_bff_auto_counts, bff_auto_counts, journal_items
        else:
            pinfo = page_info
            if "next_page_token" not in pinfo:
                failures.append(f"pagination_incomplete:bff_journal:page_{idx}_missing_next_page_token")

        page_items: List[Any] = []
        raw_items = raw_jdata.get("items")
        if "items" in raw_jdata and raw_items is not None:
            if not isinstance(raw_items, list):
                failures.append(
                    "malformed_source:bff_journal:items_not_list"
                    if single_page
                    else f"malformed_source:bff_journal:page_{idx}_items_not_list"
                )
            else:
                page_items = raw_items
                for j_idx, j_item in enumerate(raw_items):
                    if not isinstance(j_item, Mapping):
                        failures.append(f"malformed_source:{page_label}:item_{j_idx}_not_object")
                        continue
                    if "decision" in j_item and j_item.get("decision") is not None and not isinstance(
                        j_item.get("decision"), Mapping
                    ):
                        failures.append(f"malformed_source:{page_label}:item_{j_idx}_decision_not_object")
                    if "record" in j_item and j_item.get("record") is not None and not isinstance(
                        j_item.get("record"), Mapping
                    ):
                        failures.append(f"malformed_source:{page_label}:item_{j_idx}_record_not_object")
                    item_ts_start = len(snapshot_timestamps)
                    _collect_journal_item_timestamps(j_item, f"{page_label}.data.items[{j_idx}]")
                    item_snap_dt = _min_valid_rfc3339(snapshot_timestamps[item_ts_start:])
                    eff_item_snap_dt = min(
                        [dt for dt in (page_snap_dt, item_snap_dt) if dt is not None],
                        default=None,
                    )
                    journal_items.append((page_label, j_idx, j_item, eff_item_snap_dt))

                    jid_vals: List[str] = []
                    jid_invalid = False
                    for jk in ("journal_id", "journalId", "id"):
                        if jk in j_item and j_item.get(jk) is not None:
                            jv = j_item.get(jk)
                            if not isinstance(jv, str) or not jv.strip():
                                failures.append(
                                    f"malformed_source:{page_label}:item_{j_idx}_invalid_{jk}"
                                )
                                jid_invalid = True
                            else:
                                jid_vals.append(jv.strip())
                    if len(set(jid_vals)) > 1:
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_conflicting_journal_id"
                        )
                        jid_invalid = True

                    et_vals: List[str] = []
                    et_invalid = False
                    for etk in ("entry_type", "entryType"):
                        if etk in j_item and j_item.get(etk) is not None:
                            etv = j_item.get(etk)
                            if not isinstance(etv, str) or not etv.strip():
                                failures.append(
                                    f"malformed_source:{page_label}:item_{j_idx}_invalid_{etk}"
                                )
                                et_invalid = True
                            else:
                                et_vals.append(etv.strip().lower())
                    if len(set(et_vals)) > 1:
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_conflicting_entry_type"
                        )
                        et_invalid = True

                    sid_vals: List[str] = []
                    sid_invalid = False
                    for sk in ("source_id", "sourceId"):
                        if sk in j_item and j_item.get(sk) is not None:
                            sv = j_item.get(sk)
                            if not isinstance(sv, str) or not sv.strip():
                                failures.append(
                                    f"malformed_source:{page_label}:item_{j_idx}_invalid_{sk}"
                                )
                                sid_invalid = True
                            else:
                                sid_vals.append(sv.strip())
                    if len(set(sid_vals)) > 1:
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_conflicting_source_id"
                        )
                        sid_invalid = True

                    entry_type_str = et_vals[0] if et_vals and not et_invalid else ""
                    if not et_vals and not et_invalid:
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_missing_entry_type"
                        )
                    if entry_type_str == "evolution_decision":
                        total_decision_items += 1
                    source_id_str = sid_vals[0] if sid_vals and not sid_invalid else ""
                    if not sid_vals and not sid_invalid:
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_missing_source_id"
                        )
                    explicit_jid = jid_vals[0] if jid_vals and not jid_invalid else ""
                    if not jid_vals and not jid_invalid:
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_missing_journal_id"
                        )

                    embedded_source_ids: List[Tuple[str, str]] = []
                    embedded_decision_ids: List[str] = []
                    decision_sub_present = any(
                        isinstance(j_item.get(k), Mapping)
                        for k in ("decision", "mutation_review", "mutationReview")
                    )
                    if (
                        entry_type_str
                        and entry_type_str != "evolution_decision"
                        and decision_sub_present
                    ):
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_entry_type_embedded_mismatch"
                        )
                    if entry_type_str == "evolution_decision" or decision_sub_present:
                        raw_dec_obj = j_item.get("decision")
                        if isinstance(raw_dec_obj, Mapping):
                            did = _record_id(
                                raw_dec_obj, "decision_id", "id", "evolution_decision_id"
                            )
                            if did:
                                embedded_source_ids.append(("decision", did))
                                embedded_decision_ids.append(did)
                            else:
                                failures.append(
                                    f"malformed_source:{page_label}:item_{j_idx}_decision_missing_id"
                                )
                        raw_rec_obj = j_item.get("record")
                        if isinstance(raw_rec_obj, Mapping) and entry_type_str in (
                            "",
                            "evolution_decision",
                        ):
                            rid = _record_id(
                                raw_rec_obj, "decision_id", "id", "evolution_decision_id"
                            )
                            if rid:
                                embedded_source_ids.append(("record", rid))
                                embedded_decision_ids.append(rid)
                            else:
                                failures.append(
                                    f"malformed_source:{page_label}:item_{j_idx}_record_missing_id"
                                )
                        for mr_k in ("mutation_review", "mutationReview"):
                            raw_mr_obj = j_item.get(mr_k)
                            if isinstance(raw_mr_obj, Mapping):
                                mid = _record_id(
                                    raw_mr_obj,
                                    "decision_id",
                                    "decisionId",
                                    "id",
                                    "evolution_decision_id",
                                )
                                if mid:
                                    embedded_source_ids.append((mr_k, mid))
                                    embedded_decision_ids.append(mid)
                                else:
                                    failures.append(
                                        f"malformed_source:{page_label}:item_{j_idx}_{mr_k}_missing_id"
                                    )
                    elif entry_type_str == "postmortem":
                        for pm_k in ("postmortem", "record"):
                            raw_pm_obj = j_item.get(pm_k)
                            if isinstance(raw_pm_obj, Mapping):
                                pid = _record_id(raw_pm_obj, "postmortem_id", "report_id", "id")
                                if pid:
                                    embedded_source_ids.append((pm_k, pid))
                    elif entry_type_str == "freeze_order":
                        for fo_k in ("freeze_order", "freezeOrder", "record"):
                            raw_fo_obj = j_item.get(fo_k)
                            if isinstance(raw_fo_obj, Mapping):
                                fid = _record_id(raw_fo_obj, "freeze_order_id", "id")
                                if fid:
                                    embedded_source_ids.append((fo_k, fid))
                    elif entry_type_str == "rollback":
                        for rb_k in ("rollback", "record"):
                            raw_rb_obj = j_item.get(rb_k)
                            if isinstance(raw_rb_obj, Mapping):
                                rbid = _record_id(raw_rb_obj, "rollback_id", "id")
                                if rbid:
                                    embedded_source_ids.append((rb_k, rbid))
                    elif entry_type_str == "pool_version":
                        raw_pv_obj = j_item.get("record")
                        if isinstance(raw_pv_obj, Mapping):
                            pv_pid = raw_pv_obj.get("persona_id")
                            pv_num = raw_pv_obj.get("pool_version")
                            if isinstance(pv_pid, str) and pv_pid.strip() and pv_num is not None:
                                embedded_source_ids.append(
                                    ("record", f"{pv_pid.strip()}:v{pv_num}")
                                )

                    embedded_id_set = list(dict.fromkeys(eid for _, eid in embedded_source_ids))
                    if len(embedded_id_set) > 1:
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_conflicting_embedded_source_id"
                        )
                    if (
                        explicit_jid
                        and entry_type_str
                        and source_id_str
                        and explicit_jid != f"{entry_type_str}:{source_id_str}"
                    ):
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_journal_id_source_mismatch"
                        )
                    if source_id_str and any(eid != source_id_str for eid in embedded_id_set):
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_source_id_embedded_mismatch"
                        )
                    if (
                        explicit_jid
                        and entry_type_str
                        and any(
                            explicit_jid != f"{entry_type_str}:{eid}" for eid in embedded_id_set
                        )
                    ):
                        failures.append(
                            f"malformed_source:{page_label}:item_{j_idx}_journal_id_embedded_mismatch"
                        )

                    canonical_journal_id = (
                        explicit_jid
                        if explicit_jid
                        else (
                            f"{entry_type_str}:{source_id_str}"
                            if entry_type_str and source_id_str
                            else (
                                source_id_str
                                or (embedded_id_set[0] if embedded_id_set else "")
                                or _record_id(j_item, "decision_id", "postmortem_id")
                            )
                        )
                    )
                    if canonical_journal_id:
                        dup_reported = False
                        if canonical_journal_id in seen_journal_ids:
                            has_duplicate_journal_item = True
                            dup_reported = True
                            s_jid = _sanitize_journal_id(canonical_journal_id)
                            if seen_journal_ids[canonical_journal_id] != idx:
                                failures.append(
                                    f"pagination_incomplete:bff_journal:duplicate_journal_item_across_pages:{s_jid}"
                                )
                            else:
                                failures.append(
                                    f"malformed_source:bff_journal:duplicate_journal_item:{s_jid}"
                                )
                        else:
                            seen_journal_ids[canonical_journal_id] = idx

                        actual_source_ids = list(
                            dict.fromkeys(
                                [
                                    *embedded_id_set,
                                    *([source_id_str] if source_id_str else []),
                                ]
                            )
                        )
                        if entry_type_str and actual_source_ids:
                            unique_actual_identities.add((entry_type_str, actual_source_ids[0]))
                            for asid in actual_source_ids:
                                es_key = (entry_type_str, asid)
                                if es_key in seen_entry_source_keys:
                                    if not dup_reported:
                                        has_duplicate_journal_item = True
                                        dup_reported = True
                                        s_es = _sanitize_journal_id(f"{entry_type_str}:{asid}")
                                        if seen_entry_source_keys[es_key] != idx:
                                            failures.append(
                                                f"pagination_incomplete:bff_journal:duplicate_journal_item_across_pages:{s_es}"
                                            )
                                        else:
                                            failures.append(
                                                f"malformed_source:bff_journal:duplicate_journal_item:{s_es}"
                                            )
                                else:
                                    seen_entry_source_keys[es_key] = idx
                        else:
                            unique_actual_identities.add(("", canonical_journal_id))

                        actual_decision_ids = list(
                            dict.fromkeys(
                                [
                                    *embedded_decision_ids,
                                    *(
                                        [source_id_str]
                                        if entry_type_str == "evolution_decision" and source_id_str
                                        else []
                                    ),
                                ]
                            )
                        )
                        for adid in actual_decision_ids:
                            if adid in seen_journal_decision_ids:
                                if not dup_reported:
                                    has_duplicate_journal_item = True
                                    dup_reported = True
                                    s_ad = _sanitize_journal_id(f"evolution_decision:{adid}")
                                    if seen_journal_decision_ids[adid] != idx:
                                        failures.append(
                                            f"pagination_incomplete:bff_journal:duplicate_journal_item_across_pages:{s_ad}"
                                        )
                                    else:
                                        failures.append(
                                            f"malformed_source:bff_journal:duplicate_journal_item:{s_ad}"
                                        )
                            else:
                                seen_journal_decision_ids[adid] = idx
        else:
            failures.append(f"malformed_source:bff_journal:page_{idx}_missing_items")

        if page_summary_returned is not None:
            if page_summary_returned != len(page_items):
                failures.append(
                    f"pagination_incomplete:bff_journal:page_{idx}_summary_returned_items_mismatch:"
                    f"{page_summary_returned}!={len(page_items)}"
                )
            if page_summary_total is not None and page_summary_returned > page_summary_total:
                failures.append(
                    f"malformed_source:bff_journal:page_{idx}_summary_returned_gt_total:"
                    f"{page_summary_returned}>{page_summary_total}"
                )

        total_raw_items += len(page_items)
        has_more_pages = idx + 1 < len(pages)
        page_end = expected_offset + len(page_items)
        reported_total, page_has_valid_total, token_str, _ = _validate_page_envelope_signals(
            page=j_page,
            pinfo=pinfo,
            meta=j_meta,
            source_name="bff_journal",
            idx=idx,
            has_more_pages=has_more_pages,
            reported_total=reported_total,
            invalid_total_prefix="pagination_incomplete",
            enforce_has_more_token=True,
            failures=failures,
            expected_next_offset=page_end,
            extra_containers=(raw_jdata, summary_map) if summary_map else (raw_jdata,),
        )
        if not (page_has_valid_total or page_summary_total is not None):
            all_pages_have_total = False
        if page_summary_total is not None:
            if reported_total is not None and page_summary_total != reported_total:
                failures.append(
                    f"pagination_incomplete:bff_journal:page_{idx}_summary_total_mismatch:"
                    f"{page_summary_total}!={reported_total}"
                )
            if token_str and page_end >= page_summary_total:
                failures.append(
                    f"pagination_incomplete:bff_journal:page_{idx}_next_page_token_contradicts_summary_total"
                )
            if not has_more_pages and page_end < page_summary_total:
                failures.append(
                    f"pagination_incomplete:bff_journal:page_{idx}_terminated_before_summary_total:"
                    f"{page_end}<{page_summary_total}"
                )
            if not has_more_pages and page_end > page_summary_total:
                failures.append(
                    f"malformed_source:bff_journal:page_{idx}_items_exceed_summary_total:"
                    f"{page_end}>{page_summary_total}"
                )
            j_meta_map: Mapping[str, Any] = j_meta if isinstance(j_meta, Mapping) else {}
            if page_end < page_summary_total and any(
                c.get(hm_k) is False
                for c in (j_page, pinfo, j_meta_map, raw_jdata, summary_map)
                for hm_k in ("has_more", "hasMore")
            ):
                failures.append(
                    f"malformed_source:bff_journal:page_{idx}_has_more_false_before_summary_total"
                )
        observed_page_size, has_explicit_offset = _validate_page_offset_and_size(
            j_page,
            pinfo,
            source_name="bff_journal",
            idx=idx,
            expected_offset=expected_offset,
            observed_page_size=observed_page_size,
            failures=failures,
            meta=j_meta,
            extra_containers=(raw_jdata, summary_map) if summary_map else (raw_jdata,),
            raw_items_len=len(page_items),
        )
        has_req_pos, observed_request_page_size = _validate_page_request_meta(
            j_page,
            source_name="bff_journal",
            idx=idx,
            expected_offset=expected_offset,
            expected_request_token=expected_request_token,
            raw_items_len=len(page_items),
            observed_request_page_size=observed_request_page_size,
            failures=failures,
            allow_token=True,
        )
        if not (has_req_pos or has_explicit_offset):
            all_pages_have_position_proof = False
        expected_offset, observed_page_size, should_break = _advance_offset_token_page(
            source_name="bff_journal",
            idx=idx,
            token_str=token_str,
            raw_items_len=len(page_items),
            expected_offset=expected_offset,
            observed_page_size=observed_page_size,
            has_more_pages=has_more_pages,
            total_pages=len(pages),
            max_pages=max_pages,
            seen_tokens=seen_tokens,
            failures=failures,
            enforce_offset_continuity=True,
        )
        expected_request_token = token_str if token_str else None
        if should_break:
            break

    if summary_total_seen_pages > 0 and summary_total_missing_pages > 0:
        failures.append("window_drift:bff_journal:summary_total_items_inconsistent_across_pages")
    if summary_decision_count_seen_pages > 0 and summary_decision_count_missing_pages > 0:
        failures.append("window_drift:bff_journal:summary_decision_count_inconsistent_across_pages")
    if summary_reported_decision_count is not None and total_decision_items != summary_reported_decision_count:
        failures.append(
            f"malformed_source:bff_journal:summary_decision_count_mismatch:"
            f"{total_decision_items}!={summary_reported_decision_count}"
        )
    if (
        summary_reported_by_type_decision_count is not None
        and total_decision_items != summary_reported_by_type_decision_count
    ):
        failures.append(
            f"malformed_source:bff_journal:summary_by_type_decision_count_mismatch:"
            f"{total_decision_items}!={summary_reported_by_type_decision_count}"
        )
    if summary_reported_total is not None:
        if total_raw_items > summary_reported_total:
            failures.append(
                f"malformed_source:bff_journal:summary_total_lt_items:"
                f"{total_raw_items}>{summary_reported_total}"
            )
        elif total_raw_items < summary_reported_total:
            failures.append(
                f"pagination_incomplete:bff_journal:summary_total_mismatch:"
                f"{total_raw_items}!={summary_reported_total}"
            )
    if reported_total is not None and total_raw_items != reported_total:
        failures.append(
            f"pagination_incomplete:bff_journal:total_mismatch:{total_raw_items}!={reported_total}"
        )
    elif (
        reported_total is None
        and summary_reported_total is None
        and not all_pages_have_position_proof
    ):
        failures.append("pagination_incomplete:bff_journal:unverifiable_page_positions")

    if has_duplicate_journal_item:
        effective_total = reported_total if reported_total is not None else summary_reported_total
        unique_count = (
            min(len(seen_journal_ids), len(unique_actual_identities))
            if unique_actual_identities
            else len(seen_journal_ids)
        )
        if effective_total is not None and unique_count < effective_total:
            failures.append(
                f"pagination_incomplete:bff_journal:unique_items_lt_total:{unique_count}<{effective_total}"
            )

    return first_journal_data, raw_bff_auto_counts, bff_auto_counts, journal_items


def _collect_lookup_records(
    raw: Any,
    *,
    source_name: str,
    singular_name: str,
    id_keys: Tuple[str, ...],
    require_id: bool,
    allow_data_list_envelope: bool,
    failures: List[str],
    snapshot_timestamps: List[Tuple[str, Any]],
    page_tenants: List[Tuple[str, str]],
    record_page_snapshots: Optional[List[Tuple[str, Optional[datetime]]]] = None,
) -> Tuple[Dict[str, Optional[Dict[str, Any]]], List[Tuple[str, Dict[str, Any]]]]:
    """Validate and normalize incidents/personas envelopes, IDs, tenants, and duplicates."""
    if raw is None:
        return {}, []

    def _unwrap_entry(val: Any, entry_label: str) -> Tuple[Optional[Dict[str, Any]], Optional[datetime]]:
        entry_ts_start = len(snapshot_timestamps)
        if val is None:
            failures.append(f"malformed_source:{source_name}:{entry_label}:null_value")
            return None, None
        if not isinstance(val, Mapping):
            failures.append(f"malformed_source:{source_name}:{entry_label}:not_object")
            return None, None
        if "data" in val:
            outer_found, outer_errs = _extract_explicit_tenants(
                val,
                prefix=f"{source_name}:{entry_label}",
                include_meta=True,
                include_metadata=True,
            )
            failures.extend(outer_errs)
            for field, tval in outer_found:
                page_tenants.append((f"{source_name}:{entry_label}.{field}", tval))
            _collect_meta_observation_timestamps(
                val,
                ts_prefix=f"{source_name}:{entry_label}",
                unavailable_prefix=f"{source_name}:{entry_label}",
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
            )
            inner = val.get("data")
            if not isinstance(inner, Mapping) or not inner:
                failures.append(f"malformed_source:{source_name}:{entry_label}:invalid_data")
                return None, None
            inner_found, inner_errs = _extract_explicit_tenants(
                inner,
                prefix=f"{source_name}:{entry_label}.data",
                include_meta=True,
                include_metadata=True,
            )
            failures.extend(inner_errs)
            if outer_found and inner_found and {v for _, v in outer_found} != {v for _, v in inner_found}:
                failures.append(f"tenant_mismatch:{source_name}:{entry_label}:envelope_data_conflict")
            _collect_meta_observation_timestamps(
                inner,
                ts_prefix=f"{source_name}:{entry_label}.data",
                unavailable_prefix=f"{source_name}:{entry_label}",
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
            )
            if "metadata" in inner and inner["metadata"] is not None and not isinstance(inner["metadata"], Mapping):
                failures.append(f"malformed_source:{source_name}:{entry_label}:metadata_not_object")
                return None, None
            return dict(inner), _min_valid_rfc3339(snapshot_timestamps[entry_ts_start:])
        if not val:
            failures.append(f"malformed_source:{source_name}:{entry_label}:empty_object")
            return None, None
        _collect_meta_observation_timestamps(
            val,
            ts_prefix=f"{source_name}:{entry_label}",
            unavailable_prefix=f"{source_name}:{entry_label}",
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
        )
        if "metadata" in val and val["metadata"] is not None and not isinstance(val["metadata"], Mapping):
            failures.append(f"malformed_source:{source_name}:{entry_label}:metadata_not_object")
            return None, None
        return dict(val), _min_valid_rfc3339(snapshot_timestamps[entry_ts_start:])

    def _validate_rec_id(rec: Mapping[str, Any], entry_label: str) -> Tuple[str, bool]:
        id_vals: List[str] = []
        id_err = False
        for k in id_keys:
            if k in rec and rec.get(k) is not None:
                v = rec.get(k)
                if not isinstance(v, str) or not v.strip():
                    failures.append(f"malformed_source:{source_name}:{entry_label}:invalid_{k}")
                    id_err = True
                else:
                    id_vals.append(v.strip())
        if len(set(id_vals)) > 1:
            failures.append(f"malformed_source:{source_name}:{entry_label}:conflicting_id")
            id_err = True
        return (id_vals[0] if id_vals else ""), id_err

    def _eq_key(rec: Mapping[str, Any]) -> Tuple[Any, ...]:
        explicit_tenants, _ = _extract_explicit_tenants(
            rec, prefix=f"{singular_name}_eq", include_meta=True, include_metadata=True
        )
        if singular_name == "incident":
            return (
                tuple(explicit_tenants),
                str(rec.get("incident_cluster_id") or "").strip(),
                str(rec.get("binding_id") or rec.get("runtime_binding_id") or "").strip(),
                str(rec.get("deployment_plan_id") or "").strip(),
                str(rec.get("persona_capital_binding_id") or "").strip(),
                str(rec.get("status") or "").strip().lower(),
            )
        p_meta = _meta_dict(rec)
        return (
            tuple(explicit_tenants),
            _classify_persona_data_scope(rec),
            str(rec.get("data_scope") or "").strip().lower(),
            str(p_meta.get("data_scope") or "").strip().lower(),
            str(rec.get("dataScope") or "").strip().lower(),
            str(p_meta.get("dataScope") or "").strip().lower(),
            tuple(
                (
                    k,
                    _persona_truthy({k: p_meta.get(k)}, k),
                    _persona_truthy({k: rec.get(k)}, k),
                )
                for k in TEST_FLAG_KEYS
            ),
        )

    records_by_id: Dict[str, Optional[Dict[str, Any]]] = {}
    raw_records: List[Tuple[str, Dict[str, Any]]] = []
    eq_keys: Dict[str, Tuple[Any, ...]] = {}

    list_items: Optional[List[Any]] = None
    list_env_snap_dt: Optional[datetime] = None
    if allow_data_list_envelope and isinstance(raw, Mapping) and "data" in raw:
        outer_found, outer_errs = _extract_explicit_tenants(
            raw,
            prefix=source_name,
            include_meta=True,
            include_metadata=True,
        )
        failures.extend(outer_errs)
        for field, tval in outer_found:
            page_tenants.append((f"{source_name}.{field}", tval))
        env_ts_start = len(snapshot_timestamps)
        _collect_meta_observation_timestamps(
            raw,
            ts_prefix=source_name,
            unavailable_prefix=source_name,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
        )
        list_env_snap_dt = _min_valid_rfc3339(snapshot_timestamps[env_ts_start:])
        if "meta" in raw and raw.get("meta") is not None and not isinstance(raw.get("meta"), Mapping):
            failures.append(f"malformed_source:{source_name}:meta_not_object")
        if "page_info" in raw and raw.get("page_info") is not None and not isinstance(raw.get("page_info"), Mapping):
            failures.append(f"malformed_source:{source_name}:page_info_not_object")
        raw_meta = raw.get("meta") if isinstance(raw.get("meta"), Mapping) else {}
        raw_pinfo = raw.get("page_info") if isinstance(raw.get("page_info"), Mapping) else {}
        for container in (raw, raw_meta, raw_pinfo):
            if "truncated" in container and container.get("truncated") is not None:
                if not isinstance(container.get("truncated"), bool):
                    failures.append(f"malformed_source:{source_name}:invalid_truncated")
                elif container.get("truncated") is True:
                    failures.append(f"pagination_incomplete:{source_name}:truncated_flag")
            for hm_k in ("has_more", "hasMore"):
                if hm_k in container and container.get(hm_k) is not None:
                    hm_v = container.get(hm_k)
                    if not isinstance(hm_v, bool):
                        failures.append(f"malformed_source:{source_name}:invalid_{hm_k}")
                    elif hm_v is True:
                        failures.append(f"pagination_incomplete:{source_name}:has_more_true")
            for tok_k in ("next_page_token", "nextPageToken"):
                if tok_k in container and container.get(tok_k) is not None:
                    tok_v = container.get(tok_k)
                    if not isinstance(tok_v, str):
                        failures.append(f"malformed_source:{source_name}:invalid_{tok_k}")
                    elif tok_v.strip():
                        failures.append(f"pagination_incomplete:{source_name}:next_page_token_unfetched")
            for no_k in ("next_offset", "nextOffset"):
                if no_k in container and container.get(no_k) is not None:
                    no_v = container.get(no_k)
                    if not _is_int(no_v) or no_v < 0:
                        failures.append(f"malformed_source:{source_name}:invalid_{no_k}")
                    else:
                        failures.append(f"pagination_incomplete:{source_name}:next_offset_unfetched")
            if "offset" in container and container.get("offset") is not None:
                off_v = container.get("offset")
                if not _is_int(off_v) or off_v < 0:
                    failures.append(f"malformed_source:{source_name}:invalid_offset")
                elif off_v > 0:
                    failures.append(f"pagination_incomplete:{source_name}:nonzero_offset")
        if not isinstance(raw.get("data"), list):
            failures.append(f"malformed_source:{source_name}:data_not_list")
            return records_by_id, raw_records
        list_items = raw["data"]
        explicit_totals: List[int] = []
        total_invalid = False
        for container in (raw, raw_meta, raw_pinfo):
            if "total" in container and container.get("total") is not None:
                t_val = container.get("total")
                if not _is_int(t_val) or t_val < 0:
                    failures.append(f"malformed_source:{source_name}:invalid_total")
                    total_invalid = True
                else:
                    explicit_totals.append(int(t_val))
        if len(set(explicit_totals)) > 1:
            failures.append(f"malformed_source:{source_name}:inconsistent_total")
        elif explicit_totals and not total_invalid and explicit_totals[0] != len(list_items):
            failures.append(
                f"pagination_incomplete:{source_name}:total_mismatch:{len(list_items)}!={explicit_totals[0]}"
            )
    elif allow_data_list_envelope and isinstance(raw, Mapping) and "data" not in raw and ("meta" in raw or "page_info" in raw):
        outer_found, outer_errs = _extract_explicit_tenants(
            raw,
            prefix=source_name,
            include_meta=True,
            include_metadata=True,
        )
        failures.extend(outer_errs)
        for field, tval in outer_found:
            page_tenants.append((f"{source_name}.{field}", tval))
        _collect_meta_observation_timestamps(
            raw,
            ts_prefix=source_name,
            unavailable_prefix=source_name,
            snapshot_timestamps=snapshot_timestamps,
            failures=failures,
        )
        failures.append(f"malformed_source:{source_name}:missing_data")
        return records_by_id, raw_records
    elif isinstance(raw, list):
        list_items = raw
    elif isinstance(raw, Mapping):
        for key, val in raw.items():
            clean_key = str(key).strip()
            s_key = _sanitize_identifier(clean_key)
            if not clean_key:
                failures.append(f"malformed_source:{source_name}:empty_key")
                continue
            rec, entry_snap_dt = _unwrap_entry(val, s_key)
            if rec is None:
                records_by_id[clean_key] = None
                continue
            raw_records.append((clean_key, rec))
            if record_page_snapshots is not None:
                record_page_snapshots.append((f"{source_name}:{s_key}", entry_snap_dt))
            rec_id, id_err = _validate_rec_id(rec, s_key)
            if id_err:
                records_by_id[clean_key] = None
                continue
            if require_id and not rec_id:
                failures.append(f"malformed_source:{source_name}:{s_key}:missing_id")
                records_by_id[clean_key] = None
                continue
            if rec_id and rec_id != clean_key:
                failures.append(
                    f"malformed_source:{source_name}:{s_key}:id_mismatch:{_sanitize_identifier(rec_id)}!={s_key}"
                )
                records_by_id[clean_key] = None
                continue
            records_by_id[clean_key] = rec
        return records_by_id, raw_records
    else:
        failures.append(f"malformed_source:{source_name}:invalid_type")
        return records_by_id, raw_records

    for idx, item in enumerate(list_items):
        entry_label = f"idx_{idx}"
        rec, entry_snap_dt = _unwrap_entry(item, entry_label)
        if rec is None:
            continue
        rec_id, id_err = _validate_rec_id(rec, entry_label)
        if id_err:
            continue
        if not rec_id:
            failures.append(f"malformed_source:{source_name}:{entry_label}:missing_id")
            continue
        raw_records.append((rec_id, rec))
        if record_page_snapshots is not None:
            eff_snap_dt = min(
                [dt for dt in (list_env_snap_dt, entry_snap_dt) if dt is not None],
                default=None,
            )
            record_page_snapshots.append((f"{source_name}:{entry_label}", eff_snap_dt))
        key = _eq_key(rec)
        if rec_id in records_by_id:
            if not _strict_json_equal(eq_keys[rec_id], key):
                failures.append(f"conflicting_duplicate_{singular_name}:{_sanitize_identifier(rec_id)}")
            continue
        records_by_id[rec_id] = rec
        eq_keys[rec_id] = key

    return records_by_id, raw_records


# ---------------------------------------------------------------------------
# Core recount & verification engine
# ---------------------------------------------------------------------------


def verify_snapshot(
    snapshot: Mapping[str, Any],
    *,
    tenant_id: Optional[str] = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_window_skew_seconds: int = DEFAULT_MAX_WINDOW_SKEW_SECONDS,
    require_owner_evolution: bool = False,
    require_owner_postmortems: bool = False,
) -> Dict[str, Any]:
    """Run independent fail-closed recount verification over a read-only snapshot."""
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a JSON object")

    failures: List[str] = []
    snapshot_timestamps: List[Tuple[str, Any]] = []
    page_tenants: List[Tuple[str, str]] = []

    if snapshot.get("captured_at") is not None:
        snapshot_timestamps.append(("snapshot.captured_at", snapshot.get("captured_at")))
    if snapshot.get("capture_completed_at") is not None:
        snapshot_timestamps.append(("snapshot.capture_completed_at", snapshot.get("capture_completed_at")))
    if "capture_timestamps" in snapshot and snapshot.get("capture_timestamps") is not None:
        raw_ct = snapshot.get("capture_timestamps")
        if isinstance(raw_ct, list):
            for c_idx, entry in enumerate(raw_ct):
                if isinstance(entry, Mapping):
                    src_label = _sanitize_identifier(entry.get("source") or f"idx_{c_idx}", allow_index=True)
                    snapshot_timestamps.append((f"snapshot.capture.{src_label}", entry.get("fetched_at")))
                else:
                    snapshot_timestamps.append((f"snapshot.capture[{c_idx}]", None))
        elif isinstance(raw_ct, Mapping):
            for k, ts_val in raw_ct.items():
                snapshot_timestamps.append((f"snapshot.capture.{_sanitize_identifier(k, allow_index=True)}", ts_val))
        else:
            snapshot_timestamps.append(("snapshot.capture_timestamps", None))

    # --- 1. Decisions (owner and/or BFF) ---
    owner_decisions_raw: Optional[List[Dict[str, Any]]] = None
    owner_decisions_complete = False
    owner_dec_page_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if "owner_decisions" in snapshot:
        raw_od = snapshot["owner_decisions"]
        if raw_od is None:
            failures.append("malformed_source:owner_decisions:null")
        else:
            pre_od_failures = len(failures)
            if isinstance(raw_od, list):
                if any(not isinstance(x, Mapping) for x in raw_od):
                    failures.append("malformed_source:owner_decisions:item_not_object")
                else:
                    owner_decisions_raw = []
                    for item_idx, item in enumerate(raw_od):
                        item_dict = dict(item)
                        item_ts_start = len(snapshot_timestamps)
                        _collect_meta_observation_timestamps(
                            item_dict,
                            ts_prefix=f"owner_decisions[{item_idx}]",
                            unavailable_prefix="owner_decisions",
                            snapshot_timestamps=snapshot_timestamps,
                            failures=failures,
                        )
                        owner_decisions_raw.append(item_dict)
                        owner_dec_page_snapshots.append(
                            (
                                f"owner_decisions[{item_idx}]",
                                _min_valid_rfc3339(snapshot_timestamps[item_ts_start:]),
                            )
                        )
                    owner_decisions_complete = len(failures) == pre_od_failures
            elif isinstance(raw_od, Mapping):
                owner_decisions_raw = _collect_token_pages(
                    [raw_od],
                    source_name="owner_decisions",
                    max_pages=max_pages,
                    failures=failures,
                    snapshot_timestamps=snapshot_timestamps,
                    page_tenants=page_tenants,
                    require_pagination_proof=(
                        "page_info" in raw_od
                        or "next_page_token" in raw_od
                        or "nextPageToken" in raw_od
                        or raw_od.get("has_more") is True
                        or raw_od.get("hasMore") is True
                    ),
                    item_page_snapshots=owner_dec_page_snapshots,
                )
                owner_decisions_complete = len(failures) == pre_od_failures
            else:
                failures.append("malformed_source:owner_decisions:invalid_type")
    if require_owner_evolution and owner_decisions_raw is None:
        failures.append("missing_source:owner_decisions")

    bff_decisions_raw: Optional[List[Dict[str, Any]]] = None
    bff_decisions_complete = False
    bff_dec_page_tenants: List[str] = []
    bff_dec_page_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if "bff_decisions_pages" in snapshot and snapshot["bff_decisions_pages"] is not None:
        pages = snapshot["bff_decisions_pages"]
        if not isinstance(pages, list):
            failures.append("malformed_source:bff_decisions_pages:not_list")
        else:
            pre_bd_failures = len(failures)
            bff_decisions_raw = _collect_token_pages(
                pages,
                source_name="bff_decisions",
                max_pages=max_pages,
                failures=failures,
                snapshot_timestamps=snapshot_timestamps,
                page_tenants=page_tenants,
                item_page_tenants=bff_dec_page_tenants,
                require_pagination_proof=True,
                has_complete_owner_cross_check=owner_decisions_complete,
                require_snapshot_at=True,
                item_page_snapshots=bff_dec_page_snapshots,
            )
            bff_decisions_complete = len(failures) == pre_bd_failures
    elif "bff_decisions" in snapshot and snapshot["bff_decisions"] is not None:
        raw_bd = snapshot["bff_decisions"]
        if isinstance(raw_bd, list):
            failures.append("pagination_incomplete:bff_decisions:missing_pagination_envelope")
            bff_decisions_raw = []
            for item_idx, item in enumerate(raw_bd):
                if isinstance(item, Mapping):
                    item_dict = dict(item)
                    item_ts_start = len(snapshot_timestamps)
                    _collect_meta_observation_timestamps(
                        item_dict,
                        ts_prefix=f"bff_decisions[{item_idx}]",
                        unavailable_prefix="bff_decisions",
                        snapshot_timestamps=snapshot_timestamps,
                        failures=failures,
                    )
                    bff_decisions_raw.append(item_dict)
                    bff_dec_page_snapshots.append(
                        (
                            f"bff_decisions[{item_idx}]",
                            _min_valid_rfc3339(snapshot_timestamps[item_ts_start:]),
                        )
                    )
        elif isinstance(raw_bd, Mapping):
            pre_bd_failures = len(failures)
            bff_decisions_raw = _collect_token_pages(
                [raw_bd],
                source_name="bff_decisions",
                max_pages=max_pages,
                failures=failures,
                snapshot_timestamps=snapshot_timestamps,
                page_tenants=page_tenants,
                item_page_tenants=bff_dec_page_tenants,
                require_pagination_proof=True,
                has_complete_owner_cross_check=owner_decisions_complete,
                require_snapshot_at=True,
                item_page_snapshots=bff_dec_page_snapshots,
            )
            bff_decisions_complete = len(failures) == pre_bd_failures
        else:
            failures.append("malformed_source:bff_decisions:invalid_type")
    else:
        failures.append("missing_source:bff_decisions")

    if owner_decisions_raw is None and bff_decisions_raw is None:
        failures.append("missing_source:decisions")

    def _dedup_decisions(
        records: Optional[List[Dict[str, Any]]],
        *,
        source_label: str,
        require_tenant_field: bool,
    ) -> Tuple[Dict[str, Dict[str, Any]], int, int]:
        if records is None:
            return {}, 0, 0
        dedup: Dict[str, Dict[str, Any]] = {}
        eq_keys: Dict[str, Tuple[Any, ...]] = {}
        duplicates_removed = 0
        for rec in records:
            dec_id = _record_id(rec, "decision_id", "id", "evolution_decision_id")
            if not dec_id:
                failures.append(f"malformed_decision:{source_label}:missing_id")
                continue
            if require_tenant_field and not _decision_tenant(rec):
                failures.append(f"tenant_missing:{source_label}:decision:{dec_id}")
            _, _, st_errs = _resolve_decision_status(
                rec,
                prefix=f"{source_label}_decision:{dec_id}",
            )
            failures.extend(st_errs)
            key = _decision_equivalence_key(rec)
            if dec_id in dedup:
                if not _strict_json_equal(eq_keys[dec_id], key):
                    failures.append(f"conflicting_duplicate_decision:{source_label}:{dec_id}")
                else:
                    duplicates_removed += 1
                continue
            dedup[dec_id] = rec
            eq_keys[dec_id] = key
        return dedup, len(records), duplicates_removed

    pre_dec_dedup_failures = len(failures)
    owner_decisions_by_id, owner_dec_raw_count, owner_dec_dups = _dedup_decisions(
        owner_decisions_raw, source_label="owner", require_tenant_field=True
    )
    bff_decisions_by_id, bff_dec_raw_count, bff_dec_dups = _dedup_decisions(
        bff_decisions_raw, source_label="bff", require_tenant_field=False
    )

    if owner_decisions_raw is not None and bff_decisions_raw is not None:
        if set(owner_decisions_by_id) != set(bff_decisions_by_id):
            failures.append("owner_bff_mismatch:decisions:id_set_differs")
        else:
            for dec_id, o_dec in owner_decisions_by_id.items():
                b_dec = bff_decisions_by_id[dec_id]
                b_tenant = _decision_tenant(b_dec)
                if b_tenant and b_tenant != _decision_tenant(o_dec):
                    failures.append(f"owner_bff_mismatch:decisions:tenant_differs:{dec_id}")
                    break
                # Compare classification-relevant fields (skip tenant fields if BFF omits them; Section 5 validates explicit tenants)
                o_key = _decision_equivalence_key(o_dec)[2:]
                b_key = _decision_equivalence_key(b_dec)[2:]
                if not _strict_json_equal(o_key, b_key):
                    failures.append(f"owner_bff_mismatch:decisions:field_differs:{dec_id}")
                    break
    decisions_dedup_ok = len(failures) == pre_dec_dedup_failures

    decisions_by_id = owner_decisions_by_id if owner_decisions_raw is not None else bff_decisions_by_id
    raw_decisions_count = owner_dec_raw_count if owner_decisions_raw is not None else bff_dec_raw_count
    decision_dups_removed = owner_dec_dups if owner_decisions_raw is not None else bff_dec_dups

    if not decisions_by_id:
        failures.append("empty_sample:decisions_empty")

    # --- 2. Qualification report (owner and/or BFF) ---
    owner_qual: Optional[Dict[str, Any]] = None
    owner_qual_complete = False
    owner_qual_page_snapshots: List[Tuple[str, Optional[datetime]]] = []
    owner_qual_row_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if "owner_qualification_pages" in snapshot:
        pages = snapshot["owner_qualification_pages"]
        if pages is None:
            failures.append("malformed_source:owner_qualification_pages:null")
        elif not isinstance(pages, list):
            failures.append("malformed_source:owner_qualification_pages:not_list")
        else:
            pre_oq_failures = len(failures)
            owner_qual = _collect_qualification_pages(
                pages,
                source_name="owner_qualification",
                max_pages=max_pages,
                failures=failures,
                snapshot_timestamps=snapshot_timestamps,
                page_tenants=page_tenants,
                require_snapshot_at=False,
                page_snapshots=owner_qual_page_snapshots,
                item_page_snapshots=owner_qual_row_snapshots,
            )
            owner_qual_complete = owner_qual is not None and len(failures) == pre_oq_failures
    elif "owner_qualification" in snapshot:
        if snapshot["owner_qualification"] is None:
            failures.append("malformed_source:owner_qualification:null")
        else:
            pre_oq_failures = len(failures)
            owner_qual = _collect_qualification_pages(
                [snapshot["owner_qualification"]],
                source_name="owner_qualification",
                max_pages=max_pages,
                failures=failures,
                snapshot_timestamps=snapshot_timestamps,
                page_tenants=page_tenants,
                require_snapshot_at=False,
                page_snapshots=owner_qual_page_snapshots,
                item_page_snapshots=owner_qual_row_snapshots,
            )
            owner_qual_complete = owner_qual is not None and len(failures) == pre_oq_failures
    if require_owner_evolution and owner_qual is None:
        failures.append("missing_source:owner_qualification")

    bff_qual: Optional[Dict[str, Any]] = None
    bff_qual_complete = False
    bff_qual_page_snapshots: List[Tuple[str, Optional[datetime]]] = []
    bff_qual_row_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if "bff_qualification_pages" in snapshot and snapshot["bff_qualification_pages"] is not None:
        pages = snapshot["bff_qualification_pages"]
        if not isinstance(pages, list):
            failures.append("malformed_source:bff_qualification_pages:not_list")
        else:
            pre_bq_failures = len(failures)
            bff_qual = _collect_qualification_pages(
                pages,
                source_name="bff_qualification",
                max_pages=max_pages,
                failures=failures,
                snapshot_timestamps=snapshot_timestamps,
                page_tenants=page_tenants,
                require_snapshot_at=True,
                page_snapshots=bff_qual_page_snapshots,
                item_page_snapshots=bff_qual_row_snapshots,
            )
            bff_qual_complete = bff_qual is not None and len(failures) == pre_bq_failures
    elif "bff_qualification" in snapshot and snapshot["bff_qualification"] is not None:
        pre_bq_failures = len(failures)
        bff_qual = _collect_qualification_pages(
            [snapshot["bff_qualification"]],
            source_name="bff_qualification",
            max_pages=max_pages,
            failures=failures,
            snapshot_timestamps=snapshot_timestamps,
            page_tenants=page_tenants,
            require_snapshot_at=True,
            page_snapshots=bff_qual_page_snapshots,
            item_page_snapshots=bff_qual_row_snapshots,
        )
        bff_qual_complete = bff_qual is not None and len(failures) == pre_bq_failures
    else:
        failures.append("missing_source:bff_qualification")

    if owner_qual is None and bff_qual is None:
        failures.append("missing_source:qualification_report")

    pre_qual_cross_failures = len(failures)
    if owner_qual is not None and bff_qual is not None:
        for field in (
            "tenant_id",
            "sweep_id",
            "policy_version",
            "evaluated_at",
            "evaluated",
            "qualified",
            "drafted",
            "excluded_infrastructure",
            "counts_by_first_failing_criterion",
            "failure_reason",
            "total",
            "items",
        ):
            if not _strict_json_equal(owner_qual.get(field), bff_qual.get(field)):
                failures.append(f"owner_bff_mismatch:qualification:{field}")
                break
    qual_cross_check_ok = len(failures) == pre_qual_cross_failures

    qual_report = owner_qual if owner_qual is not None else bff_qual
    qual_rows: List[Dict[str, Any]] = list(qual_report.get("items") or []) if qual_report else []
    if qual_report is not None and not qual_rows:
        failures.append("empty_sample:qualification_report_empty")

    # --- 3. BFF Evolution Journal & Postmortem drafts ---
    journal_data: Dict[str, Any] = {}
    raw_bff_auto_counts: Optional[Mapping[str, Any]] = None
    bff_auto_counts: Optional[Dict[str, int]] = None
    journal_items_for_tenant_check: List[Tuple[str, int, Mapping[str, Any], Optional[datetime]]] = []
    journal_summaries: List[Tuple[str, Mapping[str, Any], Optional[datetime]]] = []
    bff_journal_complete = False
    if "bff_journal_pages" in snapshot and snapshot["bff_journal_pages"] is not None:
        raw_j_pages = snapshot["bff_journal_pages"]
        if not isinstance(raw_j_pages, list):
            failures.append("malformed_source:bff_journal_pages:not_list")
        else:
            pre_bj_failures = len(failures)
            (
                journal_data,
                raw_bff_auto_counts,
                bff_auto_counts,
                journal_items_for_tenant_check,
            ) = _collect_journal_pages(
                raw_j_pages,
                max_pages=max_pages,
                failures=failures,
                snapshot_timestamps=snapshot_timestamps,
                page_tenants=page_tenants,
                journal_summaries=journal_summaries,
            )
            bff_journal_complete = len(failures) == pre_bj_failures
    elif "bff_journal" in snapshot and snapshot["bff_journal"] is not None:
        pre_bj_failures = len(failures)
        (
            journal_data,
            raw_bff_auto_counts,
            bff_auto_counts,
            journal_items_for_tenant_check,
        ) = _collect_journal_pages(
            [snapshot["bff_journal"]],
            max_pages=max_pages,
            failures=failures,
            snapshot_timestamps=snapshot_timestamps,
            page_tenants=page_tenants,
            journal_summaries=journal_summaries,
        )
        bff_journal_complete = len(failures) == pre_bj_failures
    else:
        failures.append("missing_source:bff_journal")

    bff_pm_source = (
        snapshot["postmortem_drafts_pages"]
        if "postmortem_drafts_pages" in snapshot and snapshot["postmortem_drafts_pages"] is not None
        else snapshot.get("postmortem_drafts")
    )
    bff_pm_page_snapshots: List[Tuple[str, Optional[datetime]]] = []
    bff_pm_draft_count, bff_pm_draft_ids, bff_pm_raw_rows = _collect_postmortem_drafts(
        bff_pm_source,
        source_name="postmortem_drafts",
        max_pages=max_pages,
        failures=failures,
        snapshot_timestamps=snapshot_timestamps,
        page_tenants=page_tenants,
        allow_unpaged_list=False,
        item_page_snapshots=bff_pm_page_snapshots,
    )

    owner_pm_source: Any = None
    has_owner_pm_pages = "owner_postmortem_drafts_pages" in snapshot
    has_owner_pm_single = "owner_postmortem_drafts" in snapshot
    if has_owner_pm_pages and snapshot["owner_postmortem_drafts_pages"] is None:
        failures.append("malformed_source:owner_postmortem_drafts_pages:null")
    elif has_owner_pm_pages:
        owner_pm_source = snapshot["owner_postmortem_drafts_pages"]
    elif has_owner_pm_single and snapshot["owner_postmortem_drafts"] is None:
        failures.append("malformed_source:owner_postmortem_drafts:null")
    elif has_owner_pm_single:
        owner_pm_source = snapshot["owner_postmortem_drafts"]

    owner_pm_draft_count: Optional[int] = None
    owner_pm_draft_ids: Set[str] = set()
    owner_pm_raw_rows: List[Dict[str, Any]] = []
    owner_pm_page_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if owner_pm_source is not None:
        owner_pm_draft_count, owner_pm_draft_ids, owner_pm_raw_rows = _collect_postmortem_drafts(
            owner_pm_source,
            source_name="owner_postmortem_drafts",
            max_pages=max_pages,
            failures=failures,
            snapshot_timestamps=snapshot_timestamps,
            page_tenants=page_tenants,
            allow_unpaged_list=not has_owner_pm_pages,
            item_page_snapshots=owner_pm_page_snapshots,
        )
        if owner_pm_draft_count is not None and bff_pm_draft_count is not None:
            if owner_pm_draft_count != bff_pm_draft_count:
                failures.append(
                    f"owner_bff_mismatch:postmortem_draft:{owner_pm_draft_count}!={bff_pm_draft_count}"
                )
            elif owner_pm_draft_ids != bff_pm_draft_ids:
                failures.append("owner_bff_mismatch:postmortem_draft:id_set_differs")
    if require_owner_postmortems and owner_pm_draft_count is None:
        failures.append("missing_source:owner_postmortem_drafts")
    effective_pm_draft_count = owner_pm_draft_count if owner_pm_draft_count is not None else bff_pm_draft_count

    # --- 4. Evolution Programs (owner and/or BFF) ---
    owner_programs_raw: Optional[List[Dict[str, Any]]] = None
    owner_programs_complete = False
    owner_prog_page_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if "owner_programs" in snapshot:
        raw_op = snapshot["owner_programs"]
        if raw_op is None:
            failures.append("malformed_source:owner_programs:null")
        else:
            pre_op_failures = len(failures)
            if isinstance(raw_op, list):
                if any(not isinstance(x, Mapping) for x in raw_op):
                    failures.append("malformed_source:owner_programs:item_not_object")
                else:
                    owner_programs_raw = []
                    for item_idx, item in enumerate(raw_op):
                        item_dict = dict(item)
                        item_ts_start = len(snapshot_timestamps)
                        _collect_meta_observation_timestamps(
                            item_dict,
                            ts_prefix=f"owner_programs[{item_idx}]",
                            unavailable_prefix="owner_programs",
                            snapshot_timestamps=snapshot_timestamps,
                            failures=failures,
                        )
                        owner_programs_raw.append(item_dict)
                        owner_prog_page_snapshots.append(
                            (
                                f"owner_programs[{item_idx}]",
                                _min_valid_rfc3339(snapshot_timestamps[item_ts_start:]),
                            )
                        )
                    owner_programs_complete = len(failures) == pre_op_failures
            elif isinstance(raw_op, Mapping):
                owner_programs_raw = _collect_token_pages(
                    [raw_op],
                    source_name="owner_programs",
                    max_pages=max_pages,
                    failures=failures,
                    snapshot_timestamps=snapshot_timestamps,
                    page_tenants=page_tenants,
                    require_pagination_proof=(
                        "page_info" in raw_op
                        or "next_page_token" in raw_op
                        or "nextPageToken" in raw_op
                        or raw_op.get("has_more") is True
                        or raw_op.get("hasMore") is True
                    ),
                    item_page_snapshots=owner_prog_page_snapshots,
                )
                owner_programs_complete = len(failures) == pre_op_failures
            else:
                failures.append("malformed_source:owner_programs:invalid_type")
    if require_owner_evolution and owner_programs_raw is None:
        failures.append("missing_source:owner_programs")

    bff_programs_raw: Optional[List[Dict[str, Any]]] = None
    bff_programs_complete = False
    bff_prog_page_tenants: List[str] = []
    bff_prog_page_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if "bff_programs_pages" in snapshot and snapshot["bff_programs_pages"] is not None:
        pages = snapshot["bff_programs_pages"]
        if not isinstance(pages, list):
            failures.append("malformed_source:bff_programs_pages:not_list")
        else:
            pre_bp_failures = len(failures)
            bff_programs_raw = _collect_token_pages(
                pages,
                source_name="bff_programs",
                max_pages=max_pages,
                failures=failures,
                snapshot_timestamps=snapshot_timestamps,
                page_tenants=page_tenants,
                item_page_tenants=bff_prog_page_tenants,
                require_pagination_proof=True,
                has_complete_owner_cross_check=owner_programs_complete,
                require_snapshot_at=True,
                item_page_snapshots=bff_prog_page_snapshots,
            )
            bff_programs_complete = len(failures) == pre_bp_failures
    elif "bff_programs" in snapshot and snapshot["bff_programs"] is not None:
        raw_bp = snapshot["bff_programs"]
        if isinstance(raw_bp, list):
            failures.append("pagination_incomplete:bff_programs:missing_pagination_envelope")
            bff_programs_raw = []
            for item_idx, item in enumerate(raw_bp):
                if isinstance(item, Mapping):
                    item_dict = dict(item)
                    item_ts_start = len(snapshot_timestamps)
                    _collect_meta_observation_timestamps(
                        item_dict,
                        ts_prefix=f"bff_programs[{item_idx}]",
                        unavailable_prefix="bff_programs",
                        snapshot_timestamps=snapshot_timestamps,
                        failures=failures,
                    )
                    bff_programs_raw.append(item_dict)
                    bff_prog_page_snapshots.append(
                        (
                            f"bff_programs[{item_idx}]",
                            _min_valid_rfc3339(snapshot_timestamps[item_ts_start:]),
                        )
                    )
        elif isinstance(raw_bp, Mapping):
            pre_bp_failures = len(failures)
            bff_programs_raw = _collect_token_pages(
                [raw_bp],
                source_name="bff_programs",
                max_pages=max_pages,
                failures=failures,
                snapshot_timestamps=snapshot_timestamps,
                page_tenants=page_tenants,
                item_page_tenants=bff_prog_page_tenants,
                require_pagination_proof=True,
                has_complete_owner_cross_check=owner_programs_complete,
                require_snapshot_at=True,
                item_page_snapshots=bff_prog_page_snapshots,
            )
            bff_programs_complete = len(failures) == pre_bp_failures
        else:
            failures.append("malformed_source:bff_programs:invalid_type")
    else:
        failures.append("missing_source:bff_programs")

    if owner_programs_raw is None and bff_programs_raw is None:
        failures.append("missing_source:programs")

    def _dedup_programs(
        records: Optional[List[Dict[str, Any]]],
        *,
        source_label: str,
        require_tenant_field: bool,
    ) -> Dict[str, Dict[str, Any]]:
        if records is None:
            return {}
        dedup: Dict[str, Dict[str, Any]] = {}
        eq_keys: Dict[str, Tuple[Any, ...]] = {}
        for rec in records:
            pid = _program_id(rec)
            if not pid:
                failures.append(f"malformed_program:{source_label}:missing_id")
                continue
            if require_tenant_field and not _program_tenant(rec):
                failures.append(f"tenant_missing:{source_label}:program:{pid}")
            _, st_errs = _extract_explicit_statuses(
                rec,
                fields=("status", "state"),
                prefix=f"{source_label}_program:{pid}",
            )
            failures.extend(st_errs)
            key = _program_equivalence_key(rec)
            if pid in dedup:
                if not _strict_json_equal(eq_keys[pid], key):
                    failures.append(f"conflicting_duplicate_program:{source_label}:{pid}")
                else:
                    failures.append(f"duplicate_program:{source_label}:{pid}")
                continue
            dedup[pid] = rec
            eq_keys[pid] = key
        return dedup

    pre_prog_dedup_failures = len(failures)
    owner_programs_by_id = _dedup_programs(
        owner_programs_raw, source_label="owner", require_tenant_field=True
    )
    bff_programs_by_id = _dedup_programs(
        bff_programs_raw, source_label="bff", require_tenant_field=False
    )

    if owner_programs_raw is not None and bff_programs_raw is not None:
        if set(owner_programs_by_id) != set(bff_programs_by_id):
            failures.append("owner_bff_mismatch:programs:id_set_differs")
        else:
            for pid, o_prog in owner_programs_by_id.items():
                b_prog = bff_programs_by_id[pid]
                b_tenant = _program_tenant(b_prog)
                if b_tenant and b_tenant != _program_tenant(o_prog):
                    failures.append(f"owner_bff_mismatch:programs:tenant_differs:{pid}")
                    break
                if not _strict_json_equal(_program_equivalence_key(o_prog)[2:], _program_equivalence_key(b_prog)[2:]):
                    failures.append(f"owner_bff_mismatch:programs:field_differs:{pid}")
                    break
                o_qual = o_prog.get("qualification")
                b_qual = b_prog.get("qualification")
                if isinstance(o_qual, Mapping) and isinstance(b_qual, Mapping):
                    o_q_tenants, _ = _extract_explicit_tenants(
                        o_qual, prefix="prog_qual_owner", include_meta=True, include_metadata=True
                    )
                    b_q_tenants, _ = _extract_explicit_tenants(
                        b_qual, prefix="prog_qual_bff", include_meta=True, include_metadata=True
                    )
                    o_t_set = {v for _, v in o_q_tenants}
                    b_t_set = {v for _, v in b_q_tenants}
                    if o_t_set and b_t_set and o_t_set != b_t_set:
                        failures.append(f"owner_bff_mismatch:programs:qualification_tenant_differs:{pid}")
                        break
    programs_dedup_ok = len(failures) == pre_prog_dedup_failures

    programs_by_id = owner_programs_by_id if owner_programs_raw is not None else bff_programs_by_id

    pre_personas_failures = len(failures)
    personas_record_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if "personas" in snapshot and snapshot["personas"] is None:
        failures.append("malformed_source:personas:null")
        raw_personas_by_id, personas_raw_records = {}, []
    else:
        raw_personas_by_id, personas_raw_records = _collect_lookup_records(
            snapshot.get("personas"),
            source_name="personas",
            singular_name="persona",
            id_keys=("persona_id", "id"),
            require_id=False,
            allow_data_list_envelope=True,
            failures=failures,
            snapshot_timestamps=snapshot_timestamps,
            page_tenants=page_tenants,
            record_page_snapshots=personas_record_snapshots,
        )
    personas_source_invalid = len(failures) > pre_personas_failures
    personas_by_id = {k: v for k, v in raw_personas_by_id.items() if isinstance(v, dict)}
    incidents_record_snapshots: List[Tuple[str, Optional[datetime]]] = []
    if "incidents" in snapshot and snapshot["incidents"] is None:
        failures.append("malformed_source:incidents:null")
        incidents_by_id, incidents_raw_records = {}, []
    else:
        incidents_by_id, incidents_raw_records = _collect_lookup_records(
            snapshot.get("incidents"),
            source_name="incidents",
            singular_name="incident",
            id_keys=("incident_id", "id"),
            require_id=True,
            allow_data_list_envelope=False,
            failures=failures,
            snapshot_timestamps=snapshot_timestamps,
            page_tenants=page_tenants,
            record_page_snapshots=incidents_record_snapshots,
        )

    # --- 5. Tenant consistency (every source & every raw record across all pages) ---
    def _check_record_tenants(
        rec: Mapping[str, Any],
        *,
        label: str,
        rec_id: str,
        expected: str,
    ) -> List[str]:
        s_rec_id = _sanitize_identifier(rec_id, allow_index=True)
        s_expected = _sanitize_identifier(expected)
        found, errs = _extract_explicit_tenants(
            rec,
            prefix=f"{label}:{s_rec_id}",
            include_meta=True,
            include_metadata=True,
        )
        failures.extend(errs)
        for field, t_val in found:
            if t_val != expected:
                s_val = _sanitize_identifier(t_val)
                if field == "tenant_id":
                    failures.append(f"tenant_mismatch:{label}:{s_rec_id}:{s_val}!={s_expected}")
                else:
                    failures.append(f"tenant_mismatch:{label}:{s_rec_id}:{field}:{s_val}!={s_expected}")
        return [t_val for _, t_val in found]

    candidate_tenants: List[Tuple[str, str]] = []
    if tenant_id is not None and str(tenant_id).strip():
        candidate_tenants.append(("cli_or_arg", str(tenant_id).strip()))
    snap_found, snap_errs = _extract_explicit_tenants(
        snapshot,
        prefix="snapshot",
        include_meta=True,
        include_metadata=True,
    )
    failures.extend(snap_errs)
    for field, val in snap_found:
        candidate_tenants.append(("snapshot" if field == "tenant_id" else f"snapshot.{field}", val))
    if owner_qual is not None and str(owner_qual.get("tenant_id") or "").strip():
        candidate_tenants.append(("owner_qualification_report", str(owner_qual["tenant_id"]).strip()))
    if bff_qual is not None and str(bff_qual.get("tenant_id") or "").strip():
        candidate_tenants.append(("bff_qualification_report", str(bff_qual["tenant_id"]).strip()))

    linkage_tenant_unverifiable = False
    expected_tenant = candidate_tenants[0][1] if candidate_tenants else ""
    s_expected_tenant = _sanitize_identifier(expected_tenant) if expected_tenant else ""
    if not expected_tenant:
        failures.append("tenant_missing:unresolved")
        linkage_tenant_unverifiable = True
    else:
        if snap_errs:
            linkage_tenant_unverifiable = True
        for src_label, t_val in candidate_tenants[1:]:
            if t_val != expected_tenant:
                failures.append(
                    f"tenant_mismatch:{src_label}:{_sanitize_identifier(t_val)}!={s_expected_tenant}"
                )
                linkage_tenant_unverifiable = True

        pre_link_tenant_failures = len(failures)
        for src_label, q_rep in (
            ("owner_qualification_report", owner_qual),
            ("bff_qualification_report", bff_qual),
        ):
            if q_rep is not None:
                q_tenant = str(q_rep.get("tenant_id") or "").strip()
                if not q_tenant:
                    failures.append(f"tenant_missing:{src_label}")
                elif q_tenant != expected_tenant:
                    failures.append(
                        f"tenant_mismatch:{src_label}:{_sanitize_identifier(q_tenant)}!={s_expected_tenant}"
                    )

        for src_label, q_rep in (
            ("owner_qualification_row", owner_qual),
            ("bff_qualification_row", bff_qual),
        ):
            if q_rep is not None:
                for q_idx, q_row in enumerate(q_rep.get("items") or []):
                    if not isinstance(q_row, Mapping):
                        continue
                    q_row_id = str(q_row.get("decision_id") or f"idx_{q_idx}").strip()
                    _check_record_tenants(q_row, label=src_label, rec_id=q_row_id, expected=expected_tenant)
                    q_crit = q_row.get("criteria")
                    if isinstance(q_crit, list):
                        for c_idx, c_item in enumerate(q_crit):
                            if not isinstance(c_item, Mapping):
                                continue
                            _check_record_tenants(
                                c_item,
                                label=f"{src_label}.criteria",
                                rec_id=f"{q_row_id}[{c_idx}]",
                                expected=expected_tenant,
                            )
                            for sub_k in ("observed", "threshold"):
                                sub_obj = c_item.get(sub_k)
                                if isinstance(sub_obj, Mapping):
                                    _check_record_tenants(
                                        sub_obj,
                                        label=f"{src_label}.criteria.{sub_k}",
                                        rec_id=f"{q_row_id}[{c_idx}]",
                                        expected=expected_tenant,
                                    )

        for src_label, p_tenant in page_tenants:
            if p_tenant != expected_tenant:
                failures.append(
                    f"tenant_mismatch:{src_label}:{_sanitize_identifier(p_tenant)}!={s_expected_tenant}"
                )
                if src_label.startswith(
                    (
                        "owner_decisions",
                        "bff_decisions",
                        "bff_journal",
                        "owner_qualification",
                        "bff_qualification",
                        "owner_programs",
                        "bff_programs",
                    )
                ):
                    linkage_tenant_unverifiable = True

        def _check_decision_nested_tenants(dec: Mapping[str, Any], *, prefix: str, dec_id: str) -> None:
            if isinstance(dec.get("threshold_snapshots"), list):
                for ts_idx, ts_item in enumerate(dec["threshold_snapshots"]):
                    if isinstance(ts_item, Mapping):
                        _check_record_tenants(
                            ts_item,
                            label=f"{prefix}.threshold_snapshot",
                            rec_id=f"{dec_id}[{ts_idx}]",
                            expected=expected_tenant,
                        )
            if isinstance(dec.get("risk_assessment"), Mapping):
                ra = dec["risk_assessment"]
                _check_record_tenants(
                    ra,
                    label=f"{prefix}.risk_assessment",
                    rec_id=dec_id,
                    expected=expected_tenant,
                )
                if isinstance(ra.get("threshold_triggers"), list):
                    for t_idx, trig in enumerate(ra["threshold_triggers"]):
                        if isinstance(trig, Mapping):
                            _check_record_tenants(
                                trig,
                                label=f"{prefix}.risk_assessment.threshold_trigger",
                                rec_id=f"{dec_id}[{t_idx}]",
                                expected=expected_tenant,
                            )
            if isinstance(dec.get("evidence_refs"), list):
                for e_idx, eref in enumerate(dec["evidence_refs"]):
                    if isinstance(eref, Mapping):
                        _check_record_tenants(
                            eref,
                            label=f"{prefix}.evidence_ref",
                            rec_id=f"{dec_id}[{e_idx}]",
                            expected=expected_tenant,
                        )
            if isinstance(dec.get("review_chain"), list):
                for r_idx, rstep in enumerate(dec["review_chain"]):
                    if isinstance(rstep, Mapping):
                        _check_record_tenants(
                            rstep,
                            label=f"{prefix}.review_step",
                            rec_id=f"{dec_id}[{r_idx}]",
                            expected=expected_tenant,
                        )
            if isinstance(dec.get("execution_result"), Mapping):
                _check_record_tenants(
                    dec["execution_result"],
                    label=f"{prefix}.execution_result",
                    rec_id=dec_id,
                    expected=expected_tenant,
                )
            for rel_path, idx_suffix, nested_map in _iter_mutation_review_nested_mappings(
                dec, include_provenance=False
            ):
                if rel_path in ("risk_assessment", "risk_assessment.threshold_trigger", "evidence_ref", "review_step"):
                    continue
                _check_record_tenants(
                    nested_map,
                    label=f"{prefix}.{rel_path}",
                    rec_id=f"{dec_id}{idx_suffix}",
                    expected=expected_tenant,
                )

        for dec in owner_decisions_raw or []:
            dec_id = _record_id(dec, "decision_id", "id", "evolution_decision_id") or "<missing>"
            _check_record_tenants(dec, label="owner_decision", rec_id=dec_id, expected=expected_tenant)
            _check_decision_nested_tenants(dec, prefix="owner_decision", dec_id=dec_id)

        for b_idx, dec in enumerate(bff_decisions_raw or []):
            dec_id = _record_id(dec, "decision_id", "id", "evolution_decision_id") or "<missing>"
            found_tenants = _check_record_tenants(
                dec, label="bff_decision", rec_id=dec_id, expected=expected_tenant
            )
            _check_decision_nested_tenants(dec, prefix="bff_decision", dec_id=dec_id)
            if not found_tenants:
                page_t = bff_dec_page_tenants[b_idx] if b_idx < len(bff_dec_page_tenants) else ""
                owner_traceable = (
                    owner_decisions_raw is not None
                    and dec_id in owner_decisions_by_id
                    and _decision_tenant(owner_decisions_by_id[dec_id]) == expected_tenant
                )
                if page_t != expected_tenant and not owner_traceable:
                    failures.append(f"tenant_unverifiable:bff_decision:{_sanitize_identifier(dec_id)}")

        def _check_program_nested_tenants(prog: Mapping[str, Any], *, prefix: str, pid: str) -> None:
            qual_block = prog.get("qualification")
            if isinstance(qual_block, Mapping):
                _check_record_tenants(
                    qual_block,
                    label=f"{prefix}.qualification",
                    rec_id=pid,
                    expected=expected_tenant,
                )
                p_crit = qual_block.get("criteria")
                if isinstance(p_crit, list):
                    for c_idx, c_item in enumerate(p_crit):
                        if not isinstance(c_item, Mapping):
                            continue
                        _check_record_tenants(
                            c_item,
                            label=f"{prefix}.qualification.criteria",
                            rec_id=f"{pid}[{c_idx}]",
                            expected=expected_tenant,
                        )
                        for sub_k in ("observed", "threshold"):
                            sub_obj = c_item.get(sub_k)
                            if isinstance(sub_obj, Mapping):
                                _check_record_tenants(
                                    sub_obj,
                                    label=f"{prefix}.qualification.criteria.{sub_k}",
                                    rec_id=f"{pid}[{c_idx}]",
                                    expected=expected_tenant,
                                )
            for rl_key in ("run_links", "runLinks"):
                raw_rl = prog.get(rl_key)
                if isinstance(raw_rl, list):
                    for rl_idx, rl in enumerate(raw_rl):
                        if isinstance(rl, Mapping):
                            _check_record_tenants(
                                rl,
                                label=f"{prefix}.{rl_key}",
                                rec_id=f"{pid}[{rl_idx}]",
                                expected=expected_tenant,
                            )
            for blk_key in ("review", "approval", "rejection"):
                blk = prog.get(blk_key)
                if isinstance(blk, Mapping):
                    _check_record_tenants(
                        blk,
                        label=f"{prefix}.{blk_key}",
                        rec_id=pid,
                        expected=expected_tenant,
                    )
                    decs_list = blk.get("decisions")
                    if isinstance(decs_list, list):
                        for d_idx, d_item in enumerate(decs_list):
                            if isinstance(d_item, Mapping):
                                _check_record_tenants(
                                    d_item,
                                    label=f"{prefix}.{blk_key}.decisions",
                                    rec_id=f"{pid}[{d_idx}]",
                                    expected=expected_tenant,
                                )
            for rcpt_key in ("action_receipts", "actionReceipts"):
                raw_rcpts = prog.get(rcpt_key)
                if isinstance(raw_rcpts, list):
                    for r_idx, rcpt in enumerate(raw_rcpts):
                        if not isinstance(rcpt, Mapping):
                            continue
                        _check_record_tenants(
                            rcpt,
                            label=f"{prefix}.{rcpt_key}",
                            rec_id=f"{pid}[{r_idx}]",
                            expected=expected_tenant,
                        )
                        det = rcpt.get("details")
                        if isinstance(det, Mapping):
                            _check_record_tenants(
                                det,
                                label=f"{prefix}.{rcpt_key}.details",
                                rec_id=f"{pid}[{r_idx}]",
                                expected=expected_tenant,
                            )
                            for dk in ("decisions", "rejected_decisions", "rejectedDecisions"):
                                d_list = det.get(dk)
                                if isinstance(d_list, list):
                                    for d_idx, d_item in enumerate(d_list):
                                        if isinstance(d_item, Mapping):
                                            _check_record_tenants(
                                                d_item,
                                                label=f"{prefix}.{rcpt_key}.details.{dk}",
                                                rec_id=f"{pid}[{r_idx}][{d_idx}]",
                                                expected=expected_tenant,
                                            )

        for prog in owner_programs_raw or []:
            pid = _program_id(prog) or "<missing>"
            _check_record_tenants(prog, label="owner_program", rec_id=pid, expected=expected_tenant)
            _check_program_nested_tenants(prog, prefix="owner_program", pid=pid)

        for b_idx, prog in enumerate(bff_programs_raw or []):
            pid = _program_id(prog) or "<missing>"
            found_tenants = _check_record_tenants(
                prog, label="bff_program", rec_id=pid, expected=expected_tenant
            )
            _check_program_nested_tenants(prog, prefix="bff_program", pid=pid)
            if not found_tenants:
                page_t = bff_prog_page_tenants[b_idx] if b_idx < len(bff_prog_page_tenants) else ""
                owner_traceable = (
                    owner_programs_raw is not None
                    and pid in owner_programs_by_id
                    and _program_tenant(owner_programs_by_id[pid]) == expected_tenant
                )
                if page_t != expected_tenant and not owner_traceable:
                    failures.append(f"tenant_unverifiable:bff_program:{_sanitize_identifier(pid)}")

        if len(failures) > pre_link_tenant_failures:
            linkage_tenant_unverifiable = True

        for src_label, pm_rows in (
            ("postmortem_drafts", bff_pm_raw_rows),
            ("owner_postmortem_drafts", owner_pm_raw_rows),
        ):
            for row in pm_rows:
                pm_id = _postmortem_id(row) or "<missing>"
                _check_record_tenants(
                    row, label=f"{src_label}:postmortem", rec_id=pm_id, expected=expected_tenant
                )

        for inc_id, inc in incidents_raw_records:
            _check_record_tenants(inc, label="incident", rec_id=inc_id, expected=expected_tenant)

        for per_id, per in personas_raw_records:
            _check_record_tenants(per, label="persona", rec_id=per_id, expected=expected_tenant)

        for page_label, j_idx, j_item, _ in journal_items_for_tenant_check:
            ji_id = (
                _record_id(j_item, "id", "source_id", "decision_id", "postmortem_id")
                or f"idx_{j_idx}"
            )
            pre_ji_t = len(failures)
            _check_record_tenants(
                j_item, label="bff_journal_item", rec_id=ji_id, expected=expected_tenant
            )
            if len(failures) > pre_ji_t:
                linkage_tenant_unverifiable = True
            embedded_decs = _journal_item_embedded_decisions(j_item)
            embedded_dec_keys = {k for k, _ in embedded_decs}
            for sub_key in JOURNAL_ITEM_SUB_KEYS:
                sub_obj = j_item.get(sub_key)
                if isinstance(sub_obj, Mapping):
                    pre_sub_t = len(failures)
                    j_sub_id = (
                        _record_id(sub_obj, "decision_id", "id", "evolution_decision_id", "postmortem_id")
                        or ji_id
                    )
                    _check_record_tenants(
                        sub_obj,
                        label=f"bff_journal_item.{sub_key}",
                        rec_id=ji_id,
                        expected=expected_tenant,
                    )
                    if isinstance(sub_obj.get("provenance"), Mapping):
                        _check_record_tenants(
                            sub_obj["provenance"],
                            label=f"bff_journal_item.{sub_key}.provenance",
                            rec_id=ji_id,
                            expected=expected_tenant,
                        )
                    if sub_key in ("mutation_review", "mutationReview"):
                        for rel_path, idx_suffix, nested_map in _iter_mutation_review_nested_mappings(
                            sub_obj, include_provenance=False
                        ):
                            _check_record_tenants(
                                nested_map,
                                label=f"bff_journal_item.{sub_key}.{rel_path}",
                                rec_id=f"{j_sub_id}{idx_suffix}",
                                expected=expected_tenant,
                            )
                    if sub_key in embedded_dec_keys:
                        _check_decision_nested_tenants(
                            sub_obj,
                            prefix=f"bff_journal_item.{sub_key}",
                            dec_id=j_sub_id,
                        )
                    if len(failures) > pre_sub_t:
                        linkage_tenant_unverifiable = True
    # Collect explicit observation timestamps from nested linkage evidence before Section 6.
    def _collect_nested_criteria_timestamps(
        criteria_obj: Any,
        *,
        ts_prefix: str,
        unavailable_prefix: str,
    ) -> None:
        if not isinstance(criteria_obj, list):
            return
        for c_idx, c_item in enumerate(criteria_obj):
            if not isinstance(c_item, Mapping):
                continue
            _collect_meta_observation_timestamps(
                c_item,
                ts_prefix=f"{ts_prefix}.criteria[{c_idx}]",
                unavailable_prefix=unavailable_prefix,
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
            )
            for sub_k in ("observed", "threshold"):
                sub_obj = c_item.get(sub_k)
                if isinstance(sub_obj, Mapping):
                    _collect_meta_observation_timestamps(
                        sub_obj,
                        ts_prefix=f"{ts_prefix}.criteria[{c_idx}].{sub_k}",
                        unavailable_prefix=unavailable_prefix,
                        snapshot_timestamps=snapshot_timestamps,
                        failures=failures,
                    )

    for src_label, raw_dec_list in (
        ("owner", owner_decisions_raw),
        ("bff", bff_decisions_raw),
    ):
        for idx, dec in enumerate(raw_dec_list or []):
            _collect_decision_nested_observation_timestamps(
                dec,
                ts_prefix=f"{src_label}_decisions[{idx}]",
                unavailable_prefix=f"{src_label}_decisions",
                snapshot_timestamps=snapshot_timestamps,
                failures=failures,
            )

    for src_label, q_rep in (
        ("owner_qualification", owner_qual),
        ("bff_qualification", bff_qual),
    ):
        if isinstance(q_rep, Mapping) and isinstance(q_rep.get("items"), list):
            q_policy_version = str(q_rep.get("policy_version") or "").strip() or None
            for q_idx, q_row in enumerate(q_rep["items"]):
                if isinstance(q_row, Mapping):
                    _collect_nested_criteria_timestamps(
                        q_row.get("criteria"),
                        ts_prefix=f"{src_label}.items[{q_idx}]",
                        unavailable_prefix=src_label,
                    )

    for src_label, raw_prog_list in (
        ("owner", owner_programs_raw),
        ("bff", bff_programs_raw),
    ):
        for idx, prog in enumerate(raw_prog_list or []):
            if isinstance(prog.get("qualification"), Mapping):
                _collect_meta_observation_timestamps(
                    prog["qualification"],
                    ts_prefix=f"{src_label}_program[{idx}].qualification",
                    unavailable_prefix=f"{src_label}_program",
                    snapshot_timestamps=snapshot_timestamps,
                    failures=failures,
                )
                _collect_nested_criteria_timestamps(
                    prog["qualification"].get("criteria"),
                    ts_prefix=f"{src_label}_program[{idx}].qualification",
                    unavailable_prefix=f"{src_label}_program",
                )

    # --- 6. Observation window consistency ---
    linkage_ts_prefixes = (
        "snapshot.",
        "owner_decisions",
        "bff_decisions",
        "bff_journal",
        "owner_qualification",
        "bff_qualification",
        "owner_programs",
        "bff_programs",
        "owner_program[",
        "bff_program[",
    )
    linkage_window_unverifiable = False
    parsed_snapshots: List[Tuple[str, datetime]] = []
    for label, raw_ts in snapshot_timestamps:
        parsed = _parse_rfc3339(raw_ts)
        if parsed is None:
            failures.append(f"window_drift:invalid_timestamp:{label}")
            if label.startswith(linkage_ts_prefixes):
                linkage_window_unverifiable = True
        else:
            parsed_snapshots.append((label, parsed))

    skew_seconds: Optional[float] = None
    earliest_snapshot_dt: Optional[datetime] = None
    latest_snapshot_dt: Optional[datetime] = None
    if not parsed_snapshots:
        failures.append("window_drift:missing_observation_timestamp")
        linkage_window_unverifiable = True
    else:
        has_surface_snapshot_dt = any(not label.startswith("snapshot.") for label, _ in parsed_snapshots)
        if not has_surface_snapshot_dt:
            failures.append("window_drift:missing_surface_observation_timestamp")
            linkage_window_unverifiable = True
        earliest_snapshot_dt = min(dt for _, dt in parsed_snapshots)
        latest_snapshot_dt = max(dt for _, dt in parsed_snapshots)
        if len(parsed_snapshots) >= 2:
            skew_seconds = (latest_snapshot_dt - earliest_snapshot_dt).total_seconds()
            if skew_seconds > float(max_window_skew_seconds):
                failures.append(
                    f"window_drift:snapshot_skew_exceeded:{skew_seconds:.1f}s>{max_window_skew_seconds}s"
                )
                linkage_window_unverifiable = True

    pre_link_window_failures = len(failures)
    evaluated_at_str = str(qual_report.get("evaluated_at") or "").strip() if qual_report else ""
    qual_eval_dts: List[Tuple[str, datetime]] = []
    for src_label, q_rep, q_page_snaps in (
        ("owner_qualification", owner_qual, owner_qual_page_snapshots),
        ("bff_qualification", bff_qual, bff_qual_page_snapshots),
    ):
        if q_rep is None:
            continue
        q_eval_str = str(q_rep.get("evaluated_at") or "").strip()
        q_eval_dt = _parse_rfc3339(q_eval_str)
        if q_eval_dt is None:
            failures.append(f"window_drift:{src_label}:evaluated_at_missing_or_invalid")
        else:
            qual_eval_dts.append((src_label, q_eval_dt))
            if earliest_snapshot_dt is not None and q_eval_dt > earliest_snapshot_dt:
                earliest_iso = earliest_snapshot_dt.isoformat().replace("+00:00", "Z")
                failures.append(
                    f"window_drift:qualification_evaluated_at_after_observation_window:{q_eval_str}>{earliest_iso}"
                )
            for page_label, page_snap_dt in q_page_snaps:
                if page_snap_dt is not None and q_eval_dt > page_snap_dt:
                    failures.append(
                        f"window_drift:qualification_evaluated_at_after_page_snapshot:{page_label}"
                    )
        if not str(q_rep.get("policy_version") or "").strip():
            failures.append(f"malformed_source:{src_label}:missing_policy_version")

    def _check_nested_timestamps(
        obj: Mapping[str, Any],
        *,
        label_prefix: str,
        page_label: str,
        page_snap_dt: Optional[datetime],
        skip_fields: Tuple[str, ...] = (),
        reject_blank: bool = False,
    ) -> None:
        # Check only happened-event timestamps; never check scheduled window end times
        # (cooldown_ends_at, observation_window_ends_at, expires_at, scheduled_at).
        for ts_field in HAPPENED_EVENT_TIMESTAMP_FIELDS:
            if ts_field in skip_fields:
                continue
            raw_ts = obj.get(ts_field)
            if ts_field in obj and (raw_ts is not None if reject_blank else raw_ts not in (None, "")):
                nested_dt = _parse_rfc3339(raw_ts)
                if nested_dt is None:
                    failures.append(f"window_drift:{label_prefix}_invalid_{ts_field}")
                else:
                    if page_snap_dt is not None and nested_dt > page_snap_dt:
                        failures.append(
                            f"window_drift:{label_prefix}_{ts_field}_after_page_snapshot:{page_label}"
                        )
                    if latest_snapshot_dt is not None and nested_dt > latest_snapshot_dt:
                        failures.append(
                            f"window_drift:{label_prefix}_{ts_field}_after_observation_window"
                        )

    seen_newer_decisions: Set[str] = set()

    def _check_decision_event_timestamps(
        dec: Mapping[str, Any],
        *,
        src_label: str,
        dec_id: str,
        page_label: str,
        page_snap_dt: Optional[datetime],
        check_qual_eval: bool,
    ) -> None:
        s_dec_id = _sanitize_identifier(dec_id)
        dec_created_dt = _parse_rfc3339(dec.get("created_at"))
        if dec_created_dt is None:
            failures.append(f"window_drift:{src_label}_decision_invalid_created_at:{s_dec_id}")
        else:
            if page_snap_dt is not None and dec_created_dt > page_snap_dt:
                failures.append(
                    f"window_drift:{src_label}_decision_created_after_page_snapshot:{s_dec_id}:{page_label}"
                )
            if latest_snapshot_dt is not None and dec_created_dt > latest_snapshot_dt:
                failures.append(
                    f"window_drift:{src_label}_decision_created_after_observation_window:{s_dec_id}"
                )
            if check_qual_eval and _decision_status(dec) == "proposed":
                for _, q_eval_dt in qual_eval_dts:
                    if dec_created_dt > q_eval_dt and dec_id not in seen_newer_decisions:
                        seen_newer_decisions.add(dec_id)
                        failures.append(f"window_drift:decision_newer_than_qualification_report:{s_dec_id}")
                        break

        for ts_field in ("updated_at", "cooldown_started_at", "observation_window_started_at"):
            if ts_field in dec and dec.get(ts_field) not in (None, ""):
                ev_dt = _parse_rfc3339(dec.get(ts_field))
                if ev_dt is None:
                    failures.append(f"window_drift:{src_label}_decision_invalid_{ts_field}:{s_dec_id}")
                else:
                    if page_snap_dt is not None and ev_dt > page_snap_dt:
                        failures.append(
                            f"window_drift:{src_label}_decision_{ts_field}_after_page_snapshot:{s_dec_id}:{page_label}"
                        )
                    if latest_snapshot_dt is not None and ev_dt > latest_snapshot_dt:
                        failures.append(
                            f"window_drift:{src_label}_decision_{ts_field}_after_observation_window:{s_dec_id}"
                        )

        if isinstance(dec.get("threshold_snapshots"), list):
            for ts_idx, ts_item in enumerate(dec["threshold_snapshots"]):
                if isinstance(ts_item, Mapping):
                    _check_nested_timestamps(
                        ts_item,
                        label_prefix=f"{src_label}_decision_{s_dec_id}_threshold_snapshot_{ts_idx}",
                        page_label=page_label,
                        page_snap_dt=page_snap_dt,
                    )

        if isinstance(dec.get("risk_assessment"), Mapping):
            ra = dec["risk_assessment"]
            _check_nested_timestamps(
                ra,
                label_prefix=f"{src_label}_decision_{s_dec_id}_risk_assessment",
                page_label=page_label,
                page_snap_dt=page_snap_dt,
            )
            if isinstance(ra.get("threshold_triggers"), list):
                for t_idx, trig in enumerate(ra["threshold_triggers"]):
                    if isinstance(trig, Mapping):
                        _check_nested_timestamps(
                            trig,
                            label_prefix=f"{src_label}_decision_{s_dec_id}_risk_assessment_trigger_{t_idx}",
                            page_label=page_label,
                            page_snap_dt=page_snap_dt,
                        )

        if isinstance(dec.get("evidence_refs"), list):
            for e_idx, eref in enumerate(dec["evidence_refs"]):
                if isinstance(eref, Mapping):
                    _check_nested_timestamps(
                        eref,
                        label_prefix=f"{src_label}_decision_{s_dec_id}_evidence_ref_{e_idx}",
                        page_label=page_label,
                        page_snap_dt=page_snap_dt,
                    )

        if "review_chain" in dec and dec.get("review_chain") is not None:
            r_chain = dec["review_chain"]
            if not isinstance(r_chain, list):
                failures.append(f"malformed_decision:{src_label}:{s_dec_id}:review_chain_not_list")
            else:
                for r_idx, rstep in enumerate(r_chain):
                    if not isinstance(rstep, Mapping):
                        failures.append(
                            f"malformed_decision:{src_label}:{s_dec_id}:review_step_{r_idx}_not_object"
                        )
                        continue
                    r_dt = _parse_rfc3339(rstep.get("timestamp"))
                    if r_dt is None:
                        failures.append(
                            f"window_drift:{src_label}_decision_{s_dec_id}_review_step_{r_idx}_invalid_timestamp"
                        )
                    else:
                        if page_snap_dt is not None and r_dt > page_snap_dt:
                            failures.append(
                                f"window_drift:{src_label}_decision_{s_dec_id}_review_step_{r_idx}_timestamp_after_page_snapshot:{page_label}"
                            )
                        if latest_snapshot_dt is not None and r_dt > latest_snapshot_dt:
                            failures.append(
                                f"window_drift:{src_label}_decision_{s_dec_id}_review_step_{r_idx}_timestamp_after_observation_window"
                            )
                    _check_nested_timestamps(
                        rstep,
                        label_prefix=f"{src_label}_decision_{s_dec_id}_review_step_{r_idx}",
                        page_label=page_label,
                        page_snap_dt=page_snap_dt,
                        skip_fields=("timestamp",),
                    )

        if "execution_result" in dec and dec.get("execution_result") is not None:
            exec_res = dec["execution_result"]
            if not isinstance(exec_res, Mapping):
                failures.append(f"malformed_decision:{src_label}:{s_dec_id}:execution_result_not_object")
            else:
                ex_dt = _parse_rfc3339(exec_res.get("executed_at"))
                if ex_dt is None:
                    failures.append(
                        f"window_drift:{src_label}_decision_{s_dec_id}_execution_result_invalid_executed_at"
                    )
                else:
                    if page_snap_dt is not None and ex_dt > page_snap_dt:
                        failures.append(
                            f"window_drift:{src_label}_decision_{s_dec_id}_execution_result_executed_at_after_page_snapshot:{page_label}"
                        )
                    if latest_snapshot_dt is not None and ex_dt > latest_snapshot_dt:
                        failures.append(
                            f"window_drift:{src_label}_decision_{s_dec_id}_execution_result_executed_at_after_observation_window"
                        )
                _check_nested_timestamps(
                    exec_res,
                    label_prefix=f"{src_label}_decision_{s_dec_id}_execution_result",
                    page_label=page_label,
                    page_snap_dt=page_snap_dt,
                    skip_fields=("executed_at",),
                )

        if "required_approvals" in dec and dec.get("required_approvals") is not None:
            req_apps = dec["required_approvals"]
            if not isinstance(req_apps, list):
                failures.append(f"malformed_decision:{src_label}:{s_dec_id}:required_approvals_not_list")
            else:
                for a_idx, astep in enumerate(req_apps):
                    if not isinstance(astep, Mapping):
                        failures.append(
                            f"malformed_decision:{src_label}:{s_dec_id}:required_approval_{a_idx}_not_object"
                        )
                        continue
                    _check_nested_timestamps(
                        astep,
                        label_prefix=f"{src_label}_decision_{s_dec_id}_required_approval_{a_idx}",
                        page_label=page_label,
                        page_snap_dt=page_snap_dt,
                        reject_blank=True,
                    )

        if isinstance(dec.get("proposed_changes"), Mapping):
            pc = dec["proposed_changes"]
            _check_nested_timestamps(
                pc,
                label_prefix=f"{src_label}_decision_{s_dec_id}_proposed_changes",
                page_label=page_label,
                page_snap_dt=page_snap_dt,
            )
            if isinstance(pc.get("change_details"), list):
                for c_idx, cdet in enumerate(pc["change_details"]):
                    if isinstance(cdet, Mapping):
                        _check_nested_timestamps(
                            cdet,
                            label_prefix=f"{src_label}_decision_{s_dec_id}_proposed_changes_detail_{c_idx}",
                            page_label=page_label,
                            page_snap_dt=page_snap_dt,
                        )

        if isinstance(dec.get("rollback_followthrough"), Mapping):
            _check_nested_timestamps(
                dec["rollback_followthrough"],
                label_prefix=f"{src_label}_decision_{s_dec_id}_rollback_followthrough",
                page_label=page_label,
                page_snap_dt=page_snap_dt,
            )

        if isinstance(dec.get("approval_decision"), Mapping):
            app_dec = dec["approval_decision"]
            _check_nested_timestamps(
                app_dec,
                label_prefix=f"{src_label}_decision_{s_dec_id}_approval_decision",
                page_label=page_label,
                page_snap_dt=page_snap_dt,
            )
            if isinstance(app_dec.get("evidence_refs"), list):
                for e_idx, eref in enumerate(app_dec["evidence_refs"]):
                    if isinstance(eref, Mapping):
                        _check_nested_timestamps(
                            eref,
                            label_prefix=f"{src_label}_decision_{s_dec_id}_approval_decision_evidence_ref_{e_idx}",
                            page_label=page_label,
                            page_snap_dt=page_snap_dt,
                        )

    for src_label, raw_dec_list, dec_page_snaps in (
        ("owner", owner_decisions_raw, owner_dec_page_snapshots),
        ("bff", bff_decisions_raw, bff_dec_page_snapshots),
    ):
        for idx, dec in enumerate(raw_dec_list or []):
            dec_id = _record_id(dec, "decision_id", "id", "evolution_decision_id") or "<missing>"
            page_label, page_snap_dt = dec_page_snaps[idx] if idx < len(dec_page_snaps) else ("", None)
            _check_decision_event_timestamps(
                dec,
                src_label=src_label,
                dec_id=dec_id,
                page_label=page_label,
                page_snap_dt=page_snap_dt,
                check_qual_eval=True,
            )

    for page_label, j_idx, j_item, j_snap_dt in journal_items_for_tenant_check:
        ji_id = _sanitize_identifier(
            _record_id(j_item, "id", "source_id", "decision_id", "postmortem_id") or f"idx_{j_idx}"
        )
        for ts_field in ("created_at", "updated_at", "occurred_at"):
            if ts_field in j_item and j_item.get(ts_field) not in (None, ""):
                ji_dt = _parse_rfc3339(j_item.get(ts_field))
                if ji_dt is None:
                    failures.append(f"window_drift:bff_journal_item_{ji_id}_invalid_{ts_field}")
                else:
                    if j_snap_dt is not None and ji_dt > j_snap_dt:
                        failures.append(
                            f"window_drift:bff_journal_item_{ji_id}_{ts_field}_after_page_snapshot:{page_label}"
                        )
                    if latest_snapshot_dt is not None and ji_dt > latest_snapshot_dt:
                        failures.append(
                            f"window_drift:bff_journal_item_{ji_id}_{ts_field}_after_observation_window"
                        )
        embedded_decs = _journal_item_embedded_decisions(j_item)
        embedded_dec_keys = {k for k, _ in embedded_decs}
        _check_nested_timestamps(
            j_item,
            label_prefix=f"bff_journal_item_{ji_id}",
            page_label=page_label,
            page_snap_dt=j_snap_dt,
            skip_fields=("created_at", "updated_at", "occurred_at"),
        )
        for sub_key, j_dec in embedded_decs:
            j_dec_id = _record_id(j_dec, "decision_id", "id", "evolution_decision_id") or ji_id
            _check_decision_event_timestamps(
                j_dec,
                src_label=f"bff_journal_{sub_key}",
                dec_id=j_dec_id,
                page_label=page_label,
                page_snap_dt=j_snap_dt,
                check_qual_eval=True,
            )
        for sub_key in ("postmortem", "freeze_order", "freezeOrder", "rollback", "mutation_review", "mutationReview", "record"):
            if sub_key in embedded_dec_keys:
                continue
            sub_obj = j_item.get(sub_key)
            if isinstance(sub_obj, Mapping):
                _check_nested_timestamps(
                    sub_obj,
                    label_prefix=f"bff_journal_item_{ji_id}_{sub_key}",
                    page_label=page_label,
                    page_snap_dt=j_snap_dt,
                )
                if sub_key in ("mutation_review", "mutationReview"):
                    mr_dec_id_win = _record_id(sub_obj, "decision_id", "id", "evolution_decision_id") or ji_id
                    s_mr_dec_id_win = _sanitize_identifier(mr_dec_id_win)
                    if "created_at" in sub_obj and sub_obj.get("created_at") is not None:
                        mr_created_dt = _parse_rfc3339(sub_obj.get("created_at"))
                        raw_mr_dec = (
                            owner_decisions_by_id.get(mr_dec_id_win)
                            or bff_decisions_by_id.get(mr_dec_id_win)
                            or decisions_by_id.get(mr_dec_id_win)
                        )
                        mr_st = (
                            _decision_status(sub_obj)
                            if any(k in sub_obj and sub_obj.get(k) is not None for k in ("decision_state", "status", "state"))
                            else (_decision_status(raw_mr_dec) if isinstance(raw_mr_dec, Mapping) else "")
                        )
                        if mr_created_dt is not None and mr_st == "proposed":
                            for _, q_eval_dt in qual_eval_dts:
                                if mr_created_dt > q_eval_dt and mr_dec_id_win not in seen_newer_decisions:
                                    seen_newer_decisions.add(mr_dec_id_win)
                                    failures.append(
                                        f"window_drift:decision_newer_than_qualification_report:{s_mr_dec_id_win}"
                                    )
                                    break
                    if "review_chain" in sub_obj and sub_obj.get("review_chain") is not None:
                        mr_rc = sub_obj.get("review_chain")
                        if not isinstance(mr_rc, list):
                            failures.append(
                                f"malformed_decision:bff_journal_{sub_key}:{s_mr_dec_id_win}:review_chain_not_list"
                            )
                        else:
                            for r_idx, rstep in enumerate(mr_rc):
                                if not isinstance(rstep, Mapping):
                                    failures.append(
                                        f"malformed_decision:bff_journal_{sub_key}:{s_mr_dec_id_win}:review_step_{r_idx}_not_object"
                                    )
                                    continue
                                _check_nested_timestamps(
                                    rstep,
                                    label_prefix=f"bff_journal_item_{ji_id}_{sub_key}_review_chain_{r_idx}",
                                    page_label=page_label,
                                    page_snap_dt=j_snap_dt,
                                    reject_blank=True,
                                )
                    if "required_approvals" in sub_obj and sub_obj.get("required_approvals") is not None:
                        mr_ra = sub_obj.get("required_approvals")
                        if not isinstance(mr_ra, list):
                            failures.append(
                                f"malformed_decision:bff_journal_{sub_key}:{s_mr_dec_id_win}:required_approvals_not_list"
                            )
                        else:
                            for a_idx, astep in enumerate(mr_ra):
                                if not isinstance(astep, Mapping):
                                    failures.append(
                                        f"malformed_decision:bff_journal_{sub_key}:{s_mr_dec_id_win}:required_approval_{a_idx}_not_object"
                                    )
                                    continue
                                _check_nested_timestamps(
                                    astep,
                                    label_prefix=f"bff_journal_item_{ji_id}_{sub_key}_required_approvals_{a_idx}",
                                    page_label=page_label,
                                    page_snap_dt=j_snap_dt,
                                    reject_blank=True,
                                )
                    for rel_path, idx_suffix, nested_map in _iter_mutation_review_nested_mappings(
                        sub_obj, include_provenance=True
                    ):
                        if rel_path in ("review_step", "required_approval"):
                            continue
                        safe_rel = rel_path.replace(".", "_")
                        safe_idx = idx_suffix.replace("[", "_").replace("]", "")
                        _check_nested_timestamps(
                            nested_map,
                            label_prefix=f"bff_journal_item_{ji_id}_{sub_key}_{safe_rel}{safe_idx}",
                            page_label=page_label,
                            page_snap_dt=j_snap_dt,
                        )

    for src_label, raw_prog_list, prog_page_snaps in (
        ("owner", owner_programs_raw, owner_prog_page_snapshots),
        ("bff", bff_programs_raw, bff_prog_page_snapshots),
    ):
        for idx, prog in enumerate(raw_prog_list or []):
            pid = _program_id(prog) or "<missing>"
            page_label, page_snap_dt = prog_page_snaps[idx] if idx < len(prog_page_snaps) else ("", None)
            prog_created_dt = _parse_rfc3339(prog.get("created_at"))
            if prog_created_dt is None:
                failures.append(f"window_drift:{src_label}_program_invalid_created_at:{pid}")
            else:
                if page_snap_dt is not None and prog_created_dt > page_snap_dt:
                    failures.append(
                        f"window_drift:{src_label}_program_created_after_page_snapshot:{pid}:{page_label}"
                    )
                if latest_snapshot_dt is not None and prog_created_dt > latest_snapshot_dt:
                    failures.append(
                        f"window_drift:{src_label}_program_created_after_observation_window:{pid}"
                    )
            if "updated_at" in prog and prog.get("updated_at") not in (None, ""):
                prog_updated_dt = _parse_rfc3339(prog.get("updated_at"))
                if prog_updated_dt is None:
                    failures.append(f"window_drift:{src_label}_program_invalid_updated_at:{pid}")
                else:
                    if page_snap_dt is not None and prog_updated_dt > page_snap_dt:
                        failures.append(
                            f"window_drift:{src_label}_program_updated_after_page_snapshot:{pid}:{page_label}"
                        )
                    if latest_snapshot_dt is not None and prog_updated_dt > latest_snapshot_dt:
                        failures.append(
                            f"window_drift:{src_label}_program_updated_after_observation_window:{pid}"
                        )
            s_pid_win = _sanitize_identifier(pid)
            norm_origin_win = (
                prog.get("origin").strip().lower()
                if isinstance(prog.get("origin"), str)
                else ""
            )
            pq_eval_dts: List[datetime] = []
            qual_block = prog.get("qualification")
            if isinstance(qual_block, Mapping):
                for ev_key in ("evaluated_at", "evaluatedAt"):
                    if ev_key in qual_block:
                        raw_pq_eval = qual_block.get(ev_key)
                        pq_eval_dt = _parse_rfc3339(raw_pq_eval) if isinstance(raw_pq_eval, str) and raw_pq_eval.strip() else None
                        if pq_eval_dt is None:
                            failures.append(
                                f"window_drift:{src_label}_program_qualification_invalid_{ev_key}:{s_pid_win}"
                            )
                        else:
                            pq_eval_dts.append(pq_eval_dt)
                            if page_snap_dt is not None and pq_eval_dt > page_snap_dt:
                                failures.append(
                                    f"window_drift:{src_label}_program_qualification_evaluated_at_after_page_snapshot:{s_pid_win}:{page_label}"
                                )
                            if latest_snapshot_dt is not None and pq_eval_dt > latest_snapshot_dt:
                                failures.append(
                                    f"window_drift:{src_label}_program_qualification_evaluated_at_after_observation_window:{s_pid_win}"
                                )
                if len(pq_eval_dts) > 1 and pq_eval_dts[0] != pq_eval_dts[1]:
                    failures.append(
                        f"window_drift:{src_label}_program_qualification_conflicting_evaluated_at:{s_pid_win}"
                    )
                if pq_eval_dts:
                    p_src_ids, p_qual_ids, _, _ = _extract_program_link_sets(prog)
                    src_dec_lookup = owner_decisions_by_id if src_label == "owner" else bff_decisions_by_id
                    for ref_did in sorted(p_qual_ids | p_src_ids):
                        ref_dec = src_dec_lookup.get(ref_did) or decisions_by_id.get(ref_did)
                        if not isinstance(ref_dec, Mapping):
                            continue
                        dec_created_dt = _parse_rfc3339(ref_dec.get("created_at"))
                        if dec_created_dt is not None and any(dt < dec_created_dt for dt in pq_eval_dts):
                            failures.append(
                                f"window_drift:{src_label}_program_qualification_evaluated_at_before_decision_created:{s_pid_win}"
                            )
                            break
            if prog_created_dt is not None and norm_origin_win == "auto_qualified":
                p_src_ids, p_qual_ids, _, _ = _extract_program_link_sets(prog)
                src_dec_lookup = owner_decisions_by_id if src_label == "owner" else bff_decisions_by_id
                for ref_did in sorted(p_qual_ids | p_src_ids):
                    ref_dec = src_dec_lookup.get(ref_did) or decisions_by_id.get(ref_did)
                    if not isinstance(ref_dec, Mapping):
                        continue
                    dec_created_dt = _parse_rfc3339(ref_dec.get("created_at"))
                    if dec_created_dt is not None and prog_created_dt < dec_created_dt:
                        failures.append(
                            f"window_drift:{src_label}_program_created_at_before_decision_created:{s_pid_win}"
                        )
                        break
                if pq_eval_dts and any(prog_created_dt < dt for dt in pq_eval_dts):
                    failures.append(
                        f"window_drift:{src_label}_program_created_at_before_qualification_evaluated_at:{s_pid_win}"
                    )

    for src_label, q_rep, q_row_snaps in (
        ("owner_qualification", owner_qual, owner_qual_row_snapshots),
        ("bff_qualification", bff_qual, bff_qual_row_snapshots),
    ):
        if isinstance(q_rep, Mapping) and isinstance(q_rep.get("items"), list):
            q_policy_version = str(q_rep.get("policy_version") or "").strip() or None
            for q_idx, q_row in enumerate(q_rep["items"]):
                if not isinstance(q_row, Mapping):
                    continue
                q_row_id = _sanitize_identifier(str(q_row.get("decision_id") or f"idx_{q_idx}").strip())
                row_page_label, row_page_snap_dt = (
                    q_row_snaps[q_idx] if q_idx < len(q_row_snaps) else (src_label, None)
                )
                q_crit = q_row.get("criteria")
                if isinstance(q_crit, list):
                    for c_idx, c_item in enumerate(q_crit):
                        if not isinstance(c_item, Mapping):
                            continue
                        _check_nested_timestamps(
                            c_item,
                            label_prefix=f"{src_label}_{q_row_id}_criteria_{c_idx}",
                            page_label=row_page_label,
                            page_snap_dt=row_page_snap_dt,
                        )
                        for sub_k in ("observed", "threshold"):
                            sub_obj = c_item.get(sub_k)
                            if isinstance(sub_obj, Mapping):
                                _check_nested_timestamps(
                                    sub_obj,
                                    label_prefix=f"{src_label}_{q_row_id}_criteria_{c_idx}_{sub_k}",
                                    page_label=row_page_label,
                                    page_snap_dt=row_page_snap_dt,
                                )

    for src_label, raw_prog_list, prog_page_snaps in (
        ("owner", owner_programs_raw, owner_prog_page_snapshots),
        ("bff", bff_programs_raw, bff_prog_page_snapshots),
    ):
        for idx, prog in enumerate(raw_prog_list or []):
            pid = _sanitize_identifier(_program_id(prog) or "<missing>")
            page_label, page_snap_dt = prog_page_snaps[idx] if idx < len(prog_page_snaps) else ("", None)
            qual_block = prog.get("qualification")
            if isinstance(qual_block, Mapping) and isinstance(qual_block.get("criteria"), list):
                for c_idx, c_item in enumerate(qual_block["criteria"]):
                    if not isinstance(c_item, Mapping):
                        continue
                    _check_nested_timestamps(
                        c_item,
                        label_prefix=f"{src_label}_program_{pid}_qualification_criteria_{c_idx}",
                        page_label=page_label,
                        page_snap_dt=page_snap_dt,
                    )
                    for sub_k in ("observed", "threshold"):
                        sub_obj = c_item.get(sub_k)
                        if isinstance(sub_obj, Mapping):
                            _check_nested_timestamps(
                                sub_obj,
                                label_prefix=f"{src_label}_program_{pid}_qualification_criteria_{c_idx}_{sub_k}",
                                page_label=page_label,
                                page_snap_dt=page_snap_dt,
                            )
            for rl_key in ("run_links", "runLinks"):
                raw_rl = prog.get(rl_key)
                if isinstance(raw_rl, list):
                    for rl_idx, rl in enumerate(raw_rl):
                        if isinstance(rl, Mapping):
                            _check_nested_timestamps(
                                rl,
                                label_prefix=f"{src_label}_program_{pid}_{rl_key}_{rl_idx}",
                                page_label=page_label,
                                page_snap_dt=page_snap_dt,
                                reject_blank=True,
                            )
            for blk_key in ("review", "approval", "rejection"):
                blk = prog.get(blk_key)
                if isinstance(blk, Mapping):
                    _check_nested_timestamps(
                        blk,
                        label_prefix=f"{src_label}_program_{pid}_{blk_key}",
                        page_label=page_label,
                        page_snap_dt=page_snap_dt,
                        reject_blank=True,
                    )
                    decs_list = blk.get("decisions")
                    if isinstance(decs_list, list):
                        for d_idx, d_item in enumerate(decs_list):
                            if isinstance(d_item, Mapping):
                                _check_nested_timestamps(
                                    d_item,
                                    label_prefix=f"{src_label}_program_{pid}_{blk_key}_decisions_{d_idx}",
                                    page_label=page_label,
                                    page_snap_dt=page_snap_dt,
                                    reject_blank=True,
                                )
            for rcpt_key in ("action_receipts", "actionReceipts"):
                raw_rcpts = prog.get(rcpt_key)
                if isinstance(raw_rcpts, list):
                    for r_idx, rcpt in enumerate(raw_rcpts):
                        if not isinstance(rcpt, Mapping):
                            continue
                        _check_nested_timestamps(
                            rcpt,
                            label_prefix=f"{src_label}_program_{pid}_{rcpt_key}_{r_idx}",
                            page_label=page_label,
                            page_snap_dt=page_snap_dt,
                            reject_blank=True,
                        )
                        det = rcpt.get("details")
                        if isinstance(det, Mapping):
                            _check_nested_timestamps(
                                det,
                                label_prefix=f"{src_label}_program_{pid}_{rcpt_key}_{r_idx}_details",
                                page_label=page_label,
                                page_snap_dt=page_snap_dt,
                                reject_blank=True,
                            )
                            for dk in ("decisions", "rejected_decisions", "rejectedDecisions"):
                                d_list = det.get(dk)
                                if isinstance(d_list, list):
                                    for d_idx, d_item in enumerate(d_list):
                                        if isinstance(d_item, Mapping):
                                            _check_nested_timestamps(
                                                d_item,
                                                label_prefix=f"{src_label}_program_{pid}_{rcpt_key}_{r_idx}_details_{dk}_{d_idx}",
                                                page_label=page_label,
                                                page_snap_dt=page_snap_dt,
                                                reject_blank=True,
                                            )

    for page_label, summary_map, summary_snap_dt in journal_summaries:
        _check_nested_timestamps(
            summary_map,
            label_prefix=f"{page_label}_summary",
            page_label=page_label,
            page_snap_dt=summary_snap_dt,
        )

    for inc_idx, (inc_id, inc) in enumerate(incidents_raw_records):
        inc_page_label, inc_snap_dt = (
            incidents_record_snapshots[inc_idx]
            if inc_idx < len(incidents_record_snapshots)
            else (f"incidents:{_sanitize_identifier(inc_id)}", None)
        )
        _check_nested_timestamps(
            inc,
            label_prefix=f"incident_{_sanitize_identifier(inc_id)}",
            page_label=inc_page_label,
            page_snap_dt=inc_snap_dt,
        )

    for per_idx, (per_id, per) in enumerate(personas_raw_records):
        per_page_label, per_snap_dt = (
            personas_record_snapshots[per_idx]
            if per_idx < len(personas_record_snapshots)
            else (f"personas:{_sanitize_identifier(per_id)}", None)
        )
        _check_nested_timestamps(
            per,
            label_prefix=f"persona_{_sanitize_identifier(per_id)}",
            page_label=per_page_label,
            page_snap_dt=per_snap_dt,
        )

    if len(failures) > pre_link_window_failures:
        linkage_window_unverifiable = True

    for src_label, pm_rows, pm_page_snaps in (
        ("postmortem_drafts", bff_pm_raw_rows, bff_pm_page_snapshots),
        ("owner_postmortem_drafts", owner_pm_raw_rows, owner_pm_page_snapshots),
    ):
        for idx, row in enumerate(pm_rows):
            pm_id = _postmortem_id(row) or "<missing>"
            page_label, page_snap_dt = pm_page_snaps[idx] if idx < len(pm_page_snaps) else ("", None)
            for ts_field in ("created_at", "updated_at"):
                if ts_field in row and row.get(ts_field) is not None:
                    pm_dt = _parse_rfc3339(row.get(ts_field))
                    if pm_dt is None:
                        failures.append(f"window_drift:{src_label}_postmortem_invalid_{ts_field}:{pm_id}")
                    else:
                        if page_snap_dt is not None and pm_dt > page_snap_dt:
                            failures.append(
                                f"window_drift:{src_label}_postmortem_{ts_field}_after_page_snapshot:{pm_id}:{page_label}"
                            )
                        if latest_snapshot_dt is not None and pm_dt > latest_snapshot_dt:
                            failures.append(
                                f"window_drift:{src_label}_postmortem_{ts_field}_after_observation_window:{pm_id}"
                            )

    # --- 7. Independent Journal auto_proposal_counts recount ---
    recounted_journal: Dict[str, int] = {part: 0 for part in AUTO_PROPOSAL_PARTS}
    unresolved_incident_refs: List[str] = []
    proposed_decisions: List[Dict[str, Any]] = []

    for dec_id, dec in sorted(decisions_by_id.items()):
        if _decision_status(dec) != "proposed":
            continue
        proposed_decisions.append(dec)
        subj_class, unresolved_ref = _decision_subject_class(
            dec, personas_by_id=personas_by_id, incidents_by_id=incidents_by_id
        )
        if unresolved_ref is not None:
            unresolved_incident_refs.append(unresolved_ref)
        if subj_class == "infrastructure":
            recounted_journal["infrastructure"] += 1
            continue
        ev_class = _decision_evidence_class(dec)
        if ev_class == "threshold_signal":
            recounted_journal["threshold"] += 1
        elif ev_class == "incident_followup":
            recounted_journal["incident_followup"] += 1
        elif ev_class == "incident_severity":
            recounted_journal["incident_severity"] += 1
        else:
            recounted_journal["other"] += 1

    recounted_journal["total"] = sum(recounted_journal[part] for part in AUTO_PROPOSAL_PARTS)
    recounted_journal["postmortem_draft"] = int(effective_pm_draft_count) if effective_pm_draft_count is not None else -1

    if unresolved_incident_refs:
        sanitized_inc = [_sanitize_identifier(r) for r in sorted(set(unresolved_incident_refs))[:5]]
        failures.append(f"unresolved_incident_classification:{','.join(sanitized_inc)}")

    needed_persona_ids = _needs_persona_classification(proposed_decisions)
    if needed_persona_ids and ("personas" not in snapshot or personas_source_invalid):
        sanitized_per = [_sanitize_identifier(p) for p in sorted(needed_persona_ids)[:5]]
        failures.append(f"unresolved_persona_classification:{','.join(sanitized_per)}")

    if raw_bff_auto_counts is not None:
        for key in (*AUTO_PROPOSAL_PARTS, "total", "postmortem_draft"):
            val = raw_bff_auto_counts.get(key)
            if not _is_int(val) or val < 0:
                failures.append(f"journal_recount_invalid_field:{key}")
            elif effective_pm_draft_count is not None and val != recounted_journal[key]:
                failures.append(
                    f"journal_recount_mismatch:{key}:bff={val}!=recounted={recounted_journal[key]}"
                )
        bff_parts_sum = sum(
            raw_bff_auto_counts[k]
            for k in AUTO_PROPOSAL_PARTS
            if _is_int(raw_bff_auto_counts.get(k))
        )
        if _is_int(raw_bff_auto_counts.get("total")) and bff_parts_sum != raw_bff_auto_counts["total"]:
            failures.append(
                f"journal_bff_parts_sum_mismatch:{bff_parts_sum}!={raw_bff_auto_counts['total']}"
            )

    # --- 8. Independent Qualification Report recount & decision-window alignment ---
    qual_rows_by_id: Dict[str, Dict[str, Any]] = {}
    recounted_qual_rows: List[Dict[str, Any]] = []
    recounted_counts_by_fail: Dict[str, int] = {}
    unqualified_decision_ids: Set[str] = set()
    qual_metric_followup_ids: Set[str] = set()
    qual_metric_severity_ids: Set[str] = set()
    drafted_program_refs: List[Tuple[str, str, bool]] = []
    qualified_row_state: Dict[str, Tuple[Optional[str], bool]] = {}
    excluded_infra_decision_ids: Set[str] = set()
    has_unverifiable_qual_row = False

    for idx, row in enumerate(qual_rows):
        dec_id = str(row.get("decision_id") or "").strip()
        if not dec_id:
            failures.append(f"malformed_qualification_row:{idx}:missing_decision_id")
            has_unverifiable_qual_row = True
            continue
        if dec_id in qual_rows_by_id:
            failures.append(f"duplicate_qualification_row:{dec_id}")
            has_unverifiable_qual_row = True
            continue
        qual_rows_by_id[dec_id] = row

        criteria_list = row.get("criteria")
        if (
            not isinstance(criteria_list, list)
            or not all(isinstance(c, Mapping) for c in criteria_list)
            or [c.get("criterion") for c in criteria_list] != list(CRITERIA)
        ):
            failures.append(f"malformed_qualification_row:{dec_id}:invalid_criteria_list")
            has_unverifiable_qual_row = True
            continue
        results = [c.get("result") for c in criteria_list]
        if any(not isinstance(res, str) or res not in ALLOWED_CRITERION_RESULTS for res in results):
            failures.append(f"malformed_qualification_row:{dec_id}:invalid_criterion_result")
            has_unverifiable_qual_row = True
            continue

        row_qualified = all(c["result"] == "passed" for c in criteria_list)
        row_first_failing = next(
            (c["criterion"] for c in criteria_list if c["result"] == "failed"),
            None,
        )
        if not row_qualified and row_first_failing is None:
            failures.append(
                f"malformed_qualification_row:{dec_id}:unqualified_without_failed_criterion"
            )
            has_unverifiable_qual_row = True
        if row.get("qualified") is not row_qualified:
            failures.append(
                f"qualification_row_mismatch:{dec_id}:qualified={_safe_format_scalar(row.get('qualified'))}!=recounted={row_qualified}"
            )
            has_unverifiable_qual_row = True
        if row.get("first_failing_criterion") != row_first_failing:
            raw_ff = row.get("first_failing_criterion")
            safe_ff = raw_ff if (raw_ff is None or (isinstance(raw_ff, str) and raw_ff in CRITERIA)) else _safe_format_scalar(raw_ff)
            failures.append(
                f"qualification_row_mismatch:{dec_id}:first_failing={safe_ff}!=recounted={row_first_failing}"
            )
            has_unverifiable_qual_row = True

        if row_first_failing is not None:
            recounted_counts_by_fail[row_first_failing] = (
                recounted_counts_by_fail.get(row_first_failing, 0) + 1
            )
        s_dec_id = _sanitize_identifier(dec_id)
        row_pids: List[str] = []
        row_pid_err = False
        for pk in ("program_id", "programId"):
            if pk in row and row[pk] is not None:
                pval = row[pk]
                if not isinstance(pval, str):
                    if row_qualified:
                        failures.append(f"malformed_qualification_row:{s_dec_id}:invalid_{pk}")
                    has_unverifiable_qual_row = True
                    row_pid_err = True
                elif pval.strip():
                    row_pids.append(pval.strip())
        if len(set(row_pids)) > 1:
            if row_qualified:
                failures.append(f"malformed_qualification_row:{s_dec_id}:conflicting_program_id")
            has_unverifiable_qual_row = True
            row_pid_err = True
        pid = row_pids[0] if (row_pids and not row_pid_err) else ""

        draft_error_vals: List[str] = []
        draft_error_invalid = False
        for dk in ("draft_error", "draftError"):
            if dk in row and row[dk] is not None:
                raw_de = row[dk]
                if not isinstance(raw_de, str) or not raw_de.strip():
                    failures.append(f"malformed_qualification_row:{s_dec_id}:invalid_{dk}")
                    has_unverifiable_qual_row = True
                    draft_error_invalid = True
                else:
                    draft_error_vals.append(raw_de.strip())
        if len(set(draft_error_vals)) > 1:
            failures.append(f"malformed_qualification_row:{s_dec_id}:conflicting_draft_error")
            has_unverifiable_qual_row = True
            draft_error_invalid = True
        has_valid_draft_error = bool(draft_error_vals) and not draft_error_invalid

        if not row_qualified:
            unqualified_decision_ids.add(dec_id)
            if row.get("drafted") is True:
                failures.append(f"forbidden_qualification_draft:unqualified_row_drafted:{dec_id}")
                has_unverifiable_qual_row = True
            if row.get("program_id") not in (None, "") or row.get("programId") not in (None, ""):
                failures.append(f"forbidden_program_link:unqualified_row_program_id:{dec_id}")
                if not pid:
                    has_unverifiable_qual_row = True
            if draft_error_vals:
                failures.append(f"malformed_qualification_row:{s_dec_id}:unqualified_with_draft_error")
                has_unverifiable_qual_row = True
        else:
            qualified_row_state[dec_id] = (pid or None, has_valid_draft_error or draft_error_invalid)
            if has_valid_draft_error:
                if row.get("drafted") is True:
                    failures.append(f"qualification_row_mismatch:{s_dec_id}:draft_error_with_drafted_true")
                    has_unverifiable_qual_row = True
                if pid:
                    failures.append(f"qualification_row_mismatch:{s_dec_id}:draft_error_with_program_id")
                    has_unverifiable_qual_row = True
                    drafted_program_refs.append((dec_id, pid, row.get("drafted") is True))
            elif not draft_error_invalid:
                if row.get("drafted") is True and not pid:
                    failures.append(f"malformed_qualification_row:{dec_id}:drafted_without_program_id")
                    has_unverifiable_qual_row = True
                elif not pid:
                    failures.append(f"qualification_row_mismatch:{s_dec_id}:qualified_without_program_id")
                    has_unverifiable_qual_row = True
                else:
                    drafted_program_refs.append((dec_id, pid, row.get("drafted") is True))

        row_metrics = {
            str(row.get(mk)).strip().lower()
            for mk in METRIC_FIELD_ALIASES
            if isinstance(row.get(mk), str) and str(row.get(mk)).strip()
        }
        rts_metrics, _, _ = _extract_real_threshold_signal_metrics(
            criteria_list, prefix=f"qualification_row:{dec_id}"
        )
        row_metrics |= set(rts_metrics)
        if "incident_followup_required" in row_metrics:
            qual_metric_followup_ids.add(dec_id)
        if "severity1_incident_count" in row_metrics:
            qual_metric_severity_ids.add(dec_id)

        recounted_qual_rows.append(
            {
                "decision_id": dec_id,
                "qualified": row_qualified,
                "first_failing_criterion": row_first_failing,
                "drafted": row.get("drafted") is True,
                "program_id": row.get("program_id"),
            }
        )

    recounted_evaluated = len(qual_rows_by_id)
    recounted_qualified = sum(1 for r in recounted_qual_rows if r["qualified"])
    recounted_drafted = sum(1 for r in recounted_qual_rows if r["drafted"])

    if qual_report is not None:
        for field, expected_val in (
            ("evaluated", recounted_evaluated),
            ("qualified", recounted_qualified),
            ("drafted", recounted_drafted),
            ("total", recounted_evaluated),
        ):
            reported_val = qual_report.get(field)
            if not _is_int(reported_val) or reported_val != expected_val:
                failures.append(
                    f"qualification_summary_mismatch:{field}:reported={_safe_format_scalar(reported_val)}!=recounted={expected_val}"
                )
                has_unverifiable_qual_row = True
        reported_counts = qual_report.get("counts_by_first_failing_criterion")
        if (
            not isinstance(reported_counts, Mapping)
            or any(not isinstance(k, str) or k not in CRITERIA for k in reported_counts.keys())
            or any(not _is_int(v) or v < 0 for v in reported_counts.values())
            or not _strict_json_equal(dict(reported_counts), recounted_counts_by_fail)
        ):
            failures.append(
                f"qualification_summary_mismatch:counts_by_first_failing_criterion:"
                f"reported={_safe_format_criteria_counts(reported_counts)}!=recounted={recounted_counts_by_fail}"
            )
            has_unverifiable_qual_row = True
        recounted_unqualified = recounted_evaluated - recounted_qualified
        if sum(recounted_counts_by_fail.values()) != recounted_unqualified:
            failures.append(
                f"qualification_summary_mismatch:unaccounted_unqualified_rows:"
                f"{sum(recounted_counts_by_fail.values())}!={recounted_unqualified}"
            )
            has_unverifiable_qual_row = True

        # Cross-check proposed decisions against qualification evaluation window
        if not proposed_decisions:
            failures.append("empty_sample:proposed_decisions_empty")
            has_unverifiable_qual_row = True
        excluded_infra_recount = 0
        for dec in proposed_decisions:
            dec_id = _record_id(dec, "decision_id", "id", "evolution_decision_id")
            if _is_qualifier_infrastructure_decision(dec):
                excluded_infra_recount += 1
                if dec_id:
                    excluded_infra_decision_ids.add(dec_id)
                if dec_id in qual_rows_by_id:
                    failures.append(f"qualification_infra_leak:{dec_id}")
                    has_unverifiable_qual_row = True
            elif dec_id not in qual_rows_by_id:
                failures.append(f"window_drift:proposed_decision_missing_from_qualification_report:{dec_id}")
                has_unverifiable_qual_row = True

        for dec_id in qual_rows_by_id:
            if decisions_by_id and dec_id not in decisions_by_id:
                failures.append(f"window_drift:qualification_row_missing_from_decisions:{dec_id}")
                has_unverifiable_qual_row = True
            elif decisions_by_id and _decision_status(decisions_by_id[dec_id]) != "proposed":
                dec_st = _decision_status(decisions_by_id[dec_id])
                safe_dec_st = _sanitize_status_token(dec_st, allowed_values=ALLOWED_DECISION_STATES)
                failures.append(
                    f"window_drift:qualification_row_decision_not_proposed:{dec_id}:{safe_dec_st}"
                )
                has_unverifiable_qual_row = True

        rep_excl = qual_report.get("excluded_infrastructure")
        if not _is_int(rep_excl) or rep_excl != excluded_infra_recount:
            failures.append(
                f"qualification_summary_mismatch:excluded_infrastructure:"
                f"reported={_safe_format_scalar(rep_excl)}!=recounted={excluded_infra_recount}"
            )
            has_unverifiable_qual_row = True

        if owner_qual is not None and bff_qual is not None:
            for field, expected_val in (
                ("evaluated", recounted_evaluated),
                ("qualified", recounted_qualified),
                ("drafted", recounted_drafted),
                ("total", recounted_evaluated),
                ("excluded_infrastructure", excluded_infra_recount),
            ):
                b_val = bff_qual.get(field)
                if not _is_int(b_val) or b_val != expected_val:
                    failures.append(
                        f"qualification_summary_mismatch:bff_qualification:{field}:reported={_safe_format_scalar(b_val)}!=recounted={expected_val}"
                    )
                    has_unverifiable_qual_row = True
            b_counts = bff_qual.get("counts_by_first_failing_criterion")
            if (
                not isinstance(b_counts, Mapping)
                or any(not isinstance(k, str) or k not in CRITERIA for k in b_counts.keys())
                or any(not _is_int(v) or v < 0 for v in b_counts.values())
                or not _strict_json_equal(dict(b_counts), recounted_counts_by_fail)
            ):
                failures.append(
                    f"qualification_summary_mismatch:bff_qualification:counts_by_first_failing_criterion:"
                    f"reported={_safe_format_criteria_counts(b_counts)}!=recounted={recounted_counts_by_fail}"
                )
                has_unverifiable_qual_row = True

    # --- 9. Zero forbidden program linkages ---
    incident_followup_ids: Set[str] = set(qual_metric_followup_ids)
    incident_severity_ids: Set[str] = set(qual_metric_severity_ids)

    all_qual_rows: List[Mapping[str, Any]] = []
    for src_label, q_rep, src_dec_map in (
        ("owner_qualification", owner_qual, owner_decisions_by_id),
        ("bff_qualification", bff_qual, bff_decisions_by_id),
    ):
        if isinstance(q_rep, Mapping) and isinstance(q_rep.get("items"), list):
            q_policy_version = str(q_rep.get("policy_version") or "").strip() or None
            for q_idx, q_row in enumerate(q_rep["items"]):
                if isinstance(q_row, Mapping):
                    all_qual_rows.append(q_row)
                    q_did = str(q_row.get("decision_id") or "").strip()
                    row_label_id = q_did or f"idx_{q_idx}"
                    s_row_label_id = _sanitize_identifier(row_label_id)
                    q_rts_metrics, q_rts_errs, q_rts_passed = _extract_real_threshold_signal_metrics(
                        q_row.get("criteria"), prefix=f"{src_label}:{s_row_label_id}"
                    )
                    if q_rts_errs:
                        failures.extend(q_rts_errs)
                        has_unverifiable_qual_row = True
                    if q_did:
                        q_metrics = {
                            str(q_row.get(mk)).strip().lower()
                            for mk in METRIC_FIELD_ALIASES
                            if isinstance(q_row.get(mk), str) and str(q_row.get(mk)).strip()
                        }
                        all_row_metrics = q_metrics | set(q_rts_metrics)
                        if "incident_followup_required" in all_row_metrics:
                            incident_followup_ids.add(q_did)
                        if "severity1_incident_count" in all_row_metrics:
                            incident_severity_ids.add(q_did)
                        if q_rts_metrics and set(q_rts_metrics) != q_metrics:
                            failures.append(
                                f"qualification_row_mismatch:{src_label}:{s_row_label_id}:real_threshold_signal_metric_mismatch"
                            )
                            has_unverifiable_qual_row = True
                        if q_rts_passed and not q_metrics:
                            failures.append(
                                f"qualification_row_mismatch:{src_label}:{s_row_label_id}:real_threshold_signal_passed_without_metric"
                            )
                            has_unverifiable_qual_row = True
                        dec_obj = src_dec_map.get(q_did) or decisions_by_id.get(q_did)
                        if dec_obj is not None:
                            dec_metrics = _decision_snapshot_metrics(dec_obj)
                            if q_rts_metrics and any(m not in dec_metrics for m in q_rts_metrics):
                                failures.append(
                                    f"qualification_row_mismatch:{src_label}:{s_row_label_id}:real_threshold_signal_metric_not_in_decision"
                                )
                                has_unverifiable_qual_row = True
                            if q_metrics and any(m not in dec_metrics for m in q_metrics):
                                failures.append(
                                    f"qualification_row_mismatch:{src_label}:{s_row_label_id}:metric_not_in_decision"
                                )
                                has_unverifiable_qual_row = True
                            if q_rts_passed and not dec_metrics:
                                failures.append(
                                    f"qualification_row_mismatch:{src_label}:{s_row_label_id}:real_threshold_signal_passed_without_decision_metric"
                                )
                                has_unverifiable_qual_row = True
                            rts_snap_errs = _check_rts_against_decision_snapshots(
                                q_row.get("criteria"),
                                dec_obj,
                                mismatch_prefix=f"qualification_row_mismatch:{src_label}:{s_row_label_id}",
                                expected_metrics=all_row_metrics or None,
                                policy_version=q_policy_version,
                            )
                            if rts_snap_errs:
                                failures.extend(rts_snap_errs)
                                has_unverifiable_qual_row = True
                        elif q_rts_passed and all_row_metrics:
                            q_allowlist = _policy_metric_allowlist(q_policy_version)
                            if q_allowlist is not None and not all_row_metrics.issubset(q_allowlist):
                                failures.append(
                                    f"qualification_row_mismatch:{src_label}:{s_row_label_id}:metric_not_in_policy_allowlist"
                                )
                                has_unverifiable_qual_row = True
                        if q_rts_passed and (all_row_metrics & DENIED_INCIDENT_METRICS):
                            failures.append(
                                f"qualification_row_mismatch:{src_label}:{s_row_label_id}:denied_metric_passed_threshold_signal"
                            )
                            has_unverifiable_qual_row = True

                        qt_vals: List[str] = []
                        qt_err = False
                        for tk in ("target_id", "targetId"):
                            if tk in q_row:
                                raw_qt = q_row.get(tk)
                                if not isinstance(raw_qt, str) or not raw_qt.strip():
                                    failures.append(
                                        f"malformed_qualification_row:{src_label}:{s_row_label_id}:invalid_{tk}"
                                    )
                                    has_unverifiable_qual_row = True
                                    qt_err = True
                                else:
                                    qt_vals.append(raw_qt.strip())
                        if len(set(qt_vals)) > 1:
                            failures.append(
                                f"malformed_qualification_row:{src_label}:{s_row_label_id}:conflicting_target_id"
                            )
                            has_unverifiable_qual_row = True
                            qt_err = True
                        elif not qt_err and qt_vals and dec_obj is not None:
                            dec_tid, dec_t_errs = _extract_decision_target_id(dec_obj)
                            if dec_t_errs or not dec_tid or qt_vals[0] != dec_tid:
                                failures.append(
                                    f"qualification_row_mismatch:{src_label}:{s_row_label_id}:target_id_mismatch"
                                )
                                has_unverifiable_qual_row = True

                        qa_vals: List[str] = []
                        qa_err = False
                        for ak in ("action_type", "actionType"):
                            if ak in q_row:
                                raw_qa = q_row.get(ak)
                                if not isinstance(raw_qa, str) or not raw_qa.strip():
                                    failures.append(
                                        f"malformed_qualification_row:{src_label}:{s_row_label_id}:invalid_{ak}"
                                    )
                                    has_unverifiable_qual_row = True
                                    qa_err = True
                                else:
                                    qa_vals.append(raw_qa.strip().lower())
                        if len(set(qa_vals)) > 1:
                            failures.append(
                                f"malformed_qualification_row:{src_label}:{s_row_label_id}:conflicting_action_type"
                            )
                            has_unverifiable_qual_row = True
                            qa_err = True
                        elif not qa_err and qa_vals and dec_obj is not None:
                            dec_act, dec_a_errs = _extract_decision_action_type(dec_obj)
                            if dec_a_errs or not dec_act or qa_vals[0] != dec_act:
                                failures.append(
                                    f"qualification_row_mismatch:{src_label}:{s_row_label_id}:action_type_mismatch"
                                )
                                has_unverifiable_qual_row = True

                        q_criteria = q_row.get("criteria")
                        if isinstance(q_criteria, list) and any(
                            isinstance(c, Mapping) and c.get("result") != "passed"
                            for c in q_criteria
                        ):
                            unqualified_decision_ids.add(q_did)

    all_raw_decisions: List[Dict[str, Any]] = [
        *(owner_decisions_raw or []),
        *(bff_decisions_raw or []),
    ]
    for dec in all_raw_decisions:
        dec_id = _record_id(dec, "decision_id", "id", "evolution_decision_id")
        if not dec_id:
            continue
        metrics = _decision_metrics(dec)
        if "incident_followup_required" in metrics:
            incident_followup_ids.add(dec_id)
        if "severity1_incident_count" in metrics:
            incident_severity_ids.add(dec_id)

    unqualified_seen: Set[Tuple[str, str, str]] = set()
    followup_seen: Set[Tuple[str, str, str]] = set()
    severity_seen: Set[Tuple[str, str, str]] = set()
    untraceable_seen: Set[Tuple[str, str, str]] = set()
    unqualified_links: List[Dict[str, str]] = []
    followup_links: List[Dict[str, str]] = []
    severity_links: List[Dict[str, str]] = []
    untraceable_links: List[Dict[str, str]] = []
    has_malformed_program_link = False
    has_untraceable_auto_program = False
    has_program_link_contradiction = False
    has_nonforbidden_metric_mismatch = False
    has_journal_decision_contradiction = False
    journal_rev_links: List[Tuple[str, str, str]] = []

    def _validate_decision_rev_links(
        obj: Mapping[str, Any],
        *,
        src_label: str,
        dec_id: str,
    ) -> List[str]:
        s_dec_id = _sanitize_identifier(dec_id)
        raw_meta = obj.get("metadata")
        if "metadata" in obj and raw_meta is not None and not isinstance(raw_meta, Mapping):
            failures.append(f"malformed_decision:{src_label}:{s_dec_id}:metadata_not_object")
        rev_candidates: List[Tuple[str, Any]] = [
            ("program_id", obj.get("program_id")),
            ("programId", obj.get("programId")),
        ]
        if isinstance(raw_meta, Mapping):
            rev_candidates.append(("metadata.program_id", raw_meta.get("program_id")))
            rev_candidates.append(("metadata.programId", raw_meta.get("programId")))
        rev_pids: List[str] = []
        for ref_name, ref_val in rev_candidates:
            if ref_val is None:
                continue
            if not isinstance(ref_val, str):
                failures.append(
                    f"malformed_decision_link:{src_label}:{s_dec_id}:invalid_{ref_name}"
                )
            elif ref_val.strip():
                rev_pids.append(ref_val.strip())
        if len(set(rev_pids)) > 1:
            failures.append(f"malformed_decision_link:{src_label}:{s_dec_id}:conflicting_program_id")
        return rev_pids

    def _validate_decision_metrics_and_rev_links(
        dec: Mapping[str, Any],
        *,
        src_label: str,
        dec_id: str,
    ) -> List[str]:
        s_dec_id = _sanitize_identifier(dec_id)
        metric_prefix = (
            f"{src_label}_decision:{s_dec_id}"
            if src_label in ("owner", "bff")
            else f"{src_label}:{s_dec_id}"
        )
        raw_meta = dec.get("metadata")
        if "threshold_snapshots" not in dec:
            failures.append(f"malformed_decision:{src_label}:{s_dec_id}:missing_threshold_snapshots")
        elif dec["threshold_snapshots"] is None:
            failures.append(f"malformed_decision:{src_label}:{s_dec_id}:threshold_snapshots_null")
        else:
            snaps = dec["threshold_snapshots"]
            if not isinstance(snaps, list):
                failures.append(f"malformed_decision:{src_label}:{s_dec_id}:threshold_snapshots_not_list")
            else:
                for snap_idx, snap_item in enumerate(snaps):
                    if not isinstance(snap_item, Mapping):
                        failures.append(
                            f"malformed_decision:{src_label}:{s_dec_id}:threshold_snapshot_not_object"
                        )
                    else:
                        snap_metrics, snap_m_errs = _extract_explicit_metrics(
                            snap_item,
                            prefix=f"{metric_prefix}:threshold_snapshots[{snap_idx}]",
                        )
                        failures.extend(snap_m_errs)
                        if not snap_metrics and not snap_m_errs:
                            failures.append(
                                f"malformed_metric:{metric_prefix}:threshold_snapshots[{snap_idx}]:missing_metric_name"
                            )
                        obs_sig = _extract_snap_scalar_alias(snap_item, ("observed_value", "observedValue"))
                        if obs_sig[0] == "CONFLICT":
                            failures.append(
                                f"malformed_decision:{src_label}:{s_dec_id}:threshold_snapshots[{snap_idx}]:conflicting_observed_value"
                            )
                        thr_sig = _extract_snap_scalar_alias(snap_item, ("threshold_value", "thresholdValue"))
                        if thr_sig[0] == "CONFLICT":
                            failures.append(
                                f"malformed_decision:{src_label}:{s_dec_id}:threshold_snapshots[{snap_idx}]:conflicting_threshold_value"
                            )
                        comp_sig = _extract_snap_comparator(snap_item)
                        if comp_sig[0] == "INVALID":
                            failures.append(
                                f"malformed_decision:{src_label}:{s_dec_id}:threshold_snapshots[{snap_idx}]:invalid_comparator"
                            )
        _, ra_trig_errs = (
            lambda _res: (_res[0], _res[2])
        )(_extract_risk_assessment_triggers(dec, prefix=metric_prefix))
        failures.extend(ra_trig_errs)
        _, top_m_errs = _extract_explicit_metrics(
            dec,
            prefix=metric_prefix,
        )
        failures.extend(top_m_errs)

        return _validate_decision_rev_links(dec, src_label=src_label, dec_id=dec_id)

    raw_decision_maps: List[Tuple[str, Dict[str, Dict[str, Any]]]] = []
    if owner_decisions_raw is not None:
        raw_decision_maps.append(("owner", owner_decisions_by_id))
    if bff_decisions_raw is not None:
        raw_decision_maps.append(("bff", bff_decisions_by_id))

    for _, j_idx, j_item, _ in journal_items_for_tenant_check:
        j_entry_type = str(
            _first_non_empty(j_item.get("entry_type"), j_item.get("entryType")) or ""
        ).strip().lower()
        embedded_decs = _journal_item_embedded_decisions(j_item)
        mutation_reviews = _journal_item_mutation_reviews(j_item)
        if not embedded_decs and not mutation_reviews and j_entry_type != "evolution_decision":
            continue
        if len(embedded_decs) == 2:
            (_, d_obj), (_, r_obj) = embedded_decs
            d_sig = (
                _record_id(d_obj, "decision_id", "id", "evolution_decision_id"),
                _decision_status(d_obj),
                tuple(sorted(_decision_metrics(d_obj))),
                _decision_threshold_snapshot_sig(d_obj),
                _decision_evidence_class(d_obj),
                _decision_program_ref(d_obj),
                _extract_decision_target_id(d_obj)[0],
                _extract_decision_action_type(d_obj)[0],
                _is_qualifier_infrastructure_decision(d_obj),
                str(_meta_dict(d_obj).get("runtime_binding_id") or d_obj.get("runtime_binding_id") or "").strip(),
                _incident_ref(d_obj),
                str(_meta_dict(d_obj).get("data_scope") or d_obj.get("data_scope") or "").strip().lower(),
                _normalize_timestamp_key(d_obj.get("created_at")),
            )
            r_sig = (
                _record_id(r_obj, "decision_id", "id", "evolution_decision_id"),
                _decision_status(r_obj),
                tuple(sorted(_decision_metrics(r_obj))),
                _decision_threshold_snapshot_sig(r_obj),
                _decision_evidence_class(r_obj),
                _decision_program_ref(r_obj),
                _extract_decision_target_id(r_obj)[0],
                _extract_decision_action_type(r_obj)[0],
                _is_qualifier_infrastructure_decision(r_obj),
                str(_meta_dict(r_obj).get("runtime_binding_id") or r_obj.get("runtime_binding_id") or "").strip(),
                _incident_ref(r_obj),
                str(_meta_dict(r_obj).get("data_scope") or r_obj.get("data_scope") or "").strip().lower(),
                _normalize_timestamp_key(r_obj.get("created_at")),
            )
            if not _strict_json_equal(d_sig, r_sig):
                s_ref = _sanitize_identifier(d_sig[0] or r_sig[0] or f"idx_{j_idx}")
                failures.append(f"journal_decision_mismatch:{s_ref}:decision_record_conflict")
                has_journal_decision_contradiction = True

        src_id_val = _first_non_empty(j_item.get("source_id"), j_item.get("sourceId"))
        src_id_str = src_id_val.strip() if isinstance(src_id_val, str) and src_id_val.strip() else ""
        if not src_id_str:
            failures.append(f"malformed_journal_item:idx_{j_idx}:missing_source_id")
            has_journal_decision_contradiction = True
        explicit_item_jids = [
            j_item.get(jk).strip()
            for jk in ("journal_id", "journalId", "id")
            if isinstance(j_item.get(jk), str) and j_item.get(jk).strip()
        ]
        embedded_dec_ids: List[str] = []
        for sub_key, j_dec in embedded_decs:
            j_dec_id = _record_id(j_dec, "decision_id", "id", "evolution_decision_id")
            if not j_dec_id:
                failures.append(f"malformed_decision:bff_journal_{sub_key}:missing_id")
                has_journal_decision_contradiction = True
                continue
            embedded_dec_ids.append(j_dec_id)
            s_j_dec_id = _sanitize_identifier(j_dec_id)
            if src_id_str and src_id_str != j_dec_id:
                failures.append(f"journal_decision_mismatch:{s_j_dec_id}:source_id_mismatch")
                has_journal_decision_contradiction = True
            _, _, j_st_errs = _resolve_decision_status(
                j_dec,
                prefix=f"bff_journal_{sub_key}:{s_j_dec_id}",
            )
            if j_st_errs:
                failures.extend(j_st_errs)
                has_journal_decision_contradiction = True
            pre_jm = len(failures)
            j_rev_pids = _validate_decision_metrics_and_rev_links(
                j_dec,
                src_label=f"bff_journal_{sub_key}",
                dec_id=j_dec_id,
            )
            if len(failures) > pre_jm:
                has_journal_decision_contradiction = True
            for j_pid in sorted(set(j_rev_pids)):
                journal_rev_links.append((j_dec_id, j_pid, "journal_decision"))

            j_metrics = _decision_metrics(j_dec)
            if "incident_followup_required" in j_metrics:
                incident_followup_ids.add(j_dec_id)
            if "severity1_incident_count" in j_metrics:
                incident_severity_ids.add(j_dec_id)

            j_tid, j_t_errs = _extract_decision_target_id(j_dec)
            j_act, j_a_errs = _extract_decision_action_type(j_dec)
            if j_t_errs or j_a_errs:
                for err in (*j_t_errs, *j_a_errs):
                    failures.append(f"malformed_decision:bff_journal_{sub_key}:{s_j_dec_id}:{err}")
                has_journal_decision_contradiction = True

            j_meta = _meta_dict(j_dec)
            j_rb_err = False
            for rb_owner, rb_raw in (
                ("metadata.runtime_binding_id", j_meta.get("runtime_binding_id") if "runtime_binding_id" in j_meta else None),
                ("runtime_binding_id", j_dec.get("runtime_binding_id") if "runtime_binding_id" in j_dec else None),
            ):
                if rb_raw is not None and not isinstance(rb_raw, str):
                    failures.append(
                        f"malformed_decision:bff_journal_{sub_key}:{s_j_dec_id}:invalid_{rb_owner}"
                    )
                    has_journal_decision_contradiction = True
                    j_rb_err = True
            j_binding = str(j_meta.get("runtime_binding_id") or j_dec.get("runtime_binding_id") or "").strip()
            j_scope = str(j_meta.get("data_scope") or j_dec.get("data_scope") or "").strip().lower()

            for raw_label, raw_map in raw_decision_maps:
                if j_dec_id not in raw_map:
                    failures.append(
                        f"window_drift:bff_journal_{sub_key}:decision_missing_from_{raw_label}_decisions:{s_j_dec_id}"
                    )
                    has_journal_decision_contradiction = True
                    continue
                raw_dec = raw_map[j_dec_id]
                if j_metrics != _decision_metrics(raw_dec):
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:metrics_differ"
                    )
                    has_journal_decision_contradiction = True
                if not _strict_json_equal(
                    _decision_threshold_snapshot_sig(j_dec),
                    _decision_threshold_snapshot_sig(raw_dec),
                ):
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:threshold_snapshots_differ"
                    )
                    has_journal_decision_contradiction = True
                if _decision_evidence_class(j_dec) != _decision_evidence_class(raw_dec):
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:evidence_class_differ"
                    )
                    has_journal_decision_contradiction = True
                if _decision_status(j_dec) != _decision_status(raw_dec):
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:status_differ"
                    )
                    has_journal_decision_contradiction = True
                if _decision_program_ref(j_dec) != _decision_program_ref(raw_dec):
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:program_ref_differ"
                    )
                    has_journal_decision_contradiction = True
                raw_tid, _ = _extract_decision_target_id(raw_dec)
                if not j_t_errs and j_tid != raw_tid:
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:target_id_differ"
                    )
                    has_journal_decision_contradiction = True
                raw_act, _ = _extract_decision_action_type(raw_dec)
                if not j_a_errs and j_act != raw_act:
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:action_type_differ"
                    )
                    has_journal_decision_contradiction = True
                if _is_qualifier_infrastructure_decision(j_dec) != _is_qualifier_infrastructure_decision(raw_dec):
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:infrastructure_exclusion_differ"
                    )
                    has_journal_decision_contradiction = True
                if not j_rb_err and ("metadata" in j_dec or "runtime_binding_id" in j_dec):
                    raw_meta = _meta_dict(raw_dec)
                    raw_binding = str(
                        raw_meta.get("runtime_binding_id") or raw_dec.get("runtime_binding_id") or ""
                    ).strip()
                    if j_binding != raw_binding:
                        failures.append(
                            f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:runtime_binding_id_differ"
                        )
                        has_journal_decision_contradiction = True
                if "linked_incident_id" in j_dec or "incident_ref" in j_dec or "metadata" in j_dec:
                    if _incident_ref(j_dec) != _incident_ref(raw_dec):
                        failures.append(
                            f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:incident_ref_differ"
                        )
                        has_journal_decision_contradiction = True
                raw_meta = _meta_dict(raw_dec)
                raw_scope = str(raw_meta.get("data_scope") or raw_dec.get("data_scope") or "").strip().lower()
                if (j_scope or raw_scope) and (
                    "data_scope" in j_dec or "data_scope" in j_meta or "metadata" in j_dec
                ) and j_scope != raw_scope:
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:data_scope_differ"
                    )
                    has_journal_decision_contradiction = True
                if _normalize_timestamp_key(j_dec.get("created_at")) != _normalize_timestamp_key(raw_dec.get("created_at")):
                    failures.append(
                        f"journal_decision_mismatch:{raw_label}:{sub_key}:{s_j_dec_id}:created_at_differ"
                    )
                    has_journal_decision_contradiction = True

        ref_dec_ids: List[str] = list(dict.fromkeys(embedded_dec_ids))
        if not ref_dec_ids and j_entry_type == "evolution_decision" and src_id_str:
            ref_dec_ids = [src_id_str]
            s_src_id = _sanitize_identifier(src_id_str)
            for raw_label, raw_map in raw_decision_maps:
                if src_id_str not in raw_map:
                    failures.append(
                        f"window_drift:bff_journal_item:decision_missing_from_{raw_label}_decisions:{s_src_id}"
                    )
                    has_journal_decision_contradiction = True

        if j_entry_type == "evolution_decision" and explicit_item_jids:
            check_dids = ref_dec_ids or ([src_id_str] if src_id_str else [])
            for did in check_dids:
                expected_jid = f"evolution_decision:{did}"
                if any(jid != expected_jid for jid in explicit_item_jids):
                    failures.append(
                        f"journal_decision_mismatch:{_sanitize_identifier(did)}:journal_id_mismatch"
                    )
                    has_journal_decision_contradiction = True

        s_ref = _sanitize_identifier(ref_dec_ids[0] if ref_dec_ids else (src_id_str or f"idx_{j_idx}"))

        mr_resolved: List[Tuple[str, str, str, Any]] = []
        for mr_key, mr_val in mutation_reviews:
            if not isinstance(mr_val, Mapping):
                failures.append(f"malformed_journal_item:{s_ref}:{mr_key}_not_object")
                has_journal_decision_contradiction = True
                continue
            mr_id_vals: List[str] = []
            mr_id_err = False
            for id_k in ("decision_id", "decisionId", "id", "evolution_decision_id"):
                if id_k in mr_val and mr_val.get(id_k) is not None:
                    raw_id = mr_val.get(id_k)
                    if not isinstance(raw_id, str) or not raw_id.strip():
                        failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_ref}:invalid_{id_k}")
                        has_journal_decision_contradiction = True
                        mr_id_err = True
                    else:
                        mr_id_vals.append(raw_id.strip())
            if len(set(mr_id_vals)) > 1:
                failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_ref}:conflicting_decision_id")
                has_journal_decision_contradiction = True
                mr_id_err = True
            elif not mr_id_vals and not mr_id_err:
                failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_ref}:missing_id")
                has_journal_decision_contradiction = True
                mr_id_err = True

            mr_dec_id = mr_id_vals[0] if (mr_id_vals and not mr_id_err) else ""
            s_mr_id = _sanitize_identifier(mr_dec_id or s_ref)

            if mr_dec_id:
                if j_entry_type == "evolution_decision" and explicit_item_jids:
                    expected_mr_jid = f"evolution_decision:{mr_dec_id}"
                    if any(jid != expected_mr_jid for jid in explicit_item_jids):
                        failures.append(f"journal_decision_mismatch:{s_mr_id}:journal_id_mismatch")
                        has_journal_decision_contradiction = True
                if src_id_str and mr_dec_id != src_id_str:
                    failures.append(f"journal_decision_mismatch:{s_mr_id}:{mr_key}_source_id_mismatch")
                    has_journal_decision_contradiction = True
                for sub_key, j_dec in embedded_decs:
                    j_dec_id = _record_id(j_dec, "decision_id", "id", "evolution_decision_id")
                    if j_dec_id and mr_dec_id != j_dec_id:
                        failures.append(
                            f"journal_decision_mismatch:{s_mr_id}:{mr_key}_{sub_key}_id_mismatch"
                        )
                        has_journal_decision_contradiction = True
                for raw_label, raw_map in raw_decision_maps:
                    if mr_dec_id not in raw_map:
                        failures.append(
                            f"window_drift:bff_journal_{mr_key}:decision_missing_from_{raw_label}_decisions:{s_mr_id}"
                        )
                        has_journal_decision_contradiction = True

            pre_mr = len(failures)
            mr_rev_pids = _validate_decision_rev_links(
                mr_val,
                src_label=f"bff_journal_{mr_key}",
                dec_id=mr_dec_id or s_ref,
            )
            if len(failures) > pre_mr:
                has_journal_decision_contradiction = True

            target_rev_dids = sorted({d for d in (*ref_dec_ids, mr_dec_id, src_id_str) if d})
            for target_did in target_rev_dids:
                for mr_pid in sorted(set(mr_rev_pids)):
                    journal_rev_links.append((target_did, mr_pid, "journal_mutation_review"))

            mr_prog_ref = _decision_program_ref(mr_val)
            mr_triggers, mr_trig_metrics, mr_trig_errs = _extract_risk_assessment_triggers(
                mr_val, prefix=f"bff_journal_{mr_key}:{s_mr_id}"
            )
            if mr_trig_errs:
                failures.extend(mr_trig_errs)
                has_journal_decision_contradiction = True
            mr_top_m, mr_top_m_errs = _extract_explicit_metrics(
                mr_val, prefix=f"bff_journal_{mr_key}:{s_mr_id}"
            )
            if mr_top_m_errs:
                failures.extend(mr_top_m_errs)
                has_journal_decision_contradiction = True
            mr_all_metrics = set(mr_trig_metrics) | {m for _, m in mr_top_m}
            for target_did in target_rev_dids:
                if "incident_followup_required" in mr_all_metrics:
                    incident_followup_ids.add(target_did)
                if "severity1_incident_count" in mr_all_metrics:
                    incident_severity_ids.add(target_did)
            mr_trig_sig = (
                _threshold_triggers_sig(mr_triggers, numeric_strings=False)
                if mr_triggers is not None
                else None
            )
            mr_resolved.append((mr_key, mr_dec_id, mr_prog_ref, mr_trig_sig))
            if mr_triggers is not None and not mr_trig_errs:
                for sub_key, j_dec in embedded_decs:
                    j_dec_id = _record_id(j_dec, "decision_id", "id", "evolution_decision_id")
                    if not mr_dec_id or mr_dec_id == j_dec_id:
                        exp_mode, exp_trigs = _expected_mutation_threshold_triggers(j_dec)
                        num_str = exp_mode == "derived"
                        if not _strict_json_equal(
                            _threshold_triggers_sig(mr_triggers, numeric_strings=num_str),
                            _threshold_triggers_sig(exp_trigs, numeric_strings=num_str),
                        ):
                            failures.append(
                                f"journal_decision_mismatch:item:{mr_key}_{sub_key}:{s_mr_id}:threshold_triggers_differ"
                            )
                            has_journal_decision_contradiction = True
                if mr_dec_id:
                    for raw_label, raw_map in raw_decision_maps:
                        if mr_dec_id in raw_map:
                            exp_mode, exp_trigs = _expected_mutation_threshold_triggers(raw_map[mr_dec_id])
                            num_str = exp_mode == "derived"
                            if not _strict_json_equal(
                                _threshold_triggers_sig(mr_triggers, numeric_strings=num_str),
                                _threshold_triggers_sig(exp_trigs, numeric_strings=num_str),
                            ):
                                failures.append(
                                    f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:threshold_triggers_differ"
                                )
                                has_journal_decision_contradiction = True
            if mr_top_m and not mr_top_m_errs and mr_dec_id:
                mr_top_metric_set = {m for _, m in mr_top_m}
                for raw_label, raw_map in raw_decision_maps:
                    if mr_dec_id in raw_map and not mr_top_metric_set.issubset(_decision_metrics(raw_map[mr_dec_id])):
                        failures.append(
                            f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:metrics_differ"
                        )
                        has_journal_decision_contradiction = True

            if "metadata" in mr_val or "runtime_binding_id" in mr_val:
                mr_meta = _meta_dict(mr_val)
                mr_rb_err = False
                for rb_owner, rb_raw in (
                    ("metadata.runtime_binding_id", mr_meta.get("runtime_binding_id") if "runtime_binding_id" in mr_meta else None),
                    ("runtime_binding_id", mr_val.get("runtime_binding_id") if "runtime_binding_id" in mr_val else None),
                ):
                    if rb_raw is not None and not isinstance(rb_raw, str):
                        failures.append(
                            f"malformed_decision:bff_journal_{mr_key}:{s_mr_id}:invalid_{rb_owner}"
                        )
                        has_journal_decision_contradiction = True
                        mr_rb_err = True
                if not mr_rb_err:
                    mr_binding = str(
                        mr_meta.get("runtime_binding_id") or mr_val.get("runtime_binding_id") or ""
                    ).strip()
                    for sub_key, j_dec in embedded_decs:
                        j_dec_id = _record_id(j_dec, "decision_id", "id", "evolution_decision_id")
                        if not mr_dec_id or mr_dec_id == j_dec_id:
                            if _is_qualifier_infrastructure_decision(mr_val) != _is_qualifier_infrastructure_decision(j_dec):
                                failures.append(
                                    f"journal_decision_mismatch:item:{mr_key}_{sub_key}:{s_mr_id}:infrastructure_exclusion_differ"
                                )
                                has_journal_decision_contradiction = True
                            j_meta_b = str(
                                _meta_dict(j_dec).get("runtime_binding_id") or j_dec.get("runtime_binding_id") or ""
                            ).strip()
                            if mr_binding != j_meta_b:
                                failures.append(
                                    f"journal_decision_mismatch:item:{mr_key}_{sub_key}:{s_mr_id}:runtime_binding_id_differ"
                                )
                                has_journal_decision_contradiction = True
                    if mr_dec_id:
                        for raw_label, raw_map in raw_decision_maps:
                            if mr_dec_id in raw_map:
                                raw_dec = raw_map[mr_dec_id]
                                if _is_qualifier_infrastructure_decision(mr_val) != _is_qualifier_infrastructure_decision(raw_dec):
                                    failures.append(
                                        f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:infrastructure_exclusion_differ"
                                    )
                                    has_journal_decision_contradiction = True
                                raw_meta_b = str(
                                    _meta_dict(raw_dec).get("runtime_binding_id") or raw_dec.get("runtime_binding_id") or ""
                                ).strip()
                                if mr_binding != raw_meta_b:
                                    failures.append(
                                        f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:runtime_binding_id_differ"
                                    )
                                    has_journal_decision_contradiction = True

            if "created_at" in mr_val and mr_val.get("created_at") is not None:
                mr_created_key = _normalize_timestamp_key(mr_val.get("created_at"))
                for sub_key, j_dec in embedded_decs:
                    j_dec_id = _record_id(j_dec, "decision_id", "id", "evolution_decision_id")
                    if (not mr_dec_id or mr_dec_id == j_dec_id) and mr_created_key != _normalize_timestamp_key(j_dec.get("created_at")):
                        failures.append(
                            f"journal_decision_mismatch:item:{mr_key}_{sub_key}:{s_mr_id}:created_at_differ"
                        )
                        has_journal_decision_contradiction = True
                if mr_dec_id:
                    for raw_label, raw_map in raw_decision_maps:
                        if mr_dec_id in raw_map and mr_created_key != _normalize_timestamp_key(raw_map[mr_dec_id].get("created_at")):
                            failures.append(
                                f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:created_at_differ"
                            )
                            has_journal_decision_contradiction = True

            if mr_rev_pids or any(k in mr_val for k in ("metadata", "program_id", "programId")):
                for sub_key, j_dec in embedded_decs:
                    j_dec_id = _record_id(j_dec, "decision_id", "id", "evolution_decision_id")
                    if (not mr_dec_id or mr_dec_id == j_dec_id) and mr_prog_ref != _decision_program_ref(j_dec):
                        failures.append(
                            f"journal_decision_mismatch:item:{mr_key}_{sub_key}:{s_mr_id}:program_ref_differ"
                        )
                        has_journal_decision_contradiction = True
                if mr_dec_id:
                    for raw_label, raw_map in raw_decision_maps:
                        if mr_dec_id in raw_map and mr_prog_ref != _decision_program_ref(raw_map[mr_dec_id]):
                            failures.append(
                                f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:program_ref_differ"
                            )
                            has_journal_decision_contradiction = True

            if any(k in mr_val and mr_val.get(k) is not None for k in ("decision_state", "status", "state")):
                mr_st_found, mr_st_errs = _extract_explicit_statuses(
                    mr_val,
                    fields=("decision_state", "status", "state"),
                    prefix=f"bff_journal_{mr_key}:{s_mr_id}",
                    allowed_values=ALLOWED_DECISION_STATES,
                    require_non_empty=True,
                )
                if mr_st_errs:
                    failures.extend(mr_st_errs)
                    has_journal_decision_contradiction = True
                elif mr_st_found and mr_dec_id:
                    mr_status = sorted({v for _, v in mr_st_found})[0]
                    for raw_label, raw_map in raw_decision_maps:
                        if mr_dec_id in raw_map and mr_status != _decision_status(raw_map[mr_dec_id]):
                            failures.append(
                                f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:status_differ"
                            )
                            has_journal_decision_contradiction = True

            if any(k in mr_val and mr_val.get(k) is not None for k in ("evidence_class", "evidenceClass")):
                mr_ec_vals: List[str] = []
                mr_ec_err = False
                for eck in ("evidence_class", "evidenceClass"):
                    if eck in mr_val and mr_val.get(eck) is not None:
                        raw_ec = mr_val.get(eck)
                        if not isinstance(raw_ec, str) or not raw_ec.strip() or raw_ec.strip().lower() not in ALLOWED_EVIDENCE_CLASSES:
                            failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_mr_id}:invalid_{eck}")
                            has_journal_decision_contradiction = True
                            mr_ec_err = True
                        else:
                            mr_ec_vals.append(raw_ec.strip().lower())
                if len(set(mr_ec_vals)) > 1:
                    failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_mr_id}:conflicting_evidence_class")
                    has_journal_decision_contradiction = True
                elif not mr_ec_err and mr_ec_vals and mr_dec_id:
                    mr_ev_class = mr_ec_vals[0]
                    for raw_label, raw_map in raw_decision_maps:
                        if mr_dec_id in raw_map and mr_ev_class != _decision_evidence_class(raw_map[mr_dec_id]):
                            failures.append(
                                f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:evidence_class_differ"
                            )
                            has_journal_decision_contradiction = True

            if any(k in mr_val and mr_val.get(k) is not None for k in ("target_id", "targetId")):
                mr_t_vals: List[str] = []
                mr_t_err = False
                for tk in ("target_id", "targetId"):
                    if tk in mr_val and mr_val.get(tk) is not None:
                        raw_t = mr_val.get(tk)
                        if not isinstance(raw_t, str) or not raw_t.strip():
                            failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_mr_id}:invalid_{tk}")
                            has_journal_decision_contradiction = True
                            mr_t_err = True
                        else:
                            mr_t_vals.append(raw_t.strip())
                if len(set(mr_t_vals)) > 1:
                    failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_mr_id}:conflicting_target_id")
                    has_journal_decision_contradiction = True
                elif not mr_t_err and mr_t_vals and mr_dec_id:
                    for raw_label, raw_map in raw_decision_maps:
                        if mr_dec_id in raw_map:
                            raw_tid, raw_t_errs = _extract_decision_target_id(raw_map[mr_dec_id])
                            if not raw_t_errs and raw_tid and mr_t_vals[0] != raw_tid:
                                failures.append(
                                    f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:target_id_differ"
                                )
                                has_journal_decision_contradiction = True

            if any(k in mr_val and mr_val.get(k) is not None for k in ("action_type", "actionType")):
                mr_a_vals: List[str] = []
                mr_a_err = False
                for ak in ("action_type", "actionType"):
                    if ak in mr_val and mr_val.get(ak) is not None:
                        raw_a = mr_val.get(ak)
                        if not isinstance(raw_a, str) or not raw_a.strip():
                            failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_mr_id}:invalid_{ak}")
                            has_journal_decision_contradiction = True
                            mr_a_err = True
                        else:
                            mr_a_vals.append(raw_a.strip().lower())
                if len(set(mr_a_vals)) > 1:
                    failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_mr_id}:conflicting_action_type")
                    has_journal_decision_contradiction = True
                elif not mr_a_err and mr_a_vals and mr_dec_id:
                    for raw_label, raw_map in raw_decision_maps:
                        if mr_dec_id in raw_map:
                            raw_act, raw_a_errs = _extract_decision_action_type(raw_map[mr_dec_id])
                            if not raw_a_errs and raw_act and mr_a_vals[0] != raw_act:
                                failures.append(
                                    f"journal_decision_mismatch:{raw_label}:{mr_key}:{s_mr_id}:action_type_differ"
                                )
                                has_journal_decision_contradiction = True

            if "approval_decision" in mr_val and mr_val.get("approval_decision") is not None and not isinstance(mr_val.get("approval_decision"), Mapping):
                failures.append(f"malformed_decision:bff_journal_{mr_key}:{s_mr_id}:approval_decision_not_object")
                has_journal_decision_contradiction = True

        if len(mr_resolved) == 2:
            (_, mr_id_a, mr_prog_a, mr_trig_a), (_, mr_id_b, mr_prog_b, mr_trig_b) = mr_resolved
            if (mr_id_a, mr_prog_a, mr_trig_a) != (mr_id_b, mr_prog_b, mr_trig_b):
                failures.append(f"journal_decision_mismatch:{s_ref}:mutation_review_alias_conflict")
                has_journal_decision_contradiction = True

        if "created_at" in j_item and j_item.get("created_at") is not None and ref_dec_ids:
            outer_created_key = _normalize_timestamp_key(j_item.get("created_at"))
            for did in ref_dec_ids:
                for raw_label, raw_map in raw_decision_maps:
                    if did in raw_map and outer_created_key != _normalize_timestamp_key(raw_map[did].get("created_at")):
                        failures.append(
                            f"journal_decision_mismatch:{raw_label}:item:{s_ref}:outer_created_at_differ"
                        )
                        has_journal_decision_contradiction = True

        if any(k in j_item for k in ("status", "decision_state", "state")):
            outer_st_found, outer_st_errs = _extract_explicit_statuses(
                j_item,
                fields=("status", "decision_state", "state"),
                prefix=f"bff_journal_item:{s_ref}",
                allowed_values=ALLOWED_DECISION_STATES,
                require_non_empty=True,
            )
            if outer_st_errs:
                failures.extend(outer_st_errs)
                has_journal_decision_contradiction = True
            elif outer_st_found:
                outer_status = sorted({v for _, v in outer_st_found})[0]
                for sub_key, j_dec in embedded_decs:
                    if outer_status != _decision_status(j_dec):
                        failures.append(
                            f"journal_decision_mismatch:item:{sub_key}:{s_ref}:outer_status_differ"
                        )
                        has_journal_decision_contradiction = True
                for did in ref_dec_ids:
                    for raw_label, raw_map in raw_decision_maps:
                        if did in raw_map and outer_status != _decision_status(raw_map[did]):
                            failures.append(
                                f"journal_decision_mismatch:{raw_label}:item:{s_ref}:outer_status_differ"
                            )
                            has_journal_decision_contradiction = True

        if "evidence_class" in j_item or "evidenceClass" in j_item:
            ec_vals: List[str] = []
            ec_err = False
            for eck in ("evidence_class", "evidenceClass"):
                if eck in j_item:
                    raw_ec = j_item.get(eck)
                    if not isinstance(raw_ec, str) or not raw_ec.strip():
                        failures.append(f"malformed_journal_item:{s_ref}:invalid_{eck}")
                        has_journal_decision_contradiction = True
                        ec_err = True
                    else:
                        norm_ec = raw_ec.strip().lower()
                        if norm_ec not in ALLOWED_EVIDENCE_CLASSES:
                            failures.append(f"malformed_journal_item:{s_ref}:invalid_{eck}")
                            has_journal_decision_contradiction = True
                            ec_err = True
                        else:
                            ec_vals.append(norm_ec)
            if len(set(ec_vals)) > 1:
                failures.append(f"malformed_journal_item:{s_ref}:conflicting_evidence_class")
                has_journal_decision_contradiction = True
                ec_err = True
            elif not ec_err and ec_vals:
                outer_ev_class = ec_vals[0]
                for sub_key, j_dec in embedded_decs:
                    if outer_ev_class != _decision_evidence_class(j_dec):
                        failures.append(
                            f"journal_decision_mismatch:item:{sub_key}:{s_ref}:outer_evidence_class_differ"
                        )
                        has_journal_decision_contradiction = True
                for did in ref_dec_ids:
                    for raw_label, raw_map in raw_decision_maps:
                        if did in raw_map and outer_ev_class != _decision_evidence_class(raw_map[did]):
                            failures.append(
                                f"journal_decision_mismatch:{raw_label}:item:{s_ref}:outer_evidence_class_differ"
                            )
                            has_journal_decision_contradiction = True

        if "action_type" in j_item or "actionType" in j_item:
            oa_vals: List[Optional[str]] = []
            oa_err = False
            for oak in ("action_type", "actionType"):
                if oak in j_item:
                    raw_oa = j_item.get(oak)
                    if raw_oa is None:
                        oa_vals.append(None)
                    elif not isinstance(raw_oa, str) or not raw_oa.strip():
                        failures.append(f"malformed_journal_item:{s_ref}:invalid_{oak}")
                        has_journal_decision_contradiction = True
                        oa_err = True
                    else:
                        oa_vals.append(raw_oa.strip().lower())
            if len(set(oa_vals)) > 1:
                failures.append(f"malformed_journal_item:{s_ref}:conflicting_action_type")
                has_journal_decision_contradiction = True
                oa_err = True
            elif not oa_err and oa_vals:
                outer_action = oa_vals[0] or ""
                for sub_key, j_dec in embedded_decs:
                    j_act, j_a_errs = _extract_decision_action_type(j_dec)
                    if not j_a_errs and outer_action != j_act:
                        failures.append(
                            f"journal_decision_mismatch:item:{sub_key}:{s_ref}:outer_action_type_differ"
                        )
                        has_journal_decision_contradiction = True
                for did in ref_dec_ids:
                    for raw_label, raw_map in raw_decision_maps:
                        if did in raw_map:
                            raw_act, raw_a_errs = _extract_decision_action_type(raw_map[did])
                            if not raw_a_errs and outer_action != raw_act:
                                failures.append(
                                    f"journal_decision_mismatch:{raw_label}:item:{s_ref}:outer_action_type_differ"
                                )
                                has_journal_decision_contradiction = True

        if "target" in j_item and j_item.get("target") is not None:
            j_target = j_item.get("target")
            if not isinstance(j_target, Mapping):
                failures.append(f"malformed_journal_item:{s_ref}:target_not_object")
                has_journal_decision_contradiction = True
            elif "id" in j_target:
                raw_tid = j_target.get("id")
                if raw_tid is not None and (not isinstance(raw_tid, str) or not raw_tid.strip()):
                    failures.append(f"malformed_journal_item:{s_ref}:invalid_target_id")
                    has_journal_decision_contradiction = True
                else:
                    outer_tid = raw_tid.strip() if isinstance(raw_tid, str) else ""
                    for sub_key, j_dec in embedded_decs:
                        exp_sub_tid = _first_non_empty(
                            j_dec.get("target_id"),
                            j_dec.get("targetId"),
                            j_dec.get("artifact_id"),
                            j_dec.get("artifactId"),
                            _incident_ref(j_dec),
                        )
                        exp_sub_str = str(exp_sub_tid).strip() if exp_sub_tid is not None else ""
                        if outer_tid != exp_sub_str:
                            failures.append(
                                f"journal_decision_mismatch:item:{sub_key}:{s_ref}:outer_target_id_differ"
                            )
                            has_journal_decision_contradiction = True
                    for did in ref_dec_ids:
                        for raw_label, raw_map in raw_decision_maps:
                            if did in raw_map:
                                raw_dec = raw_map[did]
                                exp_raw_tid = _first_non_empty(
                                    raw_dec.get("target_id"),
                                    raw_dec.get("targetId"),
                                    raw_dec.get("artifact_id"),
                                    raw_dec.get("artifactId"),
                                    _incident_ref(raw_dec),
                                )
                                exp_raw_str = str(exp_raw_tid).strip() if exp_raw_tid is not None else ""
                                if outer_tid != exp_raw_str:
                                    failures.append(
                                        f"journal_decision_mismatch:{raw_label}:item:{s_ref}:outer_target_id_differ"
                                    )
                                    has_journal_decision_contradiction = True

        if "subject_class" in j_item or "subjectClass" in j_item:
            sc_vals: List[str] = []
            sc_err = False
            for sck in ("subject_class", "subjectClass"):
                if sck in j_item:
                    raw_sc = j_item.get(sck)
                    if not isinstance(raw_sc, str) or not raw_sc.strip():
                        failures.append(f"malformed_journal_item:{s_ref}:invalid_{sck}")
                        has_journal_decision_contradiction = True
                        sc_err = True
                    else:
                        norm_sc = raw_sc.strip().lower()
                        if norm_sc not in ALLOWED_SUBJECT_CLASSES:
                            failures.append(f"malformed_journal_item:{s_ref}:invalid_{sck}")
                            has_journal_decision_contradiction = True
                            sc_err = True
                        else:
                            sc_vals.append(norm_sc)
            if len(set(sc_vals)) > 1:
                failures.append(f"malformed_journal_item:{s_ref}:conflicting_subject_class")
                has_journal_decision_contradiction = True
                sc_err = True
            elif not sc_err and sc_vals:
                outer_subj = sc_vals[0]
                for did in ref_dec_ids:
                    for raw_label, raw_map in raw_decision_maps:
                        if did in raw_map:
                            raw_dec = raw_map[did]
                            exp_subj, unres_inc = _decision_subject_class(
                                raw_dec,
                                personas_by_id=personas_by_id,
                                incidents_by_id=incidents_by_id,
                            )
                            p_id = _decision_persona_id(raw_dec)
                            if unres_inc is None and (not p_id or p_id in personas_by_id):
                                if outer_subj != exp_subj:
                                    failures.append(
                                        f"journal_decision_mismatch:{raw_label}:item:{s_ref}:outer_subject_class_differ"
                                    )
                                    has_journal_decision_contradiction = True

    def _record_forbidden_link(
        bucket: List[Dict[str, str]],
        seen: Set[Tuple[str, str, str]],
        program_id: str,
        decision_id: str,
        via: str,
    ) -> None:
        key = (program_id, decision_id, via)
        if key not in seen:
            seen.add(key)
            bucket.append({"program_id": program_id, "decision_id": decision_id, "via": via})

    for src_label, prog_list in (
        ("owner", owner_programs_raw or []),
        ("bff", bff_programs_raw or []),
    ):
        src_decisions_by_id = (
            owner_decisions_by_id
            if (src_label == "owner" and owner_decisions_raw is not None)
            else (
                bff_decisions_by_id
                if (src_label == "bff" and bff_decisions_raw is not None)
                else decisions_by_id
            )
        )
        for prog in prog_list:
            pid = _program_id(prog) or "<missing>"
            if "metadata" in prog and prog["metadata"] is not None and not isinstance(prog["metadata"], Mapping):
                failures.append(f"malformed_program:{src_label}:{pid}:metadata_not_object")
            raw_origin = prog.get("origin")
            if "origin" in prog and raw_origin is not None and not isinstance(raw_origin, str):
                failures.append(f"malformed_program:{src_label}:{pid}:invalid_origin")
                has_malformed_program_link = True
                norm_origin = ""
            else:
                norm_origin = str(raw_origin or "").strip().lower()
            s_pid = _sanitize_identifier(pid)
            if "revision" in prog and prog.get("revision") is not None:
                raw_rev = prog.get("revision")
                if not _is_int(raw_rev) or raw_rev < 0:
                    failures.append(f"malformed_program:{src_label}:{s_pid}:invalid_revision")
                    has_malformed_program_link = True
            source_dec_ids: Set[str] = set()
            qual_dec_ids: Set[str] = set()
            top_dec_ids: Set[str] = set()
            present_src_keys = [k for k in ("source_decision_ids", "sourceDecisionIds") if k in prog]
            if not present_src_keys:
                failures.append(
                    f"malformed_program_link:{src_label}:{s_pid}:missing_source_decision_ids"
                )
                has_malformed_program_link = True
            else:
                src_key_sets: List[Set[str]] = []
                for src_key in present_src_keys:
                    raw_src = prog[src_key]
                    if raw_src is None:
                        failures.append(
                            f"malformed_program_link:{src_label}:{s_pid}:{src_key}_null"
                        )
                        has_malformed_program_link = True
                    elif not isinstance(raw_src, list):
                        failures.append(
                            f"malformed_program_link:{src_label}:{s_pid}:{src_key}_not_list"
                        )
                        has_malformed_program_link = True
                    else:
                        key_set: Set[str] = set()
                        for sid in raw_src:
                            if not isinstance(sid, str) or not sid.strip():
                                failures.append(
                                    f"malformed_program_link:{src_label}:{s_pid}:invalid_{src_key}_item"
                                )
                                has_malformed_program_link = True
                            else:
                                key_set.add(sid.strip())
                                source_dec_ids.add(sid.strip())
                        src_key_sets.append(key_set)
                if len(src_key_sets) > 1 and any(ks != src_key_sets[0] for ks in src_key_sets[1:]):
                    failures.append(
                        f"malformed_program_link:{src_label}:{s_pid}:conflicting_source_decision_ids"
                    )
                    has_malformed_program_link = True
            for dk in ("decision_id", "decisionId"):
                if dk in prog and prog[dk] is not None:
                    d_val = prog[dk]
                    if not isinstance(d_val, str) or not d_val.strip():
                        failures.append(f"malformed_program_link:{src_label}:{pid}:invalid_{dk}")
                        has_malformed_program_link = True
                    else:
                        top_dec_ids.add(d_val.strip())

            linked_ids: Set[str] = source_dec_ids | top_dec_ids
            prog_qual_policy_ver: Optional[str] = None
            qual_metrics: List[str] = []
            prog_rts_metrics: List[str] = []
            if "qualification" in prog and prog["qualification"] is not None:
                qual_block = prog["qualification"]
                if not isinstance(qual_block, Mapping):
                    failures.append(f"malformed_program_link:{src_label}:{pid}:qualification_not_object")
                    has_malformed_program_link = True
                else:
                    for qk in ("decision_id", "decisionId"):
                        if qk in qual_block and qual_block[qk] is not None:
                            q_val = qual_block[qk]
                            if not isinstance(q_val, str) or not q_val.strip():
                                failures.append(
                                    f"malformed_program_link:{src_label}:{pid}:invalid_qualification_{qk}"
                                )
                                has_malformed_program_link = True
                            else:
                                qual_dec_ids.add(q_val.strip())
                    linked_ids |= qual_dec_ids
                    if len(qual_dec_ids) > 1:
                        failures.append(
                            f"malformed_program_link:{src_label}:{pid}:conflicting_qualification_decision_id"
                        )
                        has_malformed_program_link = True
                    if qual_dec_ids and source_dec_ids and not qual_dec_ids.issubset(source_dec_ids):
                        failures.append(
                            f"program_link_mismatch:{src_label}:{pid}:qualification_decision_not_in_source_decision_ids"
                        )
                        has_program_link_contradiction = True

                    for pk in ("policy_version", "policyVersion"):
                        if pk in qual_block and qual_block.get(pk) is None:
                            failures.append(
                                f"malformed_program_link:{src_label}:{s_pid}:qualification_{pk}_null"
                            )
                            has_malformed_program_link = True
                    prog_qual_policy_ver, qp_errs, _ = _extract_string_alias_field(
                        qual_block,
                        ("policy_version", "policyVersion"),
                        prefix=f"{src_label}:{s_pid}:qualification",
                    )
                    if qp_errs:
                        failures.extend(qp_errs)
                        has_malformed_program_link = True

                    for tk in ("target_id", "targetId"):
                        if tk in qual_block and qual_block.get(tk) is None:
                            failures.append(
                                f"malformed_program_link:{src_label}:{s_pid}:qualification_{tk}_null"
                            )
                            has_malformed_program_link = True
                    qual_target_id, qt_errs, _ = _extract_string_alias_field(
                        qual_block,
                        ("target_id", "targetId"),
                        prefix=f"{src_label}:{s_pid}:qualification",
                    )
                    if qt_errs:
                        failures.extend(qt_errs)
                        has_malformed_program_link = True
                    if qual_target_id is not None:
                        for q_did in sorted(qual_dec_ids or linked_ids):
                            s_q_did = _sanitize_identifier(q_did)
                            dec_obj = src_decisions_by_id.get(q_did) or decisions_by_id.get(q_did)
                            if dec_obj is not None:
                                dec_tid, dec_t_errs = _extract_decision_target_id(dec_obj)
                                if dec_t_errs or not dec_tid or qual_target_id != dec_tid:
                                    failures.append(
                                        f"program_qualification_mismatch:{src_label}:{s_pid}:{s_q_did}:target_id_mismatch"
                                    )
                                    has_program_link_contradiction = True
                            q_row = qual_rows_by_id.get(q_did)
                            if q_row is not None:
                                row_tids = [
                                    str(q_row.get(tk)).strip()
                                    for tk in ("target_id", "targetId")
                                    if isinstance(q_row.get(tk), str) and str(q_row.get(tk)).strip()
                                ]
                                if len(set(row_tids)) == 1 and qual_target_id != row_tids[0]:
                                    failures.append(
                                        f"program_qualification_mismatch:{src_label}:{s_pid}:{s_q_did}:target_id_vs_report"
                                    )
                                    has_program_link_contradiction = True

                    qual_metrics = []
                    for mk in ("metric_name", "metricName", "metric"):
                        if mk in qual_block and qual_block[mk] is not None:
                            m_val = qual_block[mk]
                            if not isinstance(m_val, str) or not m_val.strip():
                                failures.append(
                                    f"malformed_program_link:{src_label}:{pid}:invalid_qualification_{mk}"
                                )
                                has_malformed_program_link = True
                            else:
                                qual_metrics.append(m_val.strip().lower())
                    if len(set(qual_metrics)) > 1:
                        failures.append(
                            f"malformed_program_link:{src_label}:{pid}:conflicting_qualification_metric_name"
                        )
                        has_malformed_program_link = True

                    qual_metric_targets = sorted(qual_dec_ids or linked_ids) or ["<program_qualification>"]
                    for q_metric in sorted(set(qual_metrics)):
                        if q_metric == "incident_followup_required":
                            for q_did in qual_metric_targets:
                                _record_forbidden_link(
                                    followup_links, followup_seen, pid, q_did, "program_qualification_metric"
                                )
                        elif q_metric == "severity1_incident_count":
                            for q_did in qual_metric_targets:
                                _record_forbidden_link(
                                    severity_links, severity_seen, pid, q_did, "program_qualification_metric"
                                )
                        for q_did in sorted(qual_dec_ids or linked_ids):
                            s_pid = _sanitize_identifier(pid)
                            s_q_did = _sanitize_identifier(q_did)
                            q_row = qual_rows_by_id.get(q_did)
                            if q_row is not None:
                                row_outer_metrics = {
                                    str(q_row.get(mk)).strip().lower()
                                    for mk in METRIC_FIELD_ALIASES
                                    if isinstance(q_row.get(mk), str) and str(q_row.get(mk)).strip()
                                }
                                if q_metric not in row_outer_metrics:
                                    failures.append(
                                        f"program_qualification_mismatch:{src_label}:{s_pid}:{s_q_did}:metric_name_mismatch"
                                    )
                                    if q_metric not in DENIED_INCIDENT_METRICS:
                                        has_nonforbidden_metric_mismatch = True
                                row_rts_metrics, _, _ = _extract_real_threshold_signal_metrics(
                                    q_row.get("criteria"), prefix=f"qual_row:{s_q_did}"
                                )
                                if row_rts_metrics and q_metric not in row_rts_metrics:
                                    failures.append(
                                        f"program_qualification_mismatch:{src_label}:{s_pid}:{s_q_did}:metric_vs_report_criteria"
                                    )
                                    if q_metric not in DENIED_INCIDENT_METRICS:
                                        has_nonforbidden_metric_mismatch = True
                            dec_obj = src_decisions_by_id.get(q_did) or decisions_by_id.get(q_did)
                            if dec_obj is not None:
                                dec_metrics = _decision_snapshot_metrics(dec_obj)
                                if q_metric not in dec_metrics:
                                    failures.append(
                                        f"program_qualification_mismatch:{src_label}:{s_pid}:{s_q_did}:metric_not_in_decision"
                                    )
                                    if q_metric not in DENIED_INCIDENT_METRICS:
                                        has_nonforbidden_metric_mismatch = True

                    if "criteria" in qual_block:
                        q_crit = qual_block["criteria"]
                        if not isinstance(q_crit, list) or not all(isinstance(c, Mapping) for c in q_crit):
                            failures.append(
                                f"malformed_program_link:{src_label}:{pid}:invalid_qualification_criteria"
                            )
                            has_malformed_program_link = True
                        elif any(
                            not isinstance(c.get("result"), str)
                            or c.get("result").strip().lower() not in ALLOWED_CRITERION_RESULTS
                            for c in q_crit
                        ):
                            failures.append(
                                f"malformed_program_link:{src_label}:{pid}:invalid_qualification_criteria_result"
                            )
                            has_malformed_program_link = True
                        else:
                            if any(c.get("result").strip().lower() != "passed" for c in q_crit):
                                for q_did in qual_metric_targets:
                                    _record_forbidden_link(
                                        unqualified_links,
                                        unqualified_seen,
                                        pid,
                                        q_did,
                                        "program_qualification_criteria",
                                    )
                            if [c.get("criterion") for c in q_crit] != list(CRITERIA):
                                failures.append(
                                    f"malformed_program_link:{src_label}:{pid}:incomplete_qualification_criteria"
                                )
                                has_malformed_program_link = True
                            prog_rts_metrics, prog_rts_errs, prog_rts_passed = (
                                _extract_real_threshold_signal_metrics(
                                    q_crit, prefix=f"{src_label}_program:{pid}:qualification.criteria"
                                )
                            )
                            if prog_rts_errs:
                                failures.extend(prog_rts_errs)
                                has_malformed_program_link = True
                            for pm in prog_rts_metrics:
                                if pm == "incident_followup_required":
                                    for q_did in qual_metric_targets:
                                        _record_forbidden_link(
                                            followup_links,
                                            followup_seen,
                                            pid,
                                            q_did,
                                            "program_qualification_criteria_metric",
                                        )
                                elif pm == "severity1_incident_count":
                                    for q_did in qual_metric_targets:
                                        _record_forbidden_link(
                                            severity_links,
                                            severity_seen,
                                            pid,
                                            q_did,
                                            "program_qualification_criteria_metric",
                                        )
                            if prog_rts_metrics and qual_metrics and set(prog_rts_metrics) != set(qual_metrics):
                                failures.append(
                                    f"program_qualification_mismatch:{src_label}:{pid}:criteria_observed_metric_mismatch"
                                )
                                has_program_link_contradiction = True
                            if prog_rts_passed and (
                                (set(qual_metrics) | set(prog_rts_metrics)) & DENIED_INCIDENT_METRICS
                            ):
                                failures.append(
                                    f"program_qualification_mismatch:{src_label}:{pid}:denied_metric_passed_threshold_signal"
                                )
                                has_program_link_contradiction = True
                            if prog_rts_metrics:
                                for q_did in sorted(qual_dec_ids or linked_ids):
                                    s_pid = _sanitize_identifier(pid)
                                    s_q_did = _sanitize_identifier(q_did)
                                    q_row = qual_rows_by_id.get(q_did)
                                    if q_row is not None:
                                        row_outer_metrics = {
                                            str(q_row.get(mk)).strip().lower()
                                            for mk in METRIC_FIELD_ALIASES
                                            if isinstance(q_row.get(mk), str) and str(q_row.get(mk)).strip()
                                        }
                                        if any(pm not in row_outer_metrics for pm in prog_rts_metrics):
                                            failures.append(
                                                f"program_qualification_mismatch:{src_label}:{s_pid}:{s_q_did}:criteria_metric_vs_report"
                                            )
                                            has_program_link_contradiction = True
                                        row_rts_metrics, _, _ = _extract_real_threshold_signal_metrics(
                                            q_row.get("criteria"), prefix=f"qual_row:{s_q_did}"
                                        )
                                        if row_rts_metrics and any(
                                            pm not in row_rts_metrics for pm in prog_rts_metrics
                                        ):
                                            failures.append(
                                                f"program_qualification_mismatch:{src_label}:{s_pid}:{s_q_did}:criteria_metric_vs_report_criteria"
                                            )
                                            has_program_link_contradiction = True
                                    dec_obj = src_decisions_by_id.get(q_did) or decisions_by_id.get(q_did)
                                    if dec_obj is not None:
                                        dec_metrics = _decision_snapshot_metrics(dec_obj)
                                        if any(pm not in dec_metrics for pm in prog_rts_metrics):
                                            failures.append(
                                                f"program_qualification_mismatch:{src_label}:{s_pid}:{s_q_did}:criteria_metric_not_in_decision"
                                            )
                                            has_program_link_contradiction = True
                            if prog_rts_passed:
                                for q_did in sorted(qual_dec_ids or linked_ids):
                                    dec_obj = src_decisions_by_id.get(q_did) or decisions_by_id.get(q_did)
                                    if dec_obj is not None and not _decision_snapshot_metrics(dec_obj):
                                        failures.append(
                                            f"program_qualification_mismatch:{src_label}:{_sanitize_identifier(pid)}:{_sanitize_identifier(q_did)}:real_threshold_signal_passed_without_decision_metric"
                                        )
                                        has_program_link_contradiction = True
                            for q_did in sorted(qual_dec_ids or linked_ids):
                                dec_obj = src_decisions_by_id.get(q_did) or decisions_by_id.get(q_did)
                                if dec_obj is not None:
                                    p_exp_metrics = set(qual_metrics) | set(prog_rts_metrics)
                                    if not p_exp_metrics and q_did in qual_rows_by_id:
                                        qr = qual_rows_by_id[q_did]
                                        p_exp_metrics = {
                                            str(qr.get(mk)).strip().lower()
                                            for mk in METRIC_FIELD_ALIASES
                                            if isinstance(qr.get(mk), str) and str(qr.get(mk)).strip()
                                        }
                                    p_rts_errs = _check_rts_against_decision_snapshots(
                                        q_crit,
                                        dec_obj,
                                        mismatch_prefix=f"program_qualification_mismatch:{src_label}:{_sanitize_identifier(pid)}:{_sanitize_identifier(q_did)}",
                                        expected_metrics=p_exp_metrics or None,
                                        policy_version=prog_qual_policy_ver,
                                    )
                                    if p_rts_errs:
                                        failures.extend(p_rts_errs)
                                        has_program_link_contradiction = True

            if norm_origin == "auto_qualified":
                s_pid = _sanitize_identifier(pid)
                if not source_dec_ids:
                    failures.append(
                        f"untraceable_auto_qualified_program:{src_label}:{s_pid}:missing_source_decision_ids"
                    )
                    has_untraceable_auto_program = True
                if "qualification" not in prog or prog.get("qualification") is None:
                    failures.append(
                        f"untraceable_auto_qualified_program:{src_label}:{s_pid}:missing_qualification"
                    )
                    has_untraceable_auto_program = True
                elif isinstance(prog.get("qualification"), Mapping):
                    if not qual_dec_ids:
                        failures.append(
                            f"untraceable_auto_qualified_program:{src_label}:{s_pid}:missing_qualification_decision_id"
                        )
                        has_untraceable_auto_program = True
                    elif "criteria" not in prog["qualification"] and any(
                        q_did not in qual_rows_by_id for q_did in qual_dec_ids
                    ):
                        failures.append(
                            f"untraceable_auto_qualified_program:{src_label}:{s_pid}:missing_qualification_criteria"
                        )
                        has_untraceable_auto_program = True
                if qual_dec_ids and source_dec_ids and source_dec_ids != qual_dec_ids:
                    failures.append(
                        f"program_link_mismatch:{src_label}:{s_pid}:auto_qualified_source_decision_ids_mismatch"
                    )
                    has_program_link_contradiction = True
                elif len(source_dec_ids) > 1:
                    failures.append(
                        f"program_link_mismatch:{src_label}:{s_pid}:auto_qualified_multiple_source_decision_ids"
                    )
                    has_program_link_contradiction = True
                if top_dec_ids and (
                    (qual_dec_ids and top_dec_ids != qual_dec_ids)
                    or (source_dec_ids and top_dec_ids != source_dec_ids)
                    or len(top_dec_ids) > 1
                ):
                    failures.append(
                        f"program_link_mismatch:{src_label}:{s_pid}:auto_qualified_decision_id_mismatch"
                    )
                    has_program_link_contradiction = True
                for q_did in sorted(qual_dec_ids | source_dec_ids | top_dec_ids):
                    dec_obj = src_decisions_by_id.get(q_did) or decisions_by_id.get(q_did)
                    if dec_obj is not None:
                        if not _decision_snapshot_metrics(dec_obj):
                            failures.append(
                                f"program_qualification_mismatch:{src_label}:{s_pid}:{_sanitize_identifier(q_did)}:auto_qualified_decision_missing_metric"
                            )
                            has_program_link_contradiction = True
                        else:
                            auto_exp_metrics = set(qual_metrics) | set(prog_rts_metrics)
                            if not auto_exp_metrics and q_did in qual_rows_by_id:
                                qr = qual_rows_by_id[q_did]
                                auto_exp_metrics = {
                                    str(qr.get(mk)).strip().lower()
                                    for mk in METRIC_FIELD_ALIASES
                                    if isinstance(qr.get(mk), str) and str(qr.get(mk)).strip()
                                }
                            non_denied_auto_metrics = {
                                m for m in auto_exp_metrics if m not in DENIED_INCIDENT_METRICS
                            }
                            prog_allowlist = _policy_metric_allowlist(prog_qual_policy_ver)
                            if (
                                prog_allowlist is not None
                                and non_denied_auto_metrics
                                and not non_denied_auto_metrics.issubset(prog_allowlist)
                            ):
                                failures.append(
                                    f"program_qualification_mismatch:{src_label}:{s_pid}:{_sanitize_identifier(q_did)}:metric_not_in_policy_allowlist"
                                )
                                has_program_link_contradiction = True
                            else:
                                raw_d_snaps = dec_obj.get("threshold_snapshots")
                                d_snaps = (
                                    [s for s in raw_d_snaps if isinstance(s, Mapping)]
                                    if isinstance(raw_d_snaps, list)
                                    else []
                                )
                                if not any(
                                    _snapshot_breaches_threshold(
                                        s,
                                        expected_metrics=non_denied_auto_metrics or None,
                                        policy_version=prog_qual_policy_ver,
                                    )
                                    for s in d_snaps
                                ):
                                    failures.append(
                                        f"program_qualification_mismatch:{src_label}:{s_pid}:{_sanitize_identifier(q_did)}:auto_qualified_decision_not_breached"
                                    )
                                    has_program_link_contradiction = True

            lifecycle_link_refs: List[Tuple[str, str]] = []
            prog_run_ids_list, _, run_id_errs = _extract_string_list_aliases(
                prog,
                ("run_ids", "runIds"),
                prefix=f"{src_label}:{s_pid}:run_ids",
                allow_null_or_absent=True,
            )
            if run_id_errs:
                failures.extend(run_id_errs)
                has_malformed_program_link = True
            has_explicit_run_ids_list = prog_run_ids_list is not None
            prog_run_ids: Set[str] = set(prog_run_ids_list or ())

            present_rl_keys = [k for k in ("run_links", "runLinks") if k in prog and prog[k] is not None]
            if len(present_rl_keys) > 1:
                rl_norm_sigs = [
                    _normalize_program_lifecycle_sigs({present_rl_keys[0]: prog[present_rl_keys[0]]})[1],
                    _normalize_program_lifecycle_sigs({present_rl_keys[0]: prog[present_rl_keys[1]]})[1],
                ]
                if not _strict_json_equal(rl_norm_sigs[0], rl_norm_sigs[1]):
                    failures.append(f"malformed_program_link:{src_label}:{s_pid}:conflicting_run_links")
                    has_malformed_program_link = True
            for rl_key in present_rl_keys:
                raw_rl = prog[rl_key]
                if not isinstance(raw_rl, list):
                    failures.append(f"malformed_program_link:{src_label}:{s_pid}:{rl_key}_not_list")
                    has_malformed_program_link = True
                    continue
                for rl_idx, rl in enumerate(raw_rl):
                    if not isinstance(rl, Mapping):
                        failures.append(f"malformed_program_link:{src_label}:{s_pid}:{rl_key}[{rl_idx}]_not_object")
                        has_malformed_program_link = True
                        if isinstance(rl, str) and rl.strip():
                            lifecycle_link_refs.append((rl.strip(), "program_run_link"))
                        continue
                    rl_run_id, rl_run_errs, rl_run_present = _extract_string_alias_field(
                        rl, ("run_id", "runId"), prefix=f"{src_label}:{s_pid}:{rl_key}[{rl_idx}]"
                    )
                    if rl_run_errs:
                        failures.extend(rl_run_errs)
                        has_malformed_program_link = True
                    elif not rl_run_present:
                        failures.append(f"malformed_program_link:{src_label}:{s_pid}:{rl_key}[{rl_idx}]:missing_run_id")
                        has_malformed_program_link = True

                    rl_dec_vals: List[str] = []
                    rl_dec_err = False
                    for dk in ("decision_id", "decisionId"):
                        if dk in rl and rl.get(dk) is not None:
                            raw_d = rl.get(dk)
                            if not isinstance(raw_d, str) or not raw_d.strip():
                                failures.append(f"malformed_program_link:{src_label}:{s_pid}:{rl_key}[{rl_idx}]:invalid_{dk}")
                                has_malformed_program_link = True
                                rl_dec_err = True
                            else:
                                rl_dec_vals.append(raw_d.strip())
                    if not rl_dec_vals and not rl_dec_err:
                        failures.append(f"malformed_program_link:{src_label}:{s_pid}:{rl_key}[{rl_idx}]:missing_decision_id")
                        has_malformed_program_link = True
                    elif len(set(rl_dec_vals)) > 1:
                        failures.append(f"malformed_program_link:{src_label}:{s_pid}:{rl_key}[{rl_idx}]:conflicting_decision_id")
                        has_malformed_program_link = True
                    for rl_did in dict.fromkeys(rl_dec_vals):
                        lifecycle_link_refs.append((rl_did, "program_run_link"))
                        if rl_did not in source_dec_ids:
                            failures.append(
                                f"program_link_mismatch:{src_label}:{s_pid}:{_sanitize_identifier(rl_did)}:run_link_decision_not_in_source_decision_ids"
                            )
                            has_program_link_contradiction = True

                    _, rl_kind_errs, _ = _extract_string_alias_field(
                        rl, ("downstream_kind", "downstreamKind"), prefix=f"{src_label}:{s_pid}:{rl_key}[{rl_idx}]"
                    )
                    if rl_kind_errs:
                        failures.extend(rl_kind_errs)
                        has_malformed_program_link = True

                    if rl_run_id and has_explicit_run_ids_list and rl_run_id not in prog_run_ids:
                        failures.append(
                            f"program_link_mismatch:{src_label}:{s_pid}:{_sanitize_identifier(rl_run_id)}:run_link_run_id_not_in_run_ids"
                        )
                        has_program_link_contradiction = True

            if "review" in prog and prog["review"] is not None and not isinstance(prog["review"], Mapping):
                failures.append(f"malformed_program_link:{src_label}:{s_pid}:review_not_object")
                has_malformed_program_link = True

            approval_dec_ids: Optional[Set[str]] = None
            rejection_dec_ids: Optional[Set[str]] = None
            for block_name in ("approval", "rejection"):
                if block_name in prog and prog[block_name] is not None:
                    block_val = prog[block_name]
                    if not isinstance(block_val, Mapping):
                        failures.append(f"malformed_program_link:{src_label}:{s_pid}:{block_name}_not_object")
                        has_malformed_program_link = True
                    elif "decisions" in block_val:
                        blk_d_ids, _, blk_d_errs = _extract_decision_summary_entries(
                            block_val["decisions"],
                            prefix=f"{src_label}:{s_pid}:{block_name}.decisions",
                        )
                        if blk_d_errs:
                            failures.extend(blk_d_errs)
                            has_malformed_program_link = True
                        for blk_did in blk_d_ids:
                            lifecycle_link_refs.append((blk_did, f"program_{block_name}_decision"))
                        blk_d_set = set(blk_d_ids)
                        if blk_d_set != source_dec_ids:
                            failures.append(
                                f"program_link_mismatch:{src_label}:{s_pid}:{block_name}_decisions_mismatch"
                            )
                            has_program_link_contradiction = True
                        if block_name == "approval":
                            approval_dec_ids = blk_d_set
                        else:
                            rejection_dec_ids = blk_d_set
                    elif source_dec_ids:
                        failures.append(
                            f"program_link_mismatch:{src_label}:{s_pid}:{block_name}_missing_decisions"
                        )
                        has_program_link_contradiction = True

            present_rcpt_keys = [k for k in ("action_receipts", "actionReceipts") if k in prog and prog[k] is not None]
            if len(present_rcpt_keys) > 1:
                rcpt_norm_sigs = [
                    _normalize_program_lifecycle_sigs({present_rcpt_keys[0]: prog[present_rcpt_keys[0]]})[5],
                    _normalize_program_lifecycle_sigs({present_rcpt_keys[0]: prog[present_rcpt_keys[1]]})[5],
                ]
                if not _strict_json_equal(rcpt_norm_sigs[0], rcpt_norm_sigs[1]):
                    failures.append(f"malformed_program_link:{src_label}:{s_pid}:conflicting_action_receipts")
                    has_malformed_program_link = True
            for rcpt_key in present_rcpt_keys:
                raw_rcpts = prog[rcpt_key]
                if not isinstance(raw_rcpts, list):
                    failures.append(f"malformed_program_link:{src_label}:{s_pid}:{rcpt_key}_not_list")
                    has_malformed_program_link = True
                    continue
                for r_idx, rcpt in enumerate(raw_rcpts):
                    if not isinstance(rcpt, Mapping):
                        failures.append(f"malformed_program_link:{src_label}:{s_pid}:{rcpt_key}[{r_idx}]_not_object")
                        has_malformed_program_link = True
                        continue
                    r_pid, r_pid_errs, _ = _extract_string_alias_field(
                        rcpt, ("program_id", "programId"), prefix=f"{src_label}:{s_pid}:{rcpt_key}[{r_idx}]"
                    )
                    if r_pid_errs:
                        failures.extend(r_pid_errs)
                        has_malformed_program_link = True
                    elif r_pid is not None and r_pid != pid:
                        failures.append(
                            f"program_link_mismatch:{src_label}:{s_pid}:{rcpt_key}[{r_idx}]:receipt_program_id_mismatch"
                        )
                        has_program_link_contradiction = True

                    r_act, r_act_errs, _ = _extract_string_alias_field(
                        rcpt, ("action_id", "actionId"), prefix=f"{src_label}:{s_pid}:{rcpt_key}[{r_idx}]"
                    )
                    if r_act_errs:
                        failures.extend(r_act_errs)
                        has_malformed_program_link = True
                    norm_action = r_act.lower() if r_act else ""

                    if "details" in rcpt and rcpt["details"] is not None:
                        det = rcpt["details"]
                        if not isinstance(det, Mapping):
                            failures.append(
                                f"malformed_program_link:{src_label}:{s_pid}:{rcpt_key}[{r_idx}]:details_not_object"
                            )
                            has_malformed_program_link = True
                            continue
                        present_d_src = [k for k in ("source_decision_ids", "sourceDecisionIds") if k in det]
                        if present_d_src:
                            d_src_list, _, d_src_errs = _extract_string_list_aliases(
                                det,
                                ("source_decision_ids", "sourceDecisionIds"),
                                prefix=f"{src_label}:{s_pid}:{rcpt_key}[{r_idx}].details",
                                allow_null_or_absent=False,
                            )
                            if d_src_errs:
                                failures.extend(d_src_errs)
                                has_malformed_program_link = True
                            for d_sid in d_src_list or ():
                                lifecycle_link_refs.append((d_sid, "program_receipt_source_decision"))
                            if set(d_src_list or ()) != source_dec_ids:
                                failures.append(
                                    f"program_link_mismatch:{src_label}:{s_pid}:receipt_source_decision_ids_mismatch"
                                )
                                has_program_link_contradiction = True
                        if "decisions" in det:
                            d_decs, _, d_decs_errs = _extract_decision_summary_entries(
                                det["decisions"],
                                prefix=f"{src_label}:{s_pid}:{rcpt_key}[{r_idx}].details.decisions",
                            )
                            if d_decs_errs:
                                failures.extend(d_decs_errs)
                                has_malformed_program_link = True
                            for d_did in d_decs:
                                lifecycle_link_refs.append((d_did, "program_receipt_decision"))
                            d_decs_set = set(d_decs)
                            if d_decs_set != source_dec_ids or (
                                approval_dec_ids is not None and d_decs_set != approval_dec_ids
                            ):
                                failures.append(
                                    f"program_link_mismatch:{src_label}:{s_pid}:receipt_decisions_mismatch"
                                )
                                has_program_link_contradiction = True
                        present_rej = [k for k in ("rejected_decisions", "rejectedDecisions") if k in det]
                        if present_rej:
                            rej_sets: List[Set[str]] = []
                            for rej_k in present_rej:
                                r_decs, _, r_decs_errs = _extract_decision_summary_entries(
                                    det[rej_k],
                                    prefix=f"{src_label}:{s_pid}:{rcpt_key}[{r_idx}].details.{rej_k}",
                                )
                                if r_decs_errs:
                                    failures.extend(r_decs_errs)
                                    has_malformed_program_link = True
                                for r_did in r_decs:
                                    lifecycle_link_refs.append((r_did, "program_receipt_rejected_decision"))
                                rej_sets.append(set(r_decs))
                            if len(rej_sets) > 1 and rej_sets[0] != rej_sets[1]:
                                failures.append(
                                    f"malformed_program_link:{src_label}:{s_pid}:conflicting_receipt_rejected_decisions"
                                )
                                has_malformed_program_link = True
                            all_rej = set().union(*rej_sets) if rej_sets else set()
                            if any(rs != source_dec_ids for rs in rej_sets) or (
                                rejection_dec_ids is not None and all_rej != rejection_dec_ids
                            ):
                                failures.append(
                                    f"program_link_mismatch:{src_label}:{s_pid}:receipt_rejected_decisions_mismatch"
                                )
                                has_program_link_contradiction = True
                        if source_dec_ids:
                            if norm_action == "submit_evolution_review" and not present_d_src:
                                failures.append(
                                    f"program_link_mismatch:{src_label}:{s_pid}:submit_review_receipt_missing_source_decision_ids"
                                )
                                has_program_link_contradiction = True
                            elif norm_action == "approve_program" and "decisions" not in det:
                                failures.append(
                                    f"program_link_mismatch:{src_label}:{s_pid}:approve_receipt_missing_decisions"
                                )
                                has_program_link_contradiction = True
                            elif norm_action == "reject_program" and not present_rej:
                                failures.append(
                                    f"program_link_mismatch:{src_label}:{s_pid}:reject_receipt_missing_rejected_decisions"
                                )
                                has_program_link_contradiction = True
                    elif source_dec_ids and norm_action in {
                        "submit_evolution_review",
                        "approve_program",
                        "reject_program",
                    }:
                        failures.append(
                            f"program_link_mismatch:{src_label}:{s_pid}:{norm_action}_receipt_missing_details"
                        )
                        has_program_link_contradiction = True

            for did in sorted(linked_ids):
                if did not in src_decisions_by_id or did not in decisions_by_id:
                    _record_forbidden_link(untraceable_links, untraceable_seen, pid, did, f"{src_label}_program")
                    failures.append(
                        f"untraceable_program_decision_link:{src_label}:{_sanitize_identifier(pid)}:{_sanitize_identifier(did)}"
                    )
                if did in unqualified_decision_ids:
                    _record_forbidden_link(unqualified_links, unqualified_seen, pid, did, "program")
                if did in incident_followup_ids:
                    _record_forbidden_link(followup_links, followup_seen, pid, did, "program")
                if did in incident_severity_ids:
                    _record_forbidden_link(severity_links, severity_seen, pid, did, "program")

            for did, via_label in sorted(set(lifecycle_link_refs)):
                if did not in src_decisions_by_id or did not in decisions_by_id:
                    _record_forbidden_link(
                        untraceable_links, untraceable_seen, pid, did, f"{src_label}_{via_label}"
                    )
                    failures.append(
                        f"untraceable_program_decision_link:{src_label}:{s_pid}:{_sanitize_identifier(did)}:{via_label}"
                    )
                if did in unqualified_decision_ids:
                    _record_forbidden_link(unqualified_links, unqualified_seen, pid, did, via_label)
                if did in incident_followup_ids:
                    _record_forbidden_link(followup_links, followup_seen, pid, did, via_label)
                if did in incident_severity_ids:
                    _record_forbidden_link(severity_links, severity_seen, pid, did, via_label)

    pre_rev_link_failures = len(failures)

    # Check reverse references and linkage/metric field types across all raw decisions (pre-dedup)
    for src_label, dec_list in (
        ("owner", owner_decisions_raw or []),
        ("bff", bff_decisions_raw or []),
    ):
        for dec in dec_list:
            dec_id = _record_id(dec, "decision_id", "id", "evolution_decision_id") or "<missing>"
            rev_pids = _validate_decision_metrics_and_rev_links(
                dec,
                src_label=src_label,
                dec_id=dec_id,
            )
            if dec_id == "<missing>" or not rev_pids:
                continue
            for rev_pid in sorted(set(rev_pids)):
                if dec_id in unqualified_decision_ids:
                    _record_forbidden_link(unqualified_links, unqualified_seen, rev_pid, dec_id, "decision")
                if dec_id in incident_followup_ids:
                    _record_forbidden_link(followup_links, followup_seen, rev_pid, dec_id, "decision")
                if dec_id in incident_severity_ids:
                    _record_forbidden_link(severity_links, severity_seen, rev_pid, dec_id, "decision")

    for j_dec_id, j_rev_pid, j_via in sorted(set(journal_rev_links)):
        if j_dec_id in unqualified_decision_ids:
            _record_forbidden_link(unqualified_links, unqualified_seen, j_rev_pid, j_dec_id, j_via)
        if j_dec_id in incident_followup_ids:
            _record_forbidden_link(followup_links, followup_seen, j_rev_pid, j_dec_id, j_via)
        if j_dec_id in incident_severity_ids:
            _record_forbidden_link(severity_links, severity_seen, j_rev_pid, j_dec_id, j_via)

    # Check qualification rows' own program_id and types (even if program record cleared its links)
    for src_label, q_rep in (
        ("owner_qualification", owner_qual),
        ("bff_qualification", bff_qual),
    ):
        if not isinstance(q_rep, Mapping) or not isinstance(q_rep.get("items"), list):
            continue
        for q_idx, q_row in enumerate(q_rep["items"]):
            if not isinstance(q_row, Mapping):
                continue
            dec_id = str(q_row.get("decision_id") or "").strip()
            row_label_id = dec_id or f"idx_{q_idx}"
            _, q_m_errs = _extract_explicit_metrics(
                q_row,
                prefix=f"{src_label}:{row_label_id}",
            )
            failures.extend(q_m_errs)
            q_pids: List[str] = []
            for pk in ("program_id", "programId"):
                if pk in q_row and q_row[pk] is not None:
                    pval = q_row[pk]
                    if not isinstance(pval, str):
                        failures.append(
                            f"malformed_qualification_row:{src_label}:{row_label_id}:invalid_{pk}"
                        )
                    elif pval.strip():
                        q_pids.append(pval.strip())
            if len(set(q_pids)) > 1:
                failures.append(
                    f"malformed_qualification_row:{src_label}:{row_label_id}:conflicting_program_id"
                )
            if not dec_id or not q_pids:
                continue
            for q_pid in sorted(set(q_pids)):
                if dec_id in unqualified_decision_ids:
                    _record_forbidden_link(unqualified_links, unqualified_seen, q_pid, dec_id, "qualification_row")
                if dec_id in incident_followup_ids:
                    _record_forbidden_link(followup_links, followup_seen, q_pid, dec_id, "qualification_row")
                if dec_id in incident_severity_ids:
                    _record_forbidden_link(severity_links, severity_seen, q_pid, dec_id, "qualification_row")

    has_malformed_decision_or_qual_link = len(failures) > pre_rev_link_failures

    unqualified_links.sort(key=lambda item: (item["program_id"], item["decision_id"], item["via"]))
    followup_links.sort(key=lambda item: (item["program_id"], item["decision_id"], item["via"]))
    severity_links.sort(key=lambda item: (item["program_id"], item["decision_id"], item["via"]))
    untraceable_links.sort(key=lambda item: (item["program_id"], item["decision_id"], item["via"]))

    present_program_maps: List[Tuple[str, Dict[str, Dict[str, Any]]]] = []
    if owner_programs_raw is not None:
        present_program_maps.append(("owner", owner_programs_by_id))
    if bff_programs_raw is not None:
        present_program_maps.append(("bff", bff_programs_by_id))

    all_auto_prog_ids_by_dec: Dict[str, Set[str]] = {}
    flagged_auto_dup_decs: Set[str] = set()
    for src_label, src_progs_by_id in present_program_maps:
        by_dec: Dict[str, Set[str]] = {}
        for pid, prog in src_progs_by_id.items():
            raw_origin = prog.get("origin")
            if not (isinstance(raw_origin, str) and raw_origin.strip().lower() == "auto_qualified"):
                continue
            p_src_ids, p_qual_ids, p_top_ids, _ = _extract_program_link_sets(prog)
            for did in p_src_ids | p_qual_ids | p_top_ids:
                by_dec.setdefault(did, set()).add(pid)
                all_auto_prog_ids_by_dec.setdefault(did, set()).add(pid)
        for did, pids in sorted(by_dec.items()):
            if len(pids) > 1:
                flagged_auto_dup_decs.add(did)
                failures.append(
                    f"duplicate_auto_qualified_program:{src_label}:{_sanitize_identifier(did)}:{','.join(_sanitize_identifier(p) for p in sorted(pids))}"
                )
                has_program_link_contradiction = True
    for did, pids in sorted(all_auto_prog_ids_by_dec.items()):
        if len(pids) > 1 and did not in flagged_auto_dup_decs:
            failures.append(
                f"duplicate_auto_qualified_program:cross_source:{_sanitize_identifier(did)}:{','.join(_sanitize_identifier(p) for p in sorted(pids))}"
            )
            has_program_link_contradiction = True

    for src_label, src_progs_by_id in present_program_maps:
        src_qual_rep = (owner_qual if src_label == "owner" else bff_qual) or qual_report
        rep_eval_dt = (
            _parse_rfc3339(str(src_qual_rep.get("evaluated_at") or "").strip())
            if isinstance(src_qual_rep, Mapping)
            else None
        )
        src_dec_lookup = owner_decisions_by_id if src_label == "owner" else bff_decisions_by_id
        for pid, prog in sorted(src_progs_by_id.items()):
            raw_origin = prog.get("origin")
            if not (isinstance(raw_origin, str) and raw_origin.strip().lower() == "auto_qualified"):
                continue
            p_src_ids, p_qual_ids, p_top_ids, _ = _extract_program_link_sets(prog)
            pq_obj = prog.get("qualification")
            pq_eval_dts: List[datetime] = []
            if isinstance(pq_obj, Mapping):
                for ev_key in ("evaluated_at", "evaluatedAt"):
                    raw_ev = pq_obj.get(ev_key)
                    if isinstance(raw_ev, str) and raw_ev.strip():
                        parsed_ev = _parse_rfc3339(raw_ev)
                        if parsed_ev is not None:
                            pq_eval_dts.append(parsed_ev)
            for did in sorted(p_src_ids | p_qual_ids | p_top_ids):
                s_did = _sanitize_identifier(did)
                s_pid = _sanitize_identifier(pid)
                if did in qualified_row_state:
                    row_pid, row_has_draft_error = qualified_row_state[did]
                    if not row_has_draft_error:
                        if row_pid is None:
                            failures.append(
                                f"program_link_mismatch:{src_label}:{s_did}:{s_pid}:auto_program_missing_from_qualification_row"
                            )
                            has_program_link_contradiction = True
                        elif row_pid != pid:
                            failures.append(
                                f"program_link_mismatch:{src_label}:{s_did}:{s_pid}:auto_program_id_mismatch_with_qualification_row"
                            )
                            has_program_link_contradiction = True
                else:
                    dec_obj = src_dec_lookup.get(did) or decisions_by_id.get(did)
                    if did in excluded_infra_decision_ids or (
                        isinstance(dec_obj, Mapping) and _is_qualifier_infrastructure_decision(dec_obj)
                    ):
                        failures.append(
                            f"program_link_mismatch:{src_label}:{s_did}:{s_pid}:excluded_infrastructure_auto_qualified_program"
                        )
                        has_program_link_contradiction = True
                    elif did not in qual_rows_by_id and rep_eval_dt is not None and pq_eval_dts:
                        if any(dt == rep_eval_dt for dt in pq_eval_dts):
                            failures.append(
                                f"program_link_mismatch:{src_label}:{s_did}:{s_pid}:auto_program_missing_from_qualification_report"
                            )
                            has_program_link_contradiction = True
                        elif any(dt > rep_eval_dt for dt in pq_eval_dts):
                            failures.append(
                                f"program_qualification_mismatch:{src_label}:{s_did}:{s_pid}:evaluated_at_after_report"
                            )
                            has_program_link_contradiction = True

    for dec_id, pid, row_drafted in drafted_program_refs:
        s_dec_id = _sanitize_identifier(dec_id)
        s_pid = _sanitize_identifier(pid)
        if pid not in programs_by_id:
            failures.append(f"dangling_program_link:{s_dec_id}:{s_pid}")
            has_program_link_contradiction = True
        for src_label, src_progs_by_id in present_program_maps:
            if pid not in src_progs_by_id:
                if pid in programs_by_id:
                    failures.append(f"dangling_program_link:{src_label}:{s_dec_id}:{s_pid}")
                has_program_link_contradiction = True
                continue
            prog = src_progs_by_id[pid]
            p_src_ids, p_qual_ids, p_top_ids, _ = _extract_program_link_sets(prog)
            if dec_id not in (p_src_ids | p_qual_ids | p_top_ids):
                failures.append(
                    f"program_link_mismatch:{src_label}:{s_dec_id}:{s_pid}:program_does_not_reference_decision"
                )
                has_program_link_contradiction = True
            if ("source_decision_ids" in prog or "sourceDecisionIds" in prog) and dec_id not in p_src_ids:
                failures.append(
                    f"program_link_mismatch:{src_label}:{s_dec_id}:{s_pid}:missing_from_source_decision_ids"
                )
                has_program_link_contradiction = True

            raw_origin = prog.get("origin")
            norm_origin_ref = raw_origin.strip().lower() if isinstance(raw_origin, str) else ""
            if norm_origin_ref != "auto_qualified":
                failures.append(
                    f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:not_auto_qualified"
                )
                has_program_link_contradiction = True

            p_qual_obj = prog.get("qualification")
            if not isinstance(p_qual_obj, Mapping):
                failures.append(
                    f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:missing_qualification"
                )
                has_program_link_contradiction = True
            else:
                if p_qual_ids and p_qual_ids != {dec_id}:
                    sanitized_qids = ",".join(_sanitize_identifier(x) for x in sorted(p_qual_ids))
                    failures.append(
                        f"program_link_mismatch:{src_label}:{s_dec_id}:{s_pid}:qualification_decision_mismatch:{sanitized_qids}"
                    )
                    has_program_link_contradiction = True
                elif not p_qual_ids:
                    failures.append(
                        f"program_link_mismatch:{src_label}:{s_dec_id}:{s_pid}:missing_qualification_decision_id"
                    )
                    has_program_link_contradiction = True

                src_qual_rep = (owner_qual if src_label == "owner" else bff_qual) or qual_report
                rep_eval_dt = (
                    _parse_rfc3339(str(src_qual_rep.get("evaluated_at") or "").strip())
                    if isinstance(src_qual_rep, Mapping)
                    else None
                )
                rep_policy_ver = (
                    str(src_qual_rep.get("policy_version") or "").strip()
                    if isinstance(src_qual_rep, Mapping)
                    else ""
                )
                src_dec_lookup = owner_decisions_by_id if src_label == "owner" else bff_decisions_by_id
                dec_obj = src_dec_lookup.get(dec_id) or decisions_by_id.get(dec_id)
                dec_created_dt = (
                    _parse_rfc3339(dec_obj.get("created_at"))
                    if isinstance(dec_obj, Mapping)
                    else None
                )
                pq_eval_present = any(k in p_qual_obj for k in ("evaluated_at", "evaluatedAt"))
                pq_eval_dts: List[datetime] = []
                for ev_key in ("evaluated_at", "evaluatedAt"):
                    raw_ev = p_qual_obj.get(ev_key)
                    if isinstance(raw_ev, str) and raw_ev.strip():
                        parsed_ev = _parse_rfc3339(raw_ev)
                        if parsed_ev is not None:
                            pq_eval_dts.append(parsed_ev)
                pq_policy_ver, _, pq_pol_present = _extract_string_alias_field(
                    p_qual_obj,
                    ("policy_version", "policyVersion"),
                    prefix=f"{src_label}:{s_pid}:qualification",
                )
                prog_created_dt = _parse_rfc3339(prog.get("created_at"))
                if prog_created_dt is not None:
                    if dec_created_dt is not None and prog_created_dt < dec_created_dt:
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:created_at_before_decision_created"
                        )
                        has_program_link_contradiction = True
                    if pq_eval_dts and any(prog_created_dt < dt for dt in pq_eval_dts):
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:created_at_before_qualification_evaluated_at"
                        )
                        has_program_link_contradiction = True
                    if row_drafted and rep_eval_dt is not None and prog_created_dt < rep_eval_dt:
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:drafted_created_at_before_report_evaluated_at"
                        )
                        has_program_link_contradiction = True
                if pq_eval_dts:
                    if dec_created_dt is not None and any(dt < dec_created_dt for dt in pq_eval_dts):
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:evaluated_at_before_decision_created"
                        )
                        has_program_link_contradiction = True
                    if rep_eval_dt is not None and any(dt > rep_eval_dt for dt in pq_eval_dts):
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:evaluated_at_after_report"
                        )
                        has_program_link_contradiction = True
                if row_drafted:
                    if not pq_eval_present:
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:drafted_missing_evaluated_at"
                        )
                        has_program_link_contradiction = True
                    elif pq_eval_dts and rep_eval_dt is not None and any(dt != rep_eval_dt for dt in pq_eval_dts):
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:drafted_evaluated_at_mismatch"
                        )
                        has_program_link_contradiction = True
                    if not pq_pol_present:
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:drafted_missing_policy_version"
                        )
                        has_program_link_contradiction = True
                    elif pq_policy_ver is not None and rep_policy_ver and pq_policy_ver != rep_policy_ver:
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:drafted_policy_version_mismatch"
                        )
                        has_program_link_contradiction = True
                    src_q_row: Optional[Mapping[str, Any]] = None
                    if isinstance(src_qual_rep, Mapping) and isinstance(src_qual_rep.get("items"), list):
                        src_q_row = next(
                            (
                                r
                                for r in src_qual_rep["items"]
                                if isinstance(r, Mapping)
                                and str(r.get("decision_id") or "").strip() == dec_id
                            ),
                            None,
                        )
                    if src_q_row is None:
                        src_q_row = qual_rows_by_id.get(dec_id)
                    row_rts_ev = (
                        _extract_rts_signal_evidence(src_q_row.get("criteria"))
                        if isinstance(src_q_row, Mapping)
                        else None
                    )
                    prog_rts_ev = _extract_rts_signal_evidence(p_qual_obj.get("criteria"))
                    if row_rts_ev is not None and prog_rts_ev is not None and row_rts_ev != prog_rts_ev:
                        failures.append(
                            f"program_qualification_mismatch:{src_label}:{s_dec_id}:{s_pid}:drafted_real_threshold_signal_mismatch"
                        )
                        has_program_link_contradiction = True

    if unqualified_links:
        failures.append(f"forbidden_program_link:unqualified:{len(unqualified_links)}")
    if followup_links:
        failures.append(f"forbidden_program_link:incident_followup_required:{len(followup_links)}")
    if severity_links:
        failures.append(f"forbidden_program_link:severity1_incident_count:{len(severity_links)}")

    qual_rows_verifiable = bool(qual_rows) and not has_unverifiable_qual_row
    programs_sources_unverifiable = (
        (owner_programs_raw is None and bff_programs_raw is None)
        or (require_owner_evolution and not owner_programs_complete)
        or ("owner_programs" in snapshot and not owner_programs_complete)
        or not bff_programs_complete
        or not programs_dedup_ok
    )
    decisions_sources_unverifiable = (
        not decisions_by_id
        or (owner_decisions_raw is None and bff_decisions_raw is None)
        or (require_owner_evolution and not owner_decisions_complete)
        or ("owner_decisions" in snapshot and not owner_decisions_complete)
        or not bff_decisions_complete
        or not decisions_dedup_ok
    )
    qualification_sources_unverifiable = (
        (owner_qual is None and bff_qual is None)
        or (not qual_rows)
        or (require_owner_evolution and not owner_qual_complete)
        or (("owner_qualification_pages" in snapshot or "owner_qualification" in snapshot) and not owner_qual_complete)
        or not bff_qual_complete
        or not qual_cross_check_ok
        or not qual_rows_verifiable
    )
    links_unverifiable = (
        bool(untraceable_links)
        or has_malformed_program_link
        or has_untraceable_auto_program
        or has_malformed_decision_or_qual_link
        or has_program_link_contradiction
        or has_nonforbidden_metric_mismatch
        or has_journal_decision_contradiction
        or not bff_journal_complete
        or programs_sources_unverifiable
        or decisions_sources_unverifiable
        or qualification_sources_unverifiable
        or linkage_tenant_unverifiable
        or linkage_window_unverifiable
    )

    return _sanitize_report({
        "passed": len(failures) == 0,
        "source_mode": "snapshot",
        "tenant_id": expected_tenant or None,
        "observation_window": {
            "qualification_evaluated_at": (
                evaluated_at_str if _parse_rfc3339(evaluated_at_str) is not None else None
            ),
            "snapshot_timestamps_checked": len(parsed_snapshots),
            "snapshot_skew_seconds": skew_seconds,
            "max_window_skew_seconds": max_window_skew_seconds,
        },
        "decisions": {
            "raw_count": raw_decisions_count,
            "unique_count": len(decisions_by_id),
            "duplicates_removed": decision_dups_removed,
            "proposed_count": len(proposed_decisions),
        },
        "journal_recount": {
            "recounted": recounted_journal,
            "bff_reported": bff_auto_counts,
            "unresolved_incident_refs": sorted(set(unresolved_incident_refs)),
        },
        "qualification_recount": {
            "evaluated": recounted_evaluated,
            "qualified": recounted_qualified,
            "drafted": recounted_drafted,
            "counts_by_first_failing_criterion": recounted_counts_by_fail,
            "reported_summary": {
                "evaluated": _safe_nonneg_int(qual_report.get("evaluated")) if qual_report else None,
                "qualified": _safe_nonneg_int(qual_report.get("qualified")) if qual_report else None,
                "drafted": _safe_nonneg_int(qual_report.get("drafted")) if qual_report else None,
                "excluded_infrastructure": (
                    _safe_nonneg_int(qual_report.get("excluded_infrastructure")) if qual_report else None
                ),
                "counts_by_first_failing_criterion": (
                    _safe_criteria_counts(qual_report.get("counts_by_first_failing_criterion"))
                    if qual_report
                    else None
                ),
            },
        },
        "forbidden_program_links": {
            "programs_checked": len(programs_by_id),
            "unqualified_decision_count": len(unqualified_decision_ids),
            "incident_followup_decision_count": len(incident_followup_ids),
            "incident_severity_decision_count": len(incident_severity_ids),
            "unqualified_linked_count": None if links_unverifiable else len(unqualified_links),
            "incident_followup_linked_count": None if links_unverifiable else len(followup_links),
            "incident_severity_linked_count": None if links_unverifiable else len(severity_links),
            "untraceable_decision_link_count": len(untraceable_links),
            "zero_forbidden_links_verified": (
                not links_unverifiable
                and not unqualified_links
                and not followup_links
                and not severity_links
            ),
            "unqualified_links": unqualified_links,
            "incident_followup_links": followup_links,
            "incident_severity_links": severity_links,
            "untraceable_decision_links": untraceable_links,
        },
        "failures": failures,
        "residual_notes": [
            "Non-pool retrain OOS child_artifact_id vs Registry candidate_artifact_id traceability difference (#8908) is preserved and not coerced to string equality.",
            "Page readability, pool_version refused wording, target text types, and member_baselines remain covered by acceptance/probes/mgmt-evolution-pages-readable.",
        ],
    })


# ---------------------------------------------------------------------------
# Read-only HTTP transport (GET only; pre-authorized bearer tokens only)
# ---------------------------------------------------------------------------


def _http_json(
    url: str,
    *,
    headers: Optional[Mapping[str, str]] = None,
    timeout_seconds: float = 30.0,
) -> Any:
    req = urllib.request.Request(
        url,
        data=None,
        method="GET",
        headers=dict(headers or {}),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"http_{exc.code}") from None
    except ValueError:
        raise RuntimeError("malformed_json_response") from None
    except Exception as exc:
        # Never echo URLs, headers, tokens, or response bodies.
        raise RuntimeError(f"request_failed:{type(exc).__name__}") from None


def _fetch_token_pages(
    fetch_get: Callable[[str], Any],
    base_path: str,
    *,
    page_size: int,
    max_pages: int,
) -> List[Dict[str, Any]]:
    pages: List[Dict[str, Any]] = []
    seen_tokens: Set[str] = set()
    sep = "&" if "?" in base_path else "?"
    token: Optional[str] = None
    for _ in range(max_pages):
        path = f"{base_path}{sep}page_size={page_size}"
        if token:
            path += "&page_token=" + urllib.parse.quote(token, safe="")
        page = fetch_get(path)
        if not isinstance(page, Mapping):
            pages.append(page)  # Let validator record malformed_source
            break
        page_dict = dict(page)
        page_dict["_request"] = {
            "page_token": token,
            "offset": 0 if token is None else _parse_offset_token(token),
            "page_size": page_size,
        }
        pages.append(page_dict)
        pinfo = page_dict.get("page_info")
        next_tok = pinfo.get("next_page_token") if isinstance(pinfo, Mapping) else None
        if not isinstance(next_tok, str):
            break
        tok_str = next_tok.strip()
        if not tok_str or tok_str in seen_tokens:
            break
        seen_tokens.add(tok_str)
        token = tok_str
    return pages


def _fetch_qualification_pages(
    fetch_get: Callable[[str], Any],
    base_path: str,
    *,
    page_size: int,
    max_pages: int,
    page_size_param: str,
) -> List[Dict[str, Any]]:
    pages: List[Dict[str, Any]] = []
    offset = 0
    for _ in range(max_pages):
        path = f"{base_path}?{page_size_param}={page_size}&offset={offset}"
        raw_page = fetch_get(path)
        if not isinstance(raw_page, Mapping):
            pages.append(raw_page)  # Let validator record malformed_source
            break
        page_dict = dict(raw_page)
        page_dict["_request"] = {
            "offset": offset,
            "page_size": page_size,
        }
        pages.append(page_dict)
        unwrapped, _, _ = _unwrap_qualification_page(page_dict)
        if unwrapped is None:
            break
        items = unwrapped.get("items")
        total = unwrapped.get("total")
        if not isinstance(items, list) or not _is_int(total):
            break
        if not items or offset + len(items) >= total:
            break
        offset += len(items)
    return pages


def verify_http(
    *,
    bff_url: str,
    evolution_url: Optional[str] = None,
    postmortems_url: Optional[str] = None,
    tenant_id: Optional[str] = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_window_skew_seconds: int = DEFAULT_MAX_WINDOW_SKEW_SECONDS,
    timeout_seconds: float = 30.0,
    requester: Optional[Callable[[str, str], Any]] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> Dict[str, Any]:
    """Fetch read-only owner/BFF pages via GET and verify via verify_snapshot."""
    if not bff_url and requester is None:
        raise ValueError("bff_url is required")
    if not (1 <= page_size <= 200):
        raise ValueError("page_size must be between 1 and 200")
    if max_pages < 1:
        raise ValueError("max_pages must be >= 1")

    clean_bff = bff_url.rstrip("/") if bff_url else ""
    clean_evo = evolution_url.rstrip("/") if evolution_url else None
    clean_pm = postmortems_url.rstrip("/") if postmortems_url else None

    if requester is not None:
        def _req(kind: str, path: str) -> Any:
            return requester(kind, path)
    else:
        bff_token = os.environ.get("EVOLUTION_RECOUNT_BFF_TOKEN", "").strip()
        evo_token = os.environ.get("EVOLUTION_RECOUNT_OWNER_TOKEN", "").strip()
        pm_token = os.environ.get("EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN", "").strip()

        def _headers(tok: str) -> Dict[str, str]:
            hdrs: Dict[str, str] = {"Accept": "application/json"}
            if tok:
                hdrs["Authorization"] = f"Bearer {tok}"
            if tenant_id:
                hdrs["X-Tenant-Id"] = tenant_id
            return hdrs

        def _req(kind: str, path: str) -> Any:
            if kind == "bff":
                return _http_json(
                    clean_bff + path,
                    headers=_headers(bff_token),
                    timeout_seconds=timeout_seconds,
                )
            if kind == "evolution":
                if not clean_evo:
                    raise RuntimeError("evolution_url_not_configured")
                return _http_json(
                    clean_evo + path,
                    headers=_headers(evo_token),
                    timeout_seconds=timeout_seconds,
                )
            if kind == "postmortems":
                if not clean_pm:
                    raise RuntimeError("postmortems_url_not_configured")
                return _http_json(
                    clean_pm + path,
                    headers=_headers(pm_token),
                    timeout_seconds=timeout_seconds,
                )
            raise RuntimeError(f"unknown_service_kind:{kind}")

    def _now_iso() -> str:
        dt = clock() if clock is not None else datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")

    capture_timestamps: List[Dict[str, str]] = []

    def _timed_req(kind: str, path: str) -> Any:
        seq = len(capture_timestamps)
        raw_path = path.split("?", 1)[0].strip("/")
        if raw_path.startswith("api/v1/incidents/"):
            safe_path = "api_v1_incidents"
        else:
            safe_path = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_path) or "root"
        try:
            return _req(kind, path)
        finally:
            capture_timestamps.append(
                {
                    "source": f"{kind}.{safe_path}[{seq}]",
                    "fetched_at": _now_iso(),
                }
            )

    http_errors: List[str] = []
    snapshot: Dict[str, Any] = {
        "captured_at": _now_iso(),
    }
    if tenant_id:
        snapshot["tenant_id"] = tenant_id

    def _safe_call(label: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:
            http_errors.append(f"http_read_failed:{label}:{_sanitize_diagnostic_string(str(exc))}")
            return None

    snapshot["bff_journal_pages"] = _safe_call(
        "bff_journal",
        lambda: _fetch_token_pages(
            lambda p: _timed_req("bff", p),
            "/bff/management/evolution-journal?view=history",
            page_size=page_size,
            max_pages=max_pages,
        ),
    )
    snapshot["bff_decisions_pages"] = _safe_call(
        "bff_decisions",
        lambda: _fetch_token_pages(
            lambda p: _timed_req("bff", p),
            "/api/v1/evolution-decisions",
            page_size=page_size,
            max_pages=max_pages,
        ),
    )
    snapshot["bff_qualification_pages"] = _safe_call(
        "bff_qualification",
        lambda: _fetch_qualification_pages(
            lambda p: _timed_req("bff", p),
            "/bff/management/evolution-qualification",
            page_size=page_size,
            max_pages=max_pages,
            page_size_param="page_size",
        ),
    )
    snapshot["bff_programs_pages"] = _safe_call(
        "bff_programs",
        lambda: _fetch_token_pages(
            lambda p: _timed_req("bff", p),
            "/bff/evolution-programs",
            page_size=page_size,
            max_pages=max_pages,
        ),
    )
    snapshot["postmortem_drafts_pages"] = _safe_call(
        "postmortem_drafts",
        lambda: _fetch_token_pages(
            lambda p: _timed_req("bff", p),
            "/api/v1/postmortems?status=draft",
            page_size=page_size,
            max_pages=max_pages,
        ),
    )

    if clean_evo is not None:
        snapshot["owner_decisions"] = _safe_call(
            "owner_decisions",
            lambda: _timed_req("evolution", "/api/evolution/proposals"),
        )
        snapshot["owner_qualification_pages"] = _safe_call(
            "owner_qualification",
            lambda: _fetch_qualification_pages(
                lambda p: _timed_req("evolution", p),
                "/api/evolution/program-qualification",
                page_size=page_size,
                max_pages=max_pages,
                page_size_param="limit",
            ),
        )
        snapshot["owner_programs"] = _safe_call(
            "owner_programs",
            lambda: _timed_req("evolution", "/api/evolution/programs"),
        )

    if clean_pm is not None:
        snapshot["owner_postmortem_drafts_pages"] = _safe_call(
            "owner_postmortem_drafts",
            lambda: _fetch_token_pages(
                lambda p: _timed_req("postmortems", p),
                "/api/postmortems?status=draft",
                page_size=page_size,
                max_pages=max_pages,
            ),
        )

    # Collect decisions first so we know whether persona/incident classification is needed.
    if isinstance(snapshot.get("owner_decisions"), list):
        raw_decs_for_inc = [d for d in snapshot["owner_decisions"] if isinstance(d, Mapping)]
    elif isinstance(snapshot.get("owner_decisions"), Mapping) and isinstance(snapshot["owner_decisions"].get("items"), list):
        raw_decs_for_inc = [d for d in snapshot["owner_decisions"]["items"] if isinstance(d, Mapping)]
    else:
        raw_decs_for_inc = [
            item
            for page in (snapshot.get("bff_decisions_pages") or [])
            if isinstance(page, Mapping)
            for item in (page.get("items") or [])
            if isinstance(item, Mapping)
        ]

    needed_persona_ids = _needs_persona_classification(raw_decs_for_inc)

    # Read personas once; preserve any returned payload (including null/invalid data/foreign meta)
    # for strict snapshot validation, and fail closed on transport errors when personas are needed.
    try:
        snapshot["personas"] = _timed_req("bff", "/api/v1/personas")
    except Exception as exc:
        if needed_persona_ids:
            http_errors.append(f"http_read_failed:personas:{_sanitize_diagnostic_string(str(exc))}")

    raw_personas_map, _ = _collect_lookup_records(
        snapshot.get("personas"),
        source_name="personas",
        singular_name="persona",
        id_keys=("persona_id", "id"),
        require_id=False,
        allow_data_list_envelope=True,
        failures=[],
        snapshot_timestamps=[],
        page_tenants=[],
    )
    personas_map = {k: v for k, v in raw_personas_map.items() if isinstance(v, dict)}
    needed_inc_refs: List[str] = []
    for dec in raw_decs_for_inc:
        if not isinstance(dec, Mapping) or _decision_status(dec) != "proposed":
            continue
        if _own_subject_class(dec, personas_map) is not None:
            continue
        ref = _incident_ref(dec)
        if ref and ref not in needed_inc_refs:
            needed_inc_refs.append(ref)

    if needed_inc_refs:
        incidents_map: Dict[str, Any] = {}
        for ref in needed_inc_refs[:MAX_INCIDENT_CLASS_READS]:
            try:
                incidents_map[ref] = _timed_req("bff", f"/api/v1/incidents/{urllib.parse.quote(ref, safe='')}")
            except Exception as exc:
                incidents_map[ref] = None
                http_errors.append(
                    f"http_read_failed:incident:{_sanitize_identifier(ref)}:{_sanitize_diagnostic_string(str(exc))}"
                )
        if len(needed_inc_refs) > MAX_INCIDENT_CLASS_READS:
            http_errors.append(
                f"unresolved_incident_classification:exceeded_cap:{len(needed_inc_refs)}>{MAX_INCIDENT_CLASS_READS}"
            )
        snapshot["incidents"] = incidents_map

    snapshot["capture_completed_at"] = _now_iso()
    if capture_timestamps:
        snapshot["capture_timestamps"] = capture_timestamps

    report = verify_snapshot(
        snapshot,
        tenant_id=tenant_id,
        max_pages=max_pages,
        max_window_skew_seconds=max_window_skew_seconds,
        require_owner_evolution=(clean_evo is not None),
        require_owner_postmortems=(clean_pm is not None),
    )
    report["source_mode"] = "owner_and_bff_http" if clean_evo else "bff_http"
    if http_errors:
        report["failures"] = list(http_errors) + list(report["failures"])
        report["passed"] = False
    return _sanitize_report(report)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only independent Evolution owner recount verifier."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--snapshot", help="Path to captured JSON snapshot file.")
    mode.add_argument("--bff-url", help="Base URL of Pantheon BFF (read-only GET probes).")
    parser.add_argument(
        "--evolution-url",
        default=None,
        help="Optional Evolution owner base URL for direct owner vs BFF cross-check.",
    )
    parser.add_argument(
        "--postmortems-url",
        default=None,
        help="Optional Postmortems owner base URL for direct draft count cross-check.",
    )
    parser.add_argument("--tenant-id", default=None, help="Expected tenant_id.")
    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help="Pagination page size (1..200, default 200).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES,
        help="Maximum pages per paginated source (default 100).",
    )
    parser.add_argument(
        "--max-window-skew-seconds",
        type=int,
        default=DEFAULT_MAX_WINDOW_SKEW_SECONDS,
        help="Maximum allowed snapshot_at skew across sources in seconds (default 300).",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=30.0,
        help="Per-request HTTP timeout in seconds (default 30.0).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not (1 <= args.page_size <= 200):
        print(json.dumps({"passed": False, "failures": ["invalid_arg:page_size_out_of_range"]}))
        return 2
    if args.max_pages < 1:
        print(json.dumps({"passed": False, "failures": ["invalid_arg:max_pages_lt_1"]}))
        return 2

    try:
        if args.snapshot:
            with open(args.snapshot, "r", encoding="utf-8") as handle:
                raw_snapshot = json.load(handle)
            report = verify_snapshot(
                raw_snapshot,
                tenant_id=args.tenant_id,
                max_pages=args.max_pages,
                max_window_skew_seconds=args.max_window_skew_seconds,
            )
        else:
            report = verify_http(
                bff_url=args.bff_url,
                evolution_url=args.evolution_url,
                postmortems_url=args.postmortems_url,
                tenant_id=args.tenant_id,
                page_size=args.page_size,
                max_pages=args.max_pages,
                max_window_skew_seconds=args.max_window_skew_seconds,
                timeout_seconds=args.timeout_seconds,
            )
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"passed": False, "failures": [f"verifier_error:{type(exc).__name__}"]}, sort_keys=True))
        return 1

    print(json.dumps(_sanitize_report(report), indent=2, sort_keys=True))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
