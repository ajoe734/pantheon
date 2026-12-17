"""Publisher of DatasetVersions (offline: local directory backend)."""
from __future__ import annotations

import argparse
import gzip
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")

from services.research import governed_market_dataset as gmd
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.research_store import manifest as mf
from services.source_ingestion.research_store import publish as pub
from services.source_ingestion.research_store.backends import LocalDirBackend
from services.source_ingestion.tests.test_daily_bars_store import make_rows

DAYS = ["2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13"]
T0 = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)


def write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)


def build_store(root: Path) -> DailyBarsStore:
    store = DailyBarsStore(root)
    for day in DAYS:
        assert store.write_day(day, make_rows(30, day), ingest_run_id=f"run-{day}", connector_id="c")
    # a keyed dataset with a per-date manifest
    base = root / "keyed" / "tw_institutional_flow"
    for day in DAYS[:2]:
        part = gzip.compress(f"flow {day}".encode(), mtime=0)
        write(base / f"date={day}" / "part-g1.jsonl.gz", part)
        write(base / "_manifest" / f"date={day}.json", json.dumps(
            {"generation": 1, "content_digest": f"k-{day}", "files": [
                {"path": f"date={day}/part-g1.jsonl.gz",
                 "bytes": len(part)}]}))
    # run-file datasets (plain), one of them a duplicate
    write(root / "normalized/tw_price_daily/date=2026-11-13/run-1.jsonl", "price rows\n")
    write(root / "normalized/tw_institutional_flow/date=2026-11-13/run-1.jsonl", "flow rows\n")
    write(root / "normalized/tw_index_daily/date=2026-11-13/run-1.jsonl", "index rows\n")
    write(root / "features/tw_close/date=2026-11-13/run-1.jsonl", "feature rows\n")
    # outside the scope: raw, runtime state, social and news, locks and temporary files
    write(root / "raw/collector/x.tar.gz", "raw")
    write(root / "state/fetch.json", "{}")
    write(root / "progress/p.json", "{}")
    write(root / "receipts/r.json", "{}")
    write(root / "daily_bars_stage/x", "stage")
    write(root / "normalized/collector_news_articles/date=2026-11-13/a.jsonl", "news")
    write(root / "normalized/collector_social_posts/date=2026-11-13/a.jsonl", "social")
    write(root / "keyed/collector_social_posts/date=2026-11-13/a.jsonl.gz", "social")
    write(root / "normalized/tw_index_daily/date=2026-11-13/run-2.jsonl.tmp", "partial")
    write(root / "flag.on", "")
    return store


@pytest.fixture()
def env(tmp_path):
    root = tmp_path / "store"
    store = build_store(root)
    return root, store, LocalDirBackend(tmp_path / "bucket"), tmp_path


def run(root, backend, n=0, reason="scheduled", **kw):
    return pub.publish(root, backend, "tw-market", reason, now=T0 + timedelta(hours=n), **kw)


def files_of(backend, version, dataset):
    sha = version["datasets"][dataset]["list_sha256"]
    return {e["path"]: e for e in mf.parse_dataset_list(
        (backend.root / mf.object_name(sha)).read_bytes(), sha)}


def test_scope_is_declared_once_and_enumerates_the_expected_datasets(env):
    root, _, backend, _ = env
    assert pub.list_datasets(root, pub.TW_MARKET_SCOPE) == [
        "daily_bars", "features/tw_close", "keyed/tw_institutional_flow", "lineage", "normalized/tw_index_daily",
        "normalized/tw_institutional_flow", "normalized/tw_price_daily"]
    counts = pub.scope_counts(root)
    result = run(root, backend)
    assert (counts["datasets"], counts["files"], counts["bytes"]) == (result.datasets, result.files, result.bytes)


