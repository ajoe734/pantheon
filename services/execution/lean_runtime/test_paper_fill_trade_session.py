"""A fill priced the session before an applied ex-date is booked in post-action units."""

import json
import tempfile
import unittest
from pathlib import Path

from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm

S = "2026-12-09"
EX = "2026-12-10"
OPEN_S = "2026-12-09T01:00:00Z"        # S open, 09:00 Taipei
COMMIT = "2026-12-09T23:35:00Z"        # S+1 07:35 Taipei, after the ex-date started
EARLY_HELD = "2026-12-01T05:00:00Z"
SYM = "2330.TW"


def _action(ex=EX):
    return {
        "action_id": f"ca-{ex}", "venue": "TWSE", "symbol": "2330", "action_type": "split",
        "effective_date": ex, "quantity_factor": 1.5, "quantity_factor_numerator": 3,
        "quantity_factor_denominator": 2, "price_factor": 2 / 3, "reference_price": 66.0,
        "adjustment_eligible": True,
    }


def _book(held=0.0, state_path=None):
    algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=state_path)
    algo._ensure_starting_cash()
    if held:
        algo._commit_fill(SYM, next_quantity=held, next_cash=1_000_000.0 - held * 100.0,
                          execution_price=100.0, price_as_of=EARLY_HELD, filled_at=EARLY_HELD)
    return algo


def _fill(algo, delta, *, late=True, price=110.0, **kw):
    prev = algo.Portfolio[SYM].Quantity if SYM in algo.Portfolio else 0.0
    algo._commit_fill(
        SYM, next_quantity=prev + delta, next_cash=algo._cash - delta * price,
        execution_price=price, price_as_of=OPEN_S, filled_at=COMMIT, is_market=True, **kw,
    )


def _state(algo):
    pos = next(iter(algo._instrument_positions.values()))
    return {
        "qty": algo.Portfolio[SYM].Quantity, "cash": round(algo._cash, 6),
        "avg": round(pos["average_entry_price"], 6), "costs": round(algo._total_costs, 6),
        "realized": round(algo._realized_pnl, 6), "ids": list(algo._applied_corporate_action_ids),
        "opened": pos["opened_session"], "last": pos["last_fill_session"],
    }


class TradeSessionRule(unittest.TestCase):
    def test_market_uses_price_date_limit_uses_fill_time(self):
        f = PaperExecutionAlgorithm._fill_trade_session
        self.assertEqual(f(is_market=True, price_as_of=OPEN_S, filled_at=COMMIT), S)
        self.assertEqual(f(is_market=False, price_as_of=OPEN_S, filled_at=COMMIT), EX)
        self.assertEqual(f(is_market=True, price_as_of=None, filled_at=COMMIT), EX)


class LateFillAcrossExDate(unittest.TestCase):
    def _compare(self, held, delta, expect_qty):
        early = _book(held)          # reference: S fill committed before the action
        _fill(early, delta)
        early.ApplyCorporateAction(_action(), as_of_session=EX)
        late = _book(held)           # action applied first, S fill committed late
        late.ApplyCorporateAction(_action(), as_of_session=EX)
        _fill(late, delta)
        late.ApplyCorporateAction(_action(), as_of_session=EX)  # idempotent re-tick
        self.assertEqual(_state(late)["qty"], expect_qty)
        self.assertEqual(_state(late), _state(early))
        return late

    def test_first_buy(self):
        a = self._compare(0.0, 100.0, 150.0)
        self.assertEqual(_state(a)["opened"], S)

    def test_add_to_held(self):
        self._compare(100.0, 100.0, 300.0)

    def test_sell_all(self):
        a = _book(100.0)
        a.ApplyCorporateAction(_action(), as_of_session=EX)
        _fill(a, -100.0)
        self.assertEqual(a.Portfolio[SYM].Quantity, 0.0)

    def test_partial_sell(self):
        self._compare(100.0, -40.0, 90.0)

    def test_fill_priced_on_ex_date_not_adjusted(self):
        a = _book(100.0)
        a.ApplyCorporateAction(_action(), as_of_session=EX)
        a._commit_fill(SYM, next_quantity=250.0, next_cash=a._cash - 100 * 70.0,
                       execution_price=70.0, price_as_of="2026-12-10T01:00:00Z",
                       filled_at=COMMIT, is_market=True)
        self.assertEqual(a.Portfolio[SYM].Quantity, 250.0)

    def test_units_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "ledger.json")
            a = _book(100.0, state_path=path)
            a.ApplyCorporateAction(_action(), as_of_session=EX)
            self.assertTrue(a._persist_state())
            raw = json.loads(Path(path).read_text())
            self.assertEqual(len(raw["applied_corporate_action_units"]), 1)
            raw["ledger_started_at"] = "2026-11-01T00:00:00Z"  # fixture fills are dated in the past
            Path(path).write_text(json.dumps(raw))
            b = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=path)
            self.assertEqual(b.Portfolio[SYM].Quantity, 150.0)
            self.assertEqual(str(b._applied_unit_ratio(SYM, S)[0]), "3/2")
            self.assertEqual(b._applied_unit_ratio(SYM, EX)[0], 1)


