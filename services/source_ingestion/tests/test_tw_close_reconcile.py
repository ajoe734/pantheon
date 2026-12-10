"""TW-SAME-DAY-CLOSE-VIA-COLLECTOR-20261112: collector close admission, official-wins comparison, preflight.

Official rows come from the recorded OpenAPI-style price payload used by the Taiwan official connector
tests; the collector close uses the recorded MI_INDEX website page values (same fields/URL shape).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from services.execution.market_snapshot_admission import admit_market_snapshot
from services.source_ingestion import controller_worker
from services.source_ingestion.connectors.taiwan_official import TaiwanOfficialMarketDatasetAdapter
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
from services.source_ingestion.tests.test_collector_bundle_connector import (
    _TWSE_ROW,
    _market_files,
    adapter_for,
)
from services.source_ingestion.tests.test_taiwan_official_connectors import TWSE_PRICE_HISTORY_PAYLOAD
from services.source_ingestion.tw_close_reconcile import (
    collector_close_lineage,
    compare_close,
    covered_collector_close_session,
)

TWSE = "collector-tw-twse-price-history"
TPEX = "collector-tw-tpex-price-history"
MI_INDEX_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20260611&type=ALLBUT0999&response=json"
DAILY_QUOTES_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/06/11&id=&response=json"
# recorded official history: 2330.TWSE 2026-06-09 close 950.0, 2026-06-10 close 955.0
OFFICIAL_LATEST = ("2026-06-10", 955.0)


def _official_records():
    return TaiwanOfficialMarketDatasetAdapter(max_records=10).records_from_price_history_payload(
        "2330.TWSE", "TWSE", TWSE_PRICE_HISTORY_PAYLOAD,
        api_endpoint="https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", trace_id="official",
    )


def _collector_records(tmp_path, rows, *, source_id=TWSE):
    if len(rows) == 1:  # the shared bundle helper builds exactly two items; the second is another symbol
        rows = [*rows, {**rows[0], "symbol": "2454", "security_name": "聯發科"}]
    files, entry = _market_files(source_id, rows)
    adapter = adapter_for(files, [entry], tmp_path, source_id=source_id, source_type="market", platform=None,
                          attribution_required=True, dataset="tw_price_daily")
    return adapter.pull().records


def _row(trade_date, close, url=MI_INDEX_URL):
    return {**_TWSE_ROW, "trade_date": trade_date, "close": close, "url": url}


def _store(tmp_path):
    return LatestMarketSnapshotStore(tmp_path / "snapshots.jsonl")


def _snap(store):
    return store.get("2330.TWSE")


def test_lineage_requires_collector_source_exchange_endpoint_and_digest():
    good = {"provisional": True, "official": False, "collector_source_id": TWSE, "exchange_endpoint": MI_INDEX_URL,
            "bundle_sha256": "a" * 64, "trade_date": "2026-06-11"}
    assert collector_close_lineage({"collector_close": good})["exchange_endpoint"] == MI_INDEX_URL
    for key, bad in (("collector_source_id", "collector-other"), ("exchange_endpoint", "https://example.test/x"),
                     ("bundle_sha256", "short"), ("trade_date", "")):
        assert collector_close_lineage({"collector_close": {**good, key: bad}}) is None
    assert collector_close_lineage({"collector_close": {**good, "official": True}}) is None


def test_collector_close_for_newest_session_is_admitted_with_named_lineage(tmp_path):
    store = _store(tmp_path)
    store.append_normalized_records(_official_records(), ingest_run_id="official-run", observed_at="2026-06-10T10:00:00Z")
    relayed = _collector_records(tmp_path, [_row("2026-06-11", 960.0)])
    store.append_normalized_records(relayed, ingest_run_id="collector-run", observed_at="2026-06-11T07:00:00Z")
    public = _snap(store).to_public_dict()
    close = public["lineage"]["collector_close"][0]
    assert close["collector_source_id"] == TWSE and close["exchange_endpoint"] == MI_INDEX_URL
    assert len(close["bundle_sha256"]) == 64 and close["trade_date"] == "2026-06-11"
    assert public["closes"][-1] == 960.0
    # 15:00 Taipei on the session day: the relayed close is admitted (the official row is not out yet).
    # The recorded calendar-evidence fixture was fetched after this simulated clock, so drop it here;
    # evidence retention is covered by test_collector_close_keeps_prior_governed_calendar_evidence.
    public = {k: v for k, v in public.items() if k != "calendar_evidence"}
    decision = admit_market_snapshot(public, expected_symbol="2330.TWSE", max_age_seconds=86400,
                                     now_iso="2026-06-11T07:00:00Z")
    assert decision.admitted, decision
    # without the collector close the same afternoon is stale: behaviour without collector data is unchanged
    only = LatestMarketSnapshotStore(tmp_path / "official-only.jsonl")
    only.append_normalized_records(_official_records(), ingest_run_id="o", observed_at="2026-06-11T07:00:00Z")
    stale = admit_market_snapshot(only.get("2330.TWSE").to_public_dict(), expected_symbol="2330.TWSE",
                                  max_age_seconds=86400, now_iso="2026-06-11T07:00:00Z")
    assert not stale.admitted and stale.reason_code != "market_input_non_official_lineage"


def test_relayed_close_with_incomplete_lineage_is_not_admitted_and_not_a_non_official_pause(tmp_path):
    store = _store(tmp_path)
    store.append_normalized_records(_official_records(), ingest_run_id="o", observed_at="2026-06-10T10:00:00Z")
    store.append_normalized_records(_collector_records(tmp_path, [_row("2026-06-11", 960.0)]),
                                    ingest_run_id="c", observed_at="2026-06-11T07:00:00Z")
    public = _snap(store).to_public_dict()
    public["lineage"]["collector_close"][0]["bundle_sha256"] = ""
    decision = admit_market_snapshot(public, expected_symbol="2330.TWSE", max_age_seconds=86400,
                                     now_iso="2026-06-11T07:00:00Z")
    assert not decision.admitted and decision.reason_code == "market_input_stale"


def test_collector_row_with_foreign_endpoint_never_enters_the_projection(tmp_path):
    store = _store(tmp_path)
    store.append_normalized_records(_official_records(), ingest_run_id="o", observed_at="2026-06-10T10:00:00Z")
    bad = _collector_records(tmp_path, [_row("2026-06-11", 960.0, url="https://example.test/page")])
    result = store.append_normalized_records(bad, ingest_run_id="c", observed_at="2026-06-11T07:00:00Z")
    assert result["accepted_record_count"] == 0
    assert _snap(store).closes[-1] == OFFICIAL_LATEST[1]


@pytest.mark.parametrize("collector_close,outcome", [(955.0, "agree"), (957.5, "mismatch")])
def test_official_row_replaces_collector_close_and_comparison_is_recorded(tmp_path, collector_close, outcome):
    store = _store(tmp_path)
    old = [r for r in _official_records() if r.metadata["normalized_row"]["date"] == "2026-06-09"]
    store.append_normalized_records(old, ingest_run_id="o1", observed_at="2026-06-09T10:00:00Z")
    store.append_normalized_records(_collector_records(tmp_path, [_row("2026-06-10", collector_close)]),
                                    ingest_run_id="c", observed_at="2026-06-10T07:00:00Z")
    assert _snap(store).closes[-1] == collector_close
    store.append_normalized_records(_official_records(), ingest_run_id="o2", observed_at="2026-06-11T01:00:00Z")
    snap = _snap(store)
    assert snap.closes == (950.0, 955.0)  # official kept either way, one point per session
    assert "collector_close" not in snap.lineage
    readback = snap.to_public_dict()["close_reconciliation"]
    assert readback["compared"] == 1
    if outcome == "agree":
        assert readback["agreed"] == 1 and readback["mismatched"] == 0
    else:
        mismatch = readback["mismatches"][0]
        assert mismatch["reason_code"] == "collector_close_mismatch" and mismatch["kept"] == "official"
        assert (mismatch["collector_close"], mismatch["official_close"]) == (957.5, 955.0)
        assert mismatch["exchange_endpoint"] == MI_INDEX_URL


def test_collector_row_never_replaces_or_hides_an_official_row(tmp_path):
    store = _store(tmp_path)
    store.append_normalized_records(_official_records(), ingest_run_id="o", observed_at="2026-06-11T01:00:00Z")
    before = _snap(store)
    late = _collector_records(tmp_path, [_row("2026-06-10", 999.0)])
    store.append_normalized_records(late, ingest_run_id="c", observed_at="2026-06-11T02:00:00Z")
    after = _snap(store)
    assert after.closes == before.closes == (950.0, 955.0)
    assert "collector_close" not in after.lineage and not after.close_reconciliation


def test_compare_close_is_exact_to_four_decimals():
    lin = {"collector_source_id": TWSE, "exchange_endpoint": MI_INDEX_URL, "bundle_sha256": "b" * 64}
    assert compare_close(symbol="2330.TWSE", trade_date="2026-06-10", collector_close=955.00001,
                         official_close=955.0, lineage=lin)["outcome"] == "agree"
    assert compare_close(symbol="2330.TWSE", trade_date="2026-06-10", collector_close=955.01,
                         official_close=955.0, lineage=lin)["outcome"] == "mismatch"


def _collector_item(connector_id, trade_date, url, *, run_id="run-close", receipt_run_id=None, finished="2026-06-11T07:00:00Z"):
    receipt_run_id = run_id if receipt_run_id is None else receipt_run_id
    event = f"{trade_date}T06:30:00Z"
    return {
        "connector_id": connector_id,
        "latest_source_record": {
            "connector_id": connector_id, "status": "normalized",
            "metadata": {
                "trade_date": trade_date,
                "collector": {"source_id": connector_id, "bundle_status": "complete", "bundle_sha256": "c" * 64},
                "collector_close": {
                    "provisional": True, "official": False, "collector_source_id": connector_id,
                    "exchange_endpoint": url, "bundle_sha256": "c" * 64, "trade_date": trade_date},
            },
            "provenance": {"source_ingest_run_id": run_id, "event_time": event,
                           "available_time": f"{trade_date}T06:50:00Z"},
        },
        "latest_source_record_receipt": {"ingest_run_id": receipt_run_id, "connector_id": connector_id,
                                         "status": "completed", "finished_at": finished},
        # connector-level freshness must never be borrowed
        "freshness": {"last_success_at": "2026-06-12T09:00:00Z"},
    }


def test_preflight_cover_needs_both_exchanges_on_the_same_session():
    both = [_collector_item(TWSE, "2026-06-11", MI_INDEX_URL), _collector_item(TPEX, "2026-06-11", DAILY_QUOTES_URL)]
    cover = covered_collector_close_session(both)
    assert cover["trade_date"] == "2026-06-11" and len(cover["lineage"]) == 2
    assert covered_collector_close_session(both[:1]) is None
    assert covered_collector_close_session(
        [both[0], _collector_item(TPEX, "2026-06-10", DAILY_QUOTES_URL)]) is None
    assert covered_collector_close_session(
        [both[0], _collector_item(TPEX, "2026-06-11", "https://example.test/x")]) is None


def test_preflight_helpers_stamp_session_close_and_event_time_in_utc():
    assert controller_worker._collector_cover_session_close("2026-06-11") == datetime(2026, 6, 11, 5, 30, tzinfo=timezone.utc)
    assert controller_worker._collector_cover_event_time("2026-06-11") == datetime(2026, 6, 11, 6, 30, tzinfo=timezone.utc)


def test_collector_close_keeps_prior_governed_calendar_evidence(tmp_path):
    store = _store(tmp_path)
    old = [r for r in _official_records() if r.metadata["normalized_row"]["date"] == "2026-06-09"]
    store.append_normalized_records(old, ingest_run_id="o1", observed_at="2026-06-09T10:00:00Z")
    before = _snap(store).calendar_evidence
    store.append_normalized_records(_collector_records(tmp_path, [_row("2026-06-10", 955.0)]),
                                    ingest_run_id="c", observed_at="2026-06-10T07:00:00Z")
    after = _snap(store)
    assert after.closes[-1] == 955.0 and after.calendar_evidence == before


def test_cover_binds_receipt_to_the_covered_record_run_and_never_borrows_freshness():
    both = [_collector_item(TWSE, "2026-06-11", MI_INDEX_URL, finished="2026-06-11T07:00:00Z"),
            _collector_item(TPEX, "2026-06-11", DAILY_QUOTES_URL, finished="2026-06-11T06:55:00Z")]
    cover = covered_collector_close_session(both)
    assert cover["receipt_at"] == datetime(2026, 6, 11, 6, 55, tzinfo=timezone.utc)
    # receipt of a different (backfill) run does not attest the selected close
    other = _collector_item(TPEX, "2026-06-11", DAILY_QUOTES_URL, receipt_run_id="run-backfill")
    assert covered_collector_close_session([both[0], other]) is None
    # missing receipt -> fail closed even though connector freshness looks fine
    missing = _collector_item(TPEX, "2026-06-11", DAILY_QUOTES_URL)
    missing["latest_source_record_receipt"] = None
    assert covered_collector_close_session([both[0], missing]) is None
    # fetch after the receipt, or event outside the trade date, is unpaired
    late = _collector_item(TPEX, "2026-06-11", DAILY_QUOTES_URL, finished="2026-06-11T06:40:00Z")
    assert covered_collector_close_session([both[0], late]) is None
    bad = _collector_item(TPEX, "2026-06-11", DAILY_QUOTES_URL)
    bad["latest_source_record"]["provenance"]["event_time"] = "2026-06-10T06:30:00Z"
    assert covered_collector_close_session([both[0], bad]) is None


# --- retained collector close after a later healthy backfill run (terminal readback) ---

def _terminal_collector_actual(*, close_run="run-close", receipt_run=None, backfill_run="run-backfill", finished="2026-06-11T07:00:00Z"):
    from services.source_ingestion.tests import test_controller_worker as tcw

    base = tcw._collector_actual()
    base["captured_at"] = "2026-06-11T08:00:00Z"
    template = base["connectors"][0]
    connectors = []
    for cid, url in ((TWSE, MI_INDEX_URL), (TPEX, DAILY_QUOTES_URL)):
        item = json.loads(json.dumps(template))
        close = _collector_item(cid, "2026-06-11", url, run_id=close_run, receipt_run_id=receipt_run, finished=finished)
        item["connector_id"] = cid
        item["connector"]["connector_id"] = cid
        item["connector"]["metadata"]["definition_id"] = cid
        item["schedule"]["connector_id"] = cid
        item["source_health"]["source_id"] = cid
        item["source_health"]["metadata"]["last_ingest_run_id"] = backfill_run
        item["freshness"].update(
            {"status": "fresh", "last_success_at": "2026-06-11T07:40:00Z",
             "latest_run": {"ingest_run_id": backfill_run, "status": "completed"}}
        )
        rec = item["latest_source_record"]
        rec["connector_id"] = cid
        rec["status"] = "normalized"
        rec["metadata"] = close["latest_source_record"]["metadata"]
        rec["provenance"].update(close["latest_source_record"]["provenance"])
        rec["provenance"]["tenant_id"] = "tenant-a"
        item["latest_source_record_receipt"] = close["latest_source_record_receipt"]
        connectors.append(item)
    base["connectors"] = connectors
    return base, tcw


def _run_terminal(actual, tcw):
    reconcile = tcw._collector_reconcile(TWSE, TPEX)
    cs = actual["controller_state"]
    return controller_worker._validate_terminal_readback(
        reconcile=reconcile, schedule=tcw._schedule(), actual=actual,
        expected_controller_id=cs["controller_id"], expected_sequence_no=cs["sequence_no"],
        expected_deployment=cs["deployment"], collector_connector_ids=(TWSE, TPEX),
        now=datetime(2026, 6, 11, 8, 0, tzinfo=timezone.utc),
    )


def test_terminal_accepts_retained_close_after_later_healthy_backfill():
    actual, tcw = _terminal_collector_actual()
    _run_terminal(actual, tcw)


@pytest.mark.parametrize("kwargs", [{"receipt_run": "run-other"}, {"finished": "2026-06-11T06:40:00Z"}])
def test_terminal_rejects_retained_close_without_own_run_receipt(kwargs):
    actual, tcw = _terminal_collector_actual(**kwargs)
    with pytest.raises(controller_worker.ControllerTickError, match="record_run_mismatch"):
        _run_terminal(actual, tcw)


def test_terminal_still_rejects_unhealthy_current_run_with_retained_close():
    actual, tcw = _terminal_collector_actual()
    actual["connectors"][0]["freshness"]["latest_run"]["status"] = "failed"
    with pytest.raises(controller_worker.ControllerTickError, match="latest_run_not_completed"):
        _run_terminal(actual, tcw)


# --- TW-SAME-DAY-CLOSE-CADENCE: official cadence uses the verified same-day close cover ---

OFFICIAL = "tw-twse-tpex-official-market"


def _shift_dates(obj):
    """Move the shared 2026-06 fixture into the governed 2026-11 calendar window (valid evidence)."""
    text = json.dumps(obj)
    for old, new in (("2026-06-11", "2026-11-27"), ("2026-06-10", "2026-11-26"), ("2026-06-09", "2026-11-25")):
        text = text.replace(old, new)
    return json.loads(text)


def _official_stale_with_covers(**kwargs):
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

    kwargs = {k: (v.replace("2026-06-11", "2026-11-27") if isinstance(v, str) else v) for k, v in kwargs.items()}
    actual, tcw = _terminal_collector_actual(**kwargs)
    actual = _shift_dates(actual)
    item = json.loads(json.dumps(actual["connectors"][0]))
    item["connector_id"] = OFFICIAL
    item["connector"]["connector_id"] = OFFICIAL
    item["connector"]["metadata"]["definition_id"] = OFFICIAL
    item["schedule"]["connector_id"] = OFFICIAL
    item["schedule"]["interval_seconds"] = 86400
    item["freshness"].update(
        {"status": "stale", "staleness_seconds": 177204, "last_success_at": "2026-11-27T06:00:00Z",
         "latest_run": {"ingest_run_id": "run-official", "status": "completed"}}
    )
    item["source_health"]["source_id"] = OFFICIAL
    item["source_health"]["metadata"]["last_ingest_run_id"] = "run-official"
    rec = item["latest_source_record"]
    rec.update({"connector_id": OFFICIAL, "source_id": "tw-official:tw_price_daily:TWSE:2330:prior", "status": "normalized"})
    rec["metadata"] = {"calendar_evidence": governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-11-26")}
    rec["provenance"] = {
        "provider": "TWSE OpenAPI", "dataset": tcw.DATASET, "available_time": "2026-11-26T05:30:00Z",
        "api_endpoint": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "access_scope": "public",
        "license_scope": "official_reference", "schema_hash": "tw_price_daily.v1", "source_ingest_run_id": "run-official",
    }
    item["latest_source_record_receipt"] = None
    actual["connectors"].append(item)
    return actual, tcw


def _run_official(actual, tcw):
    reconcile = tcw._collector_reconcile(TWSE, TPEX, OFFICIAL)
    cs = actual["controller_state"]
    return controller_worker._validate_terminal_readback(
        reconcile=reconcile, schedule=tcw._schedule(), actual=actual,
        expected_controller_id=cs["controller_id"], expected_sequence_no=cs["sequence_no"],
        expected_deployment=cs["deployment"], collector_connector_ids=(TWSE, TPEX),
        now=datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc),
    )


def _official_tokens(actual, tcw):
    try:
        _run_official(actual, tcw)
    except controller_worker.ControllerTickError as exc:
        return str(exc)
    return ""


def test_official_cadence_accepts_stale_official_row_with_both_fresh_verified_closes():
    actual, tcw = _official_stale_with_covers()
    _run_official(actual, tcw)  # must return successfully (terminal acceptance)


def test_official_cadence_still_rejects_without_cover_or_with_one_venue():
    actual, tcw = _official_stale_with_covers()
    actual["connectors"][1]["latest_source_record_receipt"] = None  # one venue lacks a receipt
    assert OFFICIAL + ":freshness_outside_cadence" in _official_tokens(actual, tcw)
    actual, tcw = _official_stale_with_covers(receipt_run="run-other")
    assert OFFICIAL + ":freshness_outside_cadence" in _official_tokens(actual, tcw)


def test_official_cadence_rejects_prior_session_cover():
    actual, tcw = _official_stale_with_covers()
    cs = actual["controller_state"]
    # Mon 23:30Z: the Monday collector close is due (12:1xZ) but only the Friday cover exists.
    actual["captured_at"] = "2026-11-30T23:30:00Z"
    with pytest.raises(controller_worker.ControllerTickError, match="freshness_outside_cadence"):
        controller_worker._validate_terminal_readback(
            reconcile=tcw._collector_reconcile(TWSE, TPEX, OFFICIAL), schedule=tcw._schedule(), actual=actual,
            expected_controller_id=cs["controller_id"], expected_sequence_no=cs["sequence_no"],
            expected_deployment=cs["deployment"], collector_connector_ids=(TWSE, TPEX),
            now=datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc))


def test_official_cadence_rejects_mismatched_dates():
    actual, tcw = _official_stale_with_covers()
    bad = _collector_item(TPEX, "2026-11-26", DAILY_QUOTES_URL)
    actual["connectors"][1]["latest_source_record"] = bad["latest_source_record"] | {
        "provenance": {**actual["connectors"][1]["latest_source_record"]["provenance"], **bad["latest_source_record"]["provenance"]}}
    assert OFFICIAL + ":freshness_outside_cadence" in _official_tokens(actual, tcw)


def test_official_cadence_rejects_future_receipt_cover():
    actual, tcw = _official_stale_with_covers(finished="2026-11-27T09:00:00Z")
    assert OFFICIAL + ":freshness_outside_cadence" in _official_tokens(actual, tcw)


@pytest.mark.parametrize("future_index", [0, 1])
def test_official_cadence_rejects_asymmetric_future_receipt(future_index):
    actual, tcw = _official_stale_with_covers()
    actual["connectors"][future_index]["latest_source_record_receipt"]["finished_at"] = "2026-11-27T09:00:00Z"
    assert OFFICIAL + ":freshness_outside_cadence" in _official_tokens(actual, tcw)


def test_official_cadence_accepts_when_both_receipts_are_past():
    actual, tcw = _official_stale_with_covers()
    actual["connectors"][1]["latest_source_record_receipt"]["finished_at"] = "2026-11-27T07:30:00Z"
    _run_official(actual, tcw)  # must return successfully (terminal acceptance)


# --- TW-OFFICIAL-READBACK-PUBLISHED-SESSION-COVER-20261207: governed-calendar cover tests ---


def test_official_cover_accepted_day_after_exchange_holiday():
    # 2026-10-09 is an exchange holiday: on Monday 10-12 the latest closed session is Thursday 10-08.
    actual, tcw = _official_stale_with_covers()
    text = json.dumps(actual).replace("2026-11-27", "2026-10-08").replace("2026-11-26", "2026-10-07")
    actual = json.loads(text)
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

    actual["connectors"][2]["latest_source_record"]["metadata"]["calendar_evidence"] = (
        governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-10-07")
    )
    actual["captured_at"] = "2026-10-12T01:00:00Z"
    cs = actual["controller_state"]
    kwargs = dict(
        reconcile=tcw._collector_reconcile(TWSE, TPEX, OFFICIAL), schedule=tcw._schedule(), actual=actual,
        expected_controller_id=cs["controller_id"], expected_sequence_no=cs["sequence_no"],
        expected_deployment=cs["deployment"], collector_connector_ids=(TWSE, TPEX),
    )
    controller_worker._validate_terminal_readback(now=datetime(2026, 10, 12, 1, 0, tzinfo=timezone.utc), **kwargs)
    # Tuesday morning the latest closed session moves to Monday, so the same cover is stale.
    actual["captured_at"] = "2026-10-13T01:00:00Z"
    with pytest.raises(controller_worker.ControllerTickError, match="freshness_outside_cadence"):
        controller_worker._validate_terminal_readback(now=datetime(2026, 10, 13, 1, 0, tzinfo=timezone.utc), **kwargs)


def test_official_cadence_invalid_interval_still_fails_closed_with_current_cover():
    actual, tcw = _official_stale_with_covers()
    actual["connectors"][2]["schedule"]["interval_seconds"] = 0
    assert OFFICIAL + ":freshness_outside_cadence" in _official_tokens(actual, tcw)


def _official_tokens_at(actual, tcw, now):
    cs = actual["controller_state"]
    actual["captured_at"] = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    try:
        controller_worker._validate_terminal_readback(
            reconcile=tcw._collector_reconcile(TWSE, TPEX, OFFICIAL), schedule=tcw._schedule(), actual=actual,
            expected_controller_id=cs["controller_id"], expected_sequence_no=cs["sequence_no"],
            expected_deployment=cs["deployment"], collector_connector_ids=(TWSE, TPEX), now=now)
    except controller_worker.ControllerTickError as exc:
        return str(exc)
    return ""


def _utc(y, m, d, h, mi):
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("now", "cover_date", "ok"),
    [
        # Thursday cover (prior session) before the collector captures the Friday close
        (_utc(2026, 11, 27, 6, 40), "2026-11-26", True),
        (_utc(2026, 11, 27, 7, 40), "2026-11-26", True),
        (_utc(2026, 11, 27, 10, 50), "2026-11-26", True),
        # Friday 23:30Z: same-day cover passes, missed capture (Thursday cover) fails
        (_utc(2026, 11, 27, 23, 30), "2026-11-27", True),
        (_utc(2026, 11, 27, 23, 30), "2026-11-26", False),
        # Monday morning (Taipei) refreshes with the Friday cover
        (_utc(2026, 11, 29, 23, 30), "2026-11-27", True),
        (_utc(2026, 11, 30, 0, 25), "2026-11-27", True),
        (_utc(2026, 11, 30, 6, 40), "2026-11-27", True),
        (_utc(2026, 11, 30, 10, 50), "2026-11-27", True),
        # Monday after capture lag with only the Friday cover: missed
        (_utc(2026, 11, 30, 23, 30), "2026-11-27", False),
        # cover newer than the lag-adjusted expected session (not newer than latest closed)
        (_utc(2026, 11, 27, 10, 50), "2026-11-27", True),
    ],
)
def test_official_cover_judged_by_latest_due_session(now, cover_date, ok):
    actual, tcw = _official_stale_with_covers()
    if cover_date != "2026-11-27":
        actual = json.loads(json.dumps(actual).replace("2026-11-27", cover_date))
    tokens = _official_tokens_at(actual, tcw, now)
    assert (OFFICIAL + ":freshness_outside_cadence" not in tokens) is ok, tokens


def test_fresh_official_connector_not_clobbered_by_prior_session_cover():
    actual, tcw = _official_stale_with_covers()
    # Prior-session cover on Monday 23:30Z fails the cover, but a fresh official row still passes.
    actual["connectors"][2]["freshness"].update({"status": "fresh", "staleness_seconds": 3600})
    actual = json.loads(json.dumps(actual).replace("2026-11-27", "2026-11-26"))
    tokens = _official_tokens_at(actual, tcw, _utc(2026, 11, 27, 23, 30))
    assert OFFICIAL + ":freshness_outside_cadence" not in tokens, tokens


# SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210: a daily price is available from its publication, so the
# fetch proofs and the connector freshness read the capture time.
def test_close_lineage_fetch_proof_and_freshness_use_the_capture_time(tmp_path):
    from services.source_ingestion.pipeline import source_timestamp_state_for_result
    from types import SimpleNamespace

    records = _collector_records(tmp_path, [_row("2026-06-11", 950.0)])
    meta = records[0].metadata
    assert meta["available_time"] == meta["event_time"] and "collector_capture_time" in meta
    stamp, status = source_timestamp_state_for_result(
        SimpleNamespace(records=records), now=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert stamp == meta["collector_capture_time"] and status == "valid"
