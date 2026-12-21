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
    assert len(opened) == 0  # write-time summaries in manifests avoid opening any Parquet file
    # Legacy fallback (manifest without survivorship_evidence) opens only status-only Parquet files, never price files.
    for day in S:
        mp = window_store / "daily_bars" / "_manifest" / f"date={day}.json"
        doc = json.loads(mp.read_text())
        doc.pop("survivorship_evidence", None)
        mp.write_text(json.dumps(doc))
    att._WINDOW_CACHE.clear()
    fallback = att.attest_daily_bars_window(window_store, market["trading_sessions"])
    assert fallback["includes_delisted"] is True and fallback["includes_suspended"] is True
    assert {k: v for k, v in fallback.items() if k not in ("store", "evidence_digest")} == market["survivorship_attestation"]
    assert len(opened) == len(S)


def test_omitted_stored_session_is_a_gap_even_if_calendar_says_closed(window_store, monkeypatch):
    from services.source_ingestion import candidate_pool_market_feed as feed

    def closed_days(root, *, parsed_holiday_manifests, status_observations):
        assert root == window_store
        return {S[1]: {"ref": "holiday"}}

    monkeypatch.setattr(feed, "_read_closed_days_from_store", closed_days)
    result = att.attest_daily_bars_window(window_store, [S[0], S[2]])
    assert not result["includes_delisted"] and not result["includes_suspended"]
    assert "holiday" in result["delisted"]["evidence_refs"]
    assert result["delisted"]["gaps"] == [{"session": S[1], "reason": "stored session omitted from requested window"}]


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

    # Remove write-time summary for one day so fallback invokes read_not_traded.
    mp = window_store / "daily_bars" / "_manifest" / f"date={S[0]}.json"
    doc = json.loads(mp.read_text())
    doc.pop("survivorship_evidence", None)
    mp.write_text(json.dumps(doc))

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


def test_rewrite_between_digest_and_read_is_retryable_not_corruption(window_store, monkeypatch):
    from services.source_ingestion import candidate_pool_market_feed as feed
    from services.source_ingestion.daily_bars_store import DailyBarsCorrupt

    def raced(*args, **kwargs):
        (window_store / "lineage" / f"date={S[0]}.json").write_text('{"runs":{}}')
        raise DailyBarsCorrupt("status-only size check")

    monkeypatch.setattr(feed, "_read_captures_from_daily_bars", raced)
    result = att.attest_daily_bars_window(window_store, S)
    assert not result["includes_delisted"] and not result["includes_suspended"]
    assert "evidence changed during attestation; retry the window" in result["delisted"]["reasons"][0]
    assert "DailyBarsCorrupt" not in result["delisted"]["reasons"][0]


def test_unchanged_read_error_still_reports_refusal(window_store, monkeypatch):
    from services.source_ingestion import candidate_pool_market_feed as feed

    def boom(*args, **kwargs):
        raise OSError("real failure")

    monkeypatch.setattr(feed, "_read_captures_from_daily_bars", boom)
    assert "real failure" in att.attest_daily_bars_window(window_store, S)["delisted"]["reasons"][0]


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
        # Legacy manifest without lineage_captures relies on lineage JSON (modern manifests bind captures directly).
        mp = window_store / "daily_bars" / "_manifest" / f"date={S[0]}.json"
        doc = json.loads(mp.read_text())
        doc.pop("lineage_captures", None)
        doc.pop("survivorship_evidence", None)
        mp.write_text(json.dumps(doc))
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
    known, unknown = feed._suspension_captures_from_store(window_store, S, full)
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
    known, _ = feed._suspension_captures_from_store(window_store, S, captures)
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
    known, unknown = feed._suspension_captures_from_store(window_store, S, captures)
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
    expected = feed._suspension_captures_from_store(window_store, S, captures)
    # Repeated observations must not multiply work by the number of sessions.
    path.write_text('\n'.join(json.dumps(row) for row in coverage + records * 1000))
    assert feed._suspension_captures_from_store(window_store, S, captures) == expected
    selected = frozenset({'2317.TWSE'})
    windows, events = feed._suspension_windows([path], symbols=selected)
    assert set(windows) == {'TWSE', 'TPEx'}  # projection retains other-venue range proof
    assert events == {'TWSE': {('2317.TWSE', S[0], S[1]), ('2317.TWSE', S[2], None)}}
    projected, unknown = feed._suspension_captures_from_store(window_store, S, captures, symbols=selected)
    assert not unknown
    assert [projected[(day, 'TWSE')]['suspension_record'] for day in S] == [
        ['2317.TWSE'], [], ['2317.TWSE']]
    assert all(not projected[(day, 'TPEx')]['suspension_record'] for day in S)
    # A relevant event in an uncovered venue cannot invent its range evidence.
    only_twse = [row for row in coverage + records if row['metadata']['normalized_row']['venue'] == 'TWSE']
    path.write_text('\n'.join(json.dumps(row) for row in only_twse))
    _, unknown = feed._suspension_captures_from_store(window_store, S, captures, symbols=selected)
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


# --- SOURCE-SURVIVORSHIP-EVIDENCE-AT-WRITE-20261204: hosted-shaped equivalence & fail-closed tests ---

