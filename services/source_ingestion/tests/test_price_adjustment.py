"""Tests for shared point-in-time split/capital-event back-adjustment."""
from __future__ import annotations

import copy
import math
import sqlite3
import time

import pytest

from services.source_ingestion import corporate_action_reader as ca_reader
from services.source_ingestion import price_adjustment as pa
from services.source_ingestion.corporate_action_reader import action_id, persist_verified_actions


def _bar(symbol: str, day: str, o: float, h: float, l: float, c: float, vol: float, tv: float | None = None) -> dict:
    return {
        "instrument": symbol,
        "date": day,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": vol,
        "traded_value": tv if tv is not None else c * vol,
        "available_time": f"{day}T11:00:00Z",
    }


def _action(
    *,
    venue: str = "TWSE",
    symbol: str = "0050",
    kind: str = "split",
    effective: str = "2025-06-18",
    price_factor: float = 47.16 / 188.65,
    quantity_factor: float = 4.0,
    available_time: str = "2025-06-17T12:00:00Z",
    revision_id: int = 1,
    supersedes_revision: int | None = None,
    adjustment_eligible: bool = True,
    previous_close: float | None = None,
    reference_price: float | None = None,
) -> dict:
    aid = action_id(venue, symbol, kind, effective)
    row = {
        "dataset": "tw_corporate_action",
        "action_id": aid,
        "venue": venue,
        "symbol": symbol,
        "action_type": kind,
        "effective_date": effective,
        "price_factor": price_factor,
        "quantity_factor": quantity_factor,
        "adjustment_eligible": adjustment_eligible,
        "available_time": available_time,
        "revision_id": revision_id,
        "supersedes_revision": supersedes_revision,
    }
    if previous_close is not None:
        row["previous_close"] = previous_close
    if reference_price is not None:
        row["reference_price"] = reference_price
    return row


def test_0050_one_for_four_split_produces_continuous_series_and_keeps_anchor_raw():
    rows = [
        _bar("0050.TW", "2025-06-09", 186.0, 188.0, 185.5, 187.20, 10_000.0, 1_872_000.0),
        _bar("0050.TW", "2025-06-10", 187.5, 189.0, 187.0, 188.65, 12_000.0, 2_263_800.0),
        # Halted 2025-06-11..2025-06-17, resumes 2025-06-18 at 47.57 (ref 47.16)
        _bar("0050.TW", "2025-06-18", 47.40, 47.70, 47.20, 47.57, 50_000.0, 2_378_500.0),
        _bar("0050.TW", "2025-06-19", 47.60, 48.00, 47.50, 47.80, 45_000.0, 2_151_000.0),
    ]
    act = _action(
        symbol="0050",
        kind="split",
        effective="2025-06-18",
        previous_close=188.65,
        reference_price=47.16,
        price_factor=47.16 / 188.65,
        quantity_factor=4.0,
    )
    adjusted, meta = pa.adjust_daily_bars(rows, [act], anchor="2025-06-19", as_of="2025-06-20T00:00:00Z")
    # Pre-split bar on 2025-06-10 adjusts to official reference price 47.16; volume * 4; traded_value unchanged.
    assert math.isclose(adjusted[1]["close"], 47.16, rel_tol=1e-12)
    assert math.isclose(adjusted[1]["open"], 187.5 * (47.16 / 188.65), rel_tol=1e-12)
    assert math.isclose(adjusted[1]["high"], 189.0 * (47.16 / 188.65), rel_tol=1e-12)
    assert math.isclose(adjusted[1]["low"], 187.0 * (47.16 / 188.65), rel_tol=1e-12)
    assert math.isclose(adjusted[1]["volume"], 48_000.0, rel_tol=1e-12)
    assert adjusted[1]["traded_value"] == 2_263_800.0
    # Continuity across the halt: (47.57 - 47.16) / 47.16 = +0.869%, not -74.8%!
    ret = (adjusted[2]["close"] - adjusted[1]["close"]) / adjusted[1]["close"]
    assert abs(ret) < 0.01
    # Effective date bar and newest anchor bar are identical to stored raw bars.
    assert adjusted[2] == rows[2]
    assert adjusted[3] == rows[3]
    assert meta["mode"] == pa.PRICE_ADJUSTMENT_MODE
    assert meta["anchor"] == "2025-06-19"
    assert len(meta["applied_actions"]) == 1
    assert meta["applied_actions"][0]["action_id"] == act["action_id"]
    assert meta["applied_actions"][0]["version"] == 1
    assert meta["digest"].startswith("sha256:")


