"""COLLECTOR-UNCHANGED-DAY-NO-DUPLICATE-BUNDLE: an unchanged trade day is stored once.

Offline only. The rows are synthetic: these tests prove the rule, they measure nothing about the host.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from collector_stack.bundle import (
    BundleWriter,
    CollectedItem,
    pack_bundle,
    utc_iso,
    verify_bundle_directory,
)
from collector_stack.config import load_collector_config
from collector_stack.state import CollectorStateError

SOURCE = "collector-tw-tpex-price-history"
START = datetime(2026, 12, 29, 6, 40, tzinfo=timezone.utc)
DAY = "2026-12-29"


def _items(at, *, day=DAY, closes=("10", "20", "30")):
    return [CollectedItem(item_id=f"row-{day}-{n}", url="https://example.test/q", fetched_at=utc_iso(at),
                          published_at=None, text=None, lang="zh-TW", hashed_author=None,
                          raw_bytes=json.dumps([day, n, close]).encode(), raw_extension="json",
                          extra_fields={"trade_date": day})
            for n, close in enumerate(closes)]


def _writer(root):
    config = load_collector_config(env={})
    return BundleWriter(root, policies=config.sources), config.sources[SOURCE]


def _write(writer, policy, run_id, hours, items=None, **kw):
    at = START + timedelta(hours=hours)
    return writer.write_bundle(policy=policy, run_id=run_id, items=_items(at) if items is None else items,
                               started_at=at, finished_at=at, **kw)


def _raw_inodes(root):
    return {p.stat().st_ino for p in (root / "bundles").rglob("raw/*")}


def _runs(root):
    index = json.loads((root / "bundles/index.json").read_text())
    return [e["run_id"] for e in index["bundles"]]


def test_five_runs_of_one_day_keep_only_the_distinct_contents(tmp_path):
    writer, policy = _writer(tmp_path)
    provisional, official = ("10", "20", "30"), ("10", "20", "31")
    for n, closes in enumerate((provisional, provisional, official, official, official)):
        _write(writer, policy, f"run{n}", n, _items(START + timedelta(hours=n), closes=closes))

    assert _runs(tmp_path) == ["run0", "run2"]
    assert len(_raw_inodes(tmp_path)) == 4  # three rows, plus the one row that changed
    for manifest in (tmp_path / "bundles").rglob("manifest.json"):
        verify_bundle_directory(manifest.parent)
    kept = writer.state_store.kept_bundles(SOURCE)[DAY]
    assert kept["run_id"] == "run2" and kept["checked_run_count"] == 2
    assert kept["checked_at"] == utc_iso(START + timedelta(hours=4))


def test_skipped_run_returns_the_kept_bundle_and_status_keeps_naming_it(tmp_path):
    writer, policy = _writer(tmp_path)
    first = _write(writer, policy, "first", 0)
    again = _write(writer, policy, "again", 4)

    assert again.run_id == "first" and again.manifest == first.manifest
    assert not (tmp_path / "bundles" / SOURCE / DAY / "again").exists()
    for name in ("status.json", "bundles/status.json"):
        status = json.loads((tmp_path / name).read_text())
        entry = status["sources"][SOURCE]
        assert (entry["status"], entry["last_run_id"], entry["last_run_at"]) == (
            "complete", "first", first.manifest["finished_at"])
        assert status["updated_at"] == utc_iso(START + timedelta(hours=4))


def test_aged_bundle_is_republished_without_new_raw_files(tmp_path):
    writer, policy = _writer(tmp_path)
    _write(writer, policy, "friday", 0)
    before = _raw_inodes(tmp_path)
    saturday = _write(writer, policy, "saturday", 24)

    assert _runs(tmp_path) == ["friday", "saturday"] and saturday.run_id == "saturday"
    assert _raw_inodes(tmp_path) == before
    verify_bundle_directory(saturday.bundle_dir)
    # Packing and verifying the older copy leaves the newer one readable.
    pack_bundle(tmp_path / "bundles" / SOURCE / DAY / "friday")
    verify_bundle_directory(saturday.bundle_dir)


def test_packed_kept_bundle_is_not_linked_and_raw_files_are_written_again(tmp_path):
    writer, policy = _writer(tmp_path)
    friday = _write(writer, policy, "friday", 0)
    pack_bundle(friday.bundle_dir)
    verify_bundle_directory(_write(writer, policy, "saturday", 24).bundle_dir)


def test_multi_day_run_adds_raw_files_for_the_new_day_only(tmp_path):
    writer, policy = _writer(tmp_path)
    _write(writer, policy, "one", 0)
    both = _items(START, day=DAY) + _items(START, day="2026-12-30", closes=("11",))
    second = _write(writer, policy, "two", 1, both)

    assert second.run_id == "two" and len(second.manifest["items"]) == 4
    assert len(_raw_inodes(tmp_path)) == 4
    verify_bundle_directory(second.bundle_dir)
    # Each day alone now matches what "two" holds.
    assert _write(writer, policy, "three", 2, _items(START, day="2026-12-30", closes=("11",))).run_id == "two"


def test_run_after_a_partial_bundle_writes_so_status_recovers(tmp_path):
    writer, policy = _writer(tmp_path)
    _write(writer, policy, "good", 0)
    _write(writer, policy, "failed", 1, [], status="partial", reason="fetch_failed")
    assert _write(writer, policy, "retry", 2).run_id == "retry"


def test_missing_kept_bundle_is_written_again(tmp_path):
    writer, policy = _writer(tmp_path)
    first = _write(writer, policy, "first", 0)
    first.manifest_path.unlink()
    assert _write(writer, policy, "second", 1).run_id == "second"


def test_items_without_a_trade_date_are_always_written(tmp_path):
    writer, policy = _writer(tmp_path)
    items = _items(START)
    items.append(CollectedItem(item_id="news", url="https://example.test/n", fetched_at=utc_iso(START),
                               published_at=None, text="n", lang="zh-TW", hashed_author=None, raw_bytes=b"n"))
    for n in range(2):
        _write(writer, policy, f"run{n}", n, items)
    assert _runs(tmp_path) == ["run0", "run1"]
    assert writer.state_store.kept_bundles(SOURCE) == {}


def test_remembered_trade_dates_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr("collector_stack.state.KEPT_TRADE_DATE_LIMIT", 2)
    writer, policy = _writer(tmp_path)
    for n, day in enumerate(("2026-12-24", "2026-12-28", "2026-12-29")):
        _write(writer, policy, f"run{n}", n, _items(START, day=day))
    assert sorted(writer.state_store.kept_bundles(SOURCE)) == ["2026-12-28", "2026-12-29"]


def test_rows_sharing_bytes_never_rewrite_a_published_raw_file(tmp_path):
    writer, policy = _writer(tmp_path)
    twins = [CollectedItem(item_id=name, url="https://example.test/q", fetched_at=utc_iso(START),
                           published_at=None, text=None, lang="zh-TW", hashed_author=None,
                           raw_bytes=b"same", raw_extension="json", extra_fields={"trade_date": DAY})
             for name in ("a", "b")]
    first = _write(writer, policy, "friday", 0, twins)
    (raw,) = first.bundle_dir.glob("raw/*")
    before = raw.stat()
    second = _write(writer, policy, "saturday", 24, twins)

    after = raw.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_nlink) == (before.st_ino, before.st_mtime_ns, 2)
    verify_bundle_directory(second.bundle_dir)


def test_check_does_not_write_back_a_stale_reference(tmp_path, monkeypatch):
    writer, policy = _writer(tmp_path)
    _write(writer, policy, "first", 0)
    other, _ = _writer(tmp_path)
    changed = _items(START, closes=("10", "20", "31"))
    read = writer.state_store.kept_bundles

    def read_then_concurrent_publish(source_id):
        kept = read(source_id)
        if not writer.state_store._lock_depth:  # an unlocked read lets another timer publish here
            _write(other, policy, "concurrent", 1, changed)
        return kept

    monkeypatch.setattr(writer.state_store, "kept_bundles", read_then_concurrent_publish)
    _write(writer, policy, "again", 2)
    assert read(SOURCE)[DAY]["run_id"] in _runs(tmp_path)[-1:]


@pytest.mark.parametrize("value", [[], {SOURCE: []}, {SOURCE: {DAY: "run"}}])
def test_corrupt_kept_bundles_state_is_refused(tmp_path, value):
    writer, _ = _writer(tmp_path)
    writer.state_store.state_file.parent.mkdir(parents=True, exist_ok=True)
    writer.state_store.state_file.write_text(json.dumps({"kept_bundles": value}))
    with pytest.raises(CollectorStateError):
        writer.state_store.kept_bundles(SOURCE)
