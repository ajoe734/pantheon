"""SOURCE-INDEX-T86-AVAILABLE-TIME-VERSION-20261222: corrected index and T86 publication times as new files."""
from __future__ import annotations

import gzip
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("pyarrow")

from scripts import publish_index_t86_available_time_version as pv
from services.registry.regime.evaluator import input_digest, session_complete
from services.research.regime.features import TAIEX_ENTITY, load_governed_observations, read_series
from services.source_ingestion import candidate_pool_market_feed as feed
from services.source_ingestion.connectors import collector_bundle as cb
from services.source_ingestion.feature_catalogue import read_feature_series
from services.source_ingestion.market_data_storage import MarketDataStorageWriter, measure_stored_history_depth
from services.source_ingestion.pipeline import collector_market_bundle_records
from services.source_ingestion.tests import test_collector_bundle_connector as fixtures

INDEX, T86 = pv.DATASETS
RANGE = {"date_from": "2012-01-01", "date_to": "2026-12-31"}
CAPTURE = "2026-11-15T01:00:00Z"
T86_DAYS = ("2024-11-12", "2024-11-13")
_VALUES = {INDEX: {"close": 7000.5, "open": 6990.0, "high": 7010.0, "low": 6980.0},
           T86: {"foreign_net_shares": 5, "investment_trust_net_shares": 0, "dealer_net_shares": -2,
                 "total_institutional_net_shares": 3}}
_SOURCE = {INDEX: "collector-tw-twse-taiex-history", T86: "collector-tw-twse-t86"}
_EVENT = {INDEX: "06:30:00", T86: "08:30:00"}


def snapshot(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def line(dataset: str, day: str, *, entity: str = "", capture: str = CAPTURE, event: str | None = "",
         source: str | None = None, **values) -> dict:
    """One stored run-file line as the collector connector wrote it before the writer change."""
    source = source or _SOURCE[dataset]
    entity = entity or (TAIEX_ENTITY if dataset == INDEX else "2330")
    event = f"{day}T{_EVENT[dataset]}Z" if event == "" else event
    row = {"dataset": dataset, "trade_date": day, "exchange": "TWSE", **_VALUES[dataset], **values}
    row.update({"series_id": entity, "index_name": entity, "date": day} if dataset == INDEX else {"symbol": entity})
    meta = {"dataset": dataset, "trade_date": day, "event_time": event, "available_time": capture,
            "ingest_time": capture, "content_hash": "sha256:" + "a" * 64, "normalized_row": row,
            "collector": {"source_id": source, "bundle_sha256": "b" * 64},
            "pit": {"event_time": event, "available_time": capture, "validated": True}}
    return {"source_id": f"collector:{source}:{entity}-{day}", "connector_id": source, "dataset": dataset,
            "content_ref": "https://www.twse.com.tw/x", "metadata": meta}


def write(root: Path, lines: list[dict], *, name: str = "run-a", raw: bool = False) -> None:
    for row in lines:
        dataset, day = row["dataset"], row["metadata"]["trade_date"]
        base = root / "raw" / row["connector_id"] if raw else root / "normalized"
        path = base / dataset / f"date={day}" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def apply(root: Path, **kw) -> dict:
    return pv.publish(root, **{**RANGE, **kw}, apply=True, max_write_bytes=50_000_000)


def new_files(root: Path) -> list[Path]:
    return sorted(root.rglob(f"{pv.VERSION}.*"))


@pytest.fixture()
def hosted_shape(tmp_path, monkeypatch):
    """A store as hosted holds it: real collector bundles through the real adapter and writer, before the change.

    The recorded TWSE responses (15 TAIEX history days of 2012-01 stored from tw_index_ohlc_daily, one MI_INDEX day
    with 56 indices and one breadth row) and two full 1,349-row T86 days, every row available from its fetch.
    """
    monkeypatch.setattr(cb, "publication_available_time", lambda *a: None)  # the writer before this task
    root = tmp_path / "store"
    pulled = {}
    files = fixtures.regime_collector_files(tmp_path / "real")
    for source in fixtures._REGIME_SOURCES:
        adapter, records = fixtures.pull_regime_records(files, tmp_path, monkeypatch, source)
        pulled[source] = (list(records), adapter.connector())
    monkeypatch.undo()
    monkeypatch.setattr(cb, "publication_available_time", lambda *a: None)
    for day in T86_DAYS:
        bundle, entry = fixtures._intake_bundle(_SOURCE[T86], 1349, T86, "TWSE", day)
        adapter = cb.CollectorBundleAdapter(
            connector_id=_SOURCE[T86], source_id=_SOURCE[T86], source_type="market", dataset=T86, max_records=2000,
            read_budget_seconds=None, attribution_required=True, raw_root=str(tmp_path / day),
            transport=fixtures.FakeTransport(
                {**bundle, "bundles/index.json": json.dumps({"bundles": [entry]}).encode()}))
        pulled[day] = (list(adapter.pull().records), adapter.connector())
    monkeypatch.undo()
    results = {}
    for name, (records, connector) in pulled.items():
        result = SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=f"run-{name}"))
        results[name] = (result, MarketDataStorageWriter(root).write_run(result=result, connector=connector).to_dict())
    return root, results


