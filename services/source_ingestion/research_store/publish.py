"""Publisher: turns the working market data store into an immutable DatasetVersion (design sections 3 to 5, 8).

Order of writes: content objects, then dataset file lists, then the version manifest last. Nothing in the bucket is
overwritten or deleted. Nothing calls this on hosted yet; the CLI is the only entry point.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from .backends import Backend, BackendConflict, ContentMismatch, open_backend
from .manifest import (
    build_dataset_list, build_version_manifest, format_timestamp, object_name, parse_dataset_list,
    parse_version_manifest, serialize_version_manifest, version_name, version_prefix,
)

_CHUNK = 1 << 20
DEFAULT_FAMILY = "tw-market"
CACHE_RACY_NS = 2_000_000_000  # a file modified within 2 s of being hashed is not cached (it may still change)
CACHE_ENTRY_CAP = 200_000  # hash cache cap in entries; about 150 bytes each
STABLE_RETRIES = 5


# -- scope: declared once --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class StoreScope:
    """What ``tw-market`` publishes (design section 5)."""

    nested_roots: tuple[str, ...]  # a dataset is ``<root>/<name>`` under these
    excluded_top: tuple[str, ...]  # top-level names never published
    excluded_top_suffixes: tuple[str, ...]
    excluded_datasets: frozenset[str]
    excluded_file_names: frozenset[str]
    excluded_file_suffixes: tuple[str, ...]
    duplicate_of: Mapping[str, str]  # dataset -> the dataset whose rows it repeats
    root_dataset: str  # loose files directly under the store root

    def is_excluded_file(self, name: str) -> bool:
        return name in self.excluded_file_names or name.endswith(self.excluded_file_suffixes) or name.startswith(".tmp")


TW_MARKET_SCOPE = StoreScope(
    nested_roots=("keyed", "normalized", "features"),
    excluded_top=("raw", "state", "progress", "receipts"),
    excluded_top_suffixes=("_stage",),
    excluded_datasets=frozenset({
        "keyed/collector_social_posts", "normalized/collector_social_posts", "normalized/collector_news_articles"}),
    excluded_file_names=frozenset({".lock"}),
    excluded_file_suffixes=(".tmp", ".part", ".on", ".lock"),
    duplicate_of={
        "normalized/tw_price_daily": "daily_bars",
        "normalized/tw_institutional_flow": "keyed/tw_institutional_flow",
    },
    root_dataset="_root",
)
SCOPES = {DEFAULT_FAMILY: TW_MARKET_SCOPE}
MANIFEST_DIR = "_manifest"


class PublishError(RuntimeError):
    pass


class _Unstable(Exception):
    """One read of a date did not match its manifest (a writer swapped it meanwhile, or a part is damaged)."""


@dataclass
class PublishResult:
    status: str  # "published" | "unchanged"
    version_id: str | None
    parent_version_id: str | None
    datasets: int = 0
    files: int = 0
    bytes: int = 0
    objects_uploaded: int = 0
    lists_uploaded: int = 0
    changed_datasets: list[str] = field(default_factory=list)


# -- hash cache (a cache only: delete it at any time) --------------------------------------------------------------
class HashCache:
    """sqlite file keyed by path, valid while (size, mtime_ns, inode) are unchanged."""

    def __init__(self, path: str | Path, cap: int = CACHE_ENTRY_CAP) -> None:
        self.path = Path(path)
        self.cap = cap
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        self._db.execute("PRAGMA journal_mode=OFF")
        self._db.execute("PRAGMA synchronous=OFF")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS research_store_hash_cache (path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, inode INTEGER,"
            " sha256 TEXT, seen INTEGER)")
        self._run = int(time.time_ns())
        self.hits = 0

    def lookup(self, path: str, st: os.stat_result) -> str | None:
        row = self._db.execute("SELECT size, mtime_ns, inode, sha256 FROM research_store_hash_cache WHERE path=?", (path,)).fetchone()
        if row and row[:3] == (st.st_size, st.st_mtime_ns, st.st_ino):
            self._db.execute("UPDATE research_store_hash_cache SET seen=? WHERE path=?", (self._run, path))
            self.hits += 1
            return row[3]
        return None

    def store(self, path: str, st: os.stat_result, sha256: str, hashed_at_ns: int) -> None:
        if hashed_at_ns - st.st_mtime_ns < CACHE_RACY_NS:
            return
        self._db.execute("INSERT OR REPLACE INTO research_store_hash_cache VALUES (?,?,?,?,?,?)",
                         (path, st.st_size, st.st_mtime_ns, st.st_ino, sha256, self._run))

    def close(self, *, prune: bool) -> None:
        """After a complete run drop entries not seen in it; always enforce the cap (oldest first)."""
        if prune:
            self._db.execute("DELETE FROM research_store_hash_cache WHERE seen IS NOT ? ", (self._run,))
        count = self._db.execute("SELECT COUNT(*) FROM research_store_hash_cache").fetchone()[0]
        if count > self.cap:
            self._db.execute("DELETE FROM research_store_hash_cache WHERE path IN (SELECT path FROM research_store_hash_cache ORDER BY seen ASC LIMIT ?)",
                             (count - self.cap,))
        self._db.commit()
        self._db.close()


class Hasher:
    def __init__(self, cache: HashCache | None = None, hook: Callable[[str], None] | None = None) -> None:
        self.cache = cache
        self.hook = hook  # test hook: called with the store-relative path before a file is read
        self.files_hashed = 0
        self.bytes_hashed = 0

    def hash_file(self, rel: str, path: Path) -> tuple[str, int]:
        """Return ``(sha256, size)`` of the bytes read from one open file handle."""
        if self.hook:
            self.hook(rel)
        with open(path, "rb") as handle:
            st = os.fstat(handle.fileno())
            if self.cache is not None:
                cached = self.cache.lookup(rel, st)
                if cached:
                    return cached, st.st_size
            started = time.time_ns()
            digest = hashlib.sha256()
            size = 0
            while chunk := handle.read(_CHUNK):
                digest.update(chunk)
                size += len(chunk)
        self.files_hashed += 1
        self.bytes_hashed += size
        if self.cache is not None and size == st.st_size:
            self.cache.store(rel, st, digest.hexdigest(), started)
        return digest.hexdigest(), size


# -- enumeration -----------------------------------------------------------------------------------------------------
def _is_top_excluded(scope: StoreScope, name: str) -> bool:
    return name in scope.excluded_top or name.endswith(scope.excluded_top_suffixes)


def list_datasets(root: Path, scope: StoreScope) -> list[str]:
    """Dataset names present under ``root``, sorted. A directory under a nested root is one dataset each."""
    names: list[str] = []
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        if _is_top_excluded(scope, entry.name) or entry.name.startswith("."):
            continue
        if entry.is_dir(follow_symlinks=False):
            if entry.name in scope.nested_roots:
                for sub in sorted(os.scandir(entry.path), key=lambda e: e.name):
                    name = f"{entry.name}/{sub.name}"
                    if sub.is_dir(follow_symlinks=False) and name not in scope.excluded_datasets \
                            and not sub.name.startswith("."):
                        names.append(name)
            elif entry.name not in scope.excluded_datasets:
                names.append(entry.name)
        elif entry.is_file(follow_symlinks=False) and not scope.is_excluded_file(entry.name):
            if scope.root_dataset not in names:
                names.append(scope.root_dataset)
    return sorted(names)


def _walk_files(base: Path, scope: StoreScope) -> Iterator[Path]:
    for dirpath, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".tmp"))
        for name in sorted(files):
            path = Path(dirpath) / name
            if not scope.is_excluded_file(name) and path.is_file() and not path.is_symlink():
                yield path


def _dataset_files(root: Path, dataset: str, scope: StoreScope) -> Iterator[Path]:
    if dataset == scope.root_dataset:
        for entry in sorted(os.scandir(root), key=lambda e: e.name):
            if entry.is_file(follow_symlinks=False) and not scope.is_excluded_file(entry.name):
                yield Path(entry.path)
    else:
        yield from _walk_files(root / dataset, scope)


def _is_per_date(root: Path, dataset: str) -> bool:
    """A dataset with a ``_manifest`` directory follows the per-date manifest protocol: only committed dates (a
    ``date=*.json`` manifest and the parts it names) are content, even before the first date is committed."""
    return (root / dataset / MANIFEST_DIR).is_dir()


def _per_date_manifests(root: Path, dataset: str) -> list[Path]:
    manifest_dir = root / dataset / MANIFEST_DIR
    if not manifest_dir.is_dir():
        return []
    return sorted(p for p in manifest_dir.glob("date=*.json") if p.is_file())


def _date_set(root: Path, dataset: str, manifest_path: Path) -> tuple[bytes, list[tuple[str, Path, int | None]]]:
    """The manifest bytes of one date and the part files it names as ``(store-relative path, absolute path,
    declared bytes)``."""
    raw = manifest_path.read_bytes()
    try:
        doc = json.loads(raw)
        names = [(str(f["path"]), None if f.get("bytes") is None else int(f["bytes"])) for f in doc.get("files", ())]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PublishError(f"{manifest_path} is not a readable manifest: {exc}") from exc
    parts: list[tuple[str, Path, int | None]] = []
    for name, declared in names:
        rel = os.path.normpath(f"{dataset}/{name}")
        if rel.startswith("..") or os.path.isabs(rel) or not rel.startswith(f"{dataset}/"):
            raise PublishError(f"{manifest_path} names a path outside its dataset: {name}")
        parts.append((Path(rel).as_posix(), root / rel, declared))
    return raw, parts


def _trade_date(manifest_path: Path) -> str:
    return manifest_path.stem.split("=", 1)[1]


def _read_date(root: Path, dataset: str, manifest_path: Path, hasher: Hasher) -> tuple[bytes, list[dict[str, Any]]] | None:
    try:
        before, parts = _date_set(root, dataset, manifest_path)
        rel_manifest = manifest_path.relative_to(root).as_posix()
        day = [{"path": rel_manifest, "sha256": hashlib.sha256(before).hexdigest(), "size": len(before),
                "abs": manifest_path}]
        for rel, path, declared in parts:
            sha, size = hasher.hash_file(rel, path)
            if declared is not None and size != declared:
                # the bytes read must match the generation the manifest declares (the store's verify_day rule)
                raise _Unstable(f"{rel} has {size} bytes, its manifest declares {declared}")
            day.append({"path": rel, "sha256": sha, "size": size, "abs": path})
        if manifest_path.read_bytes() != before:
            return None
        return before, day
    except FileNotFoundError:
        return None  # a part or the manifest vanished: a writer swapped the date


def _collect_per_date(root: Path, dataset: str, hasher: Hasher) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Read each date as one consistent set. The part files of a generation are immutable and the manifest names
    them, so a date is accepted when the manifest read before hashing equals the one read after it and every part
    was read; otherwise the date is read again (a writer swapped it meanwhile). A date deleted meanwhile is skipped."""
    entries: list[dict[str, Any]] = []
    digests: dict[str, str] = {}
    for manifest_path in _per_date_manifests(root, dataset):
        problem = ""
        for _ in range(STABLE_RETRIES):
            try:
                got = _read_date(root, dataset, manifest_path, hasher)
            except _Unstable as exc:
                problem = str(exc)
                continue
            if got is None and not manifest_path.exists():
                break
            if got is not None:
                raw, day = got
                entries.extend(day)
                content_digest = json.loads(raw).get("content_digest")
                if content_digest:
                    digests[_trade_date(manifest_path)] = str(content_digest)
                break
        else:
            raise PublishError(f"{dataset} {manifest_path.name} did not match its manifest in {STABLE_RETRIES} reads"
                               + (f" ({problem})" if problem else ""))
    return entries, digests


