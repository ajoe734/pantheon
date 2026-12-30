"""Evidence-backed Persona tool usage experience writeback, readback, and canary helpers (P3-B).

Reuses existing owners without introducing any second dispatcher, scheduler,
catalog, queue, research engine, storage table, or recurring job:
* Measurement substrate: ``services/persona/tool_usage_measurements.py`` (P3-A)
* Persona harness & durable outbox: ``services/persona/harness.py`` & ``harness_adoption.py``
* Authorized typed Memory writeback: ``services/memory/learn_feedback_writeback.py``
  (``source_event_type="harness_experience"``, ``write_authority="persona-svc"``,
   ``relevance_scope="persona_private"``, ``persona_only=True``)

Core invariants:
* Persona-private scope only: never written to institutional memory, never
  readable by another persona or committee session.
* Pre-consolidation hygiene: resolves synonym tools, collapses same-work retries
  (counting works, not retry attempts), and detects shared data-provider outages
  and adverse-market confounders before forming recommendations.
* Sample sufficiency & non-simulation gate: holds observation (no canonical
  writeback) when samples are insufficient or simulation-only.
* Snapshot drift enforcement: on Day N+1 readback, compares recorded
  ``tool_version`` and ``profile_revision`` against the current P0 capability
  snapshot and flags ``reread_capability_snapshot_required=True`` on drift.
* Zero permission elevation: experiences are bounded evidence only; preference
  changes must go through ``PersonaPatch`` + deny-all shadow eval + consultation
  + ``HarnessAdoption.verify``, and can never expand ``allowed_tools``.
* Rollback safety: ``PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED=false`` stops
  new experience projection writes and OODA injection while preserving existing
  canonical Memory entries, version/failure history, and readback.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import http.client
import json
import logging
import math
import os
import unicodedata
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field

from integrations.openclaw.persona_ooda_runtime import PACKET_LIST_BOUND
from services.persona.tool_usage_measurements import (
    FAILURE_OUTCOME_CATEGORIES,
    FORBIDDEN_RECEIPT_SOURCE_KINDS,
    VERIFIED_RECEIPT_SOURCE_KINDS,
    PersistentToolMeasurementOwner,
    _recompute_work_summary,
    _sanitize_text,
    _scan_forbidden_privacy_keys,
)

TOOL_EXPERIENCE_SCHEMA_VERSION = "persona_tool_experience.v1"
TOOL_EXPERIENCE_KIND = "tool_usage_experience"
TOOL_EXPERIENCE_CANARY_SCHEMA_VERSION = "persona_tool_canary_comparison.v1"
TOOL_EXPERIENCE_PROBE_SCHEMA_VERSION = "p3b_tool_experience_probe.v1"

# Strict bounded runtime budget caps (0 new tables, files, or recurring jobs).
TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY = "tool_experience_delivered"
MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES = 40
MAX_TOOL_EXPERIENCE_DELIVERED_LEDGER_ENTRIES = 128
MAX_TOOL_EXPERIENCE_EVENTS = 40
MAX_TOOL_EXPERIENCE_BYTES = 8192
_TOOL_EXPERIENCE_V1_REQUIRED_FIELDS = (
    "schema_version",
    "hypothesis_class",
    "tool_id",
    "tool_version",
    "profile_revision",
    "applicable_data",
    "observation_window",
    "work_count",
    "success_count",
    "failure_count",
    "cost_summary",
    "latency_summary",
    "replay_distribution",
    "quality_distribution",
    "confounders",
    "recommendation",
    "source_refs",
)
_TOOL_EXPERIENCE_V1_REQUIRED_TEXT_FIELDS = (
    "hypothesis_class",
    "tool_id",
    "tool_version",
    "profile_revision",
    "recommendation",
)
_TOOL_EXPERIENCE_V1_REQUIRED_MAPPING_FIELDS = (
    "applicable_data",
    "observation_window",
    "cost_summary",
    "latency_summary",
    "replay_distribution",
    "quality_distribution",
)
_TOOL_EXPERIENCE_FORBIDDEN_PERMISSION_KEYS = frozenset({
    "guardrails",
    "allowed_tools",
    "tool_allow",
    "profile_patch",
    "permission_grant",
    "permissions",
    "live_permissions",
    "runtime_binding",
    "execution_authority",
    "auto_promote_preference",
})
MAX_OBSERVED_TOOL_EXPERIENCES = 5
MAX_EXPERIENCE_SUMMARY_CHARS = 512
MAX_OBSERVED_TOOL_EXPERIENCES_BYTES = 6144
MAX_EXPERIENCE_SOURCE_REFS = 16
DEFAULT_EXPERIENCE_TTL_DAYS = 90
MIN_REAL_WORKS_FOR_EXPERIENCE = 2
MAX_CANARY_REPEATS = 10
MAX_CYCLE_SYNTHESIS_TOOLS = 8
MAX_READBACK_STATUS_CACHE_ENTRIES = 256

_LOGGER = logging.getLogger(__name__)
_LAST_READBACK_LOCK = threading.Lock()
_LAST_READBACK_STATUS: dict[tuple[str, str], dict[str, Any]] = {}

_READER_ROLE_PREFERENCE = (
    "persona_memory_reader",
    "operator",
    "admin",
    "reviewer",
    "auditor",
    "persona_session",
)
_ADVERSE_REGIME_VALUES = frozenset({
    "adverse_market",
    "bad_market",
    "volatility_shock",
    "market_disruption",
    "provider_outage",
})
_TERMINAL_CYCLE_WRITER_ERRORS = frozenset({
    "harness_not_initialized",
    "consultable_persona_forbidden",
    "tenant_mismatch",
    "tool_experience_outbox_full",
})


class _OutboxCapacityFull(Exception):
    """Internal CAS-abort sentinel when the tool-experience outbox has no delivered slots to prune."""

    def __init__(self, pending_count: int) -> None:
        super().__init__("tool_experience_outbox_full")
        self.pending_count = int(pending_count)


def _record_tool_experience_readback_status(
    *,
    persona_id: str,
    tenant_id: str,
    status: str,
    reason: str | None = None,
    http_status: int | None = None,
    entry_count: int = 0,
    dropped_count: int = 0,
) -> dict[str, Any]:
    """Record bounded, secret-free machine diagnostics for the latest readback attempt."""
    clean_persona = str(persona_id or "").strip()
    clean_tenant = str(tenant_id or "").strip()
    record: dict[str, Any] = {
        "status": str(status or "unavailable"),
        "reason": _sanitize_text(reason, max_chars=120) if reason else None,
        "http_status": int(http_status) if http_status is not None else None,
        "entry_count": int(entry_count),
        "persona_id": clean_persona,
        "tenant_id": clean_tenant,
    }
    if int(dropped_count) > 0:
        record["dropped_count"] = int(dropped_count)
    if clean_persona and clean_tenant:
        key = (clean_tenant, clean_persona)
        with _LAST_READBACK_LOCK:
            if key in _LAST_READBACK_STATUS:
                del _LAST_READBACK_STATUS[key]
            elif len(_LAST_READBACK_STATUS) >= MAX_READBACK_STATUS_CACHE_ENTRIES:
                oldest_key = next(iter(_LAST_READBACK_STATUS))
                _LAST_READBACK_STATUS.pop(oldest_key, None)
            _LAST_READBACK_STATUS[key] = dict(record)
    return record


def get_last_tool_experience_readback_status(
    *,
    persona_id: str,
    tenant_id: str,
) -> dict[str, Any] | None:
    """Return a shallow copy of the latest recorded readback status for (tenant_id, persona_id)."""
    key = (str(tenant_id or "").strip(), str(persona_id or "").strip())
    with _LAST_READBACK_LOCK:
        stored = _LAST_READBACK_STATUS.get(key)
        return dict(stored) if stored is not None else None


def clear_last_tool_experience_readback_status(
    *,
    persona_id: str,
    tenant_id: str,
) -> None:
    """Clear any prior readback status so stale diagnostics never leak across cycles."""
    key = (str(tenant_id or "").strip(), str(persona_id or "").strip())
    with _LAST_READBACK_LOCK:
        _LAST_READBACK_STATUS.pop(key, None)

_SIMULATION_PRODUCER_TOKENS = ("sim", "mock", "fixture", "stub", "synthetic", "fake")
_EXPERIENCE_PROMPT_TIP = (
    "Check whether tool_version, profile_revision, applicable_data, and confounders still match "
    "before relying on this experience; re-read persona_capability_snapshot if version or grant changed."
)


def tool_experience_projection_enabled() -> bool:
    """Rollback switch: disabling stops new tool-experience writes & OODA injection while keeping readback."""
    raw = os.getenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class ToolExperienceError(ValueError):
    """Fail-closed domain error with explicit HTTP status and machine reason."""

    def __init__(
        self,
        reason: str,
        status_code: int = 422,
        detail: str = "",
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or reason)
        self.reason = str(reason or "tool_experience_error").strip()
        self.status_code = int(status_code)
        self.detail = str(detail or self.reason)
        self.extra = dict(extra or {})


def _utc_now(now_fn: Callable[[], datetime] | None = None) -> datetime:
    dt = (now_fn or (lambda: datetime.now(timezone.utc)))()
    return dt.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _stable_digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_simulated_receipt(receipt: Mapping[str, Any]) -> bool:
    if receipt.get("is_simulation") is True or receipt.get("simulated") is True:
        return True
    src_kind = str(receipt.get("source_kind") or "").strip().lower()
    if src_kind in {"simulation", "mock", "fixture", "stub"}:
        return True
    producer = str(receipt.get("producer") or "").strip().lower()
    if any(tok in producer.split("-") or tok in producer.split("_") or producer.startswith(tok + ":") for tok in _SIMULATION_PRODUCER_TOKENS):
        return True
    cost = receipt.get("cost") if isinstance(receipt.get("cost"), Mapping) else {}
    cost_src = str(cost.get("source") or "").strip().lower()
    if cost_src in {"simulation", "mock", "fixture", "stub"}:
        return True
    return False


def _canonical_tool_id(tool_id: str, synonym_map: Mapping[str, str] | None = None) -> str:
    clean = _sanitize_text(tool_id, max_chars=120)
    if not clean:
        return ""
    if synonym_map:
        mapped = synonym_map.get(clean) or synonym_map.get(clean.lower())
        if mapped:
            return _sanitize_text(mapped, max_chars=120)
    return clean


def _extract_data_provider(receipt: Mapping[str, Any], data_provider_map: Mapping[str, str] | None = None) -> str:
    explicit = _sanitize_text(receipt.get("data_provider") or "", max_chars=120)
    if explicit and explicit != "unknown":
        return explicit
    tool = _sanitize_text(receipt.get("effective_tool") or receipt.get("tool") or "", max_chars=120)
    if data_provider_map and tool in data_provider_map:
        return _sanitize_text(data_provider_map[tool], max_chars=120)
    server_id = _sanitize_text(receipt.get("server_id") or "", max_chars=120)
    if server_id and server_id != "unknown":
        return server_id
    return "unknown"


def _compute_latency_summary(durations_ms: Sequence[int]) -> dict[str, Any]:
    vals = sorted(int(v) for v in durations_ms if isinstance(v, int) and not isinstance(v, bool) and v >= 0)
    if not vals:
        return {
            "measured_attempts": 0,
            "min_ms": "unknown",
            "median_ms": "unknown",
            "mean_ms": "unknown",
            "p95_ms": "unknown",
            "max_ms": "unknown",
        }
    p95_idx = min(len(vals) - 1, max(0, math.ceil(0.95 * len(vals)) - 1))
    return {
        "measured_attempts": len(vals),
        "min_ms": vals[0],
        "median_ms": round(float(statistics.median(vals)), 2),
        "mean_ms": round(float(sum(vals) / len(vals)), 2),
        "p95_ms": vals[p95_idx],
        "max_ms": vals[-1],
    }


def _clean_applicable_data(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {"scope": "unspecified"}
    violations = _scan_forbidden_privacy_keys(raw)
    if violations:
        raise ToolExperienceError(
            "privacy_violation_forbidden_field",
            403,
            f"applicable_data contains forbidden field(s): {', '.join(violations[:5])}",
        )
    out: dict[str, Any] = {}
    for key in ("market", "universe", "timeframe", "data_provider", "point_in_time", "scope"):
        val = raw.get(key)
        if val is not None and str(val).strip():
            out[key] = _sanitize_text(val, max_chars=120)
    if isinstance(raw.get("dataset_refs"), list):
        out["dataset_refs"] = [
            _sanitize_text(x, max_chars=160)
            for x in raw["dataset_refs"][:8]
            if str(x or "").strip()
        ]
    if isinstance(raw.get("symbols"), list):
        out["symbols"] = [
            _sanitize_text(x, max_chars=32)
            for x in raw["symbols"][:16]
            if str(x or "").strip()
        ]
    return out or {"scope": "unspecified"}


def _clean_source_refs(refs: Sequence[Any]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for ref in refs:
        s = _sanitize_text(ref, max_chars=180)
        if s and s not in seen:
            seen.add(s)
            cleaned.append(s)
            if len(cleaned) >= MAX_EXPERIENCE_SOURCE_REFS:
                break
    return cleaned


def consolidate_tool_measurements_for_experience(
    *,
    persona_id: str,
    tenant_id: str,
    hypothesis_class: str,
    target_tool: str,
    receipts: Sequence[Mapping[str, Any]],
    replay_receipts: Sequence[Mapping[str, Any]] = (),
    applicable_data: Mapping[str, Any] | None = None,
    synonym_map: Mapping[str, str] | None = None,
    data_provider_map: Mapping[str, str] | None = None,
    market_regime_context: Mapping[str, Any] | None = None,
    cycle_ids: Sequence[str] = (),
    supersedes: Sequence[str] = (),
    harness_version: int | None = None,
    min_real_works: int = MIN_REAL_WORKS_FOR_EXPERIENCE,
    ttl_days: int = DEFAULT_EXPERIENCE_TTL_DAYS,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Consolidate P3-A receipts into a persona-private tool experience or hold observation.

    Pre-consolidation hygiene enforced before forming any experience:
    1. Rejects forbidden privacy keys and unverified natural-language/self-report receipts.
    2. Separates simulation/fixture receipts from real owner receipts; simulation-only
       data is held as a non-canonical observation waiting for genuine evidence.
    3. Canonicalizes synonym tools onto one canonical ``tool_id`` without double-counting.
    4. Collapses same-work retries (via ``work_ref`` + ``attempt_id``) so work-level
       success/failure counts are never inflated by retry storms.
    5. Detects shared data-provider outages and adverse-market confounders across ALL
       tools observed in the same window so shared failures are never misattributed to
       one tool.
    6. Enforces minimum real sample size (``min_real_works``); insufficient samples
       stay in ``observation_held`` waiting for the next cycle.
    """
    clean_persona = _sanitize_text(persona_id, max_chars=120)
    clean_tenant = _sanitize_text(tenant_id, max_chars=120)
    clean_hyp = _sanitize_text(hypothesis_class, max_chars=120)
    canonical_target = _canonical_tool_id(target_tool, synonym_map)
    if not clean_persona or not clean_tenant or not clean_hyp or not canonical_target:
        raise ToolExperienceError(
            "experience_identity_incomplete",
            422,
            "persona_id, tenant_id, hypothesis_class, and target_tool are required",
        )
    min_works = max(1, int(min_real_works))
    clean_data = _clean_applicable_data(applicable_data)

    # Validate provenance, privacy, and tenant/persona scoping on all supplied receipts.
    real_all_receipts: list[dict[str, Any]] = []
    simulated_count = 0
    for raw in receipts:
        if not isinstance(raw, Mapping):
            raise ToolExperienceError("invalid_receipt", 422, "each receipt must be an object")
        violations = _scan_forbidden_privacy_keys(raw)
        if violations:
            raise ToolExperienceError(
                "privacy_violation_forbidden_field",
                403,
                f"receipt contains forbidden raw/secret field(s): {', '.join(violations[:5])}",
            )
        if str(raw.get("tenant_id") or "").strip() != clean_tenant:
            raise ToolExperienceError("tenant_mismatch", 403, "receipt tenant_id mismatch")
        if str(raw.get("persona_id") or "").strip() != clean_persona:
            raise ToolExperienceError("persona_mismatch", 403, "receipt persona_id mismatch")
        src_kind = str(raw.get("source_kind") or "").strip().lower()
        if src_kind in FORBIDDEN_RECEIPT_SOURCE_KINDS:
            raise ToolExperienceError(
                "unverified_receipt_provenance",
                403,
                f"natural-language/self-report receipt source_kind {src_kind!r} is forbidden",
            )
        if _is_simulated_receipt(raw):
            simulated_count += 1
            continue
        if src_kind not in VERIFIED_RECEIPT_SOURCE_KINDS:
            raise ToolExperienceError(
                "unverified_receipt_provenance",
                403,
                f"receipt source_kind must be a verified owner receipt kind, got {src_kind!r}",
            )
        real_all_receipts.append(dict(raw))

    # Build cross-tool work map over ALL real receipts in this window to detect shared confounders.
    all_works_by_tool: dict[str, dict[str, list[dict[str, Any]]]] = {}
    work_providers: dict[str, set[str]] = {}
    for rec in real_all_receipts:
        ctool = _canonical_tool_id(str(rec.get("effective_tool") or rec.get("tool") or ""), synonym_map)
        wref = _sanitize_text(rec.get("work_ref") or "", max_chars=200)
        if not ctool or not wref:
            continue
        all_works_by_tool.setdefault(ctool, {}).setdefault(wref, []).append(rec)
        prov = _extract_data_provider(rec, data_provider_map)
        if prov != "unknown":
            work_providers.setdefault(wref, set()).add(prov)

    # Filter receipts belonging to canonical_target (including its synonyms!).
    target_receipts: list[dict[str, Any]] = []
    synonym_tools_seen: list[str] = []
    for rec in real_all_receipts:
        raw_tool = _sanitize_text(rec.get("effective_tool") or rec.get("tool") or "", max_chars=120)
        ctool = _canonical_tool_id(raw_tool, synonym_map)
        if ctool != canonical_target:
            continue
        if raw_tool != canonical_target and raw_tool not in synonym_tools_seen:
            synonym_tools_seen.append(raw_tool)
        target_receipts.append(rec)

    if not target_receipts:
        reason = "simulation_only_wait_real_evidence" if simulated_count > 0 else "no_verified_real_receipts"
        return {
            "status": "observation_held",
            "reason": reason,
            "write_eligible": False,
            "eligible_for_preference_promotion": False,
            "persona_id": clean_persona,
            "tenant_id": clean_tenant,
            "hypothesis_class": clean_hyp,
            "tool_id": canonical_target,
            "real_work_count": 0,
            "simulated_receipt_count": simulated_count,
            "min_real_works": min_works,
            "tool_experience": None,
            "writeback_payload": None,
        }

    # Collapse same-work retries using P3-A's deterministic work-summary engine.
    target_by_work: dict[str, list[dict[str, Any]]] = {}
    for rec in target_receipts:
        wref = _sanitize_text(rec.get("work_ref") or "", max_chars=200)
        if wref:
            target_by_work.setdefault(wref, []).append(rec)

    work_summaries = {
        wref: _recompute_work_summary(wref, recs, replay_receipts)
        for wref, recs in sorted(target_by_work.items())
    }
    real_work_count = len(work_summaries)

    if real_work_count < min_works:
        return {
            "status": "observation_held",
            "reason": "insufficient_real_samples",
            "write_eligible": False,
            "eligible_for_preference_promotion": False,
            "persona_id": clean_persona,
            "tenant_id": clean_tenant,
            "hypothesis_class": clean_hyp,
            "tool_id": canonical_target,
            "real_work_count": real_work_count,
            "simulated_receipt_count": simulated_count,
            "min_real_works": min_works,
            "work_refs": sorted(work_summaries),
            "tool_experience": None,
            "writeback_payload": None,
        }

    # Aggregate work-level outcomes, attempts/retries, costs, latencies, replay & quality distributions.
    success_count = 0
    failure_count = 0
    pending_count = 0
    attempt_count = 0
    retry_count = 0
    outcome_breakdown: dict[str, int] = {}
    strategy_alpha_breakdown: dict[str, int] = {}
    replay_distribution: dict[str, int] = {"verified": 0, "diverged": 0, "pending": 0, "unavailable": 0}
    quality_distribution: dict[str, int] = {"pass": 0, "fail": 0, "incomplete": 0}
    quality_missing_dims: dict[str, int] = {}

    metered_totals: dict[str, float] = {}
    metered_cost_attempts = 0
    zero_with_source_attempts = 0
    unknown_cost_attempts = 0
    cost_units: list[str] = []
    cost_sources: list[str] = []

    durations_ms: list[int] = []
    tool_versions: list[str] = []
    profile_revisions: list[str] = []
    timestamps: list[str] = []
    source_refs_raw: list[str] = []
    target_providers: set[str] = set()

    for wref, wsum in work_summaries.items():
        w_out = str(wsum.get("work_outcome") or "pending")
        outcome_breakdown[w_out] = outcome_breakdown.get(w_out, 0) + 1
        if w_out == "success":
            success_count += 1
        elif w_out in FAILURE_OUTCOME_CATEGORIES:
            failure_count += 1
        else:
            pending_count += 1

        attempt_count += int(wsum.get("attempt_count") or 0)
        retry_count += int(wsum.get("retry_count") or 0)

        alpha_st = str(wsum.get("strategy_alpha_status") or "not_applicable")
        strategy_alpha_breakdown[alpha_st] = strategy_alpha_breakdown.get(alpha_st, 0) + 1

        repro = str(wsum.get("reproducibility_status") or "unavailable")
        if repro not in replay_distribution:
            repro = "unavailable"
        replay_distribution[repro] += 1

        q_status = str(wsum.get("evidence_quality_status") or "incomplete")
        if q_status not in quality_distribution:
            q_status = "incomplete"
        quality_distribution[q_status] += 1
        for dim in wsum.get("evidence_quality_missing_dimensions") or []:
            quality_missing_dims[str(dim)] = quality_missing_dims.get(str(dim), 0) + 1

        csum = wsum.get("cost_summary") or {}
        for curr, val in (csum.get("owner_metered_totals_by_currency") or {}).items():
            metered_totals[str(curr)] = round(metered_totals.get(str(curr), 0.0) + float(val), 8)
        metered_cost_attempts += int(csum.get("metered_cost_attempts") or 0)
        zero_with_source_attempts += int(csum.get("zero_with_source_attempts") or 0)
        unknown_cost_attempts += int(csum.get("unknown_cost_attempts") or 0)
        for u in csum.get("units") or []:
            if u != "unknown" and u not in cost_units:
                cost_units.append(str(u))
        for s in csum.get("sources") or []:
            if s != "unknown" and s not in cost_sources:
                cost_sources.append(str(s))

        for tv in wsum.get("tool_versions") or []:
            if tv not in tool_versions:
                tool_versions.append(str(tv))
        prev = str(wsum.get("profile_revision") or "unknown")
        if prev not in profile_revisions:
            profile_revisions.append(prev)

        source_refs_raw.append(f"work:{wref}")
        if wsum.get("latest_replay_receipt_ref"):
            source_refs_raw.append(str(wsum["latest_replay_receipt_ref"]))
        target_providers.update(work_providers.get(wref, set()))

    for rec in target_receipts:
        timing = rec.get("timing") if isinstance(rec.get("timing"), Mapping) else {}
        dur = timing.get("monotonic_duration_ms")
        if isinstance(dur, int) and not isinstance(dur, bool) and dur >= 0:
            durations_ms.append(dur)
        for ts_key in ("started_at", "completed_at"):
            ts = str(timing.get(ts_key) or "").strip()
            if ts:
                timestamps.append(ts)
        rec_at = str(rec.get("recorded_at") or "").strip()
        if rec_at:
            timestamps.append(rec_at)
        for aref in rec.get("artifact_refs") or []:
            source_refs_raw.append(str(aref))
        if rec.get("receipt_digest"):
            source_refs_raw.append(f"receipt:{rec['source_event_id']}")

    # Cross-tool confounder detection in the same observation window.
    confounders: list[dict[str, Any]] = []
    other_tools_failed: list[str] = []
    shared_provider_failed_tools: dict[str, list[str]] = {}
    for other_tool, other_works in sorted(all_works_by_tool.items()):
        if other_tool == canonical_target:
            continue
        other_failed = False
        other_failed_providers: set[str] = set()
        for owref, orecs in other_works.items():
            osum = _recompute_work_summary(owref, orecs, replay_receipts)
            if str(osum.get("work_outcome") or "") in FAILURE_OUTCOME_CATEGORIES:
                other_failed = True
                other_failed_providers.update(work_providers.get(owref, set()))
        if other_failed:
            other_tools_failed.append(other_tool)
            for prov in sorted(other_failed_providers & target_providers):
                shared_provider_failed_tools.setdefault(prov, [canonical_target]).append(other_tool)

    has_shared_outage = bool(failure_count > 0 and shared_provider_failed_tools)
    if has_shared_outage:
        confounders.append({
            "kind": "same_data_provider_outage",
            "detail": (
                "Multiple tools sharing the same data provider failed in this observation window; "
                "do not misattribute provider outage to a single tool."
            ),
            "providers": sorted(shared_provider_failed_tools),
            "affected_tools": sorted({t for tools in shared_provider_failed_tools.values() for t in tools}),
        })

    regime_ctx = dict(market_regime_context or {})
    adverse_regime = bool(
        regime_ctx.get("adverse_market")
        or regime_ctx.get("shared_outage")
        or str(regime_ctx.get("regime") or "").strip().lower() in {
            "adverse_market",
            "bad_market",
            "volatility_shock",
            "market_disruption",
            "provider_outage",
        }
    )
    has_shared_env_confounder = bool(failure_count > 0 and (adverse_regime or (other_tools_failed and success_count == 0)))
    if has_shared_env_confounder:
        confounders.append({
            "kind": "shared_market_or_environment_confounder",
            "detail": _sanitize_text(
                regime_ctx.get("reason")
                or "Both target and peer tools failed under shared adverse market/environment conditions.",
                max_chars=200,
            ),
            "regime": _sanitize_text(regime_ctx.get("regime") or "adverse_shared_window", max_chars=80),
            "peer_failed_tools": other_tools_failed[:8],
        })

    if synonym_tools_seen:
        confounders.append({
            "kind": "synonym_tools_consolidated",
            "detail": "Alias/synonym tool identifiers were consolidated onto the canonical tool_id.",
            "synonym_tools": sorted(synonym_tools_seen),
        })
    if retry_count > 0:
        confounders.append({
            "kind": "retries_collapsed_to_works",
            "detail": f"{retry_count} retry attempt(s) collapsed into {real_work_count} distinct work(s).",
            "retry_count": retry_count,
            "work_count": real_work_count,
        })
    if len(tool_versions) > 1:
        confounders.append({
            "kind": "mixed_tool_versions",
            "detail": "Receipts span multiple tool versions; verify active version before acting.",
            "tool_versions": tool_versions,
        })
    if len(profile_revisions) > 1:
        confounders.append({
            "kind": "mixed_profile_revisions",
            "detail": "Receipts span multiple profile revisions; re-read P0 capability snapshot.",
            "profile_revisions": profile_revisions,
        })
    if unknown_cost_attempts > 0:
        confounders.append({
            "kind": "unknown_cost_present",
            "detail": f"{unknown_cost_attempts} attempt(s) lacked owner-metered cost.",
        })
    if replay_distribution["diverged"] > 0:
        confounders.append({
            "kind": "reproducibility_diverged",
            "detail": f"{replay_distribution['diverged']} work(s) diverged under independent replay.",
        })
    if quality_distribution["fail"] > 0 or quality_distribution["incomplete"] > 0:
        confounders.append({
            "kind": "evidence_quality_incomplete_or_failed",
            "detail": (
                f"quality pass={quality_distribution['pass']}, "
                f"fail={quality_distribution['fail']}, incomplete={quality_distribution['incomplete']}."
            ),
        })
    if simulated_count > 0:
        confounders.append({
            "kind": "simulated_receipts_excluded",
            "detail": f"{simulated_count} simulated/fixture receipt(s) excluded from canonical counts.",
        })

    # Determine outcome and recommendation conservatively (fail-closed against confounders).
    blocking_confounder = has_shared_outage or has_shared_env_confounder or len(tool_versions) > 1 or replay_distribution["diverged"] > 0
    if blocking_confounder:
        outcome = "confounded"
        recommendation = "hold_confounded_wait_next_cycle"
        eligible_for_promotion = False
    elif failure_count > 0 and success_count == 0:
        outcome = "hurt"
        recommendation = "consider_authorized_alternative_after_snapshot_check"
        eligible_for_promotion = True
    elif success_count > 0 and failure_count == 0 and pending_count == 0:
        outcome = "helped"
        recommendation = "retain_current_tool"
        eligible_for_promotion = True
    else:
        outcome = "no_effect"
        recommendation = "retest_after_version_or_grant_check"
        eligible_for_promotion = False

    now_dt = _utc_now(now_fn)
    sorted_ts = sorted(timestamps)
    obs_window = {
        "start_at": sorted_ts[0] if sorted_ts else _iso_utc(now_dt),
        "end_at": sorted_ts[-1] if sorted_ts else _iso_utc(now_dt),
        "cycle_ids": [_sanitize_text(c, max_chars=120) for c in cycle_ids if str(c or "").strip()][:16],
    }
    primary_version = tool_versions[-1] if tool_versions else "unknown"
    primary_profile_rev = profile_revisions[-1] if profile_revisions else "unknown"
    source_refs = _clean_source_refs(source_refs_raw)
    if not source_refs:
        source_refs = [f"work:{w}" for w in sorted(work_summaries)[:MAX_EXPERIENCE_SOURCE_REFS]]

    latency_summary = _compute_latency_summary(durations_ms)
    cost_summary = {
        "owner_metered_totals_by_currency": metered_totals,
        "metered_cost_attempts": metered_cost_attempts,
        "zero_with_source_attempts": zero_with_source_attempts,
        "unknown_cost_attempts": unknown_cost_attempts,
        "units": cost_units or ["unknown"],
        "sources": cost_sources or ["unknown"],
    }

    tool_experience: dict[str, Any] = {
        "schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION,
        "hypothesis_class": clean_hyp,
        "tool_id": canonical_target,
        "synonym_tools": sorted(synonym_tools_seen),
        "tool_version": primary_version,
        "tool_versions_observed": tool_versions,
        "profile_revision": primary_profile_rev,
        "applicable_data": clean_data,
        "observation_window": obs_window,
        "work_count": real_work_count,
        "success_count": success_count,
        "failure_count": failure_count,
        "pending_count": pending_count,
        "attempt_count": attempt_count,
        "retry_count": retry_count,
        "outcome_breakdown": outcome_breakdown,
        "strategy_alpha_breakdown": strategy_alpha_breakdown,
        "cost_summary": cost_summary,
        "latency_summary": latency_summary,
        "replay_distribution": replay_distribution,
        "quality_distribution": {
            **quality_distribution,
            "missing_dimensions": quality_missing_dims,
        },
        "confounders": confounders,
        "sample_sufficiency": {
            "status": "sufficient",
            "real_work_count": real_work_count,
            "min_real_works": min_works,
            "simulated_receipts_excluded": simulated_count,
        },
        "outcome": outcome,
        "recommendation": recommendation,
        "eligible_for_preference_promotion": eligible_for_promotion,
        "requires_harness_adoption": True,
        "source_refs": source_refs,
    }

    # Deterministic idempotent source_event_id keyed by scope + works + version.
    event_seed = {
        "tenant_id": clean_tenant,
        "persona_id": clean_persona,
        "hypothesis_class": clean_hyp,
        "tool_id": canonical_target,
        "tool_version": primary_version,
        "applicable_data": clean_data,
        "work_refs": sorted(work_summaries),
    }
    source_event_id = "tool-exp-" + _stable_digest(event_seed)[:32]

    confounder_kinds = [str(c.get("kind") or "") for c in confounders if c.get("kind")]
    cue = _sanitize_text(
        f"Tool usage [{clean_hyp}] {canonical_target}@{primary_version} (profile={primary_profile_rev})",
        max_chars=200,
    )
    if outcome == "confounded":
        lesson = (
            f"Confounded ({', '.join(confounder_kinds[:3])}): {success_count}/{real_work_count} works succeeded. "
            f"Hold preference change and verify shared provider/regime and P0 snapshot before switching."
        )
    elif outcome == "hurt":
        lesson = (
            f"{canonical_target}@{primary_version} failed {failure_count}/{real_work_count} works "
            f"({outcome_breakdown}). Verify whether data scope and version match; if unchanged, consider "
            f"another authorized tool after re-checking P0 snapshot."
        )
    elif outcome == "helped":
        lesson = (
            f"{canonical_target}@{primary_version} succeeded {success_count}/{real_work_count} works "
            f"(median_ms={latency_summary['median_ms']}, replay_verified={replay_distribution['verified']}). "
            f"Retain under matching data scope and P0 snapshot."
        )
    else:
        lesson = (
            f"Mixed/pending results for {canonical_target}@{primary_version}: "
            f"{success_count} succeeded, {failure_count} failed across {real_work_count} works. "
            f"Re-test after checking version and P0 snapshot."
        )
    lesson = _sanitize_text(lesson, max_chars=360)
    summary = _sanitize_text(f"{cue}: {outcome} -> {recommendation}. {lesson}", max_chars=MAX_EXPERIENCE_SUMMARY_CHARS)

    confidence = 0.45 if outcome == "confounded" else (0.85 if replay_distribution["verified"] > 0 and quality_distribution["pass"] > 0 else 0.7)
    expires_at = _iso_utc(now_dt + timedelta(days=max(1, int(ttl_days))))

    writeback_payload: dict[str, Any] = {
        "source_event_type": "harness_experience",
        "source_event_id": source_event_id,
        "tenant_id": clean_tenant,
        "write_authority": "persona-svc",
        "sponsor_persona_id": clean_persona,
        "contributing_persona_ids": [clean_persona],
        "relevance_scope": "persona_private",
        "persona_only": True,
        "experience_kind": TOOL_EXPERIENCE_KIND,
        "cue": cue,
        "lesson": lesson,
        "summary": summary,
        "outcome": outcome,
        "confidence": confidence,
        "evidence_refs": source_refs,
        "dataset_refs": list(clean_data.get("dataset_refs") or []),
        "expires_at": expires_at,
        "supersedes": [_sanitize_text(s, max_chars=160) for s in supersedes if str(s or "").strip()][:8],
        "trace_id": f"p3b://{clean_persona}/{source_event_id}",
        "tool_experience": tool_experience,
        "tags": [
            "harness_experience",
            TOOL_EXPERIENCE_KIND,
            f"tool:{canonical_target}",
            f"hypothesis:{clean_hyp}",
            f"outcome:{outcome}",
        ],
    }
    if harness_version is not None:
        writeback_payload["harness_version"] = int(harness_version)

    return {
        "status": "ready",
        "reason": "consolidated_from_verified_owner_measurements",
        "write_eligible": True,
        "eligible_for_preference_promotion": eligible_for_promotion,
        "source_event_id": source_event_id,
        "persona_id": clean_persona,
        "tenant_id": clean_tenant,
        "hypothesis_class": clean_hyp,
        "tool_id": canonical_target,
        "real_work_count": real_work_count,
        "simulated_receipt_count": simulated_count,
        "outcome": outcome,
        "recommendation": recommendation,
        "confounders": confounders,
        "tool_experience": tool_experience,
        "writeback_payload": writeback_payload,
    }


