"""DAILY-BARS-COLLECTOR-VOLUME-VALUE-20261125: collector names map to volume and traded value; stored days complete."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")

from services.source_ingestion import controller_worker as cw
from services.source_ingestion.connectors import SourceRecord
from services.source_ingestion.daily_bars_completion import DailyBarsCompleter
from services.source_ingestion.daily_bars_store import DailyBarsStore, value_unit_problem

DAY = "2026-11-20"
OLD = "2026-11-19"


def collector(symbol: str, day: str, close: float, volume_shares=None, turnover_twd=None, market: str = "TW", **extra):
    """Shape of a collector price-history row: metadata carries volume_shares and turnover_twd, never volume/value."""
    meta = {"symbol": symbol, "trade_date": day, "dataset": "tw_price_daily", "market": market,
            "open": close, "high": close, "low": close, "close": close,
            "volume_shares": volume_shares, "turnover_twd": turnover_twd, **extra}
    return SourceRecord(source_id=f"s-{symbol}", connector_id="c", source_type="market", title="t",
                        content_ref=f"ref-{symbol}", metadata=meta)


def run_line(rec: SourceRecord) -> str:
    return json.dumps({"source_id": rec.source_id, "metadata": dict(rec.metadata)})


def write_run(root: Path, write_date: str, name: str, lines: list[str], gz: bool = False) -> None:
    folder = root / "normalized" / "tw_price_daily" / f"date={write_date}"
    folder.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    if gz:
        with gzip.open(folder / f"{name}.jsonl.gz", "wt", encoding="utf-8") as handle:
            handle.write(text)
    else:
        (folder / f"{name}.jsonl").write_text(text, encoding="utf-8")


def store_day_without_values(store: DailyBarsStore, day: str, symbols=("2330", "6488")):
    """What hosted holds today: prices stored, volume and traded value null (the mapping defect)."""
    recs = [collector(s, day, 2010.0) for s in symbols]
    store.write_records(recs, ingest_run_id="old", default_market="TW")


def values(store: DailyBarsStore, day: str) -> dict[str, tuple]:
    return {r["symbol"]: (r["volume"], r["traded_value"]) for r in store._read_day_rows(store.read_manifest(day)).values()}


def test_extract_rows_reads_the_collectors_own_names_for_twse_and_tpex(tmp_path):
    store = DailyBarsStore(tmp_path)
    recs = [
        collector("2330", DAY, 2010.0, 88179393, 177284650683),  # the official 2330 row of 2026-11-20
        collector("6488", DAY, 500.0, 1_000_000, 500_000_000, market="TPEx", exchange="TPEx"),
    ]
    rows, rejected, _ = store.extract_rows(recs, ingest_run_id="r", default_market="TW")
    got = {r["symbol"]: (r["volume"], r["traded_value"]) for r in rows}
    assert got == {"2330": (88179393.0, 177284650683.0), "6488": (1_000_000.0, 500_000_000.0)} and not rejected


def test_a_value_far_from_close_times_volume_is_refused_with_a_reason(tmp_path):
    store = DailyBarsStore(tmp_path)
    rows, rejected, _ = store.extract_rows(
        [collector("2330", DAY, 2010.0, 88179393, 177284650)], ingest_run_id="r", default_market="TW")  # thousands slip
    assert rows == [] and rejected == {"value_unit_mismatch": 1}
    assert value_unit_problem(10.0, 100.0, 1000.0) is None and value_unit_problem(10.0, 100.0, 1e6) == "value_unit_mismatch"


def test_zero_is_a_value_and_a_not_traded_row_stays_null(tmp_path):
    store = DailyBarsStore(tmp_path)
    zero = collector("1101", DAY, 40.0, 0, 0)
    idle = collector("1102", DAY, 0, None, None, trading_status="not_traded")
    for key in ("open", "high", "low", "close"):
        idle.metadata.pop(key)
    rows, rejected, _ = store.extract_rows([zero, idle], ingest_run_id="r", default_market="TW")
    got = {r["symbol"]: (r["volume"], r["traded_value"]) for r in rows}
    assert got == {"1101": (0.0, 0.0), "1102": (None, None)} and not rejected


def test_stored_days_are_completed_newest_first_with_a_new_generation_and_never_overwritten(tmp_path):
    store = DailyBarsStore(tmp_path)
    for day in (DAY, OLD):
        store_day_without_values(store, day)
    for day in (DAY, OLD):
        write_run(tmp_path, day, "run-a", [run_line(collector("2330", day, 2010.0, 88179393, 177284650683)),
                                           run_line(collector("6488", day, 2010.0, 1000, 2_010_000))])
    before = store.read_manifest(DAY)
    first = DailyBarsCompleter(store).run(max_days=1)
    assert first["completed_days"] == [DAY] and first["stopped"] == "days" and first["filled_rows"] == 2
    after = store.read_manifest(DAY)
    assert after["generation"] == before["generation"] + 1 and after["content_digest"] != before["content_digest"]
    assert values(store, DAY) == {"2330": (88179393.0, 177284650683.0), "6488": (1000.0, 2_010_000.0)}
    assert values(store, OLD) == {"2330": (None, None), "6488": (None, None)}  # resumable: older day waits
    second = DailyBarsCompleter(store).run(max_days=1)
    assert second["completed_days"] == [OLD]
    third = DailyBarsCompleter(store).run()
    assert third["completed_days"] == [] and third["filled_rows"] == 0 and third["pending_days"] == 0
    assert store.read_manifest(DAY)["generation"] == after["generation"]  # nothing rewritten


def test_an_existing_value_is_kept_and_a_disagreeing_source_is_refused_and_counted(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([collector("2330", DAY, 2010.0, 88179393, 177284650683),
                         collector("6488", DAY, 2010.0, None, None)], ingest_run_id="old", default_market="TW")
    write_run(tmp_path, DAY, "run-a", [run_line(collector("2330", DAY, 2010.0, 90000000, 180000000000)),
                                       run_line(collector("6488", DAY, 2010.0, 1000, 2_010_000))])
    report = DailyBarsCompleter(store).run()
    assert report["conflicts"] == 1 and report["filled_rows"] == 1
    assert values(store, DAY) == {"2330": (88179393.0, 177284650683.0), "6488": (1000.0, 2_010_000.0)}


def test_a_day_without_retained_source_rows_is_listed_not_guessed(tmp_path):
    store = DailyBarsStore(tmp_path)
    store_day_without_values(store, OLD)
    write_run(tmp_path, DAY, "run-a", [run_line(collector("2330", DAY, 2010.0, 1000, 2_010_000))], gz=True)
    report = DailyBarsCompleter(store).run()
    assert report["unretained_days"] == [OLD] and report["unretained_count"] == 1
    assert values(store, OLD) == {"2330": (None, None), "6488": (None, None)}


def test_the_call_stops_on_seconds_and_memory_and_the_state_resumes(tmp_path):
    store = DailyBarsStore(tmp_path)
    store_day_without_values(store, DAY)
    write_run(tmp_path, DAY, "run-a", [run_line(collector("2330", DAY, 2010.0, 1000, 2_010_000))])
    ticks = iter(range(0, 1000, 100))
    slow = DailyBarsCompleter(store, clock=lambda: next(ticks)).run(max_seconds=50)
    assert slow["stopped"] == "seconds" and slow["completed_days"] == []
    heavy = DailyBarsCompleter(store, rss=lambda: 5000.0).run(max_rss_mb=100)
    assert heavy["stopped"] == "memory_ceiling" and heavy["completed_days"] == [] and heavy["failed"] is True
    assert DailyBarsCompleter(store).run()["completed_days"] == [DAY]


def test_a_process_already_above_768_mb_still_completes_and_growth_is_what_is_bounded(tmp_path):
    store = DailyBarsStore(tmp_path)
    store_day_without_values(store, DAY)
    write_run(tmp_path, DAY, "run-a", [run_line(collector("2330", DAY, 2010.0, 1000, 2_010_000))])
    report = DailyBarsCompleter(store, rss=lambda: 2800.0).run()  # hosted-like: far above the old flat 768 MB cap
    assert report["completed_days"] == [DAY] and report["failed"] is False and report["baseline_rss_mb"] == 2800.0
    # growth beyond the declared increment stops the call
    readings = iter([2800.0] + [4000.0] * 50)
    grown = DailyBarsCompleter(store, rss=lambda: next(readings)).run(max_growth_mb=768)
    assert grown["stopped"] in (None, "memory_growth")
    # a first check already above the absolute ceiling is a visible failure in the health field the probe reads
    store2 = DailyBarsStore(tmp_path / "b")
    store_day_without_values(store2, DAY)
    write_run(tmp_path / "b", DAY, "run-a", [run_line(collector("2330", DAY, 2010.0, 1000, 2_010_000))])
    DailyBarsCompleter(store2, rss=lambda: 5200.0).run()
    volume = store2.health()["volume"]
    assert volume["completion_failed"] is True and volume["last_run"]["stopped"] == "memory_ceiling"


def test_health_reports_days_over_five_percent_and_the_writer_completes_in_the_background(tmp_path, monkeypatch):
    import time

    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    store = DailyBarsStore(tmp_path)
    store_day_without_values(store, OLD)
    write_run(tmp_path, OLD, "run-a", [run_line(collector("2330", OLD, 2010.0, 1000, 2_010_000)),
                                       run_line(collector("6488", OLD, 2010.0, 1000, 2_010_000))])
    assert store.volume_health()["unexamined_days"] == 1
    DailyBarsCompleter(store).run(max_days=0)  # examine nothing yet: state exists only after a day is looked at
    writer = MarketDataStorageWriter.__new__(MarketDataStorageWriter)
    import threading
    writer.root, writer.daily_bars_store = tmp_path, store
    writer._completion_guard, writer._completion_running, writer._completion_last = threading.Lock(), False, -1e9
    writer.last_daily_bars_completion = None
    monkeypatch.setenv("SOURCE_INGEST_DAILY_BARS_COMPLETION", "on")
    writer._start_daily_bars_completion()
    writer._start_daily_bars_completion()  # throttled and single flight: the second call starts nothing
    for _ in range(100):
        if writer.last_daily_bars_completion is not None:
            break
        time.sleep(0.05)
    assert writer.last_daily_bars_completion["completed_days"] == [OLD]
    assert values(store, OLD) == {"2330": (1000.0, 2_010_000.0), "6488": (1000.0, 2_010_000.0)}
    health = store.health()["volume"]
    assert health["days_over_threshold"] == 0 and health["examined_days"] == 1


def test_health_lists_a_stored_day_that_is_still_over_five_percent(tmp_path):
    store = DailyBarsStore(tmp_path)
    store_day_without_values(store, OLD)  # no run files: unretained, values stay null
    DailyBarsCompleter(store).run()
    health = store.volume_health()
    assert health["days_over_threshold"] == 1 and health["unretained_days"] == 1
    assert health["days"][0]["trade_date"] == OLD and health["days"][0]["status"] == "unretained"


def test_the_writer_thread_keeps_calling_until_the_budget_stops_are_over_and_ends_on_memory(tmp_path, monkeypatch):
    import threading

    from services.source_ingestion import daily_bars_completion as mod
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    reports = iter([
        {"completed_days": ["a"], "unchanged_days": [], "indexed_partitions": 0, "stopped": "days"},
        {"completed_days": ["b"], "unchanged_days": [], "indexed_partitions": 0, "stopped": "days"},
        {"completed_days": [], "unchanged_days": [], "indexed_partitions": 0, "stopped": "memory_ceiling"},
        {"completed_days": ["never"], "unchanged_days": [], "indexed_partitions": 0, "stopped": None},
    ])
    calls = []

    class Fake:
        def __init__(self, *a, **k): ...
        def run(self):
            calls.append(1)
            return next(reports)

    monkeypatch.setattr(mod, "DailyBarsCompleter", Fake)
    writer = MarketDataStorageWriter.__new__(MarketDataStorageWriter)
    writer.root, writer.daily_bars_store = tmp_path, DailyBarsStore(tmp_path)
    writer._completion_guard, writer._completion_running = threading.Lock(), True
    writer.COMPLETION_CALL_PAUSE_SECONDS = 0.0
    writer._run_daily_bars_completion()
    assert len(calls) == 3 and writer.last_daily_bars_completion["stopped"] == "memory_ceiling"
    assert writer._completion_running is False


# -- DAILY-BARS-COMPLETION-RESUMABLE-INDEX-20261126 --------------------------------------------------------------------

class StepClock:
    """Each reading advances by ``step`` seconds: a call with max_seconds S has time for about S / step budget checks."""

    def __init__(self, step: float) -> None:
        self.now, self.step = 0.0, step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def hosted_shape(root: Path, store: DailyBarsStore, files: int = 6) -> None:
    """One write-date partition with many run files, each a full copy of the day (hosted: 201 files, 346 MB)."""
    store_day_without_values(store, DAY)
    for n in range(files):
        write_run(root, DAY, f"run-{n:03d}", [run_line(collector("2330", DAY, 2010.0, 88179393, 177284650683)),
                                             run_line(collector("6488", DAY, 2010.0, 1000, 2_010_000))])


def test_a_partition_and_a_day_larger_than_one_call_resume_file_by_file_and_never_end_without_progress(tmp_path):
    store = DailyBarsStore(tmp_path)
    hosted_shape(tmp_path, store, files=6)
    before = store.read_manifest(DAY)
    reports = []
    for _ in range(20):
        # A clock that has run out of time at every check: the call may only do its one guaranteed unit of work.
        report = DailyBarsCompleter(store, clock=StepClock(1000.0)).run(max_seconds=20)
        reports.append(report)
        if report["stopped"] is None:
            break
    first, second = reports[0], reports[1]
    # call 1 indexed exactly one file of the partition and recorded it; call 2 continued with the next file
    assert first["stopped"] == "seconds" and first["indexed_files"] == 1 and first["progress"] == 1
    state = DailyBarsCompleter(store).load_state()
    assert all(r["progress"] >= 1 for r in reports)  # no call ended with zero progress
    assert second["indexed_files"] == 1
    index_calls = [r for r in reports if r["indexed_files"]]
    stage_calls = [r for r in reports if r["staged_files"]]
    assert len(index_calls) == 6 and len(stage_calls) == 6  # one file per call: 6 to index, then 6 to stage
    assert sum(r["indexed_partitions"] for r in reports) == 1
    assert reports[-1]["completed_days"] == [DAY] and reports[-1]["stopped"] is None
    assert state["indexed"] == {f"date={DAY}": {"dates": 1, "files": 6}} and state["indexing"] == {}
    # day completion keeps its guarantees: values filled once, one new generation, stage removed
    assert values(store, DAY) == {"2330": (88179393.0, 177284650683.0), "6488": (1000.0, 2_010_000.0)}
    assert store.read_manifest(DAY)["generation"] == before["generation"] + 1
    assert not list((tmp_path / "daily_bars_completion_stage").glob("*.json"))


def test_the_index_state_records_the_files_read_inside_a_partition(tmp_path):
    store = DailyBarsStore(tmp_path)
    hosted_shape(tmp_path, store, files=4)
    DailyBarsCompleter(store, clock=StepClock(1000.0)).run(max_seconds=20)
    DailyBarsCompleter(store, clock=StepClock(1000.0)).run(max_seconds=20)
    state = DailyBarsCompleter(store).load_state()
    assert state["indexing"][f"date={DAY}"]["files"] == ["run-000.jsonl", "run-001.jsonl"]
    assert state["files_by_date"][DAY] == [f"normalized/tw_price_daily/date={DAY}/run-00{n}.jsonl" for n in (0, 1)]
    assert f"date={DAY}" not in state["indexed"] and DAY not in state["days"]  # not eligible until fully indexed


def test_a_staged_day_matches_one_pass_over_all_files_including_cross_file_conflicts(tmp_path):
    """Copies of one key that disagree on price in two different files (two calls) are refused as in one pass."""
    store = DailyBarsStore(tmp_path)
    store_day_without_values(store, DAY, symbols=("2330", "6488", "1101"))
    write_run(tmp_path, DAY, "run-a", [run_line(collector("2330", DAY, 2010.0, 1000, 2_010_000)),
                                       run_line(collector("6488", DAY, 2010.0, 1000, 2_010_000)),
                                       run_line(collector("1101", DAY, 2010.0, 1000, 2_010_000))])
    write_run(tmp_path, DAY, "run-b", [run_line(collector("2330", DAY, 2011.0, 1000, 2_011_000)),  # price disagrees
                                       run_line(collector("6488", DAY, 2010.0, 2000, 4_020_000)),  # larger copy wins
                                       run_line(collector("1101", DAY, 2010.0, 500, 1_005_000))])
    reports = [DailyBarsCompleter(store, clock=StepClock(1000.0)).run(max_seconds=20) for _ in range(5)]
    done = [r for r in reports if r["completed_days"]]
    assert len(done) == 1 and done[0]["rejected"] == {"conflicting_duplicate": 1} and done[0]["conflicts"] == 1
    assert values(store, DAY) == {"2330": (None, None), "6488": (2000.0, 4_020_000.0), "1101": (1000.0, 2_010_000.0)}
    # same result as the one-pass rule of extract_rows over both files
    lines = [json.loads(x) for f in ("run-a", "run-b")
             for x in (tmp_path / "normalized" / "tw_price_daily" / f"date={DAY}" / f"{f}.jsonl").read_text().split("\n") if x]
    recs = [SourceRecord(source_id=x["source_id"], connector_id="c", source_type="market", title="t", content_ref="r",
                         metadata=x["metadata"]) for x in lines]
    rows, rejected, _ = store.extract_rows(recs, ingest_run_id="r", default_market="TW")
    assert rejected == {"conflicting_duplicate": 1}
    assert {r["symbol"]: (r["volume"], r["traded_value"]) for r in rows} == {
        "6488": (2000.0, 4_020_000.0), "1101": (1000.0, 2_010_000.0)}


def test_a_conflict_inside_one_file_is_refused_even_when_another_file_agrees(tmp_path):
    store = DailyBarsStore(tmp_path)
    store_day_without_values(store, DAY, symbols=("2330",))
    write_run(tmp_path, DAY, "run-a", [run_line(collector("2330", DAY, 2010.0, 1000, 2_010_000)),
                                       run_line(collector("2330", DAY, 2012.0, 1000, 2_012_000))])
    write_run(tmp_path, DAY, "run-b", [run_line(collector("2330", DAY, 2010.0, 1000, 2_010_000))])
    report = DailyBarsCompleter(store).run()
    assert report["rejected"] == {"conflicting_duplicate": 1} and report["filled_rows"] == 0
    assert values(store, DAY) == {"2330": (None, None)}


def test_the_writer_thread_continues_while_calls_progress_file_by_file(tmp_path, monkeypatch):
    import threading

    from services.source_ingestion import daily_bars_completion as mod
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    store = DailyBarsStore(tmp_path)
    hosted_shape(tmp_path, store, files=5)

    class Slow(mod.DailyBarsCompleter):
        def __init__(self, store, root):
            super().__init__(store, root, clock=StepClock(1000.0))

    monkeypatch.setattr(mod, "DailyBarsCompleter", Slow)
    writer = MarketDataStorageWriter.__new__(MarketDataStorageWriter)
    writer.root, writer.daily_bars_store = tmp_path, store
    writer._completion_guard, writer._completion_running = threading.Lock(), True
    writer.COMPLETION_CALL_PAUSE_SECONDS = 0.0
    writer._run_daily_bars_completion()
    # every call stopped on seconds after one file and the loop went on until the day was completed
    assert writer.last_daily_bars_completion["completed_days"] == [DAY]
    assert values(store, DAY) == {"2330": (88179393.0, 177284650683.0), "6488": (1000.0, 2_010_000.0)}
    assert writer._completion_running is False


def test_a_v1_state_without_indexing_loads_and_keeps_its_indexed_partitions(tmp_path):
    store = DailyBarsStore(tmp_path)
    hosted_shape(tmp_path, store, files=2)
    (tmp_path / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1", "indexed": {f"date={DAY}": {"dates": 1}},
        "files_by_date": {DAY: [f"normalized/tw_price_daily/date={DAY}/run-000.jsonl"]}, "days": {}}))
    report = DailyBarsCompleter(store).run()
    assert report["indexed_files"] == 0 and report["completed_days"] == [DAY] and report["staged_files"] == 1


def test_a_day_whose_files_were_all_staged_is_not_read_again_for_rows_the_source_cannot_fill(tmp_path):
    store = DailyBarsStore(tmp_path)
    store_day_without_values(store, DAY)
    write_run(tmp_path, DAY, "run-a", [run_line(collector("2330", DAY, 2010.0, 88179393, 177284650)),  # unit slip
                                       run_line(collector("6488", DAY, 2010.0, 1000, 2_010_000))])
    first = DailyBarsCompleter(store).run()
    assert first["completed_days"] == [DAY] and first["rejected"] == {"value_unit_mismatch": 1}
    state = DailyBarsCompleter(store).load_state()
    assert state["days"][DAY]["status"] == "source_has_no_values" and state["days"][DAY]["filled_rows"] == 1
    second = DailyBarsCompleter(store).run()
    assert second["staged_files"] == 0 and second["completed_days"] == second["unchanged_days"] == []
    assert values(store, DAY) == {"2330": (None, None), "6488": (1000.0, 2_010_000.0)}


# -- SOURCE-DAILY-BARS-LINEAGE-TWSE-CAPTURE-GAP-20261129: venue capture repair --------------------------------------
VENUES = {"TWSE": ("collector-tw-twse-price-history", "MI_INDEX"), "TPEx": ("collector-tw-tpex-price-history", "dailyQuotes")}


def venue_rec(symbol: str, day: str, close: float, venue: str, volume: float = 1000.0) -> SourceRecord:
    collector_id, endpoint = VENUES[venue]
    return collector(symbol, day, close, volume, close * volume, exchange=venue.upper(), upstream_endpoint=endpoint,
                     collector={"source_id": collector_id, "bundle_sha256": "ab" * 32})


def lineage_venues(store: DailyBarsStore, day: str) -> set[str]:
    return store.lineage_venues(day)


def all_rows(store: DailyBarsStore, day: str) -> dict[str, tuple]:
    return {r["symbol"]: (r["close"], r["volume"], r["traded_value"], r["lineage_ref"])
            for r in store._read_day_rows(store.read_manifest(day)).values()}


def twse_gap_root(tmp_path: Path, day: str = DAY):
    """Hosted shape: the day was created by the TPEx writer only; the TWSE page sits in the run files."""
    store = DailyBarsStore(tmp_path)
    store.write_records([venue_rec("6488", day, 500.0, "TPEx")], ingest_run_id="ingest-tpex", default_market="TW")
    write_run(tmp_path, day, "ingest-twse", [run_line(venue_rec("2330", day, 2010.0, "TWSE")),
                                              run_line(venue_rec("1101", day, 40.0, "TWSE"))])
    write_run(tmp_path, day, "ingest-tpex", [run_line(venue_rec("6488", day, 500.0, "TPEx"))])
    return store


def test_capture_repair_is_off_unless_asked(tmp_path, monkeypatch):
    monkeypatch.delenv("SOURCE_INGEST_DAILY_BARS_CAPTURE_REPAIR", raising=False)
    store = twse_gap_root(tmp_path)
    DailyBarsCompleter(store).run()
    assert lineage_venues(store, DAY) == {"TPEx"} and set(all_rows(store, DAY)) == {"6488"}


def test_a_session_whose_run_files_hold_a_venue_capture_the_lineage_lacks_is_repaired(tmp_path):
    store = twse_gap_root(tmp_path)
    before = all_rows(store, DAY)
    generation = store.read_manifest(DAY)["generation"]
    assert lineage_venues(store, DAY) == {"TPEx"}
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert report["capture_repaired_days"] == [DAY] and report["capture_rows_added"] == 2
    assert lineage_venues(store, DAY) == {"TWSE", "TPEx"}
    after = all_rows(store, DAY)
    assert after["6488"] == before["6488"]  # no stored value or reference changed
    assert after["2330"][:3] == (2010.0, 1000.0, 2_010_000.0) and after["2330"][3] == f"capture-repair-{DAY}"
    assert store.read_manifest(DAY)["generation"] == generation + 1 and store.verify_day(DAY)["verified"]
    runs = store.read_manifest(DAY) and __import__("json").loads((store.lineage_dir / f"date={DAY}.json").read_text())["runs"]
    caps = runs[f"capture-repair-{DAY}"]["captures"]
    assert len(caps) == 1  # compact form: one entry per capture fact, exact membership kept
    assert (caps[0]["venue"], caps[0]["collector_source_id"], caps[0]["upstream_endpoint"]) == (
        "TWSE", "collector-tw-twse-price-history", "MI_INDEX")
    from services.source_ingestion.daily_bars_store import capture_row_matcher
    match = capture_row_matcher(caps[0])
    assert match is not None  # the capture names its rows: exact membership, not "any nonempty prefix"
    fixture_ids = ("s-1101", "s-2330", "s-6488", "s-9999")
    assert {sid for sid in fixture_ids if match(sid)} == {"s-1101", "s-2330"}


def test_a_session_that_already_holds_every_run_key_of_both_captures_is_untouched(tmp_path):
    store = DailyBarsStore(tmp_path)
    twse = [venue_rec("2330", DAY, 2010.0, "TWSE"), _not_traded("1102", DAY, "TWSE")]  # price and status_only files
    store.write_records(twse, ingest_run_id="ingest-twse", default_market="TW")
    store.write_records([venue_rec("6488", DAY, 500.0, "TPEx")], ingest_run_id="ingest-tpex", default_market="TW")
    write_run(tmp_path, DAY, "ingest-twse", [run_line(r) for r in twse])
    write_run(tmp_path, DAY, "ingest-tpex", [run_line(venue_rec("6488", DAY, 500.0, "TPEx"))])
    manifest, lineage = store.read_manifest(DAY), (store.lineage_dir / f"date={DAY}.json").read_bytes()
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert report["capture_repaired_days"] == [] and report["capture_complete_days"] == 1
    assert report["capture_partial_days"] == {} and report["capture_pending_days"] == 0
    assert store.read_manifest(DAY) == manifest and (store.lineage_dir / f"date={DAY}.json").read_bytes() == lineage
    day = DailyBarsCompleter(store).load_state()["captures"][DAY]
    assert day["status"] == "complete" and day["stored_keys_before"] == day["stored_keys_after"] == 3
    assert day["per_venue"]["TWSE"] == {"recorded_before": True, "run_keys": 2, "already_stored": 2, "added": 0,
                                        "differs_from_stored": 0}


@pytest.mark.parametrize("partial_venue", ["TWSE", "TPEx"])
def test_a_recorded_venue_whose_capture_is_partial_gets_its_missing_keys(tmp_path, partial_venue):
    """Review R2 B1: both venues recorded, stored 2330 and 6488, the run file of one venue also holds another key."""
    store = DailyBarsStore(tmp_path)
    store.write_records([venue_rec("2330", DAY, 2010.0, "TWSE")], ingest_run_id="ingest-twse", default_market="TW")
    store.write_records([venue_rec("6488", DAY, 500.0, "TPEx")], ingest_run_id="ingest-tpex", default_market="TW")
    extra = venue_rec("1101", DAY, 40.0, "TWSE") if partial_venue == "TWSE" else venue_rec("6499", DAY, 60.0, "TPEx")
    write_run(tmp_path, DAY, "ingest-twse", [run_line(venue_rec("2330", DAY, 2010.0, "TWSE"))] +
              ([run_line(extra)] if partial_venue == "TWSE" else []))
    write_run(tmp_path, DAY, "ingest-tpex", [run_line(venue_rec("6488", DAY, 500.0, "TPEx"))] +
              ([run_line(extra)] if partial_venue == "TPEx" else []))
    before = all_rows(store, DAY)
    assert lineage_venues(store, DAY) == {"TWSE", "TPEx"}
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert report["capture_repaired_days"] == [DAY] and report["capture_rows_added"] == 1
    assert report["capture_complete_days"] == 0 and report["capture_pending_days"] == 0
    after = all_rows(store, DAY)
    assert {k: after[k] for k in before} == before and set(after) == set(before) | {extra.metadata["symbol"]}
    assert after[extra.metadata["symbol"]][3] == f"capture-repair-{DAY}" and store.verify_day(DAY)["verified"]
    day = DailyBarsCompleter(store).load_state()["captures"][DAY]
    assert day["per_venue"][partial_venue] == {"recorded_before": True, "run_keys": 2, "already_stored": 1,
                                               "added": 1, "differs_from_stored": 0}
    assert day["reasons"] == [] and day["stored_keys_before"] == 2 and day["stored_keys_after"] == 3
    again = DailyBarsCompleter(store).run(capture_repair=True)  # idempotent
    assert again["capture_repaired_days"] == [] and all_rows(store, DAY) == after
    (tmp_path / "daily_bars_completion_state.json").unlink()  # lost state: compares again, writes nothing
    fresh = DailyBarsCompleter(store).run(capture_repair=True)
    assert fresh["capture_repaired_days"] == [] and fresh["capture_complete_days"] == 1


def test_conflicting_run_copies_are_refused_and_the_day_is_reported_partial_with_the_reason(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([venue_rec("6488", DAY, 500.0, "TPEx")], ingest_run_id="ingest-tpex", default_market="TW")
    write_run(tmp_path, DAY, "ingest-twse-a", [run_line(venue_rec("2330", DAY, 2010.0, "TWSE")),
                                                run_line(venue_rec("1101", DAY, 40.0, "TWSE"))])
    write_run(tmp_path, DAY, "ingest-twse-b", [run_line(venue_rec("1101", DAY, 41.0, "TWSE"))])  # disagrees on close
    write_run(tmp_path, DAY, "ingest-tpex", [run_line(venue_rec("6488", DAY, 500.0, "TPEx"))])
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert set(all_rows(store, DAY)) == {"6488", "2330"} and report["capture_repaired_days"] == [DAY]
    assert report["capture_partial_days"] == {DAY: ["1 keys refused as conflicting duplicates in the run files"]}
    assert report["capture_partial_total"] == 1


def test_a_stored_key_whose_run_copy_differs_is_kept_and_noted(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([venue_rec("2330", DAY, 2010.0, "TWSE"), venue_rec("6488", DAY, 500.0, "TPEx")],
                        ingest_run_id="ingest-a", default_market="TW")
    write_run(tmp_path, DAY, "ingest-twse", [run_line(venue_rec("2330", DAY, 2020.0, "TWSE"))])
    write_run(tmp_path, DAY, "ingest-tpex", [run_line(venue_rec("6488", DAY, 500.0, "TPEx"))])
    manifest = store.read_manifest(DAY)
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert store.read_manifest(DAY) == manifest and report["capture_complete_days"] == 1
    day = DailyBarsCompleter(store).load_state()["captures"][DAY]
    assert day["notes"] == ["TWSE: 1 stored keys differ from the run copy (kept)"] and day["reasons"] == []


def test_the_hosted_switch_is_a_flag_file_next_to_the_state_and_env_off_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("SOURCE_INGEST_DAILY_BARS_CAPTURE_REPAIR", raising=False)
    store = twse_gap_root(tmp_path)
    flag = tmp_path / "daily_bars_capture_repair.on"
    flag.touch()
    monkeypatch.setenv("SOURCE_INGEST_DAILY_BARS_CAPTURE_REPAIR", "off")
    assert DailyBarsCompleter(store).run()["capture_pending_days"] is None
    assert lineage_venues(store, DAY) == {"TPEx"}
    monkeypatch.delenv("SOURCE_INGEST_DAILY_BARS_CAPTURE_REPAIR")
    assert DailyBarsCompleter(store).run()["capture_repaired_days"] == [DAY]
    flag.unlink()  # switch off: the pass no longer runs
    assert DailyBarsCompleter(store).run()["capture_pending_days"] is None


def test_an_older_capture_scheme_state_is_compared_again(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([venue_rec("2330", DAY, 2010.0, "TWSE")], ingest_run_id="ingest-twse", default_market="TW")
    store.write_records([venue_rec("6488", DAY, 500.0, "TPEx")], ingest_run_id="ingest-tpex", default_market="TW")
    write_run(tmp_path, DAY, "ingest-twse", [run_line(venue_rec("2330", DAY, 2010.0, "TWSE")),
                                              run_line(venue_rec("1101", DAY, 40.0, "TWSE"))])
    (tmp_path / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1", "indexed": {}, "files_by_date": {}, "days": {},
        "captures": {DAY: {"status": "complete"}}}))  # written by the R1 pass that never compared a recorded venue
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert report["capture_repaired_days"] == [DAY] and "1101" in all_rows(store, DAY)


def test_a_rerun_of_the_repair_writes_nothing(tmp_path):
    store = twse_gap_root(tmp_path)
    DailyBarsCompleter(store).run(capture_repair=True)
    manifest, lineage = store.read_manifest(DAY), (store.lineage_dir / f"date={DAY}.json").read_bytes()
    state = (tmp_path / "daily_bars_completion_state.json").read_bytes()
    again = DailyBarsCompleter(store).run(capture_repair=True)
    assert again["capture_repaired_days"] == [] and again["capture_rows_added"] == 0 and again["capture_pending_days"] == 0
    assert store.read_manifest(DAY) == manifest and (store.lineage_dir / f"date={DAY}.json").read_bytes() == lineage
    # a fresh state (state file lost) still finds the lineage complete and writes nothing
    (tmp_path / "daily_bars_completion_state.json").unlink()
    DailyBarsCompleter(store).run(capture_repair=True)
    assert store.read_manifest(DAY) == manifest and state


def test_a_stored_value_is_never_replaced_by_the_run_file_copy(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([venue_rec("6488", DAY, 500.0, "TPEx"), venue_rec("2330", DAY, 2010.0, "TPEx", volume=7.0)],
                        ingest_run_id="ingest-tpex", default_market="TW")
    write_run(tmp_path, DAY, "ingest-twse", [run_line(venue_rec("2330", DAY, 2010.0, "TWSE", volume=999.0)),
                                              run_line(venue_rec("1101", DAY, 40.0, "TWSE"))])
    report = DailyBarsCompleter(store).run(capture_repair=True)
    rows = all_rows(store, DAY)
    assert rows["2330"][1] == 7.0 and "1101" in rows and report["capture_rows_added"] == 1
    assert lineage_venues(store, DAY) == {"TWSE", "TPEx"}


def test_a_venue_whose_bars_are_all_stored_is_not_recorded_without_bars_to_add(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([venue_rec("2330", DAY, 2010.0, "TPEx")], ingest_run_id="ingest-tpex", default_market="TW")
    write_run(tmp_path, DAY, "ingest-twse", [run_line(venue_rec("2330", DAY, 2010.0, "TWSE"))])
    manifest = store.read_manifest(DAY)
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert report["capture_repaired_days"] == [] and lineage_venues(store, DAY) == {"TPEx"}
    assert store.read_manifest(DAY) == manifest


def test_a_trade_date_the_store_never_held_is_created_from_its_run_files(tmp_path):
    store = DailyBarsStore(tmp_path)
    write_run(tmp_path, OLD, "ingest-twse", [run_line(venue_rec("2330", OLD, 2010.0, "TWSE"))])
    write_run(tmp_path, OLD, "ingest-tpex", [run_line(venue_rec("6488", OLD, 500.0, "TPEx"))])
    assert store.read_manifest(OLD) is None
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert report["capture_repaired_days"] == [OLD] and report["capture_rows_added"] == 2
    assert lineage_venues(store, OLD) == {"TWSE", "TPEx"} and set(all_rows(store, OLD)) == {"2330", "6488"}
    assert store.read_manifest(OLD)["generation"] == 1 and store.verify_day(OLD)["verified"]


def test_the_repair_resumes_per_run_file_across_bounded_calls(tmp_path):
    store = twse_gap_root(tmp_path)
    write_run(tmp_path, DAY, "ingest-twse-b", [run_line(venue_rec("2603", DAY, 30.0, "TWSE"))])
    steps = iter(range(1000))
    tick = lambda: next(steps) * 1.0  # noqa: E731 - one second per clock read
    stopped = []
    for _ in range(40):
        report = DailyBarsCompleter(store, clock=tick).run(max_seconds=3, capture_repair=True)
        stopped.append(report["stopped"])
        if lineage_venues(store, DAY) == {"TWSE", "TPEx"}:
            break
    assert lineage_venues(store, DAY) == {"TWSE", "TPEx"} and "seconds" in stopped
    assert set(all_rows(store, DAY)) == {"6488", "2330", "1101", "2603"}


class _Killed(BaseException):
    pass


def _kill_at(step: str):
    def fault(name: str) -> None:
        if name == step:
            raise _Killed(name)
    return fault


@pytest.mark.parametrize("step", ["after_lineage", "before_manifest_rename"])
def test_an_interrupted_repair_of_a_stored_day_is_retried_not_taken_as_complete(tmp_path, step):
    twse_gap_root(tmp_path)
    killed = DailyBarsStore(tmp_path, fault=_kill_at(step))
    with pytest.raises(_Killed):
        DailyBarsCompleter(killed).run(capture_repair=True)
    store = DailyBarsStore(tmp_path)
    raw = __import__("json").loads((store.lineage_dir / f"date={DAY}.json").read_text())["runs"]
    assert f"capture-repair-{DAY}" in raw  # the lineage was written ahead of the manifest
    assert store.read_manifest(DAY)["generation"] == 1 and set(all_rows(store, DAY)) == {"6488"}
    assert lineage_venues(store, DAY) == {"TPEx"}  # a capture the committed generation does not back is not counted
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert report["capture_repaired_days"] == [DAY] and report["capture_complete_days"] == 0
    assert report["capture_pending_days"] == 0 and report["capture_rows_added"] == 2
    assert set(all_rows(store, DAY)) == {"6488", "2330", "1101"} and lineage_venues(store, DAY) == {"TWSE", "TPEx"}
    assert store.read_manifest(DAY)["generation"] == 2 and store.verify_day(DAY)["verified"]


@pytest.mark.parametrize("step", ["after_lineage", "before_manifest_rename"])
def test_an_interrupted_creation_of_a_never_stored_day_is_retried(tmp_path, step):
    write_run(tmp_path, OLD, "ingest-twse", [run_line(venue_rec("2330", OLD, 2010.0, "TWSE"))])
    write_run(tmp_path, OLD, "ingest-tpex", [run_line(venue_rec("6488", OLD, 500.0, "TPEx"))])
    with pytest.raises(_Killed):
        DailyBarsCompleter(DailyBarsStore(tmp_path, fault=_kill_at(step))).run(capture_repair=True)
    store = DailyBarsStore(tmp_path)
    assert store.read_manifest(OLD) is None and (store.lineage_dir / f"date={OLD}.json").is_file()
    assert lineage_venues(store, OLD) == set()
    report = DailyBarsCompleter(store).run(capture_repair=True)
    assert report["capture_repaired_days"] == [OLD] and report["capture_pending_days"] == 0
    assert set(all_rows(store, OLD)) == {"2330", "6488"} and lineage_venues(store, OLD) == {"TWSE", "TPEx"}
    assert store.read_manifest(OLD)["generation"] == 1 and store.verify_day(OLD)["verified"]


def _not_traded(symbol: str, day: str, venue: str) -> SourceRecord:
    rec = venue_rec(symbol, day, 0.0, venue, volume=0.0)
    rec.metadata["trading_status"] = "not_traded"
    for key in ("open", "high", "low", "close", "volume_shares", "turnover_twd"):
        rec.metadata.pop(key, None)
    return rec


def test_a_repaired_day_reads_the_same_captures_and_not_traded_sets_as_an_ordinary_write(tmp_path):
    """Both venues: the survivorship attestation joins not traded rows to their venue by ``row_source_id``."""
    from services.source_ingestion import candidate_pool_market_feed as feed

    twse = [venue_rec("2330", DAY, 2010.0, "TWSE"), _not_traded("1102", DAY, "TWSE")]
    tpex = [venue_rec("6488", DAY, 500.0, "TPEx"), _not_traded("6499", DAY, "TPEx")]
    written = DailyBarsStore(tmp_path / "written")
    written.write_records(twse, ingest_run_id="ingest-twse", default_market="TW")
    written.write_records(tpex, ingest_run_id="ingest-tpex", default_market="TW")
    # repaired: TPEx not stored at all yet, TWSE stored without its capture the hosted way (a TPEx only day)
    repaired_root = tmp_path / "repaired"
    write_run(repaired_root, DAY, "ingest-twse", [run_line(r) for r in twse])
    write_run(repaired_root, DAY, "ingest-tpex", [run_line(r) for r in tpex])
    repaired = DailyBarsStore(repaired_root)
    DailyBarsCompleter(repaired).run(capture_repair=True)
    assert lineage_venues(repaired, DAY) == {"TWSE", "TPEx"}
    ordinary = feed._read_captures_from_daily_bars(tmp_path / "written", [DAY])
    fixed = feed._read_captures_from_daily_bars(repaired_root, [DAY])
    assert set(fixed) == set(ordinary) == {(DAY, "TWSE"), (DAY, "TPEx")}
    for key in ordinary:
        assert fixed[key]["ref"] == ordinary[key]["ref"], key
        assert fixed[key].get("non_traded") == ordinary[key].get("non_traded"), key
    assert ordinary[(DAY, "TWSE")]["non_traded"] == {"1102.TWSE"} and ordinary[(DAY, "TPEx")]["non_traded"] == {"6499.TPEx"}


def test_a_stored_day_missing_twse_reads_its_repaired_not_traded_row(tmp_path):
    from services.source_ingestion import candidate_pool_market_feed as feed

    store = twse_gap_root(tmp_path)
    write_run(tmp_path, DAY, "ingest-twse-status", [run_line(_not_traded("1102", DAY, "TWSE"))])
    DailyBarsCompleter(store).run(capture_repair=True)
    assert feed._read_captures_from_daily_bars(tmp_path, [DAY])[(DAY, "TWSE")]["non_traded"] == {"1102.TWSE"}


def test_the_repair_respects_the_callers_partition_bound(tmp_path):
    store = DailyBarsStore(tmp_path)
    write_run(tmp_path, OLD, "ingest-twse", [run_line(venue_rec("2330", OLD, 2010.0, "TWSE"))])
    report = DailyBarsCompleter(store).run(capture_repair=True, max_partitions=0)
    assert report["indexed_partitions"] == 0 and report["stopped"] == "partitions"
    assert store.read_manifest(OLD) is None and report["capture_repaired_days"] == []
    later = DailyBarsCompleter(store).run(capture_repair=True, max_partitions=1)
    assert later["indexed_partitions"] == 1 and later["capture_repaired_days"] == [OLD]


# -- SOURCE-DAILY-BARS-NULL-AVAILABLE-TIME-COMPLETION-20261204 --------------------------------------------------------

def _write_v1_official_day(root: Path, trade_date: str, rows_spec: list[tuple[str, float, float]]) -> None:
    """Write a manifest-v1 day as the official bounded refresh wrote 2026-11-16 before v2 columns existed."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from services.source_ingestion import daily_bars_store as dbs

    schema = pa.schema([
        ("market", pa.string()), ("symbol", pa.string()), ("trade_date", pa.string()),
        ("open", pa.float64()), ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
        ("volume", pa.float64()), ("adjusted", pa.bool_()), ("source_id", pa.string()),
        ("ingest_run_id", pa.string()), ("lineage_ref", pa.string()), ("content_hash", pa.string())])
    rows = []
    for symbol, close, volume in sorted(rows_spec, key=lambda x: x[0]):
        ohlcv = {"open": close, "high": close, "low": close, "close": close, "volume": volume, "adjusted": False}
        rows.append({
            "market": "TW", "symbol": symbol, "trade_date": trade_date, **ohlcv,
            "source_id": f"tw-official:tw_price_daily:TWSE:{symbol}:v1",
            "ingest_run_id": "ingest-6fbb6d05179f", "lineage_ref": "ingest-6fbb6d05179f",
            "content_hash": dbs._sha(ohlcv),
        })
    part = root / "daily_bars" / "market=TW" / f"date={trade_date}" / "part-g1-0.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), part, compression="zstd")
    manifest = {
        "schema_version": "daily_bars_manifest.v1", "dataset": "daily_bars",
        "key_fields": ["market", "symbol", "trade_date"], "trade_date": trade_date,
        "generation": 1, "row_count": len(rows), "symbol_count": len(rows),
        "bytes": part.stat().st_size, "content_digest": DailyBarsStore.day_digest(rows),
        "files": [{"path": part.relative_to(root / "daily_bars").as_posix(), "market": "TW", "rows": len(rows),
                   "bytes": part.stat().st_size, "min_symbol": rows[0]["symbol"], "max_symbol": rows[-1]["symbol"]}],
    }
    (root / "daily_bars" / "_manifest").mkdir(parents=True, exist_ok=True)
    (root / "daily_bars" / "_manifest" / f"date={trade_date}.json").write_text(json.dumps(manifest), encoding="utf-8")


