"""Pure scheduling / due-rule evaluator for regime classifier model fits (design R11, R12).

Zero I/O, no FastAPI or store imports. The research owner calls this under its
progress lock to decide whether a daily persona cycle request should:

- ``replay`` an already-active fit run (``queued``, ``running``, ``dispatching``),
- answer ``not_due`` with the reason and ``next_due_date`` (writing nothing), or
- start a new ``regime_classifier_fit`` run (``action="run"``).

Cadence rules (all evaluated in UTC calendar days):
- Active run in progress -> replay that run.
- At most one fit run per tenant, market, and UTC day in ANY status.
- Completed fit with at least one approved model -> due after 182 days.
- Completed fit with no approved model (candidates only) -> due after 30 days.
- Unavailable or failed fit -> due on the next UTC day.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Collection, Mapping, Sequence

REGIME_FIT_ADAPTER = "regime_classifier_fit"
REGIME_FIT_ACTION_TYPE = "regime_classifier_fit"

APPROVED_CADENCE_DAYS = 182
CANDIDATES_ONLY_CADENCE_DAYS = 30
RETRY_CADENCE_DAYS = 1

DEFAULT_ACTIVE_STATUSES: frozenset[str] = frozenset({"queued", "running", "dispatching"})
CANCELED_STATUSES: frozenset[str] = frozenset({"canceled", "cancelled"})


@dataclass(frozen=True)
class RegimeFitScheduleDecision:
    action: str  # "run" | "replay" | "not_due"
    due: bool
    reason: str
    market: str
    next_due_date: str | None = None
    run_id: str | None = None
    run_status: str | None = None
    last_run_id: str | None = None
    last_run_status: str | None = None
    last_run_outcome: str | None = None


def is_regime_fit_run(run: Mapping[str, Any]) -> bool:
    """Return True when ``run`` is a regime classifier fit run."""
    return (
        run.get("adapter") == REGIME_FIT_ADAPTER
        and (run.get("parameters") or {}).get("action_type") == REGIME_FIT_ACTION_TYPE
    )


def _parse_utc_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    if len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    if text[-1] in "zZ":
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).date()


def _idempotency_key_date(run: Mapping[str, Any], tenant_id: str, market: str) -> date | None:
    key = str(run.get("idempotency_key") or "").strip()
    prefix = f"regime-fit:{tenant_id}:{market}:"
    if not key.startswith(prefix):
        return None
    return _parse_utc_date(key[len(prefix) :])


def _run_anchor_dates(run: Mapping[str, Any], tenant_id: str, market: str) -> tuple[date | None, date | None]:
    """Return ``(created_day, completed_day)`` in UTC calendar dates."""
    created_day = _parse_utc_date(run.get("created_at")) or _idempotency_key_date(run, tenant_id, market)
    completed_day = (
        _parse_utc_date(run.get("completed_at"))
        or _parse_utc_date(run.get("updated_at"))
        or created_day
    )
    return created_day, completed_day


def _has_approved_model(regime_fit: Mapping[str, Any] | None) -> bool:
    if not isinstance(regime_fit, Mapping):
        return False
    approved = regime_fit.get("approved")
    if isinstance(approved, Sequence) and not isinstance(approved, (str, bytes)):
        if any(isinstance(item, str) and item.strip() for item in approved):
            return True
    axes = regime_fit.get("axes")
    if isinstance(axes, Sequence) and not isinstance(axes, (str, bytes)):
        for axis in axes:
            if not isinstance(axis, Mapping):
                continue
            registration = axis.get("registration")
            if isinstance(registration, Mapping) and str(registration.get("status") or "").strip().lower() == "approved":
                return True
    return False


def classify_regime_fit_run(
    run: Mapping[str, Any],
    *,
    active_statuses: Collection[str] = DEFAULT_ACTIVE_STATUSES,
) -> str:
    """Classify a regime fit run as active, canceled, approved, candidates_only, unavailable, or failed."""
    status = str(run.get("status") or "").strip().lower()
    active_norm = {str(s).strip().lower() for s in active_statuses}
    if run.get("cancellation_fence") or status in CANCELED_STATUSES:
        return "canceled"
    if status in active_norm:
        return "active"
    if status == "failed":
        return "failed"
    if status == "completed":
        outcome = str(run.get("outcome") or "").strip().lower()
        raw_fit = run.get("regime_fit")
        regime_fit = raw_fit if isinstance(raw_fit, Mapping) else None
        if outcome == "regime_fit_completed" and _has_approved_model(regime_fit):
            return "approved"
        if outcome == "regime_fit_completed" and regime_fit is not None and str(regime_fit.get("status") or "").strip().lower() == "completed":
            return "candidates_only"
        if outcome in {"unavailable", "regime_fit_unavailable"} or (
            regime_fit is not None and str(regime_fit.get("status") or "").strip().lower() == "unavailable"
        ):
            return "unavailable"
        return "failed"
    return "failed"


def _run_sort_key(run: Mapping[str, Any]) -> tuple[str, str]:
    return (
        str(run.get("updated_at") or run.get("created_at") or ""),
        str(run.get("run_id") or run.get("id") or ""),
    )


def evaluate_regime_fit_schedule(
    runs: Sequence[Mapping[str, Any]],
    *,
    tenant_id: str,
    market: str = "TW",
    now: Any,
    active_statuses: Collection[str] = DEFAULT_ACTIVE_STATUSES,
) -> RegimeFitScheduleDecision:
    """Decide whether a regime model fit for ``(tenant_id, market)`` should run, replay, or wait."""
    today = _parse_utc_date(now)
    if today is None:
        raise ValueError(f"invalid now timestamp: {now!r}")

    matching = [
        r
        for r in runs
        if isinstance(r, Mapping)
        and is_regime_fit_run(r)
        and r.get("tenant_id") == tenant_id
        and str((r.get("parameters") or {}).get("market") or "TW") == market
    ]

    active_runs = [r for r in matching if classify_regime_fit_run(r, active_statuses=active_statuses) == "active"]
    if active_runs:
        active = max(active_runs, key=lambda r: (str(r.get("created_at") or ""), str(r.get("run_id") or r.get("id") or "")))
        return RegimeFitScheduleDecision(
            action="replay",
            due=False,
            reason="fit_run_active",
            market=market,
            run_id=str(active.get("run_id") or active.get("id") or ""),
            run_status=str(active.get("status") or ""),
        )

    best_key: tuple[date, str, str] | None = None
    best_due: date | None = None
    best_reason = ""
    best_run: Mapping[str, Any] | None = None

    for run in matching:
        kind = classify_regime_fit_run(run, active_statuses=active_statuses)
        created_day, completed_day = _run_anchor_dates(run, tenant_id, market)
        if kind == "approved":
            anchor = completed_day or created_day
            cadence_due = anchor + timedelta(days=APPROVED_CADENCE_DAYS) if anchor is not None else None
            reason = "recent_approved_fit"
        elif kind == "candidates_only":
            anchor = completed_day or created_day
            cadence_due = anchor + timedelta(days=CANDIDATES_ONLY_CADENCE_DAYS) if anchor is not None else None
            reason = "recent_fit_no_approved_models"
        elif kind == "unavailable":
            candidates = [d for d in (created_day, completed_day) if d is not None]
            anchor = max(candidates) if candidates else None
            cadence_due = anchor + timedelta(days=RETRY_CADENCE_DAYS) if anchor is not None else None
            reason = "recent_fit_unavailable"
        elif kind == "failed":
            candidates = [d for d in (created_day, completed_day) if d is not None]
            anchor = max(candidates) if candidates else None
            cadence_due = anchor + timedelta(days=RETRY_CADENCE_DAYS) if anchor is not None else None
            reason = "recent_fit_failed"
        else:  # canceled
            candidates = [d for d in (created_day, completed_day) if d is not None]
            anchor = max(candidates) if candidates else None
            cadence_due = anchor + timedelta(days=RETRY_CADENCE_DAYS) if anchor is not None else None
            reason = "fit_run_already_recorded_today"

        effective_due = cadence_due
        if created_day == today or completed_day == today:
            tomorrow = today + timedelta(days=1)
            effective_due = tomorrow if effective_due is None else max(effective_due, tomorrow)

        if effective_due is None or effective_due <= today:
            continue

        stamp, rid = _run_sort_key(run)
        candidate_key = (effective_due, stamp, rid)
        if best_key is None or candidate_key > best_key:
            best_key = candidate_key
            best_due = effective_due
            best_reason = reason
            best_run = run

    if best_run is not None and best_due is not None:
        return RegimeFitScheduleDecision(
            action="not_due",
            due=False,
            reason=best_reason,
            market=market,
            next_due_date=best_due.isoformat(),
            last_run_id=str(best_run.get("run_id") or best_run.get("id") or ""),
            last_run_status=str(best_run.get("status") or ""),
            last_run_outcome=best_run.get("outcome"),
        )

    return RegimeFitScheduleDecision(
        action="run",
        due=True,
        reason="fit_due",
        market=market,
    )
