"""Read-only checks and create-only verification records for pinned versions."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .backends import Backend, ContentMismatch
from .manifest import (
    ManifestError, canonical_json, object_name, parse_dataset_list, parse_version_manifest,
    sha256_hex, version_name,
)


@dataclass(frozen=True)
class VersionObjectCheck:
    """Logical totals count every file reference. Objects count distinct payloads."""

    manifest: dict[str, Any]
    datasets: int
    files: int
    bytes: int
    objects_checked: int


def _read_manifest(backend: Backend, name: str, expected_sha256: str | None) -> bytes:
    with TemporaryDirectory(prefix="research-store-check-") as tmp:
        path = Path(tmp) / "manifest"
        backend.get(name, path, expected_sha256)
        return path.read_bytes()


def _record_name(family: str, version_id: str) -> str:
    return f"verified/{family}/{version_id}.json"


def _valid_verifier(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def has_verification_record(backend: Backend, family: str, version_id: str) -> bool:
    """Allow older records with only the verifier and distinct object count.

    The name binds the version. Any repeated identity must agree with it.
    """
    name = _record_name(family, version_id)
    try:
        record = json.loads(_read_manifest(backend, name, None))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    if not isinstance(record, dict) or not _valid_verifier(record.get("verifier")):
        return False
    counts = record.get("counts")
    return (
        isinstance(counts, dict) and "objects_checked" in counts
        and all(type(n) is int and n >= 0 for n in counts.values())
        and record.get("family", family) == family
        and record.get("dataset_version_id", version_id) == version_id
        and backend.exists(version_name(family, version_id))
    )


def _check_held_digest(backend: Backend, sha: str, reference: str) -> None:
    obj = object_name(sha)
    held = backend.held_sha256(obj)
    if held != sha:
        raise ContentMismatch(f"{obj} referenced by {reference} holds sha256 {held!r}")


def check_version_objects(backend: Backend, family: str, version_id: str) -> VersionObjectCheck:
    """Check both manifest levels and the backend's held digest for each payload.

    Local storage hashes bytes, while GCS reports object metadata. The caller
    still needs to recompute daily digests before recording verification.
    """
    name = version_name(family, version_id)
    manifest = parse_version_manifest(_read_manifest(backend, name, None))
    if manifest["family"] != family or manifest["dataset_version_id"] != version_id:
        raise ManifestError(f"version identity mismatch at {name}")

    checked: dict[str, int] = {}
    files = total_bytes = 0
    for dataset, summary in manifest["datasets"].items():
        digest = summary["list_sha256"]
        entries = parse_dataset_list(_read_manifest(backend, object_name(digest), digest), digest)
        size = sum(entry["size"] for entry in entries)
        for field, actual in (("file_count", len(entries)), ("bytes", size)):
            declared = summary.get(field)
            if type(declared) is not int or declared != actual:
                raise ManifestError(f"{dataset} {field} mismatch: manifest {declared!r}, list {actual}")

        for entry in entries:
            sha = entry["sha256"]
            if sha in checked:
                if checked[sha] != entry["size"]:
                    raise ManifestError(f"conflicting sizes for {sha} at {entry['path']}")
                continue
            _check_held_digest(backend, sha, entry["path"])
            checked[sha] = entry["size"]
        files += len(entries)
        total_bytes += size

    return VersionObjectCheck(manifest, len(manifest["datasets"]), files, total_bytes, len(checked))


def check_version(
    backend: Backend, family: str, version_id: str, cache_root: str | Path, cap_bytes: int | None = None,
) -> VersionObjectCheck:
    """Check a concrete version before the caller issues any verification record."""
    from ..daily_bars_store import DailyBarsStore, validate_trade_date
    from .materialize import materialize

    checked = check_version_objects(backend, family, version_id)
    # Reading a list with an expected hash validates its bytes independently
    # of the backend's metadata. Require both before certifying this version.
    for dataset, summary in checked.manifest["datasets"].items():
        _check_held_digest(backend, summary["list_sha256"], dataset)
    digests = checked.manifest["dataset_digests"]
    expected = digests.get("daily_bars") if isinstance(digests, dict) else None
    if not isinstance(expected, dict) or not expected:
        raise ManifestError("missing daily_bars digests")

    with materialize(version_id, backend, cache_root, ["daily_bars"], cap_bytes, family=family) as root:
        store = DailyBarsStore(root)
        dates = set(store.read_manifest_dates())
        if dates != expected.keys():
            raise ManifestError(
                f"daily_bars date mismatch: missing {sorted(expected.keys() - dates)}, "
                f"extra {sorted(dates - expected.keys())}"
            )
        for day in sorted(dates):
            manifest = store.read_manifest(day)
            if validate_trade_date(day) != day or not manifest or manifest.get("trade_date") != day:
                raise ManifestError(f"invalid daily_bars manifest for {day}")
            # Nested part paths come from the day manifest, independently of the version file list.
            for entry in manifest["files"]:
                part = Path(entry["path"])
                if part.is_absolute() or ".." in part.parts:
                    raise ManifestError(f"invalid daily_bars part path for {day}: {part}")
            rows = store._read_day_rows(manifest)
            if any(row["trade_date"] != day for row in rows.values()):
                raise ManifestError(f"daily_bars row date mismatch for {day}")
            actual = DailyBarsStore.day_digest(rows.values())
            if actual != expected[day] or actual != manifest.get("content_digest"):
                raise ManifestError(f"daily_bars digest mismatch for {day}")
    return checked


def verify(
    backend: Backend, family: str, version_id: str, cache_root: str | Path,
    *, verifier: str, cap_bytes: int | None = None,
) -> bool:
    """Recheck the version on every call. Return True for creation, False for an identical retry.

    A different verifier or different totals at the same name raise BackendConflict.
    """
    if not _valid_verifier(verifier):
        raise ValueError("verifier must be a nonempty identity")
    checked = check_version(backend, family, version_id, cache_root, cap_bytes)
    data = canonical_json({
        "dataset_version_id": version_id,
        "family": family,
        "verifier": verifier,
        "counts": {
            "datasets": checked.datasets,
            "files": checked.files,
            "bytes": checked.bytes,
            "objects_checked": checked.objects_checked,
        },
    }) + b"\n"
    with TemporaryDirectory(prefix="research-store-verify-") as tmp:
        path = Path(tmp) / "record.json"
        path.write_bytes(data)
        return backend.put_if_absent(_record_name(family, version_id), path, sha256_hex(data))
