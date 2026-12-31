"""Bundle writer, manifest generator, and integrity verifier (SD §6.5, §6.6, §7.2)."""

from __future__ import annotations

import fcntl
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

from .config import SourceFetchPolicy, load_collector_config
from .privacy import assert_privacy_compliant, scrub_item_pii
from .state import CollectorStateStore

BUNDLE_SCHEMA_VERSION = "collector_bundle.v1"
VALID_BUNDLE_STATUSES = frozenset({"complete", "partial", "paused"})

# One archive per packed bundle, next to manifest.json and items.jsonl. The final name only ever
# appears through an atomic rename of a fully verified file; dot names are never served.
RAW_ARCHIVE_NAME = "raw.zip"
_RAW_ARCHIVE_PARTIAL = ".raw.zip.partial"
_PRUNING_PREFIX = ".pruning-"
_COMPONENT_RUN_PREFIX = "volume-components-"
_COMPONENT_SOURCE_ID = "collector-tw-twse-price-history"
_COMPONENT_RETENTION_DAYS = 730  # floor: a shorter archive_retention_days never applies to components
_COMPONENT_RUN_ID_RE = re.compile(r"\Avolume-components-[A-Za-z0-9._-]+\Z")
_COMPONENT_DAILY_RUN_ID_RE = re.compile(r"\Avolume-components-(\d{4}-\d{2}-\d{2})\Z")
_COMPONENT_SYMBOL_RE = re.compile(r"\A[0-9A-Z]{4,6}\Z")
_COMPONENT_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_COMPONENT_RUN_ID_MAX_LEN = 44
_VOLUME_COMPONENT_REPORT_SPECS: Mapping[str, tuple[str, str, str, str | None]] = {
    "intraday_odd": ("TWTC7U", "/rwd/zh/afterTrading/TWTC7U", "shares", None),
    "afterhours_odd": ("TWT53U", "/rwd/zh/afterTrading/TWT53U", "shares", None),
    "afterhours_fixed": ("BFT41U", "/rwd/zh/afterTrading/BFT41U", "lots", "ALLBUT0999"),
    "block": ("BFIAUU", "/rwd/zh/block/BFIAUU", "shares", "S"),
}
# Present from before the first file until the index lists the bundle.
PUBLISHING_MARKER = ".publishing"
_REPORT_LIMIT = 50
# A zip of blocks/<n> members plus index.json. Raw files are ~1 KB each, so one zip member per file saves
# almost nothing (1.2x on a full TWSE page); whole files concatenated into blocks compress 8x or better and
# one file still costs only one block to read.
_RAW_ARCHIVE_SCHEMA = "collector_raw_archive.v1"
_RAW_BLOCK_BYTES = 256 * 1024
_ARCHIVE_READ_ERRORS = (
    zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, ValueError, KeyError, TypeError, IndexError)


logger = logging.getLogger(__name__)


