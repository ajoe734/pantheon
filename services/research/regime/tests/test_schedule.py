"""Unit tests for the pure regime fit schedule evaluator (design R11, R12)."""
from __future__ import annotations

import pytest

from services.research.regime.schedule import (
    APPROVED_CADENCE_DAYS,
    CANDIDATES_ONLY_CADENCE_DAYS,
    REGIME_FIT_ACTION_TYPE,
    REGIME_FIT_ADAPTER,
    classify_regime_fit_run,
    evaluate_regime_fit_schedule,
)


def _run(
    run_id: str,
    *,
    tenant_id: str = "tenant-dev",
    market: str = "TW",
    status: str = "completed",
    outcome: str | None = "regime_fit_completed",
    created_at: str = "2026-12-24T01:00:00Z",
    updated_at: str | None = None,
    completed_at: str | None = None,
    approved: list[str] | None = None,
    fit_status: str = "completed",
    axes: list[dict] | None = None,
    cancellation_fence: str | None = None,
    adapter: str = REGIME_FIT_ADAPTER,
    action_type: str = REGIME_FIT_ACTION_TYPE,
    idempotency_key: str | None = None,
) -> dict:
    run: dict = {
        "id": run_id,
        "run_id": run_id,
        "adapter": adapter,
        "status": status,
        "tenant_id": tenant_id,
        "created_at": created_at,
        "updated_at": updated_at or created_at,
        "idempotency_key": idempotency_key or f"regime-fit:{tenant_id}:{market}:{created_at[:10]}",
        "parameters": {"action_type": action_type, "tenant_id": tenant_id, "market": market},
    }
    if completed_at is not None:
        run["completed_at"] = completed_at
    if outcome is not None:
        run["outcome"] = outcome
    if cancellation_fence is not None:
        run["cancellation_fence"] = cancellation_fence
    if approved is not None or axes is not None or fit_status is not None:
        if status == "completed" and outcome not in {"unavailable", "registry_rejected"}:
            run["regime_fit"] = {
                "status": fit_status,
                "approved": [] if approved is None else approved,
                "axes": [] if axes is None else axes,
            }
    return run


def test_no_prior_runs_is_due():
    decision = evaluate_regime_fit_schedule([], tenant_id="tenant-dev", market="TW", now="2026-12-24T10:00:00Z")
    assert decision.action == "run"
    assert decision.due is True
    assert decision.reason == "fit_due"
    assert decision.next_due_date is None


@pytest.mark.parametrize("status", ["queued", "running", "dispatching"])
def test_active_run_replays_even_across_utc_midnight(status):
    active = _run("rrun-active", status=status, outcome=None, created_at="2026-12-23T23:55:00Z")
    decision = evaluate_regime_fit_schedule([active], tenant_id="tenant-dev", market="TW", now="2026-12-24T00:05:00Z")
    assert decision.action == "replay"
    assert decision.due is False
    assert decision.run_id == "rrun-active"
    assert decision.run_status == status
    assert decision.reason == "fit_run_active"


def test_approved_fit_cadence_182_days():
    approved = _run(
        "rrun-app",
        created_at="2026-06-01T10:00:00Z",
        completed_at="2026-06-01T10:01:00Z",
        approved=["markov_switching@0.15.0/regime-tw-volatility-medium-abc"],
    )
    assert APPROVED_CADENCE_DAYS == 182
    same_day = evaluate_regime_fit_schedule([approved], tenant_id="tenant-dev", now="2026-06-01T12:00:00Z")
    assert same_day.action == "not_due" and same_day.next_due_date == "2026-11-30"
    assert same_day.reason == "recent_approved_fit" and same_day.last_run_id == "rrun-app"

    day_181 = evaluate_regime_fit_schedule([approved], tenant_id="tenant-dev", now="2026-11-29T23:59:59Z")
    assert day_181.action == "not_due" and day_181.next_due_date == "2026-11-30"

    day_182 = evaluate_regime_fit_schedule([approved], tenant_id="tenant-dev", now="2026-11-30T00:00:01Z")
    assert day_182.action == "run" and day_182.due is True


def test_candidates_only_fit_cadence_30_days():
    cand = _run(
        "rrun-cand",
        created_at="2026-12-01T10:00:00Z",
        completed_at="2026-12-01T10:01:00Z",
        approved=[],
        fit_status="completed",
    )
    assert CANDIDATES_ONLY_CADENCE_DAYS == 30
    day_0 = evaluate_regime_fit_schedule([cand], tenant_id="tenant-dev", now="2026-12-01T10:05:00Z")
    assert day_0.action == "not_due" and day_0.next_due_date == "2026-12-31"
    assert day_0.reason == "recent_fit_no_approved_models" and day_0.last_run_id == "rrun-cand"

    day_29 = evaluate_regime_fit_schedule([cand], tenant_id="tenant-dev", now="2026-12-30T23:59:00Z")
    assert day_29.action == "not_due" and day_29.next_due_date == "2026-12-31"

    day_30 = evaluate_regime_fit_schedule([cand], tenant_id="tenant-dev", now="2026-12-31T00:00:00Z")
    assert day_30.action == "run" and day_30.due is True