class ReplayEqualsLive(unittest.TestCase):
    def _events(self, identity, binding, delta, with_price_as_of=True):
        def ev(eid, qty, price, created, count, extra=None):
            return {
                "event_id": eid, "event_type": "paper_fill_simulated", "created_at": created,
                "tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool",
                "persona_id": "p", "binding_id": binding, "runtime_binding_id": binding,
                "deployment_stage": "paper",
                "metrics": {"fill_quantity": qty, "fill_price": price},
                "metadata": {"symbol": SYM, "kind": "cash_share", "ledger_committed": True,
                             "ledger_fill_count": count, "fee": 0.0, "tax": 0.0,
                             "paper_account": identity, **(extra or {})},
            }
        return [
            ev("e1", 100.0, 100.0, EARLY_HELD, 1),
            ev("e2", delta, 110.0, COMMIT, 2,
               {"market_price_as_of": OPEN_S} if with_price_as_of else None),
        ]

    def _replay(self, delta, with_price_as_of=True):
        identity = {"tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool",
                    "persona_id": "p", "deployment_mode": "paper"}
        events = self._events(identity, "rb", delta, with_price_as_of)
        return PaperExecutionAlgorithm._replay_account_fills(
            identity, ["rb"], events, 1_000_000.0, corporate_actions=[_action()],
            as_of_session=EX,
        )

    def test_replay_matches_live_for_late_fill(self):
        for delta, qty in ((100.0, 300.0), (-100.0, 0.0), (-40.0, 90.0)):
            live = _book(100.0)
            live.ApplyCorporateAction(_action(), as_of_session=EX)
            _fill(live, delta)
            rep = self._replay(delta)
            self.assertEqual(rep.Portfolio[SYM].Quantity, qty)
            self.assertAlmostEqual(rep._cash, live._cash, places=6)
            self.assertAlmostEqual(rep._realized_pnl, live._realized_pnl, places=6)
            self.assertEqual(rep._applied_corporate_action_ids, live._applied_corporate_action_ids)
            if qty:
                self.assertEqual(_state(rep)["avg"], _state(live)["avg"])
                self.assertEqual(
                    (_state(rep)["opened"], _state(rep)["last"]),
                    (_state(live)["opened"], _state(live)["last"]),
                )

    def test_event_without_market_price_as_of_falls_back_to_created_at(self):
        rep = self._replay(100.0, with_price_as_of=False)
        self.assertEqual(rep.Portfolio[SYM].Quantity, 250.0)


class SavedPositionDateRepair(unittest.TestCase):
    def test_later_saved_date_gets_verified_history_date(self):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest

        bindings = PaperAccountCarryTest.native_bindings()
        identity = paper_account_identity(bindings[-1])
        base = {k: v for k, v in identity.items() if k != "deployment_mode"}

        def ev(eid, qty, created, count, extra=None):
            return {
                "event_id": eid, "event_type": "paper_fill_simulated", "created_at": created,
                **base, "binding_id": "new", "runtime_binding_id": "new", "deployment_stage": "paper",
                "metrics": {"fill_quantity": qty, "fill_price": 100.0},
                "metadata": {"symbol": SYM, "kind": "cash_share", "ledger_committed": True,
                             "ledger_fill_count": count, "fee": 0.0, "tax": 0.0,
                             "paper_account": identity, "ledger_initial_cash": 1_000_000.0,
                             **(extra or {})},
            }

        history = {"complete": True, "initial_cash": 1_000_000.0, "events": [
            ev("e1", 100.0, "2026-12-03T05:00:00Z", 1),
            ev("e2", 100.0, COMMIT, 2, {"market_price_as_of": OPEN_S}),
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            algo = PaperExecutionAlgorithm(state_path=Path(tmp) / "book.json")
            self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history=history))
            pos = next(iter(algo._instrument_positions.values()))
            self.assertEqual((pos["opened_session"], pos["last_fill_session"]), ("2026-12-03", S))
            pos.update(opened_session="2026-12-10", last_fill_session="2026-12-10")  # old rule
            self.assertTrue(algo._persist_state())
            self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history=history))
            pos = next(iter(algo._instrument_positions.values()))
            self.assertEqual((pos["opened_session"], pos["last_fill_session"]), ("2026-12-03", S))


