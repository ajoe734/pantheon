"""Read-only report parity and resource bounds, using only synthetic stores."""

import hashlib
import json
import tracemalloc
from datetime import date, timedelta

import pytest

from scripts import report_intraday_reconciliation as report
from services.source_ingestion import intraday_reconcile as reconciliation
from services.source_ingestion.daily_bars_reader import DailyBarsReader, symbol_forms
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.intraday_reconcile import OfficialDaily, readmit_after_refetch
from services.source_ingestion.tests.test_intraday_reconcile import (
    CFG, DAY, NOW, _bars, _line, _official, _quote, _run, _store,
)


def _snapshot(root):
    return {p: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None)
            for p in root.rglob("*")}


def _daily(store, day, quotes):
    store.write_day(day, [
        dict(q, market="TW", trade_date=day, available_time=None, source_id="s", lineage_ref="run",
             content_hash=hashlib.sha256(json.dumps(q, sort_keys=True).encode()).hexdigest(), adjusted=False) for q in quotes
    ], ingest_run_id="run")


def _full_snapshot(root, stored_days, symbols, limit):
    """The pre-window report contract, used only as the oracle on small samples."""
    first = min(stored_days, default=None)
    full = OfficialDaily.from_snapshot(root, diagnose_symbols=symbols, diagnose_since=first)
    if not first and symbols:
        first = min(full.dates_present, default=None)
    dates = sorted(set(stored_days) | {d for d in full.dates_present if first and d >= first})
    return full, dates[:limit], len(dates)


