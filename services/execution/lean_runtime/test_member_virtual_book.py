import tempfile
import unittest
from pathlib import Path

from services.execution.lean_runtime.member_virtual_book import FILL_CONVENTION, MemberVirtualBooks


class MemberVirtualBookTests(unittest.TestCase):
    def test_next_open_fills_trial_returns_and_restart(self):
        # A view decided from the close of one mark is filled at the NEXT mark's open.
        opens = {1: 100, 3: 104, 5: 115, 7: 118}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "virtual.json"
            books = MemberVirtualBooks(path)
            def observe(day, price, direction="LONG"):
                return books.observe(binding_id="binding", envelope_checksum="sha256:envelope",
                    symbol="2330.TWSE", event_time=f"2024-10-{day:02}T05:30:00Z",
                    price=price, open_price=opens.get(day), source_ref="recorded-twse",
                    bar_frequency="1d", members={
                        "trial": {"artifact_id": "a", "version": "1.0.0", "checksum": "sha256:member",
                                  "virtual_only": True, "view": {"direction": direction, "strength": 1}},
                    })
            observe(1, 100)
            observe(3, 110, "SHORT")
            [summary] = observe(5, 121, "FLAT")
            first = 110 / 104 - 1          # LONG decided at mark 1, filled at the open of mark 3
            second = (115 / 110 - 1) - (121 / 115 - 1)  # carried LONG to the open, then SHORT filled there
            self.assertEqual(len(summary["return_series"]), 2)
            self.assertAlmostEqual(summary["return_series"][0], first)
            self.assertAlmostEqual(summary["return_series"][1], second)
            self.assertAlmostEqual(summary["total_return"], (1 + first) * (1 + second) - 1)
            self.assertEqual(summary["fill_convention"], FILL_CONVENTION)
            self.assertEqual([(f["decision_time"][:10], f["fill_time"][:10], f["price"]) for f in summary["fills"]],
                             [("2024-10-01", "2024-10-03", 104.0), ("2024-10-03", "2024-10-05", 115.0)])
            self.assertEqual(summary["fill_gaps"], [])
            books = MemberVirtualBooks(path)
            self.assertEqual(books.snapshot(), [summary])
            self.assertEqual(observe(5, 121, "FLAT"), [summary])
            self.assertEqual(observe(1, 100), [summary])
            with self.assertRaisesRegex(ValueError, "conflicting"):
                observe(5, 122)
            with self.assertRaisesRegex(ValueError, "out-of-order"):
                observe(2, 100)
            with self.assertRaises(ValueError):
                observe(7, float("nan"))
            [summary] = observe(7, 90)
            # FLAT decided at mark 5 is filled at the open of mark 7 against the carried SHORT.
            self.assertAlmostEqual(summary["return_series"][-1], -(118 / 121 - 1))
            self.assertFalse(summary["is_real_order"])

    def test_session_without_open_gives_no_fill_and_never_falls_back_to_the_close(self):
        books = MemberVirtualBooks()
        member = {"artifact_id": "a", "version": "1.0.0", "checksum": "sha256:member",
                  "virtual_only": True, "view": {"direction": "LONG", "strength": 1}}
        for day, price, open_price in ((1, 100, 100), (2, 110, None), (3, 121, 112)):
            [summary] = books.observe(binding_id="b", envelope_checksum="e", symbol="2330.TW",
                event_time=f"2024-10-{day:02}T05:30:00Z", price=price, open_price=open_price,
                source_ref="r", members={"m": member}, bar_frequency="1d")
        # mark 2 has no open: the LONG decided at mark 1 is not filled there (no close fill),
        # the exposure stays flat for that interval and the gap is recorded with its reason.
        self.assertAlmostEqual(summary["return_series"][0], 0.0)
        self.assertEqual([(g["fill_time"][:10], g["reason"]) for g in summary["fill_gaps"]],
                         [("2024-10-02", "no_open_price")])
        # the LONG decided at mark 2 fills at the open of mark 3
        self.assertAlmostEqual(summary["return_series"][1], 121 / 112 - 1)

    def test_member_aggregate_waits_for_observed_intervals_on_every_underlying(self):
        books = MemberVirtualBooks()
        member = {"artifact_id": "a", "version": "1.0.0", "checksum": "sha256:member",
                  "virtual_only": True, "underlying_count": 2,
                  "view": {"direction": "LONG", "strength": 1}}
        def mark(symbol, day, price):
            return books.observe(binding_id="binding", envelope_checksum="sha256:envelope",
                symbol=symbol, event_time=f"2024-10-{day:02}T05:30:00Z", price=price,
                source_ref="recorded", members={"member": member}, bar_frequency="1d")[0]
        mark("2330.TW", 1, 100)
        summary = mark("2330.TW", 2, 110)
        self.assertFalse(summary["marks_complete"])
        self.assertEqual(summary["return_series"], [])
        mark("2317.TW", 1, 200)
        summary = mark("2317.TW", 2, 180)
        self.assertTrue(summary["marks_complete"])
        self.assertAlmostEqual(summary["return_series"][0], 0)

    def test_net_of_costs_block_charges_taiwan_fill_costs_and_keeps_gross_headline(self):
        books = MemberVirtualBooks()
        member = {"m": {"artifact_id": "m", "version": "1", "checksum": "sha256:m", "virtual_only": False,
                        "view": {"direction": "LONG", "strength": 1}}}
        flat = {"m": {**member["m"], "view": {"direction": "FLAT", "strength": 1}}}
        opens = (100, 108, 110, 121)
        for day, (price, members) in enumerate(((100, member), (110, member), (121, flat), (121, flat)), 1):
            summary = books.observe(
                binding_id="b", envelope_checksum="e", symbol="2330.TW",
                event_time=f"2024-10-0{day}T05:30:00Z", price=price, open_price=opens[day - 1],
                source_ref="r", members=members, bar_frequency="1d")
        [row] = summary if isinstance(summary, list) else books.snapshot()
        self.assertEqual(row["basis"], "underlying_gross_virtual")
        self.assertAlmostEqual(row["return_series"][0], 110 / 108 - 1)
        net = row["net_of_costs"]
        self.assertEqual((net["basis"], net["periods_per_year"]), ("underlying_exposure_fraction_net_taiwan_costs_equal_notional", 252))
        # the entry is filled at the open of mark 2 and pays commission
        self.assertAlmostEqual(net["return_series"][0], 110 / 108 - 1 - 0.001425)
        self.assertAlmostEqual(net["return_series"][1], 121 / 110 - 1)
        # the FLAT decided at mark 3 is filled at the open of mark 4: commission plus 0.3% equity tax
        self.assertAlmostEqual(net["return_series"][2], -(0.001425 + 0.003))

    def test_exit_is_charged_when_filled_at_the_next_open_not_before(self):
        books = MemberVirtualBooks()
        base = {"artifact_id": "m", "version": "1", "checksum": "sha256:m", "virtual_only": False}
        def mark(day, direction):
            books.observe(binding_id="b", envelope_checksum="e", symbol="2330.TW",
                          event_time=f"2024-10-0{day}T05:30:00Z", price=100, open_price=100, source_ref="r",
                          members={"m": {**base, "view": {"direction": direction, "strength": 1}}},
                          bar_frequency="1d")
        for day, direction in ((1, "LONG"), (2, "FLAT")):
            mark(day, direction)
        [row] = books.snapshot()
        # the FLAT decision has no next session yet: only the entry commission is charged
        self.assertAlmostEqual(row["net_of_costs"]["total_return"], -0.001425, places=6)
        mark(3, "FLAT")
        [row] = books.snapshot()
        expected = (1 - 0.001425) * (1 - (0.001425 + 0.003)) - 1
        self.assertAlmostEqual(row["net_of_costs"]["total_return"], expected, places=6)


class UnalignedHistoryTests(unittest.TestCase):
    def test_incomplete_or_unaligned_underlying_histories_are_never_compared(self):
        """Reviewer counterexample: 2330 through Oct03, 2317 through Oct02 is not 'compared'."""
        approved = {"status": "approved", "baseline_key": "k", "oos_sharpe": 0.5, "oos_max_drawdown": 0.1,
                    "return_basis": "gate_share_sized_per_instrument_mean_sharpe_taiwan_fill_costs",
                    "periods_per_year": 365, "order_quantity": 10}
        member = {"artifact_id": "a", "version": "1.0.0", "checksum": "sha256:member",
                  "virtual_only": False, "underlying_count": 2,
                  "view": {"direction": "LONG", "strength": 1}}

        def snapshot(marks):
            books = MemberVirtualBooks()
            for symbol, day, price in marks:
                books.observe(binding_id="b", envelope_checksum="sha256:e", symbol=symbol,
                              event_time=f"2024-10-{day:02}T05:30:00Z", price=price, source_ref="r",
                              members={"m": member}, bar_frequency="1d")
            return books.snapshot(baseline_resolver=lambda *_: approved)[0]
        short = snapshot([("2330.TW", 1, 100), ("2330.TW", 2, 101), ("2330.TW", 3, 99),
                          ("2317.TW", 1, 50), ("2317.TW", 2, 52)])
        self.assertFalse(short["marks_complete"])
        self.assertEqual(short["baseline_comparison"]["status"], "member_metric_missing")
        self.assertEqual(short["gate_basis"]["unavailable_reason"], "histories_not_aligned_to_common_window")
        one_side = snapshot([("2330.TW", 1, 100), ("2330.TW", 2, 101), ("2330.TW", 3, 99)])
        self.assertEqual(one_side["gate_basis"]["unavailable_reason"], "underlying_marks_missing")
        self.assertEqual(one_side["baseline_comparison"]["status"], "member_metric_missing")


class GateBasisTests(unittest.TestCase):
    def _book(self, directions, prices, symbol="2330.TW", opens=None):
        return {"symbol": symbol, "observations": [
            {"price": p, "open": o, "direction": d}
            for d, p, o in zip(directions, prices, opens or prices)]}

    def test_share_sized_cash_portfolio_hand_computed(self):
        from services.execution.lean_runtime.member_virtual_book import gate_basis_metrics
        # Buy 10 shares decided at row 0, filled at the open of row 1 (102); the SELL decided at
        # row 2 is filled at the open of row 3 (109) with commission + 0.3% tax.
        metrics, reason = gate_basis_metrics(
            [self._book((1, 0, -1, 0), (100, 105, 110, 108), opens=(100, 102, 107, 109))], 10)
        self.assertIsNone(reason)
        cash = 100000 - 1020 * 1.001425
        equities = [100000.0, cash + 1050, cash + 1100, cash + 1090 * (1 - 0.001425 - 0.003)]
        r = [equities[i] / equities[i - 1] - 1 if i else equities[0] / 100000 - 1 for i in range(4)]
        import math, statistics
        self.assertAlmostEqual(metrics["sharpe_ratio"],
                               statistics.mean(r) / statistics.stdev(r) * math.sqrt(365), places=9)
        self.assertEqual(metrics["basis"],
                         "gate_share_sized_per_instrument_mean_sharpe_taiwan_fill_costs")
        self.assertEqual(metrics["periods_per_year"], 365)
        self.assertEqual(metrics["fill_convention"], FILL_CONVENTION)

    def test_row_without_open_places_no_order(self):
        from services.execution.lean_runtime.member_virtual_book import gate_basis_metrics
        full, _ = gate_basis_metrics([self._book((1, 0, 0, 0), (100, 105, 110, 108),
                                                 opens=(100, 102, 107, 109))], 10)
        self.assertIsNotNone(full)
        # no open at row 1: the BUY is not filled at the close, so the book never trades and
        # its equity is constant (never a fabricated close fill)
        gap, reason = gate_basis_metrics([self._book((1, 0, 0, 0), (100, 105, 110, 108),
                                                     opens=(100, None, 107, 109))], 10)
        self.assertIsNone(gap)
        self.assertEqual(reason, "insufficient_or_constant_returns")

    def test_numerical_parity_with_genuine_vectorbt_gate_path(self):
        try:
            import pandas as pd
            import vectorbt as vbt
        except ImportError:
            self.skipTest("vectorbt not installed")
        from services.execution.lean_runtime.member_virtual_book import gate_basis_metrics
        cases = [((1, 0, -1, 0), (100, 105, 110, 108), (100, 102, 107, 109)),
                 ((1, 0, 0, -1, 1, -1), (100, 96, 103, 99, 101, 95), (100, 99, 97, 104, 98, 102)),
                 ((1, -1, 1, 0, -1), (50, 52, 49, 51, 47), (50, 51, 53, 48, 52))]
        for directions, prices, opens in cases:
            for symbol, tax in (("2330.TW", 0.003), ("0050.TW", 0.001)):
                with self.subTest(directions=directions, symbol=symbol):
                    # the gate path: orders shifted one bar, filled at that bar's open
                    shifted = (0,) + directions[:-1]
                    sizes = pd.Series([10.0 * d for d in shifted])
                    fees = pd.Series([0.001425 + (tax if d < 0 else 0.0) for d in shifted])
                    pf = vbt.Portfolio.from_orders(
                        pd.Series([float(p) for p in prices]), size=sizes, size_type="amount",
                        price=pd.Series([float(o) for o in opens]),
                        direction="both", init_cash=100000.0, fees=fees, freq="1D")
                    metrics, reason = gate_basis_metrics(
                        [self._book(directions, prices, symbol, opens=opens)], 10)
                    self.assertIsNone(reason)
                    self.assertAlmostEqual(metrics["sharpe_ratio"], float(pf.sharpe_ratio()), places=6)
                    self.assertAlmostEqual(metrics["max_drawdown"], abs(float(pf.max_drawdown())), places=9)

    def test_unavailable_when_unsized_or_direction_not_recorded_or_constant(self):
        from services.execution.lean_runtime.member_virtual_book import gate_basis_metrics
        good = self._book((1, 0, -1), (100, 105, 110))
        self.assertEqual(gate_basis_metrics([good], None)[1], "order_quantity_unavailable")
        legacy = {"symbol": "2330.TW", "observations": [{"price": 100, "exposure": 1}] * 3}
        self.assertEqual(gate_basis_metrics([legacy], 10)[1], "direction_not_recorded")
        flat = self._book((0, 0, 0), (100, 105, 110))
        self.assertEqual(gate_basis_metrics([flat], 10)[1], "insufficient_or_constant_returns")