def _official_rec(symbol: str, day: str, close: float, volume: float, available_time: str | None) -> SourceRecord:
    meta = {
        "symbol": symbol, "trade_date": day, "dataset": "tw_price_daily", "market": "TW",
        "open": close, "high": close, "low": close, "close": close,
        "volume": volume, "value": close * volume,
    }
    if available_time is not None:
        meta["available_time"] = available_time
    return SourceRecord(source_id=f"tw-official:tw_price_daily:TWSE:{symbol}:run", connector_id="tw-official",
                        source_type="market", title="t", content_ref=f"ref-{symbol}", metadata=meta)


def _rows_by_symbol(store: DailyBarsStore, day: str) -> dict[str, dict]:
    return {r["symbol"]: r for r in store._read_day_rows(store.read_manifest(day)).values()}


def test_nov16_v1_to_v2_null_available_time_completes_with_latest_copy_and_leaves_others_unchanged(tmp_path):
    from datetime import datetime, timezone

    nov16 = "2026-11-16"
    # 1. Written under manifest v1 by official refresh (no traded_value/available_time/trading_status columns).
    _write_v1_official_day(tmp_path, nov16, [
        ("0050", 190.0, 10000.0),
        ("2317", 210.0, 20000.0),
        ("2330", 1035.0, 30000.0),
        ("2454", 1250.0, 5000.0),   # run files will have a price conflict
        ("9999", 50.0, 1000.0),     # no retained copy in run files
    ])
    store = DailyBarsStore(tmp_path)
    # 2. Upgraded to manifest v2 when another symbol (with non-null available_time) and a not_traded symbol arrive.
    v2_existing = collector("6488", nov16, 500.0, 2000.0, 1_000_000.0,
                            available_time="2026-11-16T06:40:31Z", trading_status="traded")
    v2_idle = SourceRecord(
        source_id="s-1102", connector_id="c", source_type="market", title="t", content_ref="r-1102",
        metadata={"symbol": "1102", "trade_date": nov16, "market": "TW", "dataset": "tw_price_daily",
                  "trading_status": "not_traded"},
    )
    store.write_records([v2_existing, v2_idle], ingest_run_id="ingest-v2-upgrade", default_market="TW")
    before_manifest = store.read_manifest(nov16)
    assert before_manifest["schema_version"] == "daily_bars_manifest.v2"
    before_rows = _rows_by_symbol(store, nov16)
    before_hashes = {sym: row["content_hash"] for sym, row in before_rows.items()}
    assert all(before_rows[s]["available_time"] is None for s in ("0050", "2317", "2330", "2454", "9999", "1102"))
    assert before_rows["6488"]["available_time"] == datetime(2026, 11, 16, 6, 40, 31, tzinfo=timezone.utc)

    # 3. Run files: official copy (14:30+08:00), collector close (06:40:31Z), collector 6h (12:17:21Z).
    write_run(tmp_path, nov16, "ingest-6fbb6d05179f", [
        run_line(_official_rec("0050", nov16, 190.0, 10000.0, "2026-11-16T14:30:00+08:00")),
        run_line(_official_rec("2317", nov16, 210.0, 20000.0, "2026-11-16T14:30:00+08:00")),
        run_line(_official_rec("2330", nov16, 1035.0, 30000.0, "2026-11-16T14:30:00+08:00")),
    ])
    write_run(tmp_path, nov16, "ingest-collector-close", [
        run_line(collector("0050", nov16, 190.0, 10000.0, 1_900_000.0, available_time="2026-11-16T06:40:31Z")),
        run_line(collector("2317", nov16, 210.0, 20000.0, 4_200_000.0, available_time="2026-11-16T06:40:31Z")),
        run_line(collector("2330", nov16, 1035.0, 30000.0, 31_050_000.0, available_time="2026-11-16T06:40:31Z")),
        run_line(collector("6488", nov16, 500.0, 2000.0, 1_000_000.0, available_time="2026-11-16T06:40:31Z")),
        run_line(collector("2454", nov16, 1260.0, 5000.0, 6_300_000.0, available_time="2026-11-16T12:17:21Z")),  # price conflict
    ])
    write_run(tmp_path, nov16, "ingest-collector-6h", [
        run_line(collector("0050", nov16, 190.0, 10000.0, 1_900_000.0, available_time="2026-11-16T12:17:21Z")),
        run_line(collector("2317", nov16, 210.0, 20000.0, 4_200_000.0, available_time="2026-11-16T12:17:21Z")),
        run_line(collector("2330", nov16, 1035.0, 30000.0, 31_050_000.0, available_time="2026-11-16T12:17:21Z")),
        run_line(collector("6488", nov16, 500.0, 2000.0, 1_000_000.0, available_time="2026-11-16T12:17:21Z")),
    ])

    # 4. Seed old-version completion state: day is already "complete" with matching digest, no `no_available_time`.
    (tmp_path / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1",
        "indexed": {}, "files_by_date": {},
        "days": {nov16: {
            "status": "complete", "digest": before_manifest["content_digest"],
            "traded_rows": 6, "no_volume": 0, "no_value": 0,
        }},
    }), encoding="utf-8")
    pre_health = store.volume_health()
    assert pre_health["available_time_unexamined_days"] == 1
    assert pre_health["null_available_time_rows"] == 0 and pre_health["null_available_time_days"] == []

    # 5. First pass re-examines the old-final day, fills the 3 null available_times with 12:17:21Z.
    first = DailyBarsCompleter(store).run()
    assert first["completed_days"] == [nov16] and first["filled_rows"] == 3 and first["conflicts"] == 1
    after_manifest = store.read_manifest(nov16)
    assert after_manifest["generation"] == before_manifest["generation"] + 1
    assert store.verify_day(nov16)["verified"] is True

    after_rows = _rows_by_symbol(store, nov16)
    expected_at = datetime(2026, 11, 16, 12, 17, 21, tzinfo=timezone.utc)
    for sym in ("0050", "2317", "2330"):
        assert after_rows[sym]["available_time"] == expected_at
        assert after_rows[sym]["content_hash"] != before_hashes[sym]
    # Non-null available_time is untouched (even though 12:17:21Z was in run files); price conflict and uncopied stay null.
    assert after_rows["6488"]["available_time"] == datetime(2026, 11, 16, 6, 40, 31, tzinfo=timezone.utc)
    assert after_rows["2454"]["available_time"] is None
    assert after_rows["9999"]["available_time"] is None
    assert after_rows["1102"]["available_time"] is None
    # Every other row's content_hash is unchanged.
    for sym in ("6488", "2454", "9999", "1102"):
        assert after_rows[sym]["content_hash"] == before_hashes[sym]

    # State and volume_health record the remaining null count by name (2: 2454 + 9999; not_traded 1102 excluded).
    state = DailyBarsCompleter(store).load_state()
    assert state["days"][nov16]["no_available_time"] == 2
    assert state["days"][nov16]["status"] == "source_has_no_values"
    health = store.volume_health()
    assert health["null_available_time_rows"] == 2
    assert health["null_available_time_days"] == [nov16]
    assert health["available_time_unexamined_days"] == 0
    assert store.health()["alarms"] == []

    # 6. Second pass sees the day is final with no_available_time recorded: writes nothing, stages nothing.
    second = DailyBarsCompleter(store).run()
    assert second["completed_days"] == [] and second["unchanged_days"] == []
    assert second["examined_days"] == 0 and second["staged_files"] == 0 and second["filled_rows"] == 0
    assert second["pending_days"] == 0
    assert store.read_manifest(nov16)["generation"] == after_manifest["generation"]