def test_publish_writes_content_then_lists_then_the_manifest_last(env, monkeypatch):
    root, _, backend, _ = env
    order = []
    real = backend.put_if_absent

    def spy(name, file, sha):
        order.append(name.split("/")[0] if not name.endswith(".json") else "manifest")
        return real(name, file, sha)

    monkeypatch.setattr(backend, "put_if_absent", spy)
    result = run(root, backend, reason="initial_import")
    assert result.status == "published" and result.parent_version_id is None
    assert order[-1] == "manifest" and order.count("manifest") == 1
    assert set(order[:-1]) == {"objects"} and len(order) == 1 + result.objects_uploaded + result.lists_uploaded
    version = pub.latest_version(backend, "tw-market")
    assert version["dataset_version_id"] == result.version_id and version["state"] == "frozen"
    assert result.version_id.startswith("dv-20261217T120000Z-tw-market-") and result.version_id.endswith(version["checksum"][:12])
    assert version["datasets"]["normalized/tw_price_daily"]["duplicate_of"] == "daily_bars"
    assert version["datasets"]["normalized/tw_institutional_flow"]["duplicate_of"] == "keyed/tw_institutional_flow"
    paths = {p for d in version["datasets"] for p in files_of(backend, version, d)}
    assert not [p for p in paths if p.startswith(("raw/", "state/", "progress/", "receipts/")) or "_stage" in p
                or "social" in p or "news" in p or p.endswith((".tmp", ".on", ".lock"))]
    assert "normalized/tw_index_daily/date=2026-11-13/run-1.jsonl" in paths


def test_list_and_manifest_are_canonical_and_validated(env):
    root, _, backend, _ = env
    run(root, backend)
    version = pub.latest_version(backend, "tw-market")
    entries = list(files_of(backend, version, "daily_bars").values())
    assert [e["path"] for e in entries] == sorted(e["path"] for e in entries)
    assert all(set(e) == {"path", "sha256", "size"} for e in entries)
    raw = (backend.root / mf.version_name("tw-market", version["dataset_version_id"])).read_bytes()
    assert mf.parse_version_manifest(raw) == version
    with pytest.raises(mf.ManifestError):
        mf.parse_version_manifest(raw.replace(b'"scheduled"', b'"correction:X"'))
    with pytest.raises(mf.ManifestError):
        mf.parse_version_manifest(raw.replace(version["checksum"].encode(), b"0" * 64))


@pytest.mark.parametrize("sizes", [(1, 2), (True,), (False,)], ids=["duplicate-path", "true-size", "false-size"])
def test_parse_dataset_list_rejects_invalid_entries(sizes):
    raw = b"".join(mf.canonical_json({"path": "a", "sha256": "0" * 64, "size": size}) + b"\n" for size in sizes)
    with pytest.raises(mf.ManifestError):
        mf.parse_dataset_list(gzip.compress(raw, mtime=0))


def test_unchanged_store_publishes_nothing(env):
    root, _, backend, tmp_path = env
    first = run(root, backend)
    before = backend.list("")
    again = run(root, backend, 1)
    assert again.status == "unchanged" and again.version_id == first.version_id
    assert (again.objects_uploaded, again.lists_uploaded) == (0, 0)
    assert backend.list("") == before  # zero writes


def test_correction_publishes_a_child_and_the_old_version_still_resolves(env):
    root, store, backend, _ = env
    first = run(root, backend, reason="initial_import")
    old = pub.latest_version(backend, "tw-market")
    old_daily = files_of(backend, old, "daily_bars")
    day = DAYS[-1]
    key = ("TW", "1000.TW", day)
    stamp = datetime(2026, 11, 14, 9, 0, tzinfo=timezone.utc)
    assert store.restamp_available_time(day, {key: (None, stamp)}) == 1  # the restamp rewrites one day in place
    second = run(root, backend, 1, reason="correction:DEV-FIX-1", known_defects=("fetch-day available_time",))
    assert second.status == "published" and second.parent_version_id == first.version_id
    assert "daily_bars" in second.changed_datasets and "normalized/tw_price_daily" not in second.changed_datasets
    new = pub.latest_version(backend, "tw-market")
    assert new["parent_version_id"] == first.version_id and new["reason"] == "correction:DEV-FIX-1"
    assert new["known_defects"] == ["fetch-day available_time"]
    assert new["datasets"]["daily_bars"]["list_sha256"] != old["datasets"]["daily_bars"]["list_sha256"]
    assert new["datasets"]["normalized/tw_price_daily"] == old["datasets"]["normalized/tw_price_daily"]
    # the previous version's lists still resolve to the old content, object by object
    assert files_of(backend, old, "daily_bars") == old_daily
    for entry in old_daily.values():
        assert (backend.root / mf.object_name(entry["sha256"])).is_file()
        assert mf.sha256_hex((backend.root / mf.object_name(entry["sha256"])).read_bytes()) == entry["sha256"]
    assert new["dataset_digests"]["daily_bars"][day] != old["dataset_digests"]["daily_bars"][day]
    assert backend.list("versions/tw-market/") == sorted(
        [mf.version_name("tw-market", first.version_id), mf.version_name("tw-market", second.version_id)])