def _pending(delta, *, is_market=True, price=110.0, filled_at=None, symbol=SYM):
    native = symbol.split(".")[0]
    return {
        "signal_id": "sig-late", "symbol": symbol, "native": native, "exchange": "TSE",
        "resolved_inst_id": f"eq:{native}", "resolved_kind": "cash_share",
        "side": "buy" if delta > 0 else "sell", "qty": abs(delta), "action": "BUY" if delta > 0 else "SELL",
        "is_market": is_market, "resolved_multiplier": 1.0, "contract_code": None,
        "resolved_month": None, "market_price": price, "limit_price": None if is_market else price,
        "market_price_as_of": OPEN_S, "market_price_source": "source-ingest://test",
        "base_metadata": {"order_type": "market" if is_market else "limit",
                          "market_price_as_of": OPEN_S, "symbol": symbol},
        "gate_result": {"risk_status": "succeeded", "decision_id": "d1"},
        "partial_clamped": False, "resized_at_submission": False, "resize_reason": None,
        "requested_quantity": abs(delta), "reason": "test", "diagnostic": None,
        "submitted_at": COMMIT, "filled_at": COMMIT,
    }


def _reconcile(algo, delta, **kw):
    """Book a fill through the reconciled broker path (the live commit + publish code)."""
    algo._uncertain_broker_submissions["sig-late"] = _pending(delta, **kw)
    algo.reconcile_uncertain_broker_order("sig-late", outcome="filled", fill_price=kw.get("price", 110.0))


def _lifecycle(algo_events, identity, binding):
    out = []
    for n, ev in enumerate(algo_events, 1):
        if ev.event_type != "paper_fill_simulated":
            continue
        out.append({
            "event_id": ev.event_id, "event_type": ev.event_type, "created_at": ev.created_at,
            "tenant_id": identity["tenant_id"], "runtime_id": identity["runtime_id"],
            "capital_pool_id": identity["capital_pool_id"], "persona_id": identity["persona_id"],
            "binding_id": binding, "runtime_binding_id": binding, "deployment_stage": "paper",
            "metrics": {"fill_quantity": ev.quantity, "fill_price": ev.fill_price},
            "metadata": dict(ev.metadata),
        })
    return out