def test_exact_member_history_survives_envelope_replacement(tmp_path):
    from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks
    path = tmp_path / 'persona-books.json'
    member = {'artifact_id': 'a', 'version': '1.0.0', 'checksum': 'sha256:member',
              'virtual_only': False, 'view': {'direction': 'LONG', 'strength': 1}}
    first = MemberVirtualBooks(path)
    for day, price in ((1, 100), (2, 101)):
        first.observe(binding_id='old', envelope_checksum='env1', symbol='2330.TW',
            event_time=f'2024-10-{day:02}T05:30:00Z', price=price, source_ref='recorded-unit',
            bar_frequency='1d', members={'member': member})
    second = MemberVirtualBooks(path)
    snapshot = second.observe(binding_id='new', envelope_checksum='env2', symbol='2330.TW',
        event_time='2024-10-03T05:30:00Z', price=102, source_ref='recorded-unit',
        bar_frequency='1d', members={'member': member})
    current = next(b for b in snapshot if b['binding_id'] == 'new')
    assert current['dates'] == ['2024-10-02', '2024-10-03']
    assert len(current['net_of_costs']['returns']) == 2
    # A stale instance reloads the durable store before adding a new envelope.
    newer = first.observe(binding_id='newer', envelope_checksum='env3', symbol='2330.TW',
        event_time='2024-10-04T05:30:00Z', price=103, source_ref='recorded-unit',
        bar_frequency='1d', members={'member': member})
    assert len(next(b for b in newer if b['binding_id'] == 'newer')['dates']) == 3
    changed = {**member, 'checksum': 'sha256:different'}
    last = second.observe(binding_id='other', envelope_checksum='env4', symbol='2330.TW',
        event_time='2024-10-05T05:30:00Z', price=104, source_ref='recorded-unit',
        bar_frequency='1d', members={'member': changed})
    assert next(b for b in last if b['binding_id'] == 'other')['dates'] == []


def test_baseline_lookup_uses_the_pool_member_registry_ref():
    from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks
    books = MemberVirtualBooks()
    books.observe(binding_id='binding', envelope_checksum='envelope', symbol='2330.TW',
        event_time='2024-10-01T05:30:00Z', price=100, source_ref='unit-book-source', bar_frequency='1d',
        members={'registry-alias': {'artifact_id': 'embedded-a', 'version': '1.0.0', 'checksum': 'sha256:a',
            'virtual_only': False, 'view': {'direction': 'LONG', 'strength': 1}}})
    looked_up = []
    books.snapshot(baseline_resolver=lambda ref, *_: looked_up.append(ref))
    assert looked_up == ['registry-alias']


def test_idle_pool_observations_are_known_zero_and_invalid_inputs_fail_closed():
    import importlib
    import pytest
    from services.execution.lean_runtime.member_virtual_book import idle_pool_observations
    policy = importlib.import_module("services.control-plane.persona.pool_policy")
    p = policy.load_policy()
    days = [f"2026-10-{d:02d}" for d in range(1, p.health_window_days + 1)]
    rows = idle_pool_observations(days, source_ref="unit:risk", gross_limit=100, drawdown_limit=.1)
    health = policy.pool_health([], {}, rows, p)
    assert health["gross_utilisation"]["value"] == 0 and health["drawdown_utilisation"]["value"] == 0
    assert health["idle_day_share"]["value"] == 1 and health["effective_bets"]["reason"] == "no_live_members"
    assert "low_risk_budget_utilisation" in health["demand_reasons"]
    for bad in ({"source_ref": ""}, {"gross_limit": 0}, {"drawdown_limit": -1}):
        with pytest.raises(ValueError):
            idle_pool_observations(days, **{"source_ref": "x", "gross_limit": 1, "drawdown_limit": 1, **bad})


class SinceInceptionTests(unittest.TestCase):
    def _mark(self, books, day, joined_at, member_id="m"):
        return books.observe(binding_id="b", envelope_checksum="e", symbol="2330.TW",
            event_time=f"2024-10-{day:02}T05:30:00+00:00", price=100 + day, open_price=100 + day,
            source_ref="r", bar_frequency="1d", members={member_id: {
                "artifact_id": "a", "version": "1", "checksum": "c", "virtual_only": False,
                "view": {"direction": "LONG", "strength": 1},
                **({"joined_at": joined_at} if joined_at else {})}})[0]

    def test_true_only_when_history_starts_at_admission(self):
        self.assertTrue(self._mark(MemberVirtualBooks(), 2, "2024-10-01T00:00:00+00:00")["since_inception"])
        self.assertFalse(self._mark(MemberVirtualBooks(), 2, None)["since_inception"])
        self.assertFalse(self._mark(MemberVirtualBooks(), 20, "2024-10-01T00:00:00+00:00")["since_inception"])
        self.assertFalse(self._mark(MemberVirtualBooks(), 2, "2024-10-09T00:00:00+00:00")["since_inception"])

    def test_survives_restart_and_a_later_envelope_carries_the_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v.json"
            self._mark(MemberVirtualBooks(path), 2, "2024-10-01T00:00:00+00:00")
            self.assertTrue(MemberVirtualBooks(path).snapshot()[0]["since_inception"])

    def test_book_without_admission_records_the_first_carried_joined_at_once(self):
        # Hosted 2026-11-26: books created 2026-11-19 by views without joined_at hold admitted_at null.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v.json"
            self._mark(MemberVirtualBooks(path), 2, None)
            self.assertIsNone(next(iter(MemberVirtualBooks(path).books.values()))["admitted_at"])
            book = self._mark(MemberVirtualBooks(path), 3, "2024-10-01T00:00:00+00:00")
            self.assertEqual(book["admitted_at"], "2024-10-01T00:00:00+00:00")
            self.assertTrue(book["since_inception"])  # first mark 10-02 is within the grace of 10-01
            # A different later value never rewrites the recorded admission; a missing one never clears it.
            book = self._mark(MemberVirtualBooks(path), 4, "2024-09-01T00:00:00+00:00")
            self.assertEqual(book["admitted_at"], "2024-10-01T00:00:00+00:00")
            book = self._mark(MemberVirtualBooks(path), 7, None)
            self.assertEqual(book["admitted_at"], "2024-10-01T00:00:00+00:00")
            self.assertEqual(len(book["dates"]), 3)  # one observation per session, no extra rows

    def test_recorded_admission_too_far_before_the_first_mark_stays_not_since_inception(self):
        books = MemberVirtualBooks()
        self._mark(books, 20, None)
        book = self._mark(books, 21, "2024-10-01T00:00:00+00:00")
        self.assertEqual(book["admitted_at"], "2024-10-01T00:00:00+00:00")
        self.assertFalse(book["since_inception"])


# ---- admission fill and book continuity (MEMBER-BOOK-ADMISSION-GAP-FILL-20261126) ----------------
# Hosted shape read 2026-11-26: member admitted 2026-11-08T18:10:02Z, book created 2026-11-19 with
# admitted_at null and four marks.  Governed daily bars in the shape governed_market_dataset serves
# (dataset_id = snapshot id); the registry artifact is the canonical Taiwan momentum artifact.
import importlib as _importlib
import json as _json
import math as _math
from datetime import date as _date, datetime as _datetime, timedelta as _timedelta, timezone as _timezone

import pytest as _pytest

_ADMITTED = "2026-11-08T18:10:02Z"
_LIVE_DAYS = ["2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24"]
_SNAPSHOT_ID = "gmd-2026-11-24-0123456789ab"
_TENANT = "tenant-a"


def _weekdays(start, end):
    day, out = _date.fromisoformat(start), []
    while day <= _date.fromisoformat(end):
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += _timedelta(days=1)
    return out


def _governed_dataset(*, drop=(), **_):
    records = []
    for symbol, base in (("2330.TW", 100.0), ("2317.TW", 50.0)):
        for i, day in enumerate(_weekdays("2026-07-01", "2026-11-24")):
            if day in drop and symbol == "2330.TW":
                continue
            close = base + 6 * _math.sin(i / 2.5) + 0.05 * i
            records.append({"instrument": symbol, "date": day, "open": round(close * 0.998, 4),
                            "high": round(close * 1.01, 4), "low": round(close * 0.99, 4),
                            "close": round(close, 4), "volume": 1_000_000.0})
    return {"dataset_id": _SNAPSHOT_ID, "strategy_id": "pool-admission", "data_frequency": "daily",
            "source_dataset_refs": [f"daily_bars:{_SNAPSHOT_ID}"], "records": records}


def _member_artifact():
    from services.registry.strategy_artifact import strategy_artifact_checksum
    from services.research.vectorbt.adapter.vectorbt_adapter import build_canonical_tw_strategy_artifact
    artifact = build_canonical_tw_strategy_artifact(strategy_id="strat-member-fill", symbols=("2330.TW",),
                                                    lookback_bars=3, momentum_threshold=0.0)
    return artifact, strategy_artifact_checksum(artifact)


def _member(checksum, artifact_id, *, joined_at=None, direction="LONG"):
    return {"artifact_id": artifact_id, "version": "1.0.0", "checksum": checksum, "risk_weight": 1.0,
            "virtual_only": False, "underlying_count": 1,
            "view": {"direction": direction, "strength": 1},
            **({"joined_at": joined_at} if joined_at else {})}


def _fill_source(reads=None, **dataset_kwargs):
    from services.execution.lean_runtime.member_virtual_book import governed_admission_replay_source
    artifact, checksum = _member_artifact()
    entry = {"registry_id": artifact["artifact_id"], "checksum": checksum,
             "metadata": {"strategy_artifact": artifact}}

    def reader(ref, tenant):
        if reads is not None:
            reads.append((ref, tenant))
        return entry

    return governed_admission_replay_source(
        entry_reader=reader, tenant_id=_TENANT,
        dataset_resolver=lambda **kw: _governed_dataset(**dataset_kwargs, **kw)), artifact, checksum


def _live_marks(books, artifact_id, checksum, days=_LIVE_DAYS, *, joined_at=None, binding="rb-1", env="env-1"):
    dataset = {(r["instrument"], r["date"]): r for r in _governed_dataset()["records"]}
    snapshot = None
    for day in days:
        row = dataset.get(("2330.TW", day)) or {"close": 110.0, "open": 109.0}
        snapshot = books.observe(
            binding_id=binding, envelope_checksum=env, symbol="2330.TW",
            event_time=f"{day}T05:30:00+00:00", price=row["close"], open_price=row["open"],
            source_ref="recorded:" + day, bar_frequency="1d",
            members={artifact_id: _member(checksum, artifact_id, joined_at=joined_at)})
    return snapshot


