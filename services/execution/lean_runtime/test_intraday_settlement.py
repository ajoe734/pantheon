"""Daily next-session-open planning and settlement (PAPER-DAILY-FILL-TIMING-AND-FLUSH-20261115)."""
import pytest

from services.execution.lean_runtime.intraday_settlement import (
    IntradayWindowError,
    advance_decision,
    pending_record,
    plan_daily_next_open_decision,
    settle,
    supersede_pending_decision,
)


def _plan(decision_time="2026-11-13T19:00:00+08:00", event="2026-11-13T00:00:00+08:00"):
    return plan_daily_next_open_decision(
        event_time=event, bar_availability_ts="2026-11-13T18:30:00+08:00", decision_time=decision_time
    )


def _bar(day, open_, available):
    return {"symbol": "2330.TW", "bar_start": f"{day}T09:00:00+08:00", "bar_frequency": "1d",
            "bar_availability_ts": available, "open": open_}


def test_friday_decision_targets_monday_open():
    plan = _plan()
    assert (plan.decision_day, plan.target_day) == ("2026-11-13", "2026-11-16")
    assert plan.execution_target_bar_start == "2026-11-16T09:00:00+08:00"
    assert plan.bar_frequency == "1d"


def test_bare_trade_date_event_time_is_accepted():
    assert _plan(event="2026-11-13").decision_day == "2026-11-13"


def test_late_decision_rolls_to_the_next_open_still_ahead_never_a_past_open():
    # Data landed after Monday's 08:55 cutoff: Monday's open already printed, so Tuesday's is targeted.
    plan = plan_daily_next_open_decision(
        event_time="2026-11-13", bar_availability_ts="2026-11-16T15:00:00+08:00",
        decision_time="2026-11-16T15:01:00+08:00",
    )
    assert plan.target_day == "2026-11-17"


def test_decision_before_the_bar_is_available_is_rejected():
    with pytest.raises(IntradayWindowError):
        plan_daily_next_open_decision(
            event_time="2026-11-13", bar_availability_ts="2026-11-13T18:30:00+08:00",
            decision_time="2026-11-13T18:00:00+08:00",
        )


def test_availability_before_the_close_is_rejected():
    with pytest.raises(IntradayWindowError):
        plan_daily_next_open_decision(
            event_time="2026-11-13", bar_availability_ts="2026-11-13T12:00:00+08:00",
            decision_time="2026-11-13T19:00:00+08:00",
        )


def test_settles_at_the_official_open_with_source_recorded():
    record = pending_record(_plan(), decision_id="d1", symbol="2330.TW", direction="LONG")
    done = settle(record, [_bar("2026-11-16", 104.0, "2026-11-16T16:00:00+08:00")], now="2026-11-16T16:30:00+08:00")
    assert done["status"] == "settled"
    assert done["fill"]["price"] == 104.0
    assert done["fill"]["price_observed_at"] == "2026-11-16T16:00:00+08:00"
    assert done["fill"]["settlement_mode"] == "delayed_simulated"
    assert done["fill"]["is_live_fill_evidence"] is False


def test_missing_session_stays_pending_then_expires_without_any_price():
    record = pending_record(_plan(), decision_id="d1", symbol="2330.TW", direction="LONG")
    assert settle(record, [], now="2026-11-16T16:30:00+08:00")["status"] == "pending_settlement"
    expired = settle(record, [], now="2026-11-17T09:00:00+08:00")
    assert expired["status"] == "expired_no_price" and expired["fill"] is None
    assert expired["reason"] == "target_session_not_reconciled_by_expiry"


def test_wrong_session_bar_is_never_used():
    record = pending_record(_plan(), decision_id="d1", symbol="2330.TW", direction="LONG")
    friday = _bar("2026-11-13", 99.0, "2026-11-13T18:30:00+08:00")
    assert settle(record, [friday], now="2026-11-16T16:30:00+08:00")["status"] == "pending_settlement"


class _Store:
    def __init__(self):
        self.records = {}

    def get_decision_record(self, key):
        return self.records.get(key)

    def put_decision_record(self, key, value):
        return self.records.setdefault(key, value)