def test_a_day_rewritten_during_the_publish_is_never_a_mix(env):
    root, store, backend, tmp_path = env
    day = DAYS[-1]
    old_manifest = store.read_manifest(day)
    fired = []

    def rewrite_once(rel):
        if rel.startswith(f"daily_bars/market=TW/date={day}/") and not fired:
            fired.append(rel)  # a writer commits a new generation of this day while the publisher reads the old one
            assert store.write_day(day, make_rows(30, day, run="run-2", bump=5.0), ingest_run_id="run-2", connector_id="c")

    pub.publish(root, backend, "tw-market", "initial_import", now=T0, hasher_hook=rewrite_once)
    assert fired
    new_manifest = store.read_manifest(day)
    assert new_manifest["generation"] == old_manifest["generation"] + 1
    version = pub.latest_version(backend, "tw-market")
    listed = files_of(backend, version, "daily_bars")
    day_paths = {p for p in listed if f"date={day}" in p}
    assert day_paths == {f"daily_bars/_manifest/date={day}.json"} | {
        f"daily_bars/{f['path']}" for f in new_manifest["files"]}  # the new generation, whole
    assert version["dataset_digests"]["daily_bars"][day] == new_manifest["content_digest"]
    assert not any(f"-g{old_manifest['generation']}-" in p for p in day_paths)
    for path, entry in listed.items():  # every listed object holds exactly what the list says
        assert mf.sha256_hex((backend.root / mf.object_name(entry["sha256"])).read_bytes()) == entry["sha256"]


def test_a_rewrite_of_an_earlier_day_while_a_later_day_is_read_gives_a_whole_generation(env):
    root, store, backend, _ = env
    first_day, last_day = DAYS[0], DAYS[-1]
    fired = []

    def rewrite_first_day(rel):
        if rel.startswith(f"daily_bars/market=TW/date={last_day}/") and not fired:
            fired.append(rel)  # the first day was read already; its parts are replaced and deleted now
            assert store.write_day(first_day, make_rows(30, first_day, run="run-2", bump=5.0),
                                   ingest_run_id="run-2", connector_id="c")

    old_manifest = store.read_manifest(first_day)
    result = pub.publish(root, backend, "tw-market", "initial_import", now=T0, hasher_hook=rewrite_first_day)
    assert fired and result.status == "published"
    new_manifest = store.read_manifest(first_day)
    assert new_manifest["generation"] == old_manifest["generation"] + 1
    version = pub.latest_version(backend, "tw-market")
    listed = files_of(backend, version, "daily_bars")
    day_paths = {p for p in listed if f"date={first_day}" in p}
    assert day_paths == {f"daily_bars/_manifest/date={first_day}.json"} | {
        f"daily_bars/{f['path']}" for f in new_manifest["files"]}
    assert version["dataset_digests"]["daily_bars"][first_day] == new_manifest["content_digest"]
    for entry in listed.values():
        assert mf.sha256_hex((backend.root / mf.object_name(entry["sha256"])).read_bytes()) == entry["sha256"]


def test_a_first_write_in_progress_publishes_no_uncommitted_daily_bars(tmp_path):
    root = tmp_path / "store"
    seen = {}

    def at_rename(step):
        if step == "before_manifest_rename":  # parts are on disk, the date manifest is not committed yet
            assert list((root / "daily_bars").rglob("part-*.parquet"))
            seen["counts"] = pub.scope_counts(root)
            seen["result"] = pub.publish(root, LocalDirBackend(tmp_path / "bucket"), "tw-market", "initial_import", now=T0)

    store = DailyBarsStore(root, fault=at_rename)
    assert store.write_day(DAYS[0], make_rows(30, DAYS[0]), ingest_run_id="r", connector_id="c")
    assert seen["counts"]["datasets"] == 2 and seen["counts"]["files"] == seen["result"].files  # daily_bars + lineage
    version = pub.latest_version(LocalDirBackend(tmp_path / "bucket"), "tw-market")
    assert version["datasets"]["daily_bars"]["file_count"] == 0 and version["dataset_digests"] == {}
    assert not [p for p in files_of(LocalDirBackend(tmp_path / "bucket"), version, "daily_bars")]
    later = pub.publish(root, LocalDirBackend(tmp_path / "bucket"), "tw-market", "scheduled", now=T0 + timedelta(hours=1))
    assert later.status == "published" and later.files > 1  # committed now: the manifest and its parts