@pytest.mark.parametrize(
    "kind,pf,qf,pre_close,post_close",
    [
        ("reverse_split", 2.0, 0.5, 10.0, 20.1),
        ("par_value_change", 0.1, 10.0, 500.0, 50.2),
        # Capital reduction with cash return: price_factor != 1 / quantity_factor
        ("capital_reduction", 1.15, 0.8, 100.0, 115.5),
        # Stock dividend shaped like 6669 (2026-09-02)
        ("stock_dividend", 2614.99 / 7800.0, 2.9828, 7800.0, 2610.0),
    ],
)
def test_all_eligible_capital_event_types_adjust_prices_and_volume_preserving_traded_value(
    kind, pf, qf, pre_close, post_close
):
    rows = [
        _bar("6669.TW", "2026-09-01", pre_close, pre_close + 1, pre_close - 1, pre_close, 1000.0, 7_800_000.0),
        _bar("6669.TW", "2026-09-02", post_close, post_close + 1, post_close - 1, post_close, 3000.0, 7_830_000.0),
    ]
    act = _action(
        symbol="6669",
        kind=kind,
        effective="2026-09-02",
        price_factor=pf,
        quantity_factor=qf,
        available_time="2026-09-01T12:00:00Z",
    )
    adjusted, meta = pa.adjust_daily_bars(rows, [act], anchor="2026-09-02", as_of="2026-09-02T12:00:00Z")
    assert math.isclose(adjusted[0]["close"], pre_close * pf, rel_tol=1e-12)
    assert math.isclose(adjusted[0]["open"], pre_close * pf, rel_tol=1e-12)
    assert math.isclose(adjusted[0]["high"], (pre_close + 1) * pf, rel_tol=1e-12)
    assert math.isclose(adjusted[0]["low"], (pre_close - 1) * pf, rel_tol=1e-12)
    assert math.isclose(adjusted[0]["volume"], 1000.0 * qf, rel_tol=1e-12)
    assert adjusted[0]["traded_value"] == 7_800_000.0
    assert adjusted[1] == rows[1]
    assert [a["action_type"] for a in meta["applied_actions"]] == [kind]


def test_two_actions_in_one_window_multiply_cumulatively():
    rows = [
        _bar("2327.TW", "2025-01-10", 400.0, 410.0, 395.0, 400.0, 1000.0, 400_000.0),
        _bar("2327.TW", "2025-03-10", 200.0, 205.0, 198.0, 200.0, 2000.0, 400_000.0),
        _bar("2327.TW", "2025-06-10", 50.0, 51.0, 49.0, 50.0, 8000.0, 400_000.0),
    ]
    a1 = _action(
        symbol="2327", kind="par_value_change", effective="2025-02-01",
        price_factor=0.5, quantity_factor=2.0, available_time="2025-01-31T12:00:00Z", revision_id=1,
    )
    a2 = _action(
        symbol="2327", kind="split", effective="2025-05-01",
        price_factor=0.25, quantity_factor=4.0, available_time="2025-04-30T12:00:00Z", revision_id=2,
    )
    adjusted, meta = pa.adjust_daily_bars(rows, [a2, a1], anchor="2025-06-10", as_of="2025-06-11T00:00:00Z")
    # Before both actions: price * (0.5 * 0.25), volume * (2 * 4)
    assert math.isclose(adjusted[0]["close"], 400.0 * 0.5 * 0.25, rel_tol=1e-12)
    assert math.isclose(adjusted[0]["volume"], 1000.0 * 2.0 * 4.0, rel_tol=1e-12)
    assert adjusted[0]["traded_value"] == 400_000.0
    # Between a1 and a2: price * 0.25, volume * 4
    assert math.isclose(adjusted[1]["close"], 200.0 * 0.25, rel_tol=1e-12)
    assert math.isclose(adjusted[1]["volume"], 2000.0 * 4.0, rel_tol=1e-12)
    assert adjusted[1]["traded_value"] == 400_000.0
    # After both actions (at anchor): unchanged
    assert adjusted[2] == rows[2]
    assert [a["action_id"] for a in meta["applied_actions"]] == [a1["action_id"], a2["action_id"]]


