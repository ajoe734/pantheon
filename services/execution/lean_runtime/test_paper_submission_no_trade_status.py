"""Submission no-trade publishers and unchanged neighbouring event paths."""
from copy import deepcopy
from datetime import datetime
import inspect
import textwrap
from uuid import UUID

import pytest

from services.execution.lean_runtime import paper_runtime as runtime
from services.execution.lean_runtime import test_paper_runtime as fixtures
from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
from services.execution.lean_runtime.signal_producer import build_decision_signals

NOW = "2026-11-19T01:00:00Z"
NO_TRADE_CASES = (
    "cash_close", "future_close", "already_at_target", "position_already_closed",
    "target_notional", "existing_holdings_target_notional", "zero_permitted",
)
UNCHANGED_CASES = ("fill", "rejection", "resized", "signal_noop", "filtered", "parked")


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        instant = cls.fromisoformat(NOW.replace("Z", "+00:00"))
        return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)


def _before_status_fix():
    """Execute the same submission method with precisely the six additions removed.

    This differential oracle keeps all other current-dev behaviour, including
    concurrent fixes in this large method, rather than copying an old runtime.
    """
    source = textwrap.dedent(inspect.getsource(runtime.PaperExecutionAlgorithm.SubmitTaiwanBrokerOrder))
    lines = source.splitlines(keepends=True)
    removed = [line for line in lines if line.strip() in {
        '"order_status": "not_submitted",', '"decision_status": "no_order",',
    }]
    assert len(removed) == 6
    scope = dict(vars(runtime))
    exec(compile("".join(line for line in lines if line not in removed),
                 "<submission-before-status-fix>", "exec"), scope)
    return scope["SubmitTaiwanBrokerOrder"]