def test_versions_in_one_second_are_ordered_and_an_unchanged_store_writes_nothing(env):
    root, store, backend, _ = env
    first = run(root, backend, 0, reason="initial_import")
    write(root / "normalized/tw_index_daily/date=2026-11-13/run-1.jsonl", "9\n")
    second = run(root, backend, 0)  # the same fixed second, writer unchanged
    assert second.status == "published" and second.parent_version_id == first.version_id
    assert second.version_id > first.version_id and pub.latest_version(backend, "tw-market")["dataset_version_id"] == second.version_id
    names = backend.list("")
    third = run(root, backend, 0)
    assert third.status == "unchanged" and third.version_id == second.version_id and backend.list("") == names
    write(root / "normalized/tw_index_daily/date=2026-11-13/run-1.jsonl", "10\n")
    fourth = run(root, backend, 0)
    assert fourth.parent_version_id == second.version_id and fourth.version_id > second.version_id
    assert run(root, backend, 1).status == "unchanged"


def test_an_existing_object_with_other_content_blocks_the_version(env):
    root, _, backend, tmp_path = env
    target = root / "normalized/tw_index_daily/date=2026-11-13/run-1.jsonl"
    sha = mf.sha256_hex(target.read_bytes())
    squat = tmp_path / "squat"
    squat.write_bytes(b"not the content")
    # a name that holds other bytes (planted, or corrupted): the backend itself refuses a put with its own sha
    final = backend.root / mf.object_name(sha)
    final.parent.mkdir(parents=True)
    final.write_bytes(squat.read_bytes())
    with pytest.raises(pub.BackendConflict):
        run(root, backend)
    assert backend.list("versions/") == []


def test_gmd_id_derived_from_dataset_digests_equals_the_stores(env):
    root, _, backend, _ = env
    run(root, backend)
    version = pub.latest_version(backend, "tw-market")
    digests = version["dataset_digests"]["daily_bars"]
    policy = gmd.MarketPolicy(window_days=3)
    with gmd._managed_reader(root) as reader:
        _, store_digests = gmd._window_manifests(reader, None, policy)
    from_version = [(day, digests[day]) for day in sorted(digests)][-policy.window_days:]
    assert from_version == store_digests
    assert gmd._snapshot_id(from_version, policy) == gmd._snapshot_id(store_digests, policy)
    assert gmd._snapshot_id(from_version, policy).startswith(f"gmd-{DAYS[-1]}-")


