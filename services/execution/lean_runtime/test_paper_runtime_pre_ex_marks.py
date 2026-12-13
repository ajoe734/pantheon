"""Paper valuations use the units of the held shares, even before the ex-date open."""

from datetime import datetime
from unittest.mock import Mock

import pytest

from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm, PaperRuntimeService
from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
from services.execution.lean_runtime.performance_telemetry import MarketMark
from services.execution.lean_runtime.runtime_identity import RuntimeIdentity
from services.execution.lean_runtime.test_paper_runtime import TEST_POOL_RECORD, _FakeTelemetryEmitter, _ca_row

SYMBOL = "2330.TW"
FILL = "2026-12-08T01:00:00Z"
CLOSE = "2026-12-09T05:30:00Z"
PRE_OPEN = "2026-12-09T23:35:00Z"  # 07:35 Taipei on the ex-date
EX = "2026-12-10"


def _action(kind="split", *, date=EX, previous=100.0, reference=25.0, ratio=4.0, **kwargs):
    return _ca_row(
        symbol="2330", action_type=kind, effective_date=date, previous_close=previous,
        reference_price=reference, price_factor=reference / previous, quantity_factor=ratio,
        halt_start=None, resume_date=None, **kwargs,
    )


def _book(*actions):
    algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, risk_policy=TEST_POOL_RECORD["risk_policy"])
    algo.BindPerformanceBinding("rb-pre-ex")
    algo._commit_fill(SYMBOL, next_quantity=1000, next_cash=900_000, execution_price=100,
                      price_as_of=FILL, filled_at=FILL)
    for action in actions:
        result = algo.ApplyCorporateAction(action, as_of_session=EX, applied_at=PRE_OPEN)
        assert result["status"] == "applied", result
    return algo


def _close(price=100.0, as_of=CLOSE, observed_at=None):
    return MarketMark(SYMBOL, price, as_of, "source-ingest://close", quote_currency="TWD",
                      observed_at=observed_at or as_of, lineage={"source_ids": ["tw-official:twse"]})


def _value(tmp_path, algo, mark, *, now=PRE_OPEN, future=None):
    emitter = _FakeTelemetryEmitter()
    provider = Mock()
    raw = {mark.symbol: mark}
    provider.resolve.return_value = (raw, {})
    futures = Mock()
    if future:
        futures.resolve.return_value = ({future.symbol: future}, {})
    service = PaperRuntimeService(
        store=InMemoryPendingSignalStore([]), identity=RuntimeIdentity.from_env({}), runtime_manager_client=Mock(),
        telemetry_emitter=emitter, mark_provider=provider, futures_mark_provider=futures,
        lifecycle_outbox_path=tmp_path / "outbox.json",
    )
    service._algo = algo
    service._valuation_now = lambda: datetime.fromisoformat(now.replace("Z", "+00:00"))
    service._maybe_emit_performance_snapshots()
    assert raw[mark.symbol] is mark
    assert [e["event_type"] for e in emitter.events] == [
        "pnl_snapshot", "drawdown_snapshot",
    ], service._performance_telemetry
    return emitter.events


def test_pre_open_split_keeps_equity_and_both_valuation_legs_in_post_split_units(tmp_path):
    action = _action()
    algo = _book(action)
    close = _close()
    events = _value(tmp_path, algo, close)
    assert algo.assert_ledger_reconciliation()["equity"] == 1_000_000
    assert algo.Securities[SYMBOL].Price == 25
    assert algo.get_instrument_position("eq:2330")["mark_price"] == 25
    for event in events:
        assert event["metrics"]["portfolio_value"] == 1_000_000
        assert event["metadata"]["mark_refs"] == [
            {**close.to_dict(), "price": 25, "adjusted_action_ids": [action["action_id"]]}
        ]
        assert event["metadata"]["position_facts"] == [{
            "symbol": SYMBOL, "quantity": 4000, "multiplier": 1, "mark_price": 25,
            "notional": 100_000, "initial_margin_reserved": None, "maintenance_margin_required": None,
        }]