class DrainOnceLateFill(unittest.TestCase):
    """Idle drain_once ticks apply the action at S+1 00:05 Taipei; the S fill lands later."""

    IDENTITY = {"tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool",
                "persona_id": "p", "deployment_mode": "paper"}

    def _service(self, tmp, held, now):
        from datetime import datetime, timezone
        from services.execution.lean_runtime.paper_runtime import PaperRuntimeService
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
        from services.execution.lean_runtime.runtime_identity import RuntimeIdentity
        from services.execution.lean_runtime.test_paper_runtime import (
            TestPaperCorporateActionQuantityAdjustment as H, _FakeRuntimeManagerClient,
            _FakeTelemetryEmitter, _ca_row,
        )
        from services.source_ingestion.corporate_action_reader import (
            persist_verified_actions, read_corporate_actions,
        )

        binding = H()._account_binding()
        identity = RuntimeIdentity.from_env({
            "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
            "PANTHEON_RUNTIME_MODE": "paper", "PANTHEON_RUNTIME_ID": binding["runtime_id"],
            "PANTHEON_RUNTIME_BINDING_ID": binding["binding_id"],
            "PANTHEON_CAPITAL_POOL_ID": binding["capital_pool_id"],
            "PANTHEON_PERSONA_ID": binding["persona_id"],
        })
        root = Path(tmp) / "market_data_store"
        row = _ca_row(symbol="0050", effective_date=EX, quantity_factor=1.5, price_factor=2 / 3,
                      reference_price=66.0, previous_close=99.0, halt_start=None, resume_date=None,
                      available_time="2026-12-08T10:00:00Z")
        persist_verified_actions(root, [row])
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(), identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            lifecycle_outbox_path=Path(tmp) / "lifecycle.json",
            corporate_action_reader=lambda syms, a, b, *, as_of=None: read_corporate_actions(
                root, syms, a, b, as_of=as_of),
        )
        algo = service._algo
        algo._initial_cash = algo._cash = 1_000_000.0
        algo._starting_cash_resolved = True
        service._valuation_now = lambda: datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)
        service.drain_once()  # bind the account before the book holds anything
        if held:
            algo._commit_fill("0050.TW", next_quantity=held, next_cash=algo._cash - held * 100.0,
                              execution_price=100.0, price_as_of=EARLY_HELD, filled_at=EARLY_HELD)
        service._valuation_now = lambda: now
        return service, algo, binding

    def _drive(self, held, delta, *, fill_at=(2026, 12, 9, 23, 35), **fill_kw):
        from datetime import datetime, timezone
        sym = "0050.TW"
        with tempfile.TemporaryDirectory() as tmp:
            service, algo, binding = self._service(
                tmp, held, datetime(2026, 12, 9, 16, 5, tzinfo=timezone.utc))
            events = []
            algo._event_sink = events.append
            service.drain_once()  # S+1 00:05 Taipei: action applied before the S fill exists
            service.drain_once()
            self.assertEqual(algo._applied_corporate_action_ids, ["TWSE:0050:split:2026-12-10"] if held else [])
            service._valuation_now = lambda: datetime(*fill_at, tzinfo=timezone.utc)
            real_drain = service._consumer.drain

            def drain(*, algo):  # the S signal is released and filled inside the drain
                real_drain(algo=algo)
                _reconcile(algo, delta, symbol=sym, **fill_kw)
            service._consumer.drain = drain
            service.drain_once()
            service._consumer.drain = real_drain
            service.drain_once()
            live = self._state(algo, sym)
            ids = list(algo._applied_corporate_action_ids)

            early = PaperExecutionAlgorithm(initial_cash=1_000_000.0)  # S fill booked before the action
            early._ensure_starting_cash()
            if held:
                early._commit_fill(sym, next_quantity=held, next_cash=1_000_000.0 - held * 100.0,
                                   execution_price=100.0, price_as_of=EARLY_HELD, filled_at=EARLY_HELD)
            _reconcile(early, delta, symbol=sym, **fill_kw)
            early.ApplyCorporateAction({**_action(), "symbol": "0050"}, as_of_session=EX)
            return live, self._state(early, sym), ids, events, binding, algo

    @staticmethod
    def _state(algo, sym):
        pos = next(iter(algo._instrument_positions.values()), None) or {}
        for key, cand in algo._instrument_positions.items():
            if key[0] != "default_binding":
                pos = cand
        return {
            "qty": algo.Portfolio[sym].Quantity if sym in algo.Portfolio else 0.0,
            "cash": round(algo._cash, 4), "costs": round(algo._total_costs, 4),
            "realized": round(algo._realized_pnl, 4),
            "avg": round(pos.get("average_entry_price", 0.0), 4) if pos.get("quantity") else 0.0,
            "opened": pos.get("opened_session") if pos.get("quantity") else None,
            "last": pos.get("last_fill_session") if pos.get("quantity") else None,
        }

    def _check(self, held, delta, qty, **kw):
        live, early, ids, events, binding, algo = self._drive(held, delta, **kw)
        self.assertEqual(live["qty"], qty)
        self.assertEqual(live, early)
        self.assertLessEqual(len(ids), 1)  # counted once
        # the published event replays to the same book
        recorded = _lifecycle(events, {**self.IDENTITY, "persona_id": binding["persona_id"],
                                       "runtime_id": binding["runtime_id"],
                                       "capital_pool_id": binding["capital_pool_id"],
                                       "tenant_id": binding["tenant_id"]}, binding["binding_id"])
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["metrics"]["fill_quantity"], delta)
        self.assertEqual(recorded[0]["metrics"]["fill_price"], 110.0)  # session-S units
        return live, ids, recorded, binding, algo

    def test_first_buy_ends_150(self):
        live, *_ = self._check(0.0, 100.0, 150.0)
        self.assertEqual(live["opened"], S)

    def test_add_ends_300(self):
        self._check(100.0, 100.0, 300.0)

    def test_sell_all_ends_0(self):
        live, ids, *_ = self._check(100.0, -100.0, 0.0)
        self.assertEqual(ids, [])  # as when the S fill had been booked first

    def test_partial_sell_ends_90(self):
        self._check(100.0, -40.0, 90.0)

    def test_fill_committed_after_the_s_plus_1_open(self):
        self._check(100.0, 100.0, 300.0, fill_at=(2026, 12, 10, 2, 30))

    def test_limit_fill_with_market_price_as_of_belongs_to_fill_time(self):
        # A limit fill filled on S+1 is priced on the ex-date: never adjusted.
        _live, _early, ids, *_ = self._drive(100.0, 100.0, is_market=False)
        self.assertEqual(_live["qty"], 250.0)