def test_dry_run_on_hosted_shape_reports_every_count_and_writes_nothing(hosted_shape):
    root, _ = hosted_shape
    before = snapshot(root)
    report = pv.publish(root, **RANGE)
    assert snapshot(root) == before and report["apply"] is False and report["problems"] == []
    index, t86 = report["datasets"][INDEX], report["datasets"][T86]
    assert (index["days_examined"], index["days_to_change"], index["rows_examined"], index["rows_to_change"]) == (16, 16, 71, 71)
    assert (t86["days_examined"], t86["days_to_change"], t86["rows_examined"], t86["rows_to_change"]) == (2, 2, 2698, 2698)
    assert index["new_available_time"] == ["2012-01-02T06:30:00Z", "2026-11-10T06:30:00Z"]
    assert t86["new_available_time"] == ["2024-11-12T12:00:00Z", "2024-11-13T12:00:00Z"]
    assert t86["old_available_time"] == ["2026-11-11T12:00:00Z"] * 2
    assert t86["keyed_rows"] == t86["keyed_rows_late"] == 2698 and index["keyed_rows"] == 0
    assert report["bytes_to_write"] == index["bytes_to_write"] + t86["bytes_to_write"] > 0
    assert report["bytes_written"] == index["old_files_changed"] == t86["old_files_changed"] == 0
    assert report["count_only"]["tw_market_breadth_daily"] == {
        "days": 1, "rows": 1, "rows_late": 1, "days_unreadable": 0}
    assert report["peak_rss_mb"] > 0
    print("HOSTED_SHAPE_DRY_RUN", json.dumps(
        {**report, "root": "", "datasets": {k: {a: b for a, b in v.items() if a != "days"}
                                            for k, v in report["datasets"].items()}}, sort_keys=True))


def test_apply_adds_one_file_per_day_keeps_every_old_byte_and_a_second_run_writes_nothing(hosted_shape):
    root, _ = hosted_shape
    before, dry = snapshot(root), pv.publish(root, **RANGE)
    report = pv.publish(root, **RANGE, apply=True, max_write_bytes=dry["bytes_to_write"])
    after = snapshot(root)
    assert {k: after[k] for k in before} == before
    added = sorted(set(after) - set(before))
    assert len(added) == 18 and all(Path(p).name.startswith(pv.VERSION + ".") for p in added)
    assert sum((root / p).stat().st_size for p in added) == report["bytes_written"] == dry["bytes_to_write"]
    assert report["problems"] == []
    assert [d["old_files_sha256"] for d in report["datasets"].values()] == [
        d["old_files_sha256"] for d in dry["datasets"].values()]
    # A new row is its old row with the times changed, nothing else.
    for path in new_files(root):
        old = {r["source_id"]: r for p in path.parent.glob("run-*.jsonl") for r in feed._iter_normalized_rows(p)}
        for row in feed._iter_normalized_rows(path):
            source = old[row["source_id"]]
            meta, was = dict(row["metadata"]), dict(source["metadata"])
            assert meta.pop("available_time") < was["available_time"] == meta.pop("collector_capture_time")
            marker = meta.pop("available_time_version")
            assert marker["version"] == pv.VERSION and (root / marker["corrects_file"]).is_file()
            assert meta.pop("pit") == {**was.pop("pit"), "available_time": row["metadata"]["available_time"]}
            was.pop("available_time")
            assert meta == was and {**row, "metadata": 0} == {**source, "metadata": 0}
    second = apply(root)
    assert snapshot(root) == after and second["bytes_to_write"] == second["bytes_written"] == 0
    for block in second["datasets"].values():
        assert block["rows_to_change"] == 0 and block["rows_already_correct"] == block["rows_examined"]
        assert block["days_already_correct"] == block["days_examined"]


