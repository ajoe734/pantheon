"""A passing aggregate cannot prove that every quarantined minute was re-fetched."""

import json
from datetime import timedelta

import pytest

from services.source_ingestion.intraday_reconcile import (
    OfficialDaily,
    read_reconciled_rows,
    read_record,
    readmit_after_refetch,
)
from services.source_ingestion.tests.test_intraday_reconcile import (
    CFG, DAY, FETCHED, NOW, _bars, _official, _run, _store,
)

SYMBOL = "2330"
FRESH = f"{DAY}T09:30:00Z"
DECISION = NOW + timedelta(hours=1)


@pytest.fixture
def quarantined(tmp_path):
    store = _store(tmp_path)
    official = OfficialDaily([_official()], [DAY])
    store.put_symbol_day(SYMBOL, DAY, _bars(close=120.0))
    assert _run(store, official).outcome == "fail"
    record = json.loads(store.quarantine_path(SYMBOL, DAY).read_text())
    assert record["quarantined_at"] == f"{DAY}T09:00:00Z"
    assert record["resolved_at"] is None
    return store, official


def _snapshot(store):
    return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in store.root.rglob("*") if p.is_file()}


def _assert_rejected(quarantined, rows, decision=DECISION):
    store, official = quarantined
    before = _snapshot(store)
    result = readmit_after_refetch(
        store, official, SYMBOL, DAY, rows, CFG, clock=lambda: decision,
        raw_envelope={"fetched_at": FRESH, "raw_rows": [{"a": 1}], "response_content_hash": "retry"},
    )
    assert (result.outcome, result.reason) == ("fail", "refetch_not_after_quarantine")
    assert store.symbol_day_status(SYMBOL, DAY) == "quarantined"
    assert store.read_rows(SYMBOL, DAY) == []
    assert read_reconciled_rows(store, SYMBOL, DAY) == []
    assert _snapshot(store) == before  # includes the unresolved quarantine and any raw or sidecar writes


@pytest.mark.parametrize("reverse", [False, True])
def test_one_fresh_row_cannot_readmit_270_old_rows(quarantined, reverse):
    rows = _bars()
    rows[-1]["fetched_at"] = FRESH
    _assert_rejected(quarantined, rows[::-1] if reverse else rows)


@pytest.mark.parametrize("stamp", [
    None, "", "bad", DAY, f"{DAY}T17:30:00", FETCHED, f"{DAY}T17:00:00+08:00",
    f"{DAY}T10:00:00.000001Z", "0001-01-01T00:00:00+08:00",
    f"{DAY}T10:30:00+00:60", f"{DAY}T10:00:00.0000001Z",
])
def test_one_unproven_row_rejects_batch(quarantined, stamp):
    rows = _bars(fetched=FRESH)
    if stamp is None:
        del rows[135]["fetched_at"]
    else:
        rows[135]["fetched_at"] = stamp
    _assert_rejected(quarantined, rows)


def test_empty_refetch_cannot_use_envelope_time(quarantined):
    _assert_rejected(quarantined, [])


def test_decision_needs_a_timezone(quarantined):
    _assert_rejected(quarantined, _bars(fetched=FRESH), DECISION.replace(tzinfo=None))


@pytest.mark.parametrize("stamp", [None, "bad", DAY, f"{DAY}T17:00:00"])
def test_unverifiable_quarantine_keeps_day_closed(quarantined, stamp):
    store, _ = quarantined
    path = store.quarantine_path(SYMBOL, DAY)
    record = json.loads(path.read_text())
    if stamp is None:
        del record["quarantined_at"]
    else:
        record["quarantined_at"] = stamp
    path.write_text(json.dumps(record))
    _assert_rejected(quarantined, _bars(fetched=FRESH))


@pytest.mark.parametrize("latest,expected", [
    (FRESH, FRESH),
    (f"{DAY}T09:30:00.000001Z", f"{DAY}T09:30:00.000001Z"),
    (f"{DAY}T18:00:00+08:00", f"{DAY}T10:00:00Z"),
])
def test_valid_refetch_keeps_latest_fetch_and_real_availability(quarantined, latest, expected):
    store, official = quarantined
    rows = _bars(fetched=FRESH)
    rows[135]["fetched_at"] = latest
    result = readmit_after_refetch(store, official, SYMBOL, DAY, rows[::-1], CFG, clock=lambda: DECISION)
    assert result.outcome == "pass"
    assert read_record(store, SYMBOL, DAY)["fetched_at"] == expected
    assert result.reconciled_at == result.bar_availability_ts == f"{DAY}T10:00:00Z"
    visible = read_reconciled_rows(store, SYMBOL, DAY)
    assert len(visible) == 271
    assert all(r["replication_eligible"] and r["bar_availability_ts"] == result.reconciled_at for r in visible)
    assert [r["fetched_at"] for r in visible] == [r["fetched_at"] for r in rows]