class ReverseSplitLateFill(unittest.TestCase):
    def test_partial_and_full_sell_after_reverse_split(self):
        rs = {**_action(), "action_id": "ca-rs", "quantity_factor": 0.5, "quantity_factor_numerator": 1,
              "quantity_factor_denominator": 2, "price_factor": 2.0, "reference_price": 200.0}
        for delta, qty in ((-40.0, 30.0), (-100.0, 0.0)):
            early = _book(100.0)
            _fill(early, delta)
            early.ApplyCorporateAction(rs, as_of_session=EX)
            late = _book(100.0)
            late.ApplyCorporateAction(rs, as_of_session=EX)
            _fill(late, delta)
            late.assert_ledger_reconciliation()
            self.assertEqual(late.Portfolio[SYM].Quantity, qty)
            self.assertEqual(_state(late)["cash"], _state(early)["cash"])

    def test_sell_is_clamped_to_the_holding_in_session_units(self):
        rs = {**_action(), "action_id": "ca-rs", "quantity_factor": 0.5, "quantity_factor_numerator": 1,
              "quantity_factor_denominator": 2, "price_factor": 2.0, "reference_price": 200.0}
        late = _book(100.0)
        late.ApplyCorporateAction(rs, as_of_session=EX)  # 50 held after the action
        late._uncertain_broker_submissions["sig-late"] = _pending(-120.0)
        late.reconcile_uncertain_broker_order("sig-late", outcome="filled", fill_price=110.0)
        self.assertEqual(late.Portfolio[SYM].Quantity, 0.0)  # 120 requested, 100 held at S
        late.assert_ledger_reconciliation()


RS = {**_action(), "action_id": "ca-rs", "quantity_factor": 0.5, "quantity_factor_numerator": 1,
      "quantity_factor_denominator": 2, "price_factor": 2.0, "reference_price": 200.0}


class FractionalRemainderLiveEqualsReplay(unittest.TestCase):
    """Whole-share remainder and cash in lieu of a late fill match the book where S was first."""

    def _check(self, held, delta, action, qty):
        early = _book(held)
        _fill(early, delta)
        early.ApplyCorporateAction(action, as_of_session=EX)
        late = _book(held)
        late.ApplyCorporateAction(action, as_of_session=EX)
        _fill(late, delta)
        late.assert_ledger_reconciliation()
        self.assertEqual(late.Portfolio[SYM].Quantity, qty)
        if qty:
            self.assertEqual(_state(late), _state(early))
        else:
            self.assertEqual(_state(late)["cash"], _state(early)["cash"])
            self.assertAlmostEqual(late._realized_pnl, early._realized_pnl, places=6)
        # replay of the recorded fills reaches the same book
        ids = ReplayEqualsLive()
        identity = {"tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool",
                    "persona_id": "p", "deployment_mode": "paper"}
        events = ids._events(identity, "rb", delta)
        events[0]["metrics"]["fill_quantity"] = held
        rep = PaperExecutionAlgorithm._replay_account_fills(
            identity, ["rb"], events, 1_000_000.0, corporate_actions=[action], as_of_session=EX)
        self.assertEqual(rep.Portfolio[SYM].Quantity, qty)
        self.assertAlmostEqual(rep._cash, late._cash, places=6)
        self.assertAlmostEqual(rep._realized_pnl, late._realized_pnl, places=6)
        self.assertEqual(rep._applied_corporate_action_ids, late._applied_corporate_action_ids)
        return late, early

    def test_odd_partial_sell_on_split(self):
        late, early = self._check(100.0, -35.0, _action(), 97.0)
        self.assertEqual(_state(late)["qty"], 97.0)

    def test_odd_buy_on_split(self):
        self._check(100.0, 35.0, _action(), 202.0)

    def test_odd_sell_all_on_reverse_split(self):
        self._check(101.0, -101.0, RS, 0.0)

    def test_odd_partial_sell_on_reverse_split(self):
        self._check(101.0, -41.0, RS, 30.0)

    def test_second_late_fill_uses_the_updated_pre_action_quantity(self):
        early = _book(101.0)
        _fill(early, -41.0)
        _fill(early, -20.0)
        early.ApplyCorporateAction(RS, as_of_session=EX)
        late = _book(101.0)
        late.ApplyCorporateAction(RS, as_of_session=EX)
        _fill(late, -41.0)
        _fill(late, -20.0)
        self.assertEqual(_state(late), _state(early))