def test_dry_run_hashes_nothing_and_writes_nothing(env, capsys, monkeypatch):
    root, _, backend, tmp_path = env
    monkeypatch.setattr(pub.Hasher, "hash_file", lambda *a, **k: pytest.fail("dry-run hashed a file"))
    monkeypatch.setattr(pub, "open_backend", lambda spec: pytest.fail("dry-run touched the backend"))
    assert pub.main(["--store", str(root), "--backend", f"local:{tmp_path / 'never'}", "--reason", "scheduled",
                     "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    counts = pub.scope_counts(root)
    assert out["dry_run"] is True and (out["datasets"], out["files"], out["bytes"]) == (
        counts["datasets"], counts["files"], counts["bytes"])
    assert not (tmp_path / "never").exists() and backend.list("") == []


def test_cli_publishes_and_rejects_a_bad_reason(env, capsys):
    root, _, backend, tmp_path = env
    args = ["--store", str(root), "--backend", f"local:{backend.root}"]
    assert pub.main([*args, "--reason", "nonsense"]) == 1
    assert backend.list("") == []
    assert pub.main([*args, "--reason", "correction:T-1", "--known-defect", "a", "--known-defect", "b"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "published"
    assert pub.latest_version(backend, "tw-market")["known_defects"] == ["a", "b"]


def test_hash_cache_skips_unchanged_files_and_is_only_a_cache(env, monkeypatch):
    root, _, backend, tmp_path = env
    for p in root.rglob("*"):  # settle every mtime so the racy-time rule admits the entries
        if p.is_file():
            os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns - 10_000_000_000))
    cache = tmp_path / "cache" / "hash.sqlite"
    first = run(root, backend, hash_cache=cache)
    real = pub.Hasher.hash_file
    seen = []

    def count(self, rel, path):
        before = self.files_hashed
        out = real(self, rel, path)
        seen.append(self.files_hashed - before)
        return out

    monkeypatch.setattr(pub.Hasher, "hash_file", count)
    again = run(root, backend, 1, hash_cache=cache)
    assert again.status == "unchanged" and sum(seen) == 0 and 0 < len(seen) <= first.files
    cache.unlink()  # deleting the cache changes nothing but the time it takes
    seen.clear()
    assert run(root, backend, 2, hash_cache=cache).status == "unchanged" and sum(seen) == len(seen)


def test_a_changed_file_with_the_same_size_is_rehashed_by_the_cache(env):
    root, _, backend, tmp_path = env
    target = root / "normalized/tw_index_daily/date=2026-11-13/run-1.jsonl"
    old = target.stat()
    os.utime(target, ns=(old.st_atime_ns, old.st_mtime_ns - 10_000_000_000))
    cache = tmp_path / "hash.sqlite"
    run(root, backend, hash_cache=cache)
    target.write_text("INDEX ROWS\n")  # same size, new mtime
    assert run(root, backend, 1, hash_cache=cache).changed_datasets == ["normalized/tw_index_daily"]


def test_a_part_shorter_than_its_manifest_declares_blocks_the_version(env):
    root, store, backend, _ = env
    day = DAYS[0]
    part = root / "daily_bars" / store.read_manifest(day)["files"][0]["path"]
    part.write_bytes(b"x")
    assert not store.verify_day(day)["verified"]
    with pytest.raises(pub.PublishError, match="has 1 bytes, its manifest declares"):
        run(root, backend)
    assert backend.list("") == []


def test_a_size_mismatch_retries_the_whole_date(tmp_path):
    root = tmp_path / "store"
    backend = LocalDirBackend(tmp_path / "bucket")
    manifest = root / "keyed/flow/_manifest/date=2026-12-17.json"
    rel = "date=2026-12-17/part-g1.jsonl.gz"
    write(manifest, json.dumps({"files": [{"path": rel, "bytes": 42}], "content_digest": "old"}))
    write(root / "keyed/flow" / rel, b"x")
    replacement = rel.replace("g1", "g2")

    def swap(path):
        if path == f"keyed/flow/{rel}":
            write(root / "keyed/flow" / replacement, b"new")
            write(manifest, json.dumps({"files": [{"path": replacement, "bytes": 3}], "content_digest": "new"}))

    assert run(root, backend, hasher_hook=swap).status == "published"
    version = pub.latest_version(backend, "tw-market")
    assert version["dataset_digests"]["keyed/flow"] == {"2026-12-17": "new"}
    assert set(files_of(backend, version, "keyed/flow")) == {
        manifest.relative_to(root).as_posix(), f"keyed/flow/{replacement}"}


def test_missing_part_size_is_not_verifiable(env):
    root, store, backend, _ = env
    doc = store.read_manifest(DAYS[0])
    del doc["files"][0]["bytes"]
    write(root / f"daily_bars/_manifest/date={DAYS[0]}.json", json.dumps(doc))
    with pytest.raises(pub.PublishError, match="bytes"):
        run(root, backend)
    assert backend.list("versions/") == []


def test_outputs_inside_the_store_are_refused_before_any_write(env, capsys):
    root, _, backend, tmp_path = env
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    counts = pub.scope_counts(root)
    for target, cache, label in ((alias / "published", None, "backend directory"),
                                 (backend.root, alias / "hash.sqlite", "hash cache")):
        with pytest.raises(pub.PublishError, match=label):
            run(root, LocalDirBackend(target), hash_cache=cache)
        args = ["--store", str(root), "--backend", f"local:{target}", "--reason", "scheduled"]
        if cache:
            args.extend(["--hash-cache", str(cache)])
        for flags in (["--dry-run"], []):
            assert pub.main(args + flags) == 1
            assert label in capsys.readouterr().err
    assert not (root / "published").exists() and not (root / "hash.sqlite").exists()
    assert pub.scope_counts(root) == counts and backend.list("") == []


# -- measurement tool (task acceptance 7; run as a module, not collected as tests) -------------------------------------
# python -m services.source_ingestion.tests.test_research_store_publish --work <empty dir> --scale 0.10
# Builds a store with the hosted file counts and bytes of 2026-12-17 scaled by --scale, then runs a full publish and an
# incremental publish (one more day) to a LocalDirBackend, each in its own process so the peak RSS is the publisher's own,
# and extrapolates both to 59,747 files.


HOSTED_FILES = 59_747
# dataset -> (files, MB) on hosted 2026-12-17 (design source document header)
SHAPE = {
    "lineage": (512, 19.5),
    "features/tw_features": (6_563, 22.1),
    "keyed/tw_institutional_flow": (1_003, 89.9),
    "keyed/tw_market_status_capture": (991, 44.1),
    "keyed/other_keyed": (1_085, 13.6),  # the other 9 keyed datasets: 3,079 - 1,003 - 991 files, 147.6 - 89.9 - 44.1 MB
    "normalized/tw_price_daily": (9_867, 14_608),
    "normalized/tw_institutional_flow": (2_164, 2_585),
    "normalized/tw_trading_suspension": (12_566, 537),
    "normalized/collector_macro_series": (7_423, 177),
    "normalized/other_normalized": (48_893 - 9_867 - 2_164 - 12_566 - 7_423, 18_824 - 14_608 - 2_585 - 537 - 177),
}
DAILY_BARS = (1_052, 251.4, 512)  # files, MB, dates


def _blob(rng: random.Random, size: int) -> bytes:
    return rng.randbytes(size)


def build(root: Path, scale: float, seed: int = 7) -> dict[str, int]:
    rng = random.Random(seed)
    files = total = 0

    def put(rel: str, size: int) -> None:
        nonlocal files, total
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_blob(rng, max(1, size)))
        files += 1
        total += max(1, size)

    n_files, mb, dates = DAILY_BARS
    days = max(2, round(dates * scale))
    per_day = max(1, round(n_files * scale / days))
    for d in range(days):
        day = f"2025-{1 + d // 28:02d}-{1 + d % 28:02d}" if d < 336 else f"2026-{1 + (d - 336) // 28:02d}-{1 + d % 28:02d}"
        parts = []
        for n in range(per_day):
            rel = f"market=TW/date={day}/part-g1-{n}.parquet"
            put(f"daily_bars/{rel}", int(mb * 1e6 * scale / (days * per_day)))
            parts.append({"path": rel, "bytes": (root / "daily_bars" / rel).stat().st_size})
        doc = json.dumps({"generation": 1, "content_digest": f"{d:064x}", "files": parts}).encode()
        path = root / "daily_bars" / "_manifest" / f"date={day}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(doc)
        files += 1
        total += len(doc)
    for dataset, (n_files, mb) in SHAPE.items():
        count = max(1, round(n_files * scale))
        size = int(mb * 1e6 * scale / count)
        for n in range(count):
            put(f"{dataset}/date=2025-{1 + n % 12:02d}-{1 + n % 28:02d}/run-{n}.ndjson", size)
    return {"files": files, "bytes": total, "days": days}


def add_day(root: Path, scale: float, day: str = "2026-12-31") -> None:
    """One more trading day: a daily_bars date plus its share of run files (what a day adds on hosted)."""
    rng = random.Random(day)
    parts = []
    for n in range(max(1, round(DAILY_BARS[0] / DAILY_BARS[2]))):
        rel = f"market=TW/date={day}/part-g1-{n}.parquet"
        path = root / "daily_bars" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rng.randbytes(int(DAILY_BARS[1] * 1e6 / DAILY_BARS[2] / max(1, round(DAILY_BARS[0] / DAILY_BARS[2])))))
        parts.append({"path": rel, "bytes": path.stat().st_size})
    manifest = root / "daily_bars" / "_manifest" / f"date={day}.json"
    manifest.write_text(json.dumps({"generation": 1, "content_digest": "f" * 64, "files": parts}))
    for dataset in ("normalized/tw_price_daily", "normalized/tw_trading_suspension", "normalized/tw_institutional_flow"):
        for n in range(3):
            path = root / dataset / f"date={day}" / f"run-{n}.ndjson"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(rng.randbytes(300_000))


