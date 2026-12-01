"""End-to-end BFF portfolio-book holdings test for valuation failure without a quote.

Task: TELEMETRY-MARK-REASON-NO-QUOTE-20261201 (RC6 WP6.3)
"""
from __future__ import annotations

import pytest

from services.control_plane.bff.test_bff_pm12_portfolio_book_contract import (
    _alpha_holdings,
    _failed_valuation_heartbeat,
    _projected_paper_summary,
)


def test_portfolio_holdings_no_quote_failed_valuation_keeps_reason(monkeypatch) -> None:
    summary = _projected_paper_summary(
        marks=None,
        extra_events=[_failed_valuation_heartbeat(code="missing_market_marks")],
    )
    (position,) = summary["positions"]
    assert position["mark_unavailable_reason"] == "missing_market_marks"
    for forbidden in (
        "mark_price",
        "market_value",
        "unrealized_pnl",
        "mark_stale",
        "last_known_mark_price",
        "last_known_mark_as_of",
        "last_known_mark_source_ref",
    ):
        assert forbidden not in position

    (item,) = _alpha_holdings(monkeypatch, summary)
    assert item["symbol"] == "2330.TW"
    assert item["quantity"] == -1
    assert item["mark_status"] == "unavailable"
    assert item["mark_unavailable_reason"] == "missing_market_marks"
    assert item["last_known_mark_price"] is None
    assert item["last_mark_at"] is None
    assert item["mark_price"] is None
    assert item["market_value"] is None
    assert item["notional"] is None
    assert item["unrealized_pnl"] is None
    assert item["telemetry_stale"] is False


@pytest.mark.parametrize(
    ("status", "code", "missing_symbols"),
    [
        ("marks_unavailable", "missing_market_marks", ["2330.TW"]),
        ("marks_unavailable", "stale_or_future_market_marks", []),
        ("marks_unavailable", "invalid_market_mark", ["2330.TW"]),
        ("marks_unavailable", "", ["2330.TW"]),
        ("invalid_ledger", "open_book_missing_fill_as_of", []),
        ("invalid_ledger", "invalid_cash_ledger", []),
        ("invalid_ledger", "futures_position_missing_entry_price", ["2330.TW"]),
        ("invalid_ledger", "flat_book_missing_fill_as_of", []),
        ("invalid_drawdown_series", None, []),
    ],
)
def test_portfolio_holdings_no_quote_preserves_producer_failure_codes(
    monkeypatch,
    status: str,
    code: str | None,
    missing_symbols: list[str],
) -> None:
    summary = _projected_paper_summary(
        marks=None,
        extra_events=[
            _failed_valuation_heartbeat(
                status=status,
                code=code,
                missing_symbols=missing_symbols,
            )
        ],
    )
    expected_reason = code or status
    (position,) = summary["positions"]
    assert position["mark_unavailable_reason"] == expected_reason
    assert "last_known_mark_price" not in position

    (item,) = _alpha_holdings(monkeypatch, summary)
    assert item["mark_status"] == "unavailable"
    assert item["mark_unavailable_reason"] == expected_reason
    assert item["last_known_mark_price"] is None
    assert item["last_mark_at"] is None
    assert item["mark_price"] is None
    assert item["market_value"] is None
    assert item["notional"] is None
    assert item["unrealized_pnl"] is None
    assert item["telemetry_stale"] is False


def test_portfolio_holdings_no_quote_failure_for_other_symbol_leaves_reason_null(
    monkeypatch,
) -> None:
    summary = _projected_paper_summary(
        marks=None,
        extra_events=[
            _failed_valuation_heartbeat(
                code="missing_market_marks",
                missing_symbols=["2317.TW"],
            )
        ],
    )
    (position,) = summary["positions"]
    assert "mark_unavailable_reason" not in position

    (item,) = _alpha_holdings(monkeypatch, summary)
    assert item["mark_status"] == "unavailable"
    assert item["mark_unavailable_reason"] is None
    assert item["last_known_mark_price"] is None
    assert item["last_mark_at"] is None
    assert item["telemetry_stale"] is False
