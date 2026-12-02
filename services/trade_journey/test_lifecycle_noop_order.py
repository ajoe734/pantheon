from services.trade_journey.lifecycle_noop_order import is_noop_order


def _order(**overrides):
    event = {"event_type": "paper_order_simulated"}
    event.update(overrides)
    return event


def test_noop_without_fill_or_quantity():
    assert is_noop_order(_order(), {})
    assert is_noop_order(_order(), {"fill_quantity": 0})
    assert is_noop_order(_order(metrics={"fill_quantity": "0.0"}), {})


def test_not_noop_when_filled_submitted_or_quantified():
    assert not is_noop_order(_order(fill_id="f1"), {})
    assert not is_noop_order(_order(), {"fill_id": "f1"})
    assert not is_noop_order(_order(metrics={"submitted_to_broker": True}), {})
    assert not is_noop_order(_order(quantity=3), {})
    assert not is_noop_order(_order(quantity="abc"), {})


def test_other_event_types_are_not_noop_orders():
    assert not is_noop_order({"event_type": "position_snapshot"}, {})


def test_at_target_no_trade_at_submission_with_requested_quantity_is_noop():
    metadata = {
        "no_trade_at_submission": True,
        "broker_submission_status": "no_trade_at_submission",
        "submitted_to_broker": False,
        "reason": "already_at_target",
        "reason_code": "already_at_target",
        "binding_limit": "already_at_target",
        "requested_quantity": 356.0,
        "permitted_units": 0,
        "no_trade_sizing_evidence": {
            "target_notional": 40000.0,
            "existing_same_direction_exposure": 40474.5,
            "existing_same_direction_weight": 0.394224,
            "also_zero_caps": ["max_single_name_weight"],
        },
    }
    event = _order(
        quantity=0.0,
        broker_submission_status="no_trade_at_submission",
        submitted_to_broker=False,
        metrics={
            "action": "BUY",
            "fill_quantity": 0.0,
            "noop_count": 1,
            "requested_quantity": 356.0,
            "submitted_to_broker": False,
        },
        metadata=metadata,
    )
    assert is_noop_order(event, metadata)
    assert not is_noop_order({**event, "quantity": 1.0}, metadata)
    assert not is_noop_order({**event, "submitted_to_broker": True}, metadata)
    assert not is_noop_order(
        {**event, "metrics": {**event["metrics"], "fill_quantity": 1.0}},
        metadata,
    )