def test_action_after_anchor_and_unavailable_at_cutoff_and_cash_dividend_change_nothing():
    rows = [
        _bar("0050.TW", "2025-06-09", 187.0, 188.0, 186.0, 187.20, 10_000.0, 1_872_000.0),
        _bar("0050.TW", "2025-06-10", 188.0, 189.0, 187.0, 188.65, 12_000.0, 2_263_800.0),
    ]
    after_anchor = _action(
        symbol="0050", kind="split", effective="2025-06-18",
        price_factor=0.25, quantity_factor=4.0, available_time="2025-06-01T00:00:00Z",
    )
    late_available = _action(
        symbol="0050", kind="split", effective="2025-06-10",
        price_factor=0.5, quantity_factor=2.0, available_time="2025-06-12T00:00:00Z",
    )
    cash_div = _action(
        symbol="0050", kind="cash_dividend", effective="2025-06-10",
        price_factor=1.0, quantity_factor=1.0, available_time="2025-06-01T00:00:00Z",
        adjustment_eligible=False,
    )
    adjusted, meta = pa.adjust_daily_bars(
        rows, [after_anchor, late_available, cash_div],
        anchor="2025-06-10", as_of="2025-06-11T00:00:00Z",
    )
    assert adjusted == rows
    assert meta["applied_actions"] == []


def test_corrected_action_supersedes_earlier_version_and_symbol_without_action_is_identical():
    rows = [
        _bar("0050.TW", "2025-06-10", 188.0, 189.0, 187.0, 188.65, 10_000.0, 1_886_500.0),
        _bar("0050.TW", "2025-06-18", 47.4, 47.7, 47.2, 47.57, 40_000.0, 1_902_800.0),
        _bar("2330.TW", "2025-06-10", 900.0, 910.0, 895.0, 905.0, 20_000.0, 18_100_000.0),
        _bar("2330.TW", "2025-06-18", 915.0, 920.0, 910.0, 918.0, 21_000.0, 19_278_000.0),
    ]
    v1 = _action(
        symbol="0050", kind="split", effective="2025-06-18",
        price_factor=47.16 / 188.65, quantity_factor=4.0,
        available_time="2025-06-17T12:00:00Z", revision_id=1,
    )
    v2 = _action(
        symbol="0050", kind="split", effective="2025-06-18",
        price_factor=47.20 / 188.65, quantity_factor=4.0,
        available_time="2025-06-18T02:00:00Z", revision_id=2, supersedes_revision=1,
    )
    # Before correction cutoff: v1 applies.
    adj_before, meta_before = pa.adjust_daily_bars(rows, [v1, v2], anchor="2025-06-18", as_of="2025-06-17T23:00:00Z")
    assert math.isclose(adj_before[0]["close"], 47.16, rel_tol=1e-12)
    assert meta_before["applied_actions"][0]["version"] == 1
    # After correction cutoff: v2 supersedes v1.
    adj_after, meta_after = pa.adjust_daily_bars(rows, [v1, v2], anchor="2025-06-18", as_of="2025-06-19T00:00:00Z")
    assert math.isclose(adj_after[0]["close"], 47.20, rel_tol=1e-12)
    assert meta_after["applied_actions"][0]["version"] == 2
    assert meta_before["digest"] != meta_after["digest"]
    # Symbol with no action (2330.TW) is byte-for-byte / value-identical to raw rows.
    assert adj_after[2] == rows[2] and adj_after[3] == rows[3]