def _collect_plain(root: Path, dataset: str, scope: StoreScope, hasher: Hasher) -> list[dict[str, Any]]:
    entries = []
    for path in _dataset_files(root, dataset, scope):
        rel = path.relative_to(root).as_posix()
        try:
            sha, size = hasher.hash_file(rel, path)
        except FileNotFoundError:
            continue  # removed between listing and reading
        entries.append({"path": rel, "sha256": sha, "size": size, "abs": path})
    return entries


def collect_dataset(root: Path, dataset: str, scope: StoreScope, hasher: Hasher) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if _is_per_date(root, dataset):
        return _collect_per_date(root, dataset, hasher)
    return _collect_plain(root, dataset, scope, hasher), {}


def scope_counts(root: str | Path, scope: StoreScope = TW_MARKET_SCOPE) -> dict[str, int]:
    """Dataset count, file count and bytes in scope. Reads manifests and file sizes only; hashes nothing."""
    root = Path(root)
    datasets = files = size = 0
    for dataset in list_datasets(root, scope):
        datasets += 1
        paths: list[Path]
        if _is_per_date(root, dataset):
            paths = []
            for manifest_path in _per_date_manifests(root, dataset):
                try:
                    _, parts = _date_set(root, dataset, manifest_path)
                except FileNotFoundError:
                    continue
                paths.append(manifest_path)
                paths.extend(path for _, path, _ in parts)
        else:
            paths = list(_dataset_files(root, dataset, scope))
        for path in paths:
            try:
                size += path.stat().st_size
                files += 1
            except FileNotFoundError:
                pass
    return {"datasets": datasets, "files": files, "bytes": size}