def test_same_three_rows_with_volume_and_value_present_complete_available_time(tmp_path):
    """DEC04_SOURCE_SAME_THREE_NORMAL_COMPLETION regression: stored day already has volume & traded_value,
    only available_time is null; normal DailyBarsCompleter fills all three instead of marking complete with 0 times."""
    from datetime import datetime, timezone

    nov16 = "2026-11-16"
    store = DailyBarsStore(tmp_path)
    store.write_records([
        _official_rec("0050", nov16, 190.0, 10000.0, None),
        _official_rec("2317", nov16, 210.0, 20000.0, None),
        _official_rec("2330", nov16, 1035.0, 30000.0, None),
    ], ingest_run_id="legacy-v1-upgraded", default_market="TW")
    before_gen = store.read_manifest(nov16)["generation"]
    write_run(tmp_path, nov16, "ingest-6fbb6d05179f", [
        run_line(_official_rec("0050", nov16, 190.0, 10000.0, "2026-11-16T14:30:00+08:00")),
        run_line(_official_rec("2317", nov16, 210.0, 20000.0, "2026-11-16")),  # date text -> 14:30+08:00
        run_line(_official_rec("2330", nov16, 1035.0, 30000.0, "2026-11-16T14:30:00+08:00")),
    ])
    completer = DailyBarsCompleter(store)
    assert completer.missing_values(nov16)["no_volume"] == 0
    assert completer.missing_values(nov16)["no_value"] == 0
    assert completer.missing_values(nov16)["no_available_time"] == 3

    report = completer.run()
    assert report["completed_days"] == [nov16] and report["filled_rows"] == 3
    assert store.read_manifest(nov16)["generation"] == before_gen + 1
    rows = _rows_by_symbol(store, nov16)
    expected = datetime(2026, 11, 16, 6, 30, 0, tzinfo=timezone.utc)
    assert all(rows[s]["available_time"] == expected for s in ("0050", "2317", "2330"))
    state = completer.load_state()
    assert state["days"][nov16]["status"] == "complete" and state["days"][nov16]["no_available_time"] == 0
    assert store.volume_health()["null_available_time_rows"] == 0
    assert store.volume_health()["null_available_time_days"] == []
    assert store.volume_health()["available_time_unexamined_days"] == 0