def _reweight_accepts(book, checksum):
    policy = _importlib.import_module("services.control-plane.persona.pool_policy")
    live = [{"artifact_ref": book["member_id"], "checksum": checksum, "stage": "active", "risk_weight": 1.0}]
    return policy.reweight(live, {book["member_id"]: {**book, **book["net_of_costs"]}},
                           policy.load_policy(), "2026-11-26")[1][book["member_id"]]


def test_hosted_book_is_filled_from_admission_with_the_governed_replay_and_reweight_accepts_it(tmp_path):
    source, artifact, checksum = _fill_source()
    aid = artifact["artifact_id"]
    path = tmp_path / "persona-books.json"
    # The four live marks as hosted wrote them: views without joined_at, admitted_at null.
    [before] = _live_marks(MemberVirtualBooks(path), aid, checksum)
    assert before["admitted_at"] is None and before["since_inception"] is False
    live_rows = _json.loads(_json.dumps(next(iter(MemberVirtualBooks(path).books.values()))["observations"]))
    # The next mark arrives with the admission carried by the published envelope (joined_at).
    books = MemberVirtualBooks(path, history_source=source)
    [book] = _live_marks(books, aid, checksum, ["2026-11-25"], joined_at=_ADMITTED)
    stored = next(iter(MemberVirtualBooks(path).books.values()))
    rows = stored["observations"]
    sessions = _weekdays("2026-11-09", "2026-11-18")
    assert len(sessions) == 8
    assert [r["event_time"][:10] for r in rows] == sessions + _LIVE_DAYS + ["2026-11-25"]
    filled = rows[:8]
    assert {r["source_ref"] for r in filled} == {f"governed-replay:{_SNAPSHOT_ID}:pool_admission._replay"}
    assert all(r["open"] and r["price"] > 0 and r["direction"] in (-1, 0, 1) for r in filled)
    assert rows[8:12] == live_rows  # live observations are never changed
    assert book["admitted_at"] == _ADMITTED and book["since_inception"] is True
    assert book["since_inception_reason"] is None
    assert stored["admission_fill"]["gaps"] == [] and stored["admission_fill"]["filled"] == sessions
    assert f"governed-replay:{_SNAPSHOT_ID}:pool_admission._replay" in book["source_ref"]
    assert len(book["dates"]) == len(rows) - 1
    stats = _reweight_accepts(book, checksum)
    assert stats["days"] == len(rows) - 1


def test_fill_replays_the_existing_pool_admission_views_and_next_open_fills(tmp_path):
    from services.research.pool_admission import _replay
    from services.research.vectorbt.adapter.vectorbt_adapter import GovernedVectorbtInputAdapter
    source, artifact, checksum = _fill_source()
    sessions = _weekdays("2026-11-09", "2026-11-18")
    result = source(artifact["artifact_id"], _member(checksum, artifact["artifact_id"]), "2330.TW", sessions)
    prepared = GovernedVectorbtInputAdapter().prepare(_governed_dataset())
    rows_out = []
    _replay(prepared, artifact, sessions, rows_out=rows_out)
    expected = {r["date"]: r for r in rows_out if r["symbol"] == "2330.TW"}
    assert set(result["rows"]) == set(sessions) == set(expected)
    for day in sessions:
        assert result["rows"][day]["exposure"] == expected[day]["exposure"]
        assert result["rows"][day]["close"] == expected[day]["close"]
    # Marks of the filled book use the shared convention: the decision of mark D fills at the open of D+1.
    books = MemberVirtualBooks(tmp_path / "b.json", history_source=source)
    [book] = _live_marks(books, artifact["artifact_id"], checksum, joined_at=_ADMITTED)
    assert book["fill_convention"] == FILL_CONVENTION and book["since_inception"] is True


def test_fill_runs_once_and_is_idempotent_across_restarts_and_envelope_replacements(tmp_path):
    reads = []
    source, artifact, checksum = _fill_source(reads)
    aid, path = artifact["artifact_id"], tmp_path / "persona-books.json"
    _live_marks(MemberVirtualBooks(path, history_source=source), aid, checksum, joined_at=_ADMITTED)
    first = _json.loads(path.read_text())
    assert len(reads) == 1
    # Restart, then a replacement of the envelope/binding: the carried book keeps the fill.
    restarted = MemberVirtualBooks(path, history_source=source)
    _live_marks(restarted, aid, checksum, ["2026-11-25"], joined_at=_ADMITTED, binding="rb-2", env="env-2")
    replaced = MemberVirtualBooks(path, history_source=source)
    [book] = _live_marks(replaced, aid, checksum, ["2026-11-26"], joined_at=_ADMITTED, binding="rb-3", env="env-3")
    assert len(reads) == 1  # no second registry read or dataset build: nothing refilled
    books = [b for b in _json.loads(path.read_text())["books"].values() if b["binding_id"] == "rb-3"]
    assert len(books) == 1 and len(books[0]["observations"]) == len(next(iter(first["books"].values()))["observations"]) + 2
    assert books[0]["admission_fill"] == next(iter(first["books"].values()))["admission_fill"]
    assert book["since_inception"] is True


def test_session_neither_source_produces_stays_a_gap_and_the_book_not_since_inception(tmp_path):
    source, artifact, checksum = _fill_source(drop=("2026-11-12",))
    aid, path = artifact["artifact_id"], tmp_path / "b.json"
    [book] = _live_marks(MemberVirtualBooks(path, history_source=source), aid, checksum, joined_at=_ADMITTED)
    stored = next(iter(MemberVirtualBooks(path).books.values()))
    assert stored["admission_fill"]["gaps"] == [{"date": "2026-11-12", "reason": "session_not_in_governed_dataset"}]
    assert "2026-11-12" not in {r["event_time"][:10] for r in stored["observations"]}  # nothing invented
    assert len(stored["admission_fill"]["filled"]) == 7
    assert book["since_inception"] is False
    assert book["since_inception_reason"] == "admission_gap_unfilled:session_not_in_governed_dataset"
    with _pytest.raises(ValueError, match="virtual_book_high_water_history_missing"):
        _reweight_accepts(book, checksum)


def test_unavailable_or_unconfigured_source_leaves_named_gaps_and_never_breaks_the_mark(tmp_path):
    aid = _member_artifact()[0]["artifact_id"]
    checksum = _member_artifact()[1]

    def unavailable(*_):
        raise RuntimeError("daily_bars_reader_unavailable: ImportError: no pyarrow")

    for name, kwargs, reason in (
            ("down", {"history_source": unavailable}, "admission_replay_unavailable:daily_bars_reader_unavailable"),
            ("none", {}, "admission_replay_source_unconfigured")):
        path = tmp_path / f"{name}.json"
        [book] = _live_marks(MemberVirtualBooks(path, **kwargs), aid, checksum, joined_at=_ADMITTED)
        stored = next(iter(MemberVirtualBooks(path).books.values()))
        assert [r["event_time"][:10] for r in stored["observations"]] == _LIVE_DAYS  # live rows only
        assert {g["reason"] for g in stored["admission_fill"]["gaps"]} == {reason}
        assert len(stored["admission_fill"]["gaps"]) == 8
        assert book["since_inception"] is False and book["since_inception_reason"].startswith("admission_gap_unfilled")


def test_gap_from_an_unavailable_source_is_filled_once_the_source_returns_in_a_later_process(tmp_path):
    source, artifact, checksum = _fill_source()
    aid, path = artifact["artifact_id"], tmp_path / "b.json"
    _live_marks(MemberVirtualBooks(path), aid, checksum, joined_at=_ADMITTED)  # no source: 8 gaps recorded
    assert len(next(iter(MemberVirtualBooks(path).books.values()))["admission_fill"]["gaps"]) == 8
    live = _json.loads(path.read_text())["books"]
    [book] = _live_marks(MemberVirtualBooks(path, history_source=source), aid, checksum, ["2026-11-25"],
                         joined_at=_ADMITTED)
    stored = next(iter(MemberVirtualBooks(path).books.values()))
    assert stored["admission_fill"]["gaps"] == [] and len(stored["admission_fill"]["filled"]) == 8
    assert stored["observations"][8:12] == next(iter(live.values()))["observations"][:4]
    assert book["since_inception"] is True


def test_book_inside_the_admission_grace_is_not_filled(tmp_path):
    reads = []
    source, artifact, checksum = _fill_source(reads)
    [book] = _live_marks(MemberVirtualBooks(tmp_path / "b.json", history_source=source),
                         artifact["artifact_id"], checksum, ["2026-11-09", "2026-11-10"],
                         joined_at=_ADMITTED)
    assert reads == [] and book["since_inception"] is True
    assert "admission_fill" not in next(iter(MemberVirtualBooks(tmp_path / "b.json").books.values()))


def test_runtime_book_survives_a_binding_replacement_with_the_reconcilers_state_path(tmp_path, monkeypatch):
    """PANTHEON_PERFORMANCE_STATE_PATH per binding (paper_fleet_reconciler line 1441) used to put the books
    at <binding state>.lifecycle-outbox.json.member-books.json: a published envelope started an empty book."""
    from services.execution.lean_runtime.test_paper_runtime import (
        InMemoryPendingSignalStore, PaperRuntimeService, PaperRuntimeServiceTest,
        _FakeRuntimeManagerClient, _FakeTelemetryEmitter,
    )
    from services.paper_fleet_reconciler.paper_fleet_reconciler import _binding_state_filename
    source, artifact, checksum = _fill_source()
    aid = artifact["artifact_id"]
    monkeypatch.setenv("PANTHEON_TENANT_ID", _TENANT)
    monkeypatch.delenv("PANTHEON_LIFECYCLE_OUTBOX_PATH", raising=False)

    def service(binding_id):
        monkeypatch.setenv("PANTHEON_PERFORMANCE_STATE_PATH", str(tmp_path / _binding_state_filename(binding_id)))
        built = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]), identity=PaperRuntimeServiceTest._identity(None),
            runtime_manager_client=_FakeRuntimeManagerClient([]), telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600)
        built._member_virtual_books.history_source = source
        return built

    # Books written by the earlier runtime version sit in the binding file, admitted_at null.
    legacy = MemberVirtualBooks(tmp_path / (_binding_state_filename("rb-old") + ".lifecycle-outbox.json.member-books.json"))
    _live_marks(legacy, aid, checksum, binding="rb-old", env="env-old")
    legacy_before = (tmp_path / (_binding_state_filename("rb-old") + ".lifecycle-outbox.json.member-books.json")).read_bytes()
    old = service("rb-old")
    _live_marks(old._member_virtual_books, aid, checksum, ["2026-11-25"], joined_at=_ADMITTED,
                binding="rb-old", env="env-old")
    new = service("rb-new")  # the publication moved the persona to a new RuntimeBinding and state file
    assert new._member_virtual_books.path == old._member_virtual_books.path  # one book file per persona
    assert new._member_virtual_books.path.parent.name == "member-books"
    [book] = _live_marks(new._member_virtual_books, aid, checksum, ["2026-11-26"], joined_at=_ADMITTED,
                         binding="rb-new", env="env-new")
    stored = [b for b in new._member_virtual_books.books.values() if b["binding_id"] == "rb-new"]
    assert len(stored) == 1
    assert stored[0]["admitted_at"] == _ADMITTED and book["since_inception"] is True
    assert [r["event_time"][:10] for r in stored[0]["observations"] if r["source_ref"].startswith("recorded:")] \
        == _LIVE_DAYS + ["2026-11-25", "2026-11-26"]
    assert len(stored[0]["observations"]) == 8 + 6  # growth is one row per session after the one-time fill
    # Old binding files are left in place, byte for byte.
    assert (tmp_path / (_binding_state_filename("rb-old") + ".lifecycle-outbox.json.member-books.json")).read_bytes() == legacy_before