class MultiSymbolReplay(unittest.TestCase):
    def test_action_for_another_symbol_waits_for_its_own_fills(self):
        identity = {"tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool",
                    "persona_id": "p", "deployment_mode": "paper"}
        base = ReplayEqualsLive()._events(identity, "rb", 0.0)[1]

        def ev(eid, symbol, qty, created, count, as_of):
            return {**base, "event_id": eid, "created_at": created,
                    "metrics": {"fill_quantity": qty, "fill_price": 100.0},
                    "metadata": {**base["metadata"], "symbol": symbol, "ledger_fill_count": count,
                                 "market_price_as_of": as_of}}
        events = [
            ev("f1", "0050.TW", 10.0, "2026-12-09T23:30:00Z", 1, "2026-12-10T01:00:00Z"),
            ev("f2", SYM, 100.0, COMMIT, 2, OPEN_S),
        ]
        rep = PaperExecutionAlgorithm._replay_account_fills(
            identity, ["rb"], events, 1_000_000.0, corporate_actions=[_action()], as_of_session=EX)
        # the late first buy on S is booked in post-action units, as live does
        self.assertEqual(rep.Portfolio[SYM].Quantity, 150.0)
        self.assertEqual(rep.Portfolio["0050.TW"].Quantity, 10.0)
        self.assertEqual(rep._applied_corporate_action_ids, ["ca-2026-12-10"])


class QueuedSignalSellAcrossReverseSplit(unittest.TestCase):
    """SubmitTaiwanBrokerOrder (in-process broker) sizes a late S sell in S units."""

    def test_sell_all_priced_on_s_closes_the_position_and_gate_sees_a_close(self):
        from services.execution.lean_runtime.test_paper_runtime import (
            TestPaperSizingBoundRiskPolicySubmissionRecheck as Fx,
        )
        fx = Fx()
        try:
            events = []
            algo, _pool = fx._make_2317_algo(events, initial_cash=1_000_000.0)
            algo._commit_fill("2317.TW", next_quantity=100.0, next_cash=algo._cash - 100 * 200.0,
                              execution_price=200.0, price_as_of=EARLY_HELD, filled_at=EARLY_HELD)
            rs = {**RS, "symbol": "2317", "action_id": "ca-2317-rs"}
            algo.ApplyCorporateAction(rs, as_of_session=EX)
            self.assertEqual(algo.Portfolio["2317.TW"].Quantity, 50.0)
            fx._set_2317_signal_context(
                algo, price=210.0, market_price_as_of=OPEN_S, close_leg=True,
                expression_decision={"decision_id": fx.TJ_2317_DECISION_ID, "instrument_id": "eq:2317",
                                     "side": "sell", "units": 100, "reason_code": "close_leg"})
            gate = algo.EvaluateOrderRiskGate(
                symbol="2317.TW", side="sell", quantity=100.0, price=210.0, instrument_id="eq:2317",
                price_as_of=OPEN_S)
            self.assertNotIn("is_opening_or_increasing", {k for k, v in gate.items() if v is True})
            algo.SubmitTaiwanBrokerOrder(
                "2317.TW", signal_id="sig-late-sell", side="sell", quantity=100,
                quantity_type="SHARES", action="SELL")
            fills = [e for e in events if e.event_type == "paper_fill_simulated"]
            self.assertEqual(len(fills), 1, [e.event_type for e in events])
            self.assertEqual(fills[0].metadata["fill_quantity"], 100.0)
            self.assertFalse(fills[0].metadata.get("resized_at_submission"))
            self.assertEqual(algo.Portfolio["2317.TW"].Quantity, 0.0)
            self.assertEqual(algo._applied_corporate_action_ids, [])
        finally:
            fx.doCleanups()