def test_advance_decision_settles_daily_and_does_not_grade():
    store = _Store()
    store.records["d1#intraday-pending"] = pending_record(_plan(), decision_id="d1", symbol="2330.TW", direction="LONG")
    reader = lambda symbol, day, freq: [_bar(day, 104.0, f"{day}T16:00:00+08:00")]  # noqa: E731
    out = advance_decision(store, "d1", reader, now="2026-11-16T16:30:00+08:00")
    assert out["status"] == "settled"
    assert "d1#intraday-grade" not in store.records


@pytest.mark.parametrize("retired_at", ["2026-11-15T10:00:00Z", "2026-11-16T04:00:00Z"])
def test_publication_supersedes_before_or_after_target_open_without_grade(retired_at):
    from services.execution.lean_runtime.intraday_settlement import grade
    store = _Store()
    pending = pending_record(_plan(), decision_id="d1", symbol="2330.TW", direction="LONG")
    store.records["d1#intraday-pending"] = pending
    outcome = supersede_pending_decision(store, "d1", binding_id="old", retired_at=retired_at)
    assert outcome["status"] == "expired_no_price" and outcome["fill"] is None
    assert outcome["reason"] == "superseded_by_publication"
    assert outcome["retired_binding_id"] == "old"
    assert outcome["target_day"] == "2026-11-16"
    assert outcome["replacement_binding_id"] is None
    assert outcome["expired_at"] == outcome["retired_at"] == retired_at
    from services.execution.lean_runtime.intraday_settlement import parse_ts
    assert outcome["target_open_before_retirement"] == (parse_ts(pending["plan"]["execution_target_bar_start"]) < parse_ts(retired_at))
    before = dict(store.records)
    assert supersede_pending_decision(store, "d1", binding_id="old", retired_at=retired_at,
                                      replacement_binding_id="new") == outcome
    assert store.records == before and store.records["d1#intraday-pending"] == pending
    # Both ordinary and superseded expiry follow the same not-gradable branch.
    assert grade(outcome, [], now=retired_at) == grade(
        settle(pending, [], now="2026-11-17T09:00:00+08:00"), [], now=retired_at,
    )
    assert "d1#intraday-grade" not in store.records


def test_publication_keeps_existing_settlement_and_ignores_missing_pending():
    store = _Store()
    existing = {"status": "settled", "fill": {"price": 104}}
    store.records["d1#intraday-settlement"] = existing
    assert supersede_pending_decision(store, "d1", binding_id="old",
                                      retired_at="2026-11-16T10:00:00Z") is existing
    assert supersede_pending_decision(store, "unknown", binding_id="old",
                                      retired_at="2026-11-16T10:00:00Z") is None
    assert store.records == {"d1#intraday-settlement": existing}


@pytest.mark.parametrize("target_offset,expires", [(0, True), (1, False)])
def test_operator_window_is_start_inclusive_end_exclusive(target_offset, expires):
    plan = _plan()
    record = pending_record(plan, decision_id="d-window", symbol="2330.TW", direction="LONG")
    target = plan.execution_target_bar_start
    window = {"reason_code": "operator_requested_pause", "paused_at": target,
              "resumed_at": "2026-11-17T09:00:00+08:00" if target_offset == 0 else target}
    outcome = settle(record, [_bar("2026-11-16", 104, "2026-11-16T16:00:00+08:00")],
                     now="2026-11-17T10:00:00+08:00", operator_pause_window=window)
    assert outcome["status"] == ("expired_no_price" if expires else "settled")
    if expires:
        assert outcome["reason"] == "operator_paused" and outcome["fill"] is None


