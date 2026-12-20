"""Create-only object backends of the research data store (design section 4).

The interface has no delete and no overwrite method: a name is written once. Writing a name again with the same
content succeeds without effect; with different content it raises ``BackendConflict``.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

SHA256_METADATA_KEY = "pantheon_sha256"  # custom object metadata, docs/plans/system-simplification-20260906/storage-topology-decision.md
_CHUNK = 1 << 20
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._=@+,:-]*(/[A-Za-z0-9][A-Za-z0-9._=@+,:-]*)*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class BackendError(RuntimeError):
    pass


class BackendConflict(BackendError):
    """The name exists with other content."""


class ContentMismatch(BackendError):
    """Bytes read do not hash to the expected sha256 (file changed after hashing, or a corrupt object)."""


def check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.match(name) or ".." in name.split("/"):
        raise BackendError(f"invalid object name: {name!r}")
    return name


def check_sha256(value: str) -> str:
    if not isinstance(value, str) or not _SHA256.match(value):
        raise BackendError(f"invalid sha256: {value!r}")
    return value


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


class Backend(ABC):
    """Create-only store. No delete, no overwrite."""

    @abstractmethod
    def put_if_absent(self, name: str, file: str | Path, sha256: str) -> bool:
        """Create ``name`` from ``file``. True when created; False when it already held the same content.
        Raises ``ContentMismatch`` when ``file`` does not hash to ``sha256`` and ``BackendConflict`` when the name
        holds other content."""

    @abstractmethod
    def get(self, name: str, dest: str | Path, expected_sha256: str | None) -> None:
        """Download ``name`` to ``dest`` (which must not exist); the content is verified before ``dest`` appears.
        ``expected_sha256=None`` is for version manifests, which are named by id and carry their own checksum: the
        GCS backend then checks against the object's ``pantheon_sha256`` metadata, the local one does not check."""

    @abstractmethod
    def exists(self, name: str) -> bool: ...

    @abstractmethod
    def held_sha256(self, name: str) -> str | None:
        """The sha256 of the content held under ``name`` (verified for the local backend, the object's
        ``pantheon_sha256`` metadata for GCS), or None when the name is absent. Lets a caller refuse a name that
        holds other content before relying on it."""

    @abstractmethod
    def list(self, prefix: str) -> list[str]:
        """Sorted names that start with ``prefix``."""