def test_writing_is_refused_without_both_flags(tmp_path, capsys):
    root = tmp_path / "store"
    write(root, [line(INDEX, "2025-01-02")])
    before = snapshot(root)
    base = ["--root", str(root), "--from", "2025-01-01", "--to", "2025-01-31"]
    assert pv.main(base) == 0
    assert pv.main([*base, "--max-write-bytes", "1000000"]) == 0
    assert pv.main([*base, "--apply"]) == 2
    assert "--max-write-bytes" in capsys.readouterr().err
    assert pv.main([*base, "--report", str(root / "report.json")]) == 2
    assert pv.main([*base[:-1], "2024-01-01"]) == 2
    assert snapshot(root) == before
    assert pv.main([*base, "--apply", "--max-write-bytes", "1000000", "--report", str(tmp_path / "r.json")]) == 0
    assert len(new_files(root)) == 1 and json.loads((tmp_path / "r.json").read_text())["datasets"][INDEX]["days"]


def test_apply_stops_before_the_byte_limit_and_can_be_resumed(tmp_path):
    write(tmp_path, [line(INDEX, f"2025-01-0{d}") for d in (2, 3, 6)])
    one_day = pv.publish(tmp_path, **RANGE)["datasets"][INDEX]["max_day_bytes_to_write"]
    report = pv.publish(tmp_path, **RANGE, apply=True, max_write_bytes=one_day + 10)
    assert len(new_files(tmp_path)) == 1 and report["bytes_written"] <= one_day
    assert "--max-write-bytes" in report["problems"][0]
    assert apply(tmp_path)["datasets"][INDEX]["files_written"] == 2


def test_rows_that_must_not_be_corrected_are_counted_and_left_alone(tmp_path):
    day = "2025-01-02"
    write(tmp_path, [
        line(T86, day, entity="1101"),
        line(T86, day, entity="1102", capture=f"{day}T09:00:00Z"),        # seen at 17:00: available then
        line(T86, day, entity="1103", event=None),                        # no publication time
        line(T86, day, entity="1104", event="2025-01-03T08:30:00Z"),      # another date
        line(T86, day, entity="1105"),
        line(T86, day, entity="1106", source="tw-official-tpex-institutional-flow"),
    ])
    early = line(T86, day, entity="1107", capture=f"{day}T10:00:00Z")
    early["metadata"]["collector_capture_time"] = CAPTURE                 # stored before its publication
    write(tmp_path, [early, line(T86, day, entity="1105", capture="2026-11-20T01:00:00Z", foreign_net_shares=6)],
          name="run-b")
    report = apply(tmp_path)["datasets"][T86]
    assert {n: report[n] for n in pv.COUNTS} == {
        "rows_to_change": 1, "rows_already_correct": 1, "rows_without_retained_copy": 0,
        "rows_without_valid_publication": 2, "rows_with_value_conflict": 1, "rows_before_publication": 1}
    assert (report["rows_examined"], report["lines_of_other_sources"]) == (6, 1)
    assert (report["days_with_value_conflict"], report["days_without_valid_publication"]) == (1, 1)
    (path,) = new_files(tmp_path)
    assert [r["metadata"]["normalized_row"]["symbol"] for r in feed._iter_normalized_rows(path)] == ["1101"]