def _retirement_report_world(*, events, processed=True, journey_id="tj_retired_1",
                             artifact_version="v1", retired_binding_on_settled="rb-old",
                             bar_start=None, price_observed_at="2026-12-02T16:00:00+08:00"):
    from datetime import datetime, timezone
    from services.execution.lean_runtime.intraday_settlement import index_slot_id
    from services.execution.lean_runtime.paper_signal_producer import (
        DECISION_JOURNEY_SUFFIX,
        ENQUEUED_RECORD_SUFFIX,
        PENDING_RECORD_SUFFIX,
        SETTLEMENT_RECORD_SUFFIX,
        retirement_acceptance_report,
    )

    class _ReportStore(_Store):
        def __init__(self, processed_ids=()):
            super().__init__()
            self._processed = set(processed_ids)

        def is_processed(self, signal_id):
            return signal_id in self._processed

    plan = plan_daily_next_open_decision(
        event_time="2026-12-01",
        bar_availability_ts="2026-12-01T18:30:00+08:00",
        decision_time="2026-12-01T19:00:00+08:00",
    )
    did = "dec-retired-sell-2330"
    sid = "sig-retired-sell-2330"
    old = {
        "binding_id": "rb-old",
        "status": "retired",
        "retired_at": "2026-12-02T10:00:00Z",
        "replacement_binding_id": "rb-new",
        "runtime_id": "rt-qinghe",
        "capital_pool_id": "pool-qinghe",
        "tenant_id": "tenant-dev",
        "persona_id": "persona-qinghe",
        "deployment_mode": "paper",
        "artifact_version": "v1",
    }
    new = {
        **old,
        "binding_id": "rb-new",
        "status": "active",
        "retired_at": None,
        "replacement_binding_id": None,
        "artifact_version": "v2",
    }
    pending = pending_record(plan, decision_id=did, symbol="2330.TW", direction="SHORT")
    pending["decision_out"] = {"signal_id": sid, "decision_id": did, "symbol": "2330.TW", "action": "SELL"}
    settled = {
        "status": "settled",
        "reason": None,
        "retired_binding_id": retired_binding_on_settled,
        "fill": {
            "price": 1035.0,
            "bar_start": bar_start or plan.execution_target_bar_start,
            "price_observed_at": price_observed_at,
        },
    }
    old_store = _ReportStore()
    old_store.records[index_slot_id("rb-old", "2026-12-02", 0)] = {"decision_id": did}
    old_store.records[did + PENDING_RECORD_SUFFIX] = pending
    old_store.records[did + SETTLEMENT_RECORD_SUFFIX] = settled
    old_store.records[did + ENQUEUED_RECORD_SUFFIX] = {"released_to_binding_id": "rb-new"}
    old_store.records[did + DECISION_JOURNEY_SUFFIX] = {
        "journey_id": journey_id,
        "binding": {"artifact_version": artifact_version},
    }
    new_store = _ReportStore(processed_ids={sid} if processed else ())
    stores = {"rb-old": old_store, "rb-new": new_store}
    runtime = {
        "runtime_id": "rt-qinghe",
        "binding_lookup": {"binding_id": "rb-new"},
        "paper_state": {"recent_order_events": events},
    }
    return retirement_acceptance_report(
        [new, old],
        lambda bid: stores[bid],
        lambda _: runtime,
        now=datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc),
        since=datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc),
    )


def _no_trade_event(
    *,
    reason_code=None,
    reason=None,
    noop_reason=None,
    broker_submission_status=None,
    order_status="not_submitted",
    quantity=0.0,
    submitted_to_broker=False,
    event_type="paper_order_simulated",
    signal_id="sig-retired-sell-2330",
    decision_id="dec-retired-sell-2330",
    journey_id="tj_retired_1",
    extra_meta=None,
):
    metadata = {
        "signal_id": signal_id,
        "decision_id": decision_id,
        "journey_id": journey_id,
    }
    if order_status is not None:
        metadata["order_status"] = order_status
    if reason_code is not None:
        metadata["reason_code"] = reason_code
    if reason is not None:
        metadata["reason"] = reason
    if noop_reason is not None:
        metadata["noop_reason"] = noop_reason
    if extra_meta:
        metadata.update(extra_meta)
    event = {
        "event_type": event_type,
        "symbol": "2330.TW",
        "quantity": quantity,
        "submitted_to_broker": submitted_to_broker,
        "metadata": metadata,
    }
    if broker_submission_status is not None:
        event["broker_submission_status"] = broker_submission_status
    return event