def _compare(monkeypatch, minutes, root, symbols=None, days=None):
    before = _snapshot(root.parent)
    with monkeypatch.context() as patch:
        patch.setattr(OfficialDaily, "for_report", staticmethod(_full_snapshot))
        expected = report.build_report(minutes, root, None, days, symbols)
    actual = report.build_report(minutes, root, None, days, symbols)
    assert actual == expected
    assert _snapshot(root.parent) == before
    return actual


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
def test_full_report_parity(monkeypatch, tmp_path, reader):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", reader)
    root = tmp_path / "official"
    minutes = tmp_path / "minutes"
    store = _store(minutes)
    days = [(date.fromisoformat(DAY) + timedelta(days=i)).isoformat() for i in range(-1, 11)]
    prior, *days = days
    # Only another stock establishes days[1]. No stock establishes days[2].
    quotes = {d: [_quote("2330.TWSE", day=d)] for d in [prior, *days]}
    quotes[days[1]] = [_quote("9999", day=days[1])]
    del quotes[days[2]]
    quotes[DAY].extend([_quote("6488.TWO"), _quote("6488.TPEX", close=120),
                        _quote("2317"), _quote("1101")])
    quotes[days[4]].append(_quote("2330", day=days[4]))  # identical venue forms count once
    quotes[days[5]] = [_quote("2330", day=days[5], volume=1)]
    runs = root / "normalized/tw_price_daily"
    runs.mkdir(parents=True)
    if reader == "daily_bars":
        pytest.importorskip("pyarrow")
        daily = DailyBarsStore(root)
        for day, rows in quotes.items():
            _daily(daily, day, rows)
        (runs / "ignored.jsonl").write_text(_line(_quote("2330", day=days[2])))
    else:
        lines = ["{bad", _line(_quote("2330", day=days[1]), collector_close={"provisional": True}),
                 _line(_quote("2330", day=days[2]), collector_close={"official": False}),
                 _line(_quote("2330", day=days[1], open="bad"))]
        lines.extend(_line(q) for rows in reversed(list(quotes.values())) for q in rows)
        (runs / "out-of-order.jsonl").write_text("\n".join(lines))
    empty = _compare(monkeypatch, minutes, root)
    assert empty["days_available"] == 0 and empty["summary"]["pass_rate"] is None
    explicit = _compare(monkeypatch, minutes, root, ["2330"], 2)
    assert explicit["window_trading_days"] == [prior, DAY]
    assert explicit["summary"]["outcome_counts"] == {"minute_missing": 2}
    assert explicit["summary"]["pass_rate"] is None

    for day in days[:10]:
        if day != days[3]:  # absent minute manifest
            store.put_symbol_day("2330", day, _bars(day=day))
    store.put_symbol_day("6488", DAY, _bars("6488"))
    for sym in ("2317", "1101"):
        store.put_symbol_day(sym, DAY, _bars(sym, close=120))
        official = OfficialDaily([_official(sym)], [DAY])
        assert _run(store, official, sym).outcome == "fail"
    # Exercise an existing recovery sidecar using synthetic rows only.
    assert readmit_after_refetch(
        store, official, "1101", DAY, _bars("1101", fetched=f"{DAY}T09:30:00Z"), CFG,
        clock=lambda: NOW + timedelta(hours=1),
    ).outcome == "pass"
    store.put_symbol_day("9999", days[10], _bars("9999", day=days[10]))
    result = _compare(monkeypatch, minutes, root)
    assert result["symbol_universe"] == ["1101", "2317", "2330", "6488", "9999"]
    assert result["window_trading_days"] == days[:10] and result["days_available"] == 11
    assert result["per_day_outcomes"][DAY] == {
        "already_quarantined": 1, "official_row_conflict": 1, "pass": 2, "not_applicable": 1,
    }
    assert result["per_day_outcomes"][days[1]]["no_official_row"] == 1
    assert result["per_day_outcomes"][days[2]]["pending_official"] == 1
    assert result["per_day_outcomes"][days[3]]["minute_missing"] == 1
    assert result["summary"]["decided_symbol_days"] == 11
    assert result["summary"]["outcome_counts"]["pass"] == 7
    assert result["summary"]["operator_review_required"] is True
    assert not result["summary"]["tolerance_widened"]
    diagnostics = result["official_read_diagnostics"]
    assert diagnostics["measured"] == (reader == "run_files")
    if reader == "run_files":
        assert diagnostics["unattributed_skipped_lines"] == 1
        causes = diagnostics["target_missing_rows"]["by_cause"]
        assert causes["parse_failed"] == causes["provisional_non_official"] == 1
    for limit in (0, 1, -1):
        _compare(monkeypatch, minutes, root, ["2330", "2330"], limit)


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
def test_cli_fixed_window_reads(monkeypatch, tmp_path, capsys, reader):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", reader)
    root = tmp_path / "official"
    days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(510)]
    codes = ["2330.TWSE", "6488.TWO", "1101", "2317", "9999"]
    runs = root / "normalized/tw_price_daily"
    runs.mkdir(parents=True)
    components = root / "normalized/tw_price_daily_volume_components"
    components.mkdir()
    reads, files, views = {}, [], []
    read_date = DailyBarsReader._read_one_date
    lines = reconciliation._jsonl_lines
    diagnostics = report._official_diagnostics

    def read(self, day, wanted, columns=None):
        assert day in days[:10] and day not in reads
        rows = read_date(self, day, wanted, columns)
        reads[day] = (wanted, [r["symbol"] for r in rows])
        return rows

    def stream(path):
        files.append(path)
        yield from lines(path)

    def capture(official, universe, window):
        views.append(official)
        return diagnostics(official, universe, window)

    monkeypatch.setattr(DailyBarsReader, "list_symbols", lambda *a, **k: pytest.fail("whole market"))
    monkeypatch.setattr(DailyBarsReader, "_read_one_date", read)
    monkeypatch.setattr(reconciliation, "_jsonl_lines", stream)
    monkeypatch.setattr(report, "_official_diagnostics", capture)
    if reader == "daily_bars":
        pytest.importorskip("pyarrow")
        daily = DailyBarsStore(root)
    peaks = []
    for n in (10, 510):
        if reader == "daily_bars":
            for day in days[0 if n == 10 else 10:n]:
                _daily(daily, day, [_quote(code, day=day) for code in codes])
        else:
            # Late dates arrive first. Early provisional skips cannot establish a date.
            with (runs / "quotes.jsonl").open("w") as out:
                for day in reversed(days[:n]):
                    print(_line(_quote("2330", day=day), collector_close={"provisional": True}), file=out)
                    for code in codes:
                        print(_line(_quote(code, day=day)), file=out)
        with (components / "volume.jsonl").open("w") as out:
            for day in days[:n]:
                for code in ("2330", "9999"):
                    print(_line(dict(symbol=code, date=day, category="block", unit="shares", volume=1)), file=out)
        reads.clear()
        files.clear()
        before = _snapshot(tmp_path)
        tracemalloc.start()
        try:
            assert report.main(["--store-root", str(tmp_path / "empty"), "--official-root", str(root),
                                "--symbols", "2330", "6488", "2330"]) == 0
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
        result = json.loads(capsys.readouterr().out)
        assert _snapshot(tmp_path) == before
        assert result["window_trading_days"] == days[:10] and result["days_available"] == n
        assert result["summary"]["outcome_counts"] == {"minute_missing": 20}
        view = views.pop()
        assert set(view._rows) == {(s, d) for s in ("2330", "6488") for d in days[:10]}
        assert sum(map(len, view._rows.values())) == 20
        assert set(view._components) == {("2330", d) for d in days[:10]}
        if reader == "daily_bars":
            forms = sorted(symbol_forms("2330") + symbol_forms("6488"))
            assert reads == {d: (forms, codes[:2]) for d in days[:10]}
            assert files == [components / "volume.jsonl"]
        else:
            assert not reads
            assert files == [runs / "quotes.jsonl", components / "volume.jsonl"]
            assert view.line_counts["lines_read"] == 6 * n
            assert view.line_counts["official_rows"] == 5 * n
            assert set(view._target_skips) == {("2330", d) for d in days[:10]}
    print(reader, "10/510 dates, CLI peak Python bytes", peaks)
    # Allow date indexes and interpreter variability, but not 2,500 retained history rows.
    assert peaks[1] < peaks[0] + 1_000_000


