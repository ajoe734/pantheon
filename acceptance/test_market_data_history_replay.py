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
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore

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


def test_daily_bars_without_run_files_is_not_a_pass(tmp_path: Path) -> None:
    root = tmp_path / "store"
    _publish(root, [_row(SYMBOLS[0], DAYS[0])])

    report = replay.check_daily_bars(root)

    assert report["status"] == replay.INCONCLUSIVE
    assert report["unverifiable_days_without_run_files"] == 1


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