@pytest.mark.parametrize(
    "event_kwargs,expected_reason",
    [
        (
            {
                "reason_code": "position_already_closed",
                "reason": "position_already_closed",
                "broker_submission_status": "position_already_closed",
                "extra_meta": {"no_trade_at_submission": True, "decision_status": "no_order"},
            },
            "position_already_closed",
        ),
        (
            {
                "reason_code": "already_at_target",
                "reason": "already_at_target",
                "broker_submission_status": "no_trade_at_submission",
                "extra_meta": {"no_trade_at_submission": True, "decision_status": "no_order"},
            },
            "already_at_target",
        ),
        (
            {
                "reason_code": "no_trade_at_submission",
                "reason": "no_trade_at_submission",
                "broker_submission_status": "no_trade_at_submission",
                "extra_meta": {"no_trade_at_submission": True, "decision_status": "no_order"},
            },
            "no_trade_at_submission",
        ),
        (
            {
                "broker_submission_status": "no_trade_at_submission",
                "extra_meta": {"no_trade_at_submission": True, "decision_status": "no_order"},
            },
            "no_trade_at_submission",
        ),
    ],
)
def test_retirement_acceptance_report_accepts_named_submission_no_trade(event_kwargs, expected_reason):
    report = _retirement_report_world(events=[_no_trade_event(**event_kwargs)])
    assert report["exit_code"] == 0
    assert report["status"] == "passed"
    assert report["failures"] == []
    assert report["waiting"] == []
    assert len(report["decisions"]) == 1
    row = report["decisions"][0]
    assert row["no_trade_reason"] == expected_reason
    assert row["quantity"] == 0.0
    assert row["signal_id"] == "sig-retired-sell-2330"
    assert row["journey_id"] == "tj_retired_1"
    assert row["runtime_id"] == "rt-qinghe"
    assert row["retired_artifact_version"] == "v1"
    assert row["released_to_binding_id"] == "rb-new"
    assert row["price"] == 1035.0
    assert row["reason"] is None


