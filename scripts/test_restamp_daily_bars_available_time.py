"""SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210: one-time restamp of capture-stamped daily prices."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")

from scripts import restamp_daily_bars_available_time as rs
from services.source_ingestion import daily_bars_store as dbs
from services.source_ingestion.daily_bars_store import DailyBarsStore

DAYS = ("2025-01-02", "2025-01-03", "2025-01-06")
CAPTURE = "2026-11-11T08:49:58Z"
TPEX_CAPTURE = "2026-11-11T10:59:10Z"
_SOURCES = {"TWSE": ("collector-tw-twse-price-history", "MI_INDEX", CAPTURE),
            "TPEX": ("collector-tw-tpex-price-history", "dailyQuotes", TPEX_CAPTURE)}


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def collector_line(symbol: str, day: str, close: float, *, exchange: str = "TWSE", capture: str | None = None,
                   publication: str | None = "", new_format: bool = False) -> dict:
    """One retained run file line as the collector connector wrote it. ``new_format``: written after this change
    (available_time is the publication, the capture time has its own field)."""
    source, upstream, default_capture = _SOURCES[exchange]
    capture = capture or default_capture
    publication = f"{day}T06:30:00Z" if publication == "" else publication
    row = {"symbol": symbol, "symbol_canonical": f"{symbol}.{exchange}", "market": "TW", "exchange": exchange,
           "dataset": "tw_price_daily", "trade_date": day, "upstream_endpoint": upstream, "open": close,
           "high": close + 1, "low": close - 1, "close": close, "volume_shares": 1000,
           "turnover_twd": int(close * 1000), "trading_status": "traded"}
    metadata = {"event_time": publication, "available_time": publication if new_format else capture,
                "trade_date": day, "dataset": "tw_price_daily", "exchange": exchange,
                "collector": {"source_id": source, "bundle_sha256": "a" * 64, "bundle_status": "complete"},
                "normalized_row": row}
    if new_format:
        metadata["collector_capture_time"] = capture
    return {"source_id": f"collector:{source}:{symbol}-{day}:{capture}", "metadata": metadata}


def write_run_file(root: Path, lines: list[dict], *, name: str = "run-a", write_date: str = "2026-11-11") -> None:
    directory = root / "normalized" / "tw_price_daily" / f"date={write_date}"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def legacy_store(root: Path, lines: list[dict]) -> DailyBarsStore:
    """The store as it is today: every row's available_time is the run file's own ``available_time``."""
    store = DailyBarsStore(root)
    by_day: dict[str, list[dict]] = {}
    for line in lines:
        rows, rejected, _ = store.extract_rows(
            [dbs_record(line)], ingest_run_id="legacy", default_market="TW")
        assert rows and not rejected, rejected
        for row in rows:
            row["available_time"] = utc(line["metadata"]["available_time"])
            row["content_hash"] = dbs._row_hash(row)
            by_day.setdefault(row["trade_date"], []).append(row)
    for day, rows in sorted(by_day.items()):
        store.write_day(day, rows, ingest_run_id="legacy")
    return store


def dbs_record(line: dict):
    from scripts.backfill_daily_bars import _Rec

    return _Rec(metadata=line["metadata"], source_id=line["source_id"])


def stored(store: DailyBarsStore, day: str) -> dict[str, dict]:
    return {row["symbol"]: row for row in store._read_day_rows(store.read_manifest(day)).values()}


def snapshot(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.name != ".lock"}


def two_venue_lines() -> list[dict]:
    lines = []
    for i, day in enumerate(DAYS):
        lines.append(collector_line("2330", day, 100.0 + i))
        lines.append(collector_line("6488", day, 400.0 + i, exchange="TPEX"))
    return lines


def run(root: Path, **kw) -> dict:
    kw.setdefault("date_from", DAYS[0])
    kw.setdefault("date_to", DAYS[-1])
    return rs.restamp(root, **kw)


def test_dry_run_is_the_default_and_writes_nothing(tmp_path):
    lines = two_venue_lines()
    legacy_store(tmp_path, lines)
    write_run_file(tmp_path, lines)
    before = snapshot(tmp_path)
    report = run(tmp_path)
    assert snapshot(tmp_path) == before and report["apply"] is False and report["rows_changed"] == 0
    total = report["total"]
    assert (total["days"], total["days_to_change"], total["rows_examined"], total["rows_to_change"]) == (3, 3, 6, 6)
    assert total["old_available_time"] == ["2026-11-11T08:49:58+00:00", "2026-11-11T10:59:10+00:00"]
    assert total["new_available_time"] == ["2025-01-02T06:30:00+00:00", "2025-01-06T06:30:00+00:00"]
    for venue in ("TWSE", "TPEx"):
        block = report["venues"][venue]
        assert (block["days"], block["rows_examined"], block["rows_to_change"]) == (3, 3, 3)
        assert block["bytes_to_write"] > 0
    assert total["bytes_to_write"] >= report["max_day_bytes_to_write"] > 0
    assert report["peak_rss_mb"] > 0 and report["elapsed_seconds"] >= 0


def test_apply_changes_only_available_time_and_a_second_run_writes_nothing(tmp_path):
    lines = two_venue_lines() + [collector_line("2330", "2025-01-07", 103.0)]  # outside --to
    store = legacy_store(tmp_path, lines)
    write_run_file(tmp_path, lines)
    before = {d: stored(store, d) for d in (*DAYS, "2025-01-07")}
    manifests = {d: store.read_manifest(d) for d in (*DAYS, "2025-01-07")}
    report = run(tmp_path, apply=True)
    assert report["rows_changed"] == 6 and report["mismatches"] == []
    for day in DAYS:
        for symbol, row in stored(store, day).items():
            assert row["available_time"] == utc(f"{day}T06:30:00Z")
            old = before[day][symbol]
            assert {k: v for k, v in row.items() if k not in ("available_time", "content_hash")} == \
                {k: v for k, v in old.items() if k not in ("available_time", "content_hash")}
        manifest = store.read_manifest(day)
        assert manifest["generation"] == manifests[day]["generation"] + 1
        assert manifest["content_digest"] != manifests[day]["content_digest"]
        assert dbs.valid_day_survivorship_evidence(
            manifest, lineage_path=store.lineage_dir / f"date={day}.json") is not None
        assert manifest["lineage_captures"] == manifests[day]["lineage_captures"]
        assert store.verify_day(day)["verified"]
        on_disk = {p for p in store.bars_dir.glob(f"market=*/date={day}/*")}
        assert on_disk == {store.bars_dir / e["path"] for e in manifest["files"]}  # old generation removed
    assert store.read_manifest("2025-01-07") == manifests["2025-01-07"]
    after = snapshot(tmp_path)
    second = run(tmp_path, apply=True)
    assert snapshot(tmp_path) == after
    assert second["rows_changed"] == 0 and second["total"]["rows_to_change"] == 0
    assert second["total"]["rows_already_correct"] == 6 and second["total"]["bytes_to_write"] == 0


@pytest.mark.parametrize("step", ["after_temp_write", "after_lineage", "before_manifest_rename",
                                  "after_manifest_rename"])
def test_an_interrupted_apply_resumes(tmp_path, step):
    lines = two_venue_lines()
    legacy_store(tmp_path, lines)
    write_run_file(tmp_path, lines)
    published = []

    def die_on_second_day(name):
        if name == "after_manifest_rename":
            published.append(name)
        if name == step and len(published) == (2 if step == "after_manifest_rename" else 1):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, apply=True, store=DailyBarsStore(tmp_path, fault=die_on_second_day))
    report = run(tmp_path, apply=True)
    assert report["mismatches"] == []
    store = DailyBarsStore(tmp_path)
    for day in DAYS:
        assert {r["available_time"] for r in stored(store, day).values()} == {utc(f"{day}T06:30:00Z")}
        manifest = store.read_manifest(day)
        assert store.verify_day(day)["verified"]
        assert {p for p in store.bars_dir.glob(f"market=*/date={day}/*")} == \
            {store.bars_dir / e["path"] for e in manifest["files"]}
    assert run(tmp_path)["total"]["rows_to_change"] == 0


def test_rows_it_cannot_prove_are_counted_and_left_alone(tmp_path):
    day = DAYS[0]
    change = collector_line("1101", day, 10.0)
    no_copy = collector_line("1102", day, 11.0)
    conflict = collector_line("1103", day, 12.0)
    bad_publication = collector_line("1104", day, 13.0, publication="2026-11-11T06:30:00Z")  # another date
    before_close = collector_line("1105", day, 14.0, publication=f"{day}T05:00:00Z")
    official = collector_line("1106", day, 15.0)
    official["metadata"] = {"market": "TW", "available_time": f"{day}T14:30:00+08:00",
                            "normalized_row": official["metadata"]["normalized_row"]}
    other_capture = collector_line("1107", day, 16.0)
    store = legacy_store(tmp_path, [change, no_copy, conflict, bad_publication, before_close, official, other_capture])
    write_run_file(tmp_path, [
        change, collector_line("1103", day, 99.0), bad_publication, before_close,
        collector_line("1107", day, 16.0, capture="2026-11-20T01:00:00Z"),  # same prices, captured another time
    ])
    before = stored(store, day)
    report = run(tmp_path, date_to=day, apply=True)
    total = report["total"]
    assert total["rows_examined"] == 7 and total["rows_to_change"] == report["rows_changed"] == 1
    assert total["rows_already_correct"] == 1  # the official row
    assert total["rows_without_retained_copy"] == 2  # 1102, 1107
    assert total["price_conflicts"] == 1  # 1103
    assert total["rows_without_valid_publication"] == 2  # 1104, 1105
    after = stored(store, day)
    assert after["1101.TWSE"]["available_time"] == utc(f"{day}T06:30:00Z")
    assert {s: r for s, r in after.items() if s != "1101.TWSE"} == \
        {s: r for s, r in before.items() if s != "1101.TWSE"}


def test_same_day_capture_before_the_publish_label_is_already_correct(tmp_path):
    day = DAYS[0]
    line = collector_line("2330", day, 100.0, capture=f"{day}T05:45:00Z", publication=f"{day}T05:45:00Z")
    legacy_store(tmp_path, [line])
    write_run_file(tmp_path, [line], write_date=day)
    total = run(tmp_path, date_to=day)["total"]
    assert total["rows_already_correct"] == 1 and total["rows_to_change"] == 0


def test_dates_are_required_and_checked(tmp_path, capsys):
    with pytest.raises(SystemExit):
        rs.main(["--root", str(tmp_path)])
    assert rs.main(["--root", str(tmp_path), "--from", DAYS[1], "--to", DAYS[0]]) == 2


def test_command_line_dry_run_then_apply(tmp_path, capsys):
    lines = two_venue_lines()
    store = legacy_store(tmp_path, lines)
    write_run_file(tmp_path, lines)
    args = ["--root", str(tmp_path), "--from", DAYS[0], "--to", DAYS[-1]]
    assert rs.main(args) == 0
    assert json.loads(capsys.readouterr().out)["total"]["rows_to_change"] == 6
    assert stored(store, DAYS[0])["2330.TWSE"]["available_time"] == utc(CAPTURE)
    report = tmp_path / "out" / "report.json"
    assert rs.main([*args, "--apply", "--report", str(report)]) == 0
    assert json.loads(report.read_text())["rows_changed"] == 6