def test_copies_without_available_time_stay_null_and_are_never_invented(tmp_path):
    store = DailyBarsStore(tmp_path)
    store.write_records([
        collector("2330", DAY, 2010.0, 1000.0, 2_010_000.0),
        collector("2317", DAY, 200.0, 1000.0, 200_000.0),
    ], ingest_run_id="r0", default_market="TW")
    write_run(tmp_path, DAY, "run-no-time", [
        run_line(collector("2330", DAY, 2010.0, 1000.0, 2_010_000.0)),  # no available_time
        run_line(collector("2317", DAY, 200.0, 1000.0, 200_000.0, available_time="not-a-timestamp")),  # unparseable
    ])
    gen = store.read_manifest(DAY)["generation"]
    report = DailyBarsCompleter(store).run()
    assert report["completed_days"] == [] and report["unchanged_days"] == [DAY] and report["filled_rows"] == 0
    assert store.read_manifest(DAY)["generation"] == gen
    rows = _rows_by_symbol(store, DAY)
    assert rows["2330"]["available_time"] is None and rows["2317"]["available_time"] is None
    assert store.volume_health()["null_available_time_rows"] == 2
    assert store.volume_health()["null_available_time_days"] == [DAY]


def test_old_final_days_are_reexamined_once_under_bounds_without_restaging_clean_days(tmp_path):
    d1, d2, d3 = "2026-11-18", "2026-11-19", "2026-11-20"
    store = DailyBarsStore(tmp_path)
    # d3: already complete with valid available_time
    store.write_records([collector("2330", d3, 2010.0, 1000.0, 2_010_000.0, available_time=f"{d3}T06:40:31Z")],
                        ingest_run_id="r3", default_market="TW")
    # d2: source_has_no_values for volume/value, but available_time is already present
    store.write_records([collector("2330", d2, 2010.0, None, None, available_time=f"{d2}T06:40:31Z")],
                        ingest_run_id="r2", default_market="TW")
    write_run(tmp_path, d2, "run-d2", [run_line(collector("2330", d2, 2010.0, 88179393, 177284650))])
    # d1: unretained (no run files), null available_time
    store.write_records([collector("2330", d1, 2010.0, None, None)], ingest_run_id="r1", default_market="TW")

    (tmp_path / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1",
        "indexed": {f"date={d2}": {"dates": 1, "files": 1}},
        "files_by_date": {d2: [f"normalized/tw_price_daily/date={d2}/run-d2.jsonl"]},
        "days": {
            d3: {"status": "complete", "digest": store.read_manifest(d3)["content_digest"],
                 "traded_rows": 1, "no_volume": 0, "no_value": 0},
            d2: {"status": "source_has_no_values", "digest": store.read_manifest(d2)["content_digest"],
                 "traded_rows": 1, "no_volume": 1, "no_value": 1, "filled_rows": 0, "conflicts": 0, "rejected": {}},
            d1: {"status": "unretained", "digest": store.read_manifest(d1)["content_digest"],
                 "traded_rows": 1, "no_volume": 1, "no_value": 1},
        },
    }), encoding="utf-8")
    assert store.volume_health()["available_time_unexamined_days"] == 3

    # max_days=0 examines nothing
    stopped_days = DailyBarsCompleter(store).run(max_days=0)
    assert stopped_days["stopped"] == "days" and stopped_days["examined_days"] == 0 and stopped_days["pending_days"] == 3

    # max_seconds stops after examining one day (newest first: d3)
    first = DailyBarsCompleter(store, clock=StepClock(1000.0)).run(max_seconds=20)
    assert first["stopped"] == "seconds" and first["examined_days"] == 1 and first["pending_days"] == 2
    assert store.volume_health()["available_time_unexamined_days"] == 2

    # memory ceiling stops cleanly
    heavy = DailyBarsCompleter(store, rss=lambda: 5200.0).run(max_rss_mb=5120)
    assert heavy["stopped"] == "memory_ceiling" and heavy["failed"] is True and heavy["examined_days"] == 0

    # finish remaining two days (d2 is NOT re-staged because its available_time is already non-null)
    rest = DailyBarsCompleter(store).run()
    assert rest["stopped"] is None and rest["examined_days"] == 2 and rest["staged_files"] == 0 and rest["pending_days"] == 0
    state = DailyBarsCompleter(store).load_state()
    assert state["days"][d3]["status"] == "complete" and state["days"][d3]["no_available_time"] == 0
    assert state["days"][d2]["status"] == "source_has_no_values" and state["days"][d2]["no_available_time"] == 0
    assert state["days"][d1]["status"] == "unretained" and state["days"][d1]["no_available_time"] == 1
    health = store.volume_health()
    assert health["available_time_unexamined_days"] == 0
    assert health["null_available_time_rows"] == 1 and health["null_available_time_days"] == [d1]

    # next pass does nothing at all
    noop = DailyBarsCompleter(store).run()
    assert noop["examined_days"] == 0 and noop["staged_files"] == 0 and noop["completed_days"] == []


