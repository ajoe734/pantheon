"""Member virtual books date a decision on its own session and mark every trading session.

MEMBER-BOOK-DECISION-SESSION-MARKS-20261210.  The first test runs the real entry points: the producer
parks the daily decision of session D, releases it at the D+1 official open, and the runtime observes it
into the member book.  The others use the recorded hosted books of 2026-12-10
(``fixtures/member_book_sessions_20261210.json``).
"""
import json
from datetime import datetime
from pathlib import Path

import pytest

from services.execution.lean_runtime import member_virtual_book as mvb
from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks, next_open_net_returns
from services.execution.lean_runtime.paper_runtime import PaperRuntimeService
from services.execution.lean_runtime.paper_signal_producer import CurrentArtifactStrategy, PaperSignalProducer
from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
from services.execution.lean_runtime.test_current_artifact_signal import (
    _identity, _runtime_binding, _RuntimeManager, _Telemetry,
)
from services.execution.lean_runtime.test_expression_inputs import _pool, _summary
from services.execution.lean_runtime.test_portfolio_target_positions import (
    _artifact_with_expression_policy, cash_candidates, portfolio_binding, production_inputs,
)
from services.registry.portfolio_envelope import build_portfolio_envelope

FIXTURE = json.loads((Path(__file__).parent / "fixtures/member_book_sessions_20261210.json").read_text())


def _ref(day, symbol):
    return f"daily_bars:{day}:tw-official:twse_daily_quotes:TWSE:{symbol.split('.')[0]}:abc123"


class _Bars:
    """Governed daily bars with closes: ``prices[symbol][day] = {"open", "close"}``; ``through`` is the
    newest stored session."""

    serves_closes = True

    def __init__(self, prices, through="9999-12-31"):
        self.prices = {s: dict(days) for s, days in prices.items()}
        self.through = through
        self.calls = []

    def __call__(self, symbol, sessions):
        self.calls.append((symbol, list(sessions)))
        stored = {d: v for d, v in self.prices.get(symbol, {}).items() if d <= self.through}
        out = {}
        for day in sessions:
            if day not in stored:
                continue
            bar = stored[day]
            out[day] = {**bar, "source_ref": _ref(day, symbol)}
            if "open" not in bar:
                out[day]["no_official_open"] = "not_traded"
        return {"latest_official_bar": max(stored, default=None), "sessions": out}


def _stored(path):
    return json.loads(Path(path).read_text())["books"]


def _days(rows):
    return [mvb.mark_session(r["event_time"]) for r in rows]


# --- park, settle and observe through the real producer and runtime ------------------------------

# (open, close): every open differs from the previous close, so a shifted fill is visible.
SESSIONS = {"2026-11-13": (101.0, 110.0), "2026-11-16": (104.0, 112.0), "2026-11-17": (111.0, 113.0),
            "2026-11-18": (114.0, 116.0), "2026-11-19": (117.0, 119.0)}