def test_reader_failure_and_timeout_fail_closed(tmp_path, monkeypatch):
    # Missing corporate-action index fails closed.
    with pytest.raises(pa.PriceAdjustmentError) as missing:
        pa.read_corporate_actions_for_window(tmp_path, ["0050.TW"], "2025-06-01", "2025-06-30")
    assert missing.value.code == "corporate_action_reader_unavailable"

    # Timeout fails closed with named reason.
    def slow_read(*args, **kwargs):
        time.sleep(0.3)
        return {"actions": []}

    monkeypatch.setattr(pa, "read_corporate_actions", slow_read)
    with pytest.raises(pa.PriceAdjustmentError) as timed_out:
        pa.read_corporate_actions_for_window(
            tmp_path, ["0050.TW"], "2025-06-01", "2025-06-30", timeout_seconds=0.02,
        )
    assert timed_out.value.code == "corporate_action_reader_timeout"


def test_pinned_adjustment_reproduces_pinned_version_and_fails_closed_if_missing(tmp_path):
    v1 = _action(
        symbol="0050", kind="split", effective="2025-06-18",
        price_factor=47.16 / 188.65, quantity_factor=4.0,
        available_time="2025-06-17T12:00:00Z", revision_id=1,
    )
    persist_verified_actions(tmp_path, [{k: v for k, v in v1.items() if k not in ("revision_id", "supersedes_revision")}])

    plan = pa.plan_price_adjustment(
        tmp_path, ["0050.TW", "2330.TW"], "2025-06-01", "2025-06-20", as_of="2025-06-17T18:00:00Z",
    )
    assert len(plan["applied_actions"]) == 1
    assert plan["applied_actions"][0]["version"] == 1

    # A correction and a brand-new action arrive later.
    v2 = copy.deepcopy(v1)
    v2.update(available_time="2025-06-25T12:00:00Z", price_factor=47.30 / 188.65)
    other = _action(
        symbol="2330", kind="split", effective="2025-06-19",
        price_factor=0.5, quantity_factor=2.0, available_time="2025-06-25T12:00:00Z",
    )
    persist_verified_actions(
        tmp_path,
        [{k: v for k, v in row.items() if k not in ("revision_id", "supersedes_revision")} for row in (v2, other)],
    )

    # Re-resolving the pinned plan re-applies v1 only, never silently picking up v2 or 2330's action.
    pinned_rows, pinned_record = pa.resolve_pinned_actions(
        tmp_path, ["0050.TW", "2330.TW"], "2025-06-01", "2025-06-20", plan,
    )
    assert len(pinned_rows) == 1
    assert pinned_rows[0]["revision_id"] == 1
    assert math.isclose(pinned_rows[0]["price_factor"], 47.16 / 188.65, rel_tol=1e-12)
    assert pinned_record["digest"] == plan["digest"]
    assert pinned_record["resolution"] == "pinned"

    # If the pinned revision can no longer be read (e.g., deleted from sqlite), fail closed.
    db_path = ca_reader._path(tmp_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM revisions WHERE seq = 1")
    with pytest.raises(pa.PriceAdjustmentError) as exc:
        pa.resolve_pinned_actions(tmp_path, ["0050.TW", "2330.TW"], "2025-06-01", "2025-06-20", plan)
    assert exc.value.code == "pinned_price_adjustment_unavailable"