def test_marks_recorded_under_earlier_binding_files_are_carried_in_once_without_changing_any_mark(tmp_path):
    source, artifact, checksum = _fill_source()
    aid = artifact["artifact_id"]
    first, second = tmp_path / "rb-a.json.lifecycle-outbox.json.member-books.json", \
        tmp_path / "rb-b.json.lifecycle-outbox.json.member-books.json"
    _live_marks(MemberVirtualBooks(first), aid, checksum, _LIVE_DAYS[:2], binding="rb-a", env="env-a")
    _live_marks(MemberVirtualBooks(second), aid, checksum, _LIVE_DAYS[2:], binding="rb-b", env="env-b")
    # A different member's book in the same directory is never carried.
    _live_marks(MemberVirtualBooks(tmp_path / "rb-c.json.lifecycle-outbox.json.member-books.json"),
                "other-member", "sha256:other", ["2026-11-10"], binding="rb-c", env="env-c")
    recorded = {r["event_time"]: r for path in (first, second)
                for b in _json.loads(path.read_text())["books"].values() for r in b["observations"]}
    persona = tmp_path / "member-books" / "persona.json"
    books = MemberVirtualBooks(persona, legacy_paths=sorted(tmp_path.glob("*.member-books.json")),
                               history_source=source)
    [book] = _live_marks(books, aid, checksum, ["2026-11-25"], joined_at=_ADMITTED, binding="rb-new", env="env-new")
    stored = next(b for b in books.books.values() if b["binding_id"] == "rb-new")
    assert sorted(stored["carried_from"]) == [first.name, second.name]
    live = {r["event_time"]: r for r in stored["observations"] if r["source_ref"].startswith("recorded:")}
    assert {t: live[t] for t in recorded} == recorded  # every recorded mark carried unchanged
    assert book["admitted_at"] == _ADMITTED and book["since_inception"] is True
    # Once: a new binding's book comes from the persona store, not from the legacy files again.
    first.write_text("{}")  # would raise or differ if it were read again
    again = MemberVirtualBooks(persona, legacy_paths=[first, second], history_source=source)
    [later] = _live_marks(again, aid, checksum, ["2026-11-26"], joined_at=_ADMITTED, binding="rb-next", env="env-next")
    assert later["since_inception"] is True and len(later["dates"]) == len(book["dates"]) + 1


def test_admission_fill_requests_only_member_symbols_and_needed_sessions(tmp_path):
    """Acceptance 2: the admission fill requests only the member's symbols (1 symbol, no companion) and
    only the sessions it needs (warmup + gap sessions, 10 bars total < 30), and replays identically."""
    from services.execution.lean_runtime.member_virtual_book import governed_admission_replay_source

    artifact, checksum = _member_artifact()
    aid = artifact["artifact_id"]
    entry = {"registry_id": aid, "checksum": checksum, "metadata": {"strategy_artifact": artifact}}
    sessions = _weekdays("2026-11-09", "2026-11-18")
    warmup = ["2026-11-05", "2026-11-06"]
    needed_days = set(warmup + sessions)
    resolver_calls = []

    def slim_resolver(**kwargs):
        resolver_calls.append(kwargs)
        records = [
            r for r in _governed_dataset()["records"]
            if r["instrument"] == "2330.TW" and r["date"] in needed_days
        ]
        assert len(records) == 10  # 2 warmup + 8 sessions of 1 symbol only
        return {
            "dataset_id": _SNAPSHOT_ID,
            "strategy_id": kwargs["strategy_id"],
            "data_frequency": "daily",
            "source_dataset_refs": [f"daily_bars:{_SNAPSHOT_ID}"],
            "records": records,
        }

    slim_source = governed_admission_replay_source(
        entry_reader=lambda ref, tenant: entry, tenant_id=_TENANT, dataset_resolver=slim_resolver
    )
    full_source, _, _ = _fill_source()
    slim_res = slim_source(aid, _member(checksum, aid), "2330.TW", sessions)
    full_res = full_source(aid, _member(checksum, aid), "2330.TW", sessions)
    assert len(resolver_calls) == 1
    assert resolver_calls[0]["symbols"] == ["2330.TW"]
    assert resolver_calls[0]["sessions"] == sessions
    assert resolver_calls[0]["warmup_days"] == 2
    assert resolver_calls[0]["min_instruments"] == 1
    assert slim_res == full_res


def test_reconciler_retired_sweep_before_first_new_mark_keeps_legacy_book_files_for_three_hosted_personas(tmp_path):
    """Hosted race (2026-11-27 10:00Z republish vs ~23:35Z mark): retiring the three hosted bindings
    removes drained outboxes but preserves unadopted ledgers and
    rb-{2b0df305,a2cb762c,eb74118d}*.member-books.json so
    the 3 recorded marks (2026-11-20..2026-11-24) are carried in at the new runtime's first mark."""
    from services.execution.lean_runtime.member_virtual_book import governed_admission_replay_source
    from services.paper_fleet_reconciler.paper_fleet_reconciler import (
        PaperFleetReconciler,
        _binding_state_filename,
    )
    from services.registry.strategy_artifact import strategy_artifact_checksum
    from services.research.vectorbt.adapter.vectorbt_adapter import build_canonical_tw_strategy_artifact

    hosted_Recorded_days = ["2026-11-20", "2026-11-21", "2026-11-24"]
    hosted_personas = [
        ("persona-ee7112a829d38b9135ac", "rb-2b0df30559154a93902c209b0318d95c", "rb-2b0df305-new", "0050.TW"),
        ("persona-6507750312870d03a241", "rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4", "rb-a2cb762c-new", "2317.TW"),
        ("persona-2448c7053e33ea48da47", "rb-eb74118dd3ca4b169496b1c239087512", "rb-eb74118d-new", "2330.TW"),
    ]
    all_days = _weekdays("2026-10-15", "2026-11-27")
    entries = {}
    legacy_book_files = []
    legacy_state_bytes = {}
    excluded_bindings = []

    for persona_id, old_bid, _new_bid, sym in hosted_personas:
        art = build_canonical_tw_strategy_artifact(
            strategy_id=f"strat-{persona_id}", symbols=(sym,), lookback_bars=3, momentum_threshold=0.0
        )
        chk = strategy_artifact_checksum(art)
        aid = art["artifact_id"]
        entries[aid] = (art, chk, sym)

        state_file = tmp_path / _binding_state_filename(old_bid)
        outbox_file = state_file.with_name(f"{state_file.name}.lifecycle-outbox.json")
        book_file = outbox_file.with_name(f"{outbox_file.name}.member-books.json")
        state_file.write_text(_json.dumps({"pending_fill_publications": []}))
        legacy_state_bytes[old_bid] = state_file.read_bytes()
        outbox_file.write_text(_json.dumps({"pending": []}))

        legacy_books = MemberVirtualBooks(book_file)
        for i, day in enumerate(hosted_Recorded_days):
            legacy_books.observe(
                binding_id=old_bid, envelope_checksum="sha256:old-env", symbol=sym,
                event_time=f"{day}T23:35:00Z", price=100.0 + i, open_price=99.5 + i,
                source_ref=f"recorded:{day}", bar_frequency="1d",
                members={aid: _member(chk, aid, joined_at=None)},
            )
        legacy_book_files.append(book_file)
        excluded_bindings.append({"binding_id": old_bid, "status": "retired"})

    total_legacy_bytes = sum(p.stat().st_size for p in legacy_book_files)
    assert total_legacy_bytes < 10_000  # runtime budget: 3 legacy book files total under 10 KB

    # 10:00Z daily cycle retires the old bindings; reconciler sweep runs before the ~23:35Z mark.
    recon = PaperFleetReconciler(performance_state_root=str(tmp_path), poll_interval_seconds=999)
    removed = recon._cleanup_retired_state_files(
        excluded_bindings,
        desired_ids={new_bid for _, _, new_bid, _ in hosted_personas},
        active_ids=set(),
    )
    assert removed == [old_bid for _, old_bid, _, _ in hosted_personas]
    for _, old_bid, _, _ in hosted_personas:
        st = tmp_path / _binding_state_filename(old_bid)
        ob = st.with_name(f"{st.name}.lifecycle-outbox.json")
        bk = ob.with_name(f"{ob.name}.member-books.json")
        # No account ledger has adopted this predecessor yet; retirement alone
        # cannot discard the account's recovery source. Drained outboxes still go.
        assert st.read_bytes() == legacy_state_bytes[old_bid]
        assert not ob.exists()
        assert bk.exists()  # legacy book file survives retirement sweep

    # ~23:35Z: each persona's new runtime observes its first mark with joined_at carried in the envelope.
    def resolver(**kwargs):
        sym = kwargs["symbols"][0]
        records = [
            {
                "instrument": sym, "date": d, "open": round(100.0 + i * 0.2, 4),
                "high": round(101.0 + i * 0.2, 4), "low": round(99.0 + i * 0.2, 4),
                "close": round(100.5 + i * 0.2 + (0.6 if i % 2 == 0 else -0.4), 4),
                "volume": 1000.0,
            }
            for i, d in enumerate(all_days)
        ]
        return {
            "dataset_id": _SNAPSHOT_ID, "strategy_id": kwargs["strategy_id"],
            "data_frequency": "daily", "source_dataset_refs": [f"daily_bars:{_SNAPSHOT_ID}"],
            "records": records,
        }

    source = governed_admission_replay_source(
        entry_reader=lambda ref, tenant: {
            "registry_id": ref, "checksum": entries[ref][1],
            "metadata": {"strategy_artifact": entries[ref][0]},
        },
        tenant_id=_TENANT,
        dataset_resolver=resolver,
    )
    expected_fill_sessions = _weekdays("2026-11-09", "2026-11-19")  # 9 sessions before 2026-11-20
    assert len(expected_fill_sessions) == 9

    for (persona_id, _old_bid, new_bid, sym), (aid, (art, chk, _)) in zip(hosted_personas, entries.items()):
        persona_book_path = tmp_path / "member-books" / f"{persona_id}.json"
        books = MemberVirtualBooks(
            persona_book_path,
            legacy_paths=sorted(tmp_path.glob("*.member-books.json")),
            history_source=source,
            trading_day=lambda d: d.weekday() < 5,
        )
        [summary] = books.observe(
            binding_id=new_bid, envelope_checksum="sha256:new-env", symbol=sym,
            event_time="2026-11-27T23:35:00Z", price=105.0, open_price=104.5,
            source_ref="recorded:2026-11-27", bar_frequency="1d",
            members={aid: _member(chk, aid, joined_at=_ADMITTED)},
        )
        stored = next(b for b in books.books.values() if b["binding_id"] == new_bid)
        assert summary["admitted_at"] == _ADMITTED
        assert summary["since_inception"] is True
        assert summary["since_inception_reason"] is None
        assert stored["admission_fill"]["filled"] == expected_fill_sessions
        assert stored["admission_fill"]["gaps"] == []
        recorded_dates = [r["event_time"][:10] for r in stored["observations"] if r["source_ref"].startswith("recorded:")]
        assert recorded_dates == hosted_Recorded_days + ["2026-11-27"]
        stats = _reweight_accepts(summary, chk)
        assert stats["days"] == len(stored["observations"]) - 1

    # No new per-binding *.member-books.json file was created.
    assert sorted(tmp_path.glob("*.member-books.json")) == sorted(legacy_book_files)


def test_publication_migrates_one_scope_and_replay_cannot_restore_obsolete_key(tmp_path):
    import json
    from copy import deepcopy
    path = tmp_path / "persona-books.json"
    books = MemberVirtualBooks(path)
    member = {"artifact_id": "member-a", "version": "1", "checksum": "sha256:member",
              "virtual_only": False, "view": {"direction": "LONG", "strength": 1}}
    def mark(binding, checksum, day, members):
        return books.observe(binding_id=binding, envelope_checksum=checksum, symbol="2317.TWSE",
            event_time=day + "T01:00:00Z", price=220., open_price=220., source_ref="official-open",
            members=members, bar_frequency="1d")
    mark("old", "old-envelope", "2026-11-30", {"member-a": member})
    before = list(books.books)
    assert json.loads(before[0]) == ["old", "old-envelope", "member-a", "2317.TWSE"]
    # Retired decision is routed to the successor but retains its pinned old envelope/views.
    mark("new", "old-envelope", "2026-12-01", {"member-a": member})
    assert len(books.books) == 1
    assert next(iter(books.books.values()))["admitted_at"] is None
    admitted = {**member, "joined_at": "2026-11-18T07:00:00Z"}
    mark("new", "new-envelope", "2026-12-02", {"member-a": admitted})
    after = list(books.books)
    assert json.loads(after[0]) == ["new", "new-envelope", "member-a", "2317.TWSE"]
    frozen = deepcopy(books.books)
    mark("new", "old-envelope", "2026-12-01", {"member-a": member})
    assert books.books == frozen
    assert MemberVirtualBooks(path).books == frozen
    changed_admission = {**admitted, "joined_at": "2026-12-01T10:00:00Z"}
    mark("new", "new-envelope", "2026-12-03", {"member-a": changed_admission})
    [book] = books.books.values()
    assert book["admitted_at"] == admitted["joined_at"]
    assert [row["event_time"][:10] for row in book["observations"]] == ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]
    # A publication may also replace the immutable member version/checksum.
    revised = {**admitted, "version": "2", "checksum": "sha256:revised"}
    mark("newer", "revised-envelope", "2026-12-04", {"member-a": revised})
    frozen = deepcopy(books.books)
    assert len(frozen) == 1
    mark("new", "old-envelope", "2026-12-01", {"member-a": member})
    assert books.books == frozen
    assert MemberVirtualBooks(path).books == frozen