@pytest.mark.parametrize(
    "case,events,expected_code,expected_failure",
    [
        (
            "unnamed_no_trade",
            [_no_trade_event(extra_meta={"no_trade_at_submission": True})],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "blank_reason_no_trade",
            [_no_trade_event(reason_code="   ", reason="")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "unlisted_reason_not_masked_by_broker_status",
            [_no_trade_event(reason_code="target_notional", broker_submission_status="no_trade_at_submission")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "signal_noop_hold",
            [_no_trade_event(noop_reason="hold", broker_submission_status="not_submitted_signal_noop")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "signal_noop_hold_not_masked_by_reason_code",
            [_no_trade_event(noop_reason="hold", reason_code="position_already_closed")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "missing_order_status",
            [_no_trade_event(order_status=None, reason_code="position_already_closed")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "wrong_order_status",
            [_no_trade_event(order_status="submitted", reason_code="position_already_closed")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "nonzero_quantity",
            [_no_trade_event(quantity=1.0, reason_code="position_already_closed")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "boolean_quantity_rejected",
            [_no_trade_event(quantity=False, reason_code="position_already_closed")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "submitted_to_broker_true",
            [_no_trade_event(submitted_to_broker=True, reason_code="position_already_closed")],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "duplicate_non_dedup_outcomes",
            [
                _no_trade_event(reason_code="position_already_closed"),
                _no_trade_event(reason_code="position_already_closed"),
            ],
            1,
            "runtime_outcome:dec-retired-sell-2330",
        ),
        (
            "order_rejection_alone",
            [_no_trade_event(event_type="order_rejection", order_status="rejected", reason_code="sell_without_holdings")],
            1,
            "runtime_rejection:dec-retired-sell-2330",
        ),
        (
            "order_rejection_overrides_no_trade",
            [
                _no_trade_event(reason_code="position_already_closed"),
                _no_trade_event(event_type="order_rejection", order_status="rejected", reason_code="sell_without_holdings"),
            ],
            1,
            "runtime_rejection:dec-retired-sell-2330",
        ),
    ],
)
def test_retirement_acceptance_report_rejects_invalid_no_trade_and_rejections(
    case, events, expected_code, expected_failure
):
    report = _retirement_report_world(events=events)
    assert report["exit_code"] == expected_code, (case, report)
    assert report["status"] == "failed", (case, report)
    assert report["failures"] == [expected_failure], (case, report)
    assert "no_trade_reason" not in report["decisions"][0]


def test_retirement_acceptance_report_duplicate_signal_id_noop_unchanged():
    dup_only = _retirement_report_world(
        events=[
            _no_trade_event(
                noop_reason="duplicate_signal_id",
                reason_code="position_already_closed",
                broker_submission_status="not_submitted_signal_noop",
            )
        ]
    )
    assert dup_only["exit_code"] == 77
    assert dup_only["waiting"] == ["runtime_outcome_not_retained:dec-retired-sell-2330"]
    assert "no_trade_reason" not in dup_only["decisions"][0]

    with_real = _retirement_report_world(
        events=[
            _no_trade_event(reason_code="position_already_closed", broker_submission_status="position_already_closed"),
            _no_trade_event(noop_reason="duplicate_signal_id", broker_submission_status="not_submitted_signal_noop"),
        ]
    )
    assert with_real["exit_code"] == 0
    assert with_real["decisions"][0]["no_trade_reason"] == "position_already_closed"


@pytest.mark.parametrize(
    "world_override,event_override",
    [
        ({"processed": False}, {}),
        ({"artifact_version": "v-wrong"}, {}),
        ({"retired_binding_on_settled": "rb-other"}, {}),
        ({"bar_start": "2026-12-03T09:00:00+08:00"}, {}),
        ({"price_observed_at": "2026-12-04T09:00:00+08:00"}, {}),
        ({}, {"decision_id": "dec-wrong"}),
        ({}, {"journey_id": "tj-wrong"}),
    ],
)
def test_retirement_acceptance_report_keeps_identity_journey_bar_and_expiry_checks_on_no_trade(
    world_override, event_override
):
    event = _no_trade_event(
        reason_code="position_already_closed",
        broker_submission_status="position_already_closed",
        **event_override,
    )
    report = _retirement_report_world(events=[event], **world_override)
    assert report["exit_code"] == 1
    assert report["failures"] == ["runtime_outcome:dec-retired-sell-2330"]
    assert "no_trade_reason" not in report["decisions"][0]


def test_retirement_acceptance_report_keeps_fill_and_zero_resize_without_no_trade_reason():
    fill_event = _no_trade_event(event_type="paper_fill_simulated", quantity=45.0, order_status=None)
    fill_report = _retirement_report_world(events=[fill_event])
    assert fill_report["exit_code"] == 0
    assert fill_report["decisions"][0]["quantity"] == 45.0
    assert "no_trade_reason" not in fill_report["decisions"][0]

    zero_resize_event = _no_trade_event(
        event_type="paper_order_simulated",
        quantity=0.0,
        order_status=None,
        extra_meta={"resized_quantity": 0, "resized_at_submission": True},
    )
    resize_report = _retirement_report_world(events=[zero_resize_event])
    assert resize_report["exit_code"] == 0
    assert resize_report["decisions"][0]["quantity"] == 0.0
    assert "no_trade_reason" not in resize_report["decisions"][0]


def test_retirement_acceptance_report_accepts_real_runtime_empty_ledger_close_leg_no_trade(tmp_path, monkeypatch):
    from services.execution.lean_runtime import test_paper_submission_no_trade_status as pub_test

    events, _, _, _ = pub_test.produce_case("cash_close", tmp_path / "cash-close", monkeypatch)
    published = events[0].to_dict()
    published["metadata"]["signal_id"] = "sig-retired-sell-2330"
    published["metadata"]["decision_id"] = "dec-retired-sell-2330"
    published["metadata"]["journey_id"] = "tj_retired_1"
    report = _retirement_report_world(events=[published])
    assert report["exit_code"] == 0, report
    assert report["decisions"][0]["no_trade_reason"] == "position_already_closed"
    assert report["decisions"][0]["quantity"] == 0.0

    at_target_events, _, _, _ = pub_test.produce_case("already_at_target", tmp_path / "at-target", monkeypatch)
    at_target = at_target_events[0].to_dict()
    at_target["metadata"]["signal_id"] = "sig-retired-sell-2330"
    at_target["metadata"]["decision_id"] = "dec-retired-sell-2330"
    at_target["metadata"]["journey_id"] = "tj_retired_1"
    at_target_report = _retirement_report_world(events=[at_target])
    assert at_target_report["exit_code"] == 0, at_target_report
    assert at_target_report["decisions"][0]["no_trade_reason"] == "already_at_target"
    assert at_target_report["decisions"][0]["quantity"] == 0.0