def test_settled_decision_is_marked_on_its_decision_session_and_every_session_has_a_row(tmp_path):
    member = _artifact_with_expression_policy()
    member["parameters"]["symbols"] = ["2330.TW"]
    artifact = build_portfolio_envelope(artifact_id="one-member", strategy_id="one-member", version="1.0.0",
                                        members=[{"member_id": "m", "artifact": member, "risk_weight": 1.0}])
    artifact["expression_policy"]["parameters"]["notional_fraction_at_full_strength"] = .2
    binding = portfolio_binding(artifact)
    strategy = CurrentArtifactStrategy(expression_layer=True, expression_inputs=production_inputs(_summary()),
                                       candidates_builder=cash_candidates)
    store, telemetry = InMemoryPendingSignalStore(), _Telemetry()

    def official_open(symbol, session_date, now):
        if session_date not in SESSIONS:
            return []
        return [{"symbol": symbol, "bar_start": f"{session_date}T09:00:00+08:00", "bar_frequency": "1d",
                 "bar_availability_ts": f"{session_date}T16:00:00+08:00", "open": SESSIONS[session_date][0]}]

    producer = PaperSignalProducer(lambda _: store, strategy, daily_bar_reader=official_open)
    service = PaperRuntimeService(store=store, identity=_identity(binding),
        runtime_manager_client=_RuntimeManager(_runtime_binding(binding)), telemetry_emitter=telemetry,
        lifecycle_outbox_path=tmp_path / "lifecycle.json", capital_pool_reader=lambda _: _pool())
    service._algo._in_process_broker = True
    bars = _Bars({"2330.TW": {d: {"open": o, "close": c} for d, (o, c) in SESSIONS.items()}})
    books = MemberVirtualBooks(tmp_path / "books.json", official_open_source=bars)
    service._member_virtual_books = service._algo._member_virtual_books = books

    def evening(day):
        bars.through = day
        service._algo.Time = datetime.fromisoformat(day + "T10:00:00+00:00")

    def decide(day):
        evening(day)
        opened, close = SESSIONS[day]
        binding["market_input"] = {
            "symbol": "2330.TW", "closes": [close - 2, close], "source_ref": "test-only:bar-" + day,
            "features": {"close": [close - 2, close], "open": [opened]},
            "event_time": day + "T05:30:00Z", "observed_at": day + "T06:00:00Z"}
        assert producer.produce(binding, day + "T10:00:00Z") == 0, producer.degraded_bindings

    def settle(day):
        evening(day)
        released = producer.settle_pending_intraday(binding, day + "T10:00:00Z")
        assert released == 1, (released, producer.degraded_bindings)
        for _ in range(4):
            snapshot = service.drain_once()
        assert snapshot["status"] == "ok", snapshot

    def rows():
        [book] = _stored(tmp_path / "books.json").values()
        return book["observations"]

    decide("2026-11-13")
    settle("2026-11-16")
    first, today = rows()
    # The decision of 11-13 sits on 11-13 with its decision bar, not on 11-16 at the settlement price.
    assert (first["event_time"], first["price"], first["open"], first["exposure"]) == (
        "2026-11-13T05:30:00Z", 110.0, 101.0, 1.0)
    # The settlement session is marked from its official bar: the book is not older than today.
    assert (_days([today]), today["carried"], today["price"], today["open"], today["exposure"],
            today["direction"]) == (["2026-11-16"], True, 112.0, 104.0, 1.0, 0)
    # The order path still sees the settlement price and time.
    [fill] = [e for e in telemetry.events if e["event_type"] == "paper_fill_simulated"]
    assert fill["metadata"]["market_price"] == 104.0
    assert fill["metadata"]["market_price_as_of"] == "2026-11-16T09:00:00+08:00"
    signal = next(e for e in telemetry.events if e["event_type"] == "signal_generation")
    assert "decision_market_data" not in signal["metadata"]
    [summary] = books.snapshot()
    [booked] = summary["fills"]
    assert (booked["decision_time"][:10], booked["fill_time"][:10], booked["price"]) == (
        "2026-11-13", "2026-11-16", 104.0)  # the book fills where the paper order filled

    decide("2026-11-16")
    settle("2026-11-17")
    assert _days(rows()) == ["2026-11-13", "2026-11-16", "2026-11-17"]
    attached = rows()[1]
    assert "carried" not in attached and attached["direction"] == 1
    assert attached["source_ref"] == "test-only:bar-2026-11-16"

    # No decision on 11-17: its row keeps the exposure decided before it and places no order.
    decide("2026-11-18")
    settle("2026-11-19")
    assert _days(rows()) == list(SESSIONS)
    skipped = rows()[2]
    assert (skipped["carried"], skipped["exposure"], skipped["direction"]) == (True, 1.0, 0)
    assert [(r["price"], r["open"]) for r in rows()] == [(c, o) for o, c in SESSIONS.values()]
    before = (tmp_path / "books.json").read_bytes()
    books.complete_official_opens()
    assert (tmp_path / "books.json").read_bytes() == before


# --- the recorded hosted books of 2026-12-10 ------------------------------------------------------


def _member(symbol):
    return {"artifact_id": "a-" + symbol, "version": "1.0.0", "checksum": "sha256:" + symbol,
            "virtual_only": False, "joined_at": "2026-11-09T00:00:00Z", "underlying_count": 1,
            "view": {"direction": "LONG", "strength": 1}}