def test_staged_available_time_resumes_file_by_file_in_any_order_and_restarts_v1_stage(tmp_path):
    from datetime import datetime, timezone

    nov16 = "2026-11-16"
    store = DailyBarsStore(tmp_path)
    store.write_records([_official_rec("2330", nov16, 1035.0, 30000.0, None)], ingest_run_id="r0", default_market="TW")
    # Put latest timestamp in the first file and earliest in the last file to prove _merge_copies max rule.
    write_run(tmp_path, nov16, "run-001-late", [
        run_line(collector("2330", nov16, 1035.0, 30000.0, 31_050_000.0, available_time="2026-11-16T12:17:21Z")),
    ])
    write_run(tmp_path, nov16, "run-002-mid", [
        run_line(collector("2330", nov16, 1035.0, 30000.0, 31_050_000.0, available_time="2026-11-16T06:40:31Z")),
    ])
    write_run(tmp_path, nov16, "run-003-official", [
        run_line(_official_rec("2330", nov16, 1035.0, 30000.0, "2026-11-16T14:30:00+08:00")),
    ])
    # Plant a stale v1 stage file (missing available_time): completer must ignore it and stage fresh v2.
    stage_dir = tmp_path / "daily_bars_completion_stage"
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / f"{nov16}.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_stage.v1", "trade_date": nov16,
        "done": [f"normalized/tw_price_daily/date={nov16}/run-001-late.jsonl"],
        "rows": {"TW|2330|2026-11-16": [1035.0, 1035.0, 1035.0, 1035.0, 30000.0, 31_050_000.0]},
        "conflicted": [], "rejected": {},
    }), encoding="utf-8")

    reports = []
    for _ in range(12):
        r = DailyBarsCompleter(store, clock=StepClock(1000.0)).run(max_seconds=20)
        reports.append(r)
        if r["stopped"] is None:
            break
    assert reports[-1]["completed_days"] == [nov16] and sum(r["staged_files"] for r in reports) == 3
    assert _rows_by_symbol(store, nov16)["2330"]["available_time"] == datetime(2026, 11, 16, 12, 17, 21, tzinfo=timezone.utc)