def _tool_experience_outbox_keys(outbox: Mapping[str, Any]) -> list[str]:
    return [
        k for k, v in outbox.items()
        if isinstance(v, Mapping)
        and v.get("kind") == "memory"
        and isinstance(v.get("payload"), Mapping)
        and v["payload"].get("experience_kind") == TOOL_EXPERIENCE_KIND
    ]


def _pending_tool_experience_eids(
    outbox: Mapping[str, Any] | None,
    *,
    persona_id: str,
    tenant_id: str,
    tool_id: str | None = None,
) -> list[str]:
    if not isinstance(outbox, Mapping):
        return []
    clean_tool = str(tool_id or "").strip() if tool_id is not None else ""
    pending: list[str] = []
    for k in _tool_experience_outbox_keys(outbox):
        row = outbox[k]
        if row.get("status") == "delivered":
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
        if payload.get("tenant_id") != tenant_id or payload.get("sponsor_persona_id") != persona_id:
            continue
        if clean_tool:
            te = payload.get("tool_experience") if isinstance(payload.get("tool_experience"), Mapping) else {}
            if str(te.get("tool_id") or "").strip() != clean_tool:
                continue
        pending.append(k)
    return pending


def _pending_tool_experience_tool_ids(
    outbox: Mapping[str, Any] | None,
    *,
    persona_id: str,
    tenant_id: str,
) -> set[str]:
    if not isinstance(outbox, Mapping):
        return set()
    tool_ids: set[str] = set()
    for k in _tool_experience_outbox_keys(outbox):
        row = outbox[k]
        if row.get("status") == "delivered":
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
        if payload.get("tenant_id") != tenant_id or payload.get("sponsor_persona_id") != persona_id:
            continue
        te = payload.get("tool_experience") if isinstance(payload.get("tool_experience"), Mapping) else {}
        tid = str(te.get("tool_id") or "").strip()
        if tid:
            tool_ids.add(tid)
    return tool_ids


def _has_pending_tool_experience(
    outbox: Mapping[str, Any] | None,
    *,
    persona_id: str,
    tenant_id: str,
    tool_id: str | None = None,
) -> bool:
    return bool(
        _pending_tool_experience_eids(
            outbox,
            persona_id=persona_id,
            tenant_id=tenant_id,
            tool_id=tool_id,
        )
    )