def test_repeated_pre_ex_marks_leave_capital_return_in_cash_once(tmp_path):
    action = _action("capital_reduction", reference=122.5, ratio=0.8, capital_return=2.0)
    algo = _book(action)
    close = _close()
    algo.apply_market_marks({SYMBOL: close})
    pnl, _ = _value(tmp_path, algo, close)
    assert algo.performance_ledger()["cash"] == 902_000
    assert algo.assert_ledger_reconciliation()["equity"] == pytest.approx(1_000_000)
    assert pnl["metrics"]["portfolio_value"] == pytest.approx(1_000_000)
    assert pnl["metadata"]["mark_refs"][0]["price"] == pytest.approx(122.5)


def test_future_uses_its_own_mark_and_same_tick_margins(tmp_path):
    algo = _book(_action())
    contract = "ssf:QFF:202612"
    algo._session_clock = lambda: datetime.fromisoformat(PRE_OPEN.replace("Z", "+00:00"))
    algo._commit_futures_fill(
        symbol=SYMBOL, underlying="2330", instrument_id=contract, contract="QFF",
        contract_month="202612", multiplier=100, signed_fill_qty=2, fill_price=100,
        price_as_of=CLOSE, price_source="settlement",
    )
    before = algo.get_instrument_position(contract)
    future = MarketMark(contract, 110, CLOSE, "settlement")
    pnl, _ = _value(tmp_path, algo, _close(), future=future)
    assert future.to_dict() in pnl["metadata"]["mark_refs"]
    row = next(r for r in pnl["metadata"]["position_facts"] if r["symbol"] == contract)
    assert row["mark_price"] == 110 and row["notional"] == 22_000
    marked = algo.get_instrument_position(contract)
    for key in ("initial_margin_reserved", "maintenance_margin_required"):
        assert marked[key] != before[key]
        assert row[key] == marked[key]


@pytest.mark.parametrize("as_of", ["2026-12-09T16:00:00Z", "2026-12-10T05:30:00Z", "2026-12-11T05:30:00Z"])
def test_from_taipei_midnight_mark_passes_through_without_action_ids(tmp_path, as_of):
    algo = _book(_action())
    now = "2026-12-11T06:00:00Z" if as_of.startswith("2026-12-11") else "2026-12-10T06:00:00Z"
    mark = _close(27, as_of, observed_at=now)
    pnl, _ = _value(tmp_path, algo, mark, now=now)
    assert pnl["metadata"]["mark_refs"] == [mark.to_dict()]
    assert algo.Securities[SYMBOL].Price == 27


def test_multiple_actions_in_date_order_exclude_other_symbols_and_cash_dividends(tmp_path):
    first = _action("par_value_change", date="2026-12-09")
    second = _action("reverse_split", previous=25, reference=50, ratio=0.5)
    algo = _book(first, second)
    algo._applied_corporate_action_units.reverse()
    cash = algo.ApplyCorporateAction(_action("cash_dividend"), as_of_session=EX)
    assert cash["reason"] == "cash_dividend_not_adjusted"
    other = MarketMark("0050.TW", 70, CLOSE, "source-ingest://close")
    algo.apply_market_marks({other.symbol: other})
    assert algo.Securities[other.symbol].Price == 70
    mark = _close(25)
    pnl, _ = _value(tmp_path, algo, mark)
    assert pnl["metadata"]["mark_refs"] == [
        {**mark.to_dict(), "price": 50, "adjusted_action_ids": [second["action_id"]]}
    ]
    earlier = _close(100, "2026-12-08T05:30:00Z")
    _, ids = algo.apply_market_marks({SYMBOL: earlier})
    assert algo.Securities[SYMBOL].Price == 50
    assert ids[SYMBOL] == [first["action_id"], second["action_id"]]


def test_stock_dividend_uses_published_factor_on_the_actual_quote(tmp_path):
    action = _action("stock_dividend", reference=83.33, ratio=1.2)
    algo = _book(action)
    pnl, _ = _value(tmp_path, algo, _close(105))
    assert pnl["metadata"]["mark_refs"][0]["price"] == pytest.approx(105 * action["price_factor"])
