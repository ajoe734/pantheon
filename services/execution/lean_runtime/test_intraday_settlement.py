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


def _retirement_inputs(*, events, completed=True, journey_id="tj_retired_1", runtime_override=None,
                       artifact_version="v1", retired_binding_on_settled="rb-old",
                       bar_start=None, price_observed_at="2026-12-02T16:00:00+08:00"):
    from services.execution.lean_runtime.intraday_settlement import index_slot_id
    from services.execution.lean_runtime.paper_signal_producer import (
        DECISION_JOURNEY_SUFFIX,
        PaperSignalProducer,
        ENQUEUED_RECORD_SUFFIX,
        PENDING_RECORD_SUFFIX,
        SETTLEMENT_RECORD_SUFFIX,
    )

    class _ReportStore(_Store):
        def __init__(self, completed_ids=()):
            super().__init__()
            self.completed_ids = set(completed_ids)

        def is_execution_completed(self, signal_id):
            return signal_id in self.completed_ids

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
        "effective_at": "2026-11-29T10:00:00Z",
    }
    new = {
        **old,
        "binding_id": "rb-new",
        "status": "active",
        "retired_at": None,
        "replacement_binding_id": None,
        "artifact_version": "v2",
        "effective_at": old["retired_at"],
        "metadata": {"replacement_kind": "forward", "replacement_parent_binding_id": "rb-old",
                     "session_admission": {"observed_at": "2026-12-02T11:00:00Z",
                                           "reason_code": "market_input_stale",
                                           "resumed_at": "2026-12-02T12:00:00Z"}},
    }
    pending = pending_record(plan, decision_id=did, symbol="2330.TW", direction="SHORT")
    pending["decision_out"] = {"signal_id": sid, "decision_id": did, "symbol": "2330.TW", "action": "SELL"}
    settled = {
        "status": "settled",
        "reason": None,
        "retired_binding_id": retired_binding_on_settled,
        "retired_at": old["retired_at"],
        "target_open_before_retirement": True,
        "replacement_binding_id": "rb-new",
        "release_binding": PaperSignalProducer._lifecycle_binding(new),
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
    old_store.records[did + ENQUEUED_RECORD_SUFFIX] = {
        "released_to_binding_id": "rb-new", "decision_id": did, "released_at": "2026-12-02T23:37:00Z",
    }
    old_store.records[did + DECISION_JOURNEY_SUFFIX] = {
        "journey_id": journey_id,
        "binding": {"binding_id": "rb-old", "artifact_version": artifact_version},
    }
    new_store = _ReportStore(completed_ids={sid} if completed else ())
    stores = {"rb-old": old_store, "rb-new": new_store}
    runtime = {
        "runtime_id": "rt-qinghe",
        "runtime_package": "paper_execution_runtime",
        "runtime_mode": "paper",
        "binding_lookup": {"binding_id": "rb-new", "status": "active", "capital_pool_id": "pool-qinghe"},
        "paper_state": {"recent_order_events": events},
        **(runtime_override or {}),
    }
    return [new, old], stores, runtime


def _retirement_report_world(*, history=None, **kwargs):
    from datetime import datetime, timezone
    from services.execution.lean_runtime.paper_signal_producer import retirement_acceptance_report

    bindings, stores, runtime = _retirement_inputs(**kwargs)
    return retirement_acceptance_report(
        bindings,
        stores.__getitem__,
        lambda runtime_id, binding_id: runtime,
        history=history,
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
        "created_at": "2026-12-02T23:37:01Z",
        "event_id": "retry" if noop_reason == "duplicate_signal_id" else "order-event",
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
        ({"completed": False}, {}),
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


@pytest.mark.parametrize("override", [
    {"runtime_package": "other"}, {"runtime_mode": "live"}, {"runtime_id": "other"},
    {"binding_lookup": {"binding_id": "old", "status": "active", "capital_pool_id": "pool-qinghe"}},
    {"runtime_context": {"loaded": True, "runtime_binding_id": "old", "runtime_id": "rt-qinghe"}},
])
def test_retirement_acceptance_runtime_identity(override):
    report = _retirement_report_world(events=[_no_trade_event(reason_code="already_at_target")],
                                      runtime_override=override)
    assert report["failures"] == ["runtime_identity:dec-retired-sell-2330"]


def _retained_order(**kwargs):
    order = _no_trade_event(**kwargs)
    metadata = order["metadata"]
    return dict(order, event_id="order-event", execution_mode="paper", tenant_id="tenant-dev",
                binding_id="rb-new", runtime_id="rt-qinghe", capital_pool_id="pool-qinghe",
                decision_id=metadata["decision_id"], signal_id=metadata["signal_id"],
                journey_id=metadata["journey_id"], metrics={"fill_quantity": 0.0, "submitted_to_broker": False})


@pytest.mark.parametrize("seq,hold,expected", [
    (14240056, False, 77), (14240064, False, 77),  # #8396
    (14418493, True, 1), (14446061, True, 1),      # #8399
    (15000000, False, 0),                         # synthetic future original
])
def test_retirement_acceptance_cli_retained_telemetry(monkeypatch, capsys, seq, hold, expected):
    import json
    from datetime import datetime
    from services.execution.lean_runtime import paper_signal_producer as producer
    from services.trade_journey.hosted_lifecycle_probe import AsyncpgTelemetrySource

    bindings, stores, runtime = _retirement_inputs(events=[])
    event = _retained_order(reason_code="no_feasible_instrument" if hold else "position_already_closed",
                            noop_reason="hold_signal" if hold else None, extra_meta={"decision_status": "no_order"})
    event.pop("submitted_to_broker")
    if seq != 15000000:
        event.pop("quantity")

    scopes = []

    async def snapshot_signals(self, signal_ids):
        scopes.append(list(signal_ids))
        return [{"ingested_seq": seq, "event_id": event["event_id"],
                 "event_type": event["event_type"], "payload": event}]

    def runtime_for(rid, bid):
        assert (rid, bid) == ("rt-qinghe", "rb-new")
        return runtime

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 12, 14, tzinfo=tz)

    monkeypatch.setattr(producer, "datetime", Clock)
    monkeypatch.setenv("ACCEPTANCE_RETIREMENTS_SINCE", "2026-12-02T10:00:00Z")
    for key in ("SIGNAL_STORE_URL", "PANTHEON_RUNTIME_MANAGER_URL", "TELEMETRY_DB_DSN"):
        monkeypatch.setenv(key, "private-config")
    monkeypatch.setattr(producer, "fetch_eligible_paper_bindings", lambda *a, **kw: bindings)
    monkeypatch.setattr(producer, "_redis_store_factory", lambda url: stores.__getitem__)
    monkeypatch.setattr(producer, "_retirement_runtime", runtime_for)
    monkeypatch.setattr(AsyncpgTelemetrySource, "snapshot_signals", snapshot_signals)
    status = producer.retirement_acceptance_main()
    output = capsys.readouterr().out
    assert "private-config" not in output
    report = json.loads(output)
    assert status == expected, report
    assert scopes == [[event["signal_id"]]]
    [row] = report["decisions"]
    if expected == 0:
        assert row["no_trade_reason"] == "position_already_closed" and row["quantity"] == 0
    else:
        assert "quantity" not in row and "no_trade_reason" not in row
        if hold:
            assert report["failures"] == ["runtime_outcome:" + row["decision_id"]]
        else:
            assert report["waiting"] == ["runtime_quantity_not_retained:" + row["decision_id"]]


def test_retirement_acceptance_requires_original_outcome():
    event = _retained_order(reason_code="position_already_closed")
    sid = event["signal_id"]

    def check(*orders):
        return _retirement_report_world(events=[], history=lambda _: {sid: orders})["exit_code"]

    assert check() == 77
    assert check(event, dict(event, event_id="other")) == 1
    assert check(event, dict(event, event_type="order_rejection")) == 1
    for field in ("tenant_id", "binding_id", "runtime_id", "decision_id", "journey_id", "signal_id"):
        assert check({**event, field: "other"}) == 1
    assert check(dict(event, metrics={"submitted_to_broker": True})) == 1
    assert check(_retained_order(noop_reason="hold_signal", reason_code="no_feasible_instrument",
                                 extra_meta={"resized_quantity": 0, "resized_at_submission": True})) == 1
    for kind in ("paper_fill_simulated", "paper_order_simulated"):
        missing = dict(event, event_type=kind, metrics={"requested_quantity": 0, "fill_quantity": 0},
                       metadata={**event["metadata"], "holding_quantity": 0, "requested_quantity": 0})
        del missing["quantity"]
        assert check(missing) == 77


def test_retirement_acceptance_cross_checks_recent_and_retained():
    event = _retained_order(reason_code="position_already_closed")
    sid = event["signal_id"]

    def check(recent, history, expected, failure=None):
        report = _retirement_report_world(events=recent, history=lambda _: {sid: history})
        assert report["exit_code"] == expected, report
        if failure:
            assert report["failures"] == [failure + ":" + event["decision_id"]]
        if expected:
            assert "quantity" not in report["decisions"][0]

    check([event], [], 0)
    check([event], [event], 0)
    other = dict(event, event_id="other")
    rejection = dict(other, event_type="order_rejection")
    for recent in ([], [event]):
        check(recent, [event, other], 1, "runtime_outcome")
        check(recent, [event, rejection], 1, "runtime_rejection")
    check([event, event], [event], 1, "runtime_outcome")
    check([event], [event, event], 1, "runtime_outcome")
    check([event, rejection], [event], 1, "runtime_rejection")
    check([event], [dict(event, tenant_id="other")], 1, "telemetry_identity")
    retry = dict(event, metadata=dict(event["metadata"], noop_reason="duplicate_signal_id"))
    check([event], [dict(retry, event_id="retry")], 0)
    check([event], [retry], 1, "runtime_outcome")
    for conflict in (other, dict(event, event_id=None), dict(event, quantity=1), dict(event, quantity=False),
                     dict(event, event_type="paper_fill_simulated"), dict(event, symbol="other"),
                     dict(event, metrics={"submitted_to_broker": True}),
                     dict(event, metadata=dict(event["metadata"], noop_reason="hold_signal")),
                     dict(event, metadata=dict(event["metadata"], reason_code="already_at_target"))):
        check([event], [conflict], 1, "runtime_outcome")
    missing = {k: v for k, v in event.items() if k != "quantity"}
    check([missing], [missing], 77)
    fill = dict(event, event_type="paper_fill_simulated", quantity=45)
    legacy = dict(missing, event_type="paper_fill_simulated", metrics={"fill_quantity": 45})
    check([fill], [legacy], 0)
    check([fill], [dict(legacy, metrics={"fill_quantity": 46})], 1, "runtime_outcome")
    check([], [legacy], 77)


def test_retirement_acceptance_shares_one_snapshot_across_decisions():
    from datetime import datetime, timezone
    from unittest.mock import Mock
    from services.execution.lean_runtime.intraday_settlement import index_slot_id
    from services.execution.lean_runtime.paper_signal_producer import retirement_acceptance_report

    first = _retained_order(reason_code="position_already_closed")
    second = dict(_retained_order(reason_code="already_at_target", decision_id="second", signal_id="sid2"),
                  event_id="other")
    bindings, stores, runtime = _retirement_inputs(events=[first])
    records = stores["rb-old"].records
    did = first["decision_id"]
    for key, value in list(records.items()):
        if key.startswith(did):
            copied = dict(value)
            if "decision_id" in copied:
                copied["decision_id"] = "second"
            if "decision_out" in copied:
                copied.update(decision_id="second", decision_out=second["metadata"])
            records[key.replace(did, "second")] = copied
    records[index_slot_id("rb-old", "2026-12-02", 1)] = {"decision_id": "second"}
    stores["rb-new"].completed_ids.add("sid2")
    history = Mock(return_value={first["signal_id"]: [first], "sid2": [second]})
    report = retirement_acceptance_report(
        bindings, stores.__getitem__, lambda *_: runtime, history=history,
        now=datetime(2026, 12, 3, 1, tzinfo=timezone.utc), since=datetime(2026, 12, 2, 10, tzinfo=timezone.utc),
    )
    history.assert_called_once_with(sorted([first["signal_id"], "sid2"]))
    assert report["exit_code"] == 0, report
    assert [r["signal_id"] for r in report["decisions"]] == [first["signal_id"], "sid2"]


def test_retirement_acceptance_report_keeps_fill_and_zero_resize_without_no_trade_reason():
    fill_event = _no_trade_event(event_type="paper_fill_simulated", quantity=45.0, order_status=None,
                                 submitted_to_broker=True)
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

    monkeypatch.setattr(pub_test, "NOW", "2026-12-02T23:37:01Z")
    events, [payload], _, _ = pub_test.produce_case("cash_close", tmp_path / "cash-close", monkeypatch)
    published = events[0].to_dict()
    published["metadata"].update(binding_id="rb-new", runtime_id="rt-qinghe")
    published["metadata"]["signal_id"] = "sig-retired-sell-2330"
    published["metadata"]["decision_id"] = "dec-retired-sell-2330"
    published["metadata"]["journey_id"] = "tj_retired_1"
    report = _retirement_report_world(events=[published])
    assert report["exit_code"] == 0, report
    assert report["decisions"][0]["no_trade_reason"] == "position_already_closed"
    assert report["decisions"][0]["quantity"] == 0.0

    # The real lifecycle emitter enriches metadata and moves several fields.
    payload.update(binding_id="rb-new", runtime_id="rt-qinghe", capital_pool_id="pool-qinghe", artifact_version="v2")
    payload["metadata"].update(binding_id="rb-new", runtime_id="rt-qinghe", persona_id="persona-qinghe")
    payload["authority_refs"]["persona_id"] = "persona-qinghe"
    for field in ("signal_id", "decision_id", "journey_id"):
        payload[field] = payload["metadata"][field] = published["metadata"][field]
    overlap = _retirement_report_world(events=[published], history=lambda _: {payload["signal_id"]: [payload]})
    assert overlap == report

    at_target_events, _, _, _ = pub_test.produce_case("already_at_target", tmp_path / "at-target", monkeypatch)
    at_target = at_target_events[0].to_dict()
    at_target["metadata"].update(binding_id="rb-new", runtime_id="rt-qinghe")
    at_target["metadata"]["signal_id"] = "sig-retired-sell-2330"
    at_target["metadata"]["decision_id"] = "dec-retired-sell-2330"
    at_target["metadata"]["journey_id"] = "tj_retired_1"
    at_target_report = _retirement_report_world(events=[at_target])
    assert at_target_report["exit_code"] == 0, at_target_report
    assert at_target_report["decisions"][0]["no_trade_reason"] == "already_at_target"
    assert at_target_report["decisions"][0]["quantity"] == 0.0


# --- PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202 -------------------------

from services.execution.lean_runtime.intraday_settlement import (
    PENDING_RECORD_SUFFIX as _CA_PENDING_SUFFIX,
    SETTLEMENT_RECORD_SUFFIX as _CA_SETTLEMENT_SUFFIX,
    STATUS_EXPIRED as _CA_STATUS_EXPIRED,
    STATUS_PENDING as _CA_STATUS_PENDING,
    STATUS_SETTLED as _CA_STATUS_SETTLED,
    index_slot_id as _ca_index_slot_id,
)


def _parked_daily_record(
    *,
    decision_id: str,
    binding_id: str,
    symbol: str = "0050.TW",
    action: str = "SELL",
    direction: str = "LONG",
    quantity: float = 1000,
    decision_day: str = "2025-06-10",
    target_day: str = "2025-06-18",
    expires_at: str = "2025-06-19T08:55:00+08:00",
    kind: str = "cash_share",
    instrument_id: str | None = None,
) -> dict:
    inst = instrument_id or f"eq:{symbol.split('.')[0]}"
    return {
        "decision_id": decision_id,
        "symbol": symbol,
        "direction": direction,
        "status": _CA_STATUS_PENDING,
        "settlement_mode": "delayed_simulated",
        "binding_id": binding_id,
        "plan": {
            "bar_frequency": "1d",
            "horizon_bars": 1,
            "decision_day": decision_day,
            "target_day": target_day,
            "decision_time": f"{decision_day}T17:00:00+08:00",
            "bar_event_time": f"{decision_day}T13:30:00+08:00",
            "bar_availability_ts": f"{decision_day}T16:00:00+08:00",
            "window_closes_at": f"{target_day}T08:55:00+08:00",
            "execution_target_bar_start": f"{target_day}T09:00:00+08:00",
            "expires_at": expires_at,
        },
        "fill": None,
        "decision_out": {
            "decision_id": decision_id,
            "signal_id": f"sig-{decision_id}",
            "strategy_id": "strat-ca",
            "timestamp": f"{decision_day}T09:00:00Z",
            "symbol": symbol,
            "action": action,
            "direction": direction,
            "quantity": quantity,
            "quantity_type": "SHARES",
            "binding_id": binding_id,
            "runtime_id": "rt-ca-park",
            "capital_pool_id": "pool-ca-park",
            "run_id": f"run-{decision_id}",
            "tenant_id": "default",
            "environment": "paper",
            "metadata": {
                "tenant_id": "default",
                "environment": "paper",
                "kind": kind,
                "instrument_id": inst,
                "units": quantity,
                "market_input_ref": "source-ingest://snapshots/ca-test",
                "market_input_event_time": f"{decision_day}T13:30:00+08:00",
                "expression_decision": {
                    "decision_id": decision_id,
                    "instrument_id": inst,
                    "side": action.lower(),
                    "units": quantity,
                    "reason_code": "close_leg" if action == "SELL" else "open_leg",
                },
            },
        },
    }


def _ca_split_0050() -> dict:
    from services.source_ingestion.corporate_action_reader import DATASET, action_id

    return {
        "dataset": DATASET,
        "action_id": action_id("TWSE", "0050", "split", "2025-06-18"),
        "venue": "TWSE",
        "symbol": "0050",
        "action_type": "split",
        "effective_date": "2025-06-18",
        "halt_start": "2025-06-11",
        "resume_date": "2025-06-18",
        "previous_close": 188.65,
        "reference_price": 47.16,
        "quantity_factor": 4.0,
        "price_factor": 47.16 / 188.65,
        "capital_return": None,
        "cash_dividend": None,
        "adjustment_eligible": True,
        "available_time": "2025-06-10T10:00:00Z",
    }


def test_parked_sell_0050_converted_by_1_for_4_split_and_drains_against_adjusted_long(tmp_path):
    from datetime import datetime, timezone
    from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm, PaperRuntimeService
    from services.execution.lean_runtime.paper_signal_producer import PaperSignalProducer
    from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
    from services.execution.lean_runtime.runtime_identity import RuntimeIdentity
    from services.source_ingestion.corporate_action_reader import persist_verified_actions, read_corporate_actions

    ca_root = tmp_path / "market_data_store"
    split_0050 = _ca_split_0050()
    persist_verified_actions(ca_root, [split_0050])

    store = InMemoryPendingSignalStore()
    binding = {
        "binding_id": "rb-ca-park",
        "runtime_binding_id": "rb-ca-park",
        "runtime_id": "rt-ca-park",
        "capital_pool_id": "pool-ca-park",
        "artifact_id": "art-ca-park",
        "artifact_version": "1.0.0",
        "plan_id": "plan-ca-park",
        "persona_capital_binding_id": "pcb-ca-park",
        "tenant_id": "default",
        "deployment_mode": "paper",
        "deployment_stage": "paper",
        "status": "active",
        "metadata": {"tenant_id": "default", "runtime_id": "rt-ca-park", "capital_pool_id": "pool-ca-park"},
    }
    did = "dec-0050-sell-split"
    pending = _parked_daily_record(
        decision_id=did,
        binding_id=binding["binding_id"],
        symbol="0050.TW",
        action="SELL",
        direction="LONG",
        quantity=1000,
        decision_day="2025-06-10",
        target_day="2025-06-18",
    )
    store.put_decision_record(_ca_index_slot_id(binding["binding_id"], "2025-06-10", 0), {"decision_id": did})
    store.put_decision_record(did + _CA_PENDING_SUFFIX, pending)

    reader_calls = []

    def spy_ca_reader(symbols, start_session, end_session, *, as_of=None):
        reader_calls.append((list(symbols), start_session, end_session))
        return read_corporate_actions(ca_root, symbols, start_session, end_session, as_of=as_of)

    def daily_bar_reader(symbol, session_date, now):
        assert symbol == "0050.TW" and session_date == "2025-06-18"
        return [{
            "symbol": "0050.TW",
            "bar_frequency": "1d",
            "bar_start": "2025-06-18T09:00:00+08:00",
            "bar_availability_ts": "2025-06-18T16:00:00+08:00",
            "open": 47.57,
            "close": 47.60,
        }]

    producer = PaperSignalProducer(
        store_for=lambda _b: store,
        strategy=lambda _b, _now: [],
        daily_bar_reader=daily_bar_reader,
        telemetry_for=lambda b: _NoopTelemetry(b),
        corporate_action_reader=spy_ca_reader,
    )
    released = producer.settle_pending_intraday(binding, "2025-06-18T17:00:00+08:00")
    assert released == 1
    assert len(reader_calls) == 1
    assert reader_calls[0][0] == ["0050.TWSE"]

    settled = store.get_decision_record(did + _CA_SETTLEMENT_SUFFIX)
    assert settled["status"] == _CA_STATUS_SETTLED
    assert settled["original_quantity"] == 1000
    assert settled["converted_quantity"] == 4000
    assert settled["corporate_action_adjustment"]["quantity_factor"] == 4.0

    # Verify the released order carries converted quantity 4000 and closes an adjusted 1000->4000 long.
    queued = list(store._pending)
    assert len(queued) == 1
    assert queued[0]["quantity"] == 4000
    assert queued[0]["metadata"]["original_quantity"] == 1000
    assert queued[0]["metadata"]["converted_quantity"] == 4000
    assert queued[0]["metadata"]["units"] == 4000
    assert queued[0]["metadata"]["expression_decision"]["units"] == 4000

    # End-to-end: runtime adjusts held 1000 -> 4000 before draining the 4000 SELL.
    class _FakeRM:
        def resolve(self):
            return dict(binding)

        def get_binding(self, _bid):
            return dict(binding)

        def list_by_runtime(self, _rid):
            return [dict(binding)]

        def list_by_pool(self, _pid):
            return [dict(binding)]

        def list_all(self):
            return [dict(binding)]

    class _FakeEmit:
        def __init__(self):
            from types import SimpleNamespace
            from services.execution.lean_runtime.paper_runtime import RuntimeTelemetryEmitter

            self._inner = RuntimeTelemetryEmitter(
                identity,
                SimpleNamespace(resolve=lambda: dict(binding)),
            )
            self.enabled = False
            self.last_delivery_lag_ms = None
            self.events = []

        def emit(self, event_type, metrics, metadata=None):
            payload = self._inner.build_event(event_type, metrics, metadata=metadata)
            if payload is not None:
                self.events.append(payload)
            return True

        def build_event(self, *args, **kwargs):
            return self._inner.build_event(*args, **kwargs)

        def emit_payload(self, payload):
            self.events.append(dict(payload))
            return True

        def snapshot(self):
            return {"enabled": False}

    identity = RuntimeIdentity.from_env({
        "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
        "PANTHEON_RUNTIME_MODE": "paper",
        "PANTHEON_RUNTIME_ID": binding["runtime_id"],
        "PANTHEON_RUNTIME_BINDING_ID": binding["binding_id"],
        "PANTHEON_CAPITAL_POOL_ID": binding["capital_pool_id"],
        "PANTHEON_TELEMETRY_URL": "http://telemetry.local",
    })
    service = PaperRuntimeService(
        store=store,
        identity=identity,
        runtime_manager_client=_FakeRM(),
        telemetry_emitter=_FakeEmit(),
        lifecycle_outbox_path=tmp_path / "lifecycle.json",
        corporate_action_root=ca_root,
    )
    service._valuation_now = lambda: datetime(2025, 6, 18, 9, 0, tzinfo=timezone.utc)
    service._algo._initial_cash = 1_000_000.0
    service._algo._cash = 1_000_000.0
    service._algo._starting_cash_resolved = True
    service._algo._in_process_broker = True
    service._algo.Time = datetime(2025, 6, 18, 9, 0, tzinfo=timezone.utc)
    service._algo.SetRiskPolicy(
        {
            "risk_policy_id": "rp-ca-test",
            "version": "1.0",
            "status": "active",
            "allowed_stages": ["paper"],
            "allowed_asset_classes": ["equity", "etf", "future"],
            "gross_limit": 2.0,
            "net_limit": 2.0,
            "max_leverage": 2.0,
            "max_single_name_weight": 1.0,
            "min_cash_reserve_pct": 0.0,
            "turnover_limit": 1.0,
        }
    )
    service._algo._commit_fill(
        "0050.TW",
        next_quantity=1000.0,
        next_cash=1_000_000.0 - 188_650.0,
        execution_price=188.65,
        price_as_of="2025-06-10T01:05:00Z",
    )
    service.drain_once()
    assert service._algo.Portfolio["0050.TW"].Quantity == 0.0
    assert service._algo.performance_ledger()["applied_corporate_action_ids"] == [split_0050["action_id"]]


class _NoopTelemetry:
    def __init__(self, binding=None):
        self._binding = binding

    def build_event(self, event_type, metrics, metadata=None, event_id=None, created_at=None):
        if self._binding is not None:
            from types import SimpleNamespace
            from services.execution.lean_runtime.paper_runtime import RuntimeTelemetryEmitter
            from services.execution.lean_runtime.runtime_identity import RuntimeIdentity

            emitter = RuntimeTelemetryEmitter(
                RuntimeIdentity.from_env({
                    "PANTHEON_RUNTIME_ROLE": "paper-signal-producer",
                    "PANTHEON_RUNTIME_MODE": "paper",
                    "PANTHEON_RUNTIME_ID": str(self._binding.get("runtime_id") or "rt"),
                    "PANTHEON_RUNTIME_BINDING_ID": str(self._binding.get("binding_id") or "rb"),
                    "PANTHEON_CAPITAL_POOL_ID": str(self._binding.get("capital_pool_id") or "pool"),
                    "PANTHEON_TELEMETRY_URL": "http://telemetry.local",
                }),
                SimpleNamespace(resolve=lambda: dict(self._binding)),
            )
            return emitter.build_event(
                event_type, metrics, metadata=metadata, event_id=event_id, created_at=created_at
            )
        return {
            "event_id": event_id or "ev-1",
            "event_type": event_type,
            "metrics": metrics,
            "metadata": metadata or {},
            "created_at": created_at or "2025-06-10T09:00:00Z",
        }

    def emit_payload(self, _payload):
        return True


def test_parked_decision_inside_official_halt_window_expires_corporate_action_halt(tmp_path):
    from services.execution.lean_runtime.paper_signal_producer import PaperSignalProducer
    from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    ca_root = tmp_path / "market_data_store"
    persist_verified_actions(ca_root, [_ca_split_0050()])

    store = InMemoryPendingSignalStore()
    binding = {
        "binding_id": "rb-halt",
        "runtime_binding_id": "rb-halt",
        "runtime_id": "rt-halt",
        "capital_pool_id": "pool-halt",
        "tenant_id": "default",
        "deployment_mode": "paper",
        "status": "active",
    }
    did = "dec-0050-halt"
    pending = _parked_daily_record(
        decision_id=did,
        binding_id=binding["binding_id"],
        symbol="0050.TW",
        action="SELL",
        quantity=1000,
        decision_day="2025-06-10",
        target_day="2025-06-11",  # inside official halt window [2025-06-11, 2025-06-18)
        expires_at="2025-06-12T08:55:00+08:00",
    )
    store.put_decision_record(_ca_index_slot_id(binding["binding_id"], "2025-06-10", 0), {"decision_id": did})
    store.put_decision_record(did + _CA_PENDING_SUFFIX, pending)

    bar_calls = []
    producer = PaperSignalProducer(
        store_for=lambda _b: store,
        strategy=lambda _b, _now: [],
        daily_bar_reader=lambda *a: bar_calls.append(a) or [],
        telemetry_for=lambda _b: _NoopTelemetry(),
        corporate_action_root=ca_root,
    )
    released = producer.settle_pending_intraday(binding, "2025-06-11T17:00:00+08:00")
    assert released == 0
    assert bar_calls == []
    settled = store.get_decision_record(did + _CA_SETTLEMENT_SUFFIX)
    assert settled["status"] == _CA_STATUS_EXPIRED
    assert settled["reason"] == "corporate_action_halt"
    assert settled["fill"] is None
    assert settled["corporate_action_halt"]["halt_start"] == "2025-06-11"
    assert settled["corporate_action_halt"]["resume_date"] == "2025-06-18"


def test_parked_decision_reverse_split_floor_and_stock_future_refused(tmp_path):
    from services.execution.lean_runtime.paper_signal_producer import PaperSignalProducer
    from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
    from services.source_ingestion.corporate_action_reader import DATASET, action_id, persist_verified_actions

    ca_root = tmp_path / "market_data_store"
    rev = {
        "dataset": DATASET,
        "action_id": action_id("TWSE", "00632R", "reverse_split", "2025-12-11"),
        "venue": "TWSE",
        "symbol": "00632R",
        "action_type": "reverse_split",
        "effective_date": "2025-12-11",
        "halt_start": "2025-12-04",
        "resume_date": "2025-12-11",
        "previous_close": 12.0,
        "reference_price": 48.0,
        "quantity_factor": 0.25,
        "price_factor": 4.0,
        "capital_return": None,
        "cash_dividend": None,
        "adjustment_eligible": True,
        "available_time": "2025-12-03T10:00:00Z",
    }
    persist_verified_actions(ca_root, [rev, _ca_split_0050()])

    store = InMemoryPendingSignalStore()
    binding = {
        "binding_id": "rb-rev-park",
        "runtime_binding_id": "rb-rev-park",
        "runtime_id": "rt-rev-park",
        "capital_pool_id": "pool-rev-park",
        "tenant_id": "default",
        "deployment_mode": "paper",
        "status": "active",
    }
    did_rev = "dec-rev-1003"
    p_rev = _parked_daily_record(
        decision_id=did_rev,
        binding_id=binding["binding_id"],
        symbol="00632R.TW",
        action="SELL",
        quantity=1003,
        decision_day="2025-12-03",
        target_day="2025-12-11",
        expires_at="2025-12-12T08:55:00+08:00",
    )
    did_fut = "dec-fut-0050"
    p_fut = _parked_daily_record(
        decision_id=did_fut,
        binding_id=binding["binding_id"],
        symbol="0050.TW",
        action="SELL",
        quantity=2,
        decision_day="2025-06-10",
        target_day="2025-06-18",
        kind="stock_future",
        instrument_id="ssf:SRF:202506",
    )
    store.put_decision_record(_ca_index_slot_id(binding["binding_id"], "2025-12-03", 0), {"decision_id": did_rev})
    store.put_decision_record(did_rev + _CA_PENDING_SUFFIX, p_rev)
    store.put_decision_record(_ca_index_slot_id(binding["binding_id"], "2025-06-10", 0), {"decision_id": did_fut})
    store.put_decision_record(did_fut + _CA_PENDING_SUFFIX, p_fut)

    def daily_reader(symbol, session_date, now):
        return [{
            "symbol": symbol,
            "bar_frequency": "1d",
            "bar_start": f"{session_date}T09:00:00+08:00",
            "bar_availability_ts": f"{session_date}T16:00:00+08:00",
            "open": 48.0,
            "close": 48.5,
        }]

    producer = PaperSignalProducer(
        store_for=lambda _b: store,
        strategy=lambda _b, _now: [],
        daily_bar_reader=daily_reader,
        telemetry_for=lambda _b: _NoopTelemetry(),
        corporate_action_root=ca_root,
    )
    released_rev = producer.settle_pending_intraday(binding, "2025-12-11T17:00:00+08:00", decision_ids=[did_rev])
    assert released_rev == 1
    settled_rev = store.get_decision_record(did_rev + _CA_SETTLEMENT_SUFFIX)
    assert settled_rev["original_quantity"] == 1003
    assert settled_rev["converted_quantity"] == 250

    released_fut = producer.settle_pending_intraday(binding, "2025-06-18T17:00:00+08:00", decision_ids=[did_fut])
    assert released_fut == 0
    settled_fut = store.get_decision_record(did_fut + _CA_SETTLEMENT_SUFFIX)
    assert settled_fut["status"] == _CA_STATUS_EXPIRED
    assert settled_fut["reason"] == "corporate_action_non_cash_share_unsupported"


def test_parked_decision_truncated_reverse_split_00632r_exact_ratio(tmp_path):
    from services.execution.lean_runtime.paper_signal_producer import PaperSignalProducer
    from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
    from services.source_ingestion.corporate_action_reader import DATASET, action_id, persist_verified_actions

    ca_root = tmp_path / "market_data_store"
    rev_00632r = {
        "dataset": DATASET,
        "action_id": action_id("TWSE", "00632R", "reverse_split", "2024-12-11"),
        "venue": "TWSE",
        "symbol": "00632R",
        "action_type": "reverse_split",
        "effective_date": "2024-12-11",
        "halt_start": "2024-12-04",
        "resume_date": "2024-12-11",
        "previous_close": 3.28,
        "reference_price": 22.96,
        "ratio_as_published": "0.14285714",
        "quantity_factor": 0.14285714,
        "price_factor": 22.96 / 3.28,
        "capital_return": None,
        "cash_dividend": None,
        "adjustment_eligible": True,
        "available_time": "2024-12-03T10:00:00Z",
    }
    persist_verified_actions(ca_root, [rev_00632r])

    store = InMemoryPendingSignalStore()
    binding = {
        "binding_id": "rb-00632r-park",
        "runtime_binding_id": "rb-00632r-park",
        "runtime_id": "rt-00632r-park",
        "capital_pool_id": "pool-00632r-park",
        "tenant_id": "default",
        "deployment_mode": "paper",
        "status": "active",
    }
    did_exact = "dec-00632r-7000"
    did_frac = "dec-00632r-7001"
    for slot, did, qty in ((0, did_exact, 7000), (1, did_frac, 7001)):
        rec = _parked_daily_record(
            decision_id=did,
            binding_id=binding["binding_id"],
            symbol="00632R.TW",
            action="SELL",
            quantity=qty,
            decision_day="2024-12-03",
            target_day="2024-12-11",
            expires_at="2024-12-12T08:55:00+08:00",
        )
        store.put_decision_record(_ca_index_slot_id(binding["binding_id"], "2024-12-03", slot), {"decision_id": did})
        store.put_decision_record(did + _CA_PENDING_SUFFIX, rec)

    def daily_reader(symbol, session_date, now):
        return [{
            "symbol": symbol,
            "bar_frequency": "1d",
            "bar_start": f"{session_date}T09:00:00+08:00",
            "bar_availability_ts": f"{session_date}T16:00:00+08:00",
            "open": 22.96,
            "close": 23.0,
        }]

    producer = PaperSignalProducer(
        store_for=lambda _b: store,
        strategy=lambda _b, _now: [],
        daily_bar_reader=daily_reader,
        telemetry_for=lambda _b: _NoopTelemetry(),
        corporate_action_root=ca_root,
    )
    assert producer.settle_pending_intraday(binding, "2024-12-11T17:00:00+08:00", decision_ids=[did_exact, did_frac]) == 2
    settled_exact = store.get_decision_record(did_exact + _CA_SETTLEMENT_SUFFIX)
    assert settled_exact["original_quantity"] == 7000
    assert settled_exact["converted_quantity"] == 1000
    assert settled_exact["corporate_action_adjustment"]["actions"][0]["quantity_factor_numerator"] == 1
    assert settled_exact["corporate_action_adjustment"]["actions"][0]["quantity_factor_denominator"] == 7

    settled_frac = store.get_decision_record(did_frac + _CA_SETTLEMENT_SUFFIX)
    assert settled_frac["original_quantity"] == 7001
    assert settled_frac["converted_quantity"] == 1000


