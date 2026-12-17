"""POSIX helpers for an existing, hard-linked research store cache.

The cache root is the coordination lock for changes to the object/link graph.
Writers must hold it exclusively while installing objects and linking versions.
Readers pin a version directory for their entire use of the returned path.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

DEFAULT_CAP_BYTES = 10 * 1024**3
_SHA256 = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@contextmanager
def _directory(name: str | Path, parent: int | None = None) -> Iterator[int]:
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _regular(parent: int, name: str) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"not a regular cache object: {name}")
    return info


def verify_cached_object(cache_root: Path, sha256: str) -> Path:
    """Verify one canonical object under the caller's cache lock or version pin."""
    if not _SHA256.fullmatch(sha256):
        raise ValueError("invalid sha256")
    with (
        _directory(cache_root) as root,
        _directory("objects", root) as objects,
        _directory("sha256", objects) as store,
        _directory(sha256[:2], store) as shard,
    ):
        _regular(shard, sha256)
        fd = os.open(sha256, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=shard)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o444:
                raise ValueError(f"expected a read-only cache object: {sha256}")
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha256:
                raise ValueError(f"cache object checksum mismatch: {sha256}")
    return cache_root / "objects" / "sha256" / sha256[:2] / sha256


@contextmanager
def pin_version(cache_root: Path, version_id: str) -> Iterator[Path]:
    """Hold a shared directory lock and refresh LRU on acquisition, even on 0555."""
    if not _VERSION.fullmatch(version_id):
        raise ValueError("invalid version id")
    with _directory(cache_root) as root:
        fcntl.flock(root, fcntl.LOCK_SH)
        with _directory("versions", root) as versions, _directory(version_id, versions) as version:
            fcntl.flock(version, fcntl.LOCK_SH)
            os.utime(version)
            fcntl.flock(root, fcntl.LOCK_UN)
            yield cache_root / "versions" / version_id


@dataclass(frozen=True)
class EvictionResult:
    bytes_used: int
    cap_bytes: int
    evicted: tuple[str, ...]
    locked: tuple[str, ...]

    @property
    def within_cap(self) -> bool:
        return self.bytes_used <= self.cap_bytes


def _inventory(store: int) -> dict[tuple[int, int], tuple[str, int]]:
    """Discard orphans first. Count each remaining inode once across all versions."""
    linked = {}
    for prefix in os.listdir(store):
        if not re.fullmatch(r"[0-9a-f]{2}", prefix):
            raise ValueError(f"invalid cache shard: {prefix}")
        with _directory(prefix, store) as shard:
            for name in os.listdir(shard):
                if not _SHA256.fullmatch(name) or not name.startswith(prefix):
                    raise ValueError(f"misplaced cache object: {name}")
                info = _regular(shard, name)
                if info.st_nlink == 1:
                    os.unlink(name, dir_fd=shard)
                    continue
                key = (info.st_dev, info.st_ino)
                if key in linked:
                    raise ValueError(f"multiple cache names for one object: {name}")
                linked[key] = (name, info.st_size)
    return linked


def _clear_version(directory: int) -> Iterator[tuple[int, int]]:
    """Remove read-only trees without chmod on shared files or following symlinks."""
    os.fchmod(directory, 0o700)
    for name in os.listdir(directory):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            with _directory(name, directory) as child:
                yield from _clear_version(child)
            os.rmdir(name, dir_fd=directory)
        else:
            os.unlink(name, dir_fd=directory)
            if info.st_nlink == 2:
                yield info.st_dev, info.st_ino


def _lru_order(versions: int) -> list[str]:
    order = []
    for name in os.listdir(versions):
        if _VERSION.fullmatch(name):
            with _directory(name, versions) as version:
                order.append((os.fstat(version).st_mtime_ns, name))
    return [name for _, name in sorted(order)]


def _evict_version(
    versions: int, name: str, store: int, linked: dict[tuple[int, int], tuple[str, int]]
) -> int | None:
    """Return bytes reclaimed, or None when a reader holds the version."""
    with _directory(name, versions) as version:
        try:
            fcntl.flock(version, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        reclaimed = 0
        for key in _clear_version(version):
            if key not in linked:
                continue
            digest, size = linked[key]
            with _directory(digest[:2], store) as shard:
                info = _regular(shard, digest)
                if (info.st_dev, info.st_ino) == key and info.st_nlink == 1:
                    os.unlink(digest, dir_fd=shard)
                    reclaimed += size
        os.rmdir(name, dir_fd=versions)
        return reclaimed


def evict_cache(cache_root: Path, cap_bytes: int | None = None) -> EvictionResult:
    """Trim existing objects by payload bytes. Report any shortfall without waiting on pins."""
    if cap_bytes is None:
        cap_bytes = int(os.environ.get("RESEARCH_STORE_CACHE_MAX_BYTES", DEFAULT_CAP_BYTES))
    if type(cap_bytes) is not int or cap_bytes < 0:
        raise ValueError("cap_bytes must be a nonnegative integer")
    evicted, locked = [], []
    with _directory(cache_root) as root:
        fcntl.flock(root, fcntl.LOCK_EX)
        if "objects" not in os.listdir(root):
            return EvictionResult(0, cap_bytes, (), ())
        with _directory("objects", root) as objects, _directory("sha256", objects) as store:
            linked = _inventory(store)
            used = sum(size for _, size in linked.values())
            if used <= cap_bytes or "versions" not in os.listdir(root):
                return EvictionResult(used, cap_bytes, (), ())
            with _directory("versions", root) as versions:
                for name in _lru_order(versions):
                    reclaimed = _evict_version(versions, name, store, linked)
                    if reclaimed is None:
                        locked.append(name)
                        continue
                    evicted.append(name)
                    used -= reclaimed
                    if used <= cap_bytes:
                        break
    return EvictionResult(used, cap_bytes, tuple(evicted), tuple(locked))