def test_the_two_index_sources_of_one_day_are_compared(tmp_path):
    other = "collector-tw-twse-index-breadth"
    ohlc = {"open": None, "high": None, "low": None}
    write(tmp_path, [line(INDEX, "2025-01-02"), line(INDEX, "2025-01-03")])
    write(tmp_path, [line(INDEX, "2025-01-02", source=other, **ohlc),
                     line(INDEX, "2025-01-03", source=other, **{**ohlc, "close": 1.0})], name="run-b")
    days = pv.publish(tmp_path, **RANGE)["datasets"][INDEX]["days"]
    assert days["2025-01-02"]["rows_to_change"] == 2
    assert days["2025-01-03"]["rows_with_value_conflict"] == 2 and "file" not in days["2025-01-03"]


def test_raw_copies_are_used_and_a_keyed_row_without_any_copy_is_reported(tmp_path):
    lines = [line(T86, "2025-01-02", entity=s) for s in ("1101", "1102")]
    store = pv.KeyedDatasetStore(tmp_path, pv.KEYED_DATASETS[T86])
    store.write_records([*lines, line(T86, "2025-01-03")])
    write(tmp_path, lines[:1])
    raw = dict(lines[1])
    write(tmp_path, [raw], raw=True)
    before = snapshot(tmp_path)
    report = apply(tmp_path)["datasets"][T86]
    assert (report["rows_to_change"], report["rows_to_change_from_raw_copy"]) == (2, 1)
    assert (report["rows_without_retained_copy"], report["days_without_retained_copy"]) == (1, 1)
    assert (report["keyed_rows"], report["keyed_rows_late"]) == (3, 3)
    after = snapshot(tmp_path)
    assert {k: after[k] for k in before} == before  # the keyed generation too
    assert apply(tmp_path)["bytes_written"] == 0


def test_a_damaged_file_or_a_concurrent_change_is_reported(tmp_path, monkeypatch):
    write(tmp_path, [line(INDEX, "2025-01-02"), line(INDEX, "2025-01-03")])
    bad = tmp_path / "normalized" / INDEX / "date=2025-01-02" / "run-z.jsonl"
    bad.write_text("{broken\n")
    report = apply(tmp_path)
    assert "unreadable" in report["problems"][0] and len(new_files(tmp_path)) == 1
    assert not list(bad.parent.glob(pv.VERSION + "*"))
    bad.unlink()
    real = pv._create

    def racing(directory, name, data):
        with (directory / "run-a.jsonl").open("a") as handle:
            handle.write("\n")
        return real(directory, name, data)

    monkeypatch.setattr(pv, "_create", racing)
    report = apply(tmp_path)
    assert report["datasets"][INDEX]["old_files_changed"] == 1 and "changed while" in report["problems"][0]


def test_an_existing_file_is_never_replaced(tmp_path):
    target = pv._create(tmp_path, "x.jsonl.gz", b"old")
    with pytest.raises(FileExistsError):
        pv._create(tmp_path, "x.jsonl.gz", b"new")
    assert target.read_bytes() == b"old" and list(tmp_path.iterdir()) == [target]


# -- readers ------------------------------------------------------------------------------------------------------
def taiex(root: Path, decision: str):
    return read_series(load_governed_observations(root)[0], INDEX, "close", decision_time=decision, entity=TAIEX_ENTITY)


