from services.source_ingestion.survivorship_attestation import (
    MISSING_SUSPENSION_DATASET, attest_survivorship)

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from services.source_ingestion import survivorship_attestation as att

S = ["2026-10-12", "2026-10-13", "2026-10-14"]


def caps(sessions, venues=("TWSE", "TPEx")):
    return {(s, v): {"ref": f"ref/{v}/{s}"} for s in sessions for v in venues}


def test_complete_price_and_suspension_evidence_attests_both():
    a = attest_survivorship(S, caps(S), caps(S))
    assert a["includes_delisted"] and a["includes_suspended"]
    assert a["delisted"]["sessions_covered"] == 3 and len(a["delisted"]["evidence_refs"]) == 6
    assert a["window"] == {"first": S[0], "last": S[-1], "sessions": 3}


def test_missing_venue_session_is_a_gap_and_false():
    a = attest_survivorship(S, caps(S[:2]) | caps(S[2:], ("TWSE",)), caps(S))
    assert a["includes_delisted"] is False and a["includes_suspended"] is False
    assert a["delisted"]["gaps"][0]["session"] == S[2]


def test_unaccounted_weekday_is_a_gap_unless_closed_day_is_recorded():
    sessions = ["2026-10-12", "2026-10-14"]
    assert attest_survivorship(sessions, caps(sessions), caps(sessions))["includes_delisted"] is False
    closed = {"2026-10-13": {"ref": "twse/holiday/2026-10-13"}}
    a = attest_survivorship(sessions, caps(sessions), caps(sessions), closed)
    assert a["includes_delisted"] is True and "twse/holiday/2026-10-13" in a["delisted"]["evidence_refs"]


def test_no_suspension_dataset_names_the_missing_dataset():
    a = attest_survivorship(S, caps(S), {})
    assert a["includes_delisted"] is True and a["includes_suspended"] is False
    assert a["suspended"]["missing_dataset"] == MISSING_SUSPENSION_DATASET


def test_empty_window_is_false():
    a = attest_survivorship([], {}, {})
    assert a["includes_delisted"] is False and a["includes_suspended"] is False


def test_unknown_suspension_session_names_its_cause_and_keeps_the_flag_false():
    known = caps(S[:2]) | caps(S[2:], ("TWSE",))
    cause = {(S[2], "TPEx"): "TPEx all-market page was stored without its no-close rows (pre-intake format)"}
    a = attest_survivorship(S, caps(S), known, suspension_unknown=cause)
    assert a["includes_delisted"] is True and a["includes_suspended"] is False
    assert a["suspended"]["gaps"] == [{"session": S[2], "reason": cause[(S[2], "TPEx")]}]


