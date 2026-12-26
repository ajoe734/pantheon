"""Fixtures are written by the production writers (DailyBarsStore, LatestMarketSnapshotStore in dual mode),
then damaged; the replay must see each damage and must leave the source tree untouched."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")

from acceptance import market_data_history_replay as replay
from scripts.backfill_daily_bars import _Rec
from services.source_ingestion.connectors.base import SourceRecord
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.daily_bars_reader import DailyBarsReader
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
from services.source_ingestion.security_listing import ListingState

DAYS = ("2026-11-10", "2026-11-11", "2026-11-12")
SYMBOLS = ("2317.TWSE", "2330.TWSE")


def _row(symbol: str, day: str, close: float = 100.0) -> dict:
    return {"source_id": "official-fixture", "metadata": {"normalized_row": {
        "symbol": symbol, "trade_date": day, "market": "TW", "open": close, "high": close, "low": close,
        "close": close, "volume": 1000.0}}}


def _write_run_file(root: Path, day: str, rows: list[dict], name: str = "run.jsonl") -> Path:
    path = root / "normalized" / "tw_price_daily" / f"date={day}" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _publish(root: Path, rows: list[dict]) -> None:
    DailyBarsStore(root).write_records(
        [_Rec(metadata=r["metadata"], source_id=r["source_id"]) for r in rows],
        ingest_run_id="fixture", default_market="TW")


def build_market_root(root: Path) -> Path:
    for day in DAYS:
        rows = [_row(s, day) for s in SYMBOLS]
        _write_run_file(root, day, rows)
        _publish(root, rows)
    return root


def build_snapshot(directory: Path, *, days: int = 70) -> tuple[Path, Path]:
    journal = directory / "snapshot.jsonl"
    store = LatestMarketSnapshotStore(journal, store_mode="dual")
    records = []
    for symbol in SYMBOLS:
        for offset in range(days):
            day = date(2026, 8, 1) + timedelta(days=offset)
            records.append(SourceRecord(
                source_id="official-fixture", connector_id="replay-fixture", source_type="market",
                title="fixture", content_ref=f"fixture://{symbol}/{day}",
                metadata={"symbol": symbol, "event_time": f"{day}T05:30:00Z", "close": 100.0 + offset,
                          "market": "TW", "dataset": "tw_price_daily"},
                created_at=f"{day}T08:00:00Z"))
    store.append_normalized_records(records, ingest_run_id="fixture", observed_at="2026-10-10T08:00:00Z")
    store._backend.close()
    return journal, Path(f"{journal}.current.sqlite3")


def tree(root: Path) -> dict[str, tuple[int, int, bytes]]:
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns, p.read_bytes())
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_daily_bars_parity_passes_and_writes_nothing(tmp_path: Path) -> None:
    root = build_market_root(tmp_path / "store")
    before = tree(root)

    report = replay.check_daily_bars(root)

    assert report["status"] == replay.PASSED
    assert (report["compared_days"], report["expected_rows"], report["stored_rows"]) == (3, 6, 6)
    assert report["findings"] == {}
    assert tree(root) == before


def test_daily_bars_missing_different_and_extra_rows(tmp_path: Path) -> None:
    root = build_market_root(tmp_path / "store")
    first, second, third = DAYS
    # a row only normalized holds, a changed close, a row only daily_bars holds, and a day never stored
    _write_run_file(root, first, [_row("2454.TWSE", first)], "extra.jsonl")
    _write_run_file(root, second, [_row(SYMBOLS[0], second), _row(SYMBOLS[1], second, 101.0)])
    _write_run_file(root, third, [_row(SYMBOLS[0], third)])
    _write_run_file(root, "2026-11-13", [_row(SYMBOLS[0], "2026-11-13")])

    report = replay.check_daily_bars(root)

    assert report["status"] == replay.FAILED
    assert report["findings"] == {"different_rows": 1, "extra_in_daily_bars": 1,
                                  "missing_days": 1, "missing_in_daily_bars": 2}
    assert report["samples"]["different_rows"] == [f"{second} TW:2330.TWSE open,high,low,close"]
    assert sorted(report["days_with_findings"]) == [*DAYS, "2026-11-13"]


def test_daily_bars_duplicate_copies(tmp_path: Path) -> None:
    root = build_market_root(tmp_path / "store")
    _write_run_file(root, DAYS[0], [_row(SYMBOLS[0], DAYS[0])], "again.jsonl")
    identical = replay.check_daily_bars(root)
    assert (identical["status"], identical["duplicate_normalized_rows"]) == (replay.PASSED, 1)

    _write_run_file(root, DAYS[1], [_row(SYMBOLS[0], DAYS[1], 105.0)], "other-price.jsonl")
    disagreeing = replay.check_daily_bars(root)
    assert disagreeing["findings"] == {"conflicting_normalized_keys": 1}
    assert disagreeing["status"] == replay.FAILED


def test_daily_bars_duplicate_stored_key_and_damaged_file(tmp_path: Path) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    pa = pytest.importorskip("pyarrow")
    root = build_market_root(tmp_path / "store")
    manifest_path = root / "daily_bars" / "_manifest" / f"date={DAYS[0]}.json"
    manifest = json.loads(manifest_path.read_text())
    entry = manifest["files"][0]
    part = root / "daily_bars" / entry["path"]
    table = pq.ParquetFile(part).read()
    pq.write_table(pa.concat_tables([table, table.slice(0, 1)]), part)
    entry["bytes"], entry["sha256"] = part.stat().st_size, replay.file_sha256(part)
    manifest_path.write_text(json.dumps(manifest))
    other = json.loads((root / "daily_bars" / "_manifest" / f"date={DAYS[1]}.json").read_text())
    (root / "daily_bars" / other["files"][0]["path"]).unlink()

    report = replay.check_daily_bars(root)

    assert report["findings"]["duplicate_daily_bars_keys"] == 1
    assert report["findings"]["unreadable_files"] == 1
    assert report["findings"]["missing_in_daily_bars"] == 2


def _swap_files(root: Path, into: str, source: str) -> None:
    """The manifest of ``into`` keeps its date but names the files of ``source`` (same prices on both days)."""
    directory = root / "daily_bars" / "_manifest"
    manifest = json.loads((directory / f"date={into}.json").read_text())
    other = json.loads((directory / f"date={source}.json").read_text())
    manifest["files"] = other["files"]
    (directory / f"date={into}.json").write_text(json.dumps(manifest))


def test_daily_bars_manifest_naming_another_dates_files_fails(tmp_path: Path, capsys) -> None:
    root = build_market_root(tmp_path / "store")
    _swap_files(root, DAYS[0], DAYS[1])

    code = replay.main(["--market-data-root", str(root)])

    report = json.loads(capsys.readouterr().out)["daily_bars"]
    assert (code, report["status"]) == (1, replay.FAILED)
    assert report["findings"] == {"duplicate_daily_bars_keys": 2, "extra_in_daily_bars": 2,
                                  "missing_in_daily_bars": 2, "partition_date_mismatch": 2}
    assert report["samples"]["missing_in_daily_bars"] == [f"{DAYS[0]} TW:{s}" for s in SYMBOLS]


def test_daily_bars_wrong_date_is_seen_without_run_files_and_outside_the_window(tmp_path: Path) -> None:
    root = build_market_root(tmp_path / "store")
    _swap_files(root, DAYS[0], DAYS[1])
    (root / "normalized" / "tw_price_daily" / f"date={DAYS[0]}" / "run.jsonl").unlink()

    for report in (replay.check_daily_bars(root), replay.check_daily_bars(root, end=DAYS[0])):
        assert report["status"] == replay.FAILED
        assert report["findings"]["partition_date_mismatch"] == 2


def test_daily_bars_without_run_files_is_not_a_pass(tmp_path: Path) -> None:
    root = tmp_path / "store"
    _publish(root, [_row(SYMBOLS[0], DAYS[0])])

    report = replay.check_daily_bars(root)

    assert report["status"] == replay.INCONCLUSIVE
    assert report["unverifiable_days_without_run_files"] == 1


WARRANT = "012345.TWSE"
BASIS = "2026-11-16"


def _listing(path: Path, last_success_date: str | None) -> Path:
    """Both shares and no warrant; ``None`` is the empty state a failed first refresh leaves."""
    registry = {s.split(".")[0]: {"venue": "TWSE", "first_seen": last_success_date}
                for s in SYMBOLS} if last_success_date else {}
    ListingState(ordinary_share_registry=registry, last_success_date=last_success_date).save(path)
    return path


@pytest.mark.parametrize("listed_on", [None, "2026-11-02"])
def test_unusable_listing_removes_no_expected_row(tmp_path: Path, capsys, listed_on) -> None:
    root = build_market_root(tmp_path / "store")
    listing = _listing(tmp_path / "listing.jsonl", listed_on)
    args = ["--market-data-root", str(root), "--listing-state", str(listing), "--today", BASIS]

    assert replay.main(args) == 2  # even with equal rows: the list asked for cannot be used
    capsys.readouterr()

    _write_run_file(root, DAYS[0], [_row(WARRANT, DAYS[0])], "extra.jsonl")
    code = replay.main(args)

    report = json.loads(capsys.readouterr().out)["daily_bars"]
    assert (code, report["status"]) == (2, replay.INCONCLUSIVE)
    assert (report["listing_status"], report["listing_state_used"]) == ("listing_unavailable", False)
    assert (report["expected_rows"], report["findings"]) == (7, {"missing_in_daily_bars": 1})

    _write_run_file(root, DAYS[1], [_row(SYMBOLS[0], DAYS[1])])  # a stored row nothing explains still fails
    assert replay.main(args) == 1


def test_day_with_only_expired_warrants_is_not_missing(tmp_path: Path) -> None:
    root = build_market_root(tmp_path / "store")
    listing = _listing(tmp_path / "listing.jsonl", BASIS)
    _write_run_file(root, "2026-11-13", [_row(WARRANT, "2026-11-13")])

    report = replay.check_daily_bars(root, listing_state=listing, today=BASIS)

    assert (report["status"], report["findings"]) == (replay.PASSED, {})
    assert (report["expected_rows"], report["stored_rows"], report["listing_state_used"]) == (6, 6, True)

    _write_run_file(root, "2026-11-13", [_row(SYMBOLS[0], "2026-11-13")], "share.jsonl")
    missing = replay.check_daily_bars(root, listing_state=listing, today=BASIS)
    assert missing["findings"] == {"missing_days": 1, "missing_in_daily_bars": 1}


def test_listing_state_needs_the_basis_date(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        replay.main(["--market-data-root", str(tmp_path), "--listing-state", str(tmp_path / "l")])
    assert stopped.value.code == 2


@pytest.mark.parametrize("change", [{"kind": "status_only"}, {"min_symbol": "2330.TWSE"}, {"max_symbol": "2317.TWSE"}])
def test_manifest_entry_that_hides_rows_from_the_reader_fails(tmp_path: Path, change) -> None:
    root = build_market_root(tmp_path / "store")
    path = root / "daily_bars" / "_manifest" / f"date={DAYS[0]}.json"
    manifest = json.loads(path.read_text())
    manifest["files"][0].update(change)
    path.write_text(json.dumps(manifest))
    hidden_from = SYMBOLS[1] if "max_symbol" in change else SYMBOLS[0]
    assert len(DailyBarsReader(root).read_range(hidden_from, DAYS[0], DAYS[-1])) == 2  # the reader loses a day

    report = replay.check_daily_bars(root)

    assert (report["status"], report["findings"]) == (replay.FAILED, {"manifest_entry_mismatch": 1})


def test_not_traded_rows_are_read_from_marked_files_only(tmp_path: Path) -> None:
    root = build_market_root(tmp_path / "store")
    row = {"source_id": "official-fixture", "metadata": {"normalized_row": {
        "symbol": "2454.TWSE", "trade_date": DAYS[0], "market": "TW", "trading_status": "not_traded"}}}
    _write_run_file(root, DAYS[0], [row], "halted.jsonl")
    _publish(root, [row])
    assert replay.check_daily_bars(root)["status"] == replay.PASSED

    path = root / "daily_bars" / "_manifest" / f"date={DAYS[0]}.json"
    manifest = json.loads(path.read_text())
    marked = [e for e in manifest["files"] if e.pop("kind", None)]
    path.write_text(json.dumps(manifest))

    assert len(marked) == 1
    assert replay.check_daily_bars(root)["findings"] == {"manifest_entry_mismatch": 1}


def test_snapshot_parity_over_60_closes_and_writes_nothing(tmp_path: Path) -> None:
    journal, database = build_snapshot(tmp_path)
    before = tree(tmp_path)

    report = replay.check_snapshot(journal)

    assert report["status"] == replay.PASSED, report
    assert (report["journal_daily_symbols"], report["sqlite_daily_symbols"]) == (2, 2)
    assert report["compared_closes"] == 120  # 70 days written, 60 kept
    assert report["over_limit"] == {}
    assert tree(tmp_path) == before


def test_snapshot_sees_rows_still_only_in_the_wal(tmp_path: Path) -> None:
    journal, database = build_snapshot(tmp_path)
    with closing(sqlite3.connect(database, isolation_level=None)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("DELETE FROM snapshot_current WHERE symbol=?", (SYMBOLS[0],))
        assert Path(f"{database}-wal").stat().st_size > 0
        before = tree(tmp_path)

        report = replay.check_snapshot(journal)

        assert report["findings"] == {"missing_in_sqlite": 1}
        assert tree(tmp_path) == before


def test_snapshot_different_missing_and_extra_records(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    journal, _ = build_snapshot(tmp_path / "a")
    _, older = build_snapshot(tmp_path / "b", days=69)  # the same symbols, one close behind

    different = replay.check_snapshot(journal, older)
    assert different["status"] == replay.FAILED
    assert different["findings"] == {"different_close_windows": 2}

    with closing(sqlite3.connect(older, isolation_level=None)) as conn:
        conn.execute("UPDATE snapshot_current SET symbol='9999.TWSE' WHERE symbol=?", (SYMBOLS[0],))
    renamed = replay.check_snapshot(journal, older)
    assert renamed["findings"]["missing_in_sqlite"] == 1
    assert renamed["findings"]["unreadable_sqlite_records"] == 1  # the record does not match its new key


@pytest.mark.parametrize("name", ["record_bytes", "live_bytes", "journal_bytes"])
def test_snapshot_over_a_byte_limit_fails(tmp_path: Path, name: str) -> None:
    journal, _ = build_snapshot(tmp_path)

    report = replay.check_snapshot(journal, limits={**replay.LIMITS, name: 1})

    assert report["status"] == replay.FAILED
    assert list(report["over_limit"]) == [name]
    assert report["findings"] == {}


def _pad_database(database: Path) -> None:
    """A large file with almost no live record bytes: free pages left by a dropped table."""
    with closing(sqlite3.connect(database, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE padding(body BLOB)")
        conn.execute("INSERT INTO padding VALUES (zeroblob(9437184))")
        conn.execute("DROP TABLE padding")


def test_large_database_with_few_live_bytes_fails_like_the_production_alarm(tmp_path: Path) -> None:
    journal, database = build_snapshot(tmp_path)
    _pad_database(database)
    store = LatestMarketSnapshotStore(journal, store_mode="dual")
    alarms = store.snapshot_current_stats()["budget_alarms"]
    store._backend.close()
    assert alarms == ["snapshot_file_over_1_3x_live"]

    report = replay.check_snapshot(journal)

    assert report["status"] == replay.FAILED
    assert list(report["over_limit"]) == ["file_to_live_ratio"]
    assert report["findings"] == {}


@pytest.mark.parametrize("database_bytes, live, failed", [
    (8 * 1024 * 1024, 1024, False),  # not above the size threshold
    (13_000_000, 10_000_000, False),  # exactly 1.3x
    (13_000_001, 10_000_000, True),  # compared unrounded
])
def test_database_ratio_thresholds(tmp_path: Path, monkeypatch, database_bytes, live, failed) -> None:
    rows = [("2330.TWSE", "other", "", b"x" * live, "")]
    sizes = {"journal": 0, "database": database_bytes, "wal": 0}
    monkeypatch.setattr(replay, "_read_snapshot_sources", lambda *paths: ({}, rows, sizes))

    report = replay.check_snapshot(tmp_path / "j", limits={**replay.LIMITS, "record_bytes": 10**9})

    assert ("file_to_live_ratio" in report["over_limit"]) is failed


def test_wal_is_bounded_on_its_own_and_not_added_to_the_database(tmp_path: Path) -> None:
    journal, database = build_snapshot(tmp_path)
    with closing(sqlite3.connect(database, isolation_level=None)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE padding(body BLOB)")
        writer.execute("INSERT INTO padding VALUES (zeroblob(9437184))")

        report = replay.check_snapshot(journal)
        assert report["status"] == replay.PASSED, report  # a large WAL is not a large database
        assert report["bytes"]["wal_bytes"] > 8 * 1024 * 1024
        assert report["bytes"]["file_to_live_ratio"] is None

        bounded = replay.check_snapshot(journal, limits={**replay.LIMITS, "wal_bytes": 8 * 1024 * 1024})
        assert bounded["status"] == replay.FAILED
        assert list(bounded["over_limit"]) == ["wal_bytes"]


def test_missing_database_is_inconclusive_and_not_created(tmp_path: Path, capsys) -> None:
    journal, database = build_snapshot(tmp_path)
    database.unlink()

    code = replay.main(["--journal", str(journal)])

    report = json.loads(capsys.readouterr().out)
    assert (code, report["status"]) == (2, replay.INCONCLUSIVE)
    assert not database.exists()


def test_a_source_that_keeps_changing_is_inconclusive(tmp_path: Path, monkeypatch) -> None:
    journal, _ = build_snapshot(tmp_path)
    original = replay.shutil.copyfile

    def copy_while_appending(source, target):
        with journal.open("ab") as handle:
            handle.write(b"partial")
        return original(source, target)

    monkeypatch.setattr(replay.shutil, "copyfile", copy_while_appending)

    with pytest.raises(replay.SourceChanged):
        replay.check_snapshot(journal)


def test_cli_reports_both_checks_and_exit_code(tmp_path: Path, capsys) -> None:
    root = build_market_root(tmp_path / "store")
    journal, _ = build_snapshot(tmp_path)
    args = ["--market-data-root", str(root), "--journal", str(journal)]

    assert replay.main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == replay.PASSED

    _write_run_file(root, DAYS[0], [_row("2454.TWSE", DAYS[0])], "extra.jsonl")
    assert replay.main(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert (report["daily_bars"]["status"], report["snapshot_current"]["status"]) == ("failed", "passed")