# --- official open completion (MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201) -------------------------
_HOSTED_OPENS = {"0050.TW": 95.35, "2317.TW": 225.0, "2330.TW": 2225.0}  # hosted 2026-11-30 official opens


def _official_ref(day, symbol="2330.TW"):
    return f"daily_bars:{day}:tw-official:twse_daily_quotes:TWSE:{symbol.split('.')[0]}:abc123"


class _OfficialOpens:
    """Fake governed daily bars: ``bars[(symbol, day)]`` is the reader result of that session."""

    def __init__(self, bars=None):
        self.bars = dict(bars or {})
        self.calls = []

    def __call__(self, symbol, sessions):
        self.calls.append((symbol, list(sessions)))
        days = sorted({d for _, d in self.bars})
        return {"latest_official_bar": days[-1] if days else None,
                "sessions": {d: self.bars[(symbol, d)] for d in sessions if (symbol, d) in self.bars}}

    def official(self, symbol, day, value):
        self.bars[(symbol, day)] = {"open": value, "source_ref": _official_ref(day, symbol)}


def _mark(books, symbol, day, close, direction="LONG", open_price=None, strength=1, binding="b", env="e",
          joined_at=None):
    member = {"artifact_id": "a", "version": "1.0.0", "checksum": "sha256:member", "virtual_only": True,
              "view": {"direction": direction, "strength": strength}}
    if joined_at:
        member["joined_at"] = joined_at
    return books.observe(binding_id=binding, envelope_checksum=env, symbol=symbol,
                         event_time=f"{day}T05:30:00Z", price=close, open_price=open_price,
                         source_ref="collector-close", members={"m": member}, bar_frequency="1d")


def _stored(path):
    return _json.loads(Path(path).read_text())


def test_null_open_is_completed_from_the_official_bar_and_fills_the_previous_decision(tmp_path):
    """Hosted D=2026-11-27 decisions fill at the 2026-11-30 official open (0050 95.35, 2317 225.0, 2330 2225.0)."""
    for symbol, official in _HOSTED_OPENS.items():
        source = _OfficialOpens()
        path = tmp_path / symbol / "persona.json"
        books = MemberVirtualBooks(path, official_open_source=source)
        _mark(books, symbol, "2026-11-27", official * 1.01)
        # At the 11-30 decision the official 11-30 bar is not stored yet: the mark is recorded with a null open.
        [summary] = _mark(books, symbol, "2026-11-30", official * 1.02)
        assert summary["fill_gaps"][0]["reason"] == "no_open_price"
        before = [dict(r) for b in _stored(path)["books"].values() for r in b["observations"]]
        source.official(symbol, "2026-11-27", official * 0.99)
        source.official(symbol, "2026-11-30", official)
        assert MemberVirtualBooks(path, official_open_source=source).complete_official_opens() == 2
        [book] = _stored(path)["books"].values()
        after = book["observations"]
        assert [r["open"] for r in after] == [official * 0.99, official]
        for old, new in zip(before, after):  # the only write is null -> official open
            assert {k: v for k, v in old.items() if k != "open"} == {k: v for k, v in new.items() if k != "open"}
        assert book["official_open"]["completed"] == {
            "2026-11-27T05:30:00Z": _official_ref("2026-11-27", symbol),
            "2026-11-30T05:30:00Z": _official_ref("2026-11-30", symbol)}
        [summary] = MemberVirtualBooks(path).snapshot()
        [fill] = summary["fills"]
        assert (fill["decision_time"][:10], fill["fill_time"][:10], fill["filled"], fill["price"]) == \
            ("2026-11-27", "2026-11-30", True, official)
        assert summary["fill_gaps"] == []
        assert summary["return_series"] == [_pytest.approx(official * 1.02 / official - 1)]
        assert summary["official_open"]["completed"] == 2 and summary["open_mismatch"] == []


def test_relay_or_collector_open_is_never_accepted_as_the_completion(tmp_path):
    source = _OfficialOpens()
    books = MemberVirtualBooks(tmp_path / "p.json", official_open_source=source)
    _mark(books, "2330.TW", "2026-11-27", 2200.0)
    _mark(books, "2330.TW", "2026-11-30", 2230.0)
    for ref in ("relay:2026-11-30:2330", "daily_bars:2026-11-30:collector:2330",
                "daily_bars:2026-11-29:tw-official:x", "tw-official:2026-11-30"):
        source.bars[("2330.TW", "2026-11-30")] = {"open": 2225.0, "source_ref": ref}
        assert books.complete_official_opens() == 0
    [book] = books.books.values()
    assert [r["open"] for r in book["observations"]] == [None, None]
    assert set(book.get("official_open") or {}) <= {"latest_official_bar"}  # nothing completed or named
    # Both observations, the first one included (which no fill covers), are reported unresolved.
    assert [u["session"] for u in books.snapshot()[0]["official_open"]["unresolved"]] == ["2026-11-27", "2026-11-30"]
    assert books.snapshot()[0]["fill_gaps"][0]["reason"] == "no_open_price"


def test_differing_recorded_open_is_reported_and_never_overwritten(tmp_path):
    source = _OfficialOpens()
    path = tmp_path / "p.json"
    books = MemberVirtualBooks(path, official_open_source=source)
    _mark(books, "2330.TW", "2026-11-27", 2200.0, open_price=2190.0)
    _mark(books, "2330.TW", "2026-11-30", 2230.0, open_price=2220.0)
    source.official("2330.TW", "2026-11-27", 2190.0)
    source.official("2330.TW", "2026-11-30", 2225.0)
    assert books.complete_official_opens() == 0
    [book] = _stored(path)["books"].values()
    assert [r["open"] for r in book["observations"]] == [2190.0, 2220.0]
    [summary] = MemberVirtualBooks(path).snapshot()
    assert summary["open_mismatch"] == [{"symbol": "2330.TW", "event_time": "2026-11-30T05:30:00Z",
                                         "recorded_open": 2220.0, "official_open": 2225.0,
                                         "source_ref": _official_ref("2026-11-30")}]
    assert summary["fills"][0]["price"] == 2220.0
    # A recorded open is compared once per process: a second pass reads nothing and writes nothing.
    calls, data = len(source.calls), path.read_bytes()
    assert books.complete_official_opens() == 0
    assert len(source.calls) == calls and path.read_bytes() == data