def test_positive_max_days_bounds_reexamination_across_legacy_final_statuses_newest_first(tmp_path):
    """P2 regression: every re-examined legacy final day (complete, source_has_no_values, unretained) consumes
    positive max_days and resumes newest-first exactly once."""
    # Part A: three legacy `complete` days lacking `no_available_time` under max_days=1.
    complete_root = tmp_path / "all_complete"
    store_a = DailyBarsStore(complete_root)
    dates_a = ("2026-11-18", "2026-11-19", "2026-11-20")
    for d in dates_a:
        store_a.write_records(
            [collector("2330", d, 2010.0, 1000.0, 2_010_000.0, available_time=f"{d}T06:40:31Z")],
            ingest_run_id=f"r-{d}", default_market="TW",
        )
    (complete_root / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1",
        "indexed": {}, "files_by_date": {},
        "days": {
            d: {"status": "complete", "digest": store_a.read_manifest(d)["content_digest"],
                "traded_rows": 1, "no_volume": 0, "no_value": 0}
            for d in dates_a
        },
    }), encoding="utf-8")

    completer_a = DailyBarsCompleter(store_a)
    seen_a: list[str] = []
    orig_missing_a = completer_a.missing_values

    def spy_missing_a(trade_date: str):
        seen_a.append(trade_date)
        return orig_missing_a(trade_date)

    completer_a.missing_values = spy_missing_a  # type: ignore[method-assign]

    r1 = completer_a.run(max_days=1, capture_repair=False)
    assert r1["examined_days"] == 1 and r1["stopped"] == "days" and r1["pending_days"] == 2
    assert seen_a == ["2026-11-20"]
    assert store_a.volume_health()["available_time_unexamined_days"] == 2

    r2 = completer_a.run(max_days=1, capture_repair=False)
    assert r2["examined_days"] == 1 and r2["stopped"] == "days" and r2["pending_days"] == 1
    assert seen_a == ["2026-11-20", "2026-11-19"]
    assert store_a.volume_health()["available_time_unexamined_days"] == 1

    r3 = completer_a.run(max_days=1, capture_repair=False)
    assert r3["examined_days"] == 1 and r3["stopped"] is None and r3["pending_days"] == 0
    assert seen_a == ["2026-11-20", "2026-11-19", "2026-11-18"]
    assert store_a.volume_health()["available_time_unexamined_days"] == 0

    r4 = completer_a.run(max_days=1, capture_repair=False)
    assert r4["examined_days"] == 0 and r4["progress"] == 0 and r4["stopped"] is None and r4["pending_days"] == 0
    assert seen_a == ["2026-11-20", "2026-11-19", "2026-11-18"]

    # Part B: mixed legacy final statuses (complete, source_has_no_values, unretained) under max_days=1.
    mixed_root = tmp_path / "mixed_final"
    store_b = DailyBarsStore(mixed_root)
    d1, d2, d3 = "2026-11-18", "2026-11-19", "2026-11-20"
    store_b.write_records(
        [collector("2330", d3, 2010.0, 1000.0, 2_010_000.0, available_time=f"{d3}T06:40:31Z")],
        ingest_run_id="r3", default_market="TW",
    )
    store_b.write_records(
        [collector("2330", d2, 2010.0, None, None, available_time=f"{d2}T06:40:31Z")],
        ingest_run_id="r2", default_market="TW",
    )
    write_run(mixed_root, d2, "run-d2", [run_line(collector("2330", d2, 2010.0, 88179393, 177284650))])
    store_b.write_records([collector("2330", d1, 2010.0, None, None)], ingest_run_id="r1", default_market="TW")
    (mixed_root / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1",
        "indexed": {f"date={d2}": {"dates": 1, "files": 1}},
        "files_by_date": {d2: [f"normalized/tw_price_daily/date={d2}/run-d2.jsonl"]},
        "days": {
            d3: {"status": "complete", "digest": store_b.read_manifest(d3)["content_digest"],
                 "traded_rows": 1, "no_volume": 0, "no_value": 0},
            d2: {"status": "source_has_no_values", "digest": store_b.read_manifest(d2)["content_digest"],
                 "traded_rows": 1, "no_volume": 1, "no_value": 1, "filled_rows": 0, "conflicts": 0, "rejected": {}},
            d1: {"status": "unretained", "digest": store_b.read_manifest(d1)["content_digest"],
                 "traded_rows": 1, "no_volume": 1, "no_value": 1},
        },
    }), encoding="utf-8")

    completer_b = DailyBarsCompleter(store_b)
    seen_b: list[str] = []
    orig_missing_b = completer_b.missing_values

    def spy_missing_b(trade_date: str):
        seen_b.append(trade_date)
        return orig_missing_b(trade_date)

    completer_b.missing_values = spy_missing_b  # type: ignore[method-assign]

    m1 = completer_b.run(max_days=1, capture_repair=False)
    assert m1["examined_days"] == 1 and m1["staged_files"] == 0 and m1["stopped"] == "days" and m1["pending_days"] == 2
    assert seen_b == [d3] and store_b.volume_health()["available_time_unexamined_days"] == 2

    m2 = completer_b.run(max_days=1, capture_repair=False)
    assert m2["examined_days"] == 1 and m2["staged_files"] == 0 and m2["stopped"] == "days" and m2["pending_days"] == 1
    assert seen_b == [d3, d2] and store_b.volume_health()["available_time_unexamined_days"] == 1

    m3 = completer_b.run(max_days=1, capture_repair=False)
    assert m3["examined_days"] == 1 and m3["staged_files"] == 0 and m3["stopped"] is None and m3["pending_days"] == 0
    assert seen_b == [d3, d2, d1] and store_b.volume_health()["available_time_unexamined_days"] == 0

    m4 = completer_b.run(max_days=1, capture_repair=False)
    assert m4["examined_days"] == 0 and m4["progress"] == 0 and m4["stopped"] is None and m4["pending_days"] == 0
    assert seen_b == [d3, d2, d1]

    state_b = completer_b.load_state()["days"]
    assert (state_b[d3]["status"], state_b[d3]["no_available_time"]) == ("complete", 0)
    assert (state_b[d2]["status"], state_b[d2]["no_available_time"]) == ("source_has_no_values", 0)
    assert (state_b[d1]["status"], state_b[d1]["no_available_time"]) == ("unretained", 1)
    vh_b = store_b.volume_health()
    assert vh_b["null_available_time_rows"] == 1 and vh_b["null_available_time_days"] == [d1]

    # Part C: ordinary write advancing a completed day makes it pending again until refreshed.
    store_a.write_records([collector("2317", dates_a[0], 210.0, 500.0, 105_000.0)],
                          ingest_run_id="r-append-null", default_market="TW")
    paused = completer_a.run(max_days=0, capture_repair=False)
    assert paused["stopped"] == "days" and paused["pending_days"] == 1
    refreshed = completer_a.run(max_days=1, capture_repair=False)
    assert refreshed["examined_days"] == 1 and refreshed["stopped"] is None and refreshed["pending_days"] == 0
    assert store_a.volume_health()["null_available_time_rows"] == 1
    assert store_a.volume_health()["null_available_time_days"] == [dates_a[0]]