def test_regime_reader_sees_index_history_from_publication_and_not_a_second_earlier(hosted_shape):
    """load_governed_observations: regime research (services/research/main.py) and the registry regime evaluator."""
    root, _ = hosted_shape
    now = "2027-01-01T00:00:00Z"
    old_now, old_digest = taiex(root, now), input_digest(load_governed_observations(root)[0], "2026-11-10", now)
    assert taiex(root, "2012-02-01T00:00:00Z").empty
    assert session_complete(load_governed_observations(root)[0], "2012-01-03")
    apply(root)
    observations = load_governed_observations(root)[0]
    history = taiex(root, "2012-02-01T00:00:00Z")
    assert len(history) == 15 and history.iloc[0] == 6952.21
    days = [d.date().isoformat() for d in history.index]
    for n, day in enumerate(days):
        assert len(taiex(root, f"{day}T06:29:59Z")) == n       # that day's close is still hidden
        assert len(taiex(root, f"{day}T06:30:00Z")) == n + 1
    assert session_complete(observations, "2012-01-03") is None
    # From the capture on the old version is the latest one: the current read and its digest do not move.
    assert taiex(root, now).equals(old_now) and input_digest(observations, "2026-11-10", now) == old_digest
    breadth = [o for o in observations if o["dataset"] == "tw_market_breadth_daily"]
    assert breadth and all(o["available_time"] > "2026-12" for o in breadth)


def test_candidate_pool_reader_never_serves_an_index_row_before_its_publication(hosted_shape):
    root, _ = hosted_shape
    apply(root)
    observed = feed._read_observations(feed._partitions(root, INDEX), INDEX)
    series = observed[f"close\x00{TAIEX_ENTITY}"]
    assert {o["event_time"] for o in series} >= {"2012-01-02", "2026-11-10"}
    # It reads normalized_row only, which has no available_time: 18:00 Taipei of the trade date, before and after.
    assert {o["available_time"][10:] for o in series} == {"T10:00:00Z"}


def flows(root: Path, decision: str) -> list[int]:
    """Values the catalogue serves per collector field, all symbols and days, at ``decision``."""
    observed = feed._read_observations(feed._partitions(root, T86), "tw_institutional_flows")
    fields = ("foreign_net_shares", "trust_net_shares", "dealer_net_shares")
    return [sum(len(read_feature_series(series, "tw_institutional_flows", field, decision_time=decision))
                for key, series in observed.items() if key.startswith(field + "\x00")) for field in fields]


def test_t86_rows_are_hidden_before_2000_taipei_and_visible_from_2000_after_the_correction(hosted_shape):
    root, _ = hosted_shape
    first, second = T86_DAYS
    late = "2026-11-11T11:59:59Z"  # one second before the capture time of the old version
    assert flows(root, late) == [0, 0, 0]
    now = flows(root, "2027-01-01T00:00:00Z")
    apply(root)
    assert flows(root, f"{first}T18:00:00+08:00") == flows(root, f"{first}T19:59:59+08:00") == [0, 0, 0]
    assert flows(root, f"{first}T20:00:00+08:00") == [1349, 1349, 1349]
    assert flows(root, f"{second}T19:59:59+08:00") == [1349, 1349, 1349]
    assert flows(root, f"{second}T20:00:00+08:00") == flows(root, late) == [2698, 2698, 2698]
    # With both versions stored a day still counts once, and the current read does not change.
    assert flows(root, "2027-01-01T00:00:00Z") == now == [2698, 2698, 2698]
    # The market-level series accepts only the official row format: it serves none of these rows.
    observations, notes = load_governed_observations(root)
    assert notes["tw_market_institutional_flows"]["rows"] == 0
    assert not [o for o in observations if "institutional" in o["dataset"]]