def test_open_mismatch_is_still_reported_after_a_rejected_observation_or_failed_write(tmp_path, monkeypatch):
    """The comparison cache joins only with a persisted pass: a rejected mark or failed write never hides it."""
    import services.execution.lean_runtime.member_virtual_book as mvb

    expected = [{"symbol": "2330.TW", "event_time": "2026-11-30T05:30:00Z", "recorded_open": 2220.0,
                 "official_open": 2225.0, "source_ref": _official_ref("2026-11-30")}]
    source = _OfficialOpens()
    path = tmp_path / "p.json"
    books = MemberVirtualBooks(path, official_open_source=source)
    _mark(books, "2330.TW", "2026-11-30", 2230.0, open_price=2220.0)
    source.official("2330.TW", "2026-11-30", 2225.0)
    with _pytest.raises(ValueError, match="conflicting"):
        _mark(books, "2330.TW", "2026-11-30", 2231.0, open_price=2220.0)
    assert "official_open" not in next(iter(_stored(path)["books"].values()))
    assert books.complete_official_opens() == 0  # same instance retries the comparison
    assert MemberVirtualBooks(path).snapshot()[0]["open_mismatch"] == expected

    source = _OfficialOpens()
    path = tmp_path / "q.json"
    books = MemberVirtualBooks(path, official_open_source=source)
    _mark(books, "2330.TW", "2026-11-30", 2230.0, open_price=2220.0)
    source.official("2330.TW", "2026-11-30", 2225.0)

    def failing_write(*_args, **_kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(mvb, "atomic_write_text", failing_write)
        with _pytest.raises(OSError):
            books.complete_official_opens()
    assert "official_open" not in next(iter(_stored(path)["books"].values()))
    books.complete_official_opens()
    assert MemberVirtualBooks(path).snapshot()[0]["open_mismatch"] == expected


def test_close_or_exposure_difference_still_raises_conflicting_virtual_mark(tmp_path):
    source = _OfficialOpens()
    books = MemberVirtualBooks(tmp_path / "p.json", official_open_source=source)
    _mark(books, "2330.TW", "2026-11-27", 2200.0)
    source.official("2330.TW", "2026-11-27", 2190.0)
    assert books.complete_official_opens() == 1
    # The runtime re-observes the same bar with the decision bar's null open: the same mark.
    assert _mark(books, "2330.TW", "2026-11-27", 2200.0)[0]["official_open"]["completed"] == 1
    with _pytest.raises(ValueError, match="conflicting"):
        _mark(books, "2330.TW", "2026-11-27", 2201.0)
    with _pytest.raises(ValueError, match="conflicting"):
        _mark(books, "2330.TW", "2026-11-27", 2200.0, strength=0.5)
    with _pytest.raises(ValueError, match="conflicting"):
        _mark(books, "2330.TW", "2026-11-27", 2200.0, direction="SHORT")
    with _pytest.raises(ValueError, match="conflicting"):
        _mark(books, "2330.TW", "2026-11-27", 2200.0, open_price=2191.0)


def test_missing_official_bar_stays_null_and_completes_on_a_later_pass_then_a_pass_writes_nothing(tmp_path):
    source = _OfficialOpens()
    path = tmp_path / "p.json"
    books = MemberVirtualBooks(path, official_open_source=source)
    _mark(books, "2330.TW", "2026-11-27", 2200.0)
    _mark(books, "2330.TW", "2026-11-30", 2230.0)
    source.official("2330.TW", "2026-11-27", 2190.0)
    assert books.complete_official_opens() == 1
    [book] = _stored(path)["books"].values()
    assert [r["open"] for r in book["observations"]] == [2190.0, None]  # 11-30 not stored yet: retried
    assert books.snapshot()[0]["official_open"]["unresolved"] == [
        {"symbol": "2330.TW", "event_time": "2026-11-30T05:30:00Z", "session": "2026-11-30"}]
    calls = len(source.calls)
    assert books.complete_official_opens() == 0
    assert source.calls[calls:] == [("2330.TW", ["2026-11-30"])]  # only the incomplete row, once per pass
    source.official("2330.TW", "2026-11-30", 2225.0)
    assert MemberVirtualBooks(path, official_open_source=source).complete_official_opens() == 1
    data, mtime = path.read_bytes(), path.stat().st_mtime_ns
    calls = len(source.calls)
    fresh = MemberVirtualBooks(path, official_open_source=source)
    assert fresh.complete_official_opens() == 0
    assert path.read_bytes() == data and path.stat().st_mtime_ns == mtime
    assert len(source.calls) == calls  # every row complete: the reader is not called
    assert fresh.snapshot()[0]["fills"][0]["price"] == 2225.0


def test_suspended_session_stays_no_open_price_with_its_named_reason(tmp_path):
    source = _OfficialOpens()
    path = tmp_path / "p.json"
    books = MemberVirtualBooks(path, official_open_source=source)
    _mark(books, "2330.TW", "2026-11-27", 2200.0)
    _mark(books, "2330.TW", "2026-11-30", 2230.0)
    source.official("2330.TW", "2026-11-27", 2190.0)
    source.bars[("2330.TW", "2026-11-30")] = {"no_official_open": "not_traded",
                                              "source_ref": _official_ref("2026-11-30")}
    assert books.complete_official_opens() == 1
    [summary] = MemberVirtualBooks(path).snapshot()
    [gap] = summary["fill_gaps"]
    assert (gap["reason"], gap["no_official_open_reason"], gap["price"]) == ("no_open_price", "not_traded", None)
    assert summary["official_open"]["no_official_open"] == [{
        "symbol": "2330.TW", "event_time": "2026-11-30T05:30:00Z", "reason": "not_traded",
        "source_ref": _official_ref("2026-11-30")}]
    assert summary["official_open"]["unresolved"] == []  # completed or named: nothing left unresolved
    assert summary["official_open"]["observations"] == [
        {"symbol": "2330.TW", "count": 2, "first_session": "2026-11-27"}]
    calls, data = len(source.calls), path.read_bytes()
    assert books.complete_official_opens() == 0  # a named no-official-open session is not read again
    assert len(source.calls) == calls and path.read_bytes() == data


def test_book_carried_from_a_legacy_file_completes_in_member_books_and_the_legacy_file_stays_byte_for_byte(tmp_path):
    legacy = tmp_path / "rb-a.json.lifecycle-outbox.json.member-books.json"
    _mark(MemberVirtualBooks(legacy), "2330.TW", "2026-11-27", 2200.0, binding="rb-a", env="env-a")
    legacy_bytes = legacy.read_bytes()
    source = _OfficialOpens()
    source.official("2330.TW", "2026-11-27", 2190.0)
    source.official("2330.TW", "2026-11-30", 2225.0)
    store = tmp_path / "member-books" / "persona.json"
    books = MemberVirtualBooks(store, legacy_paths=[legacy], official_open_source=source)
    [summary] = _mark(books, "2330.TW", "2026-11-30", 2230.0, binding="rb-new", env="env-new",
                      joined_at="2026-11-26T00:00:00Z")
    [book] = _stored(store)["books"].values()
    assert book["carried_from"] == [legacy.name]
    # The carried 11-27 row is completed in the store; the new 11-30 mark is completed in the same pass.
    assert [r["open"] for r in book["observations"]] == [2190.0, 2225.0]
    assert summary["fills"][0]["price"] == 2225.0 and summary["fills"][0]["filled"] is True
    assert legacy.read_bytes() == legacy_bytes
    assert book["admitted_at"] == "2026-11-26T00:00:00Z"
    assert MemberVirtualBooks(store, official_open_source=source).complete_official_opens() == 0
    assert legacy.read_bytes() == legacy_bytes


def test_completion_keeps_admitted_at_and_one_book_key_per_member(tmp_path):
    source = _OfficialOpens()
    path = tmp_path / "p.json"
    books = MemberVirtualBooks(path, official_open_source=source)
    _mark(books, "2330.TW", "2026-11-27", 2200.0, joined_at="2026-11-26T00:00:00Z")
    _mark(books, "2330.TW", "2026-11-30", 2230.0, binding="b2", env="e2", joined_at="2026-11-29T00:00:00Z")
    source.official("2330.TW", "2026-11-27", 2190.0)
    source.official("2330.TW", "2026-11-30", 2225.0)
    assert books.complete_official_opens() == 2
    stored = _stored(path)["books"]
    assert len(stored) == 1
    [book] = stored.values()
    assert book["admitted_at"] == "2026-11-26T00:00:00Z" and book["binding_id"] == "b2"


def test_store_without_an_official_source_is_never_completed(tmp_path):
    path = tmp_path / "p.json"
    books = MemberVirtualBooks(path)
    _mark(books, "2330.TW", "2026-11-27", 2200.0)
    data = path.read_bytes()
    assert books.complete_official_opens() == 0 and path.read_bytes() == data


def test_governed_official_open_source_reads_only_tw_official_rows(monkeypatch):
    import datetime as _dt

    from services.execution.lean_runtime import member_virtual_book as mvb
    from services.research import governed_market_dataset as gmd

    stored = {
        "2026-11-27": [{"symbol": "2330.TW", "trade_date": _dt.date(2026, 11, 27), "open": 2190.0,
                        "source_id": "tw-official:twse_daily_quotes:TWSE:2330:h1", "trading_status": "traded"}],
        "2026-11-30": [{"symbol": "2330.TW", "trade_date": "2026-11-30", "open": 2299.0,
                        "source_id": "collector:2330:h2", "trading_status": "traded"}],
        "2026-12-01": [{"symbol": "2330.TW", "trade_date": "2026-12-01", "open": None,
                        "source_id": "tw-official:twse_daily_quotes:TWSE:2330:h3", "trading_status": "not_traded"}],
    }
    reads = []

    class Reader:
        def __init__(self):
            self._pool = type("P", (), {"shutdown": lambda self, wait=False: reads.append("shutdown")})()

        def trade_dates(self):
            return sorted(stored)

        def read_range(self, symbol, start, end, *, any_form=False, columns=None):
            assert start == end and any_form and "source_id" in columns and "trading_status" in columns
            reads.append((symbol, start))
            return stored[start]

    monkeypatch.setattr(gmd, "_reader", lambda root: Reader())
    result = mvb.governed_official_open_source(root="/unused")(
        "2330.TW", ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"])
    assert result["latest_official_bar"] == "2026-12-01"
    assert result["sessions"] == {
        "2026-11-27": {"open": 2190.0, "source_ref": "daily_bars:2026-11-27:tw-official:twse_daily_quotes:TWSE:2330:h1"},
        "2026-12-01": {"no_official_open": "not_traded",
                       "source_ref": "daily_bars:2026-12-01:tw-official:twse_daily_quotes:TWSE:2330:h3"},
    }
    # One read per stored session; a session not stored yet is not read; the reader pool is released.
    assert reads == [("2330.TW", "2026-11-27"), ("2330.TW", "2026-11-30"), ("2330.TW", "2026-12-01"), "shutdown"]


def test_governed_official_open_watermark_ignores_collector_only_dates(monkeypatch):
    from services.execution.lean_runtime import member_virtual_book as mvb
    from services.research import governed_market_dataset as gmd

    stored = {
        "2026-11-27": [{"symbol": "2330.TW", "trade_date": "2026-11-27", "open": 2190.0,
                        "source_id": "tw-official:twse_daily_quotes:TWSE:2330:h1", "trading_status": "traded"}],
        "2026-11-30": [{"symbol": "2330.TW", "trade_date": "2026-11-30", "open": None,
                        "source_id": "collector:2330:h2", "trading_status": "traded"}],
    }
    reads = []

    class Reader:
        def trade_dates(self):
            return sorted(stored)

        def read_range(self, symbol, start, end, *, any_form=False, columns=None):
            reads.append(start)
            return stored[start]

    monkeypatch.setattr(gmd, "_reader", lambda root: Reader())
    result = mvb.governed_official_open_source(root="/unused")("2330.TW", ["2026-11-27", "2026-11-30"])
    assert result["latest_official_bar"] == "2026-11-27"
    assert set(result["sessions"]) == {"2026-11-27"}
    assert sorted(reads) == ["2026-11-27", "2026-11-30"]  # each date read once
    stored.pop("2026-11-27")
    assert mvb.governed_official_open_source(root="/unused")("2330.TW", [])["latest_official_bar"] is None


def test_two_members_with_the_same_symbol_and_session_are_each_compared_and_completed(tmp_path):
    """Source reads are shared per pass; the recorded-open comparison is per book (review P2)."""
    source = _OfficialOpens()
    path = tmp_path / "p.json"
    books = MemberVirtualBooks(path, official_open_source=source)
    member = {"artifact_id": "a", "version": "1.0.0", "checksum": "sha256:member", "virtual_only": True,
              "view": {"direction": "LONG", "strength": 1}}
    for day in ("2026-11-27", "2026-11-30"):
        books.observe(binding_id="b", envelope_checksum="e", symbol="2330.TW", event_time=f"{day}T05:30:00Z",
                      price=2230.0, open_price=100.0, source_ref="collector-close",
                      members={"m1": member, "m2": member}, bar_frequency="1d")
    source.official("2330.TW", "2026-11-27", 100.0)
    source.official("2330.TW", "2026-11-30", 105.0)
    source.calls.clear()
    assert books.complete_official_opens() == 0
    stored = _stored(path)["books"]
    assert len(stored) == 2
    for book in stored.values():
        assert [r["open"] for r in book["observations"]] == [100.0, 100.0]
        assert book["official_open"]["open_mismatch"] == {"2026-11-30T05:30:00Z": {
            "recorded_open": 100.0, "official_open": 105.0, "source_ref": _official_ref("2026-11-30")}}
    mismatches = [(m["event_time"], m["recorded_open"], m["official_open"])
                  for summary in MemberVirtualBooks(path).snapshot() for m in summary["open_mismatch"]]
    assert mismatches == [("2026-11-30T05:30:00Z", 100.0, 105.0)] * 2
    # One shared source read in the pass for the symbol, not one per member.
    assert [c[0] for c in source.calls] == ["2330.TW"]


# --- pre-official-feed open completion (MEMBER-BOOK-PRE-OFFICIAL-FEED-OPEN-R1-20261208) ------------


def _exchange_source_id(day, symbol="0050.TWSE", *, venue="twse"):
    code = symbol.split(".")[0]
    return f"collector:collector-tw-{venue}-price-history:{venue}-price-history-{day}-{code}:deadbeef1234"


def _exchange_ref(day, symbol="0050.TWSE", *, venue="twse"):
    return f"daily_bars:{day}:{_exchange_source_id(day, symbol, venue=venue)}"


def test_pre_official_feed_session_completes_from_governed_exchange_bar_and_preserves_watermark(
    tmp_path, monkeypatch
):
    """Hosted 衡岳 0050.TWSE shape: 2026-11-16 holds a tw-official repair row, 2026-11-17..19 hold only
    collector-tw-twse-price-history rows (0050 open 94.05 on 2026-11-19), and OFFICIAL_FEED_START is
    fixed at 2026-11-20 (first scheduled tw-twse-tpex-official-market run ingest-141a211ba11c)."""
    from services.execution.lean_runtime import member_virtual_book as mvb
    from services.research import governed_market_dataset as gmd

    assert mvb.OFFICIAL_FEED_START == "2026-11-20"

    twse_1118 = _exchange_source_id("2026-11-18", "0050.TWSE")
    twse_1119 = _exchange_source_id("2026-11-19", "0050.TWSE")
    official_1116 = "tw-official:tw_price_daily:TWSE:0050:repair20261116"
    official_1120 = "tw-official:tw_price_daily:TWSE:0050:ingest141a21"
    stored = {
        "2026-11-16": [
            {"symbol": "0050.TW", "trade_date": "2026-11-16", "open": 93.1,
             "source_id": official_1116, "trading_status": "traded"},
        ],
        "2026-11-18": [
            {"symbol": "0050.TW", "trade_date": "2026-11-18", "open": 93.8,
             "source_id": twse_1118, "trading_status": "traded"},
        ],
        "2026-11-19": [
            {"symbol": "0050.TW", "trade_date": "2026-11-19", "open": 94.05,
             "source_id": twse_1119, "trading_status": "traded"},
        ],
        "2026-11-20": [
            {"symbol": "0050.TW", "trade_date": "2026-11-20", "open": 94.6,
             "source_id": official_1120, "trading_status": "traded"},
        ],
    }

    class Reader:
        def trade_dates(self):
            return sorted(stored)

        def read_range(self, symbol, start, end, *, any_form=False, columns=None):
            assert start == end and any_form
            return stored[start]

    monkeypatch.setattr(gmd, "_reader", lambda root: Reader())
    source = mvb.governed_official_open_source(root="/unused")

    path = tmp_path / "hengyue.json"
    # Admission fill already set 2026-11-18 open; live 2026-11-19 mark arrived with null open; 2026-11-20 official.
    books = MemberVirtualBooks(path)
    _mark(books, "0050.TWSE", "2026-11-18", 94.0, open_price=93.8)
    _mark(books, "0050.TWSE", "2026-11-19", 94.5, open_price=None)
    _mark(books, "0050.TWSE", "2026-11-20", 95.0, open_price=None)

    reloaded = MemberVirtualBooks(path, official_open_source=source)
    assert reloaded.complete_official_opens() == 2

    [book] = _stored(path)["books"].values()
    assert [r["open"] for r in book["observations"]] == [93.8, 94.05, 94.6]
    assert book["official_open"]["completed"] == {
        "2026-11-19T05:30:00Z": f"daily_bars:2026-11-19:{twse_1119}",
        "2026-11-20T05:30:00Z": f"daily_bars:2026-11-20:{official_1120}",
    }
    assert book["official_open"]["latest_official_bar"] == "2026-11-20"
    assert "open_mismatch" not in book["official_open"]

    [summary] = MemberVirtualBooks(path).snapshot()
    assert summary["official_open"]["unresolved"] == []
    assert summary["fill_gaps"] == []
    assert [(f["fill_time"][:10], f["filled"], f["price"]) for f in summary["fills"]] == [
        ("2026-11-19", True, 94.05),
        ("2026-11-20", True, 94.6),
    ]
    # Re-observing the completed pre-feed bar with open=None is accepted as the same mark, and a second
    # completion pass writes nothing.
    _mark(reloaded, "0050.TWSE", "2026-11-19", 94.5, open_price=None)
    data = path.read_bytes()
    assert MemberVirtualBooks(path, official_open_source=source).complete_official_opens() == 0
    assert path.read_bytes() == data


def test_pre_official_feed_repair_row_prefers_tw_official_over_exchange_row(tmp_path, monkeypatch):
    """A pre-feed session holding a tw-official repair row (the 2026-11-16 shape) uses the tw-official row."""
    from services.execution.lean_runtime import member_virtual_book as mvb
    from services.research import governed_market_dataset as gmd

    twse_1116 = _exchange_source_id("2026-11-16", "0050.TWSE")
    official_1116 = "tw-official:tw_price_daily:TWSE:0050:repair20261116"
    stored = {
        "2026-11-16": [
            {"symbol": "0050.TW", "trade_date": "2026-11-16", "open": 93.0,
             "source_id": twse_1116, "trading_status": "traded"},
            {"symbol": "0050.TW", "trade_date": "2026-11-16", "open": 93.25,
             "source_id": official_1116, "trading_status": "traded"},
        ],
    }

    class Reader:
        def trade_dates(self):
            return sorted(stored)

        def read_range(self, symbol, start, end, *, any_form=False, columns=None):
            return stored[start]

    monkeypatch.setattr(gmd, "_reader", lambda root: Reader())
    source = mvb.governed_official_open_source(root="/unused")

    path = tmp_path / "repair-1116.json"
    books = MemberVirtualBooks(path)
    _mark(books, "0050.TWSE", "2026-11-16", 93.5, open_price=None)
    assert MemberVirtualBooks(path, official_open_source=source).complete_official_opens() == 1
    [book] = _stored(path)["books"].values()
    assert book["observations"][0]["open"] == 93.25
    assert book["official_open"]["completed"] == {
        "2026-11-16T05:30:00Z": f"daily_bars:2026-11-16:{official_1116}",
    }
    # Adding exchange-only 2026-11-19 never moves latest_official_bar past the 2026-11-16 tw-official row.
    stored["2026-11-19"] = [
        {"symbol": "0050.TW", "trade_date": "2026-11-19", "open": 94.05,
         "source_id": _exchange_source_id("2026-11-19", "0050.TWSE"), "trading_status": "traded"},
    ]
    assert mvb.governed_official_open_source(root="/unused")("0050.TWSE", ["2026-11-19"])["latest_official_bar"] == "2026-11-16"


def test_session_on_or_after_official_feed_start_ignores_exchange_rows_and_stays_pending(
    tmp_path, monkeypatch
):
    """On or after OFFICIAL_FEED_START (2026-11-20), non-official exchange rows never complete or move
    latest_official_bar; both governed_official_open_source and _apply_official_opens enforce the cutoff."""
    from services.execution.lean_runtime import member_virtual_book as mvb
    from services.research import governed_market_dataset as gmd

    twse_1120 = _exchange_source_id("2026-11-20", "0050.TWSE")
    tpex_1121 = _exchange_source_id("2026-11-21", "6488.TPEX", venue="tpex")
    stored = {
        "2026-11-19": [
            {"symbol": "0050.TW", "trade_date": "2026-11-19", "open": 94.05,
             "source_id": _exchange_source_id("2026-11-19", "0050.TWSE"), "trading_status": "traded"},
        ],
        "2026-11-20": [
            {"symbol": "0050.TW", "trade_date": "2026-11-20", "open": 94.6,
             "source_id": twse_1120, "trading_status": "traded"},
        ],
        "2026-11-21": [
            {"symbol": "0050.TW", "trade_date": "2026-11-21", "open": 95.1,
             "source_id": tpex_1121, "trading_status": "traded"},
        ],
    }

    class Reader:
        def trade_dates(self):
            return sorted(stored)

        def read_range(self, symbol, start, end, *, any_form=False, columns=None):
            return stored[start]

    monkeypatch.setattr(gmd, "_reader", lambda root: Reader())
    result = mvb.governed_official_open_source(root="/unused")(
        "0050.TWSE", ["2026-11-19", "2026-11-20", "2026-11-21"]
    )
    assert result["latest_official_bar"] is None  # collector-only days never move the official watermark
    assert set(result["sessions"]) == {"2026-11-19"}
    assert result["sessions"]["2026-11-19"]["open"] == 94.05

    # Defense in depth: even if a custom source returns an exchange-published ref on/after OFFICIAL_FEED_START
    # or an arbitrary non-exchange collector ref before OFFICIAL_FEED_START, MemberVirtualBooks refuses it.
    custom = _OfficialOpens(bars={
        ("0050.TWSE", "2026-11-18"): {"open": 93.8, "source_ref": "daily_bars:2026-11-18:collector:other:0050"},
        ("0050.TWSE", "2026-11-19"): {"open": 94.05, "source_ref": _exchange_ref("2026-11-19", "0050.TWSE")},
        ("0050.TWSE", "2026-11-20"): {"open": 94.6, "source_ref": _exchange_ref("2026-11-20", "0050.TWSE")},
        ("0050.TWSE", "2026-11-21"): {"open": 95.1, "source_ref": _exchange_ref("2026-11-21", "0050.TWSE")},
    })
    path = tmp_path / "cutoff.json"
    books = MemberVirtualBooks(path)
    _mark(books, "0050.TWSE", "2026-11-18", 94.0, open_price=None)
    _mark(books, "0050.TWSE", "2026-11-19", 94.5, open_price=None)
    _mark(books, "0050.TWSE", "2026-11-20", 95.0, open_price=None)
    _mark(books, "0050.TWSE", "2026-11-21", 95.5, open_price=None)

    reloaded = MemberVirtualBooks(path, official_open_source=custom)
    assert reloaded.complete_official_opens() == 1
    [book] = _stored(path)["books"].values()
    assert [r["open"] for r in book["observations"]] == [None, 94.05, None, None]
    assert book["official_open"]["completed"] == {
        "2026-11-19T05:30:00Z": _exchange_ref("2026-11-19", "0050.TWSE"),
    }
    [summary] = MemberVirtualBooks(path).snapshot()
    assert [u["session"] for u in summary["official_open"]["unresolved"]] == [
        "2026-11-18", "2026-11-20", "2026-11-21"
    ]
    # A non-null open on/after OFFICIAL_FEED_START is neither overwritten nor mismatched by an exchange row.
    recorded_path = tmp_path / "cutoff-recorded.json"
    recorded_books = MemberVirtualBooks(recorded_path)
    _mark(recorded_books, "0050.TWSE", "2026-11-20", 95.0, open_price=94.0)
    assert MemberVirtualBooks(recorded_path, official_open_source=custom).complete_official_opens() == 0
    [recorded_book] = _stored(recorded_path)["books"].values()
    assert recorded_book["observations"][0]["open"] == 94.0
    assert "open_mismatch" not in (recorded_book.get("official_open") or {})


def test_pre_official_feed_non_null_open_is_unchanged_and_disagreement_lands_in_open_mismatch(
    tmp_path, monkeypatch
):
    """A non-null recorded open is never overwritten; a matching pre-feed exchange bar leaves it clean
    and a disagreeing pre-feed exchange bar is recorded in open_mismatch with that source_ref."""
    from services.execution.lean_runtime import member_virtual_book as mvb
    from services.research import governed_market_dataset as gmd

    twse_1118 = _exchange_source_id("2026-11-18", "2330.TWSE")
    twse_1119 = _exchange_source_id("2026-11-19", "2330.TWSE")
    stored = {
        "2026-11-18": [
            {"symbol": "2330.TW", "trade_date": "2026-11-18", "open": 1000.0,
             "source_id": twse_1118, "trading_status": "traded"},
        ],
        "2026-11-19": [
            {"symbol": "2330.TW", "trade_date": "2026-11-19", "open": 1015.0,
             "source_id": twse_1119, "trading_status": "traded"},
        ],
    }

    class Reader:
        def trade_dates(self):
            return sorted(stored)

        def read_range(self, symbol, start, end, *, any_form=False, columns=None):
            return stored[start]

    monkeypatch.setattr(gmd, "_reader", lambda root: Reader())
    source = mvb.governed_official_open_source(root="/unused")

    path = tmp_path / "mismatch-prefeed.json"
    books = MemberVirtualBooks(path)
    _mark(books, "2330.TWSE", "2026-11-18", 1005.0, open_price=1000.0)
    _mark(books, "2330.TWSE", "2026-11-19", 1020.0, open_price=1010.0)

    reloaded = MemberVirtualBooks(path, official_open_source=source)
    assert reloaded.complete_official_opens() == 0
    [book] = _stored(path)["books"].values()
    assert [r["open"] for r in book["observations"]] == [1000.0, 1010.0]
    [summary] = MemberVirtualBooks(path).snapshot()
    assert summary["open_mismatch"] == [{
        "symbol": "2330.TWSE",
        "event_time": "2026-11-19T05:30:00Z",
        "recorded_open": 1010.0,
        "official_open": 1015.0,
        "source_ref": f"daily_bars:2026-11-19:{twse_1119}",
    }]
    assert summary["fills"][0]["price"] == 1010.0


def test_pre_official_feed_not_traded_and_tpex_exchange_rows(tmp_path, monkeypatch):
    """Pre-feed TPEx exchange rows complete when traded with a usable open; a not_traded exchange row
    records the existing named no_official_open reason; an unusable/missing open stays pending."""
    from services.execution.lean_runtime import member_virtual_book as mvb
    from services.research import governed_market_dataset as gmd

    tpex_1117 = _exchange_source_id("2026-11-17", "6488.TPEX", venue="tpex")
    tpex_1118 = _exchange_source_id("2026-11-18", "6488.TPEX", venue="tpex")
    tpex_1119 = _exchange_source_id("2026-11-19", "6488.TPEX", venue="tpex")
    stored = {
        "2026-11-17": [
            {"symbol": "6488.TWO", "trade_date": "2026-11-17", "open": 412.5,
             "source_id": tpex_1117, "trading_status": "traded"},
        ],
        "2026-11-18": [
            {"symbol": "6488.TWO", "trade_date": "2026-11-18", "open": None,
             "source_id": tpex_1118, "trading_status": "not_traded"},
        ],
        "2026-11-19": [
            {"symbol": "6488.TWO", "trade_date": "2026-11-19", "open": None,
             "source_id": tpex_1119, "trading_status": "traded"},
        ],
    }

    class Reader:
        def trade_dates(self):
            return sorted(stored)

        def read_range(self, symbol, start, end, *, any_form=False, columns=None):
            return stored[start]

    monkeypatch.setattr(gmd, "_reader", lambda root: Reader())
    source = mvb.governed_official_open_source(root="/unused")

    path = tmp_path / "tpex-prefeed.json"
    books = MemberVirtualBooks(path)
    _mark(books, "6488.TPEX", "2026-11-17", 415.0, open_price=None)
    _mark(books, "6488.TPEX", "2026-11-18", 415.0, open_price=None)
    _mark(books, "6488.TPEX", "2026-11-19", 416.0, open_price=None)

    assert MemberVirtualBooks(path, official_open_source=source).complete_official_opens() == 1
    [summary] = MemberVirtualBooks(path).snapshot()
    assert summary["official_open"]["completed"] == 1
    assert summary["official_open"]["no_official_open"] == [{
        "symbol": "6488.TPEX",
        "event_time": "2026-11-18T05:30:00Z",
        "reason": "not_traded",
        "source_ref": f"daily_bars:2026-11-18:{tpex_1118}",
    }]
    assert summary["fills"][0]["no_official_open_reason"] == "not_traded"
    assert summary["official_open"]["unresolved"] == [{
        "symbol": "6488.TPEX",
        "event_time": "2026-11-19T05:30:00Z",
        "session": "2026-11-19",
    }]


# --- corporate action adjustment (PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202) ---


def test_member_virtual_book_0050_split_adjusts_units_and_marks_without_return_jump(tmp_path):
    from services.execution.lean_runtime.member_virtual_book import (
        gate_basis_metrics,
        governed_corporate_action_source,
    )
    from services.source_ingestion.corporate_action_reader import DATASET, action_id, persist_verified_actions

    ca_root = tmp_path / "market_data_store"
    split_0050 = {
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
    persist_verified_actions(ca_root, [split_0050])

    path = tmp_path / "persona-0050.json"
    books = MemberVirtualBooks(
        path,
        corporate_action_source=governed_corporate_action_source(root=ca_root),
    )
    _mark(books, "0050.TW", "2025-06-09", 185.0, direction="LONG", open_price=184.0)
    _mark(books, "0050.TW", "2025-06-10", 188.65, direction="LONG", open_price=186.0)
    [summary] = _mark(books, "0050.TW", "2025-06-18", 47.57, direction="LONG", open_price=47.16)

    # Across the ex-date (2025-06-10 -> 2025-06-18), return is ~+0.87%, NOT -74.8%!
    assert len(summary["returns"]) == 2
    assert summary["returns"][0] == _pytest.approx(188.65 / 186.0 - 1.0, rel=1e-9)
    assert summary["returns"][1] == _pytest.approx(47.57 / 47.16 - 1.0, rel=1e-9)
    assert abs(summary["returns"][1]) < 0.02
    assert summary["underlyings"][0]["units_factor"] == _pytest.approx(4.0)
    assert [a["action_id"] for a in summary["corporate_actions"]] == [split_0050["action_id"]]

    # Second application is a no-op.
    assert books.apply_corporate_actions([split_0050]) == 0

    # Gate basis replay scales held shares x4 across the split without a crash.
    gate, reason = gate_basis_metrics(list(books.books.values()), order_quantity=100)
    assert reason is None and gate is not None
    assert gate["max_drawdown"] < 0.02

    # Re-observing an existing bar still succeeds (_same_mark unaffected).
    _mark(books, "0050.TW", "2025-06-18", 47.57, direction="LONG", open_price=47.16)


def test_member_virtual_book_reverse_split_capital_reduction_and_cash_dividend_unadjusted(tmp_path):
    from services.source_ingestion.corporate_action_reader import DATASET, action_id

    cap_red = {
        "dataset": DATASET,
        "action_id": action_id("TWSE", "2371", "capital_reduction", "2025-06-23"),
        "venue": "TWSE",
        "symbol": "2371",
        "action_type": "capital_reduction",
        "effective_date": "2025-06-23",
        "previous_close": 100.0,
        "reference_price": 122.5,
        "quantity_factor": 0.8,
        "price_factor": 1.225,
        "capital_return": 2.0,
        "adjustment_eligible": True,
        "available_time": "2025-06-10T10:00:00Z",
    }
    cash_div = {
        "dataset": DATASET,
        "action_id": action_id("TWSE", "2317", "cash_dividend", "2025-07-30"),
        "venue": "TWSE",
        "symbol": "2317",
        "action_type": "cash_dividend",
        "effective_date": "2025-07-30",
        "previous_close": 200.0,
        "reference_price": 195.0,
        "quantity_factor": 1.0,
        "price_factor": 1.0,
        "cash_dividend": 5.0,
        "adjustment_eligible": False,
        "available_time": "2025-07-29T10:00:00Z",
    }
    books = MemberVirtualBooks(tmp_path / "p.json")
    _mark(books, "2371.TW", "2025-06-09", 99.0, direction="LONG", open_price=98.0)
    _mark(books, "2371.TW", "2025-06-10", 100.0, direction="LONG", open_price=99.5)
    _mark(books, "2371.TW", "2025-06-23", 122.5, direction="LONG", open_price=122.5)
    assert books.apply_corporate_actions([cap_red]) == 1
    [cap_summary] = books.snapshot()
    assert cap_summary["returns"][1] == _pytest.approx(0.0, abs=1e-9)
    assert cap_summary["underlyings"][0]["units_factor"] == _pytest.approx(0.8)

    books_cd = MemberVirtualBooks(tmp_path / "cd.json")
    _mark(books_cd, "2317.TW", "2025-07-29", 200.0, direction="LONG", open_price=199.0)
    _mark(books_cd, "2317.TW", "2025-07-30", 195.0, direction="LONG", open_price=195.0)
    assert books_cd.apply_corporate_actions([cash_div]) == 0
    [cd_summary] = books_cd.snapshot()
    assert "corporate_actions" not in cd_summary
    assert cd_summary["returns"][0] == _pytest.approx(0.0, abs=1e-9)


def test_member_virtual_book_truncated_reverse_split_00632r_exact_ratio(tmp_path):
    from services.execution.lean_runtime.member_virtual_book import gate_basis_metrics
    from services.source_ingestion.corporate_action_reader import DATASET, action_id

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
    books = MemberVirtualBooks(tmp_path / "00632r.json")
    _mark(books, "00632R.TW", "2024-12-02", 3.25, direction="LONG", open_price=3.24)
    _mark(books, "00632R.TW", "2024-12-03", 3.28, direction="LONG", open_price=3.26)
    _mark(books, "00632R.TW", "2024-12-11", 23.00, direction="FLAT", open_price=22.96)
    assert books.apply_corporate_actions([rev_00632r]) == 1
    [summary] = books.snapshot()
    assert summary["underlyings"][0]["units_factor"] == _pytest.approx(1.0 / 7.0, rel=1e-12)
    assert summary["returns"][1] == _pytest.approx(23.00 / 22.96 - 1.0, rel=1e-9)
    assert abs(summary["returns"][1]) < 0.01

    # Gate basis replay with 7000 shares converts cleanly to 1000 shares without a spurious fractional cash jump.
    gate, reason = gate_basis_metrics(list(books.books.values()), order_quantity=7000)
    assert reason is None and gate is not None
    assert gate["max_drawdown"] < 0.01




# --- decision mark open lineage (PAPER-DECISION-MARK-SESSION-OPEN-R1-20261209) ---------------------------
def _pmark(books, day, close, open_price=None, open_source=None, direction="LONG", symbol="2330.TW"):
    member = {"artifact_id": "a", "version": "1.0.0", "checksum": "sha256:member", "virtual_only": True,
              "view": {"direction": direction, "strength": 1}}
    return books.observe(binding_id="b", envelope_checksum="e", symbol=symbol,
                         event_time=f"{day}T05:30:00Z", price=close, open_price=open_price,
                         open_source=open_source, source_ref="collector-close",
                         members={"m": member}, bar_frequency="1d")


def _rows(path):
    [book] = _stored(path)["books"].values()
    return book


def test_provisional_open_fills_at_observe_and_is_replaced_by_official_in_one_pass(tmp_path):
    path = tmp_path / "p.json"
    source = _OfficialOpens()
    books = MemberVirtualBooks(path, official_open_source=source)
    _pmark(books, "2026-12-08", 100.0, 99.0, "collector_provisional")
    [summary] = _pmark(books, "2026-12-09", 110.0, 101.0, "collector_provisional")
    assert [f["price"] for f in summary["fills"]] == [101.0]  # filled without waiting a day
    book = _rows(path)
    assert [(r["open"], r["open_source"]) for r in book["observations"]] == \
        [(99.0, "collector_provisional"), (101.0, "collector_provisional")]
    # never completed nor compared while provisional
    assert "completed" not in book.get("official_open", {}) and "open_mismatch" not in book.get("official_open", {})
    source.official("2330.TW", "2026-12-08", 99.0)
    source.official("2330.TW", "2026-12-09", 102.0)
    assert MemberVirtualBooks(path, official_open_source=source).complete_official_opens() == 2
    book = _rows(path)
    assert [(r["open"], r["open_source"]) for r in book["observations"]] == [(99.0, "official"), (102.0, "official")]
    record = book["official_open"]
    assert record["latest_official_bar"] == "2026-12-09"
    assert record["provisional_replaced"]["2026-12-09T05:30:00Z"]["collector_open"] == 101.0
    assert record["provisional_replaced"]["2026-12-09T05:30:00Z"]["official_open"] == 102.0
    assert "open_mismatch" not in record and "completed" not in record
    [summary] = MemberVirtualBooks(path).snapshot()
    assert [f["price"] for f in summary["fills"]] == [102.0]  # fill recomputed with the watermark
    assert summary["open_mismatch"] == [] and len(summary["official_open"]["provisional_replaced"]) == 2
    assert summary["official_open"]["unresolved"] == []


def test_provisional_row_is_revisited_after_a_pass_without_the_official_bar(tmp_path):
    path = tmp_path / "p.json"
    source = _OfficialOpens()
    books = MemberVirtualBooks(path, official_open_source=source)
    _pmark(books, "2026-12-08", 100.0, 99.0, "collector_provisional")
    assert books.complete_official_opens() == 0
    assert books.complete_official_opens() == 0
    assert [c[1] for c in source.calls].count(["2026-12-08"]) >= 2  # asked on every pass
    source.official("2330.TW", "2026-12-08", 98.0)
    assert MemberVirtualBooks(path, official_open_source=source).complete_official_opens() == 1
    assert _rows(path)["observations"][0]["open"] == 98.0


def test_replacement_changes_max_drawdown_and_official_row_is_never_overwritten(tmp_path):
    path = tmp_path / "p.json"
    source = _OfficialOpens()
    books = MemberVirtualBooks(path, official_open_source=source)
    _pmark(books, "2026-12-08", 100.0, 100.0, "collector_provisional")
    _pmark(books, "2026-12-09", 100.0, 100.0, "collector_provisional")
    [before] = _pmark(books, "2026-12-10", 80.0, 100.0, "collector_provisional")
    source.official("2330.TW", "2026-12-08", 100.0)
    source.official("2330.TW", "2026-12-09", 90.0)
    source.official("2330.TW", "2026-12-10", 120.0)
    books = MemberVirtualBooks(path, official_open_source=source)
    books.complete_official_opens()
    [after] = books.snapshot()
    assert after["max_drawdown"] != before["max_drawdown"] and after["max_drawdown"] > 0
    assert after["total_return"] != before["total_return"]
    # an official open is never overwritten, a differing one is an open_mismatch
    _pmark(books, "2026-12-11", 100.0, 100.0, "official")
    source.official("2330.TW", "2026-12-11", 105.0)
    books.complete_official_opens()
    book = _rows(path)
    assert book["observations"][-1]["open"] == 100.0
    assert book["official_open"]["open_mismatch"]["2026-12-11T05:30:00Z"]["official_open"] == 105.0
    assert "2026-12-11T05:30:00Z" not in book["official_open"]["provisional_replaced"]


def test_provisional_row_older_than_latest_official_bar_is_unresolved(tmp_path):
    path = tmp_path / "p.json"
    source = _OfficialOpens()
    books = MemberVirtualBooks(path, official_open_source=source)
    _pmark(books, "2026-12-08", 100.0, 99.0, "collector_provisional")
    _pmark(books, "2026-12-09", 100.0, 99.0, "collector_provisional")
    source.official("2330.TW", "2026-12-09", 99.5)  # 12-08 has no official row; the watermark moves past it
    books.complete_official_opens()
    [summary] = books.snapshot()
    assert [(u["session"], u["reason"]) for u in summary["official_open"]["unresolved"]] == \
        [("2026-12-08", "provisional_open_not_confirmed")]
    assert _rows(path)["observations"][0]["open_source"] == "collector_provisional"


def test_legacy_rows_without_open_source_keep_todays_behaviour(tmp_path):
    path = tmp_path / "p.json"
    source = _OfficialOpens()
    books = MemberVirtualBooks(path, official_open_source=source)
    _pmark(books, "2026-12-08", 100.0)
    _pmark(books, "2026-12-09", 100.0, 99.0)  # recorded open without a source: compared, not replaced
    source.official("2330.TW", "2026-12-08", 98.0)
    source.official("2330.TW", "2026-12-09", 97.0)
    MemberVirtualBooks(path, official_open_source=source).complete_official_opens()
    book = _rows(path)
    assert [r["open"] for r in book["observations"]] == [98.0, 99.0]
    assert all("open_source" not in r for r in book["observations"])
    assert list(book["official_open"]["completed"]) == ["2026-12-08T05:30:00Z"]
    assert "2026-12-09T05:30:00Z" in book["official_open"]["open_mismatch"]
    assert "provisional_replaced" not in book["official_open"]


def test_reobserving_a_replaced_mark_with_its_provisional_open_is_the_same_mark(tmp_path):
    path = tmp_path / "p.json"
    source = _OfficialOpens()
    books = MemberVirtualBooks(path, official_open_source=source)
    _pmark(books, "2026-12-09", 100.0, 99.0, "collector_provisional")
    source.official("2330.TW", "2026-12-09", 98.0)
    books.complete_official_opens()
    _pmark(books, "2026-12-09", 100.0, 99.0, "collector_provisional")
    assert _rows(path)["observations"][0]["open"] == 98.0