def _recorded_rows(symbol):
    return [{"event_time": r["event_time"], "price": r["price"], "open": r["open"], "exposure": r["exposure"],
             "direction": r["direction"],
             "source_ref": ("governed-replay:ds:pool_admission._replay" if r["origin"] == "replay"
                            else f"market-input:{symbol}:{r['event_time'][:10]}")}
            for r in FIXTURE["books"][symbol]]


def _recorded_book(symbol, rows=None):
    member = _member(symbol)
    return {"binding_id": "b", "envelope_checksum": "e", "member_id": "m-" + symbol,
            "artifact_id": member["artifact_id"], "version": member["version"], "checksum": member["checksum"],
            "virtual_only": False, "symbol": symbol, "underlying_count": 1, "admitted_at": member["joined_at"],
            "observations": rows if rows is not None else _recorded_rows(symbol)}


def _write(path, *books):
    keyed = {json.dumps([b["binding_id"], b["envelope_checksum"], b["member_id"], b["symbol"]]): b for b in books}
    Path(path).write_text(json.dumps({"schema_version": "member_virtual_books.v1", "books": keyed}))


def _fixture_bars(through="2026-12-09"):
    return _Bars(FIXTURE["prices"], through=through)


def _current_drawdown(symbol, rows):
    returns, _ = next_open_net_returns(symbol, [{**r, "close": r["price"]} for r in rows])
    equity = peak = 1.0
    for value in returns:
        equity *= 1 + value
        peak = max(peak, equity)
    return 1 - equity / peak


@pytest.fixture
def corrected(tmp_path):
    path = tmp_path / "books.json"
    _write(path, *(_recorded_book(s) for s in FIXTURE["books"]))
    MemberVirtualBooks(path, official_open_source=_fixture_bars()).complete_official_opens()
    return path


@pytest.mark.parametrize("cut", ["2026-12-04", "2026-12-09"])
def test_corrected_hosted_books_give_the_independently_recomputed_net_drawdown(corrected, cut):
    expected = FIXTURE["expected_net_current_drawdown_all_sessions"][cut]
    got = {}
    for book in _stored(corrected).values():
        rows = [r for r in book["observations"] if mvb.mark_session(r["event_time"]) <= cut]
        assert _days(rows) == sorted(d for d in FIXTURE["prices"][book["symbol"]] if d <= cut)
        got[book["symbol"]] = _current_drawdown(book["symbol"], rows)
    assert got == pytest.approx(expected, abs=1e-4)


def test_recorded_rows_move_one_session_back_and_the_originals_are_kept(corrected):
    for book in _stored(corrected).values():
        symbol = book["symbol"]
        rows = {mvb.mark_session(r["event_time"]): r for r in book["observations"]}
        record = book["session_correction"]
        assert "unmoved" not in record
        live = [r for r in _recorded_rows(symbol) if not r["source_ref"].startswith("governed-replay:")]
        assert [o["row"] for o in record["original_rows"]] == live
        assert all(o["corrected_at"] for o in record["original_rows"]) and record["reason"]
        days = sorted(FIXTURE["prices"][symbol])
        for entry in record["original_rows"]:
            held = rows[entry["decision_session"]]
            assert entry["decision_session"] == days[days.index(entry["row"]["event_time"][:10]) - 1]
            assert held["exposure"] == entry["row"]["exposure"]
            bar = FIXTURE["prices"][symbol][entry["decision_session"]]
            assert held["price"] == bar["close"]
        # The 11-19 row repeated the decision the 11-18 replay row already held.
        assert record["original_rows"][0]["action"] == "dropped_repeat"
    for summary in MemberVirtualBooks(corrected).snapshot():
        assert summary["since_inception"] is True, summary["since_inception_reason"]
        assert "session_correction" not in summary
        assert summary["as_of"][:10] == "2026-12-09"