def produce_case(case, tmp_path, monkeypatch, *, before=False):
    """Real Submit/Record publisher -> service handler -> canonical emitter/outbox."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PANTHEON_PERFORMANCE_STATE_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("PANTHEON_LIFECYCLE_OUTBOX_PATH", str(tmp_path / "outbox.json"))
    # OrderEvent's default_factory retains the original _iso_now function;
    # freeze its datetime dependency too so both runs use the same timestamp.
    monkeypatch.setattr(runtime, "datetime", _FixedDatetime)
    monkeypatch.setattr(runtime.uuid, "uuid4", lambda: UUID("50000000-0000-4000-8000-000000000001"))
    owner = fixtures.TestPaperSizingBoundRiskPolicySubmissionRecheck()
    emitted, events = [], []
    algo, pool = owner._make_2317_algo(events, policy_dict={"max_single_name_weight": .1} if case == "already_at_target" else {})
    helper = fixtures.PaperRuntimeServiceTest()
    binding = helper._binding()
    binding["tenant_id"] = "tenant-dev"
    identity = helper._identity()

    class Emitter(runtime.RuntimeTelemetryEmitter):
        def emit_payload(self, payload):
            emitted.append(deepcopy(payload))
            return True

    service = runtime.PaperRuntimeService(
        store=InMemoryPendingSignalStore(), identity=identity,
        runtime_manager_client=fixtures._FakeRuntimeManagerClient([binding]),
        telemetry_emitter=Emitter(identity, fixtures._FakeBindingResolver(binding)),
        capital_pool_reader=lambda _: pool,
    )
    service._algo = algo

    def sink(event):
        events.append(event)
        service._on_order_event(event)

    algo._event_sink = sink
    [signal] = build_decision_signals({
        "decision_id": "decision-" + case, "signal_id": "signal-" + case,
        "strategy_id": "strategy-submission-status", "timestamp": NOW,
        "tenant_id": "tenant-dev", "environment": "paper", "symbol": "2317.TW",
        "action": "BUY", "direction": "LONG", "quantity": 45,
        "quantity_type": "SHARES", "run_id": "run-" + case,
    }, binding_id=binding["binding_id"], runtime_id=binding["runtime_id"])
    metadata = service._signal_lifecycle_metadata(signal)
    owner._set_2317_signal_context(algo, **metadata)
    side, quantity, quantity_type = "buy", 45, "SHARES"
    if case in {"cash_close", "future_close"}:
        side = "sell"
        algo._current_signal_metadata["close_leg"] = True
        if case == "future_close":
            quantity_type = "CONTRACTS"
            algo._current_signal_metadata.update({
                "instrument_id": "ssf:DHF:202612", "kind": "stock_future",
                "contract": "DHF", "contract_month": "202612", "multiplier": 2000,
            })
    elif case == "already_at_target":
        algo.resolve_starting_cash()
        algo._holding("2317.TW").Quantity = 45
        algo._cash = 100309.1246875 - 45 * 225
        algo._current_signal_metadata.update(market_price=225, target_notional=10000)
    elif case in NO_TRADE_CASES or case == "rejection":
        reason = "available_cash_after_fees" if case in {"zero_permitted", "rejection"} else case
        algo.EvaluateOrderRiskGate = lambda **_: {
            "accepted": False, "reason": reason, "required": 1, "available": 0, "limit": 0,
            "decision_id": "risk-decision-test",
            "risk_policy_id": "rp-test", "risk_policy_version": "1", "risk_policy_digest": "digest-test",
            "sizing_evidence": {"permitted_units": 0, "binding_limit": reason},
        }
        if case == "zero_permitted":
            algo._current_signal_metadata["no_trade_on_zero_permitted"] = True
    elif case == "resized":
        quantity = 451
        algo._current_signal_metadata["market_price"] = 225
    try:
        if case in {"signal_noop", "filtered"}:
            algo.RecordSignalNoop(
                "2317.TW", signal_id=signal["signal_id"],
                noop_reason="hold" if case == "signal_noop" else "stale_signal",
                requested_quantity=45, quantity_type="SHARES", order_type="MARKET",
                broker_submission_status="not_submitted_signal_noop" if case == "signal_noop" else "not_submitted_signal_filtered",
                submitted_to_broker=False,
            )
        elif case == "parked":
            parked = {**signal, "metadata": {**signal.get("metadata", {}),
                                            "decision_status": "pending_settlement"}}
            algo.RecordSignalProcessed(parked)
        else:
            submit = _before_status_fix().__get__(algo) if before else algo.SubmitTaiwanBrokerOrder
            submit("2317.TW", signal_id=signal["signal_id"], side=side,
                   quantity=quantity, quantity_type=quantity_type,
                   action="SELL" if side == "sell" else "BUY")
    finally:
        owner.doCleanups()
    assert events and all(event.created_at == NOW for event in events)
    return events, emitted, algo, service


@pytest.mark.parametrize("case", NO_TRADE_CASES)
def test_submission_no_trade_adds_only_statuses_and_skips_telemetry(case, tmp_path, monkeypatch):
    before, baseline_telemetry, _, _ = produce_case(case, tmp_path / "before", monkeypatch, before=True)
    after, telemetry, algo, service = produce_case(case, tmp_path / "after", monkeypatch)
    assert len(before) == len(after) == len(telemetry) == 1
    event = after[0]
    assert event.event_type == "paper_order_simulated"
    assert event.quantity == 0 and event.submitted_to_broker is False
    assert event.broker_submission_status == ("position_already_closed" if case.endswith("close") else "no_trade_at_submission")
    assert event.metadata["order_status"] == "not_submitted"
    assert event.metadata["decision_status"] == "no_order"
    baseline, changed = before[0].to_dict(), event.to_dict()
    changed["metadata"].pop("order_status")
    changed["metadata"].pop("decision_status")
    assert changed == baseline
    assert telemetry[0]["metadata"]["risk_status"] == "skipped"
    changed_telemetry = deepcopy(telemetry)
    for key in ("order_status", "decision_status", "risk_status"):
        changed_telemetry[0]["metadata"].pop(key)
    assert changed_telemetry == baseline_telemetry
    assert algo._last_submission_outcome["status"] == "no_trade"
    assert algo.active_order_reservations() == []
    # Completed-submission replay still uses the stored outcome, not event statuses.
    algo.SubmitTaiwanBrokerOrder("2317.TW", signal_id=event.metadata["signal_id"],
                                side="sell" if case.endswith("close") else "buy",
                                quantity=45, quantity_type="SHARES", action="BUY")
    assert after[-1].metadata["duplicate_retry"] is True
    assert after[-1].metadata["original_outcome"]["status"] == "no_trade"
    assert service._lifecycle_outbox.snapshot()["pending_count"] == 0


@pytest.mark.parametrize("case", UNCHANGED_CASES)
def test_other_publish_paths_match_before_fix(case, tmp_path, monkeypatch):
    before, before_telemetry, _, _ = produce_case(case, tmp_path / "before", monkeypatch, before=True)
    after, after_telemetry, _, _ = produce_case(case, tmp_path / "after", monkeypatch)
    assert before and before_telemetry
    assert [e.to_dict() for e in before] == [e.to_dict() for e in after]
    assert before_telemetry == after_telemetry
    if case in {"fill", "resized"}:
        assert after[0].event_type == "paper_fill_simulated"
        assert bool(after[0].metadata.get("resized_at_submission")) == (case == "resized")
    elif case == "rejection":
        assert after[0].event_type == "order_rejection"
    elif case == "parked":
        assert next(e for e in after_telemetry if e["event_type"] == "trade_decision")["metadata"]["decision_status"] == "pending_settlement"
    else:
        assert after[0].metadata["order_status"] == "not_submitted"