# -- publish ---------------------------------------------------------------------------------------------------------
def latest_version(backend: Backend, family: str) -> dict[str, Any] | None:
    names = backend.list(version_prefix(family))
    if not names:
        return None
    name = names[-1]  # ids start with a UTC timestamp, so the greatest name is the latest
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "manifest.json"
        backend.get(name, dest, None)  # a version manifest carries its own checksum, validated by the parse
        manifest = parse_version_manifest(dest.read_bytes())
    if version_name(family, manifest["dataset_version_id"]) != name:
        raise PublishError(f"{name} holds version {manifest['dataset_version_id']}")
    return manifest


def _next_created_at(now: datetime, parent: Mapping[str, Any] | None) -> str:
    """Version ids sort by their timestamp, so a child is always stamped after its parent (same second or a
    clock that went back: parent + 1 s). Then the greatest name is always the latest version."""
    stamp = format_timestamp(now)
    if parent and stamp <= parent["created_at"]:
        moment = datetime.strptime(parent["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        stamp = format_timestamp(moment + timedelta(seconds=1))
    return stamp


def _read_list(backend: Backend, sha256: str, tmp: Path) -> list[dict[str, Any]]:
    dest = tmp / f"list-{sha256}"
    if not dest.exists():
        backend.get(object_name(sha256), dest, sha256)
    return parse_dataset_list(dest.read_bytes(), sha256)


def _upload_missing(backend: Backend, entries: Sequence[Mapping[str, Any]], before: Mapping[str, Any] | None,
                    tmp: Path) -> int:
    """Create the content objects of ``entries`` that the parent's list of this dataset does not already hold.
    An existing object is trusted only when it holds the expected sha256: another content under the name raises
    ``BackendConflict`` and no version is written."""
    known: set[str] = set()
    if before:
        known = {e["sha256"] for e in _read_list(backend, before["list_sha256"], tmp)}
    uploaded = 0
    for entry in entries:
        sha = entry["sha256"]
        if sha in known:
            continue
        known.add(sha)
        name = object_name(sha)
        held = backend.held_sha256(name)
        if held is not None:
            if held != sha:
                raise BackendConflict(f"{name} holds sha256 {held!r}, not {sha}; refusing to publish")
            continue
        if backend.put_if_absent(name, entry["abs"], sha):
            uploaded += 1
    return uploaded


def writer_identity() -> dict[str, str]:
    return {
        "service": "source_ingestion.research_store",
        "git_sha": os.environ.get("GIT_SHA") or os.environ.get("PANTHEON_GIT_SHA") or "unknown",
        "host": socket.gethostname(),
    }


def _inside(path: Path, root: Path) -> bool:
    path, root = path.resolve(), root.resolve()
    return path == root or root in path.parents


def check_outputs_outside_store(root: Path, backend: Backend | None, hash_cache: str | Path | None) -> None:
    """An output (local backend directory, hash cache file) under the store root would be published as input."""
    outputs = []
    if backend is not None and getattr(backend, "root", None) is not None:
        outputs.append(("backend directory", Path(backend.root)))
    if hash_cache:
        outputs.append(("hash cache", Path(hash_cache)))
    for label, path in outputs:
        if _inside(path, root):
            raise PublishError(f"{label} {path} is inside the store root {root}; choose a path outside it")


def publish(
    store_root: str | Path, backend: Backend, family: str = DEFAULT_FAMILY, reason: str = "scheduled",
    known_defects: Sequence[str] = (), *, hash_cache: str | Path | None = None, now: datetime | None = None,
    writer: Mapping[str, Any] | None = None, hasher_hook: Callable[[str], None] | None = None,
) -> PublishResult:
    scope = SCOPES.get(family)
    if scope is None:
        raise PublishError(f"unknown family {family!r}")
    root = Path(store_root)
    if not root.is_dir():
        raise PublishError(f"store root {root} is not a directory")
    check_outputs_outside_store(root, backend, hash_cache)
    parent = latest_version(backend, family)
    cache = HashCache(hash_cache) if hash_cache else None
    hasher = Hasher(cache, hasher_hook)
    complete = False
    try:
        with tempfile.TemporaryDirectory(prefix="research-store-publish-") as tmp_name:
            tmp = Path(tmp_name)
            parent_lists = parent["datasets"] if parent else {}
            summary: dict[str, dict[str, Any]] = {}
            list_files: list[tuple[str, Path, str]] = []
            digests: dict[str, Any] = {}
            changed: list[str] = []
            result = PublishResult("unchanged", parent["dataset_version_id"] if parent else None,
                                   parent["dataset_version_id"] if parent else None)
            # 1. content objects (per dataset; a dataset whose list equals the parent's is already in the backend)
            for dataset in list_datasets(root, scope):
                before = parent_lists.get(dataset)
                for attempt in range(STABLE_RETRIES):
                    entries, day_digests = collect_dataset(root, dataset, scope, hasher)
                    data, list_sha = build_dataset_list(entries)
                    if before and before["list_sha256"] == list_sha:
                        break  # already in the backend
                    try:
                        uploaded = _upload_missing(backend, entries, before, tmp)
                    except (FileNotFoundError, ContentMismatch):
                        # a writer replaced a file after it was read (a date swapped meanwhile): read the dataset
                        # again, so a version holds one whole generation per date, never a mix
                        if attempt + 1 == STABLE_RETRIES:
                            raise PublishError(f"{dataset} kept changing during {STABLE_RETRIES} reads; run again") from None
                        continue
                    result.objects_uploaded += uploaded
                    changed.append(dataset)
                    break
                total = sum(e["size"] for e in entries)
                summary[dataset] = {"list_sha256": list_sha, "file_count": len(entries), "bytes": total,
                                    "duplicate_of": scope.duplicate_of.get(dataset)}
                if day_digests:
                    digests[dataset] = day_digests
                result.files += len(entries)
                result.bytes += total
                list_path = tmp / f"dataset-{len(list_files)}.gz"
                list_path.write_bytes(data)
                list_files.append((dataset, list_path, list_sha))
            same_set = parent is not None and set(summary) == set(parent_lists)
            if same_set and not changed:
                complete = True
                result.datasets = len(summary)
                return result
            # 2. dataset lists
            for dataset, list_path, list_sha in list_files:
                if parent_lists.get(dataset, {}).get("list_sha256") == list_sha:
                    continue
                if backend.put_if_absent(object_name(list_sha), list_path, list_sha):
                    result.lists_uploaded += 1
            # 3. the version manifest, last
            created = _next_created_at(now or datetime.now(timezone.utc), parent)
            manifest = build_version_manifest(
                family=family, datasets=summary, dataset_digests=digests,
                parent_version_id=parent["dataset_version_id"] if parent else None, created_at=created,
                writer=writer or writer_identity(), reason=reason, known_defects=known_defects)
            data, file_sha = serialize_version_manifest(manifest)
            manifest_file = tmp / "version.json"
            manifest_file.write_bytes(data)
            backend.put_if_absent(version_name(family, manifest["dataset_version_id"]), manifest_file, file_sha)
            result.status = "published"
            result.version_id = manifest["dataset_version_id"]
            result.datasets = len(summary)
            result.changed_datasets = changed
            complete = True
            return result
    finally:
        if cache is not None:
            cache.close(prune=complete)


# -- CLI -------------------------------------------------------------------------------------------------------------
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m services.source_ingestion.research_store.publish")
    parser.add_argument("--store", required=True, help="market data store root (the working store)")
    parser.add_argument("--backend", required=True, help="local:<dir> or gcs:<bucket>")
    parser.add_argument("--reason", required=True, help="initial_import | scheduled | correction:<task id>")
    parser.add_argument("--known-defect", action="append", default=[], dest="known_defects")
    parser.add_argument("--family", default=DEFAULT_FAMILY)
    parser.add_argument("--hash-cache", help="optional local hash cache file (a cache only; may be deleted)")
    parser.add_argument("--dry-run", action="store_true", help="upload nothing and hash nothing; print what is in scope")
    args = parser.parse_args(argv)
    if args.family not in SCOPES:
        parser.error(f"unknown family {args.family!r}")
    if args.dry_run:
        try:
            cache_path = args.hash_cache
            backend_root = args.backend[6:] if args.backend.startswith("local:") else None
            check_outputs_outside_store(Path(args.store), None, cache_path)
            if backend_root:
                check_outputs_outside_store(Path(args.store), None, backend_root)
        except PublishError as exc:
            print(f"publish failed: PublishError: {exc}", file=sys.stderr)
            return 1
        started = time.monotonic()
        counts = scope_counts(args.store, SCOPES[args.family])
        print(json.dumps({"dry_run": True, "family": args.family, **counts,
                          "seconds": round(time.monotonic() - started, 3)}, sort_keys=True))
        return 0
    try:
        build_version_manifest(family=args.family, datasets={}, dataset_digests={}, parent_version_id=None,
                               created_at=format_timestamp(datetime.now(timezone.utc)), writer={}, reason=args.reason,
                               known_defects=[])  # validates --reason before anything is read or written
        result = publish(args.store, open_backend(args.backend), args.family, args.reason, args.known_defects,
                         hash_cache=args.hash_cache)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"publish failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({k: v for k, v in result.__dict__.items()}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
