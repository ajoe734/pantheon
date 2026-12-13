"""The runtime publishes the saved paper book (revision, rows, lineage, turnover)."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from services.execution.lean_runtime import paper_runtime as pr
from services.execution.lean_runtime.paper_runtime import (
    LEDGER_BOOK_ROW_LIMIT,
    PaperExecutionAlgorithm,
    PaperRuntimeService,
    ledger_book_from_state,
    paper_account_identity,
)
from services.execution.lean_runtime import test_paper_runtime as _tpr

SYM = "2330.TW"
OPEN_S = "2026-11-30T09:00:00+08:00"
COMMIT = "2026-11-30T23:38:21Z"
FUT = "ssf:QFF:202611"
BOOK_KEYS = ("initial_cash", "cash", "fill_count", "ledger_revision", "realized_pnl", "total_costs",
             "positions", "binding_lineage", "turnover_by_session", "unavailable_reason")


def _service(algo):
    svc = PaperRuntimeService.__new__(PaperRuntimeService)
    svc._algo = algo
    svc._performance_state_restore_error = None
    return svc


def _disk_book(path):
    saved = json.loads(Path(path).read_text(encoding="utf-8"))
    return {**ledger_book_from_state(saved), "ledger_revision": saved.get("ledger_revision")}


def _buy(algo, qty, price=100.0, *, as_of=OPEN_S, filled_at=COMMIT, market=True, ref=None, symbol=SYM):
    prev = algo.Portfolio[symbol].Quantity if symbol in algo.Portfolio else 0.0
    algo._commit_fill(
        symbol, next_quantity=prev + qty, next_cash=algo._cash - qty * price, execution_price=price,
        price_as_of=as_of, filled_at=filled_at, is_market=market, trade_session_price_as_of=ref,
    )


def _future(algo, side, price, trade_date="2026-11-12"):
    algo._commit_futures_fill(
        symbol=SYM, underlying="2330", instrument_id=FUT, contract="QFF", contract_month="202611",
        multiplier=100.0, signed_fill_qty=1.0 if side == "buy" else -1.0, fill_price=price,
        price_as_of="2026-11-11T05:30:00Z", price_source="test")


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "book.json"

    def algo(self, **kw):
        a = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=self.path, **kw)
        a._ensure_starting_cash()
        a._ledger_started_at = "2026-11-01T00:00:00Z"
        a.BindPerformanceBinding("rb-1")
        return a


class PublishedBookIsThePersistedBook(_Base):
    def test_facts_keys_rows_and_sort(self):
        a = self.algo()
        svc = _service(a)
        _buy(a, 6)
        facts = svc._account_facts()
        self.assertEqual(set(facts), set(BOOK_KEYS))
        row = facts["positions"][0]
        self.assertEqual(set(row), set(pr._LEDGER_BOOK_ROW_KEYS))
        self.assertEqual((row["instrument_id"], row["quantity"], row["status"]), ("eq:2330", 6.0, "open"))
        self.assertEqual(facts, {**_disk_book(self.path), "unavailable_reason": None})
        self.assertIsNone(facts["binding_lineage"])
        self.assertEqual(facts["turnover_by_session"], {"2026-11-30": 600.0})

    def test_rows_sorted_by_underlying_then_instrument(self):
        state = {"instrument_positions": [
            {"normalised_underlying": "2330", "instrument_id": "ssf:QFF:202611", "status": "open"},
            {"normalised_underlying": "2317", "instrument_id": "eq:2317", "status": "open"},
            {"normalised_underlying": "2330", "instrument_id": "eq:2330", "status": "settlement_pending"},
            {"normalised_underlying": "2330", "instrument_id": "eq:9", "status": "closed"},
        ]}
        got = [r["instrument_id"] for r in ledger_book_from_state(state)["positions"]]
        self.assertEqual(got, ["eq:2317", "eq:2330", "ssf:QFF:202611"])

    def test_facts_never_show_unsaved_values_at_any_event(self):
        """Every event of fill, futures, expiry settlement and corporate action sees the saved book."""
        seen = []

        def sink(event):
            if self.path.exists():
                facts = svc._account_facts()
                seen.append((event.event_type, facts["cash"], facts["ledger_revision"]))
                disk = _disk_book(self.path)
                self.assertEqual({k: facts[k] for k in disk if k != "unavailable_reason"},
                                 {k: v for k, v in disk.items() if k != "unavailable_reason"},
                                 event.event_type)

        from services.execution.lean_runtime.instrument_candidates import governed_twse_holidays
        a = self.algo(event_sink=sink, in_process_broker=True, holidays=governed_twse_holidays("2026-11-18"),
                      persona_binding_id="rb-1")
        svc = _service(a)
        writes = []
        real_write = pr.atomic_write_text

        def checked_write(path, text):
            # The in-memory book already changed here; the published one must still be the saved one.
            facts = svc._account_facts()
            disk = _disk_book(path)
            writes.append(facts["ledger_revision"])
            self.assertEqual({k: facts[k] for k in disk if k != "unavailable_reason"},
                             {k: v for k, v in disk.items() if k != "unavailable_reason"})
            real_write(path, text)

        patcher = mock.patch.object(pr, "atomic_write_text", checked_write)
        patcher.start()
        self.addCleanup(patcher.stop)
        _buy(a, 100, price=100.0, as_of="2026-11-02T01:00:00Z", filled_at="2026-11-02T05:00:00Z")
        _future(a, "sell", 2247.0)
        a.MarkFuturesSession("2026-11-16", {FUT: 2230.0})
        a.SettleExpiringFutures("2026-11-18", final_settlement_source=None)  # settlement_pending, no event
        self.assertEqual(a.get_instrument_position(FUT)["status"], "settlement_pending")
        self.assertEqual(svc._account_facts()["positions"][-1]["status"], "settlement_pending")
        a.SettleExpiringFutures("2026-11-18", final_settlement_source=[{
            "Date": "20261118", "ContractCode": "QFF", "SettlementMonth": "202611", "SettlementPrice": "2215.40"}])
        a.ApplyCorporateAction({
            "action_id": "ca-1", "venue": "TWSE", "symbol": "2330", "action_type": "split",
            "effective_date": "2026-11-20", "quantity_factor": 1.5, "quantity_factor_numerator": 3,
            "quantity_factor_denominator": 2, "price_factor": 2 / 3, "reference_price": 66.0,
            "adjustment_eligible": True}, as_of_session="2026-11-20")
        self.assertGreater(len(seen), 1)
        self.assertGreater(len(writes), 6)
        facts = svc._account_facts()
        self.assertEqual(facts["positions"][0]["quantity"], 150.0)
        self.assertEqual(facts, {**_disk_book(self.path), "unavailable_reason": None})

    def test_forced_liquidation_cash_change_is_never_visible_before_it_is_saved(self):
        """paper_forced_liquidation changes cash and publishes its event before the final persist."""
        seen = {}

        def sink(event):
            if event.event_type == "paper_forced_liquidation":
                seen["event"] = svc._account_facts()
                seen["event_disk"] = _disk_book(self.path)
                seen["event_live_cash"] = a._cash

        a = self.algo(event_sink=sink, in_process_broker=True, futures_costs_enabled=False)
        a._cash = a._initial_cash = 40_000.0
        svc = _service(a)
        real_write = pr.atomic_write_text
        writes = []

        def checked_write(path, text):
            facts = svc._account_facts()
            disk = _disk_book(path)
            writes.append(facts["ledger_revision"])
            self.assertEqual({k: facts[k] for k in disk if k != "unavailable_reason"},
                             {k: v for k, v in disk.items() if k != "unavailable_reason"})
            real_write(path, text)

        _future(a, "buy", 2247.0)
        a.MarkFuturesSession("2026-11-09", {FUT: 1940.0})  # margin call
        before = svc._account_facts()
        self.assertEqual(before, {**_disk_book(self.path), "unavailable_reason": None})
        patcher = mock.patch.object(pr, "atomic_write_text", checked_write)
        patcher.start()
        self.addCleanup(patcher.stop)
        a.MarkFuturesSession("2026-11-10", {FUT: 1935.0})  # forced liquidation
        self.assertIn("event", seen)
        # at the event the in-memory book is already liquidated, the published one is still the saved one
        self.assertNotEqual(seen["event_live_cash"], seen["event"]["cash"])
        self.assertEqual(seen["event"]["cash"], before["cash"])
        self.assertEqual(seen["event"]["positions"], before["positions"])
        self.assertEqual(seen["event"]["ledger_revision"], seen["event_disk"]["ledger_revision"])
        after = svc._account_facts()
        self.assertEqual(after["positions"], [])
        self.assertEqual(after["cash"], a._cash)
        self.assertGreater(after["ledger_revision"], before["ledger_revision"])
        self.assertEqual(after, {**_disk_book(self.path), "unavailable_reason": None})

    def test_failed_persist_keeps_old_book_and_refuses(self):
        a = self.algo()
        svc = _service(a)
        _buy(a, 6)
        before = svc._account_facts()
        with mock.patch.object(pr, "atomic_write_text", side_effect=OSError("/secret/path disk full")):
            with self.assertRaises(RuntimeError):
                _buy(a, 4)
            self.assertEqual(a.published_ledger_book()["cash"], before["cash"])
            refused = svc._account_facts()
        self.assertEqual(refused["unavailable_reason"], "paper_ledger_persist_error")
        self.assertNotIn("secret", json.dumps(refused))
        self.assertTrue(all(refused[k] is None for k in BOOK_KEYS if k != "unavailable_reason"))
        self.assertEqual(a.performance_ledger()["fill_count"], 1)  # live state rolled back
        self.assertEqual(a._turnover_by_session, {"2026-11-30": 600.0})
        _buy(a, 4)
        self.assertEqual(svc._account_facts()["turnover_by_session"], {"2026-11-30": 1000.0})
        self.assertGreater(svc._account_facts()["ledger_revision"], before["ledger_revision"])


class RevisionRule(_Base):
    def test_rises_on_book_changes_and_not_on_marks_or_window(self):
        a = self.algo()
        svc = _service(a)
        revs = [svc._account_facts()["ledger_revision"]]
        _buy(a, 6)
        revs.append(svc._account_facts()["ledger_revision"])
        _buy(a, -2, price=110.0)
        revs.append(svc._account_facts()["ledger_revision"])
        self.assertEqual(revs, sorted(set(revs)))
        a._performance_window_state = {"x": 1}
        a._persist_state()
        self.assertEqual(svc._account_facts()["ledger_revision"], revs[-1])

    def test_100_marks_keep_revision_and_both_digests(self):
        a = self.algo(in_process_broker=True, persona_binding_id="rb-1")
        svc = _service(a)
        _buy(a, 6)
        _future(a, "buy", 2247.0)
        first = svc._account_facts()
        self.assertEqual(len(first["positions"]), 2)

        def digests():
            state = {"account_facts": svc._account_facts()}
            return pr._state_change_digest(state), pr._state_structural_digest(state)

        base = digests()
        for n in range(100):
            a.SetSecurityPrice(SYM, 100.0 + n, as_of=f"2026-12-01T01:{n % 60:02d}:00Z", source="t", authoritative=True)
            a.SetSecurityPrice(FUT, 2200.0 + n, as_of=f"2026-12-01T01:{n % 60:02d}:00Z", source="t", authoritative=True)
            a._persist_state()
            self.assertEqual(digests(), base)
        self.assertNotEqual(a.get_instrument_position(FUT)["mark_price"], 2247.0)
        self.assertEqual(svc._account_facts(), first)

    def test_restart_and_old_file_without_revision(self):
        a = self.algo()
        _buy(a, 6)
        rev = a.published_ledger_book()["ledger_revision"]
        b = self.algo()
        self.assertEqual(b.published_ledger_book()["ledger_revision"], rev)
        self.assertEqual(b._turnover_by_session, {"2026-11-30": 600.0})
        _buy(b, 1)
        self.assertGreater(b.published_ledger_book()["ledger_revision"], rev)
        saved = json.loads(self.path.read_text())
        saved.pop("ledger_revision"), saved.pop("turnover_by_session")
        self.path.write_text(json.dumps(saved))
        c = PaperExecutionAlgorithm(state_path=self.path)
        self.assertIsNone(c.published_ledger_book())
        self.assertIsNone(c._turnover_by_session)
        self.assertEqual(_service(c)._account_facts()["unavailable_reason"], "paper_ledger_book_unsaved")
        c.BindPerformanceBinding("rb-1")
        self.assertTrue(c._persist_state())
        self.assertIsInstance(c.published_ledger_book()["ledger_revision"], int)
        self.assertIsNone(c.published_ledger_book()["turnover_by_session"])
        self.assertNotIn("turnover_by_session", json.loads(self.path.read_text()))

    def test_revision_floor_is_wall_clock_ms(self):
        with mock.patch.object(pr.time, "time", return_value=5_000_000.0):
            a = self.algo()
            self.assertEqual(a.published_ledger_book()["ledger_revision"], 5_000_000_000)
            _buy(a, 1)
        self.assertEqual(a.published_ledger_book()["ledger_revision"], 5_000_000_001)
        with mock.patch.object(pr.time, "time", return_value=1.0):
            _buy(a, 1)
        self.assertEqual(a.published_ledger_book()["ledger_revision"], 5_000_000_002)


class Refusal(_Base):
    def test_each_refusal_source_is_a_fixed_code(self):
        a = self.algo()
        _buy(a, 6)
        svc = _service(a)
        codes = set()

        def refused(expected):
            facts = svc._account_facts()
            self.assertTrue(all(facts[k] is None for k in BOOK_KEYS if k != "unavailable_reason"), facts)
            self.assertIsNone(facts["positions"])
            self.assertEqual(facts["unavailable_reason"], expected)
            self.assertNotRegex(json.dumps(facts), r"Error|/tmp|Traceback")
            codes.add(facts["unavailable_reason"])

        a._state_load_error = "ValueError: /tmp/x/book.json bad"
        refused("paper_ledger_load_error")
        a._state_load_error = "ValueError: paper_account_ledger_metadata_invalid"
        refused("paper_account_ledger_metadata_invalid")
        a._state_load_error = None
        a._state_binding_error = "performance ledger binding mismatch: state=a runtime=b"
        refused("paper_ledger_binding_error")
        a._state_binding_error = "paper_account_ledger_lineage_mismatch"
        refused("paper_account_ledger_lineage_mismatch")
        a._state_binding_error = None
        a._state_error = "OSError: [Errno 28] /var/x"
        refused("paper_ledger_persist_error")
        a._state_error = None
        svc._performance_state_restore_error = "RuntimeError: boom"
        refused("paper_ledger_restore_error")
        svc._performance_state_restore_error = None
        self.assertIsNone(svc._account_facts()["unavailable_reason"])
        self.assertEqual(len(codes), 6)

    def test_row_limit_gives_null_positions_not_a_short_list(self):
        def rows(n):
            return {"cash": 1.0, "instrument_positions": [
                {"normalised_underlying": f"{i:05d}", "instrument_id": f"eq:{i}", "status": "open"} for i in range(n)]}
        ok = ledger_book_from_state(rows(LEDGER_BOOK_ROW_LIMIT))
        self.assertEqual(len(ok["positions"]), 200)
        over = ledger_book_from_state(rows(LEDGER_BOOK_ROW_LIMIT + 1))
        self.assertIsNone(over["positions"])
        self.assertEqual(over["unavailable_reason"], "paper_account_position_row_limit")
        self.assertEqual(over["cash"], 1.0)

    def test_lineage_limit(self):
        ids = [f"b{i}" for i in range(1000)]
        self.assertEqual(ledger_book_from_state({"binding_lineage": ids})["binding_lineage"], ids)
        got = ledger_book_from_state({"binding_lineage": ids + ["x"], "cash": 2.0})
        self.assertIsNone(got["binding_lineage"])
        self.assertEqual(got["cash"], 2.0)


class TurnoverSessions(_Base):
    def test_recorded_fill_of_2330_x6_is_session_of_its_price(self):
        a = self.algo()
        _buy(a, 6, price=2000.0, as_of=OPEN_S, filled_at=COMMIT)
        self.assertEqual(a._turnover_by_session, {"2026-11-30": 12000.0})

    def test_limit_and_market_sessions_with_and_without_reference(self):
        a = self.algo()
        # limit: fill time wins, also with a market_price_as_of reference
        _buy(a, 1, price=10.0, as_of="2026-12-01T05:00:00Z", filled_at="2026-12-01T05:00:00Z", market=False,
             ref="2026-11-27T01:00:00Z")
        _buy(a, 1, price=10.0, as_of="2026-12-02T05:00:00Z", filled_at="2026-12-02T05:00:00Z", market=False)
        # market: the reference date wins; without it the fill time
        _buy(a, 1, price=10.0, as_of="2026-12-03T01:00:00Z", filled_at="2026-12-03T23:40:00Z")
        _buy(a, 1, price=10.0, as_of=None, filled_at="2026-12-04T05:00:00Z")
        self.assertEqual(sorted(a._turnover_by_session),
                         ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])

    def test_live_and_replay_agree_and_closed_segment_counts(self):
        bindings = _tpr.PaperAccountCarryTest.native_bindings()
        identity = paper_account_identity(bindings[-1])
        base = {k: v for k, v in identity.items() if k != "deployment_mode"}

        def ev(eid, bid, qty, created, count, extra=None):
            return {"event_id": eid, "event_type": "paper_fill_simulated", "created_at": created, **base,
                    "binding_id": bid, "runtime_binding_id": bid, "deployment_stage": "paper",
                    "metrics": {"fill_quantity": qty, "fill_price": 100.0},
                    "metadata": {"symbol": SYM, "kind": "cash_share", "ledger_committed": True,
                                 "ledger_fill_count": count, "fee": 0.0, "tax": 0.0, "paper_account": identity,
                                 "ledger_initial_cash": 1_000_000.0, **(extra or {})}}
        events = [ev("e1", "new", 6, COMMIT, 1, {"market_price_as_of": OPEN_S, "order_type": "market"}),
                  ev("e2", "new", 2, "2026-12-02T05:00:00Z", 2, {"order_type": "limit",
                                                                 "market_price_as_of": "2026-11-27T01:00:00Z"})]
        rep = PaperExecutionAlgorithm._replay_account_fills(identity, ["old", "new"], events, 1_000_000.0)
        live = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
        live._ensure_starting_cash()
        _buy(live, 6, price=100.0)
        _buy(live, 2, price=100.0, as_of="2026-12-02T05:00:00Z", filled_at="2026-12-02T05:00:00Z", market=False,
             ref="2026-11-27T01:00:00Z")
        self.assertEqual(rep._turnover_by_session, live._turnover_by_session)
        self.assertEqual(rep._turnover_by_session, {"2026-11-30": 600.0, "2026-12-02": 200.0})

    def test_verified_closed_segment_turnover_is_counted_from_its_events(self):
        bindings = _tpr.PaperAccountCarryTest.native_bindings()
        identity = paper_account_identity(bindings[-1])
        base = {k: v for k, v in identity.items() if k != "deployment_mode"}

        def ev(eid, bid, qty, price, created, count, cash, as_of, legacy):
            meta = {"symbol": SYM, "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": count,
                    "ledger_cash": cash, "paper_account": identity, "ledger_initial_cash": 1_000_000.0,
                    "order_type": "market", "market_price_as_of": as_of}
            if not legacy:
                meta.update(fee=0.0, tax=0.0)
            return {"event_id": eid, "event_type": "paper_fill_simulated", "created_at": created, **base,
                    "binding_id": bid, "runtime_binding_id": bid, "deployment_stage": "paper",
                    "metrics": {"fill_quantity": qty, "fill_price": price}, "metadata": meta}

        old = bindings[0]["binding_id"]
        new = bindings[-1]["binding_id"]
        ids = [b["binding_id"] for b in bindings]
        events = [
            ev("o1", old, 6, 100.0, COMMIT, 1, 999_400.0, OPEN_S, True),
            ev("o2", old, -6, 110.0, "2026-12-01T23:38:21Z", 2, 1_000_060.0, "2026-12-02T09:00:00+08:00", True),
            ev("n1", new, 1, 100.0, "2026-12-03T05:00:00Z", 3, 999_960.0, "2026-12-03T09:00:00+08:00", False),
        ]
        snapshot = {"event_id": "snap", "event_type": "pnl_snapshot", "created_at": "2026-12-02T00:00:00Z", **base,
                    "binding_id": old, "runtime_binding_id": old, "deployment_stage": "paper",
                    "metrics": {"fill_count": 2, "open_position_count": 0, "initial_cash": 1_000_000.0,
                                "cash": 1_000_060.0}, "metadata": {}}
        rep = PaperExecutionAlgorithm._replay_account_fills(
            identity, ids, events, 1_000_000.0, pnl_snapshots={old: snapshot})
        self.assertEqual(rep._verified_closed_segments, [old])
        # the closed segment fills are not committed one by one; their turnover comes from the same events
        self.assertEqual(rep._turnover_by_session, {"2026-11-30": 600.0, "2026-12-02": 660.0, "2026-12-03": 100.0})

    def test_keeps_newest_30_sessions(self):
        a = self.algo()
        for day in range(1, 41):
            stamp = f"2026-10-{day:02d}T05:00:00Z" if day <= 31 else f"2026-11-{day - 31:02d}T05:00:00Z"
            _buy(a, 1, price=1.0, as_of=stamp, filled_at=stamp)
        got = sorted(a._turnover_by_session)
        self.assertEqual(len(got), 30)
        self.assertEqual((got[0], got[-1]), ("2026-10-11", "2026-11-09"))
        self.assertEqual(json.loads(self.path.read_text())["turnover_by_session"], a._turnover_by_session)

    def test_forced_liquidation_and_settlement_are_not_turnover(self):
        a = self.algo(in_process_broker=True, persona_binding_id="rb-1")
        _future(a, "sell", 2247.0)
        self.assertEqual(sum(a._turnover_by_session.values()), 224700.0)
        a.SettleExpiringFutures("2026-11-18", final_settlement_source=None)
        self.assertEqual(sum(a._turnover_by_session.values()), 224700.0)


class BindAndRebuild(_Base):
    def _history(self, bindings, count=2):
        identity = paper_account_identity(bindings[-1])
        base = {k: v for k, v in identity.items() if k != "deployment_mode"}
        events = []
        for n in range(1, count + 1):
            bid = "old" if n == 1 else "new"
            events.append({
                "event_id": f"e{n}", "event_type": "paper_fill_simulated",
                "created_at": f"2026-12-0{n}T05:00:00Z", **base, "binding_id": bid, "runtime_binding_id": bid,
                "deployment_stage": "paper", "metrics": {"fill_quantity": 6.0, "fill_price": 100.0},
                "metadata": {"symbol": SYM, "kind": "cash_share", "ledger_committed": True,
                             "ledger_fill_count": n, "fee": 0.0, "tax": 0.0, "paper_account": identity,
                             "ledger_initial_cash": 1_000_000.0, "order_type": "market",
                             "market_price_as_of": f"2026-12-0{n}T01:00:00Z"}})
        return {"complete": True, "initial_cash": 1_000_000.0, "events": events}

    def test_rebuild_adoption_fill_in_and_lineage(self):
        bindings = _tpr.PaperAccountCarryTest.native_bindings()
        history = self._history(bindings)
        a = PaperExecutionAlgorithm(state_path=self.path)
        self.assertTrue(a.BindPerformanceAccount(bindings[-1], bindings, history=history))
        first = a.published_ledger_book()
        self.assertEqual(first["binding_lineage"], ["old", "new"])
        self.assertEqual(first["turnover_by_session"], {"2026-12-01": 600.0, "2026-12-02": 600.0})
        self.assertEqual(first["positions"][0]["quantity"], 12.0)
        # lost file rebuilt from history: the revision keeps rising
        self.path.unlink()
        time.sleep(0.005)  # the rebuilt revision comes from the clock: be sure it is a later millisecond
        b = PaperExecutionAlgorithm(state_path=self.path)
        self.assertTrue(b.BindPerformanceAccount(bindings[-1], bindings, history=history))
        self.assertGreater(b.published_ledger_book()["ledger_revision"], first["ledger_revision"])
        # behind file is rebuilt too, from the revision it had
        c = PaperExecutionAlgorithm(state_path=self.path)
        saved = json.loads(self.path.read_text())
        saved.pop("turnover_by_session")
        self.path.write_text(json.dumps(saved))
        d = PaperExecutionAlgorithm(state_path=self.path)
        self.assertIsNone(d._turnover_by_session)
        self.assertTrue(d.BindPerformanceAccount(bindings[-1], bindings, history=history))
        self.assertEqual(d.published_ledger_book()["turnover_by_session"], first["turnover_by_session"])
        self.assertGreater(d.published_ledger_book()["ledger_revision"], b.published_ledger_book()["ledger_revision"])
        self.assertEqual(c.published_ledger_book()["ledger_revision"], b.published_ledger_book()["ledger_revision"])

    def test_binding_replacement_adds_new_id_at_the_end_and_keeps_rows(self):
        bindings = _tpr.PaperAccountCarryTest.native_bindings()
        history = self._history(bindings)
        a = PaperExecutionAlgorithm(state_path=self.path)
        self.assertTrue(a.BindPerformanceAccount(bindings[0], bindings[:1], history={
            **history, "events": history["events"][:1]}))
        before = a.published_ledger_book()
        self.assertEqual(before["binding_lineage"], ["old"])
        b = PaperExecutionAlgorithm(state_path=self.path)
        self.assertTrue(b.BindPerformanceAccount(bindings[-1], bindings, history={
            **history, "events": history["events"][:1]}))
        after = b.published_ledger_book()
        self.assertEqual(after["binding_lineage"], ["old", "new"])
        self.assertGreater(after["ledger_revision"], before["ledger_revision"])
        self.assertEqual(after["positions"], before["positions"])
        self.assertEqual(after["turnover_by_session"], before["turnover_by_session"])


if __name__ == "__main__":
    unittest.main()