def test_second_run_restart_and_binding_replacement_change_nothing_more(corrected):
    data, mtime = corrected.read_bytes(), corrected.stat().st_mtime_ns
    books = MemberVirtualBooks(corrected, official_open_source=_fixture_bars())
    books.complete_official_opens()
    books.complete_official_opens()
    MemberVirtualBooks(corrected, official_open_source=_fixture_bars()).complete_official_opens()
    assert (corrected.read_bytes(), corrected.stat().st_mtime_ns) == (data, mtime)

    symbol = "2330.TWSE"
    [old] = [b for b in _stored(corrected).values() if b["symbol"] == symbol]
    bars = _Bars(FIXTURE["prices"], through="2026-12-10")
    bars.prices[symbol]["2026-12-10"] = {"open": 2100.0, "close": 2090.0}
    MemberVirtualBooks(corrected, official_open_source=bars).observe(
        binding_id="b2", envelope_checksum="e2", symbol=symbol, event_time="2026-12-09T05:30:00Z",
        price=2120.0, open_price=None, source_ref="decision-1209", bar_frequency="1d",
        members={"m-" + symbol: _member(symbol)})
    [new] = [b for b in _stored(corrected).values() if b["symbol"] == symbol]
    assert new["binding_id"] == "b2"
    assert new["session_correction"] == old["session_correction"]
    assert new["observations"][:-2] == old["observations"][:-1]
    assert [(r["exposure"], r.get("carried", False)) for r in new["observations"][-2:]] == [(1.0, False), (1.0, True)]


def test_carried_legacy_file_is_corrected_once_and_left_untouched(tmp_path):
    symbol = "0050.TWSE"
    legacy, path = tmp_path / "rb.member-books.json", tmp_path / "member-books" / "p.json"
    _write(legacy, _recorded_book(symbol))
    legacy_bytes = legacy.read_bytes()

    def observe():
        books = MemberVirtualBooks(path, legacy_paths=[legacy], official_open_source=_fixture_bars())
        books.observe(binding_id="b2", envelope_checksum="e2", symbol=symbol,
                      event_time="2026-12-09T05:30:00Z", price=90.45, open_price=None,
                      source_ref="decision-1209", bar_frequency="1d", members={"m-" + symbol: _member(symbol)})
        return path.read_bytes()

    first = observe()
    assert observe() == first and legacy.read_bytes() == legacy_bytes
    [book] = _stored(path).values()
    assert _days(book["observations"]) == sorted(FIXTURE["prices"][symbol])


def test_observation_released_before_the_change_is_moved_and_its_replay_adds_nothing(corrected):
    symbol = "2330.TWSE"
    bars = _Bars(FIXTURE["prices"], through="2026-12-10")
    bars.prices[symbol]["2026-12-10"] = {"open": 2100.0, "close": 2090.0}
    books = MemberVirtualBooks(corrected, official_open_source=bars)

    def late(direction="LONG"):
        books.observe(binding_id="b", envelope_checksum="e", symbol=symbol,
                      event_time="2026-12-10T09:00:00+08:00", price=2100.0, open_price=None,
                      source_ref="queued-settlement", bar_frequency="1d",
                      members={"m-" + symbol: {**_member(symbol), "view": {"direction": direction, "strength": 1}}})
        return corrected.read_bytes()

    first = late()
    [book] = [b for b in _stored(corrected).values() if b["symbol"] == symbol]
    assert [(d, r["exposure"]) for d, r in zip(_days(book["observations"]), book["observations"])][-2:] == [
        ("2026-12-09", 1.0), ("2026-12-10", 1.0)]
    assert late() == first
    with pytest.raises(ValueError, match="conflicting"):
        late("SHORT")


def _correct(tmp_path, rows, bars, symbol="2330.TWSE"):
    path = tmp_path / "one.json"
    _write(path, _recorded_book(symbol, rows))
    MemberVirtualBooks(path, official_open_source=bars).complete_official_opens()
    [book] = _stored(path).values()
    [summary] = MemberVirtualBooks(path).snapshot()
    return path, book, summary


@pytest.mark.parametrize("mutate,reason", [
    (lambda rows, bars: rows[-1].update(price=2111.0, open=2111.0), "price_is_not_the_session_open"),
    (lambda rows, bars: bars.prices["2330.TWSE"].pop("2026-12-08"), "decision_session_bar_missing"),
    (lambda rows, bars: bars.prices["2330.TWSE"].pop("2026-12-09"), "settlement_session_bar_missing"),
])
def test_unprovable_row_is_not_moved_and_the_book_is_not_since_inception(tmp_path, mutate, reason):
    rows, bars = _recorded_rows("2330.TWSE"), _fixture_bars()
    mutate(rows, bars)
    last = dict(rows[-1])
    _, book, summary = _correct(tmp_path, rows, bars)
    assert last in book["observations"]
    assert book["session_correction"]["unmoved"][last["event_time"]] == reason
    assert summary["since_inception"] is False
    assert summary["since_inception_reason"].startswith("settlement_rows_not_corrected:")
    assert reason in summary["since_inception_reason"]


