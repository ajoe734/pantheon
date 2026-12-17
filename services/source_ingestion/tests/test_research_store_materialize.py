"""Offline cache contracts using POSIX files, hard links and process locks."""
import fcntl
import hashlib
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