class BundleIntegrityError(ValueError):
    """Raised when a bundle manifest or raw file fails integrity verification."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_bundle_sha256(content_hashes: Sequence[str]) -> str:
    """Compute bundle_sha256 over the sorted item content_sha256 values joined by newline."""
    normalized = sorted(str(h).strip().lower() for h in content_hashes)
    return hashlib.sha256("\n".join(normalized).encode("utf-8")).hexdigest()


def utc_iso(dt: datetime | None = None) -> str:
    target = dt or datetime.now(timezone.utc)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return target.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class CollectedItem:
    item_id: str
    url: str
    fetched_at: str
    published_at: str | None
    text: str | None
    lang: str
    hashed_author: str | None
    metrics: Mapping[str, Any] = field(default_factory=dict)
    raw_bytes: bytes = b""
    raw_extension: str = "bin"
    http_status: int = 200
    extra_fields: Mapping[str, Any] = field(default_factory=dict)
    forbidden_literals: tuple[str, ...] = ()
    require_hashed_author: bool = False

    def to_jsonl_dict(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "id": self.item_id,
            "url": self.url,
            "fetched_at": self.fetched_at,
            "published_at": self.published_at,
            "text": self.text,
            "lang": self.lang,
            "hashed_author": self.hashed_author,
            "metrics": dict(self.metrics),
        }
        for k, v in self.extra_fields.items():
            if k not in base:
                base[k] = v
        scrubbed = scrub_item_pii(base)
        assert_privacy_compliant(
            scrubbed,
            raw_bytes=self.raw_bytes,
            forbidden_literals=self.forbidden_literals,
            require_hashed_author=self.require_hashed_author,
        )
        return scrubbed


def trade_date_digests(items: Sequence[CollectedItem]) -> dict[str, str]:
    """One digest per trade date over (item_id, content_sha256); empty unless every item names its date."""
    days: dict[str, list[str]] = {}
    for item in items:
        day = item.extra_fields.get("trade_date")
        if not isinstance(day, str) or not day:
            return {}
        days.setdefault(day, []).append(f"{str(item.item_id).strip()} {sha256_hex(item.raw_bytes)}")
    return {day: sha256_hex("\n".join(sorted(rows)).encode("utf-8")) for day, rows in days.items()}


@dataclass(frozen=True)
class WrittenBundle:
    source_id: str
    date: str
    run_id: str
    bundle_dir: Path
    manifest_path: Path
    items_path: Path
    manifest: Mapping[str, Any]


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def measure_component_bundle_bytes(
    *,
    policy: SourceFetchPolicy,
    collector_version: str,
    run_id: str,
    items: Sequence[CollectedItem],
    started_at: str,
    finished_at: str,
    status: str = "complete",
    request_scope: Mapping[str, Any] | None = None,
) -> tuple[dict[str, int], int, list[tuple[str, int]]]:
    """Measure exact serialized items/manifest bytes and raw file sizes before writing a component bundle.

    Returns ``(raw_by_date, shared_bytes, loose_raw_sizes)``.
    """
    manifest_items: list[dict[str, Any]] = []
    jsonl_lines: list[str] = []
    raw_by_date: dict[str, int] = {}
    unique_raw_sizes: dict[str, int] = {}
    seen_ids: set[str] = set()

    for item in items:
        item_id = str(item.item_id).strip()
        if not item_id or item_id in seen_ids:
            raise ValueError(f"duplicate or empty item_id in bundle: {item_id!r}")
        seen_ids.add(item_id)

        row_dict = item.to_jsonl_dict()
        ext = str(item.raw_extension or "bin").lstrip(".").lower()
        content_hash = sha256_hex(item.raw_bytes)
        raw_rel_path = f"raw/{content_hash}.{ext}"
        raw_size = len(item.raw_bytes)
        unique_raw_sizes.setdefault(raw_rel_path, raw_size)
        day = str(item.extra_fields.get("trade_date"))
        raw_by_date[day] = raw_by_date.get(day, 0) + raw_size

        manifest_items.append(
            {
                "item_id": item_id,
                "url": item.url,
                "http_status": int(item.http_status),
                "content_sha256": content_hash,
                "raw_path": raw_rel_path,
                "bytes": raw_size,
            }
        )
        jsonl_lines.append(json.dumps(row_dict, sort_keys=True, ensure_ascii=False))

    items_bytes = (("\n".join(jsonl_lines) + "\n") if jsonl_lines else "").encode("utf-8")
    bundle_hash = compute_bundle_sha256([m["content_sha256"] for m in manifest_items])
    manifest: dict[str, Any] = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "source_id": policy.source_id,
        "run_id": run_id,
        "collector_version": collector_version,
        "started_at": started_at,
        "finished_at": finished_at,
        "fetch_policy_hash": policy.policy_hash,
        "robots_decision": policy.robots_decision,
        "terms_ref": policy.terms_ref,
        "attribution": policy.attribution,
        "items": manifest_items,
        "status": status,
        "bundle_sha256": bundle_hash,
        "items_sha256": sha256_hex(items_bytes),
    }
    if request_scope is not None:
        manifest["request_scope"] = dict(request_scope)
    manifest_bytes = len((json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
    return raw_by_date, len(items_bytes) + manifest_bytes, list(unique_raw_sizes.items())


class BundleWriter:
    """Writes collector bundles and maintains bundles/index.json and status.json."""

    publishing_marker: str | None = None  # set by writers whose interrupted directories may be removed

    def __init__(self, root_dir: Path | str, *, collector_version: str = "1.0.0",
                 policies: Mapping[str, SourceFetchPolicy] | None = None,
                 state_store: CollectorStateStore | None = None) -> None:
        self.root_dir = Path(root_dir)
        self.state_store = state_store or CollectorStateStore(self.root_dir / "state" / "collector-state.json")
        self.bundles_dir = self.root_dir / "bundles"
        self.collector_version = collector_version
        self.policies = dict(policies if policies is not None else load_collector_config(env={}).sources)

    def write_bundle(
        self,
        *,
        policy: SourceFetchPolicy,
        run_id: str,
        items: Sequence[CollectedItem],
        status: str = "complete",
        paused_reason: str | None = None,
        started_at: datetime | str | None = None,
        finished_at: datetime | str | None = None,
        run_date: str | None = None,
        skipped_count: int = 0,
        reason: str | None = None,
        source_url: str | None = None,
        request_scope: Mapping[str, Any] | None = None,
        skip_unchanged: bool = True,
    ) -> WrittenBundle:
        """A complete run of trade-date items that all match the kept bundles writes nothing and returns
        the kept bundle, as long as the source's newest published bundle is under 3/4 of a cadence old.
        Otherwise a bundle is written, hard-linking every raw file a kept bundle of that date holds."""
        if status not in VALID_BUNDLE_STATUSES:
            raise ValueError(f"bundle status must be one of {sorted(VALID_BUNDLE_STATUSES)}, got {status!r}")
        if "/" in run_id or ".." in run_id or not run_id.strip():
            raise ValueError(f"invalid run_id: {run_id!r}")

        started_iso = started_at if isinstance(started_at, str) else utc_iso(started_at)
        finished_iso = finished_at if isinstance(finished_at, str) else utc_iso(finished_at)
        date_str = run_date or finished_iso[:10]

        digests: dict[str, str] = {}
        if status == "complete" and not self.publishing_marker and not run_id.startswith(_COMPONENT_RUN_PREFIX):
            digests = trade_date_digests(items)
        if digests and skip_unchanged:
            unchanged = self._check_unchanged(
                policy=policy, digests=digests, finished_iso=finished_iso, skipped_count=skipped_count)
            if unchanged is not None:
                return unchanged
        # Only a hint for hard links: raw names are content hashes, and a link that fails is written.
        kept = self.state_store.kept_bundles(policy.source_id) if digests else {}

        bundle_dir = self.bundles_dir / policy.source_id / date_str / run_id
        raw_dir = bundle_dir / "raw"
        if run_id.startswith(_COMPONENT_RUN_PREFIX) and (
            bundle_dir.exists() or any((self.bundles_dir / policy.source_id).glob(f"*/{glob.escape(run_id)}"))
        ):
            raise ValueError(f"volume components bundle {run_id!r} is already stored; not overwritten")
        bundle_dir.mkdir(parents=True, exist_ok=True)
        if self.publishing_marker:
            (bundle_dir / self.publishing_marker).touch()
        raw_dir.mkdir(parents=True, exist_ok=True)

        manifest_items: list[dict[str, Any]] = []
        jsonl_lines: list[str] = []
        seen_ids: set[str] = set()

        for item in items:
            item_id = str(item.item_id).strip()
            if not item_id or item_id in seen_ids:
                raise ValueError(f"duplicate or empty item_id in bundle: {item_id!r}")
            seen_ids.add(item_id)

            row_dict = item.to_jsonl_dict()
            ext = str(item.raw_extension or "bin").lstrip(".").lower()
            content_hash = sha256_hex(item.raw_bytes)
            raw_rel_path = f"raw/{content_hash}.{ext}"
            raw_file_path = bundle_dir / raw_rel_path
            # Never write in place: the path may already be a hard link shared with a published bundle.
            raw_file_path.unlink(missing_ok=True)
            earlier = kept.get(str(item.extra_fields.get("trade_date")))
            if not (earlier and self._link_raw(policy.source_id, earlier, raw_file_path)):
                raw_file_path.write_bytes(item.raw_bytes)

            manifest_items.append(
                {
                    "item_id": item_id,
                    "url": item.url,
                    "http_status": int(item.http_status),
                    "content_sha256": content_hash,
                    "raw_path": raw_rel_path,
                    "bytes": len(item.raw_bytes),
                }
            )
            jsonl_lines.append(json.dumps(row_dict, sort_keys=True, ensure_ascii=False))

        bundle_hash = compute_bundle_sha256([m["content_sha256"] for m in manifest_items])

        manifest: dict[str, Any] = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "source_id": policy.source_id,
            "run_id": run_id,
            "collector_version": self.collector_version,
            "started_at": started_iso,
            "finished_at": finished_iso,
            "fetch_policy_hash": policy.policy_hash,
            "robots_decision": policy.robots_decision,
            "terms_ref": policy.terms_ref,
            "attribution": policy.attribution,
            "items": manifest_items,
            "status": status,
            "bundle_sha256": bundle_hash,
        }
        if paused_reason:
            manifest["paused_reason"] = paused_reason
        if reason:
            manifest["reason"] = reason
        if source_url:
            manifest["source_url"] = source_url
        if request_scope is not None:
            manifest["request_scope"] = dict(request_scope)

        items_path = bundle_dir / "items.jsonl"
        items_text = ("\n".join(jsonl_lines) + "\n") if jsonl_lines else ""
        items_path.write_text(items_text, encoding="utf-8")
        if run_id.startswith(_COMPONENT_RUN_PREFIX):  # checked before the archived bundle expires
            manifest["items_sha256"] = sha256_hex(items_text.encode("utf-8"))
        manifest_path = bundle_dir / "manifest.json"
        _atomic_write_json(manifest_path, manifest)

        # One transaction: a concurrent check never sees the index ahead of kept_bundles or status.
        with self.state_store.transaction():
            self._update_index(
                source_id=policy.source_id,
                date_str=date_str,
                run_id=run_id,
                finished_at=finished_iso,
                status=status,
                bundle_sha256=bundle_hash,
            )
            if digests:
                self.state_store.record_kept_bundles(policy.source_id, {
                    day: {"date": date_str, "run_id": run_id, "digest": digest,
                          "checked_at": finished_iso, "checked_run_count": 0}
                    for day, digest in digests.items()
                })
            if self.publishing_marker:
                (bundle_dir / self.publishing_marker).unlink(missing_ok=True)
            self.update_host_status(
                source_id=policy.source_id,
                status=status,
                last_run_at=finished_iso,
                last_run_id=run_id,
                paused_reason=paused_reason,
                cadence_seconds=policy.cadence_seconds,
                skipped_count=skipped_count,
                reason=reason,
            )

        return WrittenBundle(
            source_id=policy.source_id,
            date=date_str,
            run_id=run_id,
            bundle_dir=bundle_dir,
            manifest_path=manifest_path,
            items_path=items_path,
            manifest=manifest,
        )

    def _kept_dir(self, source_id: str, entry: Mapping[str, Any]) -> Path:
        return self.bundles_dir / source_id / str(entry.get("date")) / str(entry.get("run_id"))

    def _link_raw(self, source_id: str, earlier: Mapping[str, Any], target: Path) -> bool:
        """Reuse the kept bundle's loose raw file (same name, same bytes); False means write it."""
        try:
            os.link(self._kept_dir(source_id, earlier) / "raw" / target.name, target)
        except OSError:  # packed, pruned, already there, or no hard links here
            return False
        return True

    def _check_unchanged(
        self, *, policy: SourceFetchPolicy, digests: Mapping[str, str], finished_iso: str, skipped_count: int,
    ) -> WrittenBundle | None:
        with self.state_store.transaction():
            return self._check_unchanged_locked(
                policy=policy, digests=digests, finished_iso=finished_iso, skipped_count=skipped_count)

    def _check_unchanged_locked(
        self, *, policy: SourceFetchPolicy, digests: Mapping[str, str], finished_iso: str, skipped_count: int,
    ) -> WrittenBundle | None:
        kept = self.state_store.kept_bundles(policy.source_id)
        if any(kept.get(day, {}).get("digest") != digest for day, digest in digests.items()):
            return None
        holders = {day: self._kept_dir(policy.source_id, kept[day]) for day in digests}
        if not all((path / "manifest.json").is_file() for path in holders.values()):
            return None
        # Hosted verifies status.json against the newest published bundle, so status keeps naming it.
        try:
            index = json.loads((self.bundles_dir / "index.json").read_text(encoding="utf-8"))
            newest = max(
                (e for e in index["bundles"] if e.get("source_id") == policy.source_id
                 and not str(e.get("run_id")).startswith(_COMPONENT_RUN_PREFIX)),
                key=lambda e: (str(e["finished_at"]), str(e["run_id"])))
            age = _parse_manifest_utc(finished_iso, "finished_at") - _parse_manifest_utc(
                newest["finished_at"], "finished_at")
        except (OSError, ValueError, KeyError, TypeError):
            return None
        # 3/4 of a cadence plus the longest timer gap (one cadence) stays inside hosted's twice-cadence limit.
        if newest.get("status") != "complete" or not (
                timedelta() <= age < timedelta(seconds=policy.cadence_seconds * 0.75)):
            return None
        self.state_store.record_kept_bundles(policy.source_id, {
            day: {**kept[day], "checked_at": finished_iso,
                  "checked_run_count": int(kept[day].get("checked_run_count", 0)) + 1}
            for day in digests
        })
        self._update_host_status(
            source_id=policy.source_id, status="complete", last_run_at=newest["finished_at"],
            last_run_id=newest["run_id"], cadence_seconds=policy.cadence_seconds,
            skipped_count=skipped_count, updated_at=finished_iso)
        day = max(digests)
        bundle_dir = holders[day]
        return WrittenBundle(
            source_id=policy.source_id,
            date=bundle_dir.parent.name,
            run_id=bundle_dir.name,
            bundle_dir=bundle_dir,
            manifest_path=bundle_dir / "manifest.json",
            items_path=bundle_dir / "items.jsonl",
            manifest=_load_manifest(bundle_dir),
        )

    def _update_index(
        self,
        *,
        source_id: str,
        date_str: str,
        run_id: str,
        finished_at: str,
        status: str,
        bundle_sha256: str,
    ) -> None:
        # Price timers and the components run publish from separate processes.
        with self.state_store.transaction():
            self._rewrite_index(
                source_id=source_id, date_str=date_str, run_id=run_id, finished_at=finished_at,
                status=status, bundle_sha256=bundle_sha256)

    def _rewrite_index(
        self,
        *,
        source_id: str,
        date_str: str,
        run_id: str,
        finished_at: str,
        status: str,
        bundle_sha256: str,
    ) -> None:
        index_path = self.bundles_dir / "index.json"
        existing: list[dict[str, Any]] = []
        if index_path.is_file():
            try:
                loaded = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping) and isinstance(loaded.get("bundles"), list):
                    existing = [
                        dict(entry)
                        for entry in loaded["bundles"]
                        if isinstance(entry, Mapping)
                        # a prune stopped before its index step must not let the index outgrow the cap
                        and not _component_bundle_gone(self.bundles_dir, entry)
                        and not (
                            entry.get("source_id") == source_id
                            and entry.get("date") == date_str
                            and entry.get("run_id") == run_id
                        )
                    ]
            except ValueError:
                existing = []

        existing.append(
            {
                "source_id": source_id,
                "date": date_str,
                "run_id": run_id,
                "finished_at": finished_at,
                "status": status,
                "bundle_sha256": bundle_sha256,
            }
        )
        existing.sort(key=lambda e: (str(e.get("finished_at") or ""), str(e.get("run_id") or "")))
        _atomic_write_json(index_path, {"bundles": existing})

    def publish_close_capture(self, *, now: str) -> None:
        with self.state_store.transaction():
            self._publish_close_capture(now=now)

    def _publish_close_capture(self, *, now: str) -> None:
        path = self.root_dir / "status.json"
        payload = json.loads(path.read_text()) if path.is_file() else {
            "collector_version": self.collector_version, "sources": {},
        }
        payload.update(updated_at=now, close_capture=self.state_store.close_capture_status())
        _atomic_write_json(path, payload)
        _atomic_write_json(self.bundles_dir / "status.json", payload)

    def update_host_status(self, **kwargs: Any) -> dict[str, Any]:
        with self.state_store.transaction():
            return self._update_host_status(**kwargs)

    def _update_host_status(
        self,
        *,
        source_id: str,
        status: str,
        last_run_at: str,
        last_run_id: str,
        paused_reason: str | None = None,
        cadence_seconds: int = 86400,
        consecutive_blocks: int = 0,
        skipped_count: int = 0,
        reason: str | None = None,
        retry_at: str | None = None,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        status_path = self.root_dir / "status.json"
        sources_map: dict[str, Any] = {}
        if status_path.is_file():
            try:
                loaded = json.loads(status_path.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping) and isinstance(loaded.get("sources"), Mapping):
                    sources_map = dict(loaded["sources"])
            except ValueError:
                sources_map = {}

        sources_map[source_id] = {
            "source_id": source_id,
            "status": status,
            "last_run_at": last_run_at,
            "last_run_id": last_run_id,
            "paused_reason": paused_reason,
            "cadence_seconds": cadence_seconds,
            "consecutive_blocks": consecutive_blocks,
            "skipped_items": skipped_count,
            "reason": reason,
            "retry_at": retry_at,
        }
        # Include sources that have never run, retaining the legacy per-run fields.
        # Fetch capability comes solely from policy plus host credential/timer evidence.
        for sid, policy in self.policies.items():
            entry = sources_map.setdefault(sid, {
                "source_id": sid, "status": "not_run", "last_run_at": None,
                "last_run_id": None, "paused_reason": None, "cadence_seconds": policy.cadence_seconds,
            })
            entry.update(policy.offering(os.environ))
        payload = {
            "updated_at": updated_at or last_run_at,
            "collector_version": self.collector_version,
            "sources": sources_map,
            "close_capture": self.state_store.close_capture_status(),
        }
        _atomic_write_json(status_path, payload)
        _atomic_write_json(self.bundles_dir / "status.json", payload)
        return payload


class RawArchive:
    """Random access to the raw files of one raw.zip. Any damage raises BundleIntegrityError."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._zip: zipfile.ZipFile | None = None
        self._block: tuple[int, bytes] | None = None
        # raw_path -> (block, offset, length)
        self.files: dict[str, tuple[int, int, int]] = {}
        try:
            self._zip = zipfile.ZipFile(path)
            index = json.loads(self._zip.read("index.json"))
            if index["schema_version"] != _RAW_ARCHIVE_SCHEMA:
                raise ValueError(f"unsupported schema_version {index['schema_version']!r}")
            for number, entries in enumerate(index["blocks"]):
                offset = 0
                for raw_path, length in entries:
                    if raw_path in self.files:
                        raise ValueError(f"duplicate file {raw_path}")
                    self.files[raw_path] = (number, offset, length)
                    offset += length
        except _ARCHIVE_READ_ERRORS as exc:
            self.close()
            raise BundleIntegrityError(f"unreadable raw archive {path}: {exc}") from exc

    def close(self) -> None:
        if self._zip is not None:
            self._zip.close()

    def read(self, raw_path: str) -> bytes:
        """Bytes of one file; KeyError when the archive does not have it."""
        number, offset, length = self.files[raw_path]
        # Files are read in archive order almost always, so the last block answers most reads.
        block = self._block
        if block is None or block[0] != number:
            try:
                block = self._block = (number, self._zip.read(f"blocks/{number:05d}"))
            except _ARCHIVE_READ_ERRORS as exc:
                raise BundleIntegrityError(f"unreadable raw archive {self.path}: {exc}") from exc
        data = block[1][offset:offset + length]
        if len(data) != length:
            raise BundleIntegrityError(f"truncated raw archive {self.path}: {raw_path}")
        return data

    @staticmethod
    def write(handle: Any, files: Iterable[tuple[str, bytes]]) -> None:
        def add(name: str, data: bytes) -> None:
            # Fixed timestamp: the same raw files always give the same archive.
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)

        blocks: list[list[tuple[str, int]]] = []
        entries: list[tuple[str, int]] = []
        buffer = bytearray()
        with zipfile.ZipFile(handle, "w") as archive:
            for raw_path, data in files:
                entries.append((raw_path, len(data)))
                buffer += data
                if len(buffer) >= _RAW_BLOCK_BYTES:
                    add(f"blocks/{len(blocks):05d}", bytes(buffer))
                    blocks.append(entries)
                    entries, buffer = [], bytearray()
            if entries:
                add(f"blocks/{len(blocks):05d}", bytes(buffer))
                blocks.append(entries)
            index = {"schema_version": _RAW_ARCHIVE_SCHEMA, "blocks": blocks}
            add("index.json", json.dumps(index, separators=(",", ":")).encode("utf-8"))


class BundleRawReader:
    """The one way to read a bundle's raw files: the loose file when it exists, else the archive."""

    def __init__(self, bundle_dir: Path | str) -> None:
        self.bundle_dir = Path(bundle_dir)
        self._archive: RawArchive | None = None

    def __enter__(self) -> "BundleRawReader":
        return self

    def __exit__(self, *exc: object) -> None:
        if self._archive is not None:
            self._archive.close()
            self._archive = None

    def _archive_with(self, raw_path: str) -> RawArchive:
        archive = self._archive
        if archive is None:
            try:
                archive = self._archive = RawArchive(self.bundle_dir / RAW_ARCHIVE_NAME)
            except FileNotFoundError:
                pass
        if archive is None or raw_path not in archive.files:
            raise FileNotFoundError(f"missing raw file: {self.bundle_dir / raw_path}")
        return archive

    def read(self, raw_path: str) -> bytes:
        # Try the loose file first and fall through on absence: the packer publishes the archive before
        # it removes a loose file, so a reader racing it always finds one of the two.
        try:
            return (self.bundle_dir / raw_path).read_bytes()
        except FileNotFoundError:
            return self._archive_with(raw_path).read(raw_path)

    def size(self, raw_path: str) -> int:
        try:
            return (self.bundle_dir / raw_path).stat().st_size
        except FileNotFoundError:
            return self._archive_with(raw_path).files[raw_path][2]


def _load_manifest(bdir: Path) -> dict[str, Any]:
    manifest_path = bdir / "manifest.json"
    if not manifest_path.is_file():
        raise BundleIntegrityError(f"missing manifest.json in {bdir}")
    return json.loads(manifest_path.read_text(encoding="utf-8"))


_TAIPEI_TZ = timezone(timedelta(hours=8))


def _require_taipei_convertible(dt: datetime, field_name: str) -> datetime:
    try:
        return dt.astimezone(_TAIPEI_TZ)
    except (ValueError, OverflowError) as exc:
        raise BundleIntegrityError(
            f"{field_name} is out of Asia/Taipei range: {dt.isoformat()!r}"
        ) from exc


def _parse_manifest_utc(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise BundleIntegrityError(f"manifest {field_name} must be an ISO-8601 string, got {value!r}")
    if not value or value != value.strip() or "T" not in value:
        raise BundleIntegrityError(f"manifest {field_name} must be an ISO-8601 timestamp without surrounding whitespace, got {value!r}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise BundleIntegrityError(f"manifest {field_name} must include timezone offset: {value!r}")
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise BundleIntegrityError(f"manifest {field_name} is not valid UTC ISO-8601: {value!r}") from exc


def _verify_manifest(manifest: Mapping[str, Any], read_raw: Callable[[str], bytes]) -> None:
    """Check every manifest field, item (content_sha256, bytes) and bundle_sha256 against read_raw."""

    if not isinstance(manifest, Mapping):
        raise BundleIntegrityError("manifest must be a JSON object")

    required_fields = (
        "schema_version",
        "source_id",
        "run_id",
        "collector_version",
        "started_at",
        "finished_at",
        "fetch_policy_hash",
        "robots_decision",
        "terms_ref",
        "attribution",
        "items",
        "status",
        "bundle_sha256",
    )
    for field_name in required_fields:
        if field_name not in manifest:
            raise BundleIntegrityError(f"manifest missing required §6.5 field: {field_name}")

    if manifest.get("schema_version") != BUNDLE_SCHEMA_VERSION:
        raise BundleIntegrityError(f"unsupported manifest schema_version: {manifest.get('schema_version')!r}")
    if manifest.get("status") not in VALID_BUNDLE_STATUSES:
        raise BundleIntegrityError(f"invalid manifest status: {manifest.get('status')!r}")
    started_dt = _parse_manifest_utc(manifest.get("started_at"), "started_at")
    finished_dt = _parse_manifest_utc(manifest.get("finished_at"), "finished_at")
    if finished_dt < started_dt:
        raise BundleIntegrityError(
            f"manifest finished_at ({manifest.get('finished_at')!r}) is earlier than started_at ({manifest.get('started_at')!r})"
        )
    for field_name in ("source_id", "run_id", "collector_version", "fetch_policy_hash", "robots_decision", "terms_ref"):
        val = manifest.get(field_name)
        if not isinstance(val, str) or not val.strip():
            raise BundleIntegrityError(f"manifest {field_name} must be a non-empty string")
    if not isinstance(manifest.get("bundle_sha256"), str):
        raise BundleIntegrityError("manifest bundle_sha256 must be a string")
    items = manifest.get("items")
    if not isinstance(items, list):
        raise BundleIntegrityError("manifest items must be a list")

    recomputed_hashes: list[str] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise BundleIntegrityError("manifest item must be an object")
        for field_name in ("item_id", "raw_path", "content_sha256"):
            val = item.get(field_name)
            if not isinstance(val, str) or not val.strip():
                raise BundleIntegrityError(f"manifest item missing non-empty {field_name}")
        size = item.get("bytes")
        if type(size) is not int or size < 0:
            raise BundleIntegrityError(f"manifest item bytes must be a non-negative integer for {item['item_id']}")
        try:
            raw_bytes = read_raw(item["raw_path"])
        except FileNotFoundError as exc:
            raise BundleIntegrityError(f"missing raw file: {item['raw_path']}") from exc
        actual_hash = sha256_hex(raw_bytes)
        declared_hash = item["content_sha256"].lower()
        if actual_hash != declared_hash:
            raise BundleIntegrityError(
                f"content_sha256 mismatch for {item['item_id']}: declared={declared_hash} actual={actual_hash}"
            )
        if size != len(raw_bytes):
            raise BundleIntegrityError(
                f"byte length mismatch for {item['item_id']}: declared={size} actual={len(raw_bytes)}"
            )
        recomputed_hashes.append(actual_hash)

    actual_bundle_hash = compute_bundle_sha256(recomputed_hashes)
    declared_bundle_hash = manifest["bundle_sha256"].lower()
    if actual_bundle_hash != declared_bundle_hash:
        raise BundleIntegrityError(
            f"bundle_sha256 mismatch: declared={declared_bundle_hash} actual={actual_bundle_hash}"
        )


def verify_bundle_directory(bundle_dir: Path | str) -> dict[str, Any]:
    """Recompute raw SHA-256 hashes and bundle_sha256 from disk, loose or packed; fail on any tampering."""

    bdir = Path(bundle_dir)
    manifest = _load_manifest(bdir)
    with BundleRawReader(bdir) as raw:
        _verify_manifest(manifest, raw.read)
    return manifest


def recompute_bundle_hashes_from_disk(bundle_dir: Path | str) -> tuple[dict[str, str], str]:
    """Return ({item_id: actual_content_sha256}, actual_bundle_sha256) from the current raw bytes on disk."""

    bdir = Path(bundle_dir)
    manifest = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
    with BundleRawReader(bdir) as raw:
        item_hashes = {
            str(item["item_id"]): sha256_hex(raw.read(str(item["raw_path"]))) for item in manifest["items"]
        }
    return item_hashes, compute_bundle_sha256(list(item_hashes.values()))


# --- Packing: raw/ of an old bundle -> one verified archive --------------------------------------


class PackInterrupted(Exception):
    """The pack was asked to stop (time cap or close capture); the current bundle keeps its loose files."""


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _loose_files(bdir: Path) -> list[Path]:
    try:
        return sorted((bdir / "raw").iterdir())
    except FileNotFoundError:
        return []


def is_packed(bundle_dir: Path | str) -> bool:
    """True when the verified archive is in place and no loose raw file remains."""
    bdir = Path(bundle_dir)
    return (bdir / RAW_ARCHIVE_NAME).is_file() and not _loose_files(bdir)


def _manifest_raw_paths(manifest: Mapping[str, Any]) -> list[str]:
    paths = dict.fromkeys(str(item["raw_path"]) for item in manifest["items"])
    for raw_path in paths:
        parts = PurePosixPath(raw_path).parts
        if len(parts) != 2 or parts[0] != "raw" or parts[1] == ".." or "/".join(parts) != raw_path:
            raise BundleIntegrityError(f"raw_path must be raw/<file>: {raw_path!r}")
    return list(paths)


def _verify_archive(
    archive_path: Path, manifest: Mapping[str, Any], raw_paths: Sequence[str], check: Callable[[], None]
) -> None:
    """Reopen the archive and prove it alone reproduces the manifest: same files, hashes, sizes, bundle hash."""

    def read(raw_path: str) -> bytes:
        check()
        return archive.read(raw_path)

    archive = RawArchive(archive_path)
    try:
        if set(archive.files) != set(raw_paths):
            raise BundleIntegrityError(f"archived files differ from the manifest: {archive_path}")
        _verify_manifest(manifest, read)
    finally:
        archive.close()


def pack_bundle(bundle_dir: Path | str, *, check: Callable[[], None] = lambda: None) -> int:
    """Move one bundle's loose raw files into raw.zip; return the disk bytes freed.

    Order: temporary archive + fsync -> reopen and verify every file -> atomic rename -> remove loose
    files. A stop at any point leaves the loose files or a verified archive, and a rerun finishes the job.
    ``check`` may raise PackInterrupted; it is not called any more once the loose files are being removed.
    """

    bdir = Path(bundle_dir)
    if bdir.name.startswith(_COMPONENT_RUN_PREFIX):
        verify_component_bundle_directory(bdir)
    manifest = _load_manifest(bdir)
    raw_paths = _manifest_raw_paths(manifest)
    loose = _loose_files(bdir)
    unreferenced = {f"raw/{p.name}" for p in loose} - set(raw_paths)
    if unreferenced:
        # Nothing can prove these files, so the bundle stays as it is.
        raise BundleIntegrityError(f"{len(unreferenced)} raw file(s) not in the manifest, e.g. {min(unreferenced)}")

    archive_path = bdir / RAW_ARCHIVE_NAME
    partial = bdir / _RAW_ARCHIVE_PARTIAL
    before = sum(p.stat().st_blocks for p in loose) * 512
    archive_ready = False
    if archive_path.exists():
        # A previous run stopped after the rename. Trust the archive only if it verifies again now.
        try:
            _verify_archive(archive_path, manifest, raw_paths, check)
            archive_ready = True
        except BundleIntegrityError:
            if not loose:
                raise
    if not archive_ready:

        def loose_bytes() -> Iterator[tuple[str, bytes]]:
            for raw_path in raw_paths:
                check()
                try:
                    yield raw_path, (bdir / raw_path).read_bytes()
                except FileNotFoundError as exc:
                    raise BundleIntegrityError(f"missing raw file: {raw_path}") from exc

        try:
            with partial.open("wb") as handle:
                RawArchive.write(handle, loose_bytes())
                handle.flush()
                os.fsync(handle.fileno())
            _verify_archive(partial, manifest, raw_paths, check)
            os.replace(partial, archive_path)
        finally:
            partial.unlink(missing_ok=True)
    # The rename must be durable before the first loose file goes away.
    _fsync_dir(bdir)
    for path in loose:
        path.unlink()
    if (bdir / "raw").is_dir():
        (bdir / "raw").rmdir()
    _fsync_dir(bdir)
    return before - archive_path.stat().st_blocks * 512


def _dated_dirs(source_dir: Path, *, before: date) -> Iterator[tuple[str, Path]]:
    """(yyyy-mm-dd, directory) of one source's date directories older than ``before``."""
    if not source_dir.is_dir():
        return
    for date_dir in sorted(source_dir.iterdir()):
        if not date_dir.is_dir():
            continue
        try:
            dir_date = datetime.strptime(date_dir.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if dir_date < before:
            yield date_dir.name, date_dir


def _run_dirs(date_dir: Path) -> list[Path]:
    return [p for p in sorted(date_dir.iterdir()) if p.is_dir() and not p.name.startswith(".")]


@dataclass
class PackResult:
    # disabled | already_running | finished | stopped
    status: str
    stopped_reason: str | None = None
    packed_count: int = 0
    freed_disk_bytes: int = 0
    failed_count: int = 0
    failures: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def pack_bundles(
    root_dir: Path | str,
    *,
    sources: Collection[str],
    min_age_days: int,
    max_bundles: int,
    max_seconds: float,
    now: datetime | None = None,
    stop_reason: Callable[[], str | None] = lambda: None,
    monotonic: Callable[[], float] = time.monotonic,
) -> PackResult:
    """Pack the listed sources' bundles older than ``min_age_days``, oldest first, within both caps.

    An empty source list touches nothing. A bundle that does not verify stays loose, is reported and does
    not use up ``max_bundles``, so broken old bundles cannot block newer ones (the time cap still applies).
    """

    if not sources:
        return PackResult("disabled")
    root = Path(root_dir)
    deadline = monotonic() + max_seconds

    def check() -> None:
        reason = "time_limit" if monotonic() >= deadline else stop_reason()
        if reason:
            raise PackInterrupted(reason)

    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = (current - timedelta(days=min_age_days)).date()
    result = PackResult("finished")
    lock_path = root / "state" / "bundle-pack.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return PackResult("already_running")
        try:
            check()
            dated = sorted(
                (day, date_dir)
                for source_id in sorted(set(sources))
                for day, date_dir in _dated_dirs(root / "bundles" / source_id, before=cutoff)
            )
            for _, date_dir in dated:
                for bdir in _run_dirs(date_dir):
                    if is_packed(bdir):
                        continue
                    check()
                    if result.packed_count >= max_bundles:
                        raise PackInterrupted("bundle_limit")
                    try:
                        result.freed_disk_bytes += pack_bundle(bdir, check=check)
                        result.packed_count += 1
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        result.failed_count += 1
                        if len(result.failures) < _REPORT_LIMIT:
                            result.failures.append(
                                {"bundle": str(bdir.relative_to(root)), "error": f"{type(exc).__name__}: {exc}"}
                            )
        except PackInterrupted as stop:
            result.status, result.stopped_reason = "stopped", str(stop)
    return result


# Proof columns a volume-component raw record carries and its items.jsonl row does not.
_RAW_ONLY_KEYS = frozenset({"fields", "source_rows", "report_total_row"})
# What every raw volume component record states, and its row repeats.
_COMPONENT_RECORD_KEYS = frozenset({
    "dataset", "symbol", "date", "trade_date", "exchange", "market", "category",
    "volume", "unit", "upstream_endpoint", "api_endpoint", "response_sha256",
})


@dataclass
class PruneResult:
    removed: list[Path] = field(default_factory=list)
    # Bundles of archive sources past max_age_days that are not packed: reported, never deleted.
    unpacked_retained: list[Path] = field(default_factory=list)
    # Bundles whose manifest is gone although they were published: kept as evidence, never deleted.
    damaged: list[Path] = field(default_factory=list)


def prune_bundles(
    root_dir: Path | str,
    *,
    max_age_days: int = 90,
    archive_sources: Collection[str] = (),
    archive_retention_days: int = 730,
    now: datetime | None = None,
) -> PruneResult:
    """Prune expired bundles (SD §6.4, §6.6).

    Sources outside ``archive_sources`` lose whole date directories after ``max_age_days``. For a listed
    source each bundle is judged alone: packed ones go after ``archive_retention_days``, unpacked ones stay.
    Volume-components bundles are kept at least 730 days, whether or not their source is listed.
    """

    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff_date = (today - timedelta(days=max_age_days)).date()
    archive_cutoff = (today - timedelta(days=archive_retention_days)).date().isoformat()
    component_cutoff = (today - timedelta(
        days=max(archive_retention_days, _COMPONENT_RETENTION_DAYS))).date().isoformat()
    bundles_dir = Path(root_dir) / "bundles"
    result = PruneResult()
    if not bundles_dir.is_dir():
        return result

    for source_dir in sorted(bundles_dir.iterdir()):
        for day, date_dir in _dated_dirs(source_dir, before=cutoff_date):
            archived = source_dir.name in archive_sources
            components = [p for p in date_dir.iterdir() if p.name.removeprefix(_PRUNING_PREFIX).startswith(
                _COMPONENT_RUN_PREFIX)]
            if not archived and not components:
                shutil.rmtree(date_dir)
                result.removed.append(date_dir)
                continue
            # Finish a removal that was interrupted after its rename below.
            for leftover in date_dir.glob(f"{_PRUNING_PREFIX}*"):
                shutil.rmtree(leftover)
            for bdir in _run_dirs(date_dir):
                component = bdir.name.startswith(_COMPONENT_RUN_PREFIX)
                if not archived and not component:  # other runs of an unlisted source expire as before
                    shutil.rmtree(bdir)
                    result.removed.append(bdir)
                elif is_packed(bdir) and not (bdir / "manifest.json").is_file():
                    logger.error("packed bundle has no manifest, kept as evidence: %s", bdir)
                    result.damaged.append(bdir)
                elif component and is_packed(bdir) and day < component_cutoff and not _verifies(bdir):
                    logger.error("expired components bundle does not verify, kept as evidence: %s", bdir)
                    result.damaged.append(bdir)
                elif not is_packed(bdir):
                    result.unpacked_retained.append(bdir)
                elif day < (component_cutoff if component else archive_cutoff):
                    # Rename first: a half-removed bundle must not look like an unpacked one.
                    doomed = date_dir / f"{_PRUNING_PREFIX}{bdir.name}"
                    bdir.rename(doomed)
                    shutil.rmtree(doomed)
                    result.removed.append(bdir)
            if not any(date_dir.iterdir()):
                date_dir.rmdir()
    result.damaged.extend(p for p in _drop_pruned_component_entries(Path(root_dir)) if p not in result.damaged)
    return result


def _component_bundle_gone(bundles_dir: Path, entry: Mapping[str, Any]) -> bool:
    """Whether ``entry`` names a volume-components bundle whose directory was removed."""
    return str(entry.get("run_id") or "").startswith(_COMPONENT_RUN_PREFIX) and not (
        bundles_dir / str(entry.get("source_id")) / str(entry.get("date")) / str(entry.get("run_id"))).is_dir()


def _drop_pruned_component_entries(root: Path) -> list[Path]:
    """Remove index entries of volume-component bundles that no longer exist, so the index stays bounded.

    Judged by what is on disk, so a prune stopped before this step is finished by the next one. Only a
    removed directory drops its entry: one that is still there without a manifest is damaged, keeps the
    entry (which tells it apart from an unpublished directory) and is returned. Entries of other runs are
    left as they are.
    """
    damaged: list[Path] = []
    bundles_dir = root / "bundles"
    index_path = bundles_dir / "index.json"
    with CollectorStateStore(root / "state" / "collector-state.json").transaction():
        try:
            entries = json.loads(index_path.read_text(encoding="utf-8"))["bundles"]
            kept = []
            for e in entries:
                if str(e.get("run_id") or "").startswith(_COMPONENT_RUN_PREFIX):
                    bdir = bundles_dir / str(e["source_id"]) / str(e["date"]) / str(e["run_id"])
                    if _component_bundle_gone(bundles_dir, e):
                        continue
                    if not (bdir / "manifest.json").is_file():
                        logger.error("published bundle has no manifest, kept as evidence: %s", bdir)
                        damaged.append(bdir)
                kept.append(e)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return damaged  # no index, or one this cannot read: leave it
        if len(kept) != len(entries):
            _atomic_write_json(index_path, {"bundles": kept})
    return damaged


def _verify_component_report_proof(item_id: str, record: Mapping[str, Any]) -> None:
    """The report columns a raw record keeps must yield the volume and unit it states."""
    from .spiders import TWSE_VOLUME_COMPONENT_REPORTS, _component_amount  # spiders imports this module

    category = record["category"]
    _report, _url, fields, volume_field, unit = TWSE_VOLUME_COMPONENT_REPORTS[category]
    rows, total_row, column = record["source_rows"], record["report_total_row"], fields.index(volume_field)
    if record["fields"] != list(fields):
        raise BundleIntegrityError(f"raw record has other report fields: {item_id}")
    if not all(isinstance(row, list) and len(row) == len(fields)
               and str(row[0]).strip().upper() == record["symbol"] for row in rows):
        raise BundleIntegrityError(f"raw record source rows are not this symbol's report rows: {item_id}")
    # Only the complete block report may state no row, and then only for no volume.
    if (category != "block" and len(rows) != 1) or (not rows and record["volume"] != 0):
        raise BundleIntegrityError(f"raw record has the wrong number of source rows: {item_id}")
    if (len(total_row) != len(fields) or "".join(str(c).strip() for c in total_row[:2]) not in {"合計", "總計"}
            or _component_amount(total_row[column], f"{item_id} total") < record["volume"]):
        raise BundleIntegrityError(f"raw record report total row is invalid: {item_id}")
    volumes = [_component_amount(row[column], item_id) for row in rows]
    if any(v != int(v) for v in volumes) or sum(volumes) != record["volume"]:
        raise BundleIntegrityError(f"raw record volume differs from its source rows: {item_id}")
    if unit == "lots" and record["volume"]:
        price = _component_amount(rows[0][fields.index("成交價")], item_id)
        if record["volume"] * 1000 * price != _component_amount(rows[0][fields.index("成交金額")], item_id):
            unit = "unknown"
    if record["unit"] != unit:
        raise BundleIntegrityError(f"raw record unit differs from its source rows: {item_id}")


def _add_component_report_row(
    reports: dict[tuple[str, str], list[Any]], record: Mapping[str, Any], fetched_at: Any
) -> None:
    """Rows of one session's report must come from one response and fit inside its total.

    One response arrived once, so its rows also state one ``fetched_at``.

    ``record`` already passed the single-row proof. A subset of a report is legitimate.
    """
    from .spiders import TWSE_VOLUME_COMPONENT_REPORTS, _component_amount  # spiders imports this module

    day, category = record["trade_date"], record["category"]
    _report, _url, fields, volume_field, _unit = TWSE_VOLUME_COMPONENT_REPORTS[category]
    proof = [record["response_sha256"], record["report_total_row"],
             _parse_manifest_utc(fetched_at, f"{day} {category} fetched_at")]
    held = reports.setdefault((day, category), [proof, 0])
    if held[0] != proof:
        raise BundleIntegrityError(
            f"rows of the {day} {category} report state different responses or totals (or arrival times)")
    held[1] += record["volume"]
    total = _component_amount(proof[1][fields.index(volume_field)], f"{day} {category} total")
    if held[1] > total:
        raise BundleIntegrityError(f"rows of the {day} {category} report add up to more than its total")


def _verify_component_item(
    item: Mapping[str, Any],
    row: Mapping[str, Any],
    read_raw: Callable[[], bytes],
    *,
    started_dt: datetime,
    finished_dt: datetime,
    expected_date: str | None,
) -> dict[str, Any]:
    """One row, its manifest entry and its raw record, which is returned."""
    item_id = item["item_id"]
    if type(item.get("bytes")) is not int or item["bytes"] <= 0:
        raise BundleIntegrityError(f"component manifest item bytes must be positive: {item_id}")
    if type(item.get("http_status")) is not int or item["http_status"] != 200:
        raise BundleIntegrityError(f"component manifest item http_status must be 200: {item_id}")
    item_url = item.get("url")
    if not isinstance(item_url, str) or not item_url.strip() or row.get("url") != item_url:
        raise BundleIntegrityError(f"row url differs from manifest item: {item_id}")
    fetched_dt = _parse_manifest_utc(row.get("fetched_at"), f"item {item_id} fetched_at")
    _require_taipei_convertible(fetched_dt, f"item {item_id} fetched_at")
    if not started_dt <= fetched_dt <= finished_dt:
        raise BundleIntegrityError(f"item {item_id} fetched_at is outside the run's started_at..finished_at")
    if row.get("published_at") is not None:
        published_dt = _parse_manifest_utc(row.get("published_at"), f"item {item_id} published_at")
        _require_taipei_convertible(published_dt, f"item {item_id} published_at")
        if published_dt > fetched_dt:
            raise BundleIntegrityError(f"item {item_id} published_at is after fetched_at")
    record = json.loads(read_raw())
    if not isinstance(record, dict):
        raise BundleIntegrityError(f"raw record must be an object: {item_id}")
    if row.get("metrics") and not isinstance(row["metrics"], dict):  # the consumer refuses it too
        raise BundleIntegrityError(f"component metrics must be an object: {item_id}")
    if row.get("dataset") != "tw_price_daily_volume_components":
        raise BundleIntegrityError(f"unexpected dataset for {item_id}: {row.get('dataset')!r}")
    trade_date = row.get("trade_date")
    if not isinstance(trade_date, str) or date.fromisoformat(trade_date).isoformat() != trade_date:
        raise BundleIntegrityError(f"invalid trade_date for {item_id}: {trade_date!r}")
    if row.get("date") != trade_date:
        raise BundleIntegrityError(f"row date differs from trade_date for {item_id}")
    if expected_date is not None and trade_date != expected_date:
        raise BundleIntegrityError(
            f"row trade_date mismatch for {item_id}: got={trade_date!r} expected={expected_date!r}"
        )
    category = row.get("category")
    spec = _VOLUME_COMPONENT_REPORT_SPECS.get(category) if isinstance(category, str) else None
    if spec is None:
        raise BundleIntegrityError(f"unknown component category for {item_id}: {category!r}")
    report, path_expected, unit_expected, select_expected = spec
    symbol = row.get("symbol")
    if not isinstance(symbol, str) or _COMPONENT_SYMBOL_RE.fullmatch(symbol) is None:
        raise BundleIntegrityError(f"invalid component symbol for {item_id}: {symbol!r}")
    expected_item_id = f"twse-volume-component-{trade_date}-{symbol}-{category}"
    if item_id != expected_item_id:
        raise BundleIntegrityError(
            f"component item_id mismatch: got={item_id!r} expected={expected_item_id!r}"
        )
    parsed_url = urlsplit(item_url)
    query = parse_qs(parsed_url.query)
    if (
        parsed_url.scheme != "https"
        or parsed_url.netloc != "www.twse.com.tw"
        or parsed_url.path != path_expected
        or query.get("date") != [trade_date.replace("-", "")]
        or query.get("selectType") != ([select_expected] if select_expected else None)
    ):
        raise BundleIntegrityError(f"invalid TWSE provenance URL for {item_id}: {item_url!r}")
    if (
        row.get("api_endpoint") != item_url
        or row.get("upstream_endpoint") != report
        or row.get("exchange") != "TWSE"
        or row.get("market") != "TWSE"
        or type(row.get("volume")) is not int
        or row["volume"] < 0
        or row.get("unit") not in (unit_expected, "unknown")
        or not isinstance(row.get("response_sha256"), str)
        or _COMPONENT_SHA256_RE.fullmatch(row["response_sha256"]) is None
    ):
        raise BundleIntegrityError(f"invalid volume component provenance for {item_id}")
    if not (_COMPONENT_RECORD_KEYS <= record.keys()
            and all(isinstance(record.get(key), list) for key in _RAW_ONLY_KEYS)):
        raise BundleIntegrityError(f"raw record lacks required fields: {item_id}")
    if any(
        key not in row or type(row[key]) is not type(value) or row[key] != value
        for key, value in record.items()
        if key not in _RAW_ONLY_KEYS
    ):
        raise BundleIntegrityError(f"row differs from its raw response: {item_id}")
    _verify_component_report_proof(item_id, record)
    return record


def verify_component_items(
    items: Sequence[CollectedItem], *, run_id: str, started_at: str, finished_at: str
) -> None:
    """The stored-bundle row checks, made on collected items before anything is written."""
    started_dt = _parse_manifest_utc(started_at, "started_at")
    finished_dt = _parse_manifest_utc(finished_at, "finished_at")
    daily = _COMPONENT_DAILY_RUN_ID_RE.fullmatch(run_id)
    expected_date = daily.group(1) if daily else None
    try:
        if expected_date is not None and finished_dt.date().isoformat() != expected_date:
            raise BundleIntegrityError(f"component run finished_at is not on {expected_date}")
        if not items or len({item.item_id for item in items}) != len(items):
            raise BundleIntegrityError("component items are empty or repeat an item id")
        reports: dict[tuple[str, str], list[Any]] = {}
        for item in items:
            row = json.loads(json.dumps(item.to_jsonl_dict()))  # as items.jsonl would hold it
            entry = {"item_id": item.item_id, "url": item.url, "http_status": item.http_status,
                     "bytes": len(item.raw_bytes)}
            _add_component_report_row(reports, _verify_component_item(
                entry, row, lambda item=item: item.raw_bytes,
                started_dt=started_dt, finished_dt=finished_dt, expected_date=expected_date), row.get("fetched_at"))
    except BundleIntegrityError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BundleIntegrityError(f"invalid volume component items of {run_id}: {exc}") from exc


def verify_component_bundle_directory(
    bundle_dir: Path | str,
    *,
    expected_source_id: str | None = None,
    expected_run_id: str | None = None,
    expected_trade_date: str | None = None,
    index_path: Path | None = None,
    allow_publishing: bool = False,
) -> dict[str, Any]:
    """Validate identity, status, schema, timestamps, index consistency, items.jsonl, provenance and raw records."""
    bdir = Path(bundle_dir)
    try:
        if not allow_publishing and (bdir / PUBLISHING_MARKER).is_file():
            raise BundleIntegrityError(
                f"component bundle publish is unfinished ({PUBLISHING_MARKER} present): {bdir.name}"
            )
        manifest = verify_bundle_directory(bdir)
        dir_source_id = bdir.parent.parent.name
        dir_date = bdir.parent.name
        dir_run_id = bdir.name
        if date.fromisoformat(dir_date).isoformat() != dir_date:
            raise BundleIntegrityError(f"component bundle directory date is not canonical ISO date: {dir_date!r}")

        target_source = expected_source_id or _COMPONENT_SOURCE_ID
        if dir_source_id != target_source or manifest["source_id"] != target_source:
            raise BundleIntegrityError(
                f"component bundle source_id mismatch: dir={dir_source_id!r} manifest={manifest['source_id']!r}"
            )
        target_run_id = expected_run_id or dir_run_id
        if dir_run_id != target_run_id or manifest["run_id"] != target_run_id:
            raise BundleIntegrityError(
                f"component bundle run_id mismatch: dir={dir_run_id!r} manifest={manifest['run_id']!r}"
            )
        if (
            not _COMPONENT_RUN_ID_RE.fullmatch(target_run_id)
            or ".." in target_run_id
            or len(target_run_id) > _COMPONENT_RUN_ID_MAX_LEN
        ):
            raise BundleIntegrityError(f"invalid component bundle run_id: {target_run_id!r}")
        if manifest["status"] != "complete":
            raise BundleIntegrityError(f"component bundle is not complete: status={manifest['status']!r}")
        started_dt = _parse_manifest_utc(manifest["started_at"], "started_at")
        _require_taipei_convertible(started_dt, "started_at")
        finished_dt = _parse_manifest_utc(manifest["finished_at"], "finished_at")
        _require_taipei_convertible(finished_dt, "finished_at")
        if finished_dt.date().isoformat() != dir_date:
            raise BundleIntegrityError(
                f"component bundle finished_at UTC date ({finished_dt.date().isoformat()}) != directory date ({dir_date})"
            )
        effective_expected_date = expected_trade_date
        if effective_expected_date is None:
            daily_match = _COMPONENT_DAILY_RUN_ID_RE.fullmatch(target_run_id)
            if daily_match is not None:
                effective_expected_date = daily_match.group(1)
        if effective_expected_date is not None and dir_date != effective_expected_date:
            raise BundleIntegrityError(
                f"component bundle date mismatch: dir={dir_date!r} expected={effective_expected_date!r}"
            )
        if not manifest["items"]:
            raise BundleIntegrityError("component bundle manifest.items is empty")

        idx_path = index_path
        if idx_path is None and len(bdir.parents) >= 3 and bdir.parents[2].name == "bundles":
            idx_path = bdir.parents[2] / "index.json"
        if idx_path is not None and idx_path.is_file():
            loaded_index = json.loads(idx_path.read_text(encoding="utf-8"))
            if not isinstance(loaded_index, Mapping) or not isinstance(loaded_index.get("bundles"), list):
                raise BundleIntegrityError(f"index.json must contain a bundles list: {idx_path}")
            matching = [
                e for e in loaded_index["bundles"]
                if isinstance(e, Mapping)
                and e.get("source_id") == target_source
                and e.get("run_id") == target_run_id
            ]
            if len(matching) > 1:
                raise BundleIntegrityError(f"duplicate index entries for {target_source}/{target_run_id}")
            if len(matching) == 1:
                entry = matching[0]
                if entry.get("date") != dir_date:
                    raise BundleIntegrityError(
                        f"index date mismatch for {target_run_id}: index={entry.get('date')!r} dir={dir_date!r}"
                    )
                if entry.get("status") != manifest["status"]:
                    raise BundleIntegrityError(
                        f"index status mismatch for {target_run_id}: index={entry.get('status')!r} manifest={manifest['status']!r}"
                    )
                index_finished = _parse_manifest_utc(entry.get("finished_at"), "index finished_at")
                if index_finished != finished_dt:
                    raise BundleIntegrityError(
                        f"index finished_at mismatch for {target_run_id}: index={entry.get('finished_at')!r} manifest={manifest['finished_at']!r}"
                    )
                index_sha = entry.get("bundle_sha256")
                if not isinstance(index_sha, str) or index_sha.lower() != manifest["bundle_sha256"].lower():
                    raise BundleIntegrityError(f"index bundle_sha256 mismatch for {target_run_id}")

        data = (bdir / "items.jsonl").read_bytes()
        if "items_sha256" in manifest:
            if not isinstance(manifest["items_sha256"], str) or manifest["items_sha256"] != sha256_hex(data):
                raise BundleIntegrityError("items.jsonl differs from manifest items_sha256")
        lines = data.decode("utf-8").splitlines()
        rows: list[dict[str, Any]] = []
        rows_by_id: dict[str, dict[str, Any]] = {}
        for line in lines:
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise BundleIntegrityError("items.jsonl row must be an object with a string id")
            if row["id"] in rows_by_id:
                raise BundleIntegrityError(f"duplicate item id in items.jsonl: {row['id']!r}")
            rows.append(row)
            rows_by_id[row["id"]] = row

        items_by_id: dict[str, Mapping[str, Any]] = {}
        for item in manifest["items"]:
            item_id = item["item_id"]
            if item_id in items_by_id:
                raise BundleIntegrityError(f"duplicate item_id in manifest.items: {item_id!r}")
            items_by_id[item_id] = item
        if len(rows) != len(manifest["items"]) or set(rows_by_id) != set(items_by_id):
            raise BundleIntegrityError("items.jsonl does not list exactly the manifest items")

        reports: dict[tuple[str, str], list[Any]] = {}
        with BundleRawReader(bdir) as raw:
            for item in manifest["items"]:
                _add_component_report_row(reports, _verify_component_item(
                    item, rows_by_id[item["item_id"]], lambda item=item: raw.read(item["raw_path"]),
                    started_dt=started_dt, finished_dt=finished_dt, expected_date=effective_expected_date),
                    rows_by_id[item["item_id"]].get("fetched_at"))
    except BundleIntegrityError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BundleIntegrityError(f"damaged volume components bundle {bdir.name}: {exc}") from exc
    return manifest


def _verifies(bundle_dir: Path) -> bool:
    """Whether a components bundle still is complete: manifest, raw and items.jsonl."""
    try:
        verify_component_bundle_directory(bundle_dir)
    except BundleIntegrityError:
        return False
    return True


def prune_expired_bundles(
    root_dir: Path | str,
    *,
    max_age_days: int = 90,
    now: datetime | None = None,
    archive_sources: Collection[str] = (),
    archive_retention_days: int = 730,
) -> list[Path]:
    """Paths removed by prune_bundles."""
    return prune_bundles(
        root_dir, max_age_days=max_age_days, now=now,
        archive_sources=archive_sources, archive_retention_days=archive_retention_days,
    ).removed
