"""Explicit report targets follow minute-store identity before counting symbol-days."""

import json
import subprocess
import sys

import pytest

from scripts.report_intraday_reconciliation import build_report
from services.source_ingestion.intraday_store import IntradayStoreError
from services.source_ingestion.tests.test_intraday_official_market_identity import (
    _write_daily_bars,
    _write_run_files,
)
from services.source_ingestion.tests.test_intraday_reconcile import (
    DAY, ROOT, _bars, _line, _quote, _store,
)
from services.source_ingestion.tests.test_intraday_reconciliation_report_bounds import _snapshot


def test_cli_counts_one_quarantined_symbol_day(monkeypatch, tmp_path):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    store = _store(tmp_path / "minutes")
    store.quarantine_symbol_day("2330", DAY, reason="fixture")
    official = tmp_path / "official"
    (official / "normalized/tw_price_daily").mkdir(parents=True)
    before = _snapshot(tmp_path)

    def run(*symbols):
        return subprocess.check_output([
            sys.executable, str(ROOT / "scripts/report_intraday_reconciliation.py"),
            "--store-root", str(store.root), "--official-root", str(official),
            "--symbols", *symbols,
        ], timeout=30)

    single = run("2330")
    assert run("2330", " 2330 ") == single
    report = json.loads(single)
    assert report["symbol_universe"] == ["2330"]
    assert report["summary"]["decided_symbol_days"] == 1
    assert report["summary"]["outcome_counts"] == {"already_quarantined": 1}
    assert len(report["non_pass"]) == 1
    assert report["official_read_diagnostics"]["target_missing_rows"]["count"] == 1
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
def test_mixed_report_invariant_to_order_padding_and_case(monkeypatch, tmp_path, reader):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", reader)
    store = _store(tmp_path / "minutes")
    store.quarantine_symbol_day("2330", DAY, reason="fixture")
    store.put_symbol_day("6488.TPEX", DAY, _bars("6488.TPEX"))
    official = tmp_path / "official"
    quote = _quote("6488.TPEX")
    if reader == "daily_bars":
        _write_daily_bars(official, [quote])
    else:
        _write_run_files(official, [_line(quote)])
    before = _snapshot(tmp_path)

    canonical = ["2330", "6488.TPEX"]
    expected = build_report(store.root, official, None, None, canonical)
    assert expected["symbol_universe"] == canonical
    assert expected["window_trading_days"] == [DAY]
    assert expected["per_day_outcomes"] == {DAY: {"already_quarantined": 1, "pass": 1}}
    summary = expected["summary"]
    assert summary["decided_symbol_days"] == 2
    assert summary["pass_rate"] == "0.5"
    assert summary["operator_review_required"] and not summary["tolerance_widened"]
    diagnostics = expected["official_read_diagnostics"]
    assert diagnostics["measured"] == (reader == "run_files")
    cause = "no_source_line" if reader == "run_files" else "not_measured"
    assert diagnostics["target_missing_rows"] == {
        "count": 1, "by_cause": {cause: 1}, "examples_truncated": False,
        "examples": [{"symbol": "2330", "session_date": DAY, "cause": cause}],
    }

    padded = [" 6488.tpex\t", " 2330 "]
    for symbols in (padded, [*canonical, *padded], [*padded, *reversed(canonical)]):
        assert build_report(store.root, official, None, None, symbols) == expected
    assert _snapshot(tmp_path) == before


def test_preserve_bare_and_distinct_venues_without_decided_days(monkeypatch, tmp_path):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = _write_run_files(tmp_path / "official", [_line(_quote("9999"))])
    symbols = [" 2330.twse ", "2330", "2330.TPEX", "2330.TWSE"]
    report = build_report(tmp_path / "minutes", official, None, None, symbols)
    assert report["symbol_universe"] == ["2330", "2330.TPEX", "2330.TWSE"]
    assert report["official_read_diagnostics"]["target_missing_rows"]["count"] == 3
    assert report["summary"]["decided_symbol_days"] == 0
    assert report["summary"]["pass_rate"] is None
    assert not report["summary"]["operator_review_required"]


@pytest.mark.parametrize("invalid", ["", " \t ", " a/b ", ".2330", "23 30"])
def test_invalid_target_rejected_even_without_window(tmp_path, invalid):
    with pytest.raises(IntradayStoreError, match="invalid symbol"):
        build_report(tmp_path / "minutes", tmp_path / "official", None, 0, ["2330", invalid])