def _compact_delivered_ledger_entry(eid: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """Extract compact canonical metadata for durable post-eviction dedup and outcome replay."""
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    te = payload.get("tool_experience") if isinstance(payload.get("tool_experience"), Mapping) else {}
    sample_suff = te.get("sample_sufficiency") if isinstance(te.get("sample_sufficiency"), Mapping) else {}
    entry: dict[str, Any] = {
        "source_event_id": str(payload.get("source_event_id") or eid),
        "tenant_id": payload.get("tenant_id"),
        "persona_id": payload.get("sponsor_persona_id"),
        "tool_id": te.get("tool_id"),
        "hypothesis_class": te.get("hypothesis_class"),
        "outcome": te.get("outcome") if "outcome" in te else payload.get("outcome"),
        "recommendation": te.get("recommendation"),
        "confounders": copy.deepcopy(te.get("confounders")) if isinstance(te.get("confounders"), list) else [],
        "eligible_for_preference_promotion": te.get("eligible_for_preference_promotion"),
        "confidence": payload.get("confidence"),
        "cue": payload.get("cue"),
        "lesson": payload.get("lesson"),
        "summary": payload.get("summary"),
        "tags": list(payload.get("tags") or []),
        "expires_at": payload.get("expires_at"),
        "work_count": te.get("work_count"),
        "simulated_receipts_excluded": sample_suff.get("simulated_receipts_excluded"),
        "receipt": copy.deepcopy(row.get("receipt")),
    }
    if "harness_version" in payload:
        entry["harness_version"] = payload.get("harness_version")
    return entry


def _archive_delivered_tool_experience(
    delivered_ledger: dict[str, Any],
    eid: str,
    row: Mapping[str, Any],
    *,
    max_entries: int = MAX_TOOL_EXPERIENCE_DELIVERED_LEDGER_ENTRIES,
) -> dict[str, Any]:
    """Archive a delivered tool-experience outbox row with true FIFO retention across sort_keys reloads."""
    if not isinstance(row, Mapping) or row.get("status") != "delivered":
        return delivered_ledger
    cap = max(1, int(max_entries))
    next_seq = (
        max(
            (int(v.get("archived_seq") or 0) for v in delivered_ledger.values() if isinstance(v, Mapping)),
            default=0,
        )
        + 1
    )
    entry = _compact_delivered_ledger_entry(eid, row)
    entry["archived_seq"] = next_seq
    delivered_ledger.pop(eid, None)
    delivered_ledger[eid] = entry
    while len(delivered_ledger) > cap:
        oldest_key = min(
            delivered_ledger,
            key=lambda k: (
                int(delivered_ledger[k].get("archived_seq") or 0)
                if isinstance(delivered_ledger[k], Mapping)
                else 0,
                k,
            ),
        )
        delivered_ledger.pop(oldest_key, None)
    return delivered_ledger


def _delivered_ledger_match(
    ledger: Any,
    eid: str | None,
    *,
    persona_id: str,
    tenant_id: str,
) -> Mapping[str, Any] | None:
    """Return matching compact delivered ledger entry for (eid, persona_id, tenant_id), or None."""
    if not eid or not isinstance(ledger, Mapping):
        return None
    entry = ledger.get(eid)
    if not isinstance(entry, Mapping):
        return None
    rec_tenant = entry.get("tenant_id")
    rec_persona = entry.get("persona_id")
    if rec_tenant is not None and rec_tenant != tenant_id:
        return None
    if rec_persona is not None and rec_persona != persona_id:
        return None
    return entry


def _canonical_result_from_delivered_ledger(
    consolidated: Mapping[str, Any],
    ledger_entry: Mapping[str, Any],
) -> dict[str, Any]:
    """Overlay canonical archived fields so post-eviction/restart replays never drift from Memory."""
    out = copy.deepcopy(dict(consolidated))
    payload = out.get("writeback_payload")
    payload_copy = copy.deepcopy(dict(payload)) if isinstance(payload, Mapping) else {}
    te = payload_copy.get("tool_experience")
    if not isinstance(te, Mapping):
        te = out.get("tool_experience")
    te_copy = copy.deepcopy(dict(te)) if isinstance(te, Mapping) else {}

    eid = ledger_entry.get("source_event_id")
    if eid:
        out["source_event_id"] = eid
        payload_copy["source_event_id"] = eid
    if ledger_entry.get("persona_id"):
        out["persona_id"] = ledger_entry["persona_id"]
        payload_copy["sponsor_persona_id"] = ledger_entry["persona_id"]
    if ledger_entry.get("tenant_id"):
        out["tenant_id"] = ledger_entry["tenant_id"]
        payload_copy["tenant_id"] = ledger_entry["tenant_id"]
    if ledger_entry.get("hypothesis_class"):
        out["hypothesis_class"] = ledger_entry["hypothesis_class"]
        te_copy["hypothesis_class"] = ledger_entry["hypothesis_class"]
    if ledger_entry.get("tool_id"):
        out["tool_id"] = ledger_entry["tool_id"]
        te_copy["tool_id"] = ledger_entry["tool_id"]
    if ledger_entry.get("outcome") is not None:
        out["outcome"] = ledger_entry["outcome"]
        payload_copy["outcome"] = ledger_entry["outcome"]
        te_copy["outcome"] = ledger_entry["outcome"]
    if ledger_entry.get("recommendation") is not None:
        out["recommendation"] = ledger_entry["recommendation"]
        te_copy["recommendation"] = ledger_entry["recommendation"]
    if isinstance(ledger_entry.get("confounders"), list):
        out["confounders"] = copy.deepcopy(ledger_entry["confounders"])
        te_copy["confounders"] = copy.deepcopy(ledger_entry["confounders"])
    if ledger_entry.get("eligible_for_preference_promotion") is not None:
        out["eligible_for_preference_promotion"] = ledger_entry["eligible_for_preference_promotion"]
        te_copy["eligible_for_preference_promotion"] = ledger_entry["eligible_for_preference_promotion"]
    if ledger_entry.get("work_count") is not None:
        out["real_work_count"] = ledger_entry["work_count"]
        te_copy["work_count"] = ledger_entry["work_count"]
    if ledger_entry.get("simulated_receipts_excluded") is not None:
        out["simulated_receipt_count"] = ledger_entry["simulated_receipts_excluded"]
        sample_suff = te_copy.get("sample_sufficiency")
        sample_suff_copy = dict(sample_suff) if isinstance(sample_suff, Mapping) else {}
        sample_suff_copy["simulated_receipts_excluded"] = ledger_entry["simulated_receipts_excluded"]
        te_copy["sample_sufficiency"] = sample_suff_copy
    for pkey in ("confidence", "cue", "lesson", "summary", "expires_at", "harness_version"):
        if pkey in ledger_entry and ledger_entry[pkey] is not None:
            payload_copy[pkey] = copy.deepcopy(ledger_entry[pkey])
    if isinstance(ledger_entry.get("tags"), list):
        payload_copy["tags"] = list(ledger_entry["tags"])
    if te_copy:
        payload_copy["tool_experience"] = te_copy
        out["tool_experience"] = copy.deepcopy(te_copy)
    if payload_copy:
        out["writeback_payload"] = payload_copy
    return out


def _prune_tool_experience_outbox(
    outbox: dict[str, Any],
    *,
    max_entries: int = MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES,
    delivered_ledger: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synchronously bound tool-experience outbox rows without dropping pending rows."""
    tool_keys = _tool_experience_outbox_keys(outbox)
    if len(tool_keys) <= max_entries:
        return outbox
    delivered = sorted(
        (k for k in tool_keys if outbox[k].get("status") == "delivered"),
        key=lambda k: (int(outbox[k].get("queued_seq") or 0), k),
    )
    excess = len(tool_keys) - max_entries
    for key in delivered[:excess]:
        evicted = outbox.pop(key, None)
        if delivered_ledger is not None and isinstance(evicted, Mapping):
            _archive_delivered_tool_experience(delivered_ledger, key, evicted)
    return outbox


def _prune_tool_experience_events(
    events: list[Any],
    *,
    max_entries: int = MAX_TOOL_EXPERIENCE_EVENTS,
) -> list[Any]:
    """Keep only the newest bounded slice of tool_experience_queued events; preserve all other history."""
    cap = max(1, int(max_entries))
    matching = [
        idx
        for idx, ev in enumerate(events)
        if isinstance(ev, Mapping) and ev.get("action") == "tool_experience_queued"
    ]
    if len(matching) <= cap:
        return events
    drop_indices = set(matching[: len(matching) - cap])
    events[:] = [ev for idx, ev in enumerate(events) if idx not in drop_indices]
    return events


def _canonical_result_from_stored_outbox_row(
    consolidated: Mapping[str, Any],
    row: Mapping[str, Any],
) -> dict[str, Any]:
    """Overlay canonical stored outbox payload/outcome so replays and pending retries never drift."""
    out = copy.deepcopy(dict(consolidated))
    stored_payload = row.get("payload")
    if not isinstance(stored_payload, Mapping):
        return out
    payload_copy = copy.deepcopy(dict(stored_payload))
    out["writeback_payload"] = payload_copy
    if payload_copy.get("source_event_id"):
        out["source_event_id"] = payload_copy["source_event_id"]
    if payload_copy.get("sponsor_persona_id"):
        out["persona_id"] = payload_copy["sponsor_persona_id"]
    if payload_copy.get("tenant_id"):
        out["tenant_id"] = payload_copy["tenant_id"]
    if "outcome" in payload_copy:
        out["outcome"] = payload_copy["outcome"]
    stored_te = payload_copy.get("tool_experience")
    if isinstance(stored_te, Mapping):
        out["tool_experience"] = copy.deepcopy(dict(stored_te))
        if "outcome" in stored_te:
            out["outcome"] = stored_te["outcome"]
        if "recommendation" in stored_te:
            out["recommendation"] = stored_te["recommendation"]
        if "confounders" in stored_te:
            out["confounders"] = copy.deepcopy(stored_te["confounders"])
        if "eligible_for_preference_promotion" in stored_te:
            out["eligible_for_preference_promotion"] = stored_te["eligible_for_preference_promotion"]
        if stored_te.get("hypothesis_class"):
            out["hypothesis_class"] = stored_te["hypothesis_class"]
        if stored_te.get("tool_id"):
            out["tool_id"] = stored_te["tool_id"]
        if "work_count" in stored_te:
            out["real_work_count"] = stored_te["work_count"]
        sample_suff = stored_te.get("sample_sufficiency")
        if isinstance(sample_suff, Mapping) and "simulated_receipts_excluded" in sample_suff:
            out["simulated_receipt_count"] = sample_suff["simulated_receipts_excluded"]
    return out


def _tool_experience_utf8_bytes(tool_experience: Mapping[str, Any]) -> int:
    """Measure nested tool_experience using Memory's exact compact UTF-8 serialization contract."""
    cleaned = json.loads(json.dumps(dict(tool_experience), ensure_ascii=False, allow_nan=False))
    return len(
        json.dumps(cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def _validate_tool_experience_memory_contract(payload: Mapping[str, Any]) -> int:
    """Reject oversized or unserializable tool_experience payloads before outbox enqueue."""
    te = payload.get("tool_experience")
    if not isinstance(te, Mapping):
        raise ToolExperienceError(
            "tool_experience_payload_invalid",
            422,
            "writeback_payload.tool_experience must be an object",
        )
    try:
        encoded_bytes = _tool_experience_utf8_bytes(te)
    except (TypeError, ValueError) as exc:
        raise ToolExperienceError(
            "tool_experience_payload_invalid",
            422,
            f"tool_experience failed JSON serialization: {type(exc).__name__}",
        ) from None
    if encoded_bytes > MAX_TOOL_EXPERIENCE_BYTES:
        raise ToolExperienceError(
            "tool_experience_payload_too_large",
            422,
            (
                f"tool_experience serialized size ({encoded_bytes} UTF-8 bytes) exceeds "
                f"Memory limit ({MAX_TOOL_EXPERIENCE_BYTES} UTF-8 bytes); refused before outbox enqueue"
            ),
            extra={
                "encoded_bytes": encoded_bytes,
                "max_bytes": MAX_TOOL_EXPERIENCE_BYTES,
                "source_event_id": str(payload.get("source_event_id") or ""),
                "tool_id": str(te.get("tool_id") or ""),
            },
        )
    return encoded_bytes


class PersistentToolExperienceOwner:
    """Persona-owner façade composing P3-A measurements + Harness outbox + Memory writeback."""

    def __init__(
        self,
        persona_owner: Any,
        harness_owner: Any,
        measurement_owner: PersistentToolMeasurementOwner,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._personas = persona_owner
        self._harness = harness_owner
        self._measurements = measurement_owner
        self._now_fn = now_fn

    def synthesize_and_deliver(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        hypothesis_class: str,
        target_tool: str,
        actor_id: str,
        applicable_data: Mapping[str, Any] | None = None,
        synonym_map: Mapping[str, str] | None = None,
        data_provider_map: Mapping[str, str] | None = None,
        market_regime_context: Mapping[str, Any] | None = None,
        cycle_ids: Sequence[str] = (),
        supersedes: Sequence[str] = (),
        min_real_works: int = MIN_REAL_WORKS_FOR_EXPERIENCE,
        extra_receipts: Sequence[Mapping[str, Any]] = (),
        deliver_now: bool = True,
        retry_existing_pending: bool = True,
    ) -> dict[str, Any]:
        """Consolidate P3-A receipts, queue durable persona-private outbox intent, and deliver to Memory."""
        if not tool_experience_projection_enabled():
            raise ToolExperienceError(
                "tool_experience_projection_disabled",
                503,
                "Tool experience projection is disabled by PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED=false",
            )
        persona = self._personas.get(persona_id)
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            raise ToolExperienceError("tenant_mismatch", 403, "persona tenant scope mismatch")
        if persona.lifecycle_state == "consultable":
            raise ToolExperienceError("consultable_persona_forbidden", 403, "Consultation personas remain deny-all")

        meas = self._measurements.get_measurements(persona_id=persona_id, tenant_id=tenant_id)
        all_receipts = [*list(meas.get("receipts") or []), *[dict(r) for r in extra_receipts]]
        all_replays = list(meas.get("replay_receipts") or [])

        harness_state = self._harness.read(persona_id)
        active_harness_version = (
            harness_state.get("active_version")
            if isinstance(harness_state, Mapping) and isinstance(harness_state.get("active_version"), int)
            else None
        )

        consolidated = consolidate_tool_measurements_for_experience(
            persona_id=persona_id,
            tenant_id=tenant_id,
            hypothesis_class=hypothesis_class,
            target_tool=target_tool,
            receipts=all_receipts,
            replay_receipts=all_replays,
            applicable_data=applicable_data,
            synonym_map=synonym_map,
            data_provider_map=data_provider_map,
            market_regime_context=market_regime_context,
            cycle_ids=cycle_ids,
            supersedes=supersedes,
            harness_version=active_harness_version,
            min_real_works=min_real_works,
            now_fn=self._now_fn,
        )
        existing_outbox = harness_state.get("outbox") if isinstance(harness_state, Mapping) else None
        if not consolidated.get("write_eligible"):
            retry_attempted = False
            if (
                deliver_now
                and retry_existing_pending
                and _has_pending_tool_experience(
                    existing_outbox,
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    tool_id=consolidated["tool_id"],
                )
            ):
                self._harness.adoption.deliver(persona_id, actor_id, max_intents=4)
                retry_attempted = True
            return {
                **consolidated,
                "queued": False,
                "delivery_status": "held",
                "memory_receipt": None,
                "pending_retry_attempted": retry_attempted,
            }

        payload = consolidated["writeback_payload"]
        eid = payload["source_event_id"]

        existing_row = existing_outbox.get(eid) if isinstance(existing_outbox, Mapping) else None
        existing_delivered = (
            harness_state.get(TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY)
            if isinstance(harness_state, Mapping)
            else None
        )
        canonical_row: Mapping[str, Any] | None = None
        if isinstance(existing_row, Mapping):
            if existing_row.get("status") == "delivered":
                retry_attempted = False
                if (
                    deliver_now
                    and retry_existing_pending
                    and _has_pending_tool_experience(
                        existing_outbox,
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        tool_id=consolidated["tool_id"],
                    )
                ):
                    self._harness.adoption.deliver(persona_id, actor_id, max_intents=4)
                    retry_attempted = True
                return {
                    **_canonical_result_from_stored_outbox_row(consolidated, existing_row),
                    "queued": True,
                    "already_present": True,
                    "delivery_status": "delivered",
                    "delivery_error": None,
                    "memory_receipt": copy.deepcopy(existing_row.get("receipt")),
                    "pending_retry_attempted": retry_attempted,
                }
            canonical_row = existing_row
            queue_res: dict[str, Any] = {"queued": True, "already_present": True}
        elif (
            archived_row := _delivered_ledger_match(
                existing_delivered, eid, persona_id=persona_id, tenant_id=tenant_id
            )
        ) is not None:
            retry_attempted = False
            if (
                deliver_now
                and retry_existing_pending
                and _has_pending_tool_experience(
                    existing_outbox,
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    tool_id=consolidated["tool_id"],
                )
            ):
                self._harness.adoption.deliver(persona_id, actor_id, max_intents=4)
                retry_attempted = True
            return {
                **_canonical_result_from_delivered_ledger(consolidated, archived_row),
                "queued": True,
                "already_present": True,
                "delivery_status": "delivered",
                "delivery_error": None,
                "memory_receipt": copy.deepcopy(archived_row.get("receipt")),
                "pending_retry_attempted": retry_attempted,
            }
        else:
            try:
                _validate_tool_experience_memory_contract(payload)
            except ToolExperienceError as exc:
                if (
                    deliver_now
                    and retry_existing_pending
                    and _has_pending_tool_experience(
                        existing_outbox,
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        tool_id=consolidated["tool_id"],
                    )
                ):
                    self._harness.adoption.deliver(persona_id, actor_id, max_intents=4)
                    exc.extra["pending_retry_attempted"] = True
                raise

            def _reduce(p: Any, state: Any) -> tuple[dict[str, Any], dict[str, Any]]:
                if not state:
                    raise ToolExperienceError("harness_not_initialized", 409, "Persona harness must be initialized first")
                outbox = state.setdefault("outbox", {})
                existing = outbox.get(eid)
                if existing is not None:
                    return state, {"queued": True, "already_present": True, "stored_row": copy.deepcopy(existing)}
                archived = _delivered_ledger_match(
                    state.get(TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY),
                    eid,
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                )
                if archived is not None:
                    return state, {
                        "queued": True,
                        "already_present": True,
                        "stored_delivered": copy.deepcopy(archived),
                    }
                tool_keys = _tool_experience_outbox_keys(outbox)
                next_queued_seq = (
                    max(
                        (int(outbox[k].get("queued_seq") or 0) for k in tool_keys if isinstance(outbox.get(k), Mapping)),
                        default=0,
                    )
                    + 1
                )
                if len(tool_keys) >= MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES:
                    need_to_free = len(tool_keys) - (MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES - 1)
                    delivered = sorted(
                        (k for k in tool_keys if outbox[k].get("status") == "delivered"),
                        key=lambda k: (int(outbox[k].get("queued_seq") or 0), k),
                    )
                    if len(delivered) < need_to_free:
                        pending_count = sum(
                            1 for k in tool_keys if outbox[k].get("status") != "delivered"
                        )
                        raise _OutboxCapacityFull(pending_count)
                    delivered_ledger = state.setdefault(TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY, {})
                    for key in delivered[:need_to_free]:
                        evicted = outbox.pop(key, None)
                        if isinstance(evicted, Mapping):
                            _archive_delivered_tool_experience(delivered_ledger, key, evicted)
                _validate_tool_experience_memory_contract(payload)
                outbox[eid] = {
                    "kind": "memory",
                    "payload": copy.deepcopy(payload),
                    "status": "pending",
                    "attempts": 0,
                    "queued_seq": next_queued_seq,
                }
                if len(_tool_experience_outbox_keys(outbox)) > MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES:
                    _prune_tool_experience_outbox(
                        outbox,
                        delivered_ledger=state.setdefault(TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY, {}),
                    )
                self._harness._event(
                    state,
                    "tool_experience_queued",
                    actor_id,
                    source_event_id=eid,
                    tool_id=consolidated["tool_id"],
                    outcome=consolidated["outcome"],
                )
                _prune_tool_experience_events(state.setdefault("events", []))
                return state, {"queued": True, "already_present": False}

            try:
                queue_res = self._harness._mutate(persona_id, actor_id, _reduce, paper_only=False)
            except _OutboxCapacityFull as full_exc:
                if not deliver_now:
                    raise ToolExperienceError(
                        "tool_experience_outbox_full",
                        503,
                        f"Tool experience outbox is at capacity ({MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES} undelivered entries); pending rows preserved until Memory delivery recovers",
                        extra={
                            "max_entries": MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES,
                            "pending_count": full_exc.pending_count,
                        },
                    ) from None
                self._harness.adoption.deliver(persona_id, actor_id, max_intents=4)
                try:
                    queue_res = self._harness._mutate(persona_id, actor_id, _reduce, paper_only=False)
                except _OutboxCapacityFull as retry_exc:
                    raise ToolExperienceError(
                        "tool_experience_outbox_full",
                        503,
                        f"Tool experience outbox is at capacity ({MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES} undelivered entries); pending rows preserved until Memory delivery recovers",
                        extra={
                            "max_entries": MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES,
                            "pending_count": retry_exc.pending_count,
                        },
                    ) from None
            if queue_res.get("already_present") and isinstance(queue_res.get("stored_row"), Mapping):
                canonical_row = queue_res["stored_row"]
                if canonical_row.get("status") == "delivered":
                    return {
                        **_canonical_result_from_stored_outbox_row(consolidated, canonical_row),
                        "queued": True,
                        "already_present": True,
                        "delivery_status": "delivered",
                        "delivery_error": None,
                        "memory_receipt": copy.deepcopy(canonical_row.get("receipt")),
                    }
            if queue_res.get("already_present") and isinstance(queue_res.get("stored_delivered"), Mapping):
                archived_row = queue_res["stored_delivered"]
                return {
                    **_canonical_result_from_delivered_ledger(consolidated, archived_row),
                    "queued": True,
                    "already_present": True,
                    "delivery_status": "delivered",
                    "delivery_error": None,
                    "memory_receipt": copy.deepcopy(archived_row.get("receipt")),
                }
        delivery_status = str(canonical_row.get("status") or "pending") if canonical_row is not None else "pending"
        memory_receipt = copy.deepcopy(canonical_row.get("receipt")) if canonical_row is not None else None
        delivery_error = canonical_row.get("error") if canonical_row is not None else None
        if deliver_now:
            outbox_after = self._harness.adoption.deliver(persona_id, actor_id, max_intents=4)
            row = outbox_after.get(eid) or (canonical_row if canonical_row is not None else {})
            if isinstance(row, Mapping) and row:
                canonical_row = row
            delivery_status = str(row.get("status") or "pending")
            memory_receipt = copy.deepcopy(row.get("receipt"))
            delivery_error = row.get("error")

        result_base = (
            _canonical_result_from_stored_outbox_row(consolidated, canonical_row)
            if canonical_row is not None
            else consolidated
        )
        return {
            **result_base,
            "queued": bool(queue_res.get("queued")),
            "already_present": bool(queue_res.get("already_present")),
            "delivery_status": delivery_status,
            "delivery_error": delivery_error,
            "memory_receipt": memory_receipt,
        }

    def drain_pending_experiences(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        max_intents: int = 4,
    ) -> dict[str, Any]:
        """Bounded retry of existing pending tool-experience outbox rows without re-sending delivered rows."""
        if not tool_experience_projection_enabled():
            raise ToolExperienceError(
                "tool_experience_projection_disabled",
                503,
                "Tool experience projection is disabled by PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED=false",
            )
        persona = self._personas.get(persona_id)
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            raise ToolExperienceError("tenant_mismatch", 403, "persona tenant scope mismatch")
        if persona.lifecycle_state == "consultable":
            raise ToolExperienceError("consultable_persona_forbidden", 403, "Consultation personas remain deny-all")

        state = self._harness.read(persona_id)
        outbox = state.get("outbox") if isinstance(state, Mapping) else None
        pending_before = _pending_tool_experience_eids(
            outbox,
            persona_id=persona_id,
            tenant_id=tenant_id,
        )
        if not pending_before:
            return {
                "attempted": False,
                "pending_before": 0,
                "pending_after": 0,
                "delivered_eids": [],
            }
        bounded = max(1, min(int(max_intents), 4))
        outbox_after = self._harness.adoption.deliver(persona_id, actor_id, max_intents=bounded)
        pending_after_set = set(
            _pending_tool_experience_eids(
                outbox_after,
                persona_id=persona_id,
                tenant_id=tenant_id,
            )
        )
        delivered_eids = [
            eid for eid in pending_before
            if isinstance(outbox_after.get(eid), Mapping) and outbox_after[eid].get("status") == "delivered"
        ]
        return {
            "attempted": True,
            "pending_before": len(pending_before),
            "pending_after": len(pending_after_set),
            "delivered_eids": delivered_eids,
        }

    def list_experiences(self, *, persona_id: str, tenant_id: str) -> dict[str, Any]:
        """Authorized tenant+persona-scoped readback of queued/delivered tool experiences."""
        persona = self._personas.get(persona_id)
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            raise ToolExperienceError("tenant_mismatch", 403, "persona tenant scope mismatch")
        state = self._harness.read(persona_id)
        outbox = state.get("outbox") if isinstance(state, Mapping) else {}
        items: list[dict[str, Any]] = []
        if isinstance(outbox, Mapping):
            for eid, row in outbox.items():
                if not isinstance(row, Mapping) or row.get("kind") != "memory":
                    continue
                payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
                if payload.get("experience_kind") != TOOL_EXPERIENCE_KIND:
                    continue
                if payload.get("tenant_id") != tenant_id or payload.get("sponsor_persona_id") != persona_id:
                    continue
                items.append({
                    "source_event_id": eid,
                    "status": row.get("status"),
                    "attempts": row.get("attempts", 0),
                    "error": row.get("error"),
                    "memory_receipt": row.get("receipt"),
                    "expires_at": payload.get("expires_at"),
                    "outcome": payload.get("outcome"),
                    "summary": payload.get("summary"),
                    "tool_experience": payload.get("tool_experience"),
                })
        return {
            "schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION,
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "projection_enabled": tool_experience_projection_enabled(),
            "harness_active_version": state.get("active_version") if isinstance(state, Mapping) else None,
            "count": len(items),
            "experiences": items,
        }


# ---------------------------------------------------------------------------
# Day N+1 independent Memory readback, snapshot drift detection & disposition
# ---------------------------------------------------------------------------

def _validate_memory_api_url(url: str) -> str | None:
    """Return bounded error code when a Memory API base URL is malformed, else None."""
    if not url or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        return "memory_api_url_invalid"
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        return "memory_api_url_invalid"
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return "memory_api_url_invalid"
    return None


def _select_http_reader_roles(auth_token: str, actor_roles: Sequence[str] | None) -> tuple[str, ...]:
    """Select explicit or JWT-compatible reader role(s); never selects consultation_session."""
    if actor_roles is not None:
        return tuple(str(r).strip() for r in actor_roles if str(r).strip())
    token_roles = _jwt_roles_hint(auth_token)
    for role in _READER_ROLE_PREFERENCE:
        if role in token_roles:
            return (role,)
    return ("persona_memory_reader",)


def _build_memory_retrieve_url_and_roles(
    *,
    memory_api_url: str,
    auth_token: str,
    scope: str,
    actor_id: str | None = None,
    actor_roles: Sequence[str] | None = None,
    session_id: str,
    persona_id: str = "",
    session_persona_id: str = "",
    default_actor_prefix: str = "reader",
    query: str = "",
    limit: int = 20,
    read_only: bool = False,
) -> tuple[str, tuple[str, ...]]:
    """Build a bounded Memory retrieve URL reusing the canonical role-selection policy."""
    base = str(memory_api_url or "").strip().rstrip("/")
    token = str(auth_token or "").strip()
    resolved_roles = _select_http_reader_roles(token, actor_roles)
    resolved_actor = (
        str(actor_id or "").strip()
        or _jwt_sub_hint(token)
        or (f"{default_actor_prefix}:{persona_id}" if persona_id else default_actor_prefix)
    )
    params: list[tuple[str, str]] = [("scope", scope)]
    if scope in {"persona", "both"}:
        if persona_id:
            params.append(("persona_id", persona_id))
        if session_persona_id:
            params.append(("session_persona_id", session_persona_id))
    params.extend([
        ("actor_id", resolved_actor),
        ("session_id", session_id),
        ("tags", TOOL_EXPERIENCE_KIND),
        ("limit", str(max(1, min(int(limit), 50)))),
    ])
    if read_only is True:
        params.append(("read_only", "true"))
    if query.strip():
        params.append(("query", query.strip()))
    for role in resolved_roles:
        if str(role).strip():
            params.append(("actor_roles", str(role).strip()))
    return f"{base}/api/memory/retrieve?{urllib.parse.urlencode(params)}", resolved_roles


def _validate_memory_retrieve_hits(
    data: Any,
    *,
    expected_hit_type: str = "persona",
    strict_hit_type: bool = False,
    strict_envelope: bool = False,
    expected_scope: str | None = None,
    max_hits: int | None = None,
    require_read_only: bool = False,
) -> list[dict[str, Any]]:
    """Validate Memory retrieve JSON shape and return matching hit entry dicts."""
    if not isinstance(data, Mapping) or "hits" not in data or not isinstance(data.get("hits"), list):
        raise ValueError("memory_response_malformed")
    if require_read_only and data.get("read_only") is not True:
        raise ValueError("memory_read_only_unconfirmed")
    hits = data["hits"]
    if strict_envelope:
        raw_count = data.get("count")
        if not isinstance(raw_count, int) or isinstance(raw_count, bool) or raw_count != len(hits):
            raise ValueError("memory_response_malformed")
        if expected_scope is not None:
            raw_scope = data.get("scope")
            if not isinstance(raw_scope, str) or raw_scope != expected_scope:
                raise ValueError("memory_response_malformed")
        if max_hits is not None and len(hits) > max_hits:
            raise ValueError("memory_response_malformed")
        raw_authz = data.get("authz")
        if not isinstance(raw_authz, Mapping) or raw_authz.get("allowed") is not True:
            raise ValueError("memory_response_malformed")
    entries: list[dict[str, Any]] = []
    for hit in hits:
        if not isinstance(hit, Mapping):
            raise ValueError("memory_response_malformed")
        hit_type = hit.get("type")
        if not isinstance(hit_type, str) or not hit_type.strip():
            raise ValueError("memory_response_malformed")
        if strict_hit_type and hit_type != expected_hit_type:
            raise ValueError("memory_response_malformed")
        if hit_type == expected_hit_type:
            entry = hit.get("entry")
            if not isinstance(entry, Mapping):
                raise ValueError("memory_response_malformed")
            entries.append(dict(entry))
    return entries


def _safe_http_get_json(
    url: str,
    headers: Mapping[str, str],
    timeout_seconds: float,
) -> dict[str, Any]:
    """Perform one bounded HTTP GET expecting JSON without mutating process-local state."""
    try:
        req = urllib.request.Request(url, headers=dict(headers), method="GET")
    except (ValueError, http.client.HTTPException) as exc:
        return {
            "ok": False,
            "status": None,
            "body": None,
            "error": f"request_invalid:{type(exc).__name__}",
        }
    resp_status: int | None = None
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
            resp_status = int(getattr(resp, "status", 200) or 200)
            raw_text = resp.read().decode("utf-8")
        if not raw_text.strip():
            return {
                "ok": False,
                "status": resp_status,
                "body": None,
                "error": "response_malformed",
            }
        parsed = json.loads(raw_text)
    except urllib.error.HTTPError as exc:
        try:
            err_raw = exc.read().decode("utf-8")
            err_body: Any = json.loads(err_raw) if err_raw.strip() else {}
        except Exception:
            err_body = {}
        return {
            "ok": False,
            "status": int(exc.code),
            "body": err_body,
            "error": f"http_error:{int(exc.code)}",
        }
    except TimeoutError:
        return {
            "ok": False,
            "status": None,
            "body": None,
            "error": "read_timeout",
        }
    except http.client.HTTPException as exc:
        return {
            "ok": False,
            "status": resp_status,
            "body": None,
            "error": f"http_protocol_error:{type(exc).__name__}",
        }
    except (urllib.error.URLError, OSError) as exc:
        err = (
            "read_timeout"
            if isinstance(getattr(exc, "reason", None), TimeoutError)
            else f"transport_unavailable:{type(exc).__name__}"
        )
        return {
            "ok": False,
            "status": None,
            "body": None,
            "error": err,
        }
    except (ValueError, json.JSONDecodeError):
        return {
            "ok": False,
            "status": resp_status,
            "body": None,
            "error": "response_malformed",
        }
    if resp_status != 200:
        return {
            "ok": False,
            "status": resp_status,
            "body": parsed,
            "error": f"http_error:{resp_status}",
        }
    return {
        "ok": True,
        "status": resp_status,
        "body": parsed,
        "error": None,
    }


def _http_get_memory_retrieve(
    *,
    memory_url: str,
    auth_token: str,
    tenant_id: str,
    scope: str,
    actor_id: str,
    actor_roles: Sequence[str] | None,
    session_id: str,
    persona_id: str = "",
    session_persona_id: str = "",
    query: str = "",
    limit: int = 20,
    timeout_seconds: float = 5.0,
    read_only: bool = True,
) -> dict[str, Any]:
    """Bounded read-only Memory retrieve helper shared by the probe (zero cache mutations)."""
    base = str(memory_url or "").strip().rstrip("/")
    token = str(auth_token or "").strip()
    url_err = _validate_memory_api_url(base)
    if url_err:
        return {
            "ok": False,
            "status": None,
            "body": None,
            "entries": [],
            "error": url_err,
            "resolved_roles": _select_http_reader_roles(token, actor_roles),
        }
    effective_limit = max(1, min(int(limit), 50))
    url, resolved_roles = _build_memory_retrieve_url_and_roles(
        memory_api_url=base,
        auth_token=token,
        scope=scope,
        actor_id=actor_id,
        actor_roles=actor_roles,
        session_id=session_id,
        persona_id=persona_id,
        session_persona_id=session_persona_id,
        default_actor_prefix="probe",
        query=query,
        limit=effective_limit,
        read_only=read_only,
    )
    headers: dict[str, str] = {"Accept": "application/json", "X-Tenant-Id": tenant_id}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    res = _safe_http_get_json(url, headers, timeout_seconds)
    entries: list[dict[str, Any]] = []
    if res["ok"]:
        expected_type = "institutional" if scope == "institutional" else "persona"
        try:
            entries = _validate_memory_retrieve_hits(
                res["body"],
                expected_hit_type=expected_type,
                strict_hit_type=True,
                strict_envelope=True,
                expected_scope=scope,
                max_hits=effective_limit,
                require_read_only=read_only,
            )
        except ValueError as exc:
            err_code = str(exc) if str(exc) == "memory_read_only_unconfirmed" else "memory_response_malformed"
            return {
                "ok": False,
                "status": res["status"],
                "body": res["body"],
                "entries": [],
                "error": err_code,
                "resolved_roles": resolved_roles,
            }
    return {
        "ok": res["ok"],
        "status": res["status"],
        "body": res["body"],
        "entries": entries,
        "error": res["error"],
        "resolved_roles": resolved_roles,
    }


def read_canonical_tool_experiences_http(
    *,
    memory_api_url: str,
    auth_token: str,
    tenant_id: str,
    persona_id: str,
    actor_id: str | None = None,
    actor_roles: Sequence[str] | None = None,
    session_id: str = "p3b-independent-readback",
    query: str = "",
    limit: int = 20,
    timeout_seconds: float = 10.0,
) -> list[dict[str, Any]]:
    """Read canonical persona-private tool experiences via an independent Memory HTTP reader."""
    base = str(memory_api_url or "").strip().rstrip("/")
    token = str(auth_token or "").strip()
    if not base:
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason="memory_api_url_unconfigured",
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=memory_api_url_unconfigured",
            persona_id,
            tenant_id,
        )
        return []
    if not token:
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason="memory_auth_token_unconfigured",
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=memory_auth_token_unconfigured",
            persona_id,
            tenant_id,
        )
        return []
    url_err = _validate_memory_api_url(base)
    if url_err:
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason=url_err,
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=%s",
            persona_id,
            tenant_id,
            url_err,
        )
        raise ValueError(url_err)
    url, _resolved_roles = _build_memory_retrieve_url_and_roles(
        memory_api_url=base,
        auth_token=token,
        scope="persona",
        actor_id=actor_id,
        actor_roles=actor_roles,
        session_id=session_id,
        persona_id=persona_id,
        session_persona_id=persona_id,
        default_actor_prefix="reader",
        query=query,
        limit=limit,
    )
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "X-Tenant-Id": tenant_id,
    }
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
    except (ValueError, http.client.HTTPException) as exc:
        reason = f"memory_request_invalid:{type(exc).__name__}"
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason=reason,
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=%s",
            persona_id,
            tenant_id,
            reason,
        )
        raise
    resp_status: int | None = None
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
            resp_status = int(getattr(resp, "status", 200) or 200)
            raw_text = resp.read().decode("utf-8")
        if not raw_text.strip():
            raise ValueError("memory_response_malformed")
        data = json.loads(raw_text)
    except urllib.error.HTTPError as exc:
        reason = f"memory_http_error:{int(exc.code)}"
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason=reason,
            http_status=int(exc.code),
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=%s",
            persona_id,
            tenant_id,
            reason,
        )
        raise
    except TimeoutError:
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason="memory_read_timeout",
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=memory_read_timeout",
            persona_id,
            tenant_id,
        )
        raise
    except http.client.HTTPException as exc:
        reason = f"memory_http_protocol_error:{type(exc).__name__}"
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason=reason,
            http_status=resp_status,
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=%s",
            persona_id,
            tenant_id,
            reason,
        )
        raise
    except (urllib.error.URLError, OSError) as exc:
        reason = (
            "memory_read_timeout"
            if isinstance(getattr(exc, "reason", None), TimeoutError)
            else f"memory_transport_unavailable:{type(exc).__name__}"
        )
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason=reason,
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=%s",
            persona_id,
            tenant_id,
            reason,
        )
        raise
    except (ValueError, json.JSONDecodeError) as exc:
        reason = (
            f"memory_request_invalid:{type(exc).__name__}"
            if resp_status is None
            else "memory_response_malformed"
        )
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason=reason,
            http_status=resp_status,
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=%s",
            persona_id,
            tenant_id,
            reason,
        )
        raise
    try:
        entries = _validate_memory_retrieve_hits(data, expected_hit_type="persona")
    except ValueError:
        _record_tool_experience_readback_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            status="unavailable",
            reason="memory_response_malformed",
            http_status=resp_status,
        )
        _LOGGER.warning(
            "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=memory_response_malformed",
            persona_id,
            tenant_id,
        )
        raise
    _record_tool_experience_readback_status(
        persona_id=persona_id,
        tenant_id=tenant_id,
        status="ok",
        reason=None,
        http_status=resp_status,
        entry_count=len(entries),
    )
    return entries