class QueuedSignalPreOrderExposureAcrossAction(unittest.TestCase):
    """Pre-order exposure uses fill-session units: a split must not inflate it."""

    def _run(self, *, held, action, side, qty, policy=None):
        from services.execution.lean_runtime.test_paper_runtime import (
            TestPaperSizingBoundRiskPolicySubmissionRecheck as Fx,
        )
        fx = Fx()
        try:
            events = []
            kw = {"policy_dict": policy} if policy else {}
            algo, _pool = fx._make_2317_algo(events, initial_cash=1_000_000.0, **kw)
            algo._commit_fill("2317.TW", next_quantity=held, next_cash=algo._cash - held * 200.0,
                              execution_price=200.0, price_as_of=EARLY_HELD, filled_at=EARLY_HELD)
            algo.ApplyCorporateAction({**action, "symbol": "2317"}, as_of_session=EX)
            fx._set_2317_signal_context(
                algo, price=200.0, market_price_as_of=OPEN_S,
                expression_decision={"decision_id": fx.TJ_2317_DECISION_ID, "instrument_id": "eq:2317",
                                     "side": side, "units": qty, "reason_code": "entry"})
            algo.SubmitTaiwanBrokerOrder(
                "2317.TW", signal_id="sig-late", side=side, quantity=qty,
                quantity_type="SHARES", action=side.upper())
            fills = [e for e in events if e.event_type == "paper_fill_simulated"]
            return algo, fills, events
        finally:
            fx.doCleanups()

    def test_late_add_across_split_is_not_clamped_by_inflated_exposure(self):
        algo, fills, _ = self._run(held=600.0, action={**_action(), "action_id": "ca-2317-sp"},
                                   side="buy", qty=100)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].metadata["fill_quantity"], 100.0)
        self.assertEqual(algo.Portfolio["2317.TW"].Quantity, 1050.0)

    def test_overweight_partial_sell_across_reverse_split_is_not_rejected(self):
        algo, fills, events = self._run(
            held=1500.0, action={**RS, "action_id": "ca-2317-rs"}, side="sell", qty=200,
            policy={"max_single_name_weight": 0.20})
        self.assertEqual(len(fills), 1, [(e.event_type, e.metadata.get("reason")) for e in events])
        self.assertEqual(fills[0].metadata["fill_quantity"], 200.0)
        self.assertEqual(algo.Portfolio["2317.TW"].Quantity, 650.0)


class PublishedEventReplay(unittest.TestCase):
    def test_published_event_after_late_fill_replays_to_the_live_book(self):
        for held, delta in ((100.0, 100.0), (100.0, -100.0), (100.0, -40.0)):
            live = _book(held)
            events = []
            live._event_sink = events.append
            live.ApplyCorporateAction(_action(), as_of_session=EX)
            events.clear()
            _reconcile(live, delta)
            identity = {"tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool",
                        "persona_id": "p", "deployment_mode": "paper"}
            live._paper_account = None
            recorded = _lifecycle(events, identity, "rb")
            self.assertEqual(recorded[0]["metrics"]["fill_price"], 110.0)
            self.assertEqual(recorded[0]["metrics"]["fill_quantity"], delta)
            first = {**recorded[0], "event_id": "e0", "created_at": EARLY_HELD,
                     "metrics": {"fill_quantity": held, "fill_price": 100.0}}
            first["metadata"] = {**first["metadata"], "ledger_fill_count": 1, "paper_account": identity,
                                 "fee": 0.0, "tax": 0.0, "market_price_as_of": None}
            second = recorded[0]
            second["metadata"] = {**second["metadata"], "ledger_fill_count": 2, "paper_account": identity}
            rep = PaperExecutionAlgorithm._replay_account_fills(
                identity, ["rb"], [first, second], 1_000_000.0, corporate_actions=[_action()],
                as_of_session=EX)
            self.assertAlmostEqual(rep._cash, live._cash, places=4)
            self.assertEqual(rep.Portfolio[SYM].Quantity, live.Portfolio[SYM].Quantity)
            self.assertEqual(_state(rep)["avg"] if rep.Portfolio[SYM].Quantity else 0.0,
                             _state(live)["avg"] if live.Portfolio[SYM].Quantity else 0.0)
            self.assertEqual(rep._applied_corporate_action_ids, live._applied_corporate_action_ids)

    def test_replay_first_buy_on_s_committed_on_s_plus_1(self):
        identity = {"tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool",
                    "persona_id": "p", "deployment_mode": "paper"}
        ev = ReplayEqualsLive()._events(identity, "rb", 100.0)
        ev[0]["metrics"] = {"fill_quantity": 0.0 + 100.0, "fill_price": 100.0}
        # first fill of the account is the S fill itself
        only = [{**ev[1], "metadata": {**ev[1]["metadata"], "ledger_fill_count": 1}}]
        rep = PaperExecutionAlgorithm._replay_account_fills(
            identity, ["rb"], only, 1_000_000.0, corporate_actions=[_action()], as_of_session=EX)
        self.assertEqual(rep.Portfolio[SYM].Quantity, 150.0)
        self.assertEqual(rep._applied_corporate_action_ids, ["ca-2026-12-10"])


