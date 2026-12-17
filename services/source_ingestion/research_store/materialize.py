"""Materialize immutable research datasets into a hard-linked POSIX cache.

The cache root is the coordination lock for changes to the object/link graph.
Writers must hold it exclusively while installing objects and linking versions.
Readers pin a version directory for their entire use of the returned path.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import re
import stat
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Sequence

from .backends import Backend, ContentMismatch, LocalDirBackend, open_backend
from .manifest import (
    ManifestError, canonical_json, object_name, parse_dataset_list, parse_version_manifest, version_name,
)
from .publish import DEFAULT_FAMILY, SCOPES
from .verify import _read_manifest, has_verification_record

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
def pin_version(cache_root: Path, version_id: str, *, _locked_root: int | None = None) -> Iterator[Path]:
    """Hold a shared directory lock and refresh LRU on acquisition, even on 0555."""
    if not _VERSION.fullmatch(version_id):
        raise ValueError("invalid version id")
    # A materializer hands its writer lock directly to the pin, without an eviction gap.
    with (_directory(cache_root) if _locked_root is None else nullcontext(_locked_root)) as root:
        if _locked_root is None:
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


def _capacity(cap_bytes: int | None) -> int:
    if cap_bytes is None:
        cap_bytes = int(os.environ.get("RESEARCH_STORE_CACHE_MAX_BYTES", DEFAULT_CAP_BYTES))
    if type(cap_bytes) is not int or cap_bytes < 0:
        raise ValueError("cap_bytes must be a nonnegative integer")
    return cap_bytes


def evict_cache(cache_root: Path, cap_bytes: int | None = None) -> EvictionResult:
    """Trim existing objects by payload bytes. Report any shortfall without waiting on pins."""
    cap_bytes = _capacity(cap_bytes)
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


_DESCRIPTION = ".research_store_version.json"
_COMPLETE = ".complete"


def _resolve_version(
    backend: Backend, family: str, version: str, *,
    eligible: Callable[[Backend, str, str], bool] | None = None,
) -> str:
    """Select by name, optionally checking candidates from greatest to least."""
    if family not in SCOPES:
        raise ManifestError(f"unknown family: {family}")
    if version != "latest-verified":
        if not _VERSION.fullmatch(version):
            raise ManifestError("invalid version id")
        return version
    prefix = f"verified/{family}/"
    record = re.compile(rf"{re.escape(prefix)}(dv-[0-9]{{8}}T[0-9]{{6}}Z-{re.escape(family)}-[0-9a-f]{{12}})\.json")
    for name in sorted(backend.list(prefix), reverse=True):
        match = record.fullmatch(name)
        if match and (eligible is None or eligible(backend, family, match[1])):
            return match[1]
    raise ManifestError(f"no verified version for {family}")


def _selection(
    backend: Backend, family: str, version: str, datasets: Sequence[str] | None,
) -> tuple[bytes, dict[str, tuple[str, int]]]:
    manifest = parse_version_manifest(_read_manifest(backend, version_name(family, version), None))
    if manifest["family"] != family or manifest["dataset_version_id"] != version:
        raise ManifestError("version identity mismatch")
    available = manifest["datasets"]
    selected = sorted(set(available if datasets is None else datasets))
    if not selected or not set(selected) <= available.keys():
        raise ManifestError(f"empty or unknown dataset selection: {selected}")
    files: dict[str, tuple[str, int]] = {}
    for dataset in selected:
        summary = available[dataset]
        digest = summary["list_sha256"]
        entries = parse_dataset_list(_read_manifest(backend, object_name(digest), digest), digest)
        for field, actual in (("file_count", len(entries)), ("bytes", sum(e["size"] for e in entries))):
            if type(summary.get(field)) is not int or summary[field] != actual:
                raise ManifestError(f"{dataset} {field} mismatch")
        for entry in entries:
            path = entry["path"]
            parts = path.split("/")
            in_dataset = (len(parts) == 1 if dataset == SCOPES[family].root_dataset
                          else path.startswith(dataset + "/"))
            if (not in_dataset or parts[0] in {_DESCRIPTION, _COMPLETE} or path in files
                    or any(p in ("", ".", "..") or "\0" in p for p in parts)):
                raise ManifestError(f"invalid or duplicate path for {dataset}: {path!r}")
            files[path] = (entry["sha256"], entry["size"])
    description = canonical_json({"store_version_id": version, "datasets": selected, "checksum": manifest["checksum"]})
    return description, files


def _mkdir(path: Path) -> None:
    try:
        path.mkdir()
    except FileExistsError:
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise NotADirectoryError(path) from None


def _remove_tree(path: Path) -> None:
    with _directory(path) as directory:
        for _ in _clear_version(directory):
            pass
    path.rmdir()


def _matches(version: Path, description: bytes, files: dict[str, tuple[str, int]], root: Path) -> bool:
    """An exact hit requires the requested links, not just a completion marker."""
    with _directory(version) as fd:
        names = os.listdir(fd)
        if _COMPLETE not in names or _DESCRIPTION not in names:
            return False
        for name in (_COMPLETE, _DESCRIPTION):
            if stat.S_IMODE(_regular(fd, name).st_mode) != 0o444:
                raise ValueError(f"writable cache metadata: {name}")
        if (version / _COMPLETE).stat().st_size or (version / _DESCRIPTION).read_bytes() != description:
            return False
    seen = 0
    for directory, dirs, names in os.walk(version):
        base = Path(directory)
        if stat.S_IMODE(base.stat().st_mode) != 0o555 or any((base / d).is_symlink() for d in dirs):
            raise ValueError(f"invalid cache directory: {base}")
        for name in names:
            path = base / name
            rel = path.relative_to(version).as_posix()
            if rel in (_COMPLETE, _DESCRIPTION):
                continue
            if rel not in files or not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError(f"unexpected cache entry: {rel}")
            sha, _ = files[rel]
            if not path.samefile(root / object_name(sha)):
                raise ValueError(f"wrong object link: {rel}")
            seen += 1
    return seen == len(files)


def _install(
    root: Path, backend: Backend, version: Path, description: bytes, files: dict[str, tuple[str, int]],
) -> None:
    """Called only with the root writer lock. A failed replacement preserves the previous selection."""
    store = root / "objects" / "sha256"
    for path in (store.parent, store, version.parent):
        _mkdir(path)
    # Renaming a 0555 directory across parents requires write access to change "..".
    # Keep both trees next to their destination, including during crash recovery.
    staging = version.parent / ".downloads"
    tree = version.parent / ".building"
    retired = version.parent / ".retired"
    for leftover in (staging, tree, retired):
        if leftover.exists():
            _remove_tree(leftover)
    try:
        objects = {}
        for sha, size in files.values():
            if sha not in objects:
                name = object_name(sha)
                obj = root / name
                _mkdir(obj.parent)
                if not os.path.lexists(obj):
                    staging.mkdir(exist_ok=True)
                    download = staging / "download"
                    backend.get(name, download, sha)
                    download.rename(obj)
                objects[sha] = verify_cached_object(root, sha)
            if objects[sha].stat().st_size != size:
                raise ContentMismatch(f"object size mismatch: {sha}")

        exists = os.path.lexists(version)
        if exists and _matches(version, description, files, root):
            return
        with ExitStack() as locks:
            if exists:
                old = locks.enter_context(_directory(version))
                fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)
            tree.mkdir()
            for rel, (sha, _) in files.items():
                link = tree / rel
                link.parent.mkdir(parents=True, exist_ok=True)
                link.hardlink_to(objects[sha])
            marker = tree / _DESCRIPTION
            marker.write_bytes(description)
            marker.chmod(0o444)
            for directory, _, _ in os.walk(tree, topdown=False):
                if Path(directory) != tree:
                    os.chmod(directory, 0o555)
            (tree / _COMPLETE).touch(exist_ok=False)
            (tree / _COMPLETE).chmod(0o444)
            tree.chmod(0o555)
            if exists:
                version.rename(retired)
            try:
                tree.rename(version)
            except OSError:
                if exists:
                    retired.rename(version)
                raise
    finally:
        for leftover in (staging, tree, retired):
            if leftover.exists():
                _remove_tree(leftover)


@contextmanager
def materialize(
    version: str, backend: Backend, cache_root: str | Path, datasets: Sequence[str] | None = None,
    cap_bytes: int | None = None, *, family: str = DEFAULT_FAMILY,
) -> Iterator[Path]:
    """Yield the selected read-only store with a shared pin for the whole reader lifetime."""
    root = Path(cache_root)
    cap = _capacity(cap_bytes)
    if isinstance(backend, LocalDirBackend):
        source, target = backend.root.resolve(), root.resolve()
        if source.is_relative_to(target) or target.is_relative_to(source):
            raise ValueError("cache and local backend must be disjoint")
    version = _resolve_version(backend, family, version, eligible=has_verification_record)
    description, files = _selection(backend, family, version, datasets)
    unique_sizes = {sha: size for sha, size in files.values()}
    if sum(unique_sizes.values()) > cap:
        raise ValueError("selected objects exceed cache capacity")
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as pins:
        try:
            with _directory(root) as fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
                _install(root, backend, root / "versions" / version, description, files)
                path = pins.enter_context(pin_version(root, version, _locked_root=fd))
        except Exception:
            evict_cache(root, cap)
            raise
        result = evict_cache(root, cap)
        if not result.within_cap:
            pins.close()
            evict_cache(root, cap)
            raise BlockingIOError(f"cache capacity held by pinned versions: {result.locked}")
        yield path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m services.source_ingestion.research_store.materialize")
    parser.add_argument("--backend", required=True, help="local:<dir> or gcs:<bucket>")
    parser.add_argument("--cache", required=True)
    parser.add_argument("--version", required=True, help="version id or latest-verified")
    parser.add_argument("--family", default=DEFAULT_FAMILY)
    parser.add_argument("--dataset", action="append", help="repeat to select datasets (default: all)")
    args = parser.parse_args(argv)
    try:
        with materialize(args.version, open_backend(args.backend), args.cache, args.dataset, family=args.family) as path:
            print(path)
    except Exception as exc:  # CLI boundary
        print(f"materialize failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