def test_candidate_pool_market_serves_corrected_t86_rows_from_2000_taipei_of_their_day(hosted_shape):
    """build_candidate_pool_market with symbols (PR #9184), read with the screen's own point-in-time rule."""
    from services.registry.factor_rule import _latest_visible_versions
    from services.registry.sector_features import market_with_sector_features

    root, _ = hosted_shape
    codes = sorted({r["metadata"]["normalized_row"]["symbol"] for p in feed._partitions(root, T86)
                    for r in feed._iter_normalized_rows(p)})[:feed.MAX_FLOW_SYMBOLS]
    symbols = [f"{code}.TW" for code in codes]
    for day in T86_DAYS:
        path = root / "normalized" / "tw_price_daily" / f"date={day}" / "run-p.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps({"dataset": "tw_price_daily", "metadata": {"normalized_row": {
            "date": day, "symbol_canonical": symbol, "close": 1000.0, "volume": 1,
            "available_time": f"{day}T06:30:00Z"}}}) + "\n" for symbol in symbols))
    inputs = [{"name": f"flow_{f}", "dataset": "tw_institutional_flows", "field": f}
              for f in ("foreign_net_shares", "trust_net_shares", "dealer_net_shares")]

    def market():
        feed._CACHE.clear()
        feed._FLOW_CACHE.clear()
        return feed.build_candidate_pool_market(root, inputs, symbols=symbols)["symbols"]

    def visible(served, decision: str) -> set[int]:
        return {len(_latest_visible_versions(served[s]["features"][i["name"]], availability_lag_days=0,
                                             decision_time=decision)) for s in symbols for i in inputs}

    old, now = market(), "2027-01-01T00:00:00Z"
    assert visible(old, "2026-11-11T11:59:59Z") == {0} and visible(old, now) == {2}
    apply(root)
    new = market()
    for n, day in enumerate(T86_DAYS):
        assert visible(new, f"{day}T19:59:59+08:00") == {n}
        assert visible(new, f"{day}T20:00:00+08:00") == {n + 1}
    # Both versions are stored: one row per day is served, with the old value and the corrected time.
    for symbol in symbols:
        for i in inputs:
            before, after = (m[symbol]["features"][i["name"]] for m in (old, new))
            assert [(r["event_time"], r["value"]) for r in after] == [(r["event_time"], r["value"]) for r in before]
            assert [r["available_time"] for r in after] == [f"{day}T12:00:00Z" for day in T86_DAYS]
    # The sector totals (services/registry/sector_features.py) are built from this market: same boundary.
    sector_inputs = [*inputs, {"name": "industry", "dataset": "tw_industry_classification", "field": "industry_code"},
                     {"name": "sector", "dataset": "tw_sector_flows", "field": "net_shares"}]
    industry = [{"event_time": "2024-11-11", "available_time": "2024-11-11T10:00:00Z", "value": 24}]

    def sector_days(served, decision: str) -> set[str]:
        given = {s: {**p, "features": {**p["features"], "industry": industry}} for s, p in served.items()}
        out = market_with_sector_features(given, sector_inputs, decision_time=decision)
        return {r["event_time"] for s in symbols for r in out[s]["features"]["sector"]}

    first, second = T86_DAYS
    assert sector_days(old, "2026-11-11T11:59:59Z") == set()
    assert sector_days(new, f"{first}T19:59:59+08:00") == set()
    assert sector_days(new, f"{first}T20:00:00+08:00") == sector_days(new, f"{second}T19:59:59+08:00") == {first}
    assert sector_days(new, f"{second}T20:00:00+08:00") == {second}
    with pytest.raises(feed.CandidatePoolMarketNeedsData, match="symbols"):  # what a caller without symbols gets
        feed.build_candidate_pool_market(root, inputs)