# -- SOURCE-SURVIVORSHIP-EVIDENCE-AT-WRITE-20261204 --------------------------------------------------------

def test_bounded_completion_fills_existing_daily_bars_survivorship_summaries_in_place(tmp_path):
    """Acceptance 5 & 7: existing stored daily_bars days receive their survivorship_evidence summaries
    in place inside existing daily_bars/_manifest/date=YYYY-MM-DD.json through DailyBarsCompleter's
    existing per-call bounds without rewriting Parquet, without changing manifest generation or
    content_digest, and without creating any new file family under normalized/."""
    from services.source_ingestion.candidate_pool_market_feed import HOLIDAY_DATASET, SUSPENSION_DATASET

    store = DailyBarsStore(tmp_path)
    dates = ["2026-11-18", "2026-11-19", "2026-11-20"]
    gens: dict[str, int] = {}
    digests: dict[str, str] = {}
    for d in dates:
        store.write_records(
            [collector("2330", d, 1000.0, 1000.0, 1_000_000.0, available_time=f"{d}T06:40:31Z")],
            ingest_run_id=f"r-{d}", default_market="TW",
        )
        mp = tmp_path / "daily_bars" / "_manifest" / f"date={d}.json"
        m = json.loads(mp.read_text(encoding="utf-8"))
        gens[d], digests[d] = m["generation"], m["content_digest"]
        # Simulate pre-existing manifest written before write-time survivorship summaries existed
        m.pop("survivorship_evidence", None)
        mp.write_text(json.dumps(m), encoding="utf-8")

    # Seed pre-existing auxiliary run files to prove completer never creates any new file family there.
    for ds, part_date, nrow in (
        (SUSPENSION_DATASET, "2026-11-18", {
            "dataset": SUSPENSION_DATASET, "venue": "TWSE", "symbol": "2314", "suspended_date": "2026-11-18",
            "api_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261120&response=json",
        }),
        (HOLIDAY_DATASET, "2026-11-19", {
            "dataset": HOLIDAY_DATASET, "venue": "TWSE", "date": "2026-11-19", "closed": True,
            "api_endpoint": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101",
        }),
    ):
        p = tmp_path / "normalized" / ds / f"date={part_date}" / "legacy-run.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"metadata": {"normalized_row": nrow}}) + "\n", encoding="utf-8")
    norm_before = sorted(p.relative_to(tmp_path).as_posix() for p in (tmp_path / "normalized").rglob("*") if p.is_file())

    # Mark daily_bars value/available_time completion already complete so only survivorship fill is pending.
    (tmp_path / "daily_bars_completion_state.json").write_text(json.dumps({
        "schema_version": "daily_bars_completion_state.v1",
        "indexed": {}, "files_by_date": {},
        "days": {
            d: {"status": "complete", "digest": digests[d], "traded_rows": 1,
                "no_volume": 0, "no_value": 0, "no_available_time": 0}
            for d in dates
        },
    }), encoding="utf-8")

    completer = DailyBarsCompleter(store)
    # Bounded to 2 days per call: 3 stored daily_bars days -> 2 calls.
    r1 = completer.run(max_survivorship_days=2, capture_repair=False)
    assert r1["stopped"] == "days"
    assert r1["survivorship_daily_bars_summarized"] == ["2026-11-20", "2026-11-19"]
    assert r1["survivorship_daily_bars_pending"] == 1
    assert r1["survivorship_pending_total"] == 1

    r2 = completer.run(max_survivorship_days=2, capture_repair=False)
    assert r2["stopped"] is None
    assert r2["survivorship_daily_bars_summarized"] == ["2026-11-18"]
    assert r2["survivorship_daily_bars_pending"] == 0
    assert r2["survivorship_pending_total"] == 0

    # Verify generation and content_digest stayed identical and existing file layout under normalized/ is untouched.
    for d in dates:
        m = store.read_manifest(d)
        assert m["generation"] == gens[d] and m["content_digest"] == digests[d]
        assert store.has_fresh_survivorship_evidence(d) is True
    norm_after = sorted(p.relative_to(tmp_path).as_posix() for p in (tmp_path / "normalized").rglob("*") if p.is_file())
    assert norm_after == norm_before

    # Persisted in completion state last_run for read-only coordinator inspection.
    last_run = completer.load_state()["last_run"]
    assert last_run["survivorship_daily_bars_pending"] == 0
    assert last_run["survivorship_pending_total"] == 0

    # Second pass is a complete no-op.
    r3 = completer.run(max_survivorship_days=2, capture_repair=False)
    assert r3["stopped"] is None and r3["progress"] == 0 and r3["survivorship_pending_total"] == 0