def _copy_verified(src: str | Path, dst_fd: int, expected: str | None) -> None:
    digest = hashlib.sha256()
    with os.fdopen(dst_fd, "wb") as out, open(src, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    if expected is not None and digest.hexdigest() != expected:
        raise ContentMismatch(f"{src} hashes to {digest.hexdigest()}, expected {expected}")


class LocalDirBackend(Backend):
    """Directory backend for tests and dry runs. A file is written under a temporary name created with O_EXCL
    (mode 0444) and then linked to its final name, so a name is never visible half written and never replaced."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._tmp = self.root / ".tmp"

    def _path(self, name: str) -> Path:
        return self.root / check_name(name)

    def put_if_absent(self, name: str, file: str | Path, sha256: str) -> bool:
        check_sha256(sha256)
        final = self._path(name)
        final.parent.mkdir(parents=True, exist_ok=True)
        self._tmp.mkdir(exist_ok=True)
        tmp = self._tmp / f"{uuid.uuid4().hex}.part"
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o444)
        try:
            _copy_verified(file, fd, sha256)
            os.chmod(tmp, 0o444)  # os.open applies the process umask.
            try:
                os.link(tmp, final)
            except FileExistsError:
                existing = file_sha256(final)
                if existing != sha256:
                    raise BackendConflict(f"{name} exists with sha256 {existing}, not {sha256}") from None
                return False
            return True
        finally:
            tmp.unlink(missing_ok=True)

    def get(self, name: str, dest: str | Path, expected_sha256: str | None) -> None:
        src = self._path(name)
        if expected_sha256 is not None:
            check_sha256(expected_sha256)
        dest = Path(dest)
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.part")
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o444)
        try:
            _copy_verified(src, fd, expected_sha256)
            os.chmod(tmp, 0o444)
            os.link(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

    def exists(self, name: str) -> bool:
        return self._path(name).is_file()

    def held_sha256(self, name: str) -> str | None:
        path = self._path(name)
        return file_sha256(path) if path.is_file() else None

    def list(self, prefix: str) -> list[str]:
        found: list[str] = []
        for base, dirs, files in os.walk(self.root):
            if Path(base) == self.root:
                dirs[:] = [d for d in dirs if d != ".tmp"]
            for file in files:
                name = (Path(base) / file).relative_to(self.root).as_posix()
                if name.startswith(prefix):
                    found.append(name)
        return sorted(found)


class GcsBackend(Backend):
    """Google Cloud Storage backend. Credentials are the Application Default Credentials only: no key file and no
    secret in configuration. Every upload carries ``if_generation_match=0`` and the ``pantheon_sha256`` metadata."""

    def __init__(self, bucket: str, *, client: Any = None) -> None:
        if not bucket:
            raise BackendError("bucket name is required")
        if client is None:
            from google.cloud import storage  # imported here: tests and the local backend need no cloud library

            client = storage.Client()  # Application Default Credentials
        self._client = client
        self.bucket_name = bucket
        self._bucket = client.bucket(bucket)

    def put_if_absent(self, name: str, file: str | Path, sha256: str) -> bool:
        from google.api_core.exceptions import PreconditionFailed

        check_name(name)
        check_sha256(sha256)
        # A name is derived from content: upload only bytes that hash to the declared sha256. The source path is
        # mutable, so copy it once into a private snapshot while hashing, then upload that snapshot.
        with tempfile.TemporaryDirectory(prefix="research-store-put-") as snap_dir:
            snapshot = Path(snap_dir) / "snapshot"
            fd = os.open(snapshot, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            _copy_verified(file, fd, sha256)
            blob = self._bucket.blob(name)
            blob.metadata = {SHA256_METADATA_KEY: sha256}
            try:
                blob.upload_from_filename(str(snapshot), if_generation_match=0, checksum="crc32c")
                return True
            except PreconditionFailed:
                held = self.held_sha256(name)
                if held != sha256:
                    raise BackendConflict(f"{name} exists with {SHA256_METADATA_KEY}={held!r}, not {sha256}") from None
                return False

    def get(self, name: str, dest: str | Path, expected_sha256: str | None) -> None:
        check_name(name)
        dest = Path(dest)
        if dest.exists():
            raise BackendError(f"{dest} exists")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=dest.parent)
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            blob = self._bucket.blob(name)
            blob.download_to_filename(str(tmp))
            if expected_sha256 is None:
                meta = self._bucket.get_blob(name)
                expected_sha256 = (getattr(meta, "metadata", None) or {}).get(SHA256_METADATA_KEY)
                if not expected_sha256:
                    raise ContentMismatch(f"{name} has no {SHA256_METADATA_KEY} metadata to check against")
            check_sha256(expected_sha256)
            actual = file_sha256(tmp)
            if actual != expected_sha256:
                raise ContentMismatch(f"{name} hashes to {actual}, expected {expected_sha256}")
            os.chmod(tmp, 0o444)
            os.link(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

    def exists(self, name: str) -> bool:
        return bool(self._bucket.blob(check_name(name)).exists())

    def held_sha256(self, name: str) -> str | None:
        existing = self._bucket.get_blob(check_name(name))
        if existing is None:
            return None
        return (getattr(existing, "metadata", None) or {}).get(SHA256_METADATA_KEY) or ""

    def list(self, prefix: str) -> list[str]:
        return sorted(blob.name for blob in self._client.list_blobs(self.bucket_name, prefix=prefix))


def open_backend(spec: str) -> Backend:
    """``local:<dir>`` or ``gcs:<bucket>``."""
    kind, _, target = spec.partition(":")
    if kind == "local" and target:
        return LocalDirBackend(target)
    if kind == "gcs" and target:
        return GcsBackend(target)
    raise BackendError(f"backend must be local:<dir> or gcs:<bucket>, got {spec!r}")