@pytest.fixture
def window_store(tmp_path):
    """Real source writer, manifests, lineage and status Parquet; two venues."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore
    from services.source_ingestion.tests.test_daily_bars_store import make_rows

    getattr(att, "_WINDOW_CACHE", {}).clear()
    for day in S:
        rows = make_rows(4, trade_date=day)
        for i, row in enumerate(rows):
            venue, source, endpoint = (("TWSE", "collector-tw-twse-price-history", "MI_INDEX") if i < 2 else
                                       ("TPEx", "collector-tw-tpex-price-history", "dailyQuotes"))
            row.update(trading_status="traded", available_time=datetime(2026, 10, 15, tzinfo=timezone.utc),
                       _capture={"venue": venue, "collector_source_id": source, "upstream_endpoint": endpoint,
                                 "bundle_sha12": "0123456789ab"})
            if i % 2:
                row.update(trading_status="not_traded", close=None)
        DailyBarsStore(tmp_path).write_day(day, rows, ingest_run_id="run-1")
    path = tmp_path / "normalized" / att.SUSPENSION_DATASET / f"date={S[0]}" / "records.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps({"metadata": {"normalized_row": {
        "dataset": att.SUSPENSION_DATASET, "venue": venue, "api_endpoint": endpoint}}})
        for venue, endpoint in (
            ("TWSE", "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261231"),
            ("TPEx", "https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?date=2026"))))
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    persist_verified_actions(tmp_path, [])
    return tmp_path


def test_window_public_read_equals_builder_without_price_reads(window_store, monkeypatch):
    from services.source_ingestion import candidate_pool_market_feed as feed
    import pyarrow.parquet as pq

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    feed._CACHE.clear()
    market = feed.build_candidate_pool_market(window_store, [])
    original = pq.ParquetFile
    opened = []

    def status_only(path, *args, **kwargs):
        opened.append(str(path))
        assert "part-g1-s" in str(path), "attestation must not open price files"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(pq, "ParquetFile", status_only)
    result = att.attest_daily_bars_window(window_store, market["trading_sessions"])
    assert result["includes_delisted"] is True and result["includes_suspended"] is True
    assert {k: v for k, v in result.items() if k not in ("store", "evidence_digest")} == market["survivorship_attestation"]
    assert result["store"] == "daily_bars" and len(result["evidence_digest"]) == 64
    assert len(opened) == len(S)


def test_omitted_stored_session_is_a_gap_even_if_calendar_says_closed(window_store, monkeypatch):
    from services.source_ingestion import candidate_pool_market_feed as feed

    monkeypatch.setattr(feed, "_read_closed_days", lambda *args: {S[1]: {"ref": "holiday"}})
    result = att.attest_daily_bars_window(window_store, [S[0], S[2]])
    assert not result["includes_delisted"] and not result["includes_suspended"]
    assert {"session": S[1], "reason": "stored session omitted from requested window"} in result["delisted"]["gaps"]


def test_requested_session_without_manifest_is_a_gap(window_store):
    result = att.attest_daily_bars_window(window_store, [*S, "2026-10-15"])
    assert not result["includes_delisted"] and not result["includes_suspended"]
    assert result["delisted"]["gaps"][-1]["session"] == "2026-10-15"


def test_unchanged_window_memo_reads_no_parquet_and_is_caller_owned(window_store, monkeypatch):
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    first = att.attest_daily_bars_window(window_store, S)
    assert first["includes_suspended"]

    def boom(*args, **kwargs):
        raise AssertionError("memo must not read lineage or Parquet")

    monkeypatch.setattr(DailyBarsReader, "read_not_traded", boom)
    monkeypatch.setattr(DailyBarsReader, "read_lineage", boom)
    monkeypatch.setattr(Path, "read_bytes", boom)
    monkeypatch.setattr(Path, "read_text", boom)
    second = att.attest_daily_bars_window(window_store, S)
    assert second == first
    second["delisted"]["gaps"].append({"session": "caller mutation"})
    assert att.attest_daily_bars_window(window_store, S) == first


@pytest.mark.parametrize("changed", ["manifest", "lineage", "suspension", "holidays"])
@pytest.mark.parametrize("symbols", [None, ['1001.TW']])
def test_evidence_change_misses_memo(window_store, monkeypatch, changed, symbols):
    from services.source_ingestion import candidate_pool_market_feed as feed

    first = att.attest_daily_bars_window(window_store, S, symbols=symbols)
    assert first["includes_delisted"]
    if changed == "manifest":
        path = window_store / "daily_bars" / "_manifest" / f"date={S[0]}.json"
        doc = json.loads(path.read_text())
        doc["content_digest"] = "changed"
        path.write_text(json.dumps(doc))
    elif changed == "lineage":
        path = window_store / "lineage" / f"date={S[0]}.json"
        path.write_text('{"runs":{}}')
    else:
        dataset = att.SUSPENSION_DATASET if changed == "suspension" else att.HOLIDAY_DATASET
        path = window_store / "normalized" / dataset / f"date={S[0]}" / "revision.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}\n')
    calls = []
    original = feed._read_captures_from_daily_bars

    def read(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(feed, "_read_captures_from_daily_bars", read)
    second = att.attest_daily_bars_window(window_store, S, symbols=symbols)
    assert calls == [True] and first["evidence_digest"] != second["evidence_digest"]


@pytest.mark.parametrize("bad", [[], S[::-1], [S[0], S[0]], ["not-a-date"], ["20261012"],
                                [None], "2026-10-12", None, [S[0]] * 801, ["2020-01-01", "2026-01-01"]])
def test_invalid_window_fails_closed_before_reading(tmp_path, monkeypatch, bad):
    def boom(*args):
        raise AssertionError("invalid input must not read storage")

    monkeypatch.setattr(att, "_window_evidence", boom)
    result = att.attest_daily_bars_window(tmp_path, bad)
    assert not result["includes_delisted"] and not result["includes_suspended"]
    assert "AssertionError" not in result["delisted"]["reasons"][0]
    assert result["delisted"]["reasons"] and result["suspended"]["reasons"]


def test_read_error_fails_closed_and_is_not_memoised(window_store, monkeypatch):
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    original = DailyBarsReader.read_not_traded

    def fail(*args):
        raise OSError("cannot read status file")

    monkeypatch.setattr(DailyBarsReader, "read_not_traded", fail)
    result = att.attest_daily_bars_window(window_store, S)
    assert not result["includes_delisted"] and not result["includes_suspended"]
    assert "cannot read status file" in result["delisted"]["reasons"][0]
    monkeypatch.setattr(DailyBarsReader, "read_not_traded", original)
    assert att.attest_daily_bars_window(window_store, S)["includes_suspended"]


@pytest.mark.parametrize("symbols", [None, ['1001.TW']])
def test_changed_evidence_during_read_fails_closed(window_store, monkeypatch, symbols):
    from services.source_ingestion import candidate_pool_market_feed as feed

    original = feed._read_captures_from_daily_bars

    def raced(*args, **kwargs):
        captures = original(*args, **kwargs)
        path = window_store / "lineage" / f"date={S[0]}.json"
        path.write_text('{"runs":{}}')
        return captures

    monkeypatch.setattr(feed, "_read_captures_from_daily_bars", raced)
    result = att.attest_daily_bars_window(window_store, S, symbols=symbols)
    assert not result["includes_delisted"] and not result["includes_suspended"]
    assert "evidence changed" in result["delisted"]["reasons"][0]


def test_window_memo_is_bounded(window_store):
    for i in range(10):
        path = window_store / "lineage" / f"date={S[0]}.json"
        path.write_text(json.dumps({"runs": {}, "revision": i}))
        att.attest_daily_bars_window(window_store, S)
    assert len(att._WINDOW_CACHE) == att._WINDOW_CACHE_LIMIT


def test_window_memo_byte_cap_evicts_and_oversize_result_is_not_cached(window_store, monkeypatch):
    first = att.attest_daily_bars_window(window_store, S)
    size = next(iter(att._WINDOW_CACHE.values()))[0]
    monkeypatch.setattr(att, "_WINDOW_CACHE_BYTE_LIMIT", size + 32)
    for i in range(3):
        path = window_store / "lineage" / f"date={S[0]}.json"
        doc = json.loads(path.read_text())
        doc["revision"] = i
        path.write_text(json.dumps(doc))
        assert att.attest_daily_bars_window(window_store, S)["includes_suspended"]
    assert len(att._WINDOW_CACHE) == 1
    att._WINDOW_CACHE.clear()
    monkeypatch.setattr(att, "_WINDOW_CACHE_BYTE_LIMIT", 1)
    result = att.attest_daily_bars_window(window_store, S)
    assert result["includes_suspended"] == first["includes_suspended"] and not att._WINDOW_CACHE


def test_attestation_does_not_write_storage(window_store):
    def snapshot():
        return {p.relative_to(window_store).as_posix(): p.read_bytes()
                for p in window_store.rglob("*") if p.is_file()}

    before = snapshot()
    assert att.attest_daily_bars_window(window_store, S)["includes_suspended"]
    assert att.attest_daily_bars_window(window_store, S)["includes_suspended"]
    assert snapshot() == before


@pytest.mark.parametrize("corrupt", ["manifest", "lineage", "status"])
def test_corrupt_storage_fails_closed(window_store, corrupt):
    if corrupt == "manifest":
        path = window_store / "daily_bars" / "_manifest" / f"date={S[0]}.json"
    elif corrupt == "lineage":
        path = window_store / "lineage" / f"date={S[0]}.json"
    else:
        manifest = json.loads((window_store / "daily_bars" / "_manifest" / f"date={S[0]}.json").read_text())
        entry = next(e for e in manifest["files"] if e.get("kind") == "status_only")
        path = window_store / "daily_bars" / entry["path"]
    path.write_text("broken")
    result = att.attest_daily_bars_window(window_store, S)
    assert not result["includes_delisted"] and not result["includes_suspended"]
    assert "refused" in result["delisted"]["reasons"][0]


def test_recollected_status_upgrades_preintake_without_touching_price_files(window_store):
    from services.source_ingestion.tests.test_candidate_pool_market_feed import _status_observation

    # Simulate old-format day lineage: no status_known facts and no-close rows unknown.
    for path in (window_store / 'lineage').glob('*.json'):
        doc = json.loads(path.read_text())
        for run in doc['runs'].values():
            for cap in run.get('captures', []):
                cap['status_known'] = False
        path.write_text(json.dumps(doc))
    # Remove status-only files through their manifest for a genuine pre-intake store.
    for path in (window_store / 'daily_bars' / '_manifest').glob('*.json'):
        doc = json.loads(path.read_text())
        doc['files'] = [f for f in doc['files'] if f.get('kind') != 'status_only']
        for caps in (doc.get('lineage_captures') or {}).values():  # the manifest binds status with the capture
            for cap in caps:
                cap['status_known'] = False
        path.write_text(json.dumps(doc))
    before = {str(p): p.read_bytes() for d in ('daily_bars', 'lineage') for p in (window_store / d).rglob('*') if p.is_file()}
    assert att.attest_daily_bars_window(window_store, S)['includes_suspended'] is False
    for day in S:
        for venue in ('TWSE', 'TPEx'):
            _status_observation(window_store, day, venue, non_traded=['9999'])
    result = att.attest_daily_bars_window(window_store, S)
    assert result['includes_suspended'] and result['includes_delisted']
    assert all(Path(p).read_bytes() == data for p, data in before.items())
    assert result['suspended']['sessions_covered'] == len(S)


def test_read_only_inventory_exports_existing_sessions_and_status_known(window_store):
    import subprocess
    import sys

    before = {str(p): p.stat().st_mtime_ns for p in window_store.rglob('*') if p.is_file()}
    process = subprocess.run([sys.executable, '-m', 'services.source_ingestion.survivorship_attestation',
                              str(window_store), '--recollection-inventory'], capture_output=True, text=True, timeout=30)
    assert process.returncode == 0, process.stderr
    inventory = json.loads(process.stdout)
    assert inventory['sessions'] == S
    assert inventory['status_known'] == {'TWSE': S, 'TPEx': S}
    assert {str(p): p.stat().st_mtime_ns for p in window_store.rglob('*') if p.is_file()} == before


def test_full_window_evidence_keeps_status_known_without_retaining_symbol_sets(window_store, monkeypatch):
    from services.source_ingestion import candidate_pool_market_feed as feed
    from services.source_ingestion.tests.test_candidate_pool_market_feed import _status_observation

    for day in S:
        for venue in ('TWSE', 'TPEx'):
            path = _status_observation(window_store, day, venue, non_traded=[str(i) for i in range(10000, 16000)])
            doc = json.loads(path.read_text())
            doc['metadata']['normalized_row']['row_count'] = 6000
            path.write_text(json.dumps(doc))
    full = feed._read_captures_from_daily_bars(window_store, S)
    evidence = feed._read_captures_from_daily_bars(window_store, S, include_symbols=False)
    assert all(len(c['non_traded']) == 6000 for c in full.values())
    assert all(c['non_traded'] == set() for c in evidence.values())
    known, unknown = feed._suspension_captures(feed._partitions(window_store, att.SUSPENSION_DATASET), S, full)
    expected = att.attest_survivorship(S, full, known, suspension_unknown=unknown)
    result = att.attest_daily_bars_window(window_store, S)
    assert result['includes_suspended'] == expected['includes_suspended'] is True
    assert result['suspended'] == expected['suspended']


def test_non_traded_symbols_are_exposed_per_session_venue_with_their_explaining_input():
    known = caps(S)
    known[(S[0], "TWSE")] = {"ref": "page+twtawu", "no_close_row": ["2317.TWSE"], "suspension_record": ["2317.TWSE", "1234.TWSE"]}
    known[(S[1], "TPEx")] = {"ref": "page2+sprc", "no_close_row": [], "suspension_record": ["3665.TPEx"]}
    a = attest_survivorship(S, caps(S), known)
    nt = a["suspended"]["non_traded"]
    assert nt["sessions"] == {
        S[0]: {"TWSE": {"ref": "page+twtawu", "no_close_row": ["2317.TWSE"],
                         "suspension_record": ["2317.TWSE", "1234.TWSE"]}},
        S[1]: {"TPEx": {"ref": "page2+sprc", "no_close_row": [], "suspension_record": ["3665.TPEx"]}}}
    assert nt["status_unknown"] == {} and a["schema_version"] == "survivorship_attestation.v1"


def test_non_traded_status_unknown_sessions_are_listed_not_treated_as_traded():
    a = attest_survivorship(S, caps(S), caps(S[:2]) | caps(S[2:], ("TWSE",)))
    assert a["suspended"]["non_traded"]["status_unknown"] == {"TPEx": [S[2]]}
    assert attest_survivorship(S, caps(S), {})["suspended"]["non_traded"]["status_unknown"] == {
        v: S for v in ("TWSE", "TPEx")}


def test_window_read_exposes_non_traded_and_the_memo_stays_bounded(window_store):
    first = att.attest_daily_bars_window(window_store, S)
    nt = first["suspended"]["non_traded"]
    assert nt["status_unknown"] == {}
    for day in S:
        for venue in ("TWSE", "TPEx"):
            item = nt["sessions"][day][venue]
            assert item["no_close_row"] and all(sym.endswith("." + venue) for sym in item["no_close_row"])
            assert item["suspension_record"] == [] and item["ref"]
    (size, _), = att._WINDOW_CACHE.values()
    assert size <= att._WINDOW_CACHE_BYTE_LIMIT
    assert att.attest_daily_bars_window(window_store, S) == first  # warm read returns the same field


def test_feed_suspension_capture_tags_each_symbol_with_its_input(window_store):
    from services.source_ingestion import candidate_pool_market_feed as feed

    captures = feed._read_captures_from_daily_bars(window_store, S)
    known, _ = feed._suspension_captures(feed._partitions(window_store, att.SUSPENSION_DATASET), S, captures)
    entry = known[(S[0], "TWSE")]
    assert entry["no_close_row"] == sorted(captures[(S[0], "TWSE")]["non_traded"]) and entry["suspension_record"] == []
    assert entry["suspended_symbols"] == entry["no_close_row"]  # existing field unchanged


def test_projected_window_preserves_coverage_refs_and_selected_non_traded(window_store):
    from services.source_ingestion.tests.test_candidate_pool_market_feed import _status_observation

    for day in S:
        for venue in ('TWSE', 'TPEx'):
            _status_observation(window_store, day, venue, non_traded=['2317', '00631L', '9999'])
    full = att.attest_daily_bars_window(window_store, S)
    selected = ['2317.TW', '00631L.TWO']
    projected = att.attest_daily_bars_window(window_store, S, symbols=selected)
    assert projected['includes_delisted'] is projected['includes_suspended'] is True
    assert projected['delisted'] == full['delisted']
    assert projected['symbol_projection'] == ['00631L.TPEx', '2317.TWSE']
    expected = json.loads(json.dumps(full['suspended']))
    for venues in expected['non_traded']['sessions'].values():
        for item in venues.values():
            for name in ('no_close_row', 'suspension_record'):
                item[name] = [s for s in item[name] if s in projected['symbol_projection']]
    assert projected['suspended'] == expected
    assert projected['evidence_digest'] != full['evidence_digest']
    assert att.attest_daily_bars_window(window_store, S, symbols=['00631L.TPEX', '2317.TWSE']) == projected
    other = att.attest_daily_bars_window(window_store, S, symbols=['9999.TW'])
    assert other['evidence_digest'] != projected['evidence_digest']
    assert att.attest_daily_bars_window(window_store, S) == full


@pytest.mark.parametrize('bad', [[], '2317.TW', [None], ['2317'], ['2317.TW'] * 501])
def test_invalid_projection_fails_closed_before_evidence_read(tmp_path, monkeypatch, bad):
    def refuse(*args, **kwargs):
        raise AssertionError('must not read')
    monkeypatch.setattr(att, '_window_evidence', refuse)
    result = att.attest_daily_bars_window(tmp_path, S, symbols=bad)
    assert not result['includes_delisted'] and not result['includes_suspended']
    assert 'ValueError' in result['delisted']['reasons'][0]


def test_projection_preserves_other_venue_gap_and_invalidates_on_status_rewrite(window_store):
    from services.source_ingestion.tests.test_candidate_pool_market_feed import _status_observation

    before = att.attest_daily_bars_window(window_store, S, symbols=['2317.TW'])
    _status_observation(window_store, S[0], 'TWSE', non_traded=['2317'])
    after = att.attest_daily_bars_window(window_store, S, symbols=['2317.TW'])
    assert after['evidence_digest'] != before['evidence_digest']
    assert after['suspended']['non_traded']['sessions'][S[0]]['TWSE']['no_close_row'] == ['2317.TWSE']
    path = window_store / 'normalized' / att.SUSPENSION_DATASET / f'date={S[0]}' / 'records.jsonl'
    path.write_text(path.read_text().splitlines()[0] + '\n')  # only TWSE remains
    gap = att.attest_daily_bars_window(window_store, S, symbols=['2317.TW'])
    assert gap['includes_delisted'] and not gap['includes_suspended']
    assert all('TPEx' in item['reason'] for item in gap['suspended']['gaps'])


def test_capture_scan_retains_at_most_one_day_manifest(window_store, monkeypatch):
    from services.source_ingestion import candidate_pool_market_feed as feed
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    original = DailyBarsReader._manifest
    retained = []
    def read(self, day):
        result = original(self, day)
        retained.append(len(self._manifest_cache))
        return result
    monkeypatch.setattr(DailyBarsReader, '_manifest', read)
    assert len(feed._read_captures_from_daily_bars(window_store, S)) == 2 * len(S)
    assert max(retained) == 1


def test_projection_filters_suspension_records_without_changing_known_status(window_store):
    path = window_store / 'normalized' / att.SUSPENSION_DATASET / f'date={S[0]}' / 'records.jsonl'
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        row['metadata']['normalized_row'].update(symbol='00631L', suspended_date=S[0], resumed_date=S[2])
    path.write_text('\n'.join(json.dumps(row) for row in rows))
    projected = att.attest_daily_bars_window(window_store, S, symbols=['00631L.TW'])
    assert projected['includes_suspended']
    sessions = projected['suspended']['non_traded']['sessions']
    assert sessions[S[0]]['TWSE']['suspension_record'] == ['00631L.TWSE']
    assert sessions[S[1]]['TWSE']['suspension_record'] == ['00631L.TWSE']
    assert S[2] not in sessions  # resume boundary is half-open
    assert all('TPEx' not in venues for venues in sessions.values())


def test_legacy_capture_without_status_rows_keeps_unknown_without_expanding_row_ids(window_store, monkeypatch):
    from services.source_ingestion import candidate_pool_market_feed as feed
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    class UnusedRowIds(list):
        def __iter__(self):
            raise AssertionError('no status rows to join against these legacy price IDs')

    read_lineage = DailyBarsReader.read_lineage
    read_days = []

    def legacy_lineage(self, day):
        read_days.append(day)
        doc = read_lineage(self, day)
        for run in doc['runs'].values():
            for cap in run['captures']:
                cap.pop('status_known', None)
                cap['row_source_ids'] = UnusedRowIds(['price-only'] * 6000)
        return doc

    for day in S:
        path = window_store / 'daily_bars' / '_manifest' / f'date={day}.json'
        doc = json.loads(path.read_text())
        doc.pop('lineage_captures')  # exercise the real legacy lineage fallback
        path.write_text(json.dumps(doc))
    monkeypatch.setattr(DailyBarsReader, 'read_lineage', legacy_lineage)
    monkeypatch.setattr(DailyBarsReader, 'read_not_traded', lambda self, day: [])
    captures = feed._read_captures_from_daily_bars(window_store, S)
    assert read_days == S  # lineage still supplies both venues' provenance
    assert set(captures) == {(day, venue) for day in S for venue in ('TWSE', 'TPEx')}
    assert all('non_traded' not in cap and '#0123456789ab' in cap['ref'] for cap in captures.values())
    known, unknown = feed._suspension_captures(feed._partitions(window_store, att.SUSPENSION_DATASET), S, captures)
    result = att.attest_survivorship(S, captures, known, suspension_unknown=unknown)
    assert result['includes_delisted'] and not result['includes_suspended']
    assert len(result['suspended']['gaps']) == len(S)


def test_recollected_suspension_intervals_are_unique_and_projected_before_sessions(window_store):
    from services.source_ingestion import candidate_pool_market_feed as feed

    path = window_store / 'normalized' / att.SUSPENSION_DATASET / f'date={S[0]}' / 'records.jsonl'
    coverage = [json.loads(line) for line in path.read_text().splitlines()]
    records = []
    for venue_row in coverage:
        for code, start, end in [('2317', S[0], S[1]), ('2317', S[2], None), ('9999', S[0], None)]:
            row = json.loads(json.dumps(venue_row))
            row['metadata']['normalized_row'].update(symbol=code, suspended_date=start, resumed_date=end)
            records.append(row)
    path.write_text('\n'.join(json.dumps(row) for row in coverage + records))
    captures = feed._read_captures_from_daily_bars(window_store, S)
    expected = feed._suspension_captures([path], S, captures)
    # Repeated observations must not multiply work by the number of sessions.
    path.write_text('\n'.join(json.dumps(row) for row in coverage + records * 1000))
    assert feed._suspension_captures([path], S, captures) == expected
    selected = frozenset({'2317.TWSE'})
    windows, events = feed._suspension_windows([path], symbols=selected)
    assert set(windows) == {'TWSE', 'TPEx'}  # projection retains other-venue range proof
    assert events == {'TWSE': {('2317.TWSE', S[0], S[1]), ('2317.TWSE', S[2], None)}}
    projected, unknown = feed._suspension_captures([path], S, captures, symbols=selected)
    assert not unknown
    assert [projected[(day, 'TWSE')]['suspension_record'] for day in S] == [
        ['2317.TWSE'], [], ['2317.TWSE']]
    assert all(not projected[(day, 'TPEx')]['suspension_record'] for day in S)
    # A relevant event in an uncovered venue cannot invent its range evidence.
    only_twse = [row for row in coverage + records if row['metadata']['normalized_row']['venue'] == 'TWSE']
    path.write_text('\n'.join(json.dumps(row) for row in only_twse))
    _, unknown = feed._suspension_captures([path], S, captures, symbols=selected)
    assert set(unknown) == {(day, 'TPEx') for day in S}


def test_executable_probe_attests_the_requested_window_and_projection_without_writes(window_store):
    import subprocess
    import sys

    before = {str(p): p.stat().st_mtime_ns for p in window_store.rglob('*') if p.is_file()}
    process = subprocess.run([sys.executable, '-m', 'services.source_ingestion.survivorship_attestation',
                              str(window_store), '--first-session', S[1], '--last-session', S[-1],
                              '--symbols', '1001.TW', '--require-complete'],
                             capture_output=True, text=True, timeout=30)
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert result['passed'] and result['cold_budget_seconds'] == 90
    assert result['warm_parquet_reads'] == 0
    assert result['attestation']['symbol_projection'] == ['1001.TWSE']
    assert result['attestation']['window'] == {'first': S[1], 'last': S[-1], 'sessions': 2}
    assert {str(p): p.stat().st_mtime_ns for p in window_store.rglob('*') if p.is_file()} == before