_CHILD = """
import json, sys, time
from services.source_ingestion.research_store.backends import LocalDirBackend
from services.source_ingestion.research_store.publish import publish
store, bucket, cache, reason = sys.argv[1:5]
def hwm_mib():  # VmHWM is per process image (ru_maxrss would carry over the RSS of the forking parent)
    for line in open("/proc/self/status"):
        if line.startswith("VmHWM:"):
            return round(int(line.split()[1]) / 1024, 1)
started = time.monotonic()
result = publish(store, LocalDirBackend(bucket), "tw-market", reason, hash_cache=cache or None)
print(json.dumps({"seconds": round(time.monotonic() - started, 3),
                  "peak_rss_mib": hwm_mib(),
                  "status": result.status, "files": result.files, "bytes": result.bytes,
                  "objects_uploaded": result.objects_uploaded, "lists_uploaded": result.lists_uploaded}))
"""  # a fresh interpreter that imports only the publisher, so the peak RSS is the publisher's own


def _run(store: Path, bucket: Path, cache: str, reason: str) -> dict:
    out = subprocess.run([sys.executable, "-c", _CHILD, str(store), str(bucket), cache, reason],
                         check=True, capture_output=True, text=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_measure_tool_builds_a_scaled_store_that_publishes(tmp_path):
    built = build(tmp_path / "store", 0.002)
    assert built["files"] > 50 and built["days"] >= 2
    add_day(tmp_path / "store", 0.002)
    first = pub.publish(tmp_path / "store", LocalDirBackend(tmp_path / "bucket"), "tw-market", "initial_import", now=T0)
    assert first.status == "published" and first.files > built["files"]  # the added day is in scope too


def _single_list_rss(work: Path, n_files: int) -> float:
    """VmHWM (MiB) of a fresh publisher process publishing one dataset of ``n_files`` tiny files: the publisher holds
    one dataset's entries at a time, so the largest dataset (12,566 files on hosted) is what grows its memory."""
    store, bucket = work / f"single-{n_files}" / "store", work / f"single-{n_files}" / "bucket"
    for n in range(n_files):
        path = store / "normalized" / "tw_trading_suspension" / f"date=2025-01-{1 + n % 28:02d}" / f"run-{n}.ndjson"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"row {n}\n".encode())
    return _run(store, bucket, "", "initial_import")["peak_rss_mib"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", help="empty directory for the synthetic store and the backend")
    parser.add_argument("--scale", type=float, default=0.10)
    args = parser.parse_args()
    work = Path(args.work)
    if work.exists() and any(work.iterdir()):
        parser.error("--work must be empty")
    store, bucket, cache = work / "store", work / "bucket", work / "hashcache"
    store.mkdir(parents=True, exist_ok=True)
    built = build(store, args.scale)
    full = _run(store, bucket, "", "initial_import")
    add_day(store, args.scale)
    incremental = _run(store, bucket, "", "scheduled")
    # with the local hash cache: a full publish to a second backend fills it, one more day is then published
    bucket2 = work / "bucket-cached"
    _run(store, bucket2, str(cache), "initial_import")
    add_day(store, args.scale, "2027-01-04")
    incremental_cached = _run(store, bucket2, str(cache), "scheduled")
    factor = HOSTED_FILES / full["files"]
    small, large = _single_list_rss(work, round(12_566 * args.scale)), _single_list_rss(work, 12_566)
    growth = round(large - small, 1)  # what the largest dataset's list adds going from the scaled to the hosted size
    with sqlite3.connect(f"file:{cache}?mode=ro", uri=True) as db:
        entries = db.execute("SELECT COUNT(*) FROM research_store_hash_cache").fetchone()[0]
    report = {
        "scale": args.scale, "built": built, "full_publish": full, "incremental_publish_one_day": incremental,
        "incremental_publish_one_day_with_hash_cache": incremental_cached,
        "extrapolated_to_59747_files": {
            "factor": round(factor, 3), "full_seconds": round(full["seconds"] * factor, 1),
            "largest_dataset_list_rss_mib": {"scaled_files": round(12_566 * args.scale), "scaled": small,
                                             "hosted_files": 12_566, "hosted": large, "growth": growth},
            "full_peak_rss_mib": round(full["peak_rss_mib"] + growth, 1),
            "incremental_peak_rss_mib": round(max(incremental["peak_rss_mib"], incremental_cached["peak_rss_mib"]) + growth, 1),
            "incremental_seconds": round(incremental["seconds"] * factor, 1),
            "incremental_seconds_with_hash_cache": round(incremental_cached["seconds"] * factor, 1),
            "hash_cache_bytes": cache.stat().st_size if cache.exists() else None,
            "hash_cache_entries": entries,
        },
        "limit_peak_rss_mib": 256, "cpu_count": os.cpu_count(),
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