def _stored_days_without_summary(tmp_path, dates):
    store = DailyBarsStore(tmp_path)
    for d in dates:
        store.write_records(
            [collector("2330", d, 1000.0, 1000.0, 1_000_000.0, available_time=f"{d}T06:40:31Z")],
            ingest_run_id=f"r-{d}", default_market="TW",
        )
        mp = tmp_path / "daily_bars" / "_manifest" / f"date={d}.json"
        m = json.loads(mp.read_text(encoding="utf-8"))
        m.pop("survivorship_evidence", None)
        mp.write_text(json.dumps(m), encoding="utf-8")
    return store


def test_survivorship_fill_failure_is_per_day_and_continues(tmp_path, monkeypatch):
    dates = ["2026-11-18", "2026-11-19", "2026-11-20"]
    store = _stored_days_without_summary(tmp_path, dates)
    original = store.summarize_day_survivorship

    def flaky(d):
        if d == "2026-11-19":
            raise RuntimeError("bad day")
        return original(d)

    monkeypatch.setattr(store, "summarize_day_survivorship", flaky)
    report = DailyBarsCompleter(store).run(capture_repair=False)
    assert report["survivorship_failed"] == ["2026-11-19"]
    assert sorted(report["survivorship_daily_bars_summarized"]) == ["2026-11-18", "2026-11-20"]
    assert report["survivorship_daily_bars_pending"] == 1


def test_survivorship_fill_disabled_with_zero_days_does_not_stop(tmp_path):
    store = _stored_days_without_summary(tmp_path, ["2026-11-18", "2026-11-19"])
    report = DailyBarsCompleter(store).run(max_survivorship_days=0, capture_repair=False)
    assert report["stopped"] != "days"
    assert report["survivorship_daily_bars_summarized"] == []
    assert report["survivorship_daily_bars_pending"] == 2


# SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210
def test_completion_fills_publication_time_from_old_run_files_and_restarts_an_old_stage(tmp_path):
    from scripts.test_restamp_daily_bars_available_time import (
        collector_line, legacy_store, stored, utc, write_run_file)
    from services.source_ingestion import daily_bars_store as dbs
    from services.source_ingestion.daily_bars_completion import STAGE_SCHEMA, DailyBarsCompleter

    day = "2025-01-02"
    line = collector_line("2330", day, 100.0)
    store = legacy_store(tmp_path, [line])
    rows = [{**row, "available_time": None} for row in stored(store, day).values()]
    for row in rows:
        row["content_hash"] = dbs._row_hash(row)
    store.write_day(day, rows, ingest_run_id="null-times")
    write_run_file(tmp_path, [line])
    completer = DailyBarsCompleter(store)
    # a stage saved before this change holds capture times and must not be applied
    assert STAGE_SCHEMA == "daily_bars_completion_stage.v3"
    completer.run(max_seconds=60, max_rss_mb=100_000, max_growth_mb=100_000)
    assert stored(store, day)["2330.TWSE"]["available_time"] == utc(f"{day}T06:30:00Z")