def test_skips_before_date_discovery_and_pending_price(monkeypatch, tmp_path):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    root = tmp_path / "official"
    root.mkdir()
    later = "2026-11-11"
    (root / "a.jsonl").write_text("\n".join([
        _line(_quote("2330", day=later), collector_close={"provisional": True}),
        _line(_quote("2330", available_time="2099-01-01T00:00:00Z")),
        _line(_quote("9999", day=later)),
    ]))
    minutes = tmp_path / "minutes"
    _store(minutes).put_symbol_day("2330", DAY, _bars())
    result = _compare(monkeypatch, minutes, root)
    assert result["summary"]["outcome_counts"] == {"pending_official": 1, "not_applicable": 1}
    assert result["official_read_diagnostics"]["target_missing_rows"]["by_cause"] == {
        "provisional_non_official": 1,
    }


def test_report_pins_each_manifest_across_symbol_batches(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    later = "2026-11-11"
    daily = DailyBarsStore(tmp_path)
    for day in [DAY, later]:
        _daily(daily, day, [_quote("1000", day=day), _quote("1199", day=day)])
    original = DailyBarsReader.read_range
    batches = []

    def swap_after_first_batch(self, symbols, start, end):
        result = original(self, symbols, start, end)
        batches.append(len(symbols))
        if len(batches) == 1:
            _daily(daily, later, [_quote("1199", day=later, close=120)])
        return result

    monkeypatch.setattr(DailyBarsReader, "read_range", swap_after_first_batch)
    with pytest.raises(reconciliation.ReconcileError, match=f"changed during reconciliation for {later}"):
        report.build_report(tmp_path / "empty", tmp_path, None, 2, [str(c) for c in range(1000, 1200)])
    assert batches == [500, 500]