def read_canonical_tool_experiences_http_with_status(
    *,
    memory_api_url: str,
    auth_token: str,
    tenant_id: str,
    persona_id: str,
    actor_id: str | None = None,
    actor_roles: Sequence[str] | None = None,
    session_id: str = "p3b-independent-readback",
    query: str = "",
    limit: int = 20,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Read canonical tool experiences and return explicit availability diagnostics."""
    clear_last_tool_experience_readback_status(persona_id=persona_id, tenant_id=tenant_id)
    try:
        entries = read_canonical_tool_experiences_http(
            memory_api_url=memory_api_url,
            auth_token=auth_token,
            tenant_id=tenant_id,
            persona_id=persona_id,
            actor_id=actor_id,
            actor_roles=actor_roles,
            session_id=session_id,
            query=query,
            limit=limit,
            timeout_seconds=timeout_seconds,
        )
    except (urllib.error.HTTPError, urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        recorded = get_last_tool_experience_readback_status(persona_id=persona_id, tenant_id=tenant_id) or {}
        return {
            "status": "unavailable",
            "reason": recorded.get("reason") or f"memory_readback_unavailable:{type(exc).__name__}",
            "http_status": recorded.get("http_status"),
            "entries": [],
            "persona_id": persona_id,
            "tenant_id": tenant_id,
        }
    recorded = get_last_tool_experience_readback_status(persona_id=persona_id, tenant_id=tenant_id) or {}
    status = str(recorded.get("status") or "ok")
    return {
        "status": status,
        "reason": recorded.get("reason"),
        "http_status": recorded.get("http_status"),
        "entries": entries,
        "persona_id": persona_id,
        "tenant_id": tenant_id,
    }


def _resolve_tool_experience_reader_config(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Resolve Memory HTTP readback URL and dedicated read-only credential without exposing secrets.

    Prefers dedicated read-only service tokens (PERSONA_MEMORY_SERVICE_TOKEN[_FILE] /
    PANTHEON_MEMORY_SERVICE_TOKEN[_FILE]) over PANTHEON_MEMORY_AUTH_TOKEN[_FILE] so write-only
    persona-svc credentials never mask the read-only persona_session principal. Unreadable or
    empty configured *_FILE credentials fail closed rather than falling back to another token.
    """
    from services.service_token_file import configured_service_token

    source_env = os.environ if env is None else env
    mem_url = (
        str(source_env.get("PANTHEON_MEMORY_API_URL") or "").strip()
        or str(source_env.get("MEMORY_API_URL") or "").strip()
    ).rstrip("/")
    if not mem_url:
        return {
            "configured": False,
            "reason": "memory_api_url_unconfigured",
            "memory_api_url": "",
            "auth_token": "",
        }
    url_err = _validate_memory_api_url(mem_url)
    if url_err:
        return {
            "configured": False,
            "reason": url_err,
            "memory_api_url": "",
            "auth_token": "",
        }
    for var in ("PERSONA_MEMORY_SERVICE_TOKEN", "PANTHEON_MEMORY_SERVICE_TOKEN"):
        if str(source_env.get(f"{var}_FILE") or "").strip():
            try:
                token = configured_service_token(var, source_env)
            except RuntimeError:
                return {
                    "configured": False,
                    "reason": "memory_reader_token_unreadable",
                    "memory_api_url": mem_url,
                    "auth_token": "",
                }
            if not token:
                return {
                    "configured": False,
                    "reason": "memory_reader_token_unreadable",
                    "memory_api_url": mem_url,
                    "auth_token": "",
                }
            return {
                "configured": True,
                "reason": None,
                "memory_api_url": mem_url,
                "auth_token": token,
            }
    # Inspect the underlying mapping when wrapped in OwnerPortEnvView so write-token aliasing
    # does not masquerade as a dedicated read-only token.
    raw_env = getattr(source_env, "_base", source_env)
    for var in ("PERSONA_MEMORY_SERVICE_TOKEN", "PANTHEON_MEMORY_SERVICE_TOKEN"):
        token = str(raw_env.get(var) or "").strip()
        if token:
            return {
                "configured": True,
                "reason": None,
                "memory_api_url": mem_url,
                "auth_token": token,
            }
    if str(source_env.get("PANTHEON_MEMORY_AUTH_TOKEN_FILE") or "").strip():
        try:
            token = configured_service_token("PANTHEON_MEMORY_AUTH_TOKEN", source_env)
        except RuntimeError:
            return {
                "configured": False,
                "reason": "memory_auth_token_unreadable",
                "memory_api_url": mem_url,
                "auth_token": "",
            }
        if not token:
            return {
                "configured": False,
                "reason": "memory_auth_token_unreadable",
                "memory_api_url": mem_url,
                "auth_token": "",
            }
        return {
            "configured": True,
            "reason": None,
            "memory_api_url": mem_url,
            "auth_token": token,
        }
    raw_auth = str(source_env.get("PANTHEON_MEMORY_AUTH_TOKEN") or "").strip()
    if raw_auth:
        return {
            "configured": True,
            "reason": None,
            "memory_api_url": mem_url,
            "auth_token": raw_auth,
        }
    return {
        "configured": False,
        "reason": "memory_auth_token_unconfigured",
        "memory_api_url": mem_url,
        "auth_token": "",
    }


def diagnose_tool_experience_readback_config(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Inspect Memory HTTP readback configuration without exposing secrets."""
    cfg = _resolve_tool_experience_reader_config(env)
    return {"configured": bool(cfg["configured"]), "reason": cfg["reason"]}


def build_cycle_tool_experience_reader(
    env_or_getter: Mapping[str, str] | Callable[[], Mapping[str, str]] | None = None,
    *,
    timeout_seconds: float = 10.0,
) -> Callable[..., list[dict[str, Any]]]:
    """Build the CycleOwners tool_experience_reader HTTP fallback using the dedicated read-only Memory principal."""

    def read_tool_experiences(*, persona_id: str, tenant_id: str) -> list[dict[str, Any]]:
        clear_last_tool_experience_readback_status(persona_id=persona_id, tenant_id=tenant_id)
        try:
            env = env_or_getter() if callable(env_or_getter) else env_or_getter
            cfg = _resolve_tool_experience_reader_config(env)
            if not cfg["configured"]:
                _record_tool_experience_readback_status(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    status="unavailable",
                    reason=cfg["reason"],
                )
                _LOGGER.warning(
                    "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=%s",
                    persona_id,
                    tenant_id,
                    cfg["reason"],
                )
                return []
            return read_canonical_tool_experiences_http(
                memory_api_url=cfg["memory_api_url"],
                auth_token=cfg["auth_token"],
                tenant_id=tenant_id,
                persona_id=persona_id,
                timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            if get_last_tool_experience_readback_status(persona_id=persona_id, tenant_id=tenant_id) is None:
                reason = f"memory_readback_error:{type(exc).__name__}"
                _record_tool_experience_readback_status(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    status="unavailable",
                    reason=reason,
                )
                _LOGGER.warning(
                    "tool_experience_readback_unavailable persona_id=%s tenant_id=%s reason=%s",
                    persona_id,
                    tenant_id,
                    reason,
                )
            raise

    return read_tool_experiences


def _derive_cycle_hypothesis_class(
    persona: Mapping[str, Any],
    observe: Mapping[str, Any] | None,
) -> str:
    family = _sanitize_text(persona.get("strategy_family") or "", max_chars=120)
    if family:
        return family
    subject = (observe or {}).get("cycle_subject") if isinstance(observe, Mapping) else None
    if isinstance(subject, Mapping):
        for fam in subject.get("families") or []:
            clean = _sanitize_text(fam, max_chars=120)
            if clean:
                return clean
    return "daily_cycle_tool_usage"


def _derive_cycle_applicable_data(persona: Mapping[str, Any]) -> dict[str, Any]:
    markets: set[str] = set()
    dataset_refs: set[str] = set()
    meta = persona.get("metadata") if isinstance(persona.get("metadata"), Mapping) else {}
    meta_market = _sanitize_text(meta.get("market") or "", max_chars=64)
    if meta_market:
        markets.add(meta_market)
    for ds in persona.get("required_data_sources") or []:
        if isinstance(ds, Mapping):
            m = _sanitize_text(ds.get("market") or "", max_chars=64)
            if m:
                markets.add(m)
            ref = _sanitize_text(ds.get("dataset_ref") or ds.get("ref") or "", max_chars=160)
            if ref:
                dataset_refs.add(ref)
        elif isinstance(ds, str) and ds.strip():
            dataset_refs.add(_sanitize_text(ds, max_chars=160))
    out: dict[str, Any] = {}
    if markets:
        out["market"] = ",".join(sorted(markets))[:120]
    if dataset_refs:
        out["dataset_refs"] = sorted(dataset_refs)[:8]
    return out or {"scope": "daily_cycle"}


def _derive_cycle_regime_context(observe: Mapping[str, Any] | None) -> dict[str, Any]:
    regime = (observe or {}).get("regime") if isinstance(observe, Mapping) else None
    if not isinstance(regime, Mapping):
        return {}
    regime_name = str(regime.get("regime") or "").strip().lower()
    adverse = bool(regime.get("adverse_market"))
    outage = bool(regime.get("shared_outage"))
    if adverse or outage or regime_name in _ADVERSE_REGIME_VALUES:
        ctx: dict[str, Any] = {}
        if regime_name:
            ctx["regime"] = _sanitize_text(regime_name, max_chars=80)
        if adverse:
            ctx["adverse_market"] = True
        if outage:
            ctx["shared_outage"] = True
        if regime.get("reason"):
            ctx["reason"] = _sanitize_text(regime.get("reason"), max_chars=200)
        return ctx
    return {}


def _select_cycle_synthesis_tools(
    *,
    receipts: Sequence[Mapping[str, Any]],
    replay_receipts: Sequence[Mapping[str, Any]],
    persona_id: str,
    tenant_id: str,
    hypothesis_class: str,
    applicable_data: Mapping[str, Any],
    market_regime_context: Mapping[str, Any],
    cycle_ids: Sequence[str],
    existing_outbox: Mapping[str, Any],
    delivered_ledger: Mapping[str, Any] | None = None,
    active_harness_version: int | None,
    cap_tools: int,
    now_fn: Callable[[], datetime] | None = None,
) -> list[str]:
    """Prioritize eligible new/pending tools ahead of delivered replays and held history."""
    recency: dict[str, tuple[str, int]] = {}
    for idx, rec in enumerate(receipts):
        if not isinstance(rec, Mapping):
            continue
        tid = _sanitize_text(rec.get("effective_tool") or rec.get("tool") or "", max_chars=120)
        if not tid:
            continue
        timing = rec.get("timing") if isinstance(rec.get("timing"), Mapping) else {}
        ts = str(timing.get("completed_at") or timing.get("started_at") or rec.get("recorded_at") or "").strip()
        cand_key = (ts, idx)
        prev = recency.get(tid)
        if prev is None or cand_key > prev:
            recency[tid] = cand_key

    if not recency:
        return []

    pending_tool_ids = _pending_tool_experience_tool_ids(
        existing_outbox,
        persona_id=persona_id,
        tenant_id=tenant_id,
    )
    candidates: list[dict[str, Any]] = []
    for tid, (latest_ts, latest_idx) in recency.items():
        tier = 4
        try:
            preview = consolidate_tool_measurements_for_experience(
                persona_id=persona_id,
                tenant_id=tenant_id,
                hypothesis_class=hypothesis_class,
                target_tool=tid,
                receipts=receipts,
                replay_receipts=replay_receipts,
                applicable_data=applicable_data,
                market_regime_context=market_regime_context,
                cycle_ids=cycle_ids,
                harness_version=active_harness_version,
                now_fn=now_fn,
            )
            if preview.get("write_eligible"):
                preview_payload = preview.get("writeback_payload") or {}
                eid = preview_payload.get("source_event_id")
                existing_row = existing_outbox.get(eid) if isinstance(existing_outbox, Mapping) and eid else None
                if isinstance(existing_row, Mapping):
                    tier = 1 if (existing_row.get("status") != "delivered" or tid in pending_tool_ids) else 3
                elif (
                    _delivered_ledger_match(
                        delivered_ledger, eid, persona_id=persona_id, tenant_id=tenant_id
                    )
                    is not None
                ):
                    tier = 1 if tid in pending_tool_ids else 3
                else:
                    try:
                        _validate_tool_experience_memory_contract(preview_payload)
                        tier = 0
                    except ToolExperienceError:
                        tier = 1 if tid in pending_tool_ids else 2
            else:
                tier = 1 if tid in pending_tool_ids else 4
        except ToolExperienceError:
            tier = 1 if tid in pending_tool_ids else 2
        candidates.append({
            "tool_id": tid,
            "latest_ts": latest_ts,
            "latest_idx": latest_idx,
            "tier": tier,
        })

    # Stable sort: tool_id asc -> recency desc -> tier asc.
    candidates.sort(key=lambda item: item["tool_id"])
    candidates.sort(key=lambda item: (item["latest_ts"], item["latest_idx"]), reverse=True)
    candidates.sort(key=lambda item: item["tier"])
    return [item["tool_id"] for item in candidates[:cap_tools]]


def build_cycle_tool_experience_writer(
    experience_owner: PersistentToolExperienceOwner,
    *,
    max_tools_per_cycle: int = MAX_CYCLE_SYNTHESIS_TOOLS,
    actor_id: str = "persona-daily-cycle",
    deliver_now: bool = True,
) -> Callable[..., dict[str, Any]]:
    """Build the production CycleOwners tool_experience_writer port wrapping PersistentToolExperienceOwner."""
    cap_tools = max(1, min(int(max_tools_per_cycle), MAX_CYCLE_SYNTHESIS_TOOLS))

    def _empty_result(
        *,
        status: str,
        reason: str | None,
        persona_id: str = "",
        tenant_id: str = "",
    ) -> dict[str, Any]:
        return {
            "status": status,
            "reason": reason,
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "synthesized_count": 0,
            "delivered_count": 0,
            "held_count": 0,
            "pending_count": 0,
            "error_count": 0,
            "replayed_count": 0,
            "backlog_delivered_count": 0,
            "backlog_memory_ids": [],
            "outbox_pending_count": 0,
            "memory_ids": [],
            "source_event_ids": [],
            "tools": [],
        }

    def write_tool_experiences(
        persona: Mapping[str, Any],
        *,
        observe: Mapping[str, Any] | None = None,
        packet: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not tool_experience_projection_enabled():
            return _empty_result(
                status="skipped",
                reason="tool_experience_projection_disabled",
                persona_id=str(persona.get("persona_id") or "").strip(),
                tenant_id=str(persona.get("tenant_id") or "").strip(),
            )
        persona_id = str(persona.get("persona_id") or "").strip()
        tenant_id = str(persona.get("tenant_id") or "").strip()
        if not persona_id or not tenant_id:
            return _empty_result(
                status="skipped",
                reason="experience_identity_incomplete",
                persona_id=persona_id,
                tenant_id=tenant_id,
            )
        if str(persona.get("lifecycle_state") or "").strip() == "consultable":
            return _empty_result(
                status="skipped",
                reason="consultable_persona_forbidden",
                persona_id=persona_id,
                tenant_id=tenant_id,
            )

        try:
            meas = experience_owner._measurements.get_measurements(
                persona_id=persona_id,
                tenant_id=tenant_id,
            )
        except Exception as exc:
            return _empty_result(
                status="degraded",
                reason=str(getattr(exc, "reason", None) or type(exc).__name__),
                persona_id=persona_id,
                tenant_id=tenant_id,
            )

        try:
            harness_state = experience_owner._harness.read(persona_id)
        except Exception:
            harness_state = {}
        existing_outbox = (
            harness_state.get("outbox")
            if isinstance(harness_state, Mapping) and isinstance(harness_state.get("outbox"), Mapping)
            else {}
        )
        pre_pending_eids = set(
            _pending_tool_experience_eids(
                existing_outbox,
                persona_id=persona_id,
                tenant_id=tenant_id,
            )
        )

        receipts = list(meas.get("receipts") or []) if isinstance(meas, Mapping) else []
        if not receipts and not pre_pending_eids:
            return _empty_result(
                status="no_receipts",
                reason="no_tool_receipts_recorded",
                persona_id=persona_id,
                tenant_id=tenant_id,
            )

        replay_receipts = list(meas.get("replay_receipts") or []) if isinstance(meas, Mapping) else []
        hypothesis_class = _derive_cycle_hypothesis_class(persona, observe)
        applicable_data = _derive_cycle_applicable_data(persona)
        market_regime_context = _derive_cycle_regime_context(observe)
        packet_id = str((packet or {}).get("packet_id") or "").strip() if isinstance(packet, Mapping) else ""
        cycle_ids = (packet_id,) if packet_id else ()

        delivered_ledger = (
            harness_state.get(TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY)
            if isinstance(harness_state, Mapping)
            and isinstance(harness_state.get(TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY), Mapping)
            else {}
        )
        active_harness_version = (
            harness_state.get("active_version")
            if isinstance(harness_state, Mapping) and isinstance(harness_state.get("active_version"), int)
            else None
        )

        tool_ids = (
            _select_cycle_synthesis_tools(
                receipts=receipts,
                replay_receipts=replay_receipts,
                persona_id=persona_id,
                tenant_id=tenant_id,
                hypothesis_class=hypothesis_class,
                applicable_data=applicable_data,
                market_regime_context=market_regime_context,
                cycle_ids=cycle_ids,
                existing_outbox=existing_outbox,
                delivered_ledger=delivered_ledger,
                active_harness_version=active_harness_version,
                cap_tools=cap_tools,
                now_fn=getattr(experience_owner, "_now_fn", None),
            )
            if receipts
            else []
        )
        if not tool_ids and not pre_pending_eids:
            return _empty_result(
                status="no_receipts",
                reason="no_tool_receipts_recorded",
                persona_id=persona_id,
                tenant_id=tenant_id,
            )

        tool_results: list[dict[str, Any]] = []
        source_event_ids: list[str] = []
        replayed_count = 0
        synthesized_count = 0
        delivery_attempted_in_loop = False
        terminal_error_hit = False

        for tool_id in tool_ids:
            try:
                res = experience_owner.synthesize_and_deliver(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    hypothesis_class=hypothesis_class,
                    target_tool=tool_id,
                    actor_id=actor_id,
                    applicable_data=applicable_data,
                    market_regime_context=market_regime_context,
                    cycle_ids=cycle_ids,
                    deliver_now=deliver_now,
                    retry_existing_pending=False,
                )
            except ToolExperienceError as exc:
                if exc.extra.get("pending_retry_attempted") or (
                    exc.reason == "tool_experience_outbox_full" and deliver_now
                ):
                    delivery_attempted_in_loop = True
                err_entry: dict[str, Any] = {
                    "tool_id": tool_id,
                    "status": "error",
                    "reason": exc.reason,
                    "status_code": exc.status_code,
                }
                if "encoded_bytes" in exc.extra:
                    err_entry["encoded_bytes"] = int(exc.extra["encoded_bytes"])
                if "max_bytes" in exc.extra:
                    err_entry["max_bytes"] = int(exc.extra["max_bytes"])
                if exc.reason in {"tool_experience_payload_too_large", "tool_experience_payload_invalid"}:
                    _LOGGER.warning(
                        "tool_experience_enqueue_rejected persona_id=%s tenant_id=%s tool_id=%s reason=%s encoded_bytes=%s max_bytes=%s",
                        persona_id,
                        tenant_id,
                        tool_id,
                        exc.reason,
                        exc.extra.get("encoded_bytes"),
                        exc.extra.get("max_bytes"),
                    )
                tool_results.append(err_entry)
                if exc.reason in _TERMINAL_CYCLE_WRITER_ERRORS:
                    terminal_error_hit = True
                    break
                continue

            d_status = str(res.get("delivery_status") or "held")
            eid = str(res.get("source_event_id") or "")
            m_receipt = res.get("memory_receipt") if isinstance(res.get("memory_receipt"), Mapping) else {}
            m_ids = [str(mid) for mid in (m_receipt.get("persona_memory_ids") or []) if str(mid).strip()]
            already = bool(res.get("already_present"))
            te = res.get("tool_experience") if isinstance(res.get("tool_experience"), Mapping) else {}
            if res.get("pending_retry_attempted") or (
                deliver_now and res.get("write_eligible") and (not already or eid in pre_pending_eids)
            ):
                delivery_attempted_in_loop = True

            if res.get("write_eligible"):
                synthesized_count += 1
            if eid and eid not in source_event_ids:
                source_event_ids.append(eid)
            if already:
                replayed_count += 1

            tool_results.append({
                "tool_id": tool_id,
                "status": d_status,
                "outcome": res.get("outcome"),
                "reason": res.get("reason"),
                "source_event_id": eid or None,
                "already_present": already,
                "memory_ids": m_ids,
                "delivery_error": res.get("delivery_error"),
                "real_work_count": res.get("real_work_count", 0),
                "outcome_breakdown": dict(te.get("outcome_breakdown") or {}),
            })

        if deliver_now and pre_pending_eids and not delivery_attempted_in_loop and not terminal_error_hit:
            try:
                experience_owner.drain_pending_experiences(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    max_intents=4,
                )
            except ToolExperienceError:
                pass

        # Reconcile tool outcomes against the final durable harness state so
        # backlog items delivered by later iterations in this same cycle are
        # reported truthfully with their memory_ids and final statuses.
        try:
            final_harness_state = experience_owner._harness.read(persona_id)
        except Exception:
            final_harness_state = None
        final_outbox = (
            final_harness_state.get("outbox")
            if isinstance(final_harness_state, Mapping)
            and isinstance(final_harness_state.get("outbox"), Mapping)
            else None
        )
        final_delivered_ledger = (
            final_harness_state.get(TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY)
            if isinstance(final_harness_state, Mapping)
            and isinstance(final_harness_state.get(TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY), Mapping)
            else {}
        )
        if isinstance(final_outbox, Mapping):
            for item in tool_results:
                if item.get("status") in {"held", "error"}:
                    continue
                eid = str(item.get("source_event_id") or "")
                if not eid:
                    continue
                final_row = final_outbox.get(eid)
                if isinstance(final_row, Mapping):
                    final_status = str(final_row.get("status") or "pending")
                    final_receipt = (
                        final_row.get("receipt")
                        if isinstance(final_row.get("receipt"), Mapping)
                        else {}
                    )
                    item["status"] = final_status
                    item["memory_ids"] = [
                        str(mid) for mid in (final_receipt.get("persona_memory_ids") or []) if str(mid).strip()
                    ]
                    item["delivery_error"] = None if final_status == "delivered" else final_row.get("error")
                elif (
                    archived_row := _delivered_ledger_match(
                        final_delivered_ledger, eid, persona_id=persona_id, tenant_id=tenant_id
                    )
                ) is not None:
                    archived_receipt = (
                        archived_row.get("receipt")
                        if isinstance(archived_row.get("receipt"), Mapping)
                        else {}
                    )
                    item["status"] = "delivered"
                    item["memory_ids"] = [
                        str(mid)
                        for mid in (archived_receipt.get("persona_memory_ids") or [])
                        if str(mid).strip()
                    ]
                    item["delivery_error"] = None

        delivered_count = sum(1 for item in tool_results if item["status"] == "delivered")
        pending_count = sum(1 for item in tool_results if item["status"] == "pending")
        held_count = sum(1 for item in tool_results if item["status"] == "held")
        error_count = sum(1 for item in tool_results if item["status"] == "error")
        memory_ids: list[str] = []
        for item in tool_results:
            for mid in item.get("memory_ids") or []:
                if mid not in memory_ids:
                    memory_ids.append(mid)
        first_error_reason: str | None = None
        for item in tool_results:
            if item["status"] == "error":
                first_error_reason = item.get("reason")
                break
        if first_error_reason is None:
            for item in tool_results:
                if item["status"] == "pending":
                    first_error_reason = _sanitize_text(
                        item.get("delivery_error") or "delivery_pending",
                        max_chars=120,
                    )
                    break

        selected_eids = {
            str(item.get("source_event_id") or "")
            for item in tool_results
            if item.get("source_event_id")
        }
        if isinstance(final_outbox, Mapping):
            backlog_delivered_count = 0
            backlog_memory_ids: list[str] = []
            for eid in sorted(pre_pending_eids - selected_eids):
                final_row = final_outbox.get(eid)
                row_receipt: Mapping[str, Any] | None = None
                if isinstance(final_row, Mapping) and final_row.get("status") == "delivered":
                    row_receipt = final_row.get("receipt") if isinstance(final_row.get("receipt"), Mapping) else {}
                else:
                    archived_row = _delivered_ledger_match(
                        final_delivered_ledger, eid, persona_id=persona_id, tenant_id=tenant_id
                    )
                    if archived_row is not None:
                        row_receipt = (
                            archived_row.get("receipt")
                            if isinstance(archived_row.get("receipt"), Mapping)
                            else {}
                        )
                if row_receipt is not None:
                    backlog_delivered_count += 1
                    for mid in row_receipt.get("persona_memory_ids") or []:
                        clean_mid = str(mid).strip()
                        if clean_mid and clean_mid not in backlog_memory_ids:
                            backlog_memory_ids.append(clean_mid)
            outbox_pending_count = len(
                _pending_tool_experience_eids(
                    final_outbox,
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                )
            )
        else:
            backlog_delivered_count = 0
            backlog_memory_ids = []
            outbox_pending_count = pending_count

        total_delivered = delivered_count + backlog_delivered_count
        if error_count > 0 and total_delivered == 0 and pending_count == 0 and held_count == 0:
            overall_status = "degraded"
            overall_reason = first_error_reason or "tool_experience_write_error"
        elif total_delivered > 0 and pending_count == 0 and error_count == 0 and outbox_pending_count == 0:
            overall_status = "delivered"
            overall_reason = None
        elif total_delivered > 0 and (pending_count > 0 or error_count > 0 or outbox_pending_count > 0):
            overall_status = "partial"
            overall_reason = first_error_reason or (
                "backlog_delivery_pending" if outbox_pending_count > 0 else "partial_tool_experience_delivery"
            )
        elif pending_count > 0:
            overall_status = "pending"
            overall_reason = first_error_reason or "delivery_pending"
        elif held_count > 0 and error_count == 0:
            if outbox_pending_count > 0:
                overall_status = "pending"
                overall_reason = first_error_reason or "backlog_delivery_pending"
            else:
                overall_status = "held"
                overall_reason = tool_results[0].get("reason") if tool_results else "observation_held"
        elif outbox_pending_count > 0 and error_count == 0:
            overall_status = "pending"
            overall_reason = first_error_reason or "backlog_delivery_pending"
        else:
            overall_status = "degraded"
            overall_reason = first_error_reason or "tool_experience_write_error"

        return {
            "status": overall_status,
            "reason": overall_reason,
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "synthesized_count": synthesized_count,
            "delivered_count": delivered_count,
            "held_count": held_count,
            "pending_count": pending_count,
            "error_count": error_count,
            "replayed_count": replayed_count,
            "backlog_delivered_count": backlog_delivered_count,
            "backlog_memory_ids": backlog_memory_ids,
            "outbox_pending_count": outbox_pending_count,
            "memory_ids": memory_ids,
            "source_event_ids": source_event_ids,
            "tools": tool_results,
        }

    return write_tool_experiences


def _snapshot_effective_tool_versions(capability_snapshot: Mapping[str, Any] | None) -> tuple[set[str], dict[str, str], str]:
    """Extract (effective_tool_ids, tool_versions_by_id, profile_revision) from a P0 snapshot or binding."""
    if not isinstance(capability_snapshot, Mapping) or not capability_snapshot:
        return set(), {}, ""
    meta = capability_snapshot.get("metadata") if isinstance(capability_snapshot.get("metadata"), Mapping) else {}
    profile_rev = str(
        capability_snapshot.get("profile_revision")
        or meta.get("profile_revision")
        or ""
    ).strip()
    effective: set[str] = set()
    versions: dict[str, str] = {}
    raw_eff = capability_snapshot.get("effective_tools")
    if isinstance(raw_eff, (list, tuple, set, frozenset)):
        for item in raw_eff:
            if isinstance(item, str) and item.strip():
                effective.add(item.strip())
            elif isinstance(item, Mapping):
                tid = str(item.get("tool_id") or item.get("name") or item.get("capability_id") or "").strip()
                if tid:
                    effective.add(tid)
                    ver = str(item.get("version") or item.get("tool_version") or "").strip()
                    if ver:
                        versions[tid] = ver
    raw_versions = capability_snapshot.get("tool_versions") or meta.get("tool_versions")
    if isinstance(raw_versions, Mapping):
        for k, v in raw_versions.items():
            if str(k).strip() and str(v or "").strip():
                versions[str(k).strip()] = str(v).strip()
    return effective, versions, profile_rev


def _json_utf8_bytes(obj: Any) -> int:
    """Measure compact UTF-8 JSON byte length matching the bounded OODA projection."""
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _compact_projected_tool_experience(
    item: Mapping[str, Any],
    budget_bytes: int,
) -> dict[str, Any] | None:
    """Fit a projected tool experience inside budget_bytes while preserving traceability and drift info."""
    if _json_utf8_bytes(item) <= budget_bytes:
        return dict(item)

    orig_refs = list(item.get("source_refs") or [])
    orig_confounders = list(item.get("confounders") or [])
    orig_summary = str(item.get("summary") or "")

    # Stage 1a: shrink heavy source_refs first, preserving full stats, confounders, summary, and drift info.
    for ref_limit in dict.fromkeys((min(len(orig_refs), 2), min(len(orig_refs), 1), 0)):
        if ref_limit < len(orig_refs):
            cand = {
                **item,
                "source_refs": orig_refs[:ref_limit],
                "source_refs_total_count": len(orig_refs),
                "projection_compacted": True,
            }
            if _json_utf8_bytes(cand) <= budget_bytes:
                return cand

    # Stage 1b: also trim summary and confounders while keeping remaining fields intact.
    for ref_limit in dict.fromkeys((min(len(orig_refs), 2), min(len(orig_refs), 1), 0)):
        cand = {
            **item,
            "summary": orig_summary[:160],
            "confounders": orig_confounders[:2],
            "source_refs": orig_refs[:ref_limit],
            "projection_compacted": True,
        }
        if ref_limit < len(orig_refs):
            cand["source_refs_total_count"] = len(orig_refs)
        if _json_utf8_bytes(cand) <= budget_bytes:
            return cand

    # Stage 2: minimal traceable core projection preserving identity, counts, outcome, confounders, and drift.
    compact_confounders = [
        {"kind": _sanitize_text(c.get("kind") or "", max_chars=64)}
        for c in orig_confounders[:4]
        if isinstance(c, Mapping) and c.get("kind")
    ]
    core: dict[str, Any] = {
        "canonical_ref": item.get("canonical_ref"),
        "memory_id": item.get("memory_id"),
        "source_event_id": item.get("source_event_id"),
        "written_at": item.get("written_at"),
        "hypothesis_class": item.get("hypothesis_class"),
        "tool_id": item.get("tool_id"),
        "tool_version": item.get("tool_version"),
        "profile_revision": item.get("profile_revision"),
        "work_count": item.get("work_count"),
        "success_count": item.get("success_count"),
        "failure_count": item.get("failure_count"),
        "retry_count": item.get("retry_count", 0),
        "outcome": item.get("outcome"),
        "recommendation": item.get("recommendation"),
        "confounders": compact_confounders,
        "reread_capability_snapshot_required": item.get("reread_capability_snapshot_required"),
        "drift_reasons": list(item.get("drift_reasons") or []),
        "projection_compacted": True,
    }
    if orig_refs:
        core["source_refs_total_count"] = len(orig_refs)

    for ref_limit, sum_limit in ((1, 160), (0, 160), (0, 80), (0, 0)):
        cand = {
            **core,
            "source_refs": orig_refs[:ref_limit] if ref_limit else [],
            "summary": orig_summary[:sum_limit] if sum_limit else "",
        }
        if _json_utf8_bytes(cand) <= budget_bytes:
            return cand

    return None


def _validate_tool_experience_shape(te: Any) -> dict[str, Any]:
    """Side-effect-free structural and inner-scope validation shared by OODA projection and probe."""
    if not isinstance(te, Mapping):
        raise TypeError("tool_experience must be a mapping")
    if "relevance_scope" in te and (
        not isinstance(te.get("relevance_scope"), str)
        or te["relevance_scope"].strip() != "persona_private"
    ):
        raise ValueError("tool_experience.relevance_scope must be persona_private")
    if "persona_only" in te and te.get("persona_only") is not True:
        raise ValueError("tool_experience.persona_only must be True")

    raw_app_data = te.get("applicable_data")
    if raw_app_data is not None and not isinstance(raw_app_data, Mapping):
        raise TypeError("applicable_data must be a mapping")
    app_data = dict(raw_app_data) if isinstance(raw_app_data, Mapping) else {}
    raw_dataset_refs = app_data.get("dataset_refs")
    if raw_dataset_refs is not None and not isinstance(raw_dataset_refs, (list, tuple, set, frozenset)):
        raise TypeError("applicable_data.dataset_refs must be a sequence")

    mapping_fields: dict[str, dict[str, Any]] = {}
    for field_name in (
        "observation_window",
        "cost_summary",
        "latency_summary",
        "replay_distribution",
        "quality_distribution",
    ):
        raw_val = te.get(field_name)
        if raw_val is not None and not isinstance(raw_val, Mapping):
            raise TypeError(f"{field_name} must be a mapping")
        mapping_fields[field_name] = dict(raw_val or {})

    raw_confounders = te.get("confounders")
    if raw_confounders is not None and not isinstance(raw_confounders, (list, tuple)):
        raise TypeError("confounders must be a list")
    raw_source_refs = te.get("source_refs")
    if raw_source_refs is not None and not isinstance(raw_source_refs, (list, tuple)):
        raise TypeError("source_refs must be a list")

    confounders = list(raw_confounders or [])[:6]
    source_refs = list(raw_source_refs or [])[:MAX_EXPERIENCE_SOURCE_REFS]
    _json_utf8_bytes({
        "applicable_data": app_data,
        "observation_window": mapping_fields["observation_window"],
        "work_count": te.get("work_count"),
        "success_count": te.get("success_count"),
        "failure_count": te.get("failure_count"),
        "retry_count": te.get("retry_count", 0),
        "cost_summary": mapping_fields["cost_summary"],
        "latency_summary": mapping_fields["latency_summary"],
        "replay_distribution": mapping_fields["replay_distribution"],
        "quality_distribution": mapping_fields["quality_distribution"],
        "confounders": confounders,
        "source_refs": source_refs,
    })
    return {
        "applicable_data": app_data,
        "dataset_refs": tuple(raw_dataset_refs) if raw_dataset_refs is not None else (),
        "mapping_fields": mapping_fields,
        "confounders": confounders,
        "source_refs": source_refs,
    }


def _scan_forbidden_permission_keys(value: Any, *, path: str = "") -> list[str]:
    """Recursively scan for forbidden permission/grant keys matching Memory v1 writeback rules."""
    violations: list[str] = []
    if isinstance(value, Mapping):
        for k, v in value.items():
            clean_k = str(k).strip().lower()
            loc = f"{path}.{clean_k}" if path else clean_k
            if clean_k in _TOOL_EXPERIENCE_FORBIDDEN_PERMISSION_KEYS:
                violations.append(loc)
            violations.extend(_scan_forbidden_permission_keys(v, path=loc))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            violations.extend(_scan_forbidden_permission_keys(item, path=f"{path}[{idx}]"))
    return violations


def _validate_tool_experience_v1_contract(te: Any) -> dict[str, Any]:
    """Validate full persona_tool_experience.v1 contract matching learn_feedback_writeback."""
    if not isinstance(te, Mapping):
        raise TypeError("tool_experience must be a mapping")
    if _scan_forbidden_privacy_keys(te):
        raise ValueError("tool_experience contains forbidden privacy key")
    if _scan_forbidden_permission_keys(te):
        raise ValueError("tool_experience contains forbidden permission key")
    missing = [k for k in _TOOL_EXPERIENCE_V1_REQUIRED_FIELDS if k not in te or te.get(k) is None]
    if missing:
        raise ValueError(f"tool_experience missing required field(s): {', '.join(missing)}")
    schema_version = te.get("schema_version")
    if not isinstance(schema_version, str) or schema_version != TOOL_EXPERIENCE_SCHEMA_VERSION:
        raise ValueError(f"tool_experience.schema_version must be {TOOL_EXPERIENCE_SCHEMA_VERSION!r}")
    for text_key in _TOOL_EXPERIENCE_V1_REQUIRED_TEXT_FIELDS:
        val = te.get(text_key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"tool_experience.{text_key} must be a non-empty string")
    for obj_key in _TOOL_EXPERIENCE_V1_REQUIRED_MAPPING_FIELDS:
        if not isinstance(te.get(obj_key), Mapping):
            raise TypeError(f"tool_experience.{obj_key} must be an object")
    if not isinstance(te.get("confounders"), list):
        raise TypeError("tool_experience.confounders must be a list")
    source_refs = te.get("source_refs")
    if not isinstance(source_refs, list) or not source_refs:
        raise ValueError("tool_experience.source_refs must be a non-empty list")

    work_count = te.get("work_count")
    success_count = te.get("success_count")
    failure_count = te.get("failure_count")
    for count_name, val in (
        ("work_count", work_count),
        ("success_count", success_count),
        ("failure_count", failure_count),
    ):
        if type(val) is not int or val < 0:
            raise ValueError(f"tool_experience.{count_name} must be a non-negative integer")
    if work_count < 1:
        raise ValueError("tool_experience.work_count must be >= 1")
    if success_count + failure_count > work_count:
        raise ValueError("tool_experience success_count + failure_count cannot exceed work_count")

    validated = _validate_tool_experience_shape(te)
    encoded_bytes = _tool_experience_utf8_bytes(te)
    if encoded_bytes > MAX_TOOL_EXPERIENCE_BYTES:
        raise ValueError(
            f"tool_experience exceeds maximum size of {MAX_TOOL_EXPERIENCE_BYTES} UTF-8 bytes"
        )
    return validated


def project_relevant_tool_experiences(
    raw_entries: Sequence[Mapping[str, Any]],
    *,
    persona_id: str,
    tenant_id: str,
    capability_snapshot: Mapping[str, Any] | None = None,
    work_hypothesis_classes: Sequence[str] = (),
    work_markets_or_datasets: Sequence[str] = (),
    max_items: int = MAX_OBSERVED_TOOL_EXPERIENCES,
    max_bytes: int = MAX_OBSERVED_TOOL_EXPERIENCES_BYTES,
    now_fn: Callable[[], datetime] | None = None,
) -> list[dict[str, Any]]:
    """Filter, scope-verify, drift-check, and bound canonical tool experiences for Day N+1 OODA."""
    if not tool_experience_projection_enabled():
        return []
    clean_persona = str(persona_id or "").strip()
    clean_tenant = str(tenant_id or "").strip()
    if not clean_persona or not clean_tenant:
        return []
    try:
        now_dt = _utc_now(now_fn)
        effective_tools, current_versions, current_profile_rev = _snapshot_effective_tool_versions(capability_snapshot)
        has_snapshot = bool(effective_tools or current_versions or current_profile_rev)

        wanted_hyps = {str(h).strip().lower() for h in work_hypothesis_classes if str(h or "").strip()}
        wanted_data = {str(d).strip().lower() for d in work_markets_or_datasets if str(d or "").strip()}

        scored: list[tuple[int, str, dict[str, Any]]] = []
        seen_ids: set[str] = set()
        malformed_count = 0
        first_malformed_exc: str | None = None
        for raw in raw_entries:
            if not isinstance(raw, Mapping):
                malformed_count += 1
                first_malformed_exc = first_malformed_exc or "TypeError"
                _LOGGER.warning(
                    "tool_experience_projection_entry_malformed persona_id=%s tenant_id=%s memory_id=unknown exc=TypeError",
                    clean_persona,
                    clean_tenant,
                )
                continue
            # Defense-in-depth strict private scope, owner, tenant, and active checks.
            if str(raw.get("persona_id") or "").strip() != clean_persona:
                continue
            if str(raw.get("tenant_id") or "").strip() != clean_tenant:
                continue
            if str(raw.get("relevance_scope") or "").strip() != "persona_private":
                continue
            if str(raw.get("source_event_type") or "").strip() != "harness_experience":
                continue
            if str(raw.get("write_authority") or "").strip() != "persona-svc":
                continue
            if raw.get("superseded_by") or raw.get("archived_at"):
                continue
            exp_at = raw.get("expires_at")
            if isinstance(exp_at, str) and exp_at.strip():
                try:
                    parsed_exp = datetime.fromisoformat(exp_at.replace("Z", "+00:00"))
                    if parsed_exp.tzinfo is None:
                        parsed_exp = parsed_exp.replace(tzinfo=timezone.utc)
                    if parsed_exp <= now_dt:
                        continue
                except ValueError:
                    continue

            memory_id = str(raw.get("memory_id") or "").strip()
            if not memory_id or memory_id in seen_ids:
                continue
            content = raw.get("content") if isinstance(raw.get("content"), Mapping) else {}
            sp = content.get("structured_payload") if isinstance(content.get("structured_payload"), Mapping) else {}
            if sp.get("experience_kind") != TOOL_EXPERIENCE_KIND:
                continue
            if "relevance_scope" in sp and (
                not isinstance(sp.get("relevance_scope"), str)
                or sp["relevance_scope"].strip() != "persona_private"
            ):
                continue
            if "persona_only" in sp and sp.get("persona_only") is not True:
                continue
            te = sp.get("tool_experience")
            if not isinstance(te, Mapping):
                malformed_count += 1
                first_malformed_exc = first_malformed_exc or "TypeError"
                _LOGGER.warning(
                    "tool_experience_projection_entry_malformed persona_id=%s tenant_id=%s memory_id=%s exc=TypeError",
                    clean_persona,
                    clean_tenant,
                    _sanitize_text(memory_id, max_chars=80),
                )
                continue
            if te.get("schema_version") != TOOL_EXPERIENCE_SCHEMA_VERSION:
                continue
            if _scan_forbidden_privacy_keys(te):
                continue

            try:
                tool_id = str(te.get("tool_id") or "").strip()
                exp_tool_version = str(te.get("tool_version") or "unknown").strip()
                exp_profile_rev = str(te.get("profile_revision") or "unknown").strip()
                hyp = str(te.get("hypothesis_class") or "").strip()

                validated = _validate_tool_experience_shape(te)
                app_data = validated["applicable_data"]
                dataset_refs = validated["dataset_refs"]
                mapping_fields = validated["mapping_fields"]
                raw_confounders = validated["confounders"]
                raw_source_refs = validated["source_refs"]

                # Compute relevance score against current cycle work / data scope.
                rel_score = 1
                if wanted_hyps and hyp.lower() in wanted_hyps:
                    rel_score += 10
                data_tokens = {
                    str(app_data.get("market") or "").strip().lower(),
                    str(app_data.get("universe") or "").strip().lower(),
                    str(app_data.get("timeframe") or "").strip().lower(),
                    *(str(r).strip().lower() for r in dataset_refs),
                } - {""}
                if wanted_data and data_tokens.intersection(wanted_data):
                    rel_score += 5

                # Version / grant drift detection against current P0 capability snapshot.
                drift_reasons: list[str] = []
                if not has_snapshot:
                    drift_reasons.append("capability_snapshot_unavailable")
                else:
                    if current_profile_rev and exp_profile_rev != "unknown" and current_profile_rev != exp_profile_rev:
                        drift_reasons.append("profile_revision_changed")
                    if effective_tools and tool_id not in effective_tools:
                        drift_reasons.append("tool_grant_changed_or_revoked")
                    cur_ver = current_versions.get(tool_id)
                    if cur_ver and exp_tool_version != "unknown" and cur_ver != exp_tool_version:
                        drift_reasons.append("tool_version_changed")

                reread_required = bool(drift_reasons)
                projected = {
                    "canonical_ref": f"persona_memory:{memory_id}",
                    "memory_id": memory_id,
                    "source_event_id": str(raw.get("source_event_id") or ""),
                    "written_at": str(raw.get("written_at") or ""),
                    "hypothesis_class": hyp,
                    "tool_id": tool_id,
                    "tool_version": exp_tool_version,
                    "profile_revision": exp_profile_rev,
                    "applicable_data": dict(app_data),
                    "observation_window": mapping_fields["observation_window"],
                    "work_count": te.get("work_count"),
                    "success_count": te.get("success_count"),
                    "failure_count": te.get("failure_count"),
                    "retry_count": te.get("retry_count", 0),
                    "cost_summary": mapping_fields["cost_summary"],
                    "latency_summary": mapping_fields["latency_summary"],
                    "replay_distribution": mapping_fields["replay_distribution"],
                    "quality_distribution": mapping_fields["quality_distribution"],
                    "confounders": list(raw_confounders or [])[:6],
                    "outcome": str(te.get("outcome") or sp.get("outcome") or "unknown"),
                    "recommendation": str(te.get("recommendation") or ""),
                    "source_refs": list(raw_source_refs or [])[:MAX_EXPERIENCE_SOURCE_REFS],
                    "reread_capability_snapshot_required": reread_required,
                    "drift_reasons": drift_reasons,
                    "summary": _sanitize_text(content.get("summary") or "", max_chars=MAX_EXPERIENCE_SUMMARY_CHARS),
                    "guidance_prompt": _EXPERIENCE_PROMPT_TIP,
                }
                _json_utf8_bytes(projected)
            except Exception as exc:
                exc_name = type(exc).__name__
                malformed_count += 1
                first_malformed_exc = first_malformed_exc or exc_name
                _LOGGER.warning(
                    "tool_experience_projection_entry_malformed persona_id=%s tenant_id=%s memory_id=%s exc=%s",
                    clean_persona,
                    clean_tenant,
                    _sanitize_text(memory_id, max_chars=80),
                    exc_name,
                )
                continue

            seen_ids.add(memory_id)
            scored.append((rel_score, str(raw.get("written_at") or ""), projected))

        scored.sort(key=lambda item: (item[0], item[1], item[2]["memory_id"]), reverse=True)
        bounded: list[dict[str, Any]] = []
        used_bytes = 2  # JSON array brackets "[]"
        skipped_for_budget = 0
        cap_items = max(1, min(int(max_items), MAX_OBSERVED_TOOL_EXPERIENCES))
        cap_bytes = max(512, min(int(max_bytes), MAX_OBSERVED_TOOL_EXPERIENCES_BYTES))
        for _score, _ts, item in scored:
            if len(bounded) >= cap_items:
                break
            sep = 1 if bounded else 0
            remaining = cap_bytes - used_bytes - sep
            chosen = _compact_projected_tool_experience(item, remaining) if remaining > 2 else None
            if chosen is None:
                skipped_for_budget += 1
                continue
            chosen_bytes = _json_utf8_bytes(chosen)
            if used_bytes + sep + chosen_bytes > cap_bytes:
                skipped_for_budget += 1
                continue
            bounded.append(chosen)
            used_bytes += sep + chosen_bytes

        if malformed_count > 0 or skipped_for_budget > 0:
            prior = get_last_tool_experience_readback_status(
                persona_id=clean_persona,
                tenant_id=clean_tenant,
            ) or {}
            total_entry_count = int(prior.get("entry_count") or (len(scored) + malformed_count))
            if not bounded:
                if malformed_count > 0 and skipped_for_budget > 0:
                    fail_reason = "tool_experience_projection_malformed_and_budget_exceeded"
                    total_dropped = malformed_count + skipped_for_budget
                elif malformed_count > 0:
                    fail_reason = f"tool_experience_projection_malformed:{first_malformed_exc or 'ValueError'}"
                    total_dropped = malformed_count
                else:
                    fail_reason = "tool_experience_projection_budget_exceeded"
                    total_dropped = skipped_for_budget
                _record_tool_experience_readback_status(
                    persona_id=clean_persona,
                    tenant_id=clean_tenant,
                    status="unavailable",
                    reason=fail_reason,
                    http_status=prior.get("http_status"),
                    entry_count=total_entry_count,
                    dropped_count=total_dropped,
                )
                _LOGGER.warning(
                    "%s persona_id=%s tenant_id=%s candidates=%d malformed=%d skipped_budget=%d max_bytes=%d",
                    fail_reason,
                    clean_persona,
                    clean_tenant,
                    len(scored) + malformed_count,
                    malformed_count,
                    skipped_for_budget,
                    cap_bytes,
                )
            elif malformed_count > 0:
                partial_reason = f"tool_experience_projection_entry_malformed:{first_malformed_exc or 'ValueError'}"
                _record_tool_experience_readback_status(
                    persona_id=clean_persona,
                    tenant_id=clean_tenant,
                    status="partial",
                    reason=partial_reason,
                    http_status=prior.get("http_status"),
                    entry_count=total_entry_count,
                    dropped_count=malformed_count,
                )
                _LOGGER.warning(
                    "tool_experience_projection_partial_malformed persona_id=%s tenant_id=%s kept=%d malformed=%d skipped_budget=%d max_bytes=%d",
                    clean_persona,
                    clean_tenant,
                    len(bounded),
                    malformed_count,
                    skipped_for_budget,
                    cap_bytes,
                )
            else:
                _LOGGER.warning(
                    "tool_experience_projection_partial_skip persona_id=%s tenant_id=%s kept=%d skipped=%d max_bytes=%d",
                    clean_persona,
                    clean_tenant,
                    len(bounded),
                    skipped_for_budget,
                    cap_bytes,
                )
        return bounded
    except Exception as exc:
        exc_name = type(exc).__name__
        prior = get_last_tool_experience_readback_status(
            persona_id=clean_persona,
            tenant_id=clean_tenant,
        ) or {}
        _record_tool_experience_readback_status(
            persona_id=clean_persona,
            tenant_id=clean_tenant,
            status="unavailable",
            reason=f"tool_experience_projection_failed:{exc_name}",
            http_status=prior.get("http_status"),
            entry_count=int(prior.get("entry_count") or 0),
        )
        _LOGGER.warning(
            "tool_experience_projection_failed persona_id=%s tenant_id=%s exc=%s",
            clean_persona,
            clean_tenant,
            exc_name,
        )
        return []


_CANONICAL_TOOL_EXPERIENCE_PREFIX = "persona_memory:"
_REF_LEFT_OPENING_CHARS = frozenset({'"', "'", "`", "<"})
_REF_RIGHT_CLOSING_CHARS = frozenset({'"', "'", "`", ">"})
_REF_UNAMBIGUOUS_PROSE_PUNCT = frozenset({
    ",", ";",
    "。", "，", "、", "；", "：", "！", "？", "—", "–", "…",
})
_REF_RIGHT_TERMINAL_PUNCT = frozenset({".", "．", "?", "!"})
_REF_BRACKET_QUOTE_CATS = frozenset({"Ps", "Pi", "Pe", "Pf"})


def _is_cjk_prose_char(ch: str) -> bool:
    if unicodedata.category(ch) != "Lo":
        return False
    code = ord(ch)
    return (
        0x3040 <= code <= 0x30FF       # Hiragana & Katakana letters
        or 0x3100 <= code <= 0x312F    # Bopomofo letters
        or 0x31F0 <= code <= 0x31FF    # Katakana Phonetic Extensions
        or 0x3400 <= code <= 0x4DBF    # CJK Unified Ideographs Extension A
        or 0x4E00 <= code <= 0x9FFF    # CJK Unified Ideographs
        or 0xAC00 <= code <= 0xD7AF    # Hangul Syllables
        or 0xF900 <= code <= 0xFAFF    # CJK Compatibility Ideographs
        or 0x20000 <= code <= 0x2FA1F  # CJK Unified Ideographs Ext B-F & Compat Supplement
    )


def _is_immediate_right_boundary_char(ch: str) -> bool:
    return (
        ch.isspace()
        or ch in _REF_RIGHT_CLOSING_CHARS
        or ch in _REF_UNAMBIGUOUS_PROSE_PUNCT
        or _is_cjk_prose_char(ch)
        or unicodedata.category(ch) in _REF_BRACKET_QUOTE_CATS
    )


def _is_valid_left_boundary(text: str, start: int) -> bool:
    if start == 0:
        return True
    ch = text[start - 1]
    if ch.isspace() or ch in _REF_LEFT_OPENING_CHARS or ch in _REF_UNAMBIGUOUS_PROSE_PUNCT:
        return True
    if _is_cjk_prose_char(ch):
        return True
    return unicodedata.category(ch) in _REF_BRACKET_QUOTE_CATS


def _is_valid_right_boundary(text: str, end: int) -> bool:
    if end == len(text):
        return True
    ch = text[end]
    if _is_immediate_right_boundary_char(ch):
        return True
    if ch == ":":
        return end + 1 == len(text) or _is_immediate_right_boundary_char(text[end + 1])
    if ch in _REF_RIGHT_TERMINAL_PUNCT:
        idx = end + 1
        while idx < len(text) and text[idx] in _REF_RIGHT_TERMINAL_PUNCT:
            idx += 1
        return idx == len(text) or _is_immediate_right_boundary_char(text[idx])
    return False


def _find_exact_ref_spans(text: str, ref: str) -> list[tuple[int, int]]:
    if not text or not ref:
        return []
    spans: list[tuple[int, int]] = []
    ref_len = len(ref)
    pos = 0
    while True:
        start = text.find(ref, pos)
        if start < 0:
            break
        end = start + ref_len
        if _is_valid_left_boundary(text, start) and _is_valid_right_boundary(text, end):
            spans.append((start, end))
        pos = start + 1
    return spans


def _valid_shown_canonical_ref(raw_ref: Any) -> str:
    """Return the exact shown ``persona_memory:<id>`` canonical_ref, or ``""`` when absent/malformed."""
    if not isinstance(raw_ref, str):
        return ""
    if (
        raw_ref != raw_ref.strip()
        or not raw_ref.startswith(_CANONICAL_TOOL_EXPERIENCE_PREFIX)
        or not raw_ref[len(_CANONICAL_TOOL_EXPERIENCE_PREFIX):].strip()
        or "\x00" in raw_ref
        or any(ch.isspace() for ch in raw_ref)
    ):
        return ""
    return raw_ref


def _contains_exact_ref_token(
    text: str,
    ref: str,
    longer_shown_refs: Sequence[str] = (),
) -> bool:
    """Match ``ref`` in natural text only as a complete token without identifier prefix/suffix extensions."""
    spans = _find_exact_ref_spans(text, ref)
    if not spans:
        return False
    if not longer_shown_refs:
        return True
    covering_spans: list[tuple[int, int]] = []
    for other in longer_shown_refs:
        if len(other) > len(ref) and ref in other:
            covering_spans.extend(_find_exact_ref_spans(text, other))
    if not covering_spans:
        return True
    return any(
        not any(c_start <= start and end <= c_end for c_start, c_end in covering_spans)
        for start, end in spans
    )


def evaluate_tool_experience_decisions(
    observed_experiences: Sequence[Mapping[str, Any]],
    output: Any,
    tool_use: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Record how the Persona adopted, ignored, or retested each loaded tool experience."""
    if (
        not isinstance(observed_experiences, Sequence)
        or isinstance(observed_experiences, (str, bytes))
        or not observed_experiences
        or len(observed_experiences) > PACKET_LIST_BOUND
    ):
        return []
    tu = tool_use if isinstance(tool_use, Mapping) else {}
    reread_snapshot_performed = bool(tu.get("capability_snapshot_ids"))
    proposals = getattr(output, "proposals", None) or []

    shown_valid_refs = tuple(dict.fromkeys(
        valid
        for item in observed_experiences
        if isinstance(item, Mapping)
        for valid in (_valid_shown_canonical_ref(item.get("canonical_ref")),)
        if valid
    ))

    records: list[dict[str, Any]] = []
    for exp in observed_experiences:
        if not isinstance(exp, Mapping):
            continue
        mem_id = str(exp.get("memory_id") or "")
        raw_cref = exp.get("canonical_ref")
        match_cref = _valid_shown_canonical_ref(raw_cref)
        cref = raw_cref if isinstance(raw_cref, str) else ""
        eid = str(exp.get("source_event_id") or "")
        tool_id = str(exp.get("tool_id") or "")
        reread_required = bool(exp.get("reread_capability_snapshot_required"))
        confounders = list(exp.get("confounders") or [])
        is_confounded = str(exp.get("outcome") or "") == "confounded"

        matched_proposals: list[Any] = []
        explicit_disposition = ""
        explicit_reason = ""
        fallback_reason = ""
        if match_cref:
            longer_shown_refs = tuple(
                other for other in shown_valid_refs if len(other) > len(match_cref) and match_cref in other
            )
            for prop in proposals:
                raw_ev = getattr(prop, "evidence_refs", None)
                ev_refs = (
                    [r for r in raw_ev if isinstance(r, str)]
                    if isinstance(raw_ev, Sequence) and not isinstance(raw_ev, (str, bytes))
                    else []
                )
                raw_cf = getattr(prop, "case_file_item_ids", None)
                cf_refs = (
                    [r for r in raw_cf if isinstance(r, str)]
                    if isinstance(raw_cf, Sequence) and not isinstance(raw_cf, (str, bytes))
                    else []
                )
                params = getattr(prop, "parameters", None)
                params_map = params if isinstance(params, Mapping) else {}
                raw_reason = getattr(prop, "reason", None)
                prop_reason = raw_reason if isinstance(raw_reason, str) else ""

                has_param_ref = False
                param_ref_raw: Any = None
                if "tool_experience_ref" in params_map and params_map.get("tool_experience_ref") not in (None, ""):
                    has_param_ref = True
                    param_ref_raw = params_map.get("tool_experience_ref")
                elif "experience_ref" in params_map and params_map.get("experience_ref") not in (None, ""):
                    has_param_ref = True
                    param_ref_raw = params_map.get("experience_ref")
                param_matches = isinstance(param_ref_raw, str) and param_ref_raw == match_cref

                cited = (
                    param_matches
                    or match_cref in ev_refs
                    or match_cref in cf_refs
                    or _contains_exact_ref_token(prop_reason, match_cref, longer_shown_refs=longer_shown_refs)
                )
                if cited:
                    matched_proposals.append(prop)
                    if not has_param_ref or param_matches:
                        disp = str(params_map.get("tool_experience_disposition") or "").strip().lower()
                        if disp in {"adopted", "ignored", "retested"}:
                            explicit_disposition = disp
                        d_reason = str(params_map.get("tool_experience_reason") or "").strip()
                        if d_reason:
                            explicit_reason = d_reason
                    if not fallback_reason and prop_reason:
                        fallback_reason = prop_reason[:240]

        chosen_reason = explicit_reason or fallback_reason
        cited_in_proposals = bool(matched_proposals)
        if not cited_in_proposals:
            disposition = "deferred_confounded" if is_confounded else "not_referenced"
            reason = (
                "Experience carried blocking confounders; persona did not adopt."
                if is_confounded
                else "Experience was not cited by any proposal in this cycle."
            )
        else:
            if explicit_disposition:
                candidate_disposition = explicit_disposition
            elif is_confounded:
                candidate_disposition = "ignored"
            else:
                candidate_disposition = "adopted"

            if reread_required and not reread_snapshot_performed and candidate_disposition == "adopted":
                disposition = "stale_unverified_ignored"
                reason = "Drift required P0 capability snapshot re-read before adopting prior experience."
            else:
                disposition = candidate_disposition
                reason = chosen_reason or f"Persona {disposition} experience {match_cref}."

        snapshot_drift_respected = (
            (not reread_required)
            or reread_snapshot_performed
            or (disposition not in {"adopted", "stale_unverified_ignored"})
        )
        records.append({
            "memory_id": mem_id,
            "canonical_ref": cref,
            "source_event_id": eid,
            "tool_id": tool_id,
            "disposition": disposition,
            "reason": _sanitize_text(reason, max_chars=240),
            "cited_in_proposals": cited_in_proposals,
            "reread_snapshot_required": reread_required,
            "reread_snapshot_performed": reread_snapshot_performed,
            "snapshot_drift_respected": snapshot_drift_respected,
            "confounder_count": len(confounders),
        })
    return records


# ---------------------------------------------------------------------------
# Authorized Real-Tool Canary Latency/Cost Comparison (distinct from deny-all)
# ---------------------------------------------------------------------------

def run_authorized_tool_canary_comparison(
    *,
    persona_id: str,
    tenant_id: str,
    capability_snapshot: Mapping[str, Any] | None,
    tool_id: str,
    frozen_input: Mapping[str, Any],
    invoke_tool: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
    repeats: int = 3,
    deny_all_mode: bool = False,
) -> dict[str, Any]:
    """Repeated independent latency/cost canary on one authorized real tool with a fixed input.

    Strictly separate from deny-all shadow replay (which never invokes tools). Fails closed
    when ``deny_all_mode`` is True or ``tool_id`` is not authorized in ``capability_snapshot``.
    """
    if deny_all_mode:
        raise ToolExperienceError("deny_all_replay_cannot_invoke_tools", 403, "Deny-all replay must never call tools")
    effective_tools, versions, profile_rev = _snapshot_effective_tool_versions(capability_snapshot)
    clean_tool = _sanitize_text(tool_id, max_chars=120)
    if not clean_tool or clean_tool not in effective_tools:
        raise ToolExperienceError(
            "canary_tool_not_authorized",
            403,
            f"Tool {clean_tool!r} is not in current authorized effective_tools snapshot",
        )
    if not isinstance(frozen_input, Mapping) or not frozen_input:
        raise ToolExperienceError("frozen_input_required", 422, "frozen_input object is required")
    violations = _scan_forbidden_privacy_keys(frozen_input)
    if violations:
        raise ToolExperienceError(
            "privacy_violation_forbidden_field",
            403,
            f"frozen_input contains forbidden secret field(s): {', '.join(violations[:5])}",
        )
    n_runs = max(2, min(int(repeats), MAX_CANARY_REPEATS))
    input_digest = "sha256:" + _stable_digest(dict(frozen_input))

    runs: list[dict[str, Any]] = []
    durations: list[int] = []
    metered_totals: dict[str, float] = {}
    unknown_cost_runs = 0
    failure_cases: list[dict[str, Any]] = []

    for idx in range(1, n_runs + 1):
        started = time.monotonic()
        try:
            res = invoke_tool(clean_tool, copy.deepcopy(dict(frozen_input)))
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            if not isinstance(res, Mapping):
                raise RuntimeError("invalid_tool_response")
            outcome = str(res.get("outcome_category") or res.get("outcome") or "success").strip().lower()
            if outcome in {"ok", "completed", "recorded"}:
                outcome = "success"
            cost = res.get("cost") if isinstance(res.get("cost"), Mapping) else {}
            amt = cost.get("amount")
            billing_kind = str(cost.get("billing_kind") or "").strip().lower()
            cost_src = str(cost.get("source") or "").strip().lower()
            if (
                isinstance(amt, (int, float))
                and not isinstance(amt, bool)
                and billing_kind == "owner_metered"
                and cost_src not in {"", "unknown", "none", "inferred"}
            ):
                curr = str(cost.get("currency") or "unknown")
                metered_totals[curr] = round(metered_totals.get(curr, 0.0) + float(amt), 8)
                cost_known = True
            else:
                unknown_cost_runs += 1
                cost_known = False
            durations.append(elapsed_ms)
            row = {
                "run_index": idx,
                "outcome_category": outcome,
                "monotonic_duration_ms": elapsed_ms,
                "cost_known": cost_known,
                "receipt_ref": _sanitize_text(res.get("receipt_ref") or res.get("work_ref") or "", max_chars=160) or None,
            }
            runs.append(row)
            if outcome != "success":
                failure_cases.append(row)
        except Exception as exc:
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            durations.append(elapsed_ms)
            unknown_cost_runs += 1
            row = {
                "run_index": idx,
                "outcome_category": "upstream_error",
                "monotonic_duration_ms": elapsed_ms,
                "cost_known": False,
                "error_type": type(exc).__name__,
            }
            runs.append(row)
            failure_cases.append(row)

    lat = _compute_latency_summary(durations)
    variance_ms2 = round(float(statistics.pvariance(durations)), 2) if len(durations) >= 2 else 0.0
    return {
        "schema_version": TOOL_EXPERIENCE_CANARY_SCHEMA_VERSION,
        "mode": "authorized_live_tool_canary",
        "persona_id": persona_id,
        "tenant_id": tenant_id,
        "tool_id": clean_tool,
        "tool_version": versions.get(clean_tool, "unknown"),
        "profile_revision": profile_rev or "unknown",
        "input_digest": input_digest,
        "repeats": n_runs,
        "success_count": sum(1 for r in runs if r["outcome_category"] == "success"),
        "failure_count": len(failure_cases),
        "latency_summary": {**lat, "variance_ms2": variance_ms2},
        "cost_summary": {
            "owner_metered_totals_by_currency": metered_totals,
            "unknown_cost_runs": unknown_cost_runs,
        },
        "runs": runs,
        "failure_cases": failure_cases,
    }


# ---------------------------------------------------------------------------
# HTTP Routes & Strictly Read-Only Acceptance Probe
# ---------------------------------------------------------------------------

class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SynthesizeToolExperienceRequest(_StrictModel):
    hypothesis_class: str = Field(min_length=1, max_length=120)
    target_tool: str = Field(min_length=1, max_length=120)
    applicable_data: dict[str, Any] = Field(default_factory=dict)
    synonym_map: dict[str, str] = Field(default_factory=dict)
    data_provider_map: dict[str, str] = Field(default_factory=dict)
    market_regime_context: dict[str, Any] = Field(default_factory=dict)
    cycle_ids: list[str] = Field(default_factory=list, max_length=16)
    supersedes: list[str] = Field(default_factory=list, max_length=8)
    min_real_works: int = Field(default=MIN_REAL_WORKS_FOR_EXPERIENCE, ge=1, le=50)
    deliver_now: bool = True


def register_tool_experience_routes(
    app: Any,
    persona_owner: Any,
    harness_owner: Any,
    measurement_owner: PersistentToolMeasurementOwner,
    *,
    experience_owner: PersistentToolExperienceOwner | None = None,
) -> PersistentToolExperienceOwner:
    """Mount tenant-scoped tool experience routes on the existing Persona owner FastAPI app."""
    from fastapi import Header, HTTPException
    from fastapi.responses import JSONResponse
    from services.persona.write_owner import (
        PersonaAuthorityError,
        PersonaNotFound,
        _AUTHENTICATED_MUTATION_ROLES,
        _AUTHENTICATED_READ_ROLES,
        _require_persona_plane_owner,
        resolve_persona_tenant_scope,
    )

    exp_owner = experience_owner or PersistentToolExperienceOwner(
        persona_owner, harness_owner, measurement_owner
    )

    @app.post("/api/personas/{persona_id}/tool-experiences/synthesize", status_code=201)
    def synthesize_persona_tool_experience(
        persona_id: str,
        body: SynthesizeToolExperienceRequest,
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
            result = exp_owner.synthesize_and_deliver(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                hypothesis_class=body.hypothesis_class,
                target_tool=body.target_tool,
                actor_id=authority.actor_id,
                applicable_data=body.applicable_data,
                synonym_map=body.synonym_map,
                data_provider_map=body.data_provider_map,
                market_regime_context=body.market_regime_context,
                cycle_ids=body.cycle_ids,
                supersedes=body.supersedes,
                min_real_works=body.min_real_works,
                deliver_now=body.deliver_now,
            )
        except PersonaNotFound as exc:
            raise HTTPException(404, detail={"reason": "persona_not_found", "message": str(exc)}) from exc
        except ToolExperienceError as exc:
            raise HTTPException(
                exc.status_code,
                detail={"reason": exc.reason, "message": exc.detail, **exc.extra},
            ) from exc
        status_code = 200 if (not result.get("write_eligible") or result.get("already_present")) else 201
        return JSONResponse(status_code=status_code, content=result)

    @app.get("/api/personas/{persona_id}/tool-experiences")
    def get_persona_tool_experiences(
        persona_id: str,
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
            return exp_owner.list_experiences(persona_id=persona_id, tenant_id=admitted_tenant)
        except PersonaNotFound as exc:
            raise HTTPException(404, detail={"reason": "persona_not_found", "message": str(exc)}) from exc
        except ToolExperienceError as exc:
            raise HTTPException(
                exc.status_code,
                detail={"reason": exc.reason, "message": exc.detail, **exc.extra},
            ) from exc

    return exp_owner


def _jwt_sub_hint(token: str) -> str:
    """Best-effort extract JWT 'sub' claim for actor_id query binding (never used for trust)."""
    import base64
    parts = str(token or "").strip().split(".")
    if len(parts) != 3:
        return ""
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return str(claims.get("sub") or "").strip() if isinstance(claims, Mapping) else ""
    except Exception:
        return ""


def _jwt_roles_hint(token: str) -> set[str]:
    """Best-effort extract JWT 'roles' (or fallback 'role') claim for query binding (never used for trust)."""
    import base64
    parts = str(token or "").strip().split(".")
    if len(parts) != 3:
        return set()
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(claims, Mapping):
            return set()
        raw_roles = claims.get("roles")
        if raw_roles is None:
            raw_roles = claims.get("role")
        if isinstance(raw_roles, list):
            return {str(r).strip() for r in raw_roles if str(r or "").strip()}
        if isinstance(raw_roles, str) and raw_roles.strip():
            return {r.strip() for r in raw_roles.split(",") if r.strip()}
        return set()
    except Exception:
        return set()


def _parse_optional_utc_expires_at(raw_expires_at: Any) -> tuple[bool, datetime | None]:
    """Parse an optional timezone-aware ISO-8601 expires_at into (valid, utc_datetime_or_none)."""
    if raw_expires_at is None:
        return True, None
    if not isinstance(raw_expires_at, str) or not raw_expires_at.strip():
        return False, None
    candidate = raw_expires_at.strip()
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return False, None
    if parsed.tzinfo is None:
        return False, None
    return True, parsed.astimezone(timezone.utc)


def _is_valid_unexpired_expires_at(raw_expires_at: Any, *, now_dt: datetime) -> bool:
    """Return True when expires_at is omitted or is a valid timezone-aware future timestamp."""
    valid, parsed_utc = _parse_optional_utc_expires_at(raw_expires_at)
    return valid and (parsed_utc is None or parsed_utc > now_dt)


def _is_valid_owner_delivered_receipt(
    receipt: Any,
    *,
    expected_event_id: str,
    expected_persona_id: str,
) -> set[str] | None:
    """Validate an owner row's memory_receipt against learn_feedback_writeback._result."""
    if not isinstance(receipt, Mapping):
        return None
    if not isinstance(receipt.get("created"), bool):
        return None
    raw_eid = receipt.get("source_event_id")
    raw_etype = receipt.get("source_event_type")
    raw_sponsor = receipt.get("sponsor_persona_id")
    if not isinstance(raw_eid, str) or raw_eid.strip() != expected_event_id:
        return None
    if not isinstance(raw_etype, str) or raw_etype.strip() != "harness_experience":
        return None
    if not isinstance(raw_sponsor, str) or raw_sponsor.strip() != expected_persona_id:
        return None
    contrib = receipt.get("contributing_persona_ids")
    if (
        not isinstance(contrib, list)
        or len(contrib) != 1
        or not isinstance(contrib[0], str)
        or contrib[0].strip() != expected_persona_id
    ):
        return None
    raw_scope = receipt.get("relevance_scope")
    if not isinstance(raw_scope, str) or raw_scope.strip() != "persona_private":
        return None
    if receipt.get("persona_only") is not True:
        return None
    if "institutional_entry_id" not in receipt or receipt.get("institutional_entry_id") is not None:
        return None
    raw_inst_ids = receipt.get("institutional_entry_ids")
    if not isinstance(raw_inst_ids, list) or len(raw_inst_ids) != 0:
        return None
    raw_mids = receipt.get("persona_memory_ids")
    if (
        not isinstance(raw_mids, list)
        or len(raw_mids) != 1
        or not isinstance(raw_mids[0], str)
        or not raw_mids[0].strip()
    ):
        return None
    return {raw_mids[0].strip()}


def _is_valid_private_tool_experience_entry(
    entry: Mapping[str, Any],
    *,
    persona_id: str,
    tenant_id: str,
    now_dt: datetime | None = None,
) -> bool:
    """Verify strict tenant/persona/private scoping, inner/outer identity, expiry, and schema."""
    resolved_now = now_dt if now_dt is not None else _utc_now()
    for field_name, expected in (
        ("persona_id", persona_id),
        ("tenant_id", tenant_id),
        ("relevance_scope", "persona_private"),
        ("source_event_type", "harness_experience"),
        ("write_authority", "persona-svc"),
    ):
        raw_val = entry.get(field_name)
        if not isinstance(raw_val, str) or raw_val.strip() != expected:
            return False
    if entry.get("superseded_by") or entry.get("archived_at"):
        return False
    if not _is_valid_unexpired_expires_at(entry.get("expires_at"), now_dt=resolved_now):
        return False
    raw_mid = entry.get("memory_id")
    raw_eid = entry.get("source_event_id")
    if not isinstance(raw_mid, str) or not raw_mid.strip():
        return False
    if not isinstance(raw_eid, str) or not raw_eid.strip():
        return False
    clean_eid = raw_eid.strip()
    content = entry.get("content")
    if not isinstance(content, Mapping):
        return False
    sp = content.get("structured_payload")
    if not isinstance(sp, Mapping):
        return False
    if sp.get("expires_at") is not None and not _is_valid_unexpired_expires_at(
        sp.get("expires_at"), now_dt=resolved_now
    ):
        return False
    sp_etype = sp.get("source_event_type")
    if not isinstance(sp_etype, str) or sp_etype.strip() != "harness_experience":
        return False
    sp_eid = sp.get("source_event_id")
    if not isinstance(sp_eid, str) or sp_eid.strip() != clean_eid:
        return False
    sp_sponsor = sp.get("sponsor_persona_id")
    if not isinstance(sp_sponsor, str) or sp_sponsor.strip() != persona_id:
        return False
    sp_contrib = sp.get("contributing_persona_ids")
    if (
        not isinstance(sp_contrib, list)
        or len(sp_contrib) != 1
        or not isinstance(sp_contrib[0], str)
        or sp_contrib[0].strip() != persona_id
    ):
        return False
    if "persona_id" in sp and (
        not isinstance(sp.get("persona_id"), str) or sp["persona_id"].strip() != persona_id
    ):
        return False
    if "tenant_id" in sp and (
        not isinstance(sp.get("tenant_id"), str) or sp["tenant_id"].strip() != tenant_id
    ):
        return False
    if "relevance_scope" in sp and (
        not isinstance(sp.get("relevance_scope"), str)
        or sp["relevance_scope"].strip() != "persona_private"
    ):
        return False
    if "persona_only" in sp and sp.get("persona_only") is not True:
        return False
    if sp.get("experience_kind") != TOOL_EXPERIENCE_KIND:
        return False
    te = sp.get("tool_experience")
    if not isinstance(te, Mapping):
        return False
    if "persona_id" in te and (
        not isinstance(te.get("persona_id"), str) or te["persona_id"].strip() != persona_id
    ):
        return False
    if "tenant_id" in te and (
        not isinstance(te.get("tenant_id"), str) or te["tenant_id"].strip() != tenant_id
    ):
        return False
    if "source_event_id" in te and (
        not isinstance(te.get("source_event_id"), str)
        or te["source_event_id"].strip() != clean_eid
    ):
        return False
    if te.get("schema_version") != TOOL_EXPERIENCE_SCHEMA_VERSION:
        return False
    if _scan_forbidden_privacy_keys(te):
        return False
    try:
        _validate_tool_experience_v1_contract(te)
    except (TypeError, ValueError):
        return False
    return True


def _is_valid_institutional_entry(
    entry: Any,
    *,
    tenant_id: str,
    now_dt: datetime | None = None,
) -> bool:
    """Verify required shape, active unexpired state, and tenant/event consistency on one institutional hit."""
    if not isinstance(entry, Mapping):
        return False
    resolved_now = now_dt if now_dt is not None else _utc_now()
    raw_entry_id = entry.get("entry_id")
    raw_eid = entry.get("source_event_id")
    if not isinstance(raw_entry_id, str) or not raw_entry_id.strip():
        return False
    if not isinstance(raw_eid, str) or not raw_eid.strip():
        return False
    if entry.get("superseded_by") or entry.get("archived_at"):
        return False
    if not _is_valid_unexpired_expires_at(entry.get("expires_at"), now_dt=resolved_now):
        return False
    raw_tenant = entry.get("tenant_id")
    if raw_tenant is None:
        if tenant_id != "default":
            return False
    elif not isinstance(raw_tenant, str) or raw_tenant.strip() != tenant_id:
        return False
    content = entry.get("content")
    if not isinstance(content, Mapping):
        return False
    sp = content.get("structured_payload")
    if sp is not None:
        if not isinstance(sp, Mapping):
            return False
        if sp.get("expires_at") is not None and not _is_valid_unexpired_expires_at(
            sp.get("expires_at"), now_dt=resolved_now
        ):
            return False
        if "tenant_id" in sp and (
            not isinstance(sp.get("tenant_id"), str) or sp["tenant_id"].strip() != tenant_id
        ):
            return False
        if "source_event_id" in sp and (
            not isinstance(sp.get("source_event_id"), str)
            or sp["source_event_id"].strip() != raw_eid.strip()
        ):
            return False
    return True


def probe_p3b_tool_experience(
    *,
    persona_url: str,
    memory_url: str,
    persona_id: str,
    tenant_id: str,
    persona_auth_token: str = "",
    memory_reader_token: str = "",
    memory_reader_actor_id: str = "",
    memory_reader_actor_roles: Sequence[str] | None = None,
    other_persona_id: str = "",
    other_persona_token: str = "",
    limit: int = 20,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Executable strictly read-only acceptance probe for P3-B tool experience writeback & isolation."""
    p_root = str(persona_url or "").strip().rstrip("/")
    m_root = str(memory_url or "").strip().rstrip("/")
    clean_persona = str(persona_id or "").strip()
    clean_tenant = str(tenant_id or "").strip()
    if not p_root or not m_root or not clean_persona or not clean_tenant:
        raise ValueError("persona_url, memory_url, persona_id, and tenant_id are required")
    if _validate_memory_api_url(p_root):
        raise ValueError("persona_url_invalid")
    if _validate_memory_api_url(m_root):
        raise ValueError("memory_url_invalid")

    effective_limit = max(1, min(int(limit), 50))
    http_statuses: dict[str, int | None] = {}
    errors: dict[str, str] = {}

    p_headers: dict[str, str] = {"Accept": "application/json", "X-Tenant-Id": clean_tenant}
    if persona_auth_token:
        p_headers["Authorization"] = f"Bearer {persona_auth_token}"
    enc_pid = urllib.parse.quote(clean_persona, safe="")
    pe_res = _safe_http_get_json(f"{p_root}/api/personas/{enc_pid}/tool-experiences", p_headers, timeout_seconds)
    pe_body = pe_res["body"]
    http_statuses["persona_owner"] = pe_res["status"]

    owner_experience_count = 0
    owner_pending_count = 0
    owner_delivered_invalid_receipt_count = 0
    all_owner_delivered_receipts: dict[str, tuple[set[str], datetime | None]] = {}
    seen_owner_eids: set[str] = set()
    owner_mid_to_event: dict[str, str] = {}
    pe_ok = False
    if not pe_res["ok"]:
        errors["persona_owner"] = str(pe_res["error"] or "persona_owner_error")
    elif not isinstance(pe_body, Mapping):
        errors["persona_owner"] = "persona_owner_response_malformed"
    else:
        raw_exps = pe_body.get("experiences")
        raw_count = pe_body.get("count")
        header_valid = (
            pe_body.get("schema_version") == TOOL_EXPERIENCE_SCHEMA_VERSION
            and pe_body.get("persona_id") == clean_persona
            and pe_body.get("tenant_id") == clean_tenant
            and isinstance(raw_exps, list)
            and isinstance(raw_count, int)
            and not isinstance(raw_count, bool)
            and raw_count == len(raw_exps)
            and raw_count <= MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
            and (
                "projection_enabled" not in pe_body
                or isinstance(pe_body.get("projection_enabled"), bool)
            )
        )
        if not header_valid:
            errors["persona_owner"] = "persona_owner_schema_invalid"
        else:
            owner_experience_count = raw_count
            seen_owner_memory_ids: set[str] = set()
            rows_valid = True
            for row in raw_exps:
                if not isinstance(row, Mapping):
                    rows_valid = False
                    break
                eid = row.get("source_event_id")
                row_status = row.get("status")
                if (
                    not isinstance(eid, str)
                    or not eid.strip()
                    or eid.strip() in seen_owner_eids
                    or not isinstance(row_status, str)
                    or row_status not in {"delivered", "pending"}
                ):
                    rows_valid = False
                    break
                exp_valid, parsed_exp_dt = _parse_optional_utc_expires_at(row.get("expires_at"))
                if not exp_valid:
                    rows_valid = False
                    break
                clean_eid = eid.strip()
                seen_owner_eids.add(clean_eid)
                if row_status == "pending":
                    owner_pending_count += 1
                else:
                    valid_mids = _is_valid_owner_delivered_receipt(
                        row.get("memory_receipt"),
                        expected_event_id=clean_eid,
                        expected_persona_id=clean_persona,
                    )
                    if valid_mids is None or not valid_mids.isdisjoint(seen_owner_memory_ids):
                        owner_delivered_invalid_receipt_count += 1
                    else:
                        seen_owner_memory_ids.update(valid_mids)
                        all_owner_delivered_receipts[clean_eid] = (valid_mids, parsed_exp_dt)
                        for mid in valid_mids:
                            owner_mid_to_event[mid] = clean_eid
            if not rows_valid:
                errors["persona_owner"] = "persona_owner_experience_row_invalid"
            else:
                pe_ok = True

    resolved_roles = _select_http_reader_roles(memory_reader_token, memory_reader_actor_roles)
    reader_actor = (
        str(memory_reader_actor_id or "").strip()
        or _jwt_sub_hint(memory_reader_token)
        or f"probe:{clean_persona}"
    )

    health_res = _safe_http_get_json(
        f"{m_root}/api/memory/health",
        {"Accept": "application/json"},
        timeout_seconds,
    )
    http_statuses["memory_health"] = health_res["status"]
    health_body = health_res["body"]
    health_caps = health_body.get("capabilities") if isinstance(health_body, Mapping) else None
    memory_read_only_supported = bool(
        health_res["ok"]
        and isinstance(health_body, Mapping)
        and health_body.get("service") == "memory"
        and isinstance(health_caps, Mapping)
        and health_caps.get("retrieve_read_only") is True
    )
    if not memory_read_only_supported:
        errors["memory_health"] = (
            str(health_res["error"] or "memory_health_error")
            if not health_res["ok"]
            else "memory_read_only_retrieve_unsupported"
        )
        own_ok = False
        own_entries: list[dict[str, Any]] = []
        inst_ok = False
        inst_entries: list[dict[str, Any]] = []
        errors["memory_persona"] = "memory_read_only_retrieve_unsupported"
        errors["memory_institutional"] = "memory_read_only_retrieve_unsupported"
    else:
        own_res = _http_get_memory_retrieve(
            memory_url=m_root,
            auth_token=memory_reader_token,
            tenant_id=clean_tenant,
            scope="persona",
            actor_id=reader_actor,
            actor_roles=resolved_roles,
            session_id="p3b-readonly-probe",
            persona_id=clean_persona,
            session_persona_id=clean_persona,
            limit=effective_limit,
            timeout_seconds=timeout_seconds,
            read_only=True,
        )
        own_ok = bool(own_res["ok"])
        own_entries = own_res["entries"]
        http_statuses["memory_persona"] = own_res["status"]
        if not own_ok:
            errors["memory_persona"] = str(own_res["error"] or "memory_persona_error")

        inst_res = _http_get_memory_retrieve(
            memory_url=m_root,
            auth_token=memory_reader_token,
            tenant_id=clean_tenant,
            scope="institutional",
            actor_id=reader_actor,
            actor_roles=resolved_roles,
            session_id="p3b-readonly-probe-inst",
            limit=effective_limit,
            timeout_seconds=timeout_seconds,
            read_only=True,
        )
        inst_ok = bool(inst_res["ok"])
        inst_entries = inst_res["entries"]
        http_statuses["memory_institutional"] = inst_res["status"]
        if not inst_ok:
            errors["memory_institutional"] = str(inst_res["error"] or "memory_institutional_error")

    now_dt = _utc_now()
    owner_delivered_receipts: dict[str, set[str]] = {}
    owner_expired_delivered_eids: set[str] = set()
    for eid, (mids, exp_dt) in all_owner_delivered_receipts.items():
        if exp_dt is not None and exp_dt <= now_dt:
            owner_expired_delivered_eids.add(eid)
        else:
            owner_delivered_receipts[eid] = mids
    seen_own_memory_ids: set[str] = set()
    duplicate_own_memory_ids = False
    invalid_own_entry_count = 0
    valid_own_entries: list[dict[str, Any]] = []
    own_memory_pairs: dict[str, set[str]] = {}
    own_mid_to_event: dict[str, str] = {}
    if own_ok:
        for entry in own_entries:
            raw_mid = entry.get("memory_id")
            mid = raw_mid.strip() if isinstance(raw_mid, str) else ""
            if mid and mid in seen_own_memory_ids:
                duplicate_own_memory_ids = True
                continue
            if mid:
                seen_own_memory_ids.add(mid)
            if not _is_valid_private_tool_experience_entry(
                entry,
                persona_id=clean_persona,
                tenant_id=clean_tenant,
                now_dt=now_dt,
            ):
                invalid_own_entry_count += 1
                continue
            eid = entry["source_event_id"].strip()
            valid_own_entries.append(entry)
            own_memory_pairs.setdefault(eid, set()).add(mid)
            own_mid_to_event[mid] = eid
        if duplicate_own_memory_ids:
            own_ok = False
            errors["memory_persona"] = "memory_duplicate_entry_id"
        elif invalid_own_entry_count > 0:
            errors["memory_persona"] = "memory_persona_entry_invalid"
    own_event_ids = set(own_memory_pairs)

    inst_event_ids: set[str] = set()
    inst_has_tool_experience = False
    if inst_ok:
        seen_inst_entry_ids: set[str] = set()
        invalid_inst_entry = False
        for entry in inst_entries:
            if not _is_valid_institutional_entry(entry, tenant_id=clean_tenant, now_dt=now_dt):
                invalid_inst_entry = True
            else:
                clean_inst_id = entry["entry_id"].strip()
                if clean_inst_id in seen_inst_entry_ids:
                    invalid_inst_entry = True
                else:
                    seen_inst_entry_ids.add(clean_inst_id)
            raw_eid = entry.get("source_event_id")
            if isinstance(raw_eid, str) and raw_eid.strip():
                inst_event_ids.add(raw_eid.strip())
            content = entry.get("content")
            sp = content.get("structured_payload") if isinstance(content, Mapping) else None
            if isinstance(sp, Mapping):
                sp_eid = sp.get("source_event_id")
                if isinstance(sp_eid, str) and sp_eid.strip():
                    inst_event_ids.add(sp_eid.strip())
                if (
                    sp.get("experience_kind") == TOOL_EXPERIENCE_KIND
                    or sp.get("tool_experience") is not None
                ):
                    inst_has_tool_experience = True
        if invalid_inst_entry:
            inst_ok = False
            errors["memory_institutional"] = "memory_institutional_entry_invalid"

    all_private = (
        own_ok
        and len(own_entries) > 0
        and invalid_own_entry_count == 0
        and not duplicate_own_memory_ids
    )

    matched_event_ids = {
        eid
        for eid in (set(owner_delivered_receipts) & own_event_ids)
        if len(own_memory_pairs[eid]) == 1
        and own_memory_pairs[eid] == owner_delivered_receipts[eid]
        and all(owner_mid_to_event.get(mid) == eid for mid in own_memory_pairs[eid])
    }
    receipt_mismatched_event_ids = {
        eid
        for eid in (set(owner_delivered_receipts) & own_event_ids)
        if own_memory_pairs[eid] != owner_delivered_receipts[eid]
    }
    for eid, mids in own_memory_pairs.items():
        if len(mids) != 1:
            receipt_mismatched_event_ids.add(eid)
    owner_non_delivered_eids = seen_owner_eids - set(owner_delivered_receipts)
    receipt_mismatched_event_ids.update(own_event_ids & owner_non_delivered_eids)
    receipt_mismatched_memory_ids: set[str] = set()
    for mid, mem_eid in own_mid_to_event.items():
        owner_eid = owner_mid_to_event.get(mid)
        if owner_eid is not None and owner_eid != mem_eid:
            receipt_mismatched_memory_ids.add(mid)
            receipt_mismatched_event_ids.add(mem_eid)
    if receipt_mismatched_event_ids or receipt_mismatched_memory_ids:
        errors["owner_memory_receipt"] = "owner_memory_receipt_mismatch"

    memory_window_saturated = (
        own_ok
        and invalid_own_entry_count == 0
        and not duplicate_own_memory_ids
        and len(valid_own_entries) >= effective_limit
    )
    owner_outbox_at_cap = pe_ok and owner_experience_count == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
    memory_window_truncated = memory_window_saturated and len(owner_delivered_receipts) > len(matched_event_ids)

    cross_verified = (
        pe_ok
        and own_ok
        and invalid_own_entry_count == 0
        and not duplicate_own_memory_ids
        and owner_delivered_invalid_receipt_count == 0
        and len(owner_delivered_receipts) > 0
        and len(valid_own_entries) > 0
        and len(matched_event_ids) > 0
        and len(receipt_mismatched_event_ids) == 0
        and len(receipt_mismatched_memory_ids) == 0
        and (memory_window_saturated or set(owner_delivered_receipts).issubset(matched_event_ids))
        and (owner_outbox_at_cap or own_event_ids.issubset(matched_event_ids))
    )

    zero_institutional_leakage = (
        inst_ok
        and not inst_has_tool_experience
        and len((own_event_ids | seen_owner_eids) & inst_event_ids) == 0
    )

    privacy_clean = (
        pe_ok
        and own_ok
        and inst_ok
        and len(_scan_forbidden_privacy_keys(pe_body)) == 0
        and len(_scan_forbidden_privacy_keys(own_entries)) == 0
        and len(_scan_forbidden_privacy_keys(inst_entries)) == 0
    )

    checks: dict[str, bool] = {
        "persona_tool_experiences_readback_ok": pe_ok,
        "memory_read_only_retrieve_supported": memory_read_only_supported,
        "independent_memory_readback_ok": own_ok,
        "all_entries_persona_private": all_private,
        "owner_memory_receipt_cross_verified": cross_verified,
        "zero_institutional_leakage": zero_institutional_leakage,
        "privacy_clean": privacy_clean,
    }

    if other_persona_id:
        clean_other = str(other_persona_id).strip()
        if not clean_other or clean_other == clean_persona:
            checks["cross_persona_recall_denied"] = False
            errors["memory_cross_persona"] = "other_persona_id_must_differ"
        elif not memory_read_only_supported:
            checks["cross_persona_recall_denied"] = False
            errors["memory_cross_persona"] = "memory_read_only_retrieve_unsupported"
        else:
            cross_token = str(other_persona_token or "").strip() or str(memory_reader_token or "").strip()
            cross_actor = _jwt_sub_hint(cross_token) or clean_other
            cross_headers: dict[str, str] = {"Accept": "application/json", "X-Tenant-Id": clean_tenant}
            if cross_token:
                cross_headers["Authorization"] = f"Bearer {cross_token}"
            cross_url, _ = _build_memory_retrieve_url_and_roles(
                memory_api_url=m_root,
                auth_token=cross_token,
                scope="persona",
                actor_id=cross_actor,
                actor_roles=("persona_session",),
                session_id=f"p3b-probe-cross-{clean_other}",
                persona_id=clean_persona,
                session_persona_id=clean_other,
                default_actor_prefix="probe",
                limit=effective_limit,
                read_only=True,
            )
            cross_res = _safe_http_get_json(cross_url, cross_headers, timeout_seconds)
            http_statuses["memory_cross_persona"] = cross_res["status"]
            cross_body = cross_res["body"]
            cross_detail = cross_body.get("detail") if isinstance(cross_body, Mapping) else None
            cross_denied = (
                cross_res["status"] == 403
                and isinstance(cross_detail, Mapping)
                and str(cross_detail.get("error") or "") == "memory_retrieve_unauthorized"
                and str(cross_detail.get("reason") or "") == "persona_scope_mismatch"
            )
            checks["cross_persona_recall_denied"] = cross_denied
            if not cross_denied:
                if cross_res["status"] == 403:
                    errors["memory_cross_persona"] = "unexpected_403_reason"
                elif cross_res["error"]:
                    errors["memory_cross_persona"] = str(cross_res["error"])
                else:
                    errors["memory_cross_persona"] = f"unexpected_status:{cross_res['status']}"

    return {
        "schema_version": TOOL_EXPERIENCE_PROBE_SCHEMA_VERSION,
        "ok": all(checks.values()),
        "read_only": True,
        "persona_url": p_root,
        "memory_url": m_root,
        "persona_id": clean_persona,
        "tenant_id": clean_tenant,
        "memory_reader_roles": list(resolved_roles),
        "memory_limit": effective_limit,
        "owner_experience_count": owner_experience_count,
        "owner_delivered_experience_count": len(owner_delivered_receipts),
        "owner_expired_delivered_experience_count": len(owner_expired_delivered_eids),
        "owner_pending_experience_count": owner_pending_count,
        "owner_delivered_invalid_receipt_count": owner_delivered_invalid_receipt_count,
        "memory_experience_count": len(valid_own_entries),
        "matched_experience_count": len(matched_event_ids),
        "memory_window_truncated": memory_window_truncated,
        "memory_source_event_ids": sorted(own_event_ids),
        "http_statuses": http_statuses,
        "errors": errors,
        "checks": checks,
    }


_ALLOWED_CLI_READER_ROLE_PROFILES = frozenset({
    "persona_session",
    "persona_memory_reader",
})


def _redact_p3b_probe_report_for_cli(report: Mapping[str, Any]) -> dict[str, Any]:
    """Emit strictly anonymous counts, HTTP statuses, checks, and summary for CLI acceptance."""
    raw_roles = report.get("memory_reader_roles")
    roles_list = [str(r).strip() for r in raw_roles if str(r).strip()] if isinstance(raw_roles, Sequence) and not isinstance(raw_roles, (str, bytes)) else []
    if len(roles_list) == 1 and roles_list[0] in _ALLOWED_CLI_READER_ROLE_PROFILES:
        role_profile = roles_list[0]
    elif not roles_list:
        role_profile = "none"
    else:
        role_profile = "other"

    checks = dict(report.get("checks") or {})
    errors = dict(report.get("errors") or {})
    passed_checks = sum(1 for v in checks.values() if v is True)
    total_checks = len(checks)
    matched = int(report.get("matched_experience_count") or 0)
    delivered = int(report.get("owner_delivered_experience_count") or 0)
    if report.get("ok"):
        summary = f"passed {passed_checks}/{total_checks} checks (matched={matched}/{delivered})"
    else:
        summary = f"failed {passed_checks}/{total_checks} checks (errors={len(errors)}, matched={matched}/{delivered})"

    return {
        "schema_version": report.get("schema_version", TOOL_EXPERIENCE_PROBE_SCHEMA_VERSION),
        "ok": bool(report.get("ok")),
        "read_only": True,
        "summary": summary,
        "memory_reader_role_profile": role_profile,
        "memory_reader_role_count": len(roles_list),
        "memory_limit": int(report.get("memory_limit") or 0),
        "owner_experience_count": int(report.get("owner_experience_count") or 0),
        "owner_delivered_experience_count": delivered,
        "owner_expired_delivered_experience_count": int(
            report.get("owner_expired_delivered_experience_count") or 0
        ),
        "owner_pending_experience_count": int(report.get("owner_pending_experience_count") or 0),
        "owner_delivered_invalid_receipt_count": int(
            report.get("owner_delivered_invalid_receipt_count") or 0
        ),
        "memory_experience_count": int(report.get("memory_experience_count") or 0),
        "matched_experience_count": matched,
        "memory_window_truncated": bool(report.get("memory_window_truncated")),
        "http_statuses": dict(report.get("http_statuses") or {}),
        "errors": errors,
        "checks": checks,
    }


def _cli_error_code_from_exception(exc: BaseException) -> str:
    """Return a fixed anonymous error code without echoing raw URLs, IDs, or exception text."""
    if isinstance(exc, ValueError):
        msg = str(exc).strip()
        if msg in {"persona_url_invalid", "memory_url_invalid"}:
            return msg
        if msg == "persona_url, memory_url, persona_id, and tenant_id are required":
            return "probe_required_arguments_missing"
        return "probe_invalid_argument"
    if isinstance(exc, TimeoutError):
        return "read_timeout"
    if isinstance(exc, http.client.HTTPException):
        return "http_protocol_error"
    if isinstance(exc, (urllib.error.URLError, OSError)):
        return "transport_unavailable"
    return "probe_execution_error"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P3-B Tool Usage Experience read-only acceptance probe.")
    parser.add_argument("--probe", action="store_true", help="Run read-only probe against Persona & Memory owners.")
    parser.add_argument("--persona-url", default="http://127.0.0.1:8105", help="Persona owner base URL.")
    parser.add_argument("--memory-url", default="http://127.0.0.1:8086", help="Memory owner base URL.")
    parser.add_argument("--persona-id", default="", help="Target Persona ID.")
    parser.add_argument("--tenant-id", default="", help="Authenticated tenant ID.")
    parser.add_argument("--persona-auth-token", default="", help="Optional bearer token for Persona owner.")
    parser.add_argument("--memory-reader-token", default="", help="Optional bearer token for Memory owner.")
    parser.add_argument("--memory-reader-actor-id", default="", help="Optional actor_id matching Memory reader token sub.")
    parser.add_argument(
        "--memory-reader-actor-roles",
        default="",
        help="Optional comma-separated actor_roles overriding JWT role selection.",
    )
    parser.add_argument("--other-persona-id", default="", help="Optional second Persona ID for isolation check.")
    parser.add_argument("--other-persona-token", default="", help="Optional bearer token for second Persona.")
    parser.add_argument("--limit", type=int, default=20, help="Bounded Memory retrieve limit (1-50).")
    parser.add_argument("--timeout", type=float, default=5.0, help="HTTP timeout seconds.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.probe:
        parser.print_help()
        return 2
    parsed_roles = (
        tuple(r.strip() for r in str(args.memory_reader_actor_roles).split(",") if r.strip())
        if str(args.memory_reader_actor_roles or "").strip()
        else None
    )
    try:
        report = probe_p3b_tool_experience(
            persona_url=args.persona_url,
            memory_url=args.memory_url,
            persona_id=args.persona_id,
            tenant_id=args.tenant_id,
            persona_auth_token=args.persona_auth_token,
            memory_reader_token=args.memory_reader_token,
            memory_reader_actor_id=args.memory_reader_actor_id,
            memory_reader_actor_roles=parsed_roles,
            other_persona_id=args.other_persona_id,
            other_persona_token=args.other_persona_token,
            limit=args.limit,
            timeout_seconds=args.timeout,
        )
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        err_code = _cli_error_code_from_exception(exc)
        print(
            json.dumps(
                {
                    "schema_version": TOOL_EXPERIENCE_PROBE_SCHEMA_VERSION,
                    "ok": False,
                    "read_only": True,
                    "summary": f"failed ({err_code})",
                    "error": err_code,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps(_redact_p3b_probe_report_for_cli(report), indent=2, sort_keys=True))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_EXPERIENCE_TTL_DAYS",
    "MAX_CANARY_REPEATS",
    "MAX_CYCLE_SYNTHESIS_TOOLS",
    "MAX_EXPERIENCE_SOURCE_REFS",
    "MAX_EXPERIENCE_SUMMARY_CHARS",
    "MAX_OBSERVED_TOOL_EXPERIENCES",
    "MAX_OBSERVED_TOOL_EXPERIENCES_BYTES",
    "MAX_READBACK_STATUS_CACHE_ENTRIES",
    "MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES",
    "MIN_REAL_WORKS_FOR_EXPERIENCE",
    "TOOL_EXPERIENCE_CANARY_SCHEMA_VERSION",
    "TOOL_EXPERIENCE_KIND",
    "TOOL_EXPERIENCE_PROBE_SCHEMA_VERSION",
    "TOOL_EXPERIENCE_SCHEMA_VERSION",
    "PersistentToolExperienceOwner",
    "SynthesizeToolExperienceRequest",
    "ToolExperienceError",
    "build_cycle_tool_experience_writer",
    "clear_last_tool_experience_readback_status",
    "consolidate_tool_measurements_for_experience",
    "diagnose_tool_experience_readback_config",
    "evaluate_tool_experience_decisions",
    "get_last_tool_experience_readback_status",
    "probe_p3b_tool_experience",
    "project_relevant_tool_experiences",
    "read_canonical_tool_experiences_http",
    "read_canonical_tool_experiences_http_with_status",
    "register_tool_experience_routes",
    "run_authorized_tool_canary_comparison",
    "tool_experience_projection_enabled",
]