def test_flow_read_estimate_counts_uncompressed_bytes_of_the_builder_window(tmp_path, monkeypatch):
    monkeypatch.setattr(pv, "MAX_BARS_PER_SYMBOL", 2)
    monkeypatch.setattr(pv, "FLOW_READ_MS_PER_MB", 1e6)  # 1 ms per byte, so small files show
    for day in ("2025-01-02", "2025-01-03", "2025-01-04", "2025-01-06"):  # the 4th is a Saturday
        write(tmp_path, [line(T86, day, entity=s) for s in ("1101", "1102")])
    write(tmp_path, [line(INDEX, "2025-01-06")])
    dry = pv.publish(tmp_path, **RANGE)
    base = tmp_path / "normalized" / T86
    held = sum((base / f"date={d}" / "run-a.jsonl").stat().st_size for d in ("2025-01-03", "2025-01-06"))
    estimate = dry["t86_flow_read_estimate"]
    assert (estimate["window_from"], estimate["window_to"], estimate["window_partitions"]) == (
        "2025-01-03", "2025-01-06", 2)
    assert (estimate["files_now"], estimate["files_added"], estimate["uncompressed_bytes_now"]) == (2, 2, held)
    report = apply(tmp_path)
    assert report["t86_flow_read_estimate"] == estimate  # the write reports the numbers of its dry run
    assert pv.publish(tmp_path, **RANGE, datasets=[INDEX])["t86_flow_read_estimate"] is None
    for dataset in pv.DATASETS:
        block = report["datasets"][dataset]
        added = [p for p in new_files(tmp_path) if p.parent.parent.name == dataset]
        assert block["bytes_to_write"] == sum(p.stat().st_size for p in added)
        assert block["uncompressed_bytes_to_write"] == sum(len(gzip.decompress(p.read_bytes())) for p in added)
    extra = sum(len(gzip.decompress(p.read_bytes())) for d in ("2025-01-03", "2025-01-06")
                for p in (base / f"date={d}").glob(pv.VERSION + ".*"))
    assert estimate["uncompressed_bytes_added"] == extra
    assert estimate["seconds_after"] == pytest.approx((held + extra) / 1000, abs=0.06)
    second = pv.publish(tmp_path, **RANGE)["t86_flow_read_estimate"]  # the new files are in the window now
    assert (second["files_now"], second["files_added"]) == (4, 0)
    assert second["uncompressed_bytes_now"] == held + extra


def test_keyed_reader_mode_keeps_the_capture_time(hosted_shape, monkeypatch):
    root, _ = hosted_shape
    apply(root)
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "keyed")
    assert taiex(root, "2012-02-01T00:00:00Z").empty  # nothing keyed for the index: its rows have no index_code
    rows = [r for p in feed._partitions(root, T86) for r in feed._iter_normalized_rows(p)]
    assert len(rows) == 2698 and {r["metadata"]["available_time"] for r in rows} == {"2026-11-11T12:00:00Z"}


def test_depth_and_bundle_provenance_readers_are_unchanged(hosted_shape):
    root, results = hosted_shape

    def read():
        depth = measure_stored_history_depth(root)["datasets"]
        return ({d: {k: v for k, v in depth[d].items() if k != "row_count"} for d in pv.DATASETS},
                [[r.metadata["collector_market_bundle"] for r in collector_market_bundle_records(result, refs)]
                 for result, refs in results.values()])

    before = read()
    apply(root)
    assert read() == before


def test_a_dataset_version_published_before_stays_as_it_was(hosted_shape, tmp_path):
    from services.source_ingestion.research_store import publish as store_publish
    from services.source_ingestion.research_store.backends import LocalDirBackend
    from services.source_ingestion.research_store.verify import check_version_objects

    root, _ = hosted_shape
    backend = LocalDirBackend(tmp_path / "bucket")
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    first = store_publish.publish(root, backend, now=now)
    bucket = snapshot(tmp_path / "bucket")
    report = apply(root)
    second = store_publish.publish(root, backend, now=now.replace(hour=13))
    after = snapshot(tmp_path / "bucket")
    assert {k: after[k] for k in bucket} == bucket
    assert second.parent_version_id == first.version_id != second.version_id
    assert second.files - first.files == sum(d["files_written"] for d in report["datasets"].values())
    for version in (first.version_id, second.version_id):
        check_version_objects(backend, store_publish.DEFAULT_FAMILY, version)


def test_new_writer_rows_need_no_correction(tmp_path, monkeypatch):
    files = fixtures.regime_collector_files(tmp_path / "real")
    root = tmp_path / "store"
    for source in fixtures._REGIME_SOURCES:
        adapter, records = fixtures.pull_regime_records(files, tmp_path, monkeypatch, source)
        MarketDataStorageWriter(root).write_run(
            result=SimpleNamespace(records=list(records), run=SimpleNamespace(ingest_run_id=f"run-{source}")),
            connector=adapter.connector())
    report = pv.publish(root, **RANGE)["datasets"][INDEX]
    assert (report["rows_examined"], report["rows_already_correct"], report["bytes_to_write"]) == (71, 71, 0)
