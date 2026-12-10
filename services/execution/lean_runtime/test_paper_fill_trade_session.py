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


if __name__ == "__main__":
    unittest.main()