def test_row_whose_decision_session_holds_another_exposure_is_not_dropped(tmp_path):
    rows = _recorded_rows("2330.TWSE")
    live = next(r for r in rows if r["event_time"].startswith("2026-11-19"))
    live["exposure"] = -1.0
    _, book, summary = _correct(tmp_path, rows, _fixture_bars())
    unmoved = book["session_correction"]["unmoved"]
    assert unmoved.pop(live["event_time"]) == "decision_session_holds_a_different_exposure"
    # The rows behind it cannot move into a session that still holds an unmoved row.
    assert set(unmoved.values()) == {"decision_session_holds_an_unmoved_row"}
    assert live in book["observations"]
    assert summary["since_inception"] is False


def test_unmoved_row_is_corrected_once_its_bar_is_stored(tmp_path):
    bars = _fixture_bars()
    missing = bars.prices["2330.TWSE"].pop("2026-12-08")
    path, _, summary = _correct(tmp_path, _recorded_rows("2330.TWSE"), bars)
    assert summary["since_inception"] is False
    bars.prices["2330.TWSE"]["2026-12-08"] = missing
    MemberVirtualBooks(path, official_open_source=bars).complete_official_opens()
    [book] = _stored(path).values()
    assert "unmoved" not in book["session_correction"]
    assert _days(book["observations"]) == sorted(FIXTURE["prices"]["2330.TWSE"])
    assert MemberVirtualBooks(path).snapshot()[0]["since_inception"] is True


def test_not_traded_and_not_yet_stored_sessions_get_no_invented_row(tmp_path):
    bars = _fixture_bars(through="2026-12-08")
    bars.prices["2330.TWSE"]["2026-11-25"] = {}  # stored, not traded: no open and no close
    path, book, _ = _correct(tmp_path, _recorded_rows("2330.TWSE")[:8], bars)
    days = _days(book["observations"])
    assert "2026-11-25" not in days and days[-1] == "2026-12-08"
    assert book["session_marks"]["unmarked"]["2026-11-25"]["reason"] == "not_traded"
    # No decision after 11-18: every later session carries it and places no order.
    assert {(r["exposure"], r["direction"]) for r in book["observations"][8:]} == {
        (book["observations"][7]["exposure"], 0)}


def test_snapshot_marks_a_new_session_when_no_decision_settles(corrected, monkeypatch):
    bars = _Bars(FIXTURE["prices"], through="2026-12-09")
    books = MemberVirtualBooks(corrected, official_open_source=bars)
    for symbol in FIXTURE["prices"]:
        bars.prices[symbol]["2026-12-10"] = {"open": 100.0, "close": 101.0}
    bars.through = "2026-12-10"
    assert {s["as_of"][:10] for s in books.snapshot()} == {"2026-12-09"}
    assert bars.calls == []  # at most one pass per interval
    monkeypatch.setattr(mvb, "SESSION_PASS_INTERVAL_SECONDS", 0)
    assert {s["as_of"][:10] for s in books.snapshot()} == {"2026-12-10"}


def test_governed_source_serves_the_close_of_the_same_row(monkeypatch):
    from services.research import governed_market_dataset

    class Reader:
        def trade_dates(self):
            return ["2026-12-09"]

        def read_range(self, symbol, start, end, **kwargs):
            assert "close" in kwargs["columns"]
            return [{"symbol": symbol, "trade_date": start, "open": 2110.0, "close": 2120.0,
                     "source_id": "tw-official:q:TWSE:2330:h", "trading_status": "traded"}]

    monkeypatch.setattr(governed_market_dataset, "_reader", lambda root: Reader())
    source = mvb.governed_official_open_source(root="/unused")
    assert source.serves_closes is True
    assert source("2330.TWSE", ["2026-12-09"])["sessions"]["2026-12-09"] == {
        "open": 2110.0, "close": 2120.0, "source_ref": "daily_bars:2026-12-09:tw-official:q:TWSE:2330:h"}