@pytest.mark.parametrize(
    "status,outcome,fit_status,expected_reason",
    [
        ("completed", "unavailable", None, "recent_fit_unavailable"),
        ("completed", "regime_fit_unavailable", "unavailable", "recent_fit_unavailable"),
        ("failed", None, None, "recent_fit_failed"),
        ("completed", "registry_rejected", None, "recent_fit_failed"),
        ("canceled", None, None, "fit_run_already_recorded_today"),
    ],
)
def test_unavailable_failed_and_canceled_retry_next_utc_day(status, outcome, fit_status, expected_reason):
    run = _run("rrun-x", status=status, outcome=outcome, fit_status=fit_status, created_at="2026-12-24T10:00:00Z")
    same_day = evaluate_regime_fit_schedule([run], tenant_id="tenant-dev", now="2026-12-24T23:59:59Z")
    assert same_day.action == "not_due"
    assert same_day.next_due_date == "2026-12-25"
    assert same_day.reason == expected_reason
    assert same_day.last_run_id == "rrun-x"

    next_day = evaluate_regime_fit_schedule([run], tenant_id="tenant-dev", now="2026-12-25T00:00:01Z")
    assert next_day.action == "run" and next_day.due is True


def test_precedence_across_multiple_runs():
    recent_approved = _run(
        "rrun-app",
        created_at="2026-12-01T10:00:00Z",
        approved=["markov_switching@0.15.0/regime-tw-volatility-medium-123"],
    )
    newer_failed = _run("rrun-fail", status="failed", outcome=None, created_at="2026-12-24T01:00:00Z")
    d1 = evaluate_regime_fit_schedule([recent_approved, newer_failed], tenant_id="tenant-dev", now="2026-12-24T10:00:00Z")
    assert d1.action == "not_due" and d1.last_run_id == "rrun-app" and d1.next_due_date == "2027-06-01"

    old_approved = _run(
        "rrun-old",
        created_at="2026-05-01T10:00:00Z",
        approved=["markov_switching@0.15.0/regime-tw-volatility-medium-old"],
    )
    d2 = evaluate_regime_fit_schedule([old_approved, newer_failed], tenant_id="tenant-dev", now="2026-12-24T10:00:00Z")
    assert d2.action == "not_due" and d2.last_run_id == "rrun-fail" and d2.next_due_date == "2026-12-25"

    yesterday_failed = _run("rrun-yday", status="failed", outcome=None, created_at="2026-12-23T10:00:00Z")
    d3 = evaluate_regime_fit_schedule([old_approved, yesterday_failed], tenant_id="tenant-dev", now="2026-12-24T10:00:00Z")
    assert d3.action == "run" and d3.due is True


def test_tenant_market_and_adapter_isolation():
    other_tenant = _run("rrun-other-t", tenant_id="tenant-b", approved=["m1"])
    other_market = _run("rrun-other-m", market="US", approved=["m2"])
    other_adapter = _run("rrun-other-a", adapter="template_demand_gate", action_type="template_search")
    decision = evaluate_regime_fit_schedule(
        [other_tenant, other_market, other_adapter],
        tenant_id="tenant-dev",
        market="TW",
        now="2026-12-24T10:00:00Z",
    )
    assert decision.action == "run" and decision.due is True


def test_timezone_offset_is_converted_to_utc_date():
    # 2026-12-25T02:00:00+08:00 is 2026-12-24T18:00:00Z in UTC.
    run = _run("rrun-tz", status="failed", outcome=None, created_at="2026-12-25T02:00:00+08:00")
    same_utc = evaluate_regime_fit_schedule([run], tenant_id="tenant-dev", now="2026-12-24T23:00:00Z")
    assert same_utc.action == "not_due" and same_utc.next_due_date == "2026-12-25"

    next_utc = evaluate_regime_fit_schedule([run], tenant_id="tenant-dev", now="2026-12-25T00:00:00Z")
    assert next_utc.action == "run" and next_utc.due is True


def test_classify_detects_approved_via_axis_registration_and_cancellation_fence():
    by_axis = _run(
        "rrun-axis",
        approved=[],
        axes=[{"axis": "volatility", "horizon": "medium", "registration": {"status": "approved"}}],
    )
    assert classify_regime_fit_run(by_axis) == "approved"

    fenced = _run("rrun-fenced", status="running", outcome=None, cancellation_fence="2026-12-24T01:05:00Z")
    assert classify_regime_fit_run(fenced) == "canceled"
    same_day = evaluate_regime_fit_schedule([fenced], tenant_id="tenant-dev", now="2026-12-24T10:00:00Z")
    assert same_day.action == "not_due" and same_day.next_due_date == "2026-12-25"
