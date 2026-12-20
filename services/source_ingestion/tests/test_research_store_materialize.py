"""Offline cache contracts using POSIX files, hard links and process locks."""
import fcntl
import hashlib
import json
import multiprocessing
import os
from contextlib import contextmanager

import pytest

from services.source_ingestion.research_store import materialize as cache


def _object(root, data):
    digest = hashlib.sha256(data).hexdigest()
    path = root / "objects" / "sha256" / digest[:2] / digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o444)
    return path


def _version(root, name, *objects):
    version = root / "versions" / name
    data = version / "data"
    data.mkdir(parents=True)
    for obj in objects:
        (data / obj.name).hardlink_to(obj)
    (version / ".complete").touch()
    data.chmod(0o555)
    version.chmod(0o555)
    return version


def _reader(version, ready, release):
    fd = os.open(version, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        ready.set()
        assert release.wait(20)
    finally:
        os.close(fd)


@contextmanager
def _locked(version):
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    process = ctx.Process(target=_reader, args=(version, ready, release))
    process.start()
    try:
        assert ready.wait(10)
        yield
    finally:
        release.set()
        process.join(10)
        if process.is_alive():
            process.kill()
            process.join()
        assert process.exitcode == 0


def test_over_cap_skips_pinned_version_and_reclaims_only_last_link(tmp_path):
    shared = _object(tmp_path, b"12345")
    private = _object(tmp_path, b"67")
    old = _version(tmp_path, "v-old", shared)
    new = _version(tmp_path, "v-new", shared, private)
    os.utime(old, (1, 1))
    with _locked(old):
        assert shared.stat().st_nlink == 3
        assert shared.stat().st_size + private.stat().st_size == 7

        assert cache.evict_cache(tmp_path, cap_bytes=7).bytes_used == 7
        assert new.exists()
        result = cache.evict_cache(tmp_path, cap_bytes=5)
        assert result.evicted == ("v-new",)
        assert result.bytes_used == 5 and result.within_cap
        assert not new.exists() and not private.exists()
        assert shared.samefile(old / "data" / shared.name)
        result = cache.evict_cache(tmp_path, cap_bytes=0)
        assert result.bytes_used == 5 and not result.within_cap
        assert result.locked == ("v-old",)
    result = cache.evict_cache(tmp_path, cap_bytes=0)
    assert result.evicted == ("v-old",)
    assert result.bytes_used == 0 and result.within_cap
    assert not shared.exists() and not old.exists()


def test_pin_refreshes_lru_and_all_pins_report_shortfall(tmp_path):
    first = _object(tmp_path, b"a")
    second = _object(tmp_path, b"b")
    a = _version(tmp_path, "v-a", first)
    b = _version(tmp_path, "v-b", second)
    os.utime(a, (1, 1))
    os.utime(b, (2, 2))
    with cache.pin_version(tmp_path, a.name) as path:
        assert path == a
        with _locked(b):
            result = cache.evict_cache(tmp_path, 1)
            assert not result.within_cap and result.bytes_used == 2
            assert result.evicted == () and result.locked == (b.name, a.name)
    assert cache.evict_cache(tmp_path, 1).evicted == (b.name,)
    assert a.exists() and not b.exists() and not second.exists()
    assert first.stat().st_mode & 0o777 == 0o444
    assert cache.evict_cache(tmp_path, 0).within_cap


def test_orphans_before_versions_and_cap_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("RESEARCH_STORE_CACHE_MAX_BYTES", raising=False)
    assert cache.evict_cache(tmp_path).cap_bytes == 10 * 1024**3
    assert not list(tmp_path.iterdir())
    orphan = _object(tmp_path, b"orphan")
    kept = _object(tmp_path, b"data")
    version = _version(tmp_path, "v", kept)
    monkeypatch.setenv("RESEARCH_STORE_CACHE_MAX_BYTES", "4")
    result = cache.evict_cache(tmp_path)
    assert result.cap_bytes == result.bytes_used == 4
    assert result.evicted == () and not orphan.exists()
    assert version.exists() and kept.exists()
    monkeypatch.setenv("RESEARCH_STORE_CACHE_MAX_BYTES", "-1")
    with pytest.raises(ValueError):
        cache.evict_cache(tmp_path)
    assert cache.evict_cache(tmp_path, 0).evicted == ("v",)


def test_verify_checks_bytes_even_when_size_and_permissions_match(tmp_path):
    path = _object(tmp_path, b"data")
    assert cache.verify_cached_object(tmp_path, path.name) == path
    path.chmod(0o644)
    with pytest.raises(ValueError, match="read-only"):
        cache.verify_cached_object(tmp_path, path.name)
    path.write_bytes(b"fake")
    path.chmod(0o444)
    with pytest.raises(ValueError, match="checksum"):
        cache.verify_cached_object(tmp_path, path.name)


@pytest.mark.parametrize("name", ["", "..", "../outside", "/absolute", "v/name", "a" * 64 + "\n"])
def test_reject_unsafe_names(tmp_path, name):
    with pytest.raises(ValueError):
        cache.verify_cached_object(tmp_path, name)
    with pytest.raises(ValueError):
        with cache.pin_version(tmp_path, name):
            pytest.fail("opened an invalid version")


@pytest.mark.parametrize("kind", ["directory", "symlink", "fifo"])
def test_non_regular_objects_are_neither_read_nor_collected(tmp_path, kind):
    path = _object(tmp_path, b"data")
    outside = tmp_path / "outside"
    path.rename(outside)
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        path.symlink_to(outside)
    else:
        os.mkfifo(path)
    with pytest.raises(ValueError, match="regular"):
        cache.verify_cached_object(tmp_path, path.name)
    with pytest.raises(ValueError, match="regular"):
        cache.evict_cache(tmp_path, 0)
    assert outside.read_bytes() == b"data"


@pytest.mark.parametrize("level", ["objects", "sha256", "shard"])
def test_no_symlink_escape_through_parent_directories(tmp_path, level):
    root = tmp_path / "cache"
    path = _object(root, b"outside")
    directory = {"objects": root / "objects", "sha256": path.parent.parent, "shard": path.parent}[level]
    target = tmp_path / "outside"
    directory.rename(target)
    directory.symlink_to(target)
    with pytest.raises(OSError):
        cache.verify_cached_object(root, path.name)
    with pytest.raises(OSError):
        cache.evict_cache(root, 0)
    assert path.read_bytes() == b"outside"


def test_no_traversal_of_symlinks_in_versions(tmp_path):
    obj = _object(tmp_path, b"payload")
    version = _version(tmp_path, "v", obj)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "retain"
    sentinel.write_bytes(b"safe")
    alias = version.parent / "alias"
    alias.symlink_to(outside)
    with pytest.raises(OSError):
        with cache.pin_version(tmp_path, alias.name):
            pytest.fail("pinned a symlink")
    with pytest.raises(OSError):
        cache.evict_cache(tmp_path, 0)
    alias.unlink()
    version.chmod(0o755)
    (version / "link").symlink_to(outside)
    version.chmod(0o555)
    assert cache.evict_cache(tmp_path, 0).within_cap
    assert sentinel.read_bytes() == b"safe"


@pytest.mark.parametrize("dataset, rel", [
    ("daily_bars", "daily_bars/../escape"),
    ("daily_bars", "/daily_bars/a"),
    ("daily_bars", "daily_bars//a"),
    ("daily_bars", "keyed/other/a"),
    ("_root", ".complete"),
    ("_root", ".research_store_version.json"),
    ("_root", "sub/entry"),
])
def test_reject_paths_outside_the_selected_dataset(tmp_path, dataset, rel):
    from services.source_ingestion.research_store import manifest as mf
    from services.source_ingestion.research_store.backends import LocalDirBackend

    backend = LocalDirBackend(tmp_path / "backend")
    data, digest = mf.build_dataset_list([{"path": rel, "size": 0, "sha256": mf.sha256_hex(b"")}])
    manifest = mf.build_version_manifest(
        family="tw-market", datasets={dataset: {"list_sha256": digest, "file_count": 1, "bytes": 0}},
        dataset_digests={}, parent_version_id=None, created_at="2026-12-17T00:00:00Z",
        writer={}, reason="scheduled", known_defects=[],
    )
    version = manifest["dataset_version_id"]
    path = tmp_path / "source"
    path.write_bytes(data)
    backend.put_if_absent(mf.object_name(digest), path, digest)
    raw, sha = mf.serialize_version_manifest(manifest)
    path.write_bytes(raw)
    backend.put_if_absent(mf.version_name("tw-market", version), path, sha)

    with pytest.raises(mf.ManifestError, match="path"):
        with cache.materialize(version, backend, tmp_path / "cache", [dataset]):
            pytest.fail("invalid path")
    assert not (tmp_path / "cache").exists()


@pytest.fixture
def market_publication(tmp_path):
    from services.source_ingestion.research_store.backends import LocalDirBackend
    from services.source_ingestion.research_store.publish import publish
    from services.source_ingestion.tests.test_survivorship_attestation import _build_dual_run_files_and_keyed_store

    working, days = _build_dual_run_files_and_keyed_store(tmp_path / "working")
    backend = LocalDirBackend(tmp_path / "published")
    version = publish(working, backend, reason="initial_import").version_id
    yield working, days, backend, version
    if (tmp_path / "cache").exists():
        cache.evict_cache(tmp_path / "cache", 0)


def test_verified_pin_reuses_published_keyed_survivorship(tmp_path, market_publication, monkeypatch):
    from services.source_ingestion import daily_bars_store as bars, survivorship_attestation as att
    from services.source_ingestion.research_store.verify import verify

    working, days, backend, version = market_publication
    expected = att.attest_daily_bars_window_full(working, days)
    assert expected["includes_delisted"] and expected["suspended"]["gaps"]
    root = tmp_path / "cache"
    assert verify(backend, cache.DEFAULT_FAMILY, version, root, verifier="offline-ci")

    def unexpected(*args, **kwargs):
        pytest.fail("pinned summaries must not require partition reads or a rebuild")

    keyed = [f"keyed/{name}" for name in (att.HOLIDAY_DATASET, att.SUSPENSION_DATASET, att.STATUS_CAPTURE_DATASET)]
    with cache.materialize("latest-verified", backend, root, ["daily_bars", "lineage", *keyed]) as pinned:
        assert pinned.name == version
        assert not (pinned / "normalized").exists()
        monkeypatch.setattr(bars.KeyedDatasetStore, "_read_partition", unexpected)
        for dataset in keyed:
            manifests = list((working / dataset / "_manifest").glob("date=*.json"))
            assert manifests
            for original in manifests:
                path = pinned / original.relative_to(working)
                assert path.read_bytes() == original.read_bytes()
                doc = json.loads(path.read_bytes())
                assert bars.valid_keyed_survivorship_summary(doc, base_dir=pinned / dataset) is not None
        assert att.attest_daily_bars_window(pinned, days) == expected


@pytest.mark.parametrize("held", [None, "0" * 64])
def test_verification_requires_list_metadata_even_when_bytes_match(tmp_path, market_publication, monkeypatch, held):
    from services.source_ingestion.research_store.backends import ContentMismatch
    from services.source_ingestion.research_store.manifest import object_name, version_name
    from services.source_ingestion.research_store.verify import verify

    _, _, backend, version = market_publication
    manifest = json.loads((backend.root / version_name(cache.DEFAULT_FAMILY, version)).read_bytes())
    name = object_name(manifest["datasets"]["lineage"]["list_sha256"])
    real = backend.held_sha256
    monkeypatch.setattr(backend, "held_sha256", lambda obj: held if obj == name else real(obj))
    with pytest.raises(ContentMismatch, match=name):
        verify(backend, cache.DEFAULT_FAMILY, version, tmp_path / "cache", verifier="offline-ci")
    assert not backend.list("verified/")
