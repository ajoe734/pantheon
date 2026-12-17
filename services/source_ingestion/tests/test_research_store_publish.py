"""Publisher of DatasetVersions (offline: local directory backend)."""
from __future__ import annotations

import gzip
import json
import os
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
        write(base / f"date={day}" / "part-g1.jsonl.gz", gzip.compress(f"flow {day}".encode(), mtime=0))
        write(base / "_manifest" / f"date={day}.json", json.dumps(
            {"generation": 1, "content_digest": f"k-{day}", "files": [
                {"path": f"date={day}/part-g1.jsonl.gz", "bytes": 1}]}))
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
