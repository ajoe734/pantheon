"""Two-level DatasetVersion manifest (design section 5).

Level 1: one gzip-compressed file list per dataset (path, sha256, size per file, sorted by path), stored as an
ordinary content-addressed object. Level 2: the version manifest naming each dataset's list by sha256.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

MANIFEST_SCHEMA_VERSION = 1
STATE_FROZEN = "frozen"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_VERSION_ID = re.compile(r"^dv-(\d{8}T\d{6}Z)-([a-z0-9-]+)-([0-9a-f]{12})$")
_REASON = re.compile(r"^(initial_import|scheduled|correction:[A-Za-z0-9][A-Za-z0-9._-]*)$")


class ManifestError(ValueError):
    pass


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def object_name(sha256: str) -> str:
    if not _SHA256.match(sha256):
        raise ManifestError(f"invalid sha256: {sha256!r}")
    return f"objects/sha256/{sha256[:2]}/{sha256}"


def version_name(family: str, version_id: str) -> str:
    return f"versions/{family}/{version_id}.json"


def version_prefix(family: str) -> str:
    return f"versions/{family}/"


# -- level 1: dataset file list -------------------------------------------------------------------------------------
def build_dataset_list(entries: Sequence[Mapping[str, Any]]) -> tuple[bytes, str]:
    """Return ``(gzip bytes, sha256 of those bytes)``. One canonical JSON object per line, sorted by path; the gzip
    header carries no time so equal entries always give equal bytes."""
    ordered = sorted(entries, key=lambda e: e["path"])
    paths = [e["path"] for e in ordered]
    if len(set(paths)) != len(paths):
        raise ManifestError("duplicate path in dataset file list")
    body = b"".join(
        canonical_json({"path": e["path"], "sha256": e["sha256"], "size": int(e["size"])}) + b"\n" for e in ordered)
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=6, mtime=0) as gz:
        gz.write(body)
    data = buffer.getvalue()
    return data, sha256_hex(data)


def parse_dataset_list(data: bytes, expected_sha256: str | None = None) -> list[dict[str, Any]]:
    if expected_sha256 is not None and sha256_hex(data) != expected_sha256:
        raise ManifestError("dataset file list does not match its sha256")
    entries: list[dict[str, Any]] = []
    try:
        text = gzip.decompress(data).decode("utf-8")
        for line in text.splitlines():
            item = json.loads(line)
            if not (isinstance(item, dict) and set(item) == {"path", "sha256", "size"}
                    and isinstance(item["path"], str) and isinstance(item["sha256"], str)
                    and _SHA256.fullmatch(item["sha256"])
                    and type(item["size"]) is int and item["size"] >= 0):
                raise ManifestError("malformed dataset file list entry")
            if entries and item["path"] <= entries[-1]["path"]:
                raise ManifestError("dataset file list paths must be unique and sorted")
            entries.append(item)
    except (OSError, EOFError, ValueError) as exc:
        if isinstance(exc, ManifestError):
            raise
        raise ManifestError(f"dataset file list is not readable: {exc}") from exc
    return entries


# -- level 2: version manifest --------------------------------------------------------------------------------------
def _checksum_body(manifest: Mapping[str, Any]) -> dict[str, Any]:
    # The version id embeds the first 12 hex of the checksum, so it cannot be part of the checksummed body.
    return {k: v for k, v in manifest.items() if k not in ("checksum", "dataset_version_id")}


def manifest_checksum(manifest: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_json(_checksum_body(manifest)))


def format_timestamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def derive_version_id(created_at: str, family: str, checksum: str) -> str:
    stamp = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y%m%dT%H%M%SZ")
    return f"dv-{stamp}-{family}-{checksum[:12]}"


def build_version_manifest(
    *, family: str, datasets: Mapping[str, Mapping[str, Any]], dataset_digests: Mapping[str, Any],
    parent_version_id: str | None, created_at: str, writer: Mapping[str, Any], reason: str,
    known_defects: Sequence[str],
) -> dict[str, Any]:
    if not _REASON.match(reason):
        raise ManifestError(f"reason must be initial_import, scheduled or correction:<task id>, got {reason!r}")
    body: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "family": family,
        "state": STATE_FROZEN,
        "parent_version_id": parent_version_id,
        "created_at": created_at,
        "writer": dict(writer),
        "reason": reason,
        "known_defects": list(known_defects),
        "datasets": {
            name: {
                "list_sha256": d["list_sha256"], "file_count": int(d["file_count"]), "bytes": int(d["bytes"]),
                "duplicate_of": d.get("duplicate_of"),
            }
            for name, d in sorted(datasets.items())
        },
        "dataset_digests": json.loads(canonical_json(dataset_digests)),
    }
    checksum = manifest_checksum(body)
    return {**body, "checksum": checksum, "dataset_version_id": derive_version_id(created_at, family, checksum)}


def serialize_version_manifest(manifest: Mapping[str, Any]) -> tuple[bytes, str]:
    data = canonical_json(manifest) + b"\n"
    return data, sha256_hex(data)


def parse_version_manifest(data: bytes) -> dict[str, Any]:
    """Parse and validate: schema, state, checksum and the version id derived from it."""
    try:
        manifest = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise ManifestError(f"version manifest is not JSON: {exc}") from exc
    required = ("schema_version", "family", "state", "parent_version_id", "created_at", "writer", "reason",
                "known_defects", "datasets", "dataset_digests", "checksum", "dataset_version_id")
    if not isinstance(manifest, dict) or any(k not in manifest for k in required):
        raise ManifestError("version manifest is missing fields")
    if manifest["schema_version"] != MANIFEST_SCHEMA_VERSION or manifest["state"] != STATE_FROZEN:
        raise ManifestError("unsupported schema_version or state")
    if manifest_checksum(manifest) != manifest["checksum"]:
        raise ManifestError("version manifest checksum mismatch")
    match = _VERSION_ID.match(str(manifest["dataset_version_id"]))
    try:
        derived = derive_version_id(manifest["created_at"], manifest["family"], manifest["checksum"])
    except ValueError as exc:
        raise ManifestError(f"bad created_at: {exc}") from exc
    if not match or manifest["dataset_version_id"] != derived:
        raise ManifestError("dataset_version_id does not match the checksum")
    for name, entry in manifest["datasets"].items():
        if not _SHA256.match(str(entry.get("list_sha256"))):
            raise ManifestError(f"dataset {name} has no valid list_sha256")
    return manifest