class OldLedgerAndHistory(unittest.TestCase):
    def test_ledger_written_before_the_change_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "ledger.json")
            a = _book(100.0, state_path=path)
            self.assertTrue(a._persist_state())
            raw = json.loads(Path(path).read_text())
            self.assertNotIn("applied_corporate_action_units", raw)
            raw["ledger_started_at"] = "2026-11-01T00:00:00Z"
            Path(path).write_text(json.dumps(raw))
            b = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=path)
            self.assertEqual(b.Portfolio[SYM].Quantity, 100.0)
            self.assertEqual(b._applied_corporate_action_units, [])

    def test_saved_position_without_verified_history_keeps_its_date(self):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest

        bindings = PaperAccountCarryTest.native_bindings()
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "ledger.json")
            a = _book(100.0, state_path=path)
            pos = next(iter(a._instrument_positions.values()))
            pos.update(opened_session="2026-12-10", last_fill_session="2026-12-10")
            self.assertTrue(a._persist_state())
            raw = json.loads(Path(path).read_text())
            raw["ledger_started_at"] = "2026-11-01T00:00:00Z"
            Path(path).write_text(json.dumps(raw))
            b = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=path)
            self.assertFalse(b.BindPerformanceAccount(
                bindings[-1], bindings, history={"complete": False, "reason": "history_incomplete"}))
            self.assertEqual(
                (lambda p: (p["opened_session"], p["last_fill_session"]))(
                    next(iter(b._instrument_positions.values()))),
                ("2026-12-10", "2026-12-10"))
            c = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=path)  # reload from disk
            reloaded = next(iter(c._instrument_positions.values()))
            self.assertEqual((reloaded["opened_session"], reloaded["last_fill_session"]),
                             ("2026-12-10", "2026-12-10"))


class ProducerAndBookUnits(unittest.TestCase):
    """AC7: the producer converts ex-dates <= target session, the book those after it."""

    def test_decision_needing_both_counts_each_action_once(self):
        from services.execution.lean_runtime.paper_signal_producer import PaperSignalProducer

        a_ex = S  # target session: converted by the producer (decision_day < ex <= target)
        act_a = {**_action(a_ex), "action_id": "ca-A", "quantity_factor": 2.0,
                 "quantity_factor_numerator": 2, "quantity_factor_denominator": 1,
                 "price_factor": 0.5, "reference_price": 50.0}
        ev = PaperSignalProducer._evaluate_parked_corporate_action(
            {"symbol": SYM, "plan": {"decision_day": "2026-12-08", "target_day": S},
             "decision_out": {"quantity": 100, "metadata": {"kind": "cash_share"}}},
            {"actions": [act_a, _action(EX)]},  # B (ex S+1) is after the target: not converted
        )
        self.assertEqual(ev["outcome"], "convert")
        self.assertEqual(ev["converted_quantity"], 200)
        self.assertEqual([a["action_id"] for a in ev["actions"]], ["ca-A"])

        # 100 already held; B applied before the late S fill. Right: (100 + 100 x 2) x 1.5.
        early = _book(100.0)
        _fill(early, float(ev["converted_quantity"]))
        early.ApplyCorporateAction(_action(EX), as_of_session=EX)
        book = _book(100.0)
        book.ApplyCorporateAction(_action(EX), as_of_session=EX)
        _fill(book, float(ev["converted_quantity"]))
        self.assertEqual(book.Portfolio[SYM].Quantity, 450.0)
        self.assertEqual(_state(book), _state(early))


if __name__ == "__main__":
    unittest.main()