def _build_hosted_shaped_store(tmp_path: Path) -> tuple[Path, list[str]]:
    """Build a hosted-shaped fixture covering:
    - legacy (pre-dedup, no lineage_captures, status_known=False) and modern recollection lineage across both venues;
    - scheduled both-venue holiday, one-venue-only holiday, and dated both-venue empty status closure;
    - tw_market_status_capture recollections upgrading legacy pre-intake days;
    - multi-session suspension intervals (bounded + open-ended) and repeated run files across multiple dates;
    - known halts (no_close_row + suspension_record overlapping & disjoint).
    """
    pytest.importorskip("pyarrow")
    from types import SimpleNamespace
    from services.source_ingestion.connectors import SourceConnector, SourceRecord
    from services.source_ingestion.daily_bars_store import DailyBarsStore
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.tests.test_candidate_pool_market_feed import _status_observation
    from services.source_ingestion.tests.test_daily_bars_store import make_rows

    # Trading week + next week:
    # 2026-10-12 (Mon, legacy pre-intake + status recollection)
    # 2026-10-13 (Tue, official both-venue holiday -> closed)
    # 2026-10-14 (Wed, legacy pre-intake + status recollection)
    # 2026-10-15 (Thu, unscheduled closure via both-venue empty status capture -> closed)
    # 2026-10-16 (Fri, modern daily_bars with status_only parquet)
    # 2026-10-19 (Mon, modern daily_bars with status_only parquet)
    sessions = ["2026-10-12", "2026-10-14", "2026-10-16", "2026-10-19"]
    store = DailyBarsStore(tmp_path)
    for day in sessions:
        rows = make_rows(4, trade_date=day, run=f"run-{day}")
        for i, row in enumerate(rows):
            venue, source, endpoint = (
                ("TWSE", "collector-tw-twse-price-history", "MI_INDEX")
                if i < 2
                else ("TPEx", "collector-tw-tpex-price-history", "dailyQuotes")
            )
            row.update(
                trading_status="traded",
                available_time=datetime(2026, 10, 20, tzinfo=timezone.utc),
                _capture={"venue": venue, "collector_source_id": source, "upstream_endpoint": endpoint,
                          "bundle_sha12": "0123456789ab"},
            )
            if i == 1:
                row.update(symbol="2317.TW", trading_status="not_traded", close=None)
            elif i == 3:
                row.update(symbol="6488.TWO", trading_status="not_traded", close=None)
        store.write_day(day, rows, ingest_run_id=f"run-{day}")

    # Turn 2026-10-12 and 2026-10-14 into true legacy manifests (no lineage_captures, no status_only,
    # legacy per-row lineage with status_known=False), then upgrade them with tw_market_status_capture!
    for legacy_day in ("2026-10-12", "2026-10-14"):
        mp = tmp_path / "daily_bars" / "_manifest" / f"date={legacy_day}.json"
        m = json.loads(mp.read_text(encoding="utf-8"))
        m["files"] = [f for f in m["files"] if f.get("kind") != "status_only"]
        m.pop("lineage_captures", None)
        m.pop("survivorship_evidence", None)
        mp.write_text(json.dumps(m), encoding="utf-8")
        lp = tmp_path / "lineage" / f"date={legacy_day}.json"
        ldoc = json.loads(lp.read_text(encoding="utf-8"))
        for run in ldoc["runs"].values():
            for cap in run.get("captures", ()):
                cap["status_known"] = False
                cap.pop("row_source_prefix", None)
                cap["row_source_ids"] = ["src-0", "src-1", "src-2", "src-3"]
        lp.write_text(json.dumps(ldoc), encoding="utf-8")
        # Summarize legacy days via DailyBarsStore.summarize_day_survivorship
        assert store.summarize_day_survivorship(legacy_day)["written"] is True
        # Status recollection upgrades non_traded on legacy days
        _status_observation(tmp_path, legacy_day, "TWSE", non_traded=["2317", "2314"])
        _status_observation(tmp_path, legacy_day, "TPEx", non_traded=["6488", "1788"])

    # Dated both-venue empty status capture closes 2026-10-15
    _status_observation(tmp_path, "2026-10-15", "TWSE", empty=True, observed="2026-10-16T01:00:00Z")
    _status_observation(tmp_path, "2026-10-15", "TPEx", empty=True, observed="2026-10-16T01:00:00Z")

    # Write holidays and suspensions through the production MarketDataStorageWriter (so write-time summaries run!)
    writer = MarketDataStorageWriter(tmp_path)
    conn = SourceConnector(connector_id="collector-tw-trading-suspension", source_type="market",
                           provider="collector", license_scope="internal", metadata={})
    # Holidays: 2026-10-13 closed on both venues; 2026-10-20 closed on TWSE only (must NOT close day)
    h_conn = SourceConnector(connector_id="collector-tw-trading-holidays", source_type="market",
                             provider="collector", license_scope="internal", metadata={})
    h_recs = [
        SourceRecord(source_id="h-twse-13", connector_id="c", source_type="market", title="t", content_ref="r",
                     metadata={"dataset": att.HOLIDAY_DATASET, "date": "2026-10-13", "normalized_row": {
                         "dataset": att.HOLIDAY_DATASET, "venue": "TWSE", "date": "2026-10-13", "closed": True,
                         "api_endpoint": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101"}}),
        SourceRecord(source_id="h-tpex-13", connector_id="c", source_type="market", title="t", content_ref="r",
                     metadata={"dataset": att.HOLIDAY_DATASET, "date": "2026-10-13", "normalized_row": {
                         "dataset": att.HOLIDAY_DATASET, "venue": "TPEx", "date": "2026-10-13", "closed": True,
                         "api_endpoint": "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?date=2026"}}),
        SourceRecord(source_id="h-twse-20", connector_id="c", source_type="market", title="t", content_ref="r",
                     metadata={"dataset": att.HOLIDAY_DATASET, "date": "2026-10-20", "normalized_row": {
                         "dataset": att.HOLIDAY_DATASET, "venue": "TWSE", "date": "2026-10-20", "closed": True,
                         "api_endpoint": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101"}}),
    ]
    writer.write_run(result=SimpleNamespace(records=h_recs, run=SimpleNamespace(ingest_run_id="run-h1")), connector=h_conn)
    writer.write_run(result=SimpleNamespace(records=h_recs, run=SimpleNamespace(ingest_run_id="run-h2")), connector=h_conn)

    # Suspensions across multiple dates & repeated runs:
    # - 2317.TWSE suspended 2026-10-12..2026-10-16 (spans 10-12 & 10-14; resumes half-open on 10-16)
    # - 2454.TWSE suspended 2026-10-14..None (open-ended halt: covers 10-14, 10-16, 10-19)
    # - 1788.TPEx suspended 2026-10-12..2026-10-19 (covers 10-12, 10-14, 10-16; resumes 10-19)
    def _srec(sid: str, venue: str, ep: str, sym: str, start: str, end: str | None) -> SourceRecord:
        nrow = {"dataset": att.SUSPENSION_DATASET, "venue": venue, "api_endpoint": ep,
                "symbol": sym, "suspended_date": start, "date": start}
        if end is not None:
            nrow["resumed_date"] = end
        return SourceRecord(source_id=sid, connector_id="c", source_type="market", title="t", content_ref="r",
                            metadata={"dataset": att.SUSPENSION_DATASET, "date": start, "normalized_row": nrow})

    twse_ep_1 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261018&response=json"
    twse_ep_2 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261019&response=json"
    tpex_ep = "https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?date=2026&response=json"
    batch1 = [
        _srec("s1", "TWSE", twse_ep_1, "2317", "2026-10-12", "2026-10-16"),
        _srec("s2", "TPEx", tpex_ep, "1788", "2026-10-12", "2026-10-19"),
    ]
    batch2 = [
        _srec("s3", "TWSE", twse_ep_2, "2317", "2026-10-12", "2026-10-16"),
        _srec("s4", "TWSE", twse_ep_2, "2454", "2026-10-14", None),
        _srec("s5", "TPEx", tpex_ep, "1788", "2026-10-12", "2026-10-19"),
    ]
    writer.write_run(result=SimpleNamespace(records=batch1, run=SimpleNamespace(ingest_run_id="run-s1")), connector=conn)
    writer.write_run(result=SimpleNamespace(records=batch2, run=SimpleNamespace(ingest_run_id="run-s2")), connector=conn)
    return tmp_path, sessions


@pytest.mark.parametrize("symbols", [None, ["2317.TW", "2454.TW", "1788.TWO"]])
def test_hosted_shaped_summary_read_equals_full_computation_without_lineage_or_parquet_reads(tmp_path, monkeypatch, symbols):
    """Acceptance 3, 4 & 7: legacy + recollection lineage, both venues, holidays + status captures,
    spanning suspension intervals, known halts, full-market and projected — exact match to full path,
    with zero lineage JSON or status Parquet opens, single-pass status_capture read, and zero new
    file families created under normalized/."""
    from services.source_ingestion import candidate_pool_market_feed as feed
    from services.source_ingestion.daily_bars_reader import DailyBarsReader
    import pyarrow.parquet as pq

    root, sessions = _build_hosted_shaped_store(tmp_path)
    # Existing file layout preserved: no _survivorship_summary.json or .summary.lock under normalized/.
    extra_aux = [p for p in (root / "normalized").rglob("*") if p.is_file() and not p.name.endswith(".jsonl")]
    assert extra_aux == []

    att._WINDOW_CACHE.clear()
    expected = att.attest_daily_bars_window_full(root, sessions, symbols=symbols)
    assert expected["includes_delisted"] is True and expected["includes_suspended"] is True
    assert expected["suspended"]["non_traded"]["sessions"]["2026-10-14"]["TWSE"]["suspension_record"] == [
        "2317.TWSE", "2454.TWSE"
    ]
    assert expected["suspended"]["non_traded"]["sessions"]["2026-10-16"]["TWSE"]["suspension_record"] == ["2454.TWSE"]
    assert expected["suspended"]["non_traded"]["sessions"]["2026-10-19"]["TWSE"]["suspension_record"] == ["2454.TWSE"]
    assert expected["suspended"]["non_traded"]["sessions"]["2026-10-16"]["TPEx"]["suspension_record"] == ["1788.TPEx"]
    assert "TPEx" not in expected["suspended"]["non_traded"]["sessions"]["2026-10-19"] or (
        expected["suspended"]["non_traded"]["sessions"]["2026-10-19"]["TPEx"]["suspension_record"] == []
    )

    def forbid_lineage(*args, **kwargs):
        raise AssertionError("summary read must not open lineage JSON")

    def forbid_parquet(*args, **kwargs):
        raise AssertionError("summary read must not open Parquet")

    status_reads: list[str] = []
    orig_iter = feed._iter_normalized_rows

    def spy_iter(path):
        if att.STATUS_CAPTURE_DATASET in Path(path).parts:
            status_reads.append(str(path))
        return orig_iter(path)

    with monkeypatch.context() as mp:
        mp.setattr(DailyBarsReader, "read_lineage", forbid_lineage)
        mp.setattr(DailyBarsReader, "read_not_traded", forbid_parquet)
        mp.setattr(pq, "ParquetFile", forbid_parquet)
        mp.setattr(feed, "_iter_normalized_rows", spy_iter)
        actual = att.attest_daily_bars_window(root, sessions, symbols=symbols)

    assert actual == expected
    # Each status_capture file is read at most once (shared between captures and closed_days).
    assert len(status_reads) == len(set(status_reads))


def test_omitted_stored_session_and_stale_summaries_match_full_and_fallback_per_day_only(tmp_path, monkeypatch):
    """Acceptance 3 & 4: omitted stored session gap, stale manifest summary after rewrite, and
    modified legacy lineage fall back for ONLY that one day (never per window), and evidence_digest
    changes whenever any underlying content (including auxiliary run files) changes."""
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    root, sessions = _build_hosted_shaped_store(tmp_path)
    att._WINDOW_CACHE.clear()

    # Shape 5: omitted stored session matches full computation exactly.
    omitted_window = [sessions[0], sessions[2], sessions[3]]  # omits stored 2026-10-14
    assert att.attest_daily_bars_window(root, omitted_window) == att.attest_daily_bars_window_full(root, omitted_window)
    res_omitted = att.attest_daily_bars_window(root, omitted_window)
    assert not res_omitted["includes_delisted"] and not res_omitted["includes_suspended"]
    assert {"session": "2026-10-14", "reason": "stored session omitted from requested window"} in res_omitted["delisted"]["gaps"]

    # Shape 6a: stale modern day manifest after rewrite (content_digest changed without updating summary)
    # falls back for ONLY that one day; digest changes and result equals full computation.
    before = att.attest_daily_bars_window(root, sessions)
    mp = root / "daily_bars" / "_manifest" / "date=2026-10-16.json"
    doc = json.loads(mp.read_text(encoding="utf-8"))
    doc["content_digest"] = "rewritten-digest-20261016"
    mp.write_text(json.dumps(doc), encoding="utf-8")

    fallback_not_traded: list[str] = []
    orig_nt = DailyBarsReader.read_not_traded

    def spy_nt(self, day):
        fallback_not_traded.append(day)
        return orig_nt(self, day)

    att._WINDOW_CACHE.clear()
    with monkeypatch.context() as mp_ctx:
        mp_ctx.setattr(DailyBarsReader, "read_not_traded", spy_nt)
        after_stale_day = att.attest_daily_bars_window(root, sessions)
    expected_stale_day = att.attest_daily_bars_window_full(root, sessions)
    assert fallback_not_traded == ["2026-10-16"]  # ONLY the stale session fell back
    assert after_stale_day == expected_stale_day
    assert after_stale_day["evidence_digest"] != before["evidence_digest"]

    # Shape 6b: modified legacy lineage file invalidates ONLY that legacy day's binding_digest.
    lp = root / "lineage" / "date=2026-10-12.json"
    ldoc = json.loads(lp.read_text(encoding="utf-8"))
    ldoc["calendar_evidence"]["touched"] = {"note": "changed"}
    lp.write_text(json.dumps(ldoc), encoding="utf-8")

    fallback_lineage: list[str] = []
    orig_lin = DailyBarsReader.read_lineage

    def spy_lin(self, day):
        fallback_lineage.append(day)
        return orig_lin(self, day)

    att._WINDOW_CACHE.clear()
    with monkeypatch.context() as mp_ctx:
        mp_ctx.setattr(DailyBarsReader, "read_lineage", spy_lin)
        after_stale_lineage = att.attest_daily_bars_window(root, sessions)
    assert fallback_lineage == ["2026-10-12"]  # 2026-10-14 stayed on its manifest summary
    assert after_stale_lineage == att.attest_daily_bars_window_full(root, sessions)
    assert after_stale_lineage["evidence_digest"] != after_stale_day["evidence_digest"]

    # Shape 6c: new keyed suspension record changes evidence_digest and shows up in both summary and full paths.
    from services.source_ingestion.connectors.base import SourceConnector, SourceRecord
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from types import SimpleNamespace

    MarketDataStorageWriter(root).write_run(
        result=SimpleNamespace(
            records=[SourceRecord(
                source_id="s-extra", connector_id="c", source_type="market", title="t", content_ref="r",
                metadata={"dataset": att.SUSPENSION_DATASET, "date": "2026-10-19", "normalized_row": {
                    "dataset": att.SUSPENSION_DATASET, "venue": "TWSE", "date": "2026-10-19",
                    "api_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261019&response=json",
                    "symbol": "2330", "suspended_date": "2026-10-19", "resumed_date": None,
                }},
            )],
            run=SimpleNamespace(ingest_run_id="run-s3"),
        ),
        connector=SourceConnector(connector_id="collector-tw-trading-suspension", source_type="market",
                                  provider="collector", license_scope="internal", metadata={}),
    )

    att._WINDOW_CACHE.clear()
    after_extra_susp = att.attest_daily_bars_window(root, sessions)
    expected_extra_susp = att.attest_daily_bars_window_full(root, sessions)
    assert after_extra_susp == expected_extra_susp
    assert after_extra_susp["evidence_digest"] != after_stale_lineage["evidence_digest"]
    assert "2330.TWSE" in after_extra_susp["suspended"]["non_traded"]["sessions"]["2026-10-19"]["TWSE"]["suspension_record"]


def test_executable_probe_compare_full_and_budgets_without_writes(tmp_path):
    """Acceptance 6: read-only CLI probe verifies cold time/disk budgets and --compare-full parity."""
    import subprocess
    import sys

    root, _ = _build_hosted_shaped_store(tmp_path)
    before = {str(p): p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}
    process = subprocess.run(
        [
            sys.executable, "-m", "services.source_ingestion.survivorship_attestation",
            str(root), "--cold-budget-seconds", "10", "--cold-disk-budget-mb", "100",
            "--compare-full", "--require-complete", "--no-warm", "--omit-attestation",
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert result["passed"] is True
    assert result["cold_budget_seconds"] == 10.0 and result["cold_disk_budget_mb"] == 100.0
    assert result["full_comparison"]["flags_gaps_match"] is True
    assert result["full_comparison"]["exact_match"] is True
    assert "attestation" not in result
    assert {str(p): p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()} == before


# -- SOURCE-SURVIVORSHIP-AUX-DATASETS-KEYED-20261204 -------------------------------------------------------

def _build_dual_run_files_and_keyed_store(tmp_path: Path) -> tuple[Path, list[str]]:
    """Build a hosted-shaped store with legacy normalized/ run files (including duplicates)
    covering all AC5 shapes, then backfill into keyed/ leaving legacy run files intact."""
    import subprocess
    import sys
    from types import SimpleNamespace
    from services.source_ingestion.connectors.base import SourceConnector, SourceRecord
    from services.source_ingestion.daily_bars_store import DailyBarsStore
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.tests.test_daily_bars_store import make_rows
    from scripts.backfill_keyed_aux_datasets import backfill_store

    # Window: 2026-10-12 (Mon), [10-13 holiday], 2026-10-14 (Wed), [10-15 unscheduled closure],
    # 2026-10-16 (Fri), 2026-10-19 (Mon), 2026-10-20 (Tue - outside TWSE suspension endDate=20261019)
    sessions = ["2026-10-12", "2026-10-14", "2026-10-16", "2026-10-19", "2026-10-20"]
    bars_store = DailyBarsStore(tmp_path)
    for idx, day in enumerate(sessions):
        rows = make_rows(4, trade_date=day, run=f"run-{day}")
        for i, row in enumerate(rows):
            venue, source, endpoint = (
                ("TWSE", "collector-tw-twse-price-history", "MI_INDEX")
                if i < 2
                else ("TPEx", "collector-tw-tpex-price-history", "dailyQuotes")
            )
            # 2026-10-12: legacy pre-intake (no status_known, upgraded by tw_market_status_capture)
            # 2026-10-14: legacy pre-intake WITHOUT status_capture on TPEx (unknown non_traded)
            # 2026-10-16, 10-19, 10-20: modern with trading_status
            if idx in (0, 1):
                row.update(
                    available_time=datetime(2026, 10, 21, tzinfo=timezone.utc),
                    _capture={"venue": venue, "collector_source_id": source, "upstream_endpoint": endpoint,
                              "bundle_sha12": f"leg{idx:09d}"},
                )
            else:
                row.update(
                    trading_status="traded",
                    available_time=datetime(2026, 10, 21, tzinfo=timezone.utc),
                    _capture={"venue": venue, "collector_source_id": source, "upstream_endpoint": endpoint,
                              "bundle_sha12": f"mod{idx:09d}"},
                )
                if i % 2:
                    row.update(trading_status="not_traded", close=None)
        bars_store.write_day(day, rows, ingest_run_id=f"run-{day}")

    # Write legacy run files directly (explicit run_files mode) to mirror hosted pre-backfill state.
    def _write_run_file(dataset: str, day: str, name: str, rows: list[dict]) -> None:
        p = tmp_path / "normalized" / dataset / f"date={day}" / f"{name}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n", encoding="utf-8")

    # 1. Holidays: 2026-10-13 closed on both venues (duplicated across 2 runs)
    h_twse = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101&response=json"
    h_tpex = "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?date=2026&response=json"
    hol_rows = [
        {"source_id": "h1", "connector_id": "collector-tw-trading-holidays", "dataset": att.HOLIDAY_DATASET,
         "metadata": {"dataset": att.HOLIDAY_DATASET, "date": "2026-10-13", "normalized_row": {
             "dataset": att.HOLIDAY_DATASET, "venue": "TWSE", "date": "2026-10-13", "trade_date": "2026-10-13",
             "holiday_name": "國慶補假", "is_closed": True, "closed": True, "api_endpoint": h_twse}}},
        {"source_id": "h2", "connector_id": "collector-tw-trading-holidays", "dataset": att.HOLIDAY_DATASET,
         "metadata": {"dataset": att.HOLIDAY_DATASET, "date": "2026-10-13", "normalized_row": {
             "dataset": att.HOLIDAY_DATASET, "venue": "TPEx", "date": "2026-10-13", "trade_date": "2026-10-13",
             "holiday_name": "國慶補假", "is_closed": True, "closed": True, "api_endpoint": h_tpex}}},
    ]
    _write_run_file(att.HOLIDAY_DATASET, "2026-10-13", "run-h1", hol_rows)
    _write_run_file(att.HOLIDAY_DATASET, "2026-10-13", "run-h2", hol_rows)

    # 2. Status captures:
    # - 2026-10-12: known non_traded for both venues
    # - 2026-10-14: known non_traded for TWSE ONLY (TPEx stays unknown -> pre-intake gap)
    # - 2026-10-15: unscheduled weekday closure (both venues no_data=True, row_count=0, observed after 2026-10-15)
    def _status_row(day: str, venue: str, *, known: bool, no_data: bool, row_count: int, non_traded: list[str], tag: str) -> dict:
        sha = (tag * 64)[:64]
        source_id = "collector-tw-twse-price-history" if venue == "TWSE" else "collector-tw-tpex-price-history"
        upstream = "MI_INDEX" if venue == "TWSE" else "dailyQuotes"
        return {
            "source_id": f"st-{venue}-{day}", "connector_id": source_id, "dataset": att.STATUS_CAPTURE_DATASET,
            "metadata": {
                "dataset": att.STATUS_CAPTURE_DATASET, "trade_date": day,
                "available_time": "2026-10-21T09:00:00Z", "content_hash": f"sha256:{sha}",
                "collector": {"source_id": source_id, "bundle_sha256": (tag * 64)[:64], "bundle_status": "complete"},
                "normalized_row": {
                    "schema_version": "tw_market_status_capture.v1", "dataset": att.STATUS_CAPTURE_DATASET,
                    "trade_date": day, "date": day, "venue": venue, "exchange": venue,
                    "upstream_endpoint": upstream, "response_sha256": sha,
                    "status_known": known, "no_data": no_data, "row_count": row_count, "non_traded": non_traded,
                },
            },
        }

    _write_run_file(att.STATUS_CAPTURE_DATASET, "2026-10-12", "r-st1", [
        _status_row("2026-10-12", "TWSE", known=True, no_data=False, row_count=100, non_traded=["2317"], tag="1"),
        _status_row("2026-10-12", "TPEx", known=True, no_data=False, row_count=80, non_traded=["1788"], tag="2"),
    ])
    _write_run_file(att.STATUS_CAPTURE_DATASET, "2026-10-14", "r-st2", [
        _status_row("2026-10-14", "TWSE", known=True, no_data=False, row_count=100, non_traded=["2314"], tag="3"),
    ])
    _write_run_file(att.STATUS_CAPTURE_DATASET, "2026-10-15", "r-st3", [
        _status_row("2026-10-15", "TWSE", known=False, no_data=True, row_count=0, non_traded=[], tag="4"),
        _status_row("2026-10-15", "TPEx", known=False, no_data=True, row_count=0, non_traded=[], tag="5"),
    ])

    # 3. Suspensions: TWSE covers through 2026-10-19 (NOT 2026-10-20!), TPEx covers 2026; spanning intervals both venues.
    twse_ep1 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261018&response=json"
    twse_ep2 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261019&response=json"
    tpex_ep = "https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?date=2026&cate=1&response=json"

    def _srow(venue: str, ep: str, sym: str, start: str, end: str | None) -> dict:
        nrow = {"dataset": att.SUSPENSION_DATASET, "venue": venue, "api_endpoint": ep,
                "symbol": sym, "suspended_date": start, "trade_date": start, "date": start}
        if end is not None:
            nrow["resumed_date"] = end
        return {"source_id": f"s-{venue}-{sym}-{start}", "connector_id": "collector-tw-trading-suspension",
                "dataset": att.SUSPENSION_DATASET, "metadata": {"dataset": att.SUSPENSION_DATASET, "date": start, "normalized_row": nrow}}

    _write_run_file(att.SUSPENSION_DATASET, "2026-10-12", "run-s1", [
        _srow("TWSE", twse_ep1, "2317", "2026-10-12", "2026-10-16"),
        _srow("TPEx", tpex_ep, "1788", "2026-10-12", "2026-10-19"),
    ])
    _write_run_file(att.SUSPENSION_DATASET, "2026-10-12", "run-s2", [
        _srow("TWSE", twse_ep2, "2317", "2026-10-12", "2026-10-16"),
        _srow("TPEx", tpex_ep, "1788", "2026-10-12", "2026-10-19"),
    ])
    _write_run_file(att.SUSPENSION_DATASET, "2026-10-14", "run-s2", [
        _srow("TWSE", twse_ep2, "2454", "2026-10-14", None),
    ])

    report = backfill_store(tmp_path, apply=True)
    assert report["totals"]["verification_failures_count"] == 0
    return tmp_path, sessions


@pytest.mark.parametrize("symbols", [None, ["2317.TW", "2454.TW", "1788.TWO"]])
def test_keyed_aux_equivalence_all_ac5_shapes_and_single_date_stale_fallback(tmp_path, monkeypatch, symbols):
    """AC4 & AC5: keyed per-date summary read matches BOTH full keyed read and legacy run-files full read
    across spanning suspension intervals (both venues), out-of-range session, scheduled & unscheduled
    closures, known & unknown non_traded status captures, stale single-date summary fallback, and
    symbol projection — with zero keyed part opens and zero legacy run-file opens on the summary path."""
    from services.source_ingestion import candidate_pool_market_feed as feed
    from services.source_ingestion.daily_bars_reader import DailyBarsReader
    from services.source_ingestion.daily_bars_store import KeyedDatasetStore

    root, sessions = _build_dual_run_files_and_keyed_store(tmp_path)
    att._WINDOW_CACHE.clear()

    # Legacy run-files full baseline (same input before keyed migration).
    rf_expected = att.attest_daily_bars_window_full(root, sessions, symbols=symbols, aux_source="run_files")
    keyed_full = att.attest_daily_bars_window_full(root, sessions, symbols=symbols, aux_source="auto")

    # Summary read must open ZERO keyed part files, ZERO lineage/Parquet, and ZERO legacy run files.
    with monkeypatch.context() as mp:
        mp.setattr(KeyedDatasetStore, "_read_partition",
                   lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not read keyed part")))
        mp.setattr(feed, "_iter_normalized_rows",
                   lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not read normalized run files")))
        mp.setattr(DailyBarsReader, "read_lineage",
                   lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not read lineage")))
        mp.setattr(DailyBarsReader, "read_not_traded",
                   lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not read status parquet")))
        actual = att.attest_daily_bars_window(root, sessions, symbols=symbols)

    assert actual == keyed_full
    # Exact semantic parity against legacy run files: flags, gaps, reasons, and non_traded details!
    assert actual["includes_delisted"] == rf_expected["includes_delisted"] is True  # 10-13 holiday + 10-15 unscheduled closure
    assert actual["includes_suspended"] == rf_expected["includes_suspended"] is False
    assert actual["delisted"]["gaps"] == rf_expected["delisted"]["gaps"] == []
    assert actual["suspended"]["gaps"] == rf_expected["suspended"]["gaps"]
    assert actual["delisted"]["reasons"] == rf_expected["delisted"]["reasons"]
    assert actual["suspended"]["reasons"] == rf_expected["suspended"]["reasons"]
    assert actual["suspended"]["non_traded"] == rf_expected["suspended"]["non_traded"]
    # Verify exact gap reasons:
    reasons_by_session = {g["session"]: g["reason"] for g in actual["suspended"]["gaps"]}
    assert "pre-intake format" in reasons_by_session["2026-10-14"]
    assert reasons_by_session["2026-10-20"] == "no official tw_trading_suspension list fetched for TWSE covering 2026-10-20"
    # Verify spanning suspension intervals on both venues:
    nt_sessions = actual["suspended"]["non_traded"]["sessions"]
    assert "2317.TWSE" in nt_sessions["2026-10-12"]["TWSE"]["suspension_record"]
    assert "1788.TPEx" in nt_sessions["2026-10-16"]["TPEx"]["suspension_record"]
    assert "2454.TWSE" in nt_sessions["2026-10-19"]["TWSE"]["suspension_record"]

    # Stale summary on ONE keyed suspension partition falls back for ONLY that 1 date!
    stale_manifest = root / "keyed" / att.SUSPENSION_DATASET / "_manifest" / "date=2026-10-14.json"
    doc = json.loads(stale_manifest.read_text(encoding="utf-8"))
    doc["survivorship_summary"]["binding_digest"] = "0" * 64
    stale_manifest.write_text(json.dumps(doc), encoding="utf-8")

    recomputed: list[tuple[str, str]] = []
    orig_read_part = KeyedDatasetStore._read_partition

    def spy_read_part(self, manifest):
        recomputed.append((self.declaration.dataset, str(manifest.get("partition"))))
        return orig_read_part(self, manifest)

    att._WINDOW_CACHE.clear()
    with monkeypatch.context() as mp:
        mp.setattr(KeyedDatasetStore, "_read_partition", spy_read_part)
        after_stale = att.attest_daily_bars_window(root, sessions, symbols=symbols)
    assert recomputed == [(att.SUSPENSION_DATASET, "2026-10-14")]
    assert after_stale["includes_delisted"] == actual["includes_delisted"]
    assert after_stale["includes_suspended"] == actual["includes_suspended"]
    assert after_stale["suspended"]["gaps"] == actual["suspended"]["gaps"]
    assert after_stale["suspended"]["non_traded"] == actual["suspended"]["non_traded"]
    assert after_stale["evidence_digest"] != actual["evidence_digest"]


def test_backfill_keyed_aux_datasets_dry_run_apply_and_disagreements(tmp_path):
    """AC6: dry-run-by-default backfill reports counts, bytes, runtime, and every date where duplicate
    copies disagree without writing; --apply builds verified keyed partitions/summaries without deleting run files."""
    import subprocess
    import sys
    from scripts.backfill_keyed_aux_datasets import backfill_store

    def _w(dataset: str, day: str, name: str, rows: list[dict]) -> None:
        p = tmp_path / "normalized" / dataset / f"date={day}" / f"{name}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n", encoding="utf-8")

    ep1 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261110&response=json"
    ep2 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261112&response=json"
    # Same suspension key on 2026-11-10: resumed_date changes (real disagreement!)
    _w(att.SUSPENSION_DATASET, "2026-11-10", "run-1", [{
        "source_id": "s1", "connector_id": "c", "dataset": att.SUSPENSION_DATASET,
        "metadata": {"dataset": att.SUSPENSION_DATASET, "normalized_row": {
            "dataset": att.SUSPENSION_DATASET, "venue": "TWSE", "symbol": "2314",
            "trade_date": "2026-11-10", "date": "2026-11-10", "suspended_date": "2026-11-10",
            "resumed_date": None, "api_endpoint": ep1,
        }},
    }])
    _w(att.SUSPENSION_DATASET, "2026-11-10", "run-2", [{
        "source_id": "s2", "connector_id": "c", "dataset": att.SUSPENSION_DATASET,
        "metadata": {"dataset": att.SUSPENSION_DATASET, "normalized_row": {
            "dataset": att.SUSPENSION_DATASET, "venue": "TWSE", "symbol": "2314",
            "trade_date": "2026-11-10", "date": "2026-11-10", "suspended_date": "2026-11-10",
            "resumed_date": "2026-11-11", "api_endpoint": ep2,
        }},
    }])
    # Identical suspension event on 2026-11-05 across ep1 & ep2 -> NO disagreement!
    _w(att.SUSPENSION_DATASET, "2026-11-05", "run-1", [{
        "source_id": "s3", "connector_id": "c", "dataset": att.SUSPENSION_DATASET,
        "metadata": {"dataset": att.SUSPENSION_DATASET, "normalized_row": {
            "dataset": att.SUSPENSION_DATASET, "venue": "TWSE", "symbol": "2330",
            "trade_date": "2026-11-05", "date": "2026-11-05", "suspended_date": "2026-11-05",
            "resumed_date": "2026-11-06", "api_endpoint": ep1,
        }},
    }])
    _w(att.SUSPENSION_DATASET, "2026-11-05", "run-2", [{
        "source_id": "s4", "connector_id": "c", "dataset": att.SUSPENSION_DATASET,
        "metadata": {"dataset": att.SUSPENSION_DATASET, "normalized_row": {
            "dataset": att.SUSPENSION_DATASET, "venue": "TWSE", "symbol": "2330",
            "trade_date": "2026-11-05", "date": "2026-11-05", "suspended_date": "2026-11-05",
            "resumed_date": "2026-11-06", "api_endpoint": ep2,
        }},
    }])
    # Holiday disagreement on 2026-09-25
    h_ep = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101&response=json"
    _w(att.HOLIDAY_DATASET, "2026-09-25", "run-1", [{
        "source_id": "h1", "connector_id": "c", "dataset": att.HOLIDAY_DATASET,
        "metadata": {"normalized_row": {
            "dataset": att.HOLIDAY_DATASET, "venue": "TWSE", "date": "2026-09-25", "trade_date": "2026-09-25",
            "holiday_name": "中秋節", "is_closed": False, "closed": False, "api_endpoint": h_ep,
        }},
    }])
    _w(att.HOLIDAY_DATASET, "2026-09-25", "run-2", [{
        "source_id": "h2", "connector_id": "c", "dataset": att.HOLIDAY_DATASET,
        "metadata": {"normalized_row": {
            "dataset": att.HOLIDAY_DATASET, "venue": "TWSE", "date": "2026-09-25", "trade_date": "2026-09-25",
            "holiday_name": "中秋節", "is_closed": True, "closed": True, "api_endpoint": h_ep,
        }},
    }])

    # CLI default is dry-run: zero files written under keyed/.
    # Run exactly as the operator evidence command specifies (without PYTHONPATH).
    import os
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, "scripts/backfill_keyed_aux_datasets.py", str(tmp_path)],
        capture_output=True, text=True, timeout=30, env=clean_env,
    )
    assert proc.returncode == 0, proc.stderr
    dry = json.loads(proc.stdout)
    assert dry["mode"] == "dry_run"
    assert not (tmp_path / "keyed").exists()
    assert dry["datasets"][att.SUSPENSION_DATASET]["disagreement_dates"] == ["2026-11-10"]
    assert "resumed_date" in dry["datasets"][att.SUSPENSION_DATASET]["disagreements"][0]["keys"][0]["fields_differing"]
    assert dry["datasets"][att.HOLIDAY_DATASET]["disagreement_dates"] == ["2026-09-25"]
    assert dry["totals"]["run_files_scanned"] == 6 and dry["totals"]["keyed_total_bytes"] > 0

    # Apply builds keyed partitions + summaries and preserves all existing run files untouched.
    norm_before = sorted(p.relative_to(tmp_path).as_posix() for p in (tmp_path / "normalized").rglob("*") if p.is_file())
    applied = backfill_store(tmp_path, apply=True)
    assert applied["mode"] == "apply"
    assert applied["totals"]["verification_failures_count"] == 0
    assert applied["datasets"][att.SUSPENSION_DATASET]["verified_partitions"] == 3  # 11-05, 11-10, 11-12
    assert sorted(p.relative_to(tmp_path).as_posix() for p in (tmp_path / "normalized").rglob("*") if p.is_file()) == norm_before
    # Probe --compare-run-files also works cleanly on a dual store.
    dual_root, _ = _build_dual_run_files_and_keyed_store(tmp_path / "dual_probe")
    probe = subprocess.run(
        [
            sys.executable, "-m", "services.source_ingestion.survivorship_attestation",
            str(dual_root), "--cold-budget-seconds", "10", "--cold-disk-budget-mb", "100",
            "--compare-full", "--compare-run-files", "--no-warm", "--omit-attestation",
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    pdata = json.loads(probe.stdout)
    assert pdata["passed"] is True
    assert pdata["full_comparison"]["exact_match"] is True
    assert pdata["run_files_comparison"]["flags_gaps_match"] is True
    assert pdata["run_files_comparison"]["non_traded_match"] is True
