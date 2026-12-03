"""COLLECTOR-HISTORY-PARTIAL-BUNDLE-RESOLUTION-20261120: a producer-partial price bundle is
resolved only by a complete bundle of the same trade date or by a both-venue confirmed closure."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.connectors.collector_bundle import (
    BREADTH_COUNT_KEYS, BREADTH_GROUPS, COLLECTOR_BUNDLE_ADAPTER_TOKEN,
    CollectorBundleAdapter, compute_bundle_sha256, read_market_closures,
)
from services.source_ingestion.tests.test_collector_bundle_connector import FakeTransport, _TWSE_ROW

TWSE = "collector-tw-twse-price-history"
TPEX = "collector-tw-tpex-price-history"
BREADTH = "collector-tw-twse-index-breadth"
T86 = "collector-tw-twse-t86"
SUSPENSION = "collector-tw-trading-suspension"
_FIX = Path(__file__).resolve().parents[3] / "deploy/collector/tests/fixtures"


def bundle(source, run_id, trade_date, *, finished, rows=2, status="complete", reason=None):
    exchange = "TPEX" if source == TPEX else "TWSE"
    fixture = "tpex_daily_quotes_20261110.json" if exchange == "TPEX" else "twse_mi_index_20261110.json"
    table = json.loads((_FIX / fixture).read_text())
    table = table.get("tables", [table])[0]
    date = finished[:10]
    base = f"bundles/{source}/{date}/{run_id}"
    files, items, lines = {}, [], []
    for n in range(rows):
        symbol = f"{10000 + n}"
        normalized = {**_TWSE_ROW, "exchange": exchange, "symbol": symbol, "trade_date": trade_date}
        data = list(table["data"][0]); data[0] = symbol
        body = json.dumps({"date": trade_date.replace("-", ""), "fields": table["fields"], "data": [data],
                           "record": normalized}, ensure_ascii=False, sort_keys=True).encode()
        sha = hashlib.sha256(body).hexdigest()
        item_id = f"{source}-{run_id}-{symbol}"
        url = ("https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes" if exchange == "TPEX"
               else "https://www.twse.com.tw/exchangeReport/MI_INDEX")
        lines.append({"id": item_id, "url": url, "fetched_at": finished, **normalized})
        items.append({"item_id": item_id, "url": url, "http_status": 200, "content_sha256": sha,
                      "bytes": len(body), "raw_path": f"raw/{sha}.json"})
        files[f"{base}/raw/{sha}.json"] = body
    manifest = {"schema_version": "collector_bundle.v1", "source_id": source, "run_id": run_id,
                "collector_version": "1.0.0", "started_at": finished, "finished_at": finished,
                "fetch_policy_hash": "fixture", "robots_decision": "allowed", "terms_ref": "https://example.test/terms",
                "attribution": exchange, "status": status, "items": items,
                "bundle_sha256": compute_bundle_sha256([m["content_sha256"] for m in items])}
    if reason:
        manifest["reason"] = reason
    files[f"{base}/manifest.json"] = json.dumps(manifest).encode()
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in lines).encode()
    return files, {"source_id": source, "date": date, "run_id": run_id, "finished_at": finished}


def build(tmp_path, specs, *, source=TWSE, calendar=True, cadence=None):
    files, entries = {}, []
    for spec in specs:
        f, e = bundle(*spec[:3], **spec[3])
        files.update(f); entries.append(e)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    root = tmp_path / "store"
    if calendar:
        write_calendar(root, ["2026-01-01", "2026-02-17"])
    return CollectorBundleAdapter(connector_id=source, source_id=source, source_type="market",
                                  dataset="tw_price_daily", attribution_required=True, max_records=100,
                                  **({"cadence_seconds": cadence} if cadence else {}),
                                  transport=FakeTransport(files), raw_root=str(root))


def write_calendar(root, closed_days):
    part = root / "normalized" / "tw_trading_holidays" / "date=2026-01-01"
    part.mkdir(parents=True, exist_ok=True)
    endpoints = {"TWSE": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?",
                 "TPEx": "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?"}
    rows = [{"metadata": {"normalized_row": {"dataset": "tw_trading_holidays", "venue": v, "api_endpoint": ep + "x=1",
                                             "date": d, "closed": True}}}
            for d in closed_days for v, ep in endpoints.items()]
    (part / "run.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")


NO_DATA = {"status": "partial", "reason": "no_data_for_date", "rows": 0}


def closure_specs(day="2026-07-10", peer_status=NO_DATA, next_day="2026-07-13"):
    return [
        (TWSE, f"backfill-{day}", day, {"finished": "2026-11-11T09:33:18Z", **NO_DATA}),
        (TPEX, f"backfill-{day}", day, {"finished": "2026-11-11T09:30:00Z", **peer_status}),
        (TWSE, f"backfill-{next_day}", next_day, {"finished": "2026-11-11T09:40:00Z"}),
    ]


def test_confirmed_closure_is_skipped_and_recorded(tmp_path):
    adapter = build(tmp_path, closure_specs())
    result = adapter.pull(cursor="2026-11-11T09:00:00Z#backfill-2026-07-09")
    assert result.next_cursor.endswith("#backfill-2026-07-13") and result.complete
    assert {r.metadata["normalized_row"]["trade_date"] for r in result.records} == {"2026-07-13"}
    assert len(result.records) == 2
    [rec] = read_market_closures(tmp_path / "store" / "state")
    assert rec["trade_date"] == "2026-07-10" and rec["kind"] == "unscheduled_market_closure"
    assert rec["bundles"] == [f"{TPEX}:backfill-2026-07-10", f"{TWSE}:backfill-2026-07-10"]
    adapter.pull(cursor="2026-11-11T09:00:00Z#backfill-2026-07-09")  # replay does not duplicate
    assert len(read_market_closures(tmp_path / "store" / "state")) == 1
    assert (tmp_path / "store" / "state" / "market_closures.jsonl").stat().st_size < 600


def stalls(result):
    return result.next_cursor.endswith("|items=0") and not result.complete and not result.records


def test_resolved_resume_cursor_state_moves_past_the_partial_day(tmp_path):
    adapter = build(tmp_path, closure_specs())
    first = adapter.pull(cursor="2026-11-11T09:00:00Z#backfill-2026-07-09")
    adapter.save_resume_cursor(first)
    again = adapter.pull(cursor=first.next_cursor)
    assert not again.records and again.no_new_data is not None


@pytest.mark.parametrize("variant", ["peer_other_reason", "peer_missing", "peer_has_rows", "own_other_reason",
                                      "weekend", "calendar_closed", "calendar_absent"])
def test_unconfirmed_partial_still_stops_the_sweep(tmp_path, variant):
    day = "2026-07-10"
    specs = closure_specs(day)
    calendar = True
    if variant == "peer_other_reason":
        specs[1] = (TPEX, f"backfill-{day}", day, {"finished": "2026-11-11T09:30:00Z", "status": "partial", "reason": "fetch_failed", "rows": 0})
    elif variant == "peer_missing":
        specs.pop(1)
    elif variant == "peer_has_rows":
        specs[1] = (TPEX, f"backfill-{day}", day, {"finished": "2026-11-11T09:30:00Z"})
    elif variant == "own_other_reason":
        specs[0] = (TWSE, f"backfill-{day}", day, {"finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "parse_zero", "rows": 0})
    elif variant == "weekend":
        specs = closure_specs("2026-07-11", next_day="2026-07-13")
    elif variant == "calendar_absent":
        calendar = False
    adapter = build(tmp_path, specs, calendar=calendar)
    if variant == "calendar_closed":
        write_calendar(tmp_path / "store", ["2026-07-10"])
    result = adapter.pull(cursor="2026-11-11T09:00:00Z#backfill-2026-07-09")
    assert stalls(result) and not result.complete
    assert read_market_closures(tmp_path / "store" / "state") == []


def test_non_price_history_source_never_resolves(tmp_path):
    t86 = "collector-tw-twse-t86"
    specs = [(t86, *spec[1:]) if spec[0] == TWSE else spec for spec in closure_specs()]
    adapter = build(tmp_path, specs, source=t86)
    result = adapter.pull(cursor="2026-11-11T09:00:00Z#backfill-2026-07-09")
    assert not result.complete


def test_superseded_partial_is_acknowledged_and_rows_come_once(tmp_path):
    day = "2026-11-13"
    specs = [
        (TPEX, f"close-{day}-1440", day, {"finished": "2026-11-13T06:40:00Z", "status": "partial", "reason": "late_data", "rows": 1}),
        (TPEX, f"close-{day}-1530", day, {"finished": "2026-11-13T07:30:00Z", "rows": 3}),
    ]
    adapter = build(tmp_path, specs, source=TPEX)
    result = adapter.pull(cursor="2026-11-13T06:00:00Z#close-2026-11-12-1530")
    assert result.complete and result.next_cursor.endswith("#close-2026-11-13-1530")
    assert len(result.records) == 3
    assert len({r.record_id if hasattr(r, "record_id") else r.metadata["normalized_row"]["symbol"] for r in result.records}) == 3
    assert any(x["resolution"].startswith("superseded:") for x in result.observed["resolved_partial_bundles"])


def test_partial_without_later_complete_stays_pending(tmp_path):
    day = "2026-11-13"
    specs = [(TPEX, f"close-{day}-1440", day, {"finished": "2026-11-13T06:40:00Z", "status": "partial", "reason": "late_data", "rows": 1}),
             (TPEX, "close-2026-11-16-1530", "2026-11-16", {"finished": "2026-11-16T07:30:00Z", "rows": 2})]
    adapter = build(tmp_path, specs, source=TPEX)
    result = adapter.pull(cursor="2026-11-13T06:00:00Z#close-2026-11-12-1530")
    assert not result.complete and result.next_cursor.endswith("|items=1")
    assert not any(r.metadata["normalized_row"]["trade_date"] == "2026-11-16" for r in result.records)


def test_confirmed_closure_resolves_under_priority_cadence(tmp_path):
    adapter = build(tmp_path, closure_specs(), cadence=600)
    assert adapter._priority_latest_enabled()
    result = adapter.pull(cursor="2026-11-11T09:00:00Z#backfill-2026-07-09")
    assert not stalls(result)
    assert result.next_cursor.endswith("#backfill-2026-07-13") and result.complete
    [rec] = read_market_closures(tmp_path / "store" / "state")
    assert rec["trade_date"] == "2026-07-10"


def test_superseded_partial_resolves_under_priority_cadence(tmp_path):
    day = "2026-11-13"
    specs = [
        (TPEX, f"close-{day}-1440", day, {"finished": "2026-11-13T06:40:00Z", "status": "partial", "reason": "late_data", "rows": 1}),
        (TPEX, f"close-{day}-1530", day, {"finished": "2026-11-13T07:30:00Z", "rows": 3}),
    ]
    adapter = build(tmp_path, specs, source=TPEX, cadence=600)
    result = adapter.pull(cursor="2026-11-13T06:00:00Z#close-2026-11-12-1530")
    assert result.complete and result.next_cursor.endswith("#close-2026-11-13-1530")
    assert len(result.records) == 3
    assert any(x["resolution"].startswith("superseded:") for x in result.observed["resolved_partial_bundles"])


def test_unconfirmed_partial_stops_under_priority_cadence(tmp_path):
    specs = closure_specs()
    specs.pop(1)
    adapter = build(tmp_path, specs, cadence=600)
    result = adapter.pull(cursor="2026-11-11T09:00:00Z#backfill-2026-07-09")
    # Priority-latest may deliver the newest session; the partial day is never resolved or recorded.
    assert "resolved_partial_bundles" not in result.observed
    assert read_market_closures(tmp_path / "store" / "state") == []
    assert not result.next_cursor.endswith("#backfill-2026-07-10")


# -- COLLECTOR-INTAKE-MARKET-EMPTY-PARTIAL-TRAVERSAL-20261202 -----------------

def _market_row(source, run_id, trade_date, finished, idx=0):
    if source == BREADTH:
        if idx == 0:
            return {
                "id": f"{source}-{run_id}-idx-{idx}",
                "url": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
                "fetched_at": finished,
                "dataset": "tw_index_daily",
                "trade_date": trade_date,
                "index_name": "發行量加權股價指數",
                "close": 23000.5,
            }
        return {
            "id": f"{source}-{run_id}-breadth-{idx}",
            "url": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
            "fetched_at": finished,
            "dataset": "tw_market_breadth_daily",
            "trade_date": trade_date,
            **{g: {k: 10 + idx for k in BREADTH_COUNT_KEYS} for g in BREADTH_GROUPS},
        }
    if source == SUSPENSION:
        return {
            "id": f"{source}-{run_id}-susp-{idx}",
            "url": "https://www.twse.com.tw/rwd/zh/announcement/TWTAWU",
            "fetched_at": finished,
            "published_at": finished,
            "dataset": "tw_trading_suspension",
            "trade_date": trade_date,
            "venue": "TWSE",
            "api_endpoint": "https://www.twse.com.tw/rwd/zh/announcement/TWTAWU?response=json",
            "symbol": f"{2314 + idx}",
            "suspended_date": trade_date,
        }
    if source == T86:
        return {
            "id": f"{source}-{run_id}-{2330 + idx}",
            "url": "https://www.twse.com.tw/rwd/zh/fund/T86",
            "fetched_at": finished,
            "dataset": "tw_institutional_flow",
            "trade_date": trade_date,
            "symbol": f"{2330 + idx}",
            "security_name": "TSMC",
            "foreign_net_shares": 1000,
            "investment_trust_net_shares": 200,
            "dealer_net_shares": 100,
            "total_institutional_net_shares": 1300,
        }
    raise ValueError(f"unsupported market source helper: {source}")


def _market_bundle(source, run_id, trade_date, *, finished, rows=0, status="complete",
                   reason=None, paused_reason=None):
    date_part = finished[:10]
    base = f"bundles/{source}/{date_part}/{run_id}"
    files, items, lines = {}, [], []
    for idx in range(rows):
        row = _market_row(source, run_id, trade_date, finished, idx=idx)
        body = json.dumps(row, ensure_ascii=False, sort_keys=True).encode("utf-8")
        sha = hashlib.sha256(body).hexdigest()
        items.append({"item_id": row["id"], "url": row["url"], "http_status": 200,
                      "content_sha256": sha, "bytes": len(body), "raw_path": f"raw/{sha}.json"})
        lines.append(row)
        files[f"{base}/raw/{sha}.json"] = body
    bundle_sha = compute_bundle_sha256([m["content_sha256"] for m in items])
    manifest = {
        "schema_version": "collector_bundle.v1", "source_id": source, "run_id": run_id,
        "collector_version": "1.0.0", "started_at": finished, "finished_at": finished,
        "fetch_policy_hash": "fixture", "robots_decision": "allowed",
        "terms_ref": "https://example.test/terms", "attribution": "TWSE",
        "status": status, "items": items, "bundle_sha256": bundle_sha,
    }
    if reason is not None:
        manifest["reason"] = reason
    if paused_reason is not None:
        manifest["paused_reason"] = paused_reason
    files[f"{base}/manifest.json"] = json.dumps(manifest).encode("utf-8")
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in lines).encode("utf-8")
    entry = {
        "source_id": source, "date": date_part, "run_id": run_id, "finished_at": finished,
        "status": status, "bundle_sha256": bundle_sha,
    }
    return files, entry


def _build_market(tmp_path, source, dataset, specs, *, cadence=None, max_records=100):
    files, entries = {}, []
    for spec in specs:
        f, e = _market_bundle(source, spec[0], spec[1], **spec[2])
        files.update(f)
        entries.append(e)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    root = tmp_path / "store"
    return CollectorBundleAdapter(
        connector_id=source, source_id=source, source_type="market", dataset=dataset,
        attribution_required=True, max_records=max_records,
        **({"cadence_seconds": cadence} if cadence else {}),
        transport=FakeTransport(files), raw_root=str(root),
    )


def _write_recorded_closures(root, days):
    path = root / "state" / "market_closures.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({
            "trade_date": day,
            "kind": "unscheduled_market_closure",
            "evidence": "both_venues_no_data_for_date_on_scheduled_session",
            "bundles": sorted([f"{TWSE}:backfill-{day}", f"{TPEX}:backfill-{day}"]),
        }, sort_keys=True)
        for day in days
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_index_breadth_empty_parse_failed_traverses_after_later_complete(tmp_path):
    specs = [
        ("run-20261118T121743Z", "2026-11-18", {
            "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 0,
            "reason": "parse_failed: invalid numeric value '--'",
        }),
        ("run-20261119T121743Z", "2026-11-19", {
            "finished": "2026-11-19T12:17:43Z", "status": "partial", "rows": 0,
            "reason": "parse_failed: Expecting value: line 1 column 1 (char 0)",
        }),
        ("run-20261120T121743Z", "2026-11-20", {
            "finished": "2026-11-20T12:17:43Z", "status": "complete", "rows": 2,
        }),
    ]
    adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs)
    result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
    assert result.complete
    assert result.next_cursor == "2026-11-20T12:17:43Z#run-20261120T121743Z"
    assert len(result.records) == 2
    assert {r.metadata["dataset"] for r in result.records} == {"tw_index_daily", "tw_market_breadth_daily"}
    resolved = result.observed["resolved_partial_bundles"]
    assert [r["run_id"] for r in resolved] == ["run-20261118T121743Z", "run-20261119T121743Z"]
    assert all("run-20261120T121743Z" in r["resolution"] for r in resolved)


@pytest.mark.parametrize("reason", [
    "parse_failed: The read operation timed out",
    "parse_failed",
    "fetch_failed",
])
def test_trading_suspension_read_timeout_partial_traverses_after_later_complete(tmp_path, reason):
    specs = [
        ("run-20261130T061532Z", "2026-11-30", {
            "finished": "2026-11-30T06:15:32Z", "status": "partial", "rows": 0, "reason": reason,
        }),
        ("run-20261201T061532Z", "2026-12-01", {
            "finished": "2026-12-01T06:15:32Z", "status": "complete", "rows": 1,
        }),
    ]
    adapter = _build_market(tmp_path, SUSPENSION, "tw_trading_suspension", specs)
    result = adapter.pull(cursor="2026-11-30T06:15:32Z#run-20261130T061532Z|items=0")
    assert result.complete
    assert result.next_cursor == "2026-12-01T06:15:32Z#run-20261201T061532Z"
    assert len(result.records) == 1
    assert result.records[0].metadata["normalized_row"]["symbol"] == "2314"
    resolved = result.observed["resolved_partial_bundles"]
    assert resolved == [{"run_id": "run-20261130T061532Z", "resolution": "recovered_empty_attempt:run-20261201T061532Z"}]


@pytest.mark.parametrize("cadence", [None, 600])
def test_price_history_scheduled_run_partial_traverses_after_later_complete(tmp_path, cadence):
    specs = [
        (TWSE, "run-20261201T061937Z", "2026-12-01", {
            "finished": "2026-12-01T06:19:37Z", "status": "partial", "reason": "parse_failed", "rows": 0,
        }),
        (TWSE, "run-20261201T121944Z", "2026-12-01", {
            "finished": "2026-12-01T12:19:44Z", "status": "complete", "rows": 2,
        }),
    ]
    adapter = build(tmp_path, specs, source=TWSE, cadence=cadence)
    result = adapter.pull(cursor="2026-12-01T06:19:37Z#run-20261201T061937Z|items=0")
    assert result.complete
    assert result.next_cursor == "2026-12-01T12:19:44Z#run-20261201T121944Z"
    assert len(result.records) == 2
    assert any(
        r["run_id"] == "run-20261201T061937Z" and "run-20261201T121944Z" in r["resolution"]
        for r in result.observed["resolved_partial_bundles"]
    )


@pytest.mark.parametrize("cadence", [None, 600])
def test_close_d_empty_partials_traverse_when_later_complete_carries_rows_for_d(tmp_path, cadence):
    specs = [
        (TWSE, "run-20261201T061937Z", "2026-12-01", {
            "finished": "2026-12-01T06:19:37Z", "status": "partial", "reason": "parse_failed", "rows": 0,
        }),
        (TWSE, "close-2026-12-01-1440", "2026-12-01", {
            "finished": "2026-12-01T06:40:00Z", "status": "partial", "reason": "parse_failed", "rows": 0,
        }),
        (TWSE, "close-2026-12-01-1650", "2026-12-01", {
            "finished": "2026-12-01T08:50:00Z", "status": "partial", "reason": "parse_failed", "rows": 0,
        }),
        (TWSE, "run-20261201T121944Z", "2026-12-01", {
            "finished": "2026-12-01T12:19:44Z", "status": "complete", "rows": 2,
        }),
    ]
    adapter = build(tmp_path, specs, source=TWSE, cadence=cadence)
    result = adapter.pull(cursor="2026-12-01T06:19:37Z#run-20261201T061937Z|items=0")
    assert result.complete
    assert result.next_cursor == "2026-12-01T12:19:44Z#run-20261201T121944Z"
    assert len(result.records) == 2
    assert {r.metadata["normalized_row"]["trade_date"] for r in result.records} == {"2026-12-01"}
    resolved = result.observed["resolved_partial_bundles"]
    assert [r["run_id"] for r in resolved] == [
        "run-20261201T061937Z", "close-2026-12-01-1440", "close-2026-12-01-1650",
    ]
    assert all("run-20261201T121944Z" in r["resolution"] for r in resolved)


def test_close_d_empty_partial_stays_barrier_when_later_complete_lacks_d(tmp_path):
    specs = [
        (TWSE, "close-2026-12-01-1440", "2026-12-01", {
            "finished": "2026-12-01T06:40:00Z", "status": "partial", "reason": "parse_failed", "rows": 0,
        }),
        (TWSE, "run-20261202T121944Z", "2026-12-02", {
            "finished": "2026-12-02T12:19:44Z", "status": "complete", "rows": 2,
        }),
    ]
    adapter = build(tmp_path, specs, source=TWSE)
    result = adapter.pull(cursor="2026-12-01T06:00:00Z#close-2026-11-30-1530")
    assert stalls(result) and not result.complete
    assert result.next_cursor == "2026-12-01T06:40:00Z#close-2026-12-01-1440|items=0"
    assert "resolved_partial_bundles" not in result.observed


def test_t86_no_data_on_recorded_closure_dates_traverses(tmp_path):
    specs = [
        ("backfill-2026-07-10", "2026-07-10", {
            "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
        }),
        ("backfill-2026-07-13", "2026-07-13", {
            "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 2,
        }),
        ("backfill-2026-10-23", "2026-10-23", {
            "finished": "2026-11-11T10:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
        }),
        ("backfill-2026-10-26", "2026-10-26", {
            "finished": "2026-11-11T10:40:00Z", "status": "complete", "rows": 2,
        }),
    ]
    adapter = _build_market(tmp_path, T86, "tw_institutional_flow", specs)
    _write_recorded_closures(tmp_path / "store", ["2026-07-10", "2026-10-23"])
    result = adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
    assert result.complete
    assert result.next_cursor == "2026-11-11T10:40:00Z#backfill-2026-10-26"
    assert len(result.records) == 4
    assert {r.metadata["normalized_row"]["trade_date"] for r in result.records} == {"2026-07-13", "2026-10-26"}
    assert result.observed["resolved_partial_bundles"] == [
        {"run_id": "backfill-2026-07-10", "resolution": "market_closure:2026-07-10"},
        {"run_id": "backfill-2026-10-23", "resolution": "market_closure:2026-10-23"},
    ]
    assert len(read_market_closures(tmp_path / "store" / "state")) == 2


def test_t86_recorded_closure_does_not_scan_later_run_bundles(tmp_path):
    """Hosted T86 has ~20+ Nov/Dec run-* bundles behind backfill-2026-07-10; closure check must stay O(1)."""
    specs = [
        ("backfill-2026-07-10", "2026-07-10", {
            "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
        }),
        ("backfill-2026-07-13", "2026-07-13", {
            "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 2,
        }),
        ("run-20261201T120000Z", "2026-12-01", {
            "finished": "2026-12-01T12:00:00Z", "status": "complete", "rows": 2,
        }),
    ]
    files, entries = {}, []
    for spec in specs:
        f, e = _market_bundle(T86, spec[0], spec[1], **spec[2])
        files.update(f)
        entries.append(e)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    reads: list[str] = []

    class CountingTransport(FakeTransport):
        def read(self, relative_path: str, *, max_bytes: int) -> bytes:
            reads.append(relative_path)
            return super().read(relative_path, max_bytes=max_bytes)

    root = tmp_path / "store"
    _write_recorded_closures(root, ["2026-07-10"])
    adapter = CollectorBundleAdapter(
        connector_id=T86, source_id=T86, source_type="market", dataset="tw_institutional_flow",
        attribution_required=True, max_records=2, transport=CountingTransport(files), raw_root=str(root),
    )
    result = adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
    assert result.next_cursor == "2026-11-11T09:40:00Z#backfill-2026-07-13"
    assert len(result.records) == 2
    assert result.observed["resolved_partial_bundles"] == [
        {"run_id": "backfill-2026-07-10", "resolution": "market_closure:2026-07-10"},
    ]
    assert not any("run-20261201T120000Z" in path for path in reads)


@pytest.mark.parametrize("variant", ["single_venue_closure", "unrecorded_date", "no_later_complete"])
def test_t86_no_data_stays_barrier_without_valid_recorded_closure_and_later_complete(tmp_path, variant):
    specs = [
        ("backfill-2026-07-10", "2026-07-10", {
            "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
        }),
    ]
    if variant != "no_later_complete":
        specs.append(("backfill-2026-07-13", "2026-07-13", {
            "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 2,
        }))
    adapter = _build_market(tmp_path, T86, "tw_institutional_flow", specs)
    if variant == "single_venue_closure":
        path = tmp_path / "store" / "state" / "market_closures.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "trade_date": "2026-07-10",
            "kind": "unscheduled_market_closure",
            "evidence": "both_venues_no_data_for_date_on_scheduled_session",
            "bundles": [f"{TWSE}:backfill-2026-07-10"],
        }) + "\n", encoding="utf-8")
    elif variant == "no_later_complete":
        _write_recorded_closures(tmp_path / "store", ["2026-07-10"])
    result = adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
    assert stalls(result) and not result.complete
    assert "resolved_partial_bundles" not in result.observed


@pytest.mark.parametrize("case", [
    "breadth_nonempty",
    "suspension_nonempty",
    "price_run_nonempty",
    "price_close_parse_failed_nonempty",
    "t86_closure_nonempty",
    "no_later_complete",
    "empty_later_complete",
    "paused_operator_hold",
    "unknown_reason",
    "no_targets",
])
def test_market_barriers_stay_fail_closed(tmp_path, case):
    if case == "breadth_nonempty":
        specs = [
            ("run-20261118T121743Z", "2026-11-18", {
                "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 1,
                "reason": "parse_failed: invalid numeric value '--'",
            }),
            ("run-20261120T121743Z", "2026-11-20", {
                "finished": "2026-11-20T12:17:43Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
        assert not result.complete and result.next_cursor.endswith("|items=1")
    elif case == "suspension_nonempty":
        specs = [
            ("run-20261130T061532Z", "2026-11-30", {
                "finished": "2026-11-30T06:15:32Z", "status": "partial", "rows": 1,
                "reason": "parse_failed: The read operation timed out",
            }),
            ("run-20261201T061532Z", "2026-12-01", {
                "finished": "2026-12-01T06:15:32Z", "status": "complete", "rows": 1,
            }),
        ]
        adapter = _build_market(tmp_path, SUSPENSION, "tw_trading_suspension", specs)
        result = adapter.pull(cursor="2026-11-30T06:15:32Z#run-20261130T061532Z|items=0")
        assert not result.complete and result.next_cursor.endswith("|items=1")
    elif case == "price_run_nonempty":
        specs = [
            (TWSE, "run-20261201T061937Z", "2026-12-01", {
                "finished": "2026-12-01T06:19:37Z", "status": "partial", "reason": "parse_failed", "rows": 1,
            }),
            (TWSE, "run-20261201T121944Z", "2026-12-01", {
                "finished": "2026-12-01T12:19:44Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = build(tmp_path, specs, source=TWSE)
        result = adapter.pull(cursor="2026-12-01T06:19:37Z#run-20261201T061937Z|items=0")
        assert not result.complete and result.next_cursor.endswith("|items=1")
    elif case == "price_close_parse_failed_nonempty":
        specs = [
            (TWSE, "close-2026-12-01-1440", "2026-12-01", {
                "finished": "2026-12-01T06:40:00Z", "status": "partial", "reason": "parse_failed", "rows": 1,
            }),
            (TWSE, "run-20261201T121944Z", "2026-12-01", {
                "finished": "2026-12-01T12:19:44Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = build(tmp_path, specs, source=TWSE)
        result = adapter.pull(cursor="2026-12-01T06:40:00Z#close-2026-12-01-1440|items=0")
        assert not result.complete and result.next_cursor.endswith("|items=1")
    elif case == "t86_closure_nonempty":
        specs = [
            ("backfill-2026-07-10", "2026-07-10", {
                "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 1,
            }),
            ("backfill-2026-07-13", "2026-07-13", {
                "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = _build_market(tmp_path, T86, "tw_institutional_flow", specs)
        _write_recorded_closures(tmp_path / "store", ["2026-07-10"])
        result = adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
        assert not result.complete and result.next_cursor.endswith("|items=1")
    elif case == "no_later_complete":
        specs = [
            ("run-20261118T121743Z", "2026-11-18", {
                "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 0,
                "reason": "parse_failed: invalid numeric value '--'",
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
        assert stalls(result) and not result.complete and not result.no_new_data
    elif case == "empty_later_complete":
        specs = [
            ("run-20261118T121743Z", "2026-11-18", {
                "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 0,
                "reason": "parse_failed: invalid numeric value '--'",
            }),
            ("run-20261120T121743Z", "2026-11-20", {
                "finished": "2026-11-20T12:17:43Z", "status": "complete", "rows": 0,
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
        assert stalls(result) and not result.complete
    elif case == "paused_operator_hold":
        specs = [
            ("run-20261118T121743Z", "2026-11-18", {
                "finished": "2026-11-18T12:17:43Z", "status": "paused", "rows": 0,
                "paused_reason": "operator_hold",
            }),
            ("run-20261120T121743Z", "2026-11-20", {
                "finished": "2026-11-20T12:17:43Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
        assert not result.complete and result.paused_reasons
    else:
        reason = "operator_hold" if case == "unknown_reason" else "no_targets"
        specs = [
            ("run-20261118T121743Z", "2026-11-18", {
                "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 0, "reason": reason,
            }),
            ("run-20261120T121743Z", "2026-11-20", {
                "finished": "2026-11-20T12:17:43Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
        assert stalls(result) and not result.complete
    assert "resolved_partial_bundles" not in result.observed


def test_corrupt_later_market_recovery_bundle_fails_closed(tmp_path):
    f1, e1 = _market_bundle(
        BREADTH, "run-20261118T121743Z", "2026-11-18",
        finished="2026-11-18T12:17:43Z", status="partial", rows=0,
        reason="parse_failed: invalid numeric value '--'",
    )
    f2, e2 = _market_bundle(
        BREADTH, "run-20261120T121743Z", "2026-11-20",
        finished="2026-11-20T12:17:43Z", status="complete", rows=2,
    )
    m_key = f"bundles/{BREADTH}/2026-11-20/run-20261120T121743Z/manifest.json"
    bad_manifest = json.loads(f2[m_key].decode("utf-8"))
    bad_manifest["bundle_sha256"] = "0" * 64
    f2[m_key] = json.dumps(bad_manifest).encode("utf-8")
    files = {**f1, **f2, "bundles/index.json": json.dumps({"bundles": [e1, e2]}).encode("utf-8")}
    adapter = CollectorBundleAdapter(
        connector_id=BREADTH, source_id=BREADTH, source_type="market", dataset="tw_index_daily",
        attribution_required=True, max_records=100, transport=FakeTransport(files), raw_root=str(tmp_path / "store"),
    )
    with pytest.raises(SourceEvidenceError):
        adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")


def test_configured_fetcher_no_new_data_verification_unchanged_for_market_partials(tmp_path, monkeypatch):
    from services.source_ingestion.configured import ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    f1, e1 = _market_bundle(
        BREADTH, "run-20261118T121743Z", "2026-11-18",
        finished="2026-11-18T12:17:43Z", status="partial", rows=0,
        reason="parse_failed: invalid numeric value '--'",
    )
    files = {
        **f1,
        "bundles/index.json": json.dumps({"bundles": [e1]}).encode("utf-8"),
        "status.json": json.dumps({"sources": {BREADTH: {
            "status": "partial", "last_run_at": "2026-11-18T12:17:43Z",
            "last_run_id": "run-20261118T121743Z", "cadence_seconds": 86400,
        }}}).encode("utf-8"),
    }
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: FakeTransport(files))
    adapter = CollectorBundleAdapter(
        connector_id=BREADTH, source_id=BREADTH, source_type="market", dataset="tw_index_daily",
        attribution_required=True, max_records=100, raw_root=str(tmp_path / "store"),
    )
    store = JsonlConfiguredConnectorStore(tmp_path / "configured.jsonl")
    store.upsert_config(adapter.connector(), {
        "mode": "provider_owned_adapter",
        "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
        "adapter_config": {
            "source_id": BREADTH, "source_type": "market", "dataset": "tw_index_daily",
            "attribution_required": True, "raw_root": adapter.raw_root,
        },
        "request": {},
        "max_records": 100,
    })
    fetcher = ConfiguredConnectorFetcher(store)
    with pytest.raises(SourceEvidenceError, match="collector empty outcome is not verified no-new-data"):
        fetcher.fetch_batch(BREADTH, "2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")

    f2, e2 = _market_bundle(
        BREADTH, "run-20261120T121743Z", "2026-11-20",
        finished="2026-11-20T12:17:43Z", status="complete", rows=2,
    )
    files.update(f2)
    files["bundles/index.json"] = json.dumps({"bundles": [e1, e2]}).encode("utf-8")
    files["status.json"] = json.dumps({"sources": {BREADTH: {
        "status": "complete", "last_run_at": "2026-11-20T12:17:43Z",
        "last_run_id": "run-20261120T121743Z", "cadence_seconds": 86400,
    }}}).encode("utf-8")
    batch = fetcher.fetch_batch(BREADTH, "2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
    assert len(batch.records) == 2
    assert batch.next_watermark == "2026-11-20T12:17:43Z#run-20261120T121743Z"
    assert batch.metadata["collector_outcome"]["observed"]["resolved_partial_bundles"] == [
        {"run_id": "run-20261118T121743Z", "resolution": "recovered_empty_attempt:run-20261120T121743Z"}
    ]


# -- COLLECTOR-INTAKE-RESOLVED-PARTIAL-CONTINUATION-20261202 ----------------

@pytest.mark.parametrize("case", [
    "index_breadth_parse_failed_prefix",
    "t86_recorded_closure_prefix",
    "suspension_read_timeout_prefix",
    "t86_resolved_partial_bundle_boundary_more_waiting",
])
def test_resolved_empty_partial_prefix_cut_by_budget_sets_continuation_pending(tmp_path, case):
    if case == "index_breadth_parse_failed_prefix":
        specs = [
            ("run-20261118T121743Z", "2026-11-18", {
                "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 0,
                "reason": "parse_failed: invalid numeric value '--'",
            }),
            ("run-20261120T121743Z", "2026-11-20", {
                "finished": "2026-11-20T12:17:43Z", "status": "complete", "rows": 4,
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs, cadence=86400, max_records=2)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
        assert result.next_cursor == "2026-11-20T12:17:43Z#run-20261120T121743Z|items=2"
        expected_resolved_run = "run-20261118T121743Z"
    elif case == "t86_recorded_closure_prefix":
        specs = [
            ("backfill-2026-07-10", "2026-07-10", {
                "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
            }),
            ("backfill-2026-07-13", "2026-07-13", {
                "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 4,
            }),
        ]
        adapter = _build_market(tmp_path, T86, "tw_institutional_flow", specs, cadence=86400, max_records=2)
        _write_recorded_closures(tmp_path / "store", ["2026-07-10"])
        result = adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
        assert result.next_cursor == "2026-11-11T09:40:00Z#backfill-2026-07-13|items=2"
        expected_resolved_run = "backfill-2026-07-10"
    elif case == "suspension_read_timeout_prefix":
        specs = [
            ("run-20261130T061532Z", "2026-11-30", {
                "finished": "2026-11-30T06:15:32Z", "status": "partial", "rows": 0,
                "reason": "parse_failed: The read operation timed out",
            }),
            ("run-20261130T121652Z", "2026-11-30", {
                "finished": "2026-11-30T12:16:52Z", "status": "complete", "rows": 4,
            }),
        ]
        adapter = _build_market(tmp_path, SUSPENSION, "tw_trading_suspension", specs, cadence=86400, max_records=2)
        result = adapter.pull(cursor="2026-11-30T06:15:32Z#run-20261130T061532Z|items=0")
        assert result.next_cursor == "2026-11-30T12:16:52Z#run-20261130T121652Z|items=2"
        expected_resolved_run = "run-20261130T061532Z"
    else:
        specs = [
            ("backfill-2026-07-10", "2026-07-10", {
                "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
            }),
            ("backfill-2026-07-13", "2026-07-13", {
                "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 2,
            }),
            ("backfill-2026-07-14", "2026-07-14", {
                "finished": "2026-11-11T09:50:00Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = _build_market(tmp_path, T86, "tw_institutional_flow", specs, cadence=86400, max_records=2)
        _write_recorded_closures(tmp_path / "store", ["2026-07-10"])
        result = adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
        assert result.next_cursor == "2026-11-11T09:40:00Z#backfill-2026-07-13"
        expected_resolved_run = "backfill-2026-07-10"

    assert len(result.records) == 2
    assert not result.complete
    assert any(r["run_id"] == expected_resolved_run for r in result.observed["resolved_partial_bundles"])
    assert result.observed.get("continuation_pending") is True


@pytest.mark.parametrize("case", [
    "unresolved_empty_partial",
    "resolved_then_complete_then_unresolved_empty_partial",
    "resolved_then_complete_then_nonempty_partial",
    "resolved_then_complete_then_paused",
])
def test_unresolved_partial_or_paused_in_window_withholds_continuation_pending(tmp_path, case):
    if case == "unresolved_empty_partial":
        specs = [
            ("run-20261119T121743Z", "2026-11-19", {
                "finished": "2026-11-19T12:17:43Z", "status": "complete", "rows": 2,
            }),
            ("run-20261120T121743Z", "2026-11-20", {
                "finished": "2026-11-20T12:17:43Z", "status": "partial", "rows": 0,
                "reason": "parse_failed: invalid numeric value '--'",
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs, cadence=86400, max_records=10)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z")
        assert len(result.records) == 2
    elif case == "resolved_then_complete_then_unresolved_empty_partial":
        specs = [
            ("backfill-2026-07-10", "2026-07-10", {
                "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
            }),
            ("backfill-2026-07-13", "2026-07-13", {
                "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 2,
            }),
            ("backfill-2026-07-14", "2026-07-14", {
                "finished": "2026-11-11T09:50:00Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
            }),
            ("backfill-2026-07-15", "2026-07-15", {
                "finished": "2026-11-11T10:00:00Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = _build_market(tmp_path, T86, "tw_institutional_flow", specs, cadence=86400, max_records=10)
        _write_recorded_closures(tmp_path / "store", ["2026-07-10"])
        result = adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
        assert len(result.records) == 2
        assert result.observed["resolved_partial_bundles"] == [
            {"run_id": "backfill-2026-07-10", "resolution": "market_closure:2026-07-10"},
        ]
    elif case == "resolved_then_complete_then_nonempty_partial":
        specs = [
            ("run-20261118T121743Z", "2026-11-18", {
                "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 0,
                "reason": "parse_failed: invalid numeric value '--'",
            }),
            ("run-20261119T121743Z", "2026-11-19", {
                "finished": "2026-11-19T12:17:43Z", "status": "complete", "rows": 2,
            }),
            ("run-20261120T121743Z", "2026-11-20", {
                "finished": "2026-11-20T12:17:43Z", "status": "partial", "rows": 1,
                "reason": "parse_failed: invalid numeric value '--'",
            }),
            ("run-20261121T121743Z", "2026-11-21", {
                "finished": "2026-11-21T12:17:43Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs, cadence=86400, max_records=10)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
        assert len(result.records) == 3
    else:
        specs = [
            ("run-20261118T121743Z", "2026-11-18", {
                "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 0,
                "reason": "parse_failed: invalid numeric value '--'",
            }),
            ("run-20261119T121743Z", "2026-11-19", {
                "finished": "2026-11-19T12:17:43Z", "status": "complete", "rows": 2,
            }),
            ("run-20261120T121743Z", "2026-11-20", {
                "finished": "2026-11-20T12:17:43Z", "status": "paused", "rows": 0,
                "paused_reason": "operator_hold",
            }),
            ("run-20261121T121743Z", "2026-11-21", {
                "finished": "2026-11-21T12:17:43Z", "status": "complete", "rows": 2,
            }),
        ]
        adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs, cadence=86400, max_records=10)
        result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
        assert len(result.records) == 2
        assert result.paused_reasons

    assert not result.complete
    assert "continuation_pending" not in result.observed


def test_resolved_empty_partial_ending_complete_reports_no_continuation(tmp_path):
    specs = [
        ("run-20261118T121743Z", "2026-11-18", {
            "finished": "2026-11-18T12:17:43Z", "status": "partial", "rows": 0,
            "reason": "parse_failed: invalid numeric value '--'",
        }),
        ("run-20261120T121743Z", "2026-11-20", {
            "finished": "2026-11-20T12:17:43Z", "status": "complete", "rows": 2,
        }),
    ]
    adapter = _build_market(tmp_path, BREADTH, "tw_index_daily", specs, cadence=86400, max_records=10)
    result = adapter.pull(cursor="2026-11-18T12:17:43Z#run-20261118T121743Z|items=0")
    assert result.complete
    assert len(result.records) == 2
    assert result.observed["resolved_partial_bundles"] == [
        {"run_id": "run-20261118T121743Z", "resolution": "recovered_empty_attempt:run-20261120T121743Z"},
    ]
    assert "continuation_pending" not in result.observed
