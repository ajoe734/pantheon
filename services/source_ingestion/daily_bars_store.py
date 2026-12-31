"""Daily bars store of record: one row per (market, symbol, trade_date), written once.

Design of record: SD_MARKET_DATA_ONE_WRITE_PER_DAY_2026-11-16 section 4.1.

Layout under ``<root>``::

    daily_bars/market=TW/date=YYYY-MM-DD/part-g<gen>-<n>.parquet
    daily_bars/_manifest/date=YYYY-MM-DD.json   # file list, row/symbol count, content digest
    lineage/date=YYYY-MM-DD.json                # calendar evidence once per day, run refs once per run

Write protocol for one trade date (the only mutation):

1. merge the incoming rows into the day's current rows by key; if the content digest is
   unchanged nothing is written;
2. write the new generation's part files to temp names, fsync, rename (not yet referenced);
3. write the lineage file atomically;
4. write the manifest temp file, fsync, and rename it over the old manifest LAST.

A reader resolves files only through the manifest, so it sees the old or the new complete
set. Superseded generation files are deleted after the manifest rename.

``DatasetKeyDeclaration`` is the per-dataset key declaration: other datasets only add a
declaration (SOURCE-DATASETS-KEYED-WRITE-20261119), the writer is not rewritten.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

DAILY_BARS_SCHEMA_VERSION = "daily_bars_manifest.v2"  # v2: traded_value, available_time, trading_status (design 4.1a)
DAILY_BARS_SCHEMA_VERSIONS = ("daily_bars_manifest.v1", DAILY_BARS_SCHEMA_VERSION)  # v1 partitions stay readable
NEW_COLUMNS = ("traded_value", "available_time", "trading_status")
TRADING_STATUSES = ("traded", "not_traded")
STATUS_ONLY_KIND = "status_only"  # manifest file entry holding the not_traded rows (no close): price readers skip it
PART_ROWS = 10_000
ROW_GROUP_ROWS = 1_000
SLICE_ROWS = 2_000  # retention sweep: rows converted per slice before the interpreter lock is released for a moment

# Budget row of design section 6 as amended 2026-11-17 (bytes; about 53,000 listed symbols, about 75 B a row).
# *_TARGET is the design bound, *_ALARM the alarm line.
DAILY_BARS_DAY_TARGET_BYTES = 4_000_000
DAILY_BARS_DAY_ALARM_BYTES = 6_000_000  # 1.5x
DAILY_BARS_TOTAL_CEILING_BYTES = 2_500_000_000
LINEAGE_DAY_TARGET_BYTES = 400_000
LINEAGE_DAY_ALARM_BYTES = 600_000  # 1.5x
LINEAGE_TOTAL_CEILING_BYTES = 200_000_000

_RAW_ROW_FIELDS = (
    "market", "symbol", "trade_date", "open", "high", "low", "close", "volume",
    "adjusted", "source_id", "ingest_run_id", "lineage_ref", "content_hash",
    "traded_value", "available_time", "trading_status",
)
_HASHED_FIELDS = ("open", "high", "low", "close", "volume", "adjusted", *NEW_COLUMNS)  # the twelve of design 4.1a
_EXCHANGE_VENUE = {"TWSE": "TWSE", "TPEX": "TPEx"}
SURVIVORSHIP_EVIDENCE_SCHEMA_VERSION = "daily_bars_survivorship_evidence.v1"
_DAILY_BAR_DATASET = "tw_price_daily"
_ALL_MARKET_UPSTREAM = {"TWSE": "MI_INDEX", "TPEx": "dailyQuotes"}
_ALL_MARKET_BUNDLES = {
    "TWSE": "bundle://collector-tw-twse-price-history",
    "TPEx": "bundle://collector-tw-tpex-price-history",
}
# SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210: the collector price-history sources whose daily prices are
# available from their publication time, not from the time the collector fetched them. The fetch time of such a row
# is kept in metadata under COLLECTOR_CAPTURE_TIME_FIELD (design section 7.4).
PRICE_HISTORY_SOURCE_IDS = frozenset(ref.removeprefix("bundle://") for ref in _ALL_MARKET_BUNDLES.values())
COLLECTOR_CAPTURE_TIME_FIELD = "collector_capture_time"
SESSION_CLOSE_TAIPEI = (13, 30)
_TAIPEI_TZ = timezone(timedelta(hours=8))


def file_sha256(path: Path) -> str:
    """Digest the stored bytes (including compression), with bounded memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(256 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def file_content_signature(path: Path | None, recorded: Mapping[str, Any] | None = None) -> tuple[int, str] | None:
    """Immutable generation files have write-time digests. Older files require one streaming read."""
    if path is None:
        return None
    try:
        size = path.stat().st_size
        if isinstance(recorded, dict) and size == recorded.get("bytes") and recorded.get("sha256"):
            return size, recorded["sha256"]
        return size, file_sha256(path)
    except FileNotFoundError:
        return None


def survivorship_manifest_binding(manifest: Mapping[str, Any], *, lineage_path: Path | None = None) -> str:
    """Bind a day's ``survivorship_evidence`` summary to the manifest's content_digest, file list,
    and capture/run identity (plus the lineage file signature on legacy manifests without ``lineage_captures``)."""
    payload: dict[str, Any] = {
        "content_digest": manifest.get("content_digest"),
        "files": manifest.get("files"),
        "lineage_captures": manifest.get("lineage_captures"),
        "lineage_refs": manifest.get("lineage_refs"),
    }
    if not isinstance(manifest.get("lineage_captures"), dict):
        payload["lineage_signature"] = file_content_signature(lineage_path, manifest.get("lineage_file"))
    return _sha(payload)


def build_day_survivorship_evidence(
    trade_date: str,
    manifest: Mapping[str, Any],
    runs: Mapping[str, Mapping[str, Any]],
    not_traded_rows: Sequence[Mapping[str, Any]],
    *,
    lineage_path: Path | None = None,
) -> dict[str, Any]:
    """Compute the per-session survivorship capture summary for one stored day (SOURCE-SURVIVORSHIP-EVIDENCE-AT-WRITE-20261204).

    Produces the exact venue refs, ``status_known`` state, and full ``non_traded`` symbol sets that
    ``candidate_pool_market_feed._read_captures_from_daily_bars`` derives from lineage + status-only rows.
    """
    from .security_listing import bare_symbol

    bound = manifest.get("lineage_captures")
    bound = bound if isinstance(bound, dict) else None
    refs = manifest.get("lineage_refs")
    effective_runs = {rid: {"captures": caps} for rid, caps in bound.items()} if bound is not None else runs

    def valid(cap: Mapping[str, Any]) -> bool:
        venue = str(cap.get("venue") or "")
        return (
            venue in _ALL_MARKET_UPSTREAM
            and _ALL_MARKET_BUNDLES.get(venue) == f"bundle://{cap.get('collector_source_id')}"
            and str(cap.get("upstream_endpoint") or "") == _ALL_MARKET_UPSTREAM[venue]
        )

    per_venue: dict[str, dict[str, Any]] = {}
    row_venues: dict[tuple[Any, Any], set[str]] = {}
    prefix_venues: dict[str, list[tuple[str, str]]] = {}
    for run_id in sorted(effective_runs):
        run_obj = effective_runs[run_id]
        if not isinstance(run_obj, Mapping):
            continue
        for cap in run_obj.get("captures") or ():
            if not isinstance(cap, Mapping):
                continue
            if not valid(cap) or (bound is None and refs is not None and run_id not in refs):
                continue
            if not_traded_rows:
                ids = [cap.get("row_source_id")] if "row_source_id" in cap or "row_source_ids" not in cap else []
                ids += list(cap.get("row_source_ids") or ())
                for sid in ids:
                    row_venues.setdefault((run_id, sid), set()).add(cap["venue"])
                if cap.get("row_source_prefix"):
                    prefix_venues.setdefault(run_id, []).append((str(cap["row_source_prefix"]), cap["venue"]))
            venue = str(cap["venue"])
            held = per_venue.get(venue)
            if held is None:
                held = per_venue[venue] = {
                    "ref": (
                        f"bundle://{cap['collector_source_id']}/{_DAILY_BAR_DATASET}/{trade_date}"
                        f"@{cap['upstream_endpoint']}#{str(cap.get('bundle_sha12') or '')[:12]}"
                    ),
                    "status_known": False,
                    "non_traded": set(),
                }
            if cap.get("status_known"):
                held["status_known"] = True
    for row in not_traded_rows:
        venues = set(row_venues.get((row.get("lineage_ref"), row.get("source_id")), ()))
        venues.update(
            v for p, v in prefix_venues.get(str(row.get("lineage_ref") or ""), ())
            if str(row.get("source_id") or "").startswith(p)
        )
        if len(venues) == 1:
            venue = next(iter(venues))
            held = per_venue.setdefault(venue, {"ref": "", "status_known": True, "non_traded": set()})
            held["status_known"] = True
            held["non_traded"].add(f"{bare_symbol(row['symbol'])}.{venue}")
    captures_out: dict[str, dict[str, Any]] = {}
    for venue in sorted(per_venue):
        info = per_venue[venue]
        if info["status_known"]:
            captures_out[venue] = {
                "ref": str(info["ref"]),
                "status_known": True,
                "non_traded": sorted(info["non_traded"]),
            }
        else:
            captures_out[venue] = {"ref": str(info["ref"]), "status_known": False}
    return {
        "schema_version": SURVIVORSHIP_EVIDENCE_SCHEMA_VERSION,
        "content_digest": str(manifest.get("content_digest") or ""),
        "binding_digest": survivorship_manifest_binding(manifest, lineage_path=lineage_path),
        "captures": captures_out,
    }


def valid_day_survivorship_evidence(
    manifest: Mapping[str, Any] | None, *, lineage_path: Path | None = None,
) -> Mapping[str, Any] | None:
    """Return ``manifest['survivorship_evidence']`` only when it is well-formed and bound to the
    current manifest's ``content_digest`` and ``binding_digest``; otherwise None (fail closed)."""
    if not isinstance(manifest, Mapping):
        return None
    digest = manifest.get("content_digest")
    if not isinstance(digest, str) or not digest:
        return None
    ev = manifest.get("survivorship_evidence")
    if not isinstance(ev, Mapping):
        return None
    if ev.get("schema_version") != SURVIVORSHIP_EVIDENCE_SCHEMA_VERSION:
        return None
    if ev.get("content_digest") != digest:
        return None
    if ev.get("binding_digest") != survivorship_manifest_binding(manifest, lineage_path=lineage_path):
        return None
    captures = ev.get("captures")
    if not isinstance(captures, Mapping):
        return None
    for venue, item in captures.items():
        if venue not in _ALL_MARKET_UPSTREAM or not isinstance(item, Mapping):
            return None
        if not isinstance(item.get("ref"), str) or not isinstance(item.get("status_known"), bool):
            return None
        if item["status_known"]:
            nt = item.get("non_traded")
            if not isinstance(nt, list) or not all(isinstance(s, str) for s in nt):
                return None
    return ev


class DailyBarsError(RuntimeError):
    """Base class; the message is always a readable reason."""


class DailyBarsCorrupt(DailyBarsError):
    """A manifest names a file that is missing or has a different size."""


class DailyBarsBudgetExceeded(DailyBarsError):
    """A byte limit of design section 6 is exceeded."""


@dataclass(frozen=True)
class DatasetKeyDeclaration:
    """Unique key and partition field of one dataset."""

    dataset: str
    key_fields: tuple[str, ...]
    partition_field: str
    value_fields: tuple[str, ...] = ()
    # SOURCE-DATASETS-KEYED-WRITE-20261119 (design 6A). Optional: a dataset without them behaves as before.
    key_aliases: tuple[tuple[str, ...], ...] = ()  # per key field, the record fields that may carry it
    optional_key_fields: tuple[str, ...] = ()  # key fields a record may lack (then not part of its key)
    retention_days: int | None = None  # None = no expiry; read by SOURCE-RETENTION-SWEEPER
    day_budget_bytes: int | None = None  # section 6A growth budget per trading day (stored bytes)
    readers: tuple[str, ...] = ()
    # TPEX-INSTITUTIONAL-FLOW-HISTORY-20261222-DEV. (key field, aliases) pairs: read only when no source of the record
    # carries one of the field's ``key_aliases``.
    key_fallback_aliases: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Marker of the key rule, stored in the manifest when set. Change it when the same record would get another key:
    # a partition with a different marker (or none) is then preserved as it is and never verifies.
    key_version: str | None = None

    def __post_init__(self) -> None:
        if self.partition_field not in self.key_fields:
            raise ValueError("partition_field must be part of key_fields")
        if self.key_aliases and len(self.key_aliases) != len(self.key_fields):
            raise ValueError("key_aliases must give one tuple per key field")
        if any(name not in self.key_fields for name, _ in self.key_fallback_aliases):
            raise ValueError("key_fallback_aliases must name key fields")


DAILY_BARS = DatasetKeyDeclaration(
    dataset="daily_bars",
    key_fields=("market", "symbol", "trade_date"),
    partition_field="trade_date",
    value_fields=("open", "high", "low", "close", "volume", "adjusted", *NEW_COLUMNS),
)

# Canonical Source-owned read-only provenance & license contract for ``daily_bars`` (PERSONA-TOOL-P2-A-20261201).
# Single source of truth for governed readers and MCP wrappers: never opens files for writing and never
# introduces a second market data store or provider definition.
DAILY_BARS_LICENSED_SCOPES: tuple[str, ...] = (
    "market_daily",
    "tw_price_daily",
    "official_reference",
)
DAILY_BARS_PROVENANCE_CONTRACT: Mapping[str, Any] = {
    "owner_service": "source-ingest",
    "dataset": _DAILY_BAR_DATASET,
    "store_dataset": DAILY_BARS.dataset,
    "provider": "TWSE/TPEx",
    "market": "TW",
    "frequency": "1d",
    "trade_date_timezone": "Asia/Taipei",
    "available_time_timezone": "UTC",
    "licensed_scopes": DAILY_BARS_LICENSED_SCOPES,
    "schema_versions": DAILY_BARS_SCHEMA_VERSIONS,
    "allowed_fields": ("open", "high", "low", "close", "volume", "traded_value", "available_time"),
}


def read_daily_bars_day_provenance(
    root: str | Path,
    trade_date: str,
    *,
    manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Strictly read-only provenance summary for one stored ``daily_bars`` trade date.

    Reads only the committed per-date manifest (or uses the caller's already-loaded manifest) and
    never creates directories or writes any file. Raises ``DailyBarsCorrupt`` / ``DailyBarsError``
    when the manifest is absent, malformed, or uses an unsupported schema version.
    """
    day = validate_trade_date(trade_date)
    if day is None:
        raise DailyBarsError(f"invalid trade_date: {trade_date!r}")
    root_path = Path(root)
    manifest_path = root_path / DAILY_BARS.dataset / "_manifest" / f"date={day}.json"
    lineage_path = root_path / "lineage" / f"date={day}.json"
    doc: Mapping[str, Any]
    if manifest is not None:
        doc = manifest
    else:
        if not manifest_path.is_file():
            raise DailyBarsError(f"daily_bars manifest missing for {day}")
        try:
            parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DailyBarsCorrupt(f"daily_bars manifest unreadable for {day}: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise DailyBarsCorrupt(f"daily_bars manifest for {day} is not an object")
        doc = parsed

    schema_version = str(doc.get("schema_version") or "").strip()
    if schema_version not in DAILY_BARS_SCHEMA_VERSIONS:
        raise DailyBarsCorrupt(f"daily_bars manifest for {day} has unsupported schema_version: {schema_version!r}")
    content_digest = str(doc.get("content_digest") or "").strip()
    if not content_digest:
        raise DailyBarsCorrupt(f"daily_bars manifest for {day} is missing content_digest")
    generation = int(doc.get("generation") or 0)
    if generation < 1:
        raise DailyBarsCorrupt(f"daily_bars manifest for {day} has invalid generation: {generation!r}")

    venues: set[str] = set()
    collector_source_ids: set[str] = set()
    lineage_captures = doc.get("lineage_captures")
    if isinstance(lineage_captures, Mapping):
        for caps in lineage_captures.values():
            if not isinstance(caps, Sequence) or isinstance(caps, (str, bytes)):
                continue
            for cap in caps:
                if not isinstance(cap, Mapping):
                    continue
                venue = str(cap.get("venue") or "").strip()
                if venue:
                    venues.add(venue)
                cid = str(cap.get("collector_source_id") or "").strip()
                if cid:
                    collector_source_ids.add(cid)

    survivorship_ev = valid_day_survivorship_evidence(
        doc,
        lineage_path=lineage_path if lineage_path.is_file() else None,
    )
    if isinstance(survivorship_ev, Mapping):
        for venue in (survivorship_ev.get("captures") or {}).keys():
            if isinstance(venue, str) and venue.strip():
                venues.add(venue.strip())

    raw_refs = doc.get("lineage_refs")
    lineage_refs = sorted(
        str(ref).strip() for ref in (raw_refs if isinstance(raw_refs, Sequence) and not isinstance(raw_refs, (str, bytes)) else ())
        if str(ref).strip()
    )

    return {
        "trade_date": day,
        "generation": generation,
        "schema_version": schema_version,
        "content_digest": content_digest,
        "row_count": int(doc.get("row_count") or 0),
        "symbol_count": int(doc.get("symbol_count") or 0),
        "lineage_refs": lineage_refs,
        "venues": sorted(venues),
        "collector_source_ids": sorted(collector_source_ids),
        "survivorship_verified": survivorship_ev is not None,
        "owner_service": DAILY_BARS_PROVENANCE_CONTRACT["owner_service"],
        "dataset": DAILY_BARS_PROVENANCE_CONTRACT["dataset"],
        "store_dataset": DAILY_BARS_PROVENANCE_CONTRACT["store_dataset"],
        "provider": DAILY_BARS_PROVENANCE_CONTRACT["provider"],
        "market": DAILY_BARS_PROVENANCE_CONTRACT["market"],
        "frequency": DAILY_BARS_PROVENANCE_CONTRACT["frequency"],
        "trade_date_timezone": DAILY_BARS_PROVENANCE_CONTRACT["trade_date_timezone"],
        "available_time_timezone": DAILY_BARS_PROVENANCE_CONTRACT["available_time_timezone"],
        "licensed_scopes": list(DAILY_BARS_LICENSED_SCOPES),
    }

_DATE_KEYS = ("trade_date", "as_of_date", "date", "event_time")  # never available_time / created_at / ingest day


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _require_pyarrow():
    try:
        import pyarrow  # noqa: F401
        import pyarrow.parquet  # noqa: F401
    except ImportError as exc:  # pragma: no cover - pinned in requirements.txt
        raise DailyBarsError("pyarrow is required for the daily bars store (pyarrow>=15,<30)") from exc
    import pyarrow as pa
    import pyarrow.parquet as pq

    return pa, pq


def _schema(pa):
    return pa.schema([
        ("market", pa.string()), ("symbol", pa.string()), ("trade_date", pa.string()),
        ("open", pa.float64()), ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
        ("volume", pa.float64()), ("adjusted", pa.bool_()), ("source_id", pa.string()),
        ("ingest_run_id", pa.string()), ("lineage_ref", pa.string()), ("content_hash", pa.string()),
        ("traded_value", pa.float64()), ("available_time", pa.timestamp("us", tz="UTC")),
        ("trading_status", pa.string()),
    ])


def validate_trade_date(value: Any) -> str | None:
    text = str(value or "").strip()[:10]
    try:
        return _date.fromisoformat(text).isoformat() if len(text) == 10 else None
    except ValueError:
        return None


def _body_of(metadata: Mapping[str, Any]) -> Mapping[str, Any]:
    body = metadata.get("body")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return {}
    return body if isinstance(body, Mapping) else {}


def _first(sources: Sequence[Mapping[str, Any]], key: str) -> Any:
    for src in sources:
        if src.get(key) not in (None, ""):
            return src[key]
    return None


# Collector price-history rows name the two quantities ``volume_shares`` (shares) and ``turnover_twd`` (TWD); the
# official-feed shape names them ``volume`` and ``value``/``value_thousands``. Every name is read, in this order.
VOLUME_KEYS = ("volume", "volume_shares")
VALUE_KEYS = ("value", "turnover_twd")
# A traded value is "far" from close x volume when the ratio leaves [1/RATIO, RATIO]: a day's average price lies
# between low and high, so a unit slip (thousand shares, 10,000 TWD) misses by 1000x, never by 3x.
VALUE_PRICE_RATIO = 3.0


def _volume(sources: Sequence[Mapping[str, Any]]) -> float | None:
    """Share volume under its own name or the collector's ``volume_shares``; None when the source gave none."""
    for key in VOLUME_KEYS:
        number = _number(_first(sources, key))
        if number is not None:
            return number
    return None


def _traded_value(sources: Sequence[Mapping[str, Any]]) -> float | None:
    """``value`` / ``turnover_twd`` (TWD) else ``value_thousands`` x 1000; None when the source gave none. Zero is a value."""
    for key in VALUE_KEYS:
        value = _number(_first(sources, key))
        if value is not None:
            return value
    thousands = _number(_first(sources, "value_thousands"))
    return thousands * 1000 if thousands is not None else None


def value_unit_problem(close: float | None, volume: float | None, value: float | None) -> str | None:
    """Reason when close x volume and the traded value cannot both be in shares and TWD, else None."""
    if close is None or volume is None or value is None:
        return None
    if volume < 0 or value < 0:
        return "negative_volume_or_value"
    if volume == 0 or value == 0:
        return None if volume == value else "volume_value_zero_mismatch"
    ratio = value / (close * volume)
    return None if 1.0 / VALUE_PRICE_RATIO <= ratio <= VALUE_PRICE_RATIO else "value_unit_mismatch"


def _available_time(sources: Sequence[Mapping[str, Any]]) -> datetime | None:
    """The run file read's available time as a UTC instant. A date only value is pinned to 14:30 +08:00 of that
    date (what ``evaluator.py`` does); a full timestamp is converted as given; absent or unparseable is None,
    and 14:30 is never invented for it."""
    raw = _first(sources, "available_time")
    if raw is None:
        return None
    text = str(raw).strip()
    if len(text) <= 10:
        text = f"{text}T14:30:00+08:00"
    try:
        from services.registry.factor_rule import _parse_timestamp_utc

        return _parse_timestamp_utc(text)
    except Exception:  # noqa: BLE001 - unparseable means the source gave none
        return None


def _coerce_available_time(value: Any) -> datetime | None:
    """Normalize a source row's ``available_time`` without inventing one: UTC-aware ``datetime`` stays as UTC,
    string/date text uses ``_available_time``'s own rule, absent/naive/unparseable returns None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo is not None else None
    return _available_time(({"available_time": value},))


def valid_price_publication_time(publication: datetime | None, trade_date: str, capture: datetime) -> bool:
    """A usable publication time of one day's price: on its own trade date in Taipei, not before the 13:30 close,
    and not after the time the collector fetched it."""
    if publication is None:
        return False
    local = publication.astimezone(_TAIPEI_TZ)
    return (local.date().isoformat() == trade_date and (local.hour, local.minute) >= SESSION_CLOSE_TAIPEI
            and publication <= capture)


def price_available_time(
    sources: Sequence[Mapping[str, Any]], metadata: Mapping[str, Any], trade_date: str,
) -> tuple[datetime | None, bool]:
    """``available_time`` of one retained daily price copy: ``(time, capture_kept)``.

    The one rule every merge of copies uses (store, completion, backfill, restamp). A collector price-history copy
    whose available time is its capture time (``metadata.available_time`` of a run file written before
    SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210) is available from its publication time
    (``metadata.event_time``). Without a valid publication time on its own trade date it keeps what it has and
    ``capture_kept`` is True: no time is invented. Every other copy is returned as it is."""
    available = _available_time(sources)
    collector = metadata.get("collector")
    if not isinstance(collector, Mapping) or collector.get("source_id") not in PRICE_HISTORY_SOURCE_IDS:
        return available, False
    capture = _available_time((metadata,))
    if available is None or available != capture:
        return available, False
    publication = _available_time(({"available_time": metadata.get("event_time")},)) \
        if len(str(metadata.get("event_time") or "")) > 10 else None  # a bare date is not a publication time
    if not valid_price_publication_time(publication, trade_date, capture):
        return available, True
    return publication, False


def _utc_text(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat()


def _row_hash(row: Mapping[str, Any]) -> str:
    """Content hash over the twelve value fields; the available time enters as its UTC text."""
    fields = {k: row.get(k) for k in _HASHED_FIELDS}
    fields["available_time"] = _utc_text(row.get("available_time"))
    return _sha(fields)


def _capture_of(sources: Sequence[Mapping[str, Any]], metadata: Mapping[str, Any]) -> dict[str, Any] | None:
    """Lineage facts of an all-market capture row: venue, collector source id, upstream endpoint, bundle sha."""
    venue = _EXCHANGE_VENUE.get(str(_first(sources, "exchange") or "").upper())
    collector = metadata.get("collector") if isinstance(metadata.get("collector"), Mapping) else {}
    upstream = str(_first(sources, "upstream_endpoint") or "")
    collector_id = str(collector.get("source_id") or "")
    if not (venue and upstream and collector_id):
        return None
    return {"venue": venue, "collector_source_id": collector_id, "upstream_endpoint": upstream,
            "bundle_sha12": str(collector.get("bundle_sha256") or "")[:12]}


def capture_row_matcher(cap: Mapping[str, Any]) -> Callable[[str], bool] | None:
    """Row ``source_id`` predicate of one stored capture, or None when the capture names no row evidence (an older
    capture without ``row_source_id``: it counts when its run is committed). Three stored forms are read: the legacy
    one entry per row (``row_source_id``), the explicit list (``row_source_ids``) and the collector prefix
    (``row_source_prefix``: every row id the collector minted as ``collector:<id>:...``)."""
    exact: set[str] = set()
    if "row_source_id" in cap:
        exact.add(str(cap["row_source_id"]))
    exact.update(str(i) for i in cap.get("row_source_ids") or ())
    prefix = str(cap.get("row_source_prefix") or "")
    if not exact and not prefix and "row_source_ids" not in cap:
        return None
    return lambda sid: sid in exact or bool(prefix and sid.startswith(prefix))


def committed_source_ids(bars_dir: Path, manifest: Mapping[str, Any] | None) -> dict[str, set[str]]:
    """``lineage_ref`` -> row ``source_id`` set of one committed manifest generation (empty without a manifest)."""
    return {ref: set(ids) for ref, ids in committed_row_facts(bars_dir, manifest).items()}


def committed_row_facts(bars_dir: Path, manifest: Mapping[str, Any] | None) -> dict[str, dict[str, bool]]:
    """``lineage_ref`` -> {row ``source_id`` -> a committed row of it carries a trading status} of one manifest generation."""
    _, pq = _require_pyarrow()
    committed: dict[str, dict[str, bool]] = {}
    if manifest is None:
        return committed
    for entry in manifest.get("files", ()):
        path = Path(bars_dir) / entry["path"]
        if not path.is_file() or path.stat().st_size != int(entry["bytes"]):
            raise DailyBarsCorrupt(f"daily bars file {entry['path']} is missing or has a different size")
        parquet = pq.ParquetFile(path)
        columns = [c for c in ("lineage_ref", "source_id", "trading_status") if c in parquet.schema_arrow.names]  # v1 files: no status
        for batch in parquet.iter_batches(batch_size=SLICE_ROWS, columns=columns):
            for r in batch.to_pylist():
                ids = committed.setdefault(str(r["lineage_ref"]), {})
                sid = str(r["source_id"] or "")
                ids[sid] = ids.get(sid, False) or r.get("trading_status") in TRADING_STATUSES
    return committed


def bound_captures(runs: Mapping[str, Mapping[str, Any]], facts: Mapping[str, Mapping[str, bool]]) -> dict[str, list[dict[str, Any]]]:
    """The capture facts of ``runs`` (lineage ``runs``) that the committed rows ``facts`` back at source granularity,
    with ``status_known`` recomputed from those rows (a capture knows a status only when a committed row it covers
    carries one). This is what a manifest stores, so the capture/run binding swaps atomically with the rows."""
    out: dict[str, list[dict[str, Any]]] = {}
    for rid, run in runs.items():
        ids = facts.get(rid)
        for cap in run.get("captures") or ():
            if not capture_backed(cap, set(ids) if ids else None):
                continue
            item = dict(cap)
            matcher = capture_row_matcher(cap)
            if matcher is not None:
                item["status_known"] = any(known for sid, known in ids.items() if matcher(sid))
            out.setdefault(rid, []).append(item)
    return out


def capture_backed(cap: Mapping[str, Any], run_ids: set[str] | None) -> bool:
    """Whether a stored capture is backed by the committed generation: its run holds committed rows and, when the
    capture names row evidence, a committed row of the run matches it."""
    if not run_ids:
        return False
    matcher = capture_row_matcher(cap)
    return matcher is None or any(matcher(sid) for sid in run_ids)


def expand_prefix_captures(captures: Sequence[Mapping[str, Any]], run_ids: set[str]) -> list[dict[str, Any]]:
    """Rewrite every ``row_source_prefix`` entry as the explicit ids it covers among ``run_ids`` (the rows committed
    before the incoming ones). A prefix is exact only while every row under it belongs to that capture; once a row
    without a capture fact joins the run, the old claim must be pinned to the rows it was made for."""
    out: list[dict[str, Any]] = []
    for cap in captures:
        item = dict(cap)
        prefix = str(item.pop("row_source_prefix", "") or "")
        if prefix:
            ids = {str(i) for i in item.get("row_source_ids") or ()} | {sid for sid in run_ids if sid.startswith(prefix)}
            item["row_source_ids"] = sorted(ids)
        out.append(item)
    return out


def compact_captures(captures: Sequence[Mapping[str, Any]], committed_ids: set[str]) -> list[dict[str, Any]]:
    """One active representation of a run's captures: one entry per capture fact (venue, collector source id,
    upstream endpoint, bundle sha), not per row. The exact row join is kept as ``row_source_prefix`` only when the
    collector has one capture fact in the run and EVERY committed row under ``collector:<id>:`` belongs to it
    (a row without a capture fact keeps the explicit form), and as the explicit ``row_source_ids`` list otherwise.
    Only evidence a committed row of the run backs is kept; an entry with no row evidence at all keeps its older
    meaning (the run being committed is enough)."""
    facts = ("venue", "collector_source_id", "upstream_endpoint", "bundle_sha12")
    keyed = [(_canonical({k: cap.get(k) for k in facts}), cap) for cap in captures]
    per_collector: dict[str, set[str]] = {}
    for key, cap in keyed:
        per_collector.setdefault(str(cap.get("collector_source_id") or ""), set()).add(key)
    groups: dict[str, dict[str, Any]] = {}
    for key, cap in keyed:
        group = groups.setdefault(key, {**{k: cap.get(k) for k in facts}, "status_known": False, "_ids": set(), "_plain": False})
        group["status_known"] = bool(group["status_known"] or cap.get("status_known"))
        matcher = capture_row_matcher(cap)
        if matcher is None:
            group["_plain"] = True
        else:
            group["_ids"].update(sid for sid in committed_ids if matcher(sid))
    out: list[dict[str, Any]] = []
    for key, group in groups.items():
        cid = str(group["collector_source_id"] or "")
        prefix = f"collector:{cid}:"
        ids = group.pop("_ids")
        plain = group.pop("_plain")
        under = {i for i in committed_ids if i.startswith(prefix)}
        if ids and len(per_collector[cid]) == 1 and under <= ids:
            group["row_source_prefix"] = prefix
            ids = {i for i in ids if not i.startswith(prefix)}
        elif not ids and not plain:
            continue  # row evidence named only rows that are no longer committed
        if ids:
            group["row_source_ids"] = sorted(ids)
        out.append(group)
    return sorted(out, key=_canonical)


class DailyBarsStore:
    """Writer and manifest owner of the daily bars store."""

    def __init__(
        self,
        root: str | Path,
        *,
        declaration: DatasetKeyDeclaration = DAILY_BARS,
        fault: Callable[[str], None] | None = None,
    ) -> None:
        self.root = Path(root)
        self.declaration = declaration
        self.bars_dir = self.root / declaration.dataset
        self.manifest_dir = self.bars_dir / "_manifest"
        self.lineage_dir = self.root / "lineage"
        self._fault = fault  # test hook: called with the step name, may raise to kill the writer
        self._lock = threading.Lock()
        self.counters: dict[str, int] = {
            "rows_written": 0, "days_written": 0, "days_unchanged": 0,
            "rejected_no_trade_date": 0, "rejected_other": 0, "skipped_not_listed": 0, "dual_write_errors": 0,
            "capture_time_without_publication": 0,
        }
        self.last_error: str | None = None
        self.last_rejections: dict[str, int] = {}
        self.last_broker_top_keyed_repair: dict[str, Any] | None = None
        if declaration.dataset == DAILY_BARS.dataset and fault is None:
            try:
                self.last_broker_top_keyed_repair = _repair_keyed_broker_top_if_needed(self.root)
            except Exception as exc:  # noqa: BLE001 - startup repair must not block store creation
                self.record_dual_write_error(exc)

    # -- record extraction -------------------------------------------------------------------
    def extract_rows(
        self,
        records: Iterable[Any],
        *,
        ingest_run_id: str,
        default_market: str | None = None,
        listing: Callable[[str], bool] | Sequence[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, dict[str, Any]]]:
        """Return (rows, rejection counts, calendar evidence by digest). A record without a
        trade date is rejected and counted, never filed under the ingest day."""
        from services.registry.strategy_artifact import canonical_market_context

        allowed = None if listing is None or callable(listing) else {str(s) for s in listing}
        rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        rejected: dict[str, int] = {}
        evidence: dict[str, dict[str, Any]] = {}
        conflicted: set[tuple[str, str, str]] = set()

        def reject(reason: str) -> None:
            rejected[reason] = rejected.get(reason, 0) + 1

        for record in records:
            if bool(getattr(record, "is_rejected", False)):
                continue
            metadata = getattr(record, "metadata", None)
            if not isinstance(metadata, Mapping):
                reject("no_metadata")
                continue
            normalized = metadata.get("normalized_row")
            row = normalized if isinstance(normalized, Mapping) else metadata
            trade_date = None
            for src in (row, metadata):
                for key in _DATE_KEYS:
                    if src.get(key) not in (None, ""):
                        trade_date = validate_trade_date(src[key])
                        break
                if trade_date:
                    break
            if not trade_date:
                reject("no_trade_date")
                continue
            symbol = row.get("symbol_canonical") or row.get("symbol") or metadata.get("symbol_canonical") or metadata.get("symbol")
            symbol = str(symbol or "").strip()
            if not symbol:
                reject("no_symbol")
                continue
            if allowed is not None and symbol not in allowed:
                reject("skipped_not_listed")
                continue
            if callable(listing) and not listing(symbol):
                reject("skipped_not_listed")
                continue
            sources = (row, _body_of(metadata), metadata)
            status = _first(sources, "trading_status")
            status = status if status in TRADING_STATUSES else None
            close = _number(row.get("close") if row.get("close") is not None else metadata.get("close"))
            if status == "not_traded":
                if close is not None and close > 0:
                    reject("contradictory_status")
                    continue
                close = None  # the one exception to bad_close: a listed security that did not trade
            elif close is None or close <= 0:
                reject("bad_close")
                continue
            candidates = {str(src["market"]).strip() for src in (row, metadata) if src.get("market")}
            if default_market:
                candidates.add(str(default_market).strip())
            try:
                markets = {canonical_market_context(m, symbols=[symbol]) for m in candidates}
            except Exception:
                reject("bad_market")
                continue
            if len(markets) != 1:
                reject("no_market" if not markets else "contradictory_market")
                continue
            market = next(iter(markets))
            if status == "not_traded":
                values: dict[str, Any] = {k: None for k in ("open", "high", "low", "close", "volume", "traded_value")}
            else:
                values = {
                    "open": _number(row.get("open")), "high": _number(row.get("high")), "low": _number(row.get("low")),
                    "close": close, "volume": _volume(sources), "traded_value": _traded_value(sources),
                }
                unit = value_unit_problem(close, values["volume"], values["traded_value"])
                if unit:  # not stored silently: the row is refused with the reason (the price is not lost to a unit slip)
                    reject(unit)
                    continue
            available, capture_kept = price_available_time(sources, metadata, trade_date)
            if capture_kept:
                self.counters["capture_time_without_publication"] += 1
            ohlcv = {**{k: values[k] for k in ("open", "high", "low", "close", "volume")},
                     "adjusted": bool(row.get("adjusted") or row.get("is_adjusted") or False),
                     "traded_value": values["traded_value"], "available_time": available,
                     "trading_status": status}
            cal = row.get("calendar_evidence") if row.get("calendar_evidence") is not None else metadata.get("calendar_evidence")
            if isinstance(cal, Mapping) and cal:
                evidence[_sha(cal)] = dict(cal)
            new = {
                "market": market, "symbol": symbol, "trade_date": trade_date, **ohlcv,
                "source_id": str(getattr(record, "source_id", "") or ""),
                "ingest_run_id": ingest_run_id, "lineage_ref": ingest_run_id,
                "_capture": _capture_of(sources, metadata),
            }
            key = (market, symbol, trade_date)
            if key in conflicted:
                continue
            held = rows.get(key)
            if held is not None:
                new = self._merge_copies(held, new)
                if new is None:  # copies disagree on open, high, low or close: no choice is made
                    del rows[key]
                    conflicted.add(key)
                    reject("conflicting_duplicate")
                    continue
            new["content_hash"] = _row_hash(new)
            rows[key] = new
        return list(rows.values()), rejected, evidence

    @staticmethod
    def _merge_copies(held: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any] | None:
        """Two copies of one key (design 4.1a item 3, the evaluator's rule). Different open, high, low or close:
        None (conflict). Same prices: the copy with the larger volume supplies volume and traded value together
        (a tie takes the later copy); the available time is the latest of both; the first capture is kept."""
        if any(held.get(f) != new.get(f) for f in ("open", "high", "low", "close")):
            return None
        keep = dict(new if (new.get("volume") or 0) >= (held.get("volume") or 0) else held)
        times = [t for t in (held.get("available_time"), new.get("available_time")) if t is not None]
        keep["available_time"] = max(times) if times else None
        keep["_capture"] = held.get("_capture") or new.get("_capture")
        return keep

    # -- write -------------------------------------------------------------------------------
    def write_records(
        self,
        records: Iterable[Any],
        *,
        ingest_run_id: str,
        default_market: str | None = None,
        connector_id: str | None = None,
        observed_at: str | None = None,
        listing: Callable[[str], bool] | Sequence[str] | None = None,
    ) -> dict[str, Any]:
        rows, rejected, evidence = self.extract_rows(
            records, ingest_run_id=ingest_run_id, default_market=default_market, listing=listing)
        self.last_rejections = dict(rejected)
        self.counters["rejected_no_trade_date"] += rejected.get("no_trade_date", 0)
        self.counters["skipped_not_listed"] += rejected.get("skipped_not_listed", 0)
        self.counters["rejected_other"] += sum(
            n for k, n in rejected.items() if k not in ("no_trade_date", "skipped_not_listed"))
        by_date: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_date.setdefault(row["trade_date"], []).append(row)
        written: list[str] = []
        unchanged: list[str] = []
        for trade_date in sorted(by_date):
            changed = self.write_day(
                trade_date, by_date[trade_date], ingest_run_id=ingest_run_id,
                calendar_evidence=evidence, connector_id=connector_id, observed_at=observed_at)
            (written if changed else unchanged).append(trade_date)
        return {
            "rows": len(rows), "days_written": written, "days_unchanged": unchanged, "rejected": rejected,
        }

    def _manifest_path(self, trade_date: str) -> Path:
        return self.manifest_dir / f"date={trade_date}.json"

    def read_manifest(self, trade_date: str) -> dict[str, Any] | None:
        path = self._manifest_path(trade_date)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise DailyBarsCorrupt(f"manifest for {trade_date} is not valid JSON") from exc

    def read_manifest_dates(self) -> list[str]:
        """Sorted trade dates that have a manifest."""
        if not self.manifest_dir.is_dir():
            return []
        return sorted(p.name[5:-5] for p in self.manifest_dir.glob("date=*.json"))

    def _read_day_rows(self, manifest: Mapping[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
        _, pq = _require_pyarrow()
        out: dict[tuple[str, str, str], dict[str, Any]] = {}
        for entry in manifest.get("files", ()):
            path = self.bars_dir / entry["path"]
            if not path.is_file() or path.stat().st_size != int(entry["bytes"]):
                raise DailyBarsCorrupt(f"daily bars file {entry['path']} is missing or has a different size")
            for row in pq.read_table(path).to_pylist():
                out[(row["market"], row["symbol"], row["trade_date"])] = row
        return out

    @staticmethod
    def day_digest(rows: Iterable[Mapping[str, Any]], *, yield_gil: bool = False) -> str:
        """Digest of a date's rows. ``yield_gil`` hashes the same bytes in slices with a pause between them, so a
        sweep of a 22,500 row date does not hold the interpreter lock for one long stretch (retention sweeper)."""
        keyed = sorted((r["market"], r["symbol"], r["trade_date"], r["content_hash"]) for r in rows)
        if not yield_gil:
            return _sha(keyed)
        digest = hashlib.sha256()
        digest.update(b"[")
        for start in range(0, len(keyed), SLICE_ROWS):
            if start:
                digest.update(b",")
            digest.update(",".join(_canonical(list(k)) for k in keyed[start:start + SLICE_ROWS]).encode("utf-8"))
            time.sleep(0.001)
        digest.update(b"]")
        return digest.hexdigest()

    def _read_day_rows_sliced(self, manifest: Mapping[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
        """``_read_day_rows`` in ``SLICE_ROWS`` slices with a pause between them (same result)."""
        _, pq = _require_pyarrow()
        out: dict[tuple[str, str, str], dict[str, Any]] = {}
        for entry in manifest.get("files", ()):
            path = self.bars_dir / entry["path"]
            if not path.is_file() or path.stat().st_size != int(entry["bytes"]):
                raise DailyBarsCorrupt(f"daily bars file {entry['path']} is missing or has a different size")
            for batch in pq.ParquetFile(path).iter_batches(batch_size=SLICE_ROWS):
                for row in batch.to_pylist():
                    out[(row["market"], row["symbol"], row["trade_date"])] = row
                time.sleep(0.001)
        return out

    def _hit(self, step: str) -> None:
        if self._fault is not None:
            self._fault(step)

    def _write_parts(self, pa, pq, trade_date: str, generation: int, ordered: Sequence[Mapping[str, Any]],
                     *, yield_gil: bool = False) -> tuple[list[dict[str, Any]], list[Path]]:
        """Write one generation of part files for a date (temp write, fsync, rename). Nothing is visible until
        the manifest is swapped."""
        files: list[dict[str, Any]] = []
        new_paths: list[Path] = []
        schema = _schema(pa)
        by_part: dict[tuple[str, bool], list[Mapping[str, Any]]] = {}
        for row in ordered:  # rows with no close (not_traded) go to their own files: price readers skip them
            by_part.setdefault((row["market"], row["close"] is None), []).append(row)
        for (market, status_only), market_rows in sorted(by_part.items()):
            part_dir = self.bars_dir / f"market={market}" / f"date={trade_date}"
            part_dir.mkdir(parents=True, exist_ok=True)
            for n, start in enumerate(range(0, len(market_rows), PART_ROWS)):
                chunk = market_rows[start:start + PART_ROWS]
                final = part_dir / f"part-g{generation}-{'s' if status_only else ''}{n}.parquet"
                tmp = final.with_name(final.name + ".tmp")
                if yield_gil:  # same file layout (row groups of ROW_GROUP_ROWS), built in slices
                    with pq.ParquetWriter(tmp, schema, compression="zstd") as writer:
                        for lo in range(0, len(chunk), SLICE_ROWS):
                            writer.write_table(pa.Table.from_pylist(chunk[lo:lo + SLICE_ROWS], schema=schema),
                                               row_group_size=ROW_GROUP_ROWS)
                            time.sleep(0.001)
                else:
                    table = pa.Table.from_pylist(chunk, schema=schema)
                    pq.write_table(table, tmp, compression="zstd", row_group_size=ROW_GROUP_ROWS)
                self._hit("after_temp_write")
                with open(tmp, "rb") as handle:
                    os.fsync(handle.fileno())
                self._hit("after_fsync")
                os.replace(tmp, final)
                new_paths.append(final)
                entry = {
                    "path": final.relative_to(self.bars_dir).as_posix(), "market": market,
                    "rows": len(chunk), "bytes": final.stat().st_size, "sha256": file_sha256(final),
                    "min_symbol": chunk[0]["symbol"], "max_symbol": chunk[-1]["symbol"],
                }
                if status_only:
                    entry["kind"] = STATUS_ONLY_KIND
                files.append(entry)
            _fsync_dir(part_dir)
        return files, new_paths

    def write_day(
        self,
        trade_date: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        ingest_run_id: str,
        calendar_evidence: Mapping[str, Mapping[str, Any]] | None = None,
        connector_id: str | None = None,
        observed_at: str | None = None,
    ) -> bool:
        """Merge rows into the day by key. Returns False (and writes nothing) when unchanged."""
        pa, pq = _require_pyarrow()
        if validate_trade_date(trade_date) != trade_date:
            raise DailyBarsError(f"trade_date {trade_date!r} is not an ISO date")
        for row in rows:
            if row.get("trade_date") != trade_date:
                raise DailyBarsError("row trade_date does not match the partition being written")
        self.bars_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.manifest_dir / ".lock", "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                manifest = self.read_manifest(trade_date)
                current = self._read_day_rows(manifest) if manifest else {}
                # a v1 partition has no new columns: they read as null (normalise only what was read, once)
                merged = {key: {k: old.get(k) for k in _RAW_ROW_FIELDS} for key, old in current.items()}
                for row in rows:
                    key = (row["market"], row["symbol"], row["trade_date"])
                    old = merged.get(key)
                    if old is None or old["content_hash"] != row["content_hash"]:
                        merged[key] = {k: row.get(k) for k in _RAW_ROW_FIELDS}
                return self._publish_day(
                    pa, pq, trade_date, manifest, merged, ingest_run_id=ingest_run_id,
                    calendar_evidence=calendar_evidence, connector_id=connector_id, observed_at=observed_at,
                    captures=self._captures_of(rows))
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def complete_day_values(self, trade_date: str, sources: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        """Fill the null ``volume``, ``traded_value`` and ``available_time`` of priced rows of a stored date from
        source rows (``extract_rows`` output).

        A non-null stored value is never overwritten; a source whose open, high, low or close differs from the
        stored row, or whose non-null volume/traded_value differs from the stored non-null one, is refused and
        counted (``conflicts``); a non-null stored ``available_time`` is left untouched without conflicting; a
        source for a key the date does not hold is not added (``unknown_keys``). One new generation and digest
        when anything was filled, none otherwise."""
        pa, pq = _require_pyarrow()
        out = {"trade_date": trade_date, "filled_rows": 0, "conflicts": 0, "unknown_keys": 0, "written": False}
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.manifest_dir / ".lock", "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                manifest = self.read_manifest(trade_date)
                if manifest is None:
                    out["unknown_keys"] = sum(1 for _ in sources)
                    return out
                current = self._read_day_rows(manifest)
                merged = {key: {k: old.get(k) for k in _RAW_ROW_FIELDS} for key, old in current.items()}
                for src in sources:
                    key = (src["market"], src["symbol"], src["trade_date"])
                    held = merged.get(key)
                    if held is None:
                        out["unknown_keys"] += 1
                        continue
                    if held.get("close") is None or held.get("trading_status") == "not_traded":
                        if src.get("close") is not None:
                            out["conflicts"] += 1
                        continue
                    if any(held.get(f) != src.get(f) for f in ("open", "high", "low", "close")):
                        out["conflicts"] += 1
                        continue
                    fills: dict[str, Any] = {}
                    clash = False
                    for field in ("volume", "traded_value"):
                        if src.get(field) is None:
                            continue
                        if held.get(field) is None:
                            fills[field] = src[field]
                        elif held[field] != src[field]:
                            clash = True
                    if clash:
                        out["conflicts"] += 1
                        continue
                    if held.get("available_time") is None:
                        src_time = _coerce_available_time(src.get("available_time"))
                        if src_time is not None:
                            fills["available_time"] = src_time
                    if fills:
                        held.update(fills)
                        held["content_hash"] = _row_hash(held)
                        out["filled_rows"] += 1
                if out["filled_rows"]:
                    out["written"] = self._publish_day(
                        pa, pq, trade_date, manifest, merged, ingest_run_id=None, calendar_evidence=None,
                        connector_id=None, observed_at=None, captures=())
                return out
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def restamp_available_time(
        self, trade_date: str, changes: Mapping[tuple[str, str, str], tuple[datetime, datetime]],
    ) -> int:
        """Replace ``available_time`` of priced rows of a stored date: ``changes`` maps a row key to
        ``(expected stored time, new time)``. A row that no longer holds the expected time is left as it is. Only
        that column (and the row hash over it) changes. One new generation, digest and survivorship summary when
        any row changed, none otherwise. Part files an interrupted write of this date left behind are removed
        under the same lock. Returns the rows changed."""
        pa, pq = _require_pyarrow()
        with self._lock, open(self.manifest_dir / ".lock", "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                manifest = self.read_manifest(trade_date)
                if manifest is None:
                    return 0
                committed = {self.bars_dir / entry["path"] for entry in manifest.get("files", ())}
                for part in self.bars_dir.glob(f"market=*/date={trade_date}/*"):
                    if part not in committed:
                        part.unlink(missing_ok=True)
                if not changes:
                    return 0
                current = self._read_day_rows(manifest)
                merged = {key: {k: old.get(k) for k in _RAW_ROW_FIELDS} for key, old in current.items()}
                changed = 0
                for key, (expected, new) in changes.items():
                    held = merged.get(key)
                    if held is None or held.get("close") is None or held.get("available_time") != expected:
                        continue
                    held["available_time"] = new
                    held["content_hash"] = _row_hash(held)
                    changed += 1
                if changed:
                    self._publish_day(
                        pa, pq, trade_date, manifest, merged, ingest_run_id=None, calendar_evidence=None,
                        connector_id=None, observed_at=None, captures=())
                return changed
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def _publish_day(self, pa, pq, trade_date: str, manifest: Mapping[str, Any] | None,
                     merged: Mapping[tuple[str, str, str], Mapping[str, Any]], *, ingest_run_id: str | None,
                     calendar_evidence: Mapping[str, Mapping[str, Any]] | None, connector_id: str | None,
                     observed_at: str | None, captures: Sequence[Mapping[str, Any]]) -> bool:
        """New generation of a date from its merged rows (caller holds the lock). False when the digest is unchanged."""
        digest = self.day_digest(merged.values())
        if manifest and manifest.get("content_digest") == digest:
            self.counters["days_unchanged"] += 1
            return False
        if manifest:
            manifest = self._upgrade_manifest(trade_date, manifest)
        generation = int(manifest.get("generation", 0)) + 1 if manifest else 1
        ordered = sorted(merged.values(), key=lambda r: (r["market"], r["symbol"]))
        files, new_paths = self._write_parts(pa, pq, trade_date, generation, ordered)
        schema = _schema(pa)
        self._write_lineage(
            trade_date, ingest_run_id, calendar_evidence or {}, connector_id, observed_at, merged.values(),
            captures=captures)
        self._hit("after_lineage")
        lineage_captures = self._bound_captures(trade_date, ordered)
        new_manifest = {
            "schema_version": DAILY_BARS_SCHEMA_VERSION, "dataset": self.declaration.dataset,
            "key_fields": list(self.declaration.key_fields), "trade_date": trade_date,
            "generation": generation, "columns": [f.name for f in schema], "files": files, "row_count": len(ordered),
            "symbol_count": len({r["symbol"] for r in ordered}),
            "bytes": sum(f["bytes"] for f in files), "content_digest": digest,
            "lineage_refs": sorted({str(r["lineage_ref"]) for r in ordered}),  # the runs this generation's rows refer to
            "lineage_captures": lineage_captures,  # capture facts its rows back, by run
        }
        not_traded = [r for r in ordered if r.get("close") is None and r.get("trading_status") == "not_traded"]
        new_manifest["survivorship_evidence"] = build_day_survivorship_evidence(
            trade_date, new_manifest, {rid: {"captures": caps} for rid, caps in lineage_captures.items()}, not_traded,
        )
        manifest_path = self._manifest_path(trade_date)
        tmp_manifest = manifest_path.with_name(manifest_path.name + ".tmp")
        with open(tmp_manifest, "wb") as handle:
            handle.write(json.dumps(new_manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        self._hit("before_manifest_rename")
        os.replace(tmp_manifest, manifest_path)  # LAST: this makes the new set visible
        _fsync_dir(self.manifest_dir)
        self._hit("after_manifest_rename")
        self._write_lineage(trade_date, None, {}, None, None, merged.values(), retain_previous=False)  # swapped: trim to the new generation
        keep = {p.resolve() for p in new_paths}
        for stale in self.bars_dir.glob(f"market=*/date={trade_date}/*"):
            if stale.resolve() not in keep:
                stale.unlink(missing_ok=True)
        self.counters["rows_written"] += len(ordered)
        self.counters["days_written"] += 1
        return True

    def _write_lineage(
        self,
        trade_date: str,
        ingest_run_id: str | None,
        calendar_evidence: Mapping[str, Mapping[str, Any]],
        connector_id: str | None,
        observed_at: str | None,
        rows: Iterable[Mapping[str, Any]],
        captures: Sequence[Mapping[str, Any]] = (),
        retain_previous: bool = True,
    ) -> None:
        path = self.lineage_dir / f"date={trade_date}.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            doc = {"trade_date": trade_date, "calendar_evidence": {}, "runs": {}}
        doc["calendar_evidence"].update({k: dict(v) for k, v in calendar_evidence.items()})
        rows = list(rows)
        # the manifest swap comes after this write: the still committed generation keeps its runs and evidence until it swaps
        previous = self._committed_ids(trade_date) if retain_previous else {}
        referenced = {r["lineage_ref"] for r in rows} | set(previous)
        doc["runs"] = {k: v for k, v in doc["runs"].items() if k in referenced}  # drop runs no row refers to
        if retain_previous:
            # capture claims a write left in the shared lineage but never committed (interrupted after the lineage
            # write) are stale: the old captures come from the committed manifest, only incoming evidence composes
            # an absent manifest (first generation never committed) means zero committed captures
            bound = (self.read_manifest(trade_date) or {}).get("lineage_captures")
            if not isinstance(bound, dict):
                bound = {}
            for rid, held_run in doc["runs"].items():
                held_run["captures"] = [dict(c) for c in bound.get(rid) or ()]
                if not held_run["captures"]:
                    held_run.pop("captures")
        for rid, held_run in doc["runs"].items():
            if retain_previous and held_run.get("captures"):
                held_run["captures"] = expand_prefix_captures(held_run["captures"], previous.get(rid, set()))
        run = None
        if ingest_run_id is not None:  # None: a removal rewrite adds no run, it only drops runs no remaining row refers to
            run = doc["runs"].setdefault(ingest_run_id, {"connector_id": connector_id, "observed_at": observed_at})
        if captures and run is not None:  # once per run, not per row: the survivorship attestation rebuilds its capture ref from these
            run["captures"] = list(run.get("captures", [])) + [dict(c) for c in captures]
        committed: dict[str, set[str]] = {}
        for r in rows:
            committed.setdefault(str(r["lineage_ref"]), set()).add(str(r.get("source_id") or ""))
        for rid, ids in previous.items():
            committed.setdefault(rid, set()).update(ids)
        for rid, held_run in doc["runs"].items():
            if held_run.get("captures"):
                held_run["captures"] = compact_captures(held_run["captures"], committed.get(rid, set()))
        _atomic_write_bytes(path, json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8"))

    def _bound_captures(self, trade_date: str, rows: Iterable[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """Capture facts the lineage holds that a row of ``rows`` (the generation about to be committed) backs at
        source granularity, with ``status_known`` taken from those rows (see ``bound_captures``). Stored in the
        manifest, so the capture/run/status binding swaps atomically with the rows and an evidence-only reader
        needs no price file and cannot be moved by a lineage write that never committed."""
        try:
            doc = json.loads((self.lineage_dir / f"date={trade_date}.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        facts: dict[str, dict[str, bool]] = {}
        for r in rows:
            ids = facts.setdefault(str(r["lineage_ref"]), {})
            sid = str(r.get("source_id") or "")
            ids[sid] = ids.get(sid, False) or r.get("trading_status") in TRADING_STATUSES
        return bound_captures(doc.get("runs") or {}, facts)

    def _write_manifest(self, trade_date: str, manifest: Mapping[str, Any]) -> None:
        manifest_path = self._manifest_path(trade_date)
        tmp_manifest = manifest_path.with_name(manifest_path.name + ".tmp")
        with open(tmp_manifest, "wb") as handle:
            handle.write(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_manifest, manifest_path)
        _fsync_dir(self.manifest_dir)

    def _read_status_only_not_traded(self, manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Read ``trading_status == 'not_traded'`` rows from ``status_only`` files only; never opens price Parquet."""
        status_entries = [e for e in manifest.get("files", ()) if e.get("kind") == STATUS_ONLY_KIND]
        if not status_entries:
            return []
        _, pq = _require_pyarrow()
        out: list[dict[str, Any]] = []
        for entry in status_entries:
            path = self.bars_dir / entry["path"]
            if not path.is_file() or path.stat().st_size != int(entry["bytes"]):
                raise DailyBarsCorrupt(f"daily bars file {entry['path']} is missing or has a different size")
            table = pq.ParquetFile(path).read(
                columns=["symbol", "source_id", "lineage_ref", "trading_status"], use_threads=False,
            )
            out.extend(r for r in table.to_pylist() if r["trading_status"] == "not_traded")
        return out

    def _upgrade_manifest(self, trade_date: str, manifest: Mapping[str, Any]) -> Mapping[str, Any]:
        """A retained manifest without ``lineage_captures`` is rewritten (same generation, same files and digest) with
        the capture binding of its own committed rows BEFORE a write mutates the shared lineage, so an interrupted
        first write after the upgrade cannot add a capture the committed generation never held. Caller holds the lock."""
        if isinstance(manifest.get("lineage_captures"), dict):
            return manifest
        facts = committed_row_facts(self.bars_dir, manifest)
        lineage_captures = self._bound_captures_of(trade_date, facts)
        upgraded = {**manifest, "lineage_refs": sorted(facts), "lineage_captures": lineage_captures}
        not_traded = self._read_status_only_not_traded(upgraded)
        upgraded["survivorship_evidence"] = build_day_survivorship_evidence(
            trade_date, upgraded, {rid: {"captures": caps} for rid, caps in lineage_captures.items()}, not_traded,
        )
        self._write_manifest(trade_date, upgraded)
        return upgraded

    def has_fresh_survivorship_evidence(self, trade_date: str) -> bool:
        """Read-only: True when the stored day manifest holds a valid, digest-bound survivorship summary."""
        try:
            manifest = self.read_manifest(trade_date)
        except (OSError, DailyBarsCorrupt):
            return False
        return valid_day_survivorship_evidence(
            manifest, lineage_path=self.lineage_dir / f"date={trade_date}.json",
        ) is not None

    def summarize_day_survivorship(self, trade_date: str) -> dict[str, Any]:
        """Compute and atomically persist ``survivorship_evidence`` in an existing day manifest under the store lock.

        Keeps the exact generation, files, and ``content_digest`` unchanged (never rewrites Parquet).
        For modern manifests (with ``lineage_captures``), reads neither lineage nor price Parquet; for legacy
        manifests without ``lineage_captures``, reads that day's lineage and status-only Parquet only.
        """
        if validate_trade_date(trade_date) != trade_date:
            raise DailyBarsError(f"trade_date {trade_date!r} is not an ISO date")
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self._lock_path(), "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                manifest = self.read_manifest(trade_date)
                if manifest is None:
                    return {"trade_date": trade_date, "written": False, "reason": "no_manifest", "summary_bytes": 0}
                lineage_path = self.lineage_dir / f"date={trade_date}.json"
                if valid_day_survivorship_evidence(manifest, lineage_path=lineage_path) is not None:
                    return {"trade_date": trade_date, "written": False, "reason": "already_fresh", "summary_bytes": 0}
                bound = manifest.get("lineage_captures")
                if isinstance(bound, dict):
                    runs: Mapping[str, Mapping[str, Any]] = {rid: {"captures": caps} for rid, caps in bound.items()}
                else:
                    try:
                        raw = lineage_path.read_bytes()
                        doc = json.loads(raw)
                        manifest["lineage_file"] = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                    except FileNotFoundError:
                        doc = {}
                    except ValueError as exc:
                        raise DailyBarsCorrupt(f"lineage for {trade_date} is not valid JSON") from exc
                    runs = doc.get("runs") or {}
                not_traded = self._read_status_only_not_traded(manifest)
                ev = build_day_survivorship_evidence(
                    trade_date, manifest, runs, not_traded, lineage_path=lineage_path,
                )
                updated = {**manifest, "survivorship_evidence": ev}
                self._write_manifest(trade_date, updated)
                return {
                    "trade_date": trade_date,
                    "written": True,
                    "reason": "summarized",
                    "summary_bytes": len(_canonical(ev).encode("utf-8")),
                }
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def _bound_captures_of(self, trade_date: str, facts: Mapping[str, Mapping[str, bool]]) -> dict[str, list[dict[str, Any]]]:
        try:
            doc = json.loads((self.lineage_dir / f"date={trade_date}.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        return bound_captures(doc.get("runs") or {}, facts)

    @staticmethod
    def _captures_of(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Distinct all-market capture facts of the incoming rows. ``row_source_id`` is the join key with the
        row's ``source_id`` column; ``status_known`` says that a row of the capture carried a trading status."""
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            cap = row.get("_capture")
            if not cap:
                continue
            item = {**cap, "row_source_id": str(row.get("source_id") or "")}
            key = _canonical(item)
            held = out.setdefault(key, {**item, "status_known": False})
            if row.get("trading_status") in TRADING_STATUSES:
                held["status_known"] = True
        return sorted(out.values(), key=_canonical)

    # -- venue capture repair (SOURCE-DAILY-BARS-LINEAGE-TWSE-CAPTURE-GAP-20261129) ---------------
    def _committed_ids(self, trade_date: str, manifest: Mapping[str, Any] | None = None) -> dict[str, set[str]]:
        """``lineage_ref`` -> row ``source_id`` set of the committed manifest generation (empty without a manifest)."""
        manifest = manifest if manifest is not None else self.read_manifest(trade_date)
        return committed_source_ids(self.bars_dir, manifest)

    def lineage_venues(self, trade_date: str) -> set[str]:
        """Venues (TWSE, TPEx) whose all-market capture the day's lineage records AND the committed manifest backs.

        The lineage file is written before the manifest swap, so after an interrupted write it can name a run whose
        rows never became visible. A capture counts only when a row of the committed generation refers to its run
        (``lineage_ref``) and, when the capture names a ``row_source_id``, carries that ``source_id``. No manifest: empty."""
        manifest = self.read_manifest(trade_date)
        if manifest is None:
            return set()
        bound = manifest.get("lineage_captures")
        if isinstance(bound, dict):  # bound to the committed generation: lineage written by an interrupted write is not read
            return {str(cap["venue"]) for caps in bound.values() for cap in caps if cap.get("venue")}
        try:
            doc = json.loads((self.lineage_dir / f"date={trade_date}.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return set()
        except ValueError as exc:
            raise DailyBarsCorrupt(f"lineage for {trade_date} is not valid JSON") from exc
        runs = {rid: run for rid, run in (doc.get("runs") or {}).items() if run.get("captures")}
        if not runs:
            return set()
        committed = self._committed_ids(trade_date, manifest)
        out: set[str] = set()
        for rid, run in runs.items():
            for cap in run["captures"]:
                if cap.get("venue") and capture_backed(cap, committed.get(rid)):
                    out.add(str(cap["venue"]))
        return out

    def repair_venue_captures(
        self,
        trade_date: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        ingest_run_id: str,
        connector_id: str | None = None,
        observed_at: str | None = None,
    ) -> dict[str, Any]:
        """Add the bars of the retained venue captures that a day does not hold, and record their captures.

        ``rows`` are ``extract_rows`` output of the retained run files (conflicting duplicates already refused there).
        Every row that carries a venue capture (TWSE, TPEx) is compared with the committed day by key, over all its
        manifest files (price and ``status_only``), whether or not the day's lineage already records that venue: a
        recorded venue whose capture is partial gets its missing keys too (review R2 B1). Only keys the day does not
        hold are added (under ``ingest_run_id``); a stored row is never changed, so prices and volumes of a stored key
        stay as they are, and a stored key whose run file copy has other prices is counted (``differs_from_stored``),
        never replaced. The capture facts recorded are the ones an ordinary ``write_day`` of the added rows records
        (``_captures_of``: one per distinct ``row_source_id``), so the not traded join of the survivorship attestation
        reads a repaired day like a written one. A day with no manifest (never stored) is created. A venue that is not
        recorded and has nothing to add stays unrecorded (``venues_unrecorded``), because a capture without its bars
        would claim coverage the store does not have. ``per_venue`` is the stored-vs-run key comparison per venue. A
        second call finds every key stored and writes nothing."""
        pa, pq = _require_pyarrow()
        if validate_trade_date(trade_date) != trade_date:
            raise DailyBarsError(f"trade_date {trade_date!r} is not an ISO date")
        for row in rows:
            if row.get("trade_date") != trade_date:
                raise DailyBarsError("row trade_date does not match the partition being written")
        out: dict[str, Any] = {"trade_date": trade_date, "added_rows": 0, "kept_existing": 0, "venues_recorded": [],
                               "venues_unrecorded": [], "written": False, "created_day": False, "per_venue": {},
                               "stored_keys_before": 0, "stored_keys_after": 0}
        self.bars_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.manifest_dir / ".lock", "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                recorded = self.lineage_venues(trade_date)
                manifest = self.read_manifest(trade_date)
                current = self._read_day_rows(manifest) if manifest else {}
                out["stored_keys_before"] = out["stored_keys_after"] = len(current)
                wanted = [r for r in rows if (r.get("_capture") or {}).get("venue")]
                per_venue = out["per_venue"]
                for venue in sorted({r["_capture"]["venue"] for r in wanted} | recorded):
                    per_venue[venue] = {"recorded_before": venue in recorded, "run_keys": 0, "already_stored": 0,
                                        "added": 0, "differs_from_stored": 0}
                if not wanted:
                    return out
                merged = {key: {k: old.get(k) for k in _RAW_ROW_FIELDS} for key, old in current.items()}
                added: list[dict[str, Any]] = []
                for row in wanted:
                    key = (row["market"], row["symbol"], row["trade_date"])
                    count = per_venue[row["_capture"]["venue"]]
                    count["run_keys"] += 1
                    if key in merged:
                        out["kept_existing"] += 1
                        count["already_stored"] += 1
                        old = current.get(key) or merged[key]
                        if any(old.get(f) != row.get(f) for f in ("open", "high", "low", "close")):
                            count["differs_from_stored"] += 1
                        continue
                    fixed = {**row, "ingest_run_id": ingest_run_id, "lineage_ref": ingest_run_id}
                    merged[key] = {k: fixed.get(k) for k in _RAW_ROW_FIELDS}
                    added.append(fixed)
                    count["added"] += 1
                added_venues = {r["_capture"]["venue"] for r in added}
                out["venues_unrecorded"] = sorted(v for v in per_venue if v not in recorded and v not in added_venues)
                if not added:
                    return out
                out["added_rows"] = len(added)
                out["venues_recorded"] = sorted(added_venues)
                out["created_day"] = manifest is None
                out["written"] = self._publish_day(
                    pa, pq, trade_date, manifest, merged, ingest_run_id=ingest_run_id, calendar_evidence=None,
                    connector_id=connector_id, observed_at=observed_at, captures=self._captures_of(added))
                out["stored_keys_after"] = len(merged)
                return out
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    # -- retention support (SOURCE-RETENTION-SWEEPER-20261118-R2) -----------------------------
    def dates(self) -> list[str]:
        if not self.manifest_dir.is_dir():
            return []
        return sorted(p.name[5:-5] for p in self.manifest_dir.glob("date=*.json"))

    def lineage_dates(self) -> list[str]:
        if not self.lineage_dir.is_dir():
            return []
        return sorted(p.name[5:-5] for p in self.lineage_dir.glob("date=*.json"))

    def _lineage_size(self, trade_date: str) -> int:
        try:
            return (self.lineage_dir / f"date={trade_date}.json").stat().st_size
        except OSError:
            return 0

    def remove_rows(
        self,
        trade_date: str,
        should_remove: Callable[[Mapping[str, Any]], bool],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Remove the rows ``should_remove(row)`` selects from one date.

        ``row`` has ``market``, ``symbol``, ``trade_date``, ``lineage_ref``. The rewrite is the normal write protocol:
        new part files (temp write, fsync, rename), the lineage rewritten to the runs the kept rows refer to, then
        the manifest swap LAST. A kill before the swap leaves the previous complete date; a reader sees the old
        manifest or the new one, never a mixture. A date left with no row is deleted (``delete_day``).
        ``dry_run`` measures and writes nothing.
        """
        _, pq = _require_pyarrow()
        empty = {"trade_date": trade_date, "rows": 0, "removed": 0, "remaining": 0, "bytes_before": 0, "bytes_freed": 0,
                 "lineage_bytes_freed": 0, "deleted_day": False}
        with self._lock, open(self._lock_path(), "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                manifest = self.read_manifest(trade_date)
                if manifest is None:
                    return empty
                bytes_before = int(manifest.get("bytes", 0))
                # Cheap pass: the three small columns only. A date without a hit is not rewritten.
                hit = 0
                total = 0
                for entry in manifest.get("files", ()):
                    path = self.bars_dir / entry["path"]
                    if not path.is_file() or path.stat().st_size != int(entry["bytes"]):
                        raise DailyBarsCorrupt(f"daily bars file {entry['path']} is missing or has a different size")
                    for batch in pq.ParquetFile(path).iter_batches(
                            batch_size=SLICE_ROWS, columns=["market", "symbol", "trade_date", "lineage_ref"]):
                        cols = batch.to_pylist()
                        total += len(cols)
                        hit += sum(1 for r in cols if should_remove(r))
                        time.sleep(0.001)
                result = {**empty, "rows": total, "removed": hit, "remaining": total - hit, "bytes_before": bytes_before}
                if hit == 0:
                    return result
                lineage_before = self._lineage_size(trade_date)
                if dry_run:
                    share = hit / total if total else 0
                    result["bytes_freed"] = int(bytes_before * share)
                    result["deleted_day"] = hit == total
                    result["lineage_bytes_freed"] = lineage_before if hit == total else 0
                    return result
                rows = self._read_day_rows_sliced(manifest)
                kept = {k: v for k, v in rows.items() if not should_remove(v)}
                if not kept:
                    self._delete_day_locked(trade_date, manifest)
                    result.update(removed=total, remaining=0, bytes_freed=bytes_before, deleted_day=True,
                                  lineage_bytes_freed=lineage_before)
                    return result
                manifest = self._upgrade_manifest(trade_date, manifest)
                generation = int(manifest.get("generation", 0)) + 1
                ordered = sorted(kept.values(), key=lambda r: (r["market"], r["symbol"]))
                files, new_paths = self._write_parts(*_require_pyarrow(), trade_date, generation, ordered, yield_gil=True)
                self._write_lineage(trade_date, None, {}, None, None, ordered)
                self._hit("after_lineage")
                lineage_captures = self._bound_captures(trade_date, ordered)
                new_manifest = {
                    "schema_version": DAILY_BARS_SCHEMA_VERSION, "dataset": self.declaration.dataset,
                    "key_fields": list(self.declaration.key_fields), "trade_date": trade_date,
                    "generation": generation, "columns": [f.name for f in _schema(_require_pyarrow()[0])], "files": files,
                    "row_count": len(ordered), "symbol_count": len({r["symbol"] for r in ordered}),
                    "bytes": sum(f["bytes"] for f in files), "content_digest": self.day_digest(ordered, yield_gil=True),
                    "lineage_refs": sorted({str(r["lineage_ref"]) for r in ordered}),
                    "lineage_captures": lineage_captures,
                }
                not_traded = [r for r in ordered if r.get("close") is None and r.get("trading_status") == "not_traded"]
                new_manifest["survivorship_evidence"] = build_day_survivorship_evidence(
                    trade_date, new_manifest, {rid: {"captures": caps} for rid, caps in lineage_captures.items()}, not_traded,
                )
                manifest_path = self._manifest_path(trade_date)
                tmp_manifest = manifest_path.with_name(manifest_path.name + ".tmp")
                with open(tmp_manifest, "wb") as handle:
                    handle.write(json.dumps(new_manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                    handle.flush()
                    os.fsync(handle.fileno())
                self._hit("before_manifest_rename")
                os.replace(tmp_manifest, manifest_path)  # LAST: this makes the smaller set visible
                _fsync_dir(self.manifest_dir)
                self._hit("after_manifest_rename")
                self._write_lineage(trade_date, None, {}, None, None, ordered, retain_previous=False)  # swapped: trim
                keep = {p.resolve() for p in new_paths}
                for stale in self.bars_dir.glob(f"market=*/date={trade_date}/*"):
                    if stale.resolve() not in keep:
                        stale.unlink(missing_ok=True)
                result.update(removed=hit, remaining=len(ordered), bytes_freed=bytes_before - new_manifest["bytes"],
                              lineage_bytes_freed=max(0, lineage_before - self._lineage_size(trade_date)))
                self.counters["days_written"] += 1
                return result
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def _lock_path(self) -> Path:
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        return self.manifest_dir / ".lock"

    def _delete_day_locked(self, trade_date: str, manifest: Mapping[str, Any] | None) -> None:
        """Manifest first (the date stops existing for readers in one step), then parts, then lineage.
        A kill after the first step leaves orphan files that ``delete_orphans`` / ``sweep_interrupted`` remove."""
        manifest_path = self._manifest_path(trade_date)
        manifest_path.unlink(missing_ok=True)
        _fsync_dir(self.manifest_dir)
        self._hit("after_manifest_unlink")
        for entry in (manifest or {}).get("files", ()):
            (self.bars_dir / entry["path"]).unlink(missing_ok=True)
        for stale in self.bars_dir.glob(f"market=*/date={trade_date}/*"):
            stale.unlink(missing_ok=True)
        for part_dir in self.bars_dir.glob(f"market=*/date={trade_date}"):
            try:
                part_dir.rmdir()
            except OSError:
                pass
        (self.lineage_dir / f"date={trade_date}.json").unlink(missing_ok=True)

    def delete_day(self, trade_date: str) -> dict[str, Any]:
        with self._lock, open(self._lock_path(), "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                manifest = self.read_manifest(trade_date)
                freed = int((manifest or {}).get("bytes", 0))
                lineage = self._lineage_size(trade_date)
                self._delete_day_locked(trade_date, manifest)
                return {"trade_date": trade_date, "bytes_freed": freed, "lineage_bytes_freed": lineage}
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def delete_orphan_lineage(self) -> int:
        """Lineage of a date that has no manifest (a delete killed after its manifest step). Returns bytes removed."""
        freed = 0
        with self._lock, open(self._lock_path(), "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                have = set(self.dates())
                for day in self.lineage_dates():
                    if day not in have:
                        freed += self._lineage_size(day)
                        (self.lineage_dir / f"date={day}.json").unlink(missing_ok=True)
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)
        return freed

    # -- backfill support ----------------------------------------------------------------------
    def sweep_interrupted(self) -> dict[str, int]:
        """Remove what a killed writer left behind: temp files and part files no manifest references.

        A writer only ever has one trade date in flight, so the residue of an interrupted run
        belongs to one date. Published dates (manifest present) are never touched except for
        their unreferenced generations."""
        removed = {"temp_files": 0, "orphan_parts": 0}
        with self._lock:
            for base in (self.bars_dir, self.lineage_dir):
                if base.is_dir():
                    for path in list(base.rglob("*")):
                        if path.is_file() and (path.name.endswith(".tmp") or ".tmp-" in path.name):
                            path.unlink(missing_ok=True)
                            removed["temp_files"] += 1
            if self.bars_dir.is_dir():
                for date_dir in list(self.bars_dir.glob("market=*/date=*")):
                    trade_date = date_dir.name[5:]
                    manifest = self.read_manifest(trade_date)
                    keep = {self.bars_dir / e["path"] for e in (manifest or {}).get("files", ())}
                    for part in list(date_dir.iterdir()):
                        if part not in keep:
                            part.unlink(missing_ok=True)
                            removed["orphan_parts"] += 1
                    if not any(date_dir.iterdir()):
                        date_dir.rmdir()
        return removed

    def verify_day(self, trade_date: str) -> dict[str, Any]:
        """Check one published day against its manifest (files, sizes, row and symbol counts)."""
        manifest = self.read_manifest(trade_date)
        if manifest is None:
            return {"trade_date": trade_date, "verified": False, "reason": "no_manifest"}
        try:
            rows = self._read_day_rows(manifest)
        except DailyBarsCorrupt as exc:
            return {"trade_date": trade_date, "verified": False, "reason": str(exc)}
        digest = self.day_digest(rows.values())
        ok = (
            len(rows) == manifest.get("row_count")
            and len({r["symbol"] for r in rows.values()}) == manifest.get("symbol_count")
            and digest == manifest.get("content_digest")
        )
        return {
            "trade_date": trade_date, "verified": ok, "reason": None if ok else "manifest_mismatch",
            "row_count": len(rows), "symbol_count": manifest.get("symbol_count"),
            "content_digest": manifest.get("content_digest"),
        }

    def symbol_stats(self, start: str | None = None, end: str | None = None) -> dict[str, tuple[int, str, str]]:
        """``{symbol: (days, first_date, last_date)}`` over stored days; reads the symbol column only."""
        _, pq = _require_pyarrow()
        stats: dict[str, tuple[int, str, str]] = {}
        if not self.manifest_dir.is_dir():
            return stats
        for path in sorted(self.manifest_dir.glob("date=*.json")):
            trade_date = path.name[5:-5]
            if (start and trade_date < start) or (end and trade_date > end):
                continue
            manifest = self.read_manifest(trade_date) or {}
            seen: set[str] = set()
            for entry in manifest.get("files", ()):
                if entry.get("kind") == STATUS_ONLY_KIND:
                    continue  # a security that did not trade has no bar
                seen.update(pq.read_table(self.bars_dir / entry["path"], columns=["symbol"])["symbol"].to_pylist())
            for symbol in seen:
                days, first, last = stats.get(symbol, (0, trade_date, trade_date))
                stats[symbol] = (days + 1, min(first, trade_date), max(last, trade_date))
        return stats

    # -- budget and health -------------------------------------------------------------------
    def budget_report(self) -> dict[str, Any]:
        """Measured bytes per day and total, with the alarm fields of design section 6."""
        bars_total = bars_max_day = lineage_total = lineage_max_day = 0
        max_day = None
        days = 0
        if self.manifest_dir.is_dir():
            for path in sorted(self.manifest_dir.glob("date=*.json")):
                try:
                    manifest = json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    continue
                days += 1
                size = int(manifest.get("bytes", 0))
                bars_total += size
                if size > bars_max_day:
                    bars_max_day, max_day = size, manifest.get("trade_date")
        if self.lineage_dir.is_dir():
            for path in self.lineage_dir.glob("date=*.json"):
                size = path.stat().st_size
                lineage_total += size
                lineage_max_day = max(lineage_max_day, size)
        alarms = []
        if bars_max_day > DAILY_BARS_DAY_ALARM_BYTES:
            alarms.append("daily_bars_day_over_6mb")
        if bars_total > DAILY_BARS_TOTAL_CEILING_BYTES:
            alarms.append("daily_bars_total_over_2_5gb")
        if lineage_max_day > LINEAGE_DAY_ALARM_BYTES:
            alarms.append("lineage_day_over_1_5x")
        if lineage_total > LINEAGE_TOTAL_CEILING_BYTES:
            alarms.append("lineage_total_over_200mb")
        return {
            "days": days, "daily_bars_total_bytes": bars_total, "daily_bars_max_day_bytes": bars_max_day,
            "daily_bars_max_day": max_day, "lineage_total_bytes": lineage_total,
            "lineage_max_day_bytes": lineage_max_day, "alarms": alarms,
            "limits": {
                "daily_bars_day_alarm_bytes": DAILY_BARS_DAY_ALARM_BYTES,
                "daily_bars_total_ceiling_bytes": DAILY_BARS_TOTAL_CEILING_BYTES,
                "lineage_day_alarm_bytes": LINEAGE_DAY_ALARM_BYTES,
                "lineage_total_ceiling_bytes": LINEAGE_TOTAL_CEILING_BYTES,
            },
        }

    def enforce_budget(self) -> dict[str, Any]:
        report = self.budget_report()
        if report["alarms"]:
            raise DailyBarsBudgetExceeded("daily bars budget exceeded: " + ", ".join(report["alarms"]))
        return report

    def health(self) -> dict[str, Any]:
        report = self.budget_report()
        return {
            "schema_version": "daily_bars_health.v1", "counters": dict(self.counters),
            "last_error": self.last_error, "alarms": report["alarms"], "budget": report,
            "volume": self.volume_health(),
        }

    VOLUME_NULL_SHARE = 0.05

    def _manifest_digest(self, trade_date: str) -> str | None:
        try:
            manifest = self.read_manifest(trade_date)
        except (OSError, DailyBarsCorrupt):
            return None
        digest = manifest.get("content_digest") if isinstance(manifest, Mapping) else None
        return digest if isinstance(digest, str) and digest else None

    def volume_health(self) -> dict[str, Any]:
        """Read-only: stored days whose traded rows lack a traded value on more than 5 % of them, and stored rows
        with null ``available_time``, from the completion state (no parquet is read here); ``unexamined_days`` have
        not been looked at by the completion yet, and ``available_time_unexamined_days`` have not been examined for
        ``available_time`` against the current manifest yet. DAILY-BARS-COLLECTOR-VOLUME-VALUE-20261125 /
        SOURCE-DAILY-BARS-NULL-AVAILABLE-TIME-COMPLETION-20261204."""
        try:
            state = json.loads((self.root / "daily_bars_completion_state.json").read_text(encoding="utf-8"))
            days = state.get("days") if isinstance(state, Mapping) and isinstance(state.get("days"), Mapping) else {}
            last_run = state.get("last_run") if isinstance(state, Mapping) else None
        except (OSError, ValueError):
            days, last_run = {}, None
        stored = self.read_manifest_dates()
        stored_set = set(stored)
        over = [
            {"trade_date": d, "traded_rows": v.get("traded_rows"), "no_value": v.get("no_value"), "status": v.get("status")}
            for d, v in sorted(days.items(), reverse=True)
            if d in stored_set and v.get("traded_rows") and (v.get("no_value") or 0) / v["traded_rows"] > self.VOLUME_NULL_SHARE]
        null_at_days: list[str] = []
        null_at_rows = 0
        at_unexamined = 0
        for d in sorted(stored, reverse=True):
            entry = days.get(d)
            digest = self._manifest_digest(d)
            no_at = entry.get("no_available_time") if isinstance(entry, Mapping) else None
            if (
                not isinstance(entry, Mapping)
                or not digest
                or entry.get("digest") != digest
                or not isinstance(no_at, int)
                or isinstance(no_at, bool)
                or no_at < 0
            ):
                at_unexamined += 1
                continue
            null_at_rows += no_at
            if no_at > 0:
                null_at_days.append(d)
        return {"stored_days": len(stored), "examined_days": sum(1 for d in stored if d in days),
                "unexamined_days": sum(1 for d in stored if d not in days), "days_over_threshold": len(over),
                "unretained_days": sum(1 for d in stored if (days.get(d) or {}).get("status") == "unretained"),
                "null_available_time_rows": null_at_rows,
                "null_available_time_days": null_at_days[:500],
                "available_time_unexamined_days": at_unexamined,
                "last_run": last_run, "completion_failed": bool((last_run or {}).get("failed")),
                "days": over[:500]}

    def record_dual_write_error(self, exc: BaseException) -> None:
        self.counters["dual_write_errors"] += 1
        self.last_error = f"{type(exc).__name__}: {exc}"[:300]


# ---------------------------------------------------------------------------------------------
# SOURCE-DATASETS-KEYED-WRITE-20261119: every other persisted dataset (design section 6A).
# One declaration per dataset: unique key, retention, per-day byte budget, readers. Aliases are the
# record fields that may carry a key part (first present wins). Budgets are section 6A bounds.
# ---------------------------------------------------------------------------------------------
_DATE_ALIASES = ("date", "trade_date", "as_of_date", "event_time")
_SYMBOL_ALIASES = ("symbol_canonical", "symbol", "stock_id", "code")
# Official TWSE/TPEx rows all say ``market = TW``: the market keys only a row that names no symbol (an aggregate). The
# raw official names are the ones ``taiwan_official`` reads the symbol from.
_OFFICIAL_SYMBOL_ALIASES = _SYMBOL_ALIASES + ("SecuritiesCompanyCode", "Code", "證券代號", "股票代號")
_MARKET_FALLBACK = (("symbol", ("market",)),)
SYMBOL_FIRST_KEY_VERSION = "symbol_before_market.v1"


def _decl(dataset, key, aliases, *, partition="trade_date", optional=(), retention=2555, budget, readers=(),
          fallback=(), key_version=None):
    return DatasetKeyDeclaration(
        dataset=dataset, key_fields=tuple(key), partition_field=partition, key_aliases=tuple(tuple(a) for a in aliases),
        optional_key_fields=tuple(optional), retention_days=retention, day_budget_bytes=budget, readers=tuple(readers),
        key_fallback_aliases=tuple(fallback), key_version=key_version)


_MB = 1_000_000
KEYED_DATASETS: dict[str, DatasetKeyDeclaration] = {d.dataset: d for d in (
    _decl("tw_index_daily", ("index_code", "trade_date"), (("index_code", "index_id", "symbol_canonical", "symbol"), _DATE_ALIASES),
          budget=int(0.1 * _MB), readers=("services/research/regime/features.py", "services/source_ingestion/feature_catalogue.py")),
    _decl("tw_index_ohlc_daily", ("index_code", "trade_date"), (("index_code", "index_id", "symbol_canonical", "symbol"), _DATE_ALIASES),
          budget=int(0.1 * _MB), readers=("services/source_ingestion/connectors/collector_bundle.py", "services/research/regime/features.py")),
    _decl("tw_market_breadth_daily", ("market", "trade_date"), (("market", "exchange", "venue"), _DATE_ALIASES),
          retention=None, budget=10_000, readers=("services/research/regime/features.py", "services/source_ingestion/feature_catalogue.py")),
    _decl("tw_institutional_flow", ("symbol", "trade_date", "investor_class"),
          (_OFFICIAL_SYMBOL_ALIASES, _DATE_ALIASES, ("investor_class", "institution", "investor_type")),
          # MARKET-KEYED-FLOW-MARGIN-DAY-BUDGET-20261225: a full TWSE plus TPEx day is about 0.5 MB (flow) and
          # 0.44 MB (margin) gzip (original card estimate); at least 1.5x of that, see design section 6A.
          optional=("symbol", "investor_class"), budget=1 * _MB,
          fallback=_MARKET_FALLBACK, key_version=SYMBOL_FIRST_KEY_VERSION,
          readers=("services/research/regime/features.py", "services/source_ingestion/feature_catalogue.py")),
    _decl("tw_margin_short_balance", ("symbol", "trade_date"), (_OFFICIAL_SYMBOL_ALIASES, _DATE_ALIASES),
          optional=("symbol",), budget=1 * _MB,
          fallback=_MARKET_FALLBACK, key_version=SYMBOL_FIRST_KEY_VERSION,
          readers=("services/research/regime/features.py", "services/source_ingestion/feature_catalogue.py")),
    _decl("tw_broker_top", ("symbol", "trade_date", "side", "rank"),
          (_SYMBOL_ALIASES, _DATE_ALIASES, ("side", "direction"), ("rank", "broker_rank", "broker_id")),
          # SOURCE-BROKER-WHOLE-MARKET-DAILY-20261127: whole market (about 2,000-2,600 symbols x 20 buy + 20 sell), compact
          # rows: measured 2.15 MB gzip for 2,000 symbols (80,000 rows); 6 MB leaves room for 2,600 symbols and real names.
          retention=750, budget=6 * _MB, readers=("services/data-plane/taiwan_reference.py",)),
    _decl("tw_broker_branch_detail", ("symbol", "trade_date", "broker_id", "branch_id"),
          (_SYMBOL_ALIASES, _DATE_ALIASES, ("broker_id", "securities_trader_id"), ("branch_id", "branch", "securities_trader")),
          retention=250, budget=5 * _MB),
    _decl("taifex_ssf_contracts", ("contract_id", "trade_date"), (("contract_id", "contract", "symbol_canonical", "symbol"), _DATE_ALIASES),
          retention=750, budget=int(0.1 * _MB),
          readers=("services/execution/lean_runtime/instrument_candidates.py", "services/execution/lean_runtime/futures_session_inputs.py")),
    _decl("taifex_tx_daily", ("contract_id", "trade_date"), (("contract_id", "contract", "symbol_canonical", "symbol"), _DATE_ALIASES),
          budget=10_000, readers=("services/research/regime/features.py",)),
    _decl("tw_macro_series", ("series_code", "period"), (("series_code", "series_id", "symbol_canonical"), _DATE_ALIASES),
          partition="period", retention=None, budget=10_000, readers=("services/source_ingestion/feature_catalogue.py",)),
    _decl("tw_community_daily", ("symbol", "trade_date", "platform"), (_SYMBOL_ALIASES, _DATE_ALIASES, ("platform", "source")),
          retention=180, budget=int(0.2 * _MB), readers=("services/source_ingestion/feature_catalogue.py",)),
    _decl("collector_news", ("item", "trade_date"), (("url", "content_ref", "source_id"), _DATE_ALIASES),
          retention=365, budget=20 * _MB, readers=("services/search/index_pipeline.py",)),
    _decl("collector_social_posts", ("item", "trade_date"), (("url", "content_ref", "source_id"), _DATE_ALIASES),
          retention=365, budget=20 * _MB, readers=("services/search/index_pipeline.py",)),
    # SOURCE-SURVIVORSHIP-AUX-DATASETS-KEYED-20261204: auxiliary survivorship datasets moved into 6A keyed store
    # with write-time per-date summaries in _manifest/date=*.json and 7-year retention matching daily_bars.
    _decl("tw_trading_suspension", ("venue", "trade_date", "symbol", "suspended_date", "coverage_endpoint"),
          (("venue", "exchange"), _DATE_ALIASES, _SYMBOL_ALIASES, ("suspended_date",), ("coverage_endpoint",)),
          optional=("symbol", "suspended_date", "coverage_endpoint"), retention=2555, budget=500_000,
          readers=("services/source_ingestion/candidate_pool_market_feed.py",
                   "services/source_ingestion/survivorship_attestation.py")),
    _decl("tw_trading_holidays", ("venue", "trade_date", "holiday_name"),
          (("venue", "exchange"), _DATE_ALIASES, ("holiday_name",)),
          optional=("holiday_name",), retention=2555, budget=50_000,
          readers=("services/source_ingestion/candidate_pool_market_feed.py",
                   "services/source_ingestion/survivorship_attestation.py",
                   "services/source_ingestion/connectors/collector_bundle.py")),
    _decl("tw_market_status_capture", ("venue", "trade_date"),
          (("venue", "exchange"), _DATE_ALIASES),
          retention=2555, budget=512_000,
          readers=("services/source_ingestion/candidate_pool_market_feed.py",
                   "services/source_ingestion/survivorship_attestation.py",
                   "services/source_ingestion/connectors/collector_bundle.py")),
)}
SURVIVORSHIP_AUX_KEYED_DATASETS = frozenset({
    "tw_trading_suspension",
    "tw_trading_holidays",
    "tw_market_status_capture",
})
LEGACY_KEYED_SUMMARY = "keyed_survivorship_summary.v1"
KEYED_SURVIVORSHIP_SUMMARY_SCHEMA_VERSION = "keyed_survivorship_summary.v2"
_HOLIDAY_ENDPOINT = {
    "TWSE": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?",
    "TPEx": "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?",
}
_SUSPENSION_ENDPOINT = {
    "TWSE": "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?",
    "TPEx": "https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?",
}
_SUSPENSION_EVENT_FETCH_METADATA_FIELDS = frozenset({"api_endpoint", "serial_no"})
KEYED_VOLATILE_FIELDS = frozenset({
    "ingest_time", "available_time", "ingest_run_id", "fetched_at", "observed_at", "created_at", "raw_ref", "content_ref"})
KEYED_SCHEMA_VERSION = "keyed_dataset_manifest.v1"


def parse_suspension_endpoint(venue: str, endpoint: str) -> tuple[str, str, str] | None:
    """Extract official suspension fetch coverage ``(first_date, last_date, endpoint)`` for TWSE/TPEx."""
    prefix = _SUSPENSION_ENDPOINT.get(venue)
    if not prefix or not endpoint.startswith(prefix):
        return None
    if venue == "TWSE":
        start = re.search(r"startDate=(\d{8})", endpoint)
        end = re.search(r"endDate=(\d{8})", endpoint)
        if not (start and end):
            return None
        first = f"{start.group(1)[:4]}-{start.group(1)[4:6]}-{start.group(1)[6:]}"
        last = f"{end.group(1)[:4]}-{end.group(1)[4:6]}-{end.group(1)[6:]}"
        return first, last, endpoint
    year = re.search(r"date=(\d{4})(?:&|$)", endpoint)
    if not year:
        return None
    return f"{year.group(1)}-01-01", f"{year.group(1)}-12-31", endpoint


def _suspension_coverage_record(
    venue: str,
    first: str,
    last: str,
    endpoint: str,
    *,
    connector_id: str = "collector-tw-trading-suspension",
) -> dict[str, Any]:
    return {
        "source_id": f"coverage:{venue}:{first}:{last}:{_sha(endpoint)[:12]}",
        "connector_id": connector_id,
        "dataset": "tw_trading_suspension",
        "metadata": {
            "dataset": "tw_trading_suspension",
            "normalized_row": {
                "dataset": "tw_trading_suspension",
                "record_kind": "fetch_coverage",
                "venue": venue,
                "trade_date": last,
                "date": last,
                "api_endpoint": endpoint,
                "coverage_endpoint": endpoint,
                "coverage_start": first,
                "coverage_end": last,
            },
        },
    }


def keyed_survivorship_summary_binding(
    manifest: Mapping[str, Any],
    *,
    base_dir: Path | None = None,
    legacy: bool = False,
) -> str | None:
    """Sign the file list including each immutable part's size and SHA-256.

    v1's additional stat signatures are reproduced exclusively to authenticate
    old summaries before migration. A missing or truncated part fails closed.
    """
    files = manifest.get("files")
    if not isinstance(files, list):
        return None
    payload = {k: manifest.get(k) for k in (
        "dataset", "partition", "key_fields", "row_count", "bytes", "content_digest",
    )}
    signed_files = []
    if base_dir is not None:
        signatures = []
        for entry in files:
            if not isinstance(entry, dict):
                return None
            rel, size = entry.get("path"), entry.get("bytes")
            if not isinstance(rel, str) or not rel or type(size) is not int:
                return None
            path = base_dir / rel
            try:
                st = path.stat()
                if st.st_size != size:
                    return None
                if legacy:
                    signatures.append([rel, size, st.st_mtime_ns, st.st_ctime_ns])
                elif "sha256" not in entry:
                    entry = {**entry, "sha256": file_sha256(path)}
                elif not isinstance(entry["sha256"], str) or len(entry["sha256"]) != 64:
                    return None
            except FileNotFoundError:
                return None
            signed_files.append(entry)
        if legacy:
            payload["file_signatures"] = signatures
    payload["files"] = files if base_dir is None else signed_files
    return _sha(payload)


def _status_capture_observation(row: Mapping[str, Any]) -> dict[str, Any] | None:
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
    venue = _EXCHANGE_VENUE.get(str(nrow.get("exchange") or meta.get("exchange") or "").upper(), "")
    collector = meta.get("collector") if isinstance(meta.get("collector"), Mapping) else {}
    endpoint = f"bundle://{collector.get('source_id')}"
    upstream = str(nrow.get("upstream_endpoint") or meta.get("upstream_endpoint") or "")
    session = str(nrow.get("trade_date") or nrow.get("date") or "")[:10]
    if _ALL_MARKET_BUNDLES.get(venue) != endpoint or upstream != _ALL_MARKET_UPSTREAM[venue] or len(session) != 10:
        return None
    sha = str(nrow.get("response_sha256") or "")
    if not (
        nrow.get("schema_version") == "tw_market_status_capture.v1"
        and nrow.get("dataset") == "tw_market_status_capture"
        and len(sha) == 64
        and all(c in "0123456789abcdef" for c in sha)
        and meta.get("content_hash") == f"sha256:{sha}"
        and collector.get("bundle_status") == "complete"
    ):
        return None
    bundle_sha12 = str(collector.get("bundle_sha256") or "")[:12]
    ref = f"{endpoint}/tw_market_status_capture/{session}@{upstream}#{bundle_sha12} response-sha256:{sha}"
    non_traded = nrow.get("non_traded")
    return {
        "trade_date": session,
        "venue": venue,
        "status_known": nrow.get("status_known"),
        "no_data": nrow.get("no_data"),
        "row_count": nrow.get("row_count"),
        "non_traded": list(non_traded) if isinstance(non_traded, list) else None,
        "ref": ref,
        "fetched_at": meta.get("available_time"),
    }


def build_keyed_survivorship_summary(
    dataset: str,
    partition: str,
    manifest: Mapping[str, Any],
    records: Iterable[Mapping[str, Any]],
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Build the write-time per-date survivorship summary for one keyed auxiliary partition."""
    binding = keyed_survivorship_summary_binding(manifest, base_dir=base_dir)
    base: dict[str, Any] = {
        "schema_version": KEYED_SURVIVORSHIP_SUMMARY_SCHEMA_VERSION,
        "dataset": dataset,
        "partition": partition,
        "content_digest": str(manifest.get("content_digest") or ""),
        "binding_digest": binding,
    }
    if dataset == "tw_trading_suspension":
        windows: dict[str, set[tuple[str, str, str]]] = {}
        events: dict[str, set[tuple[str, str, str | None]]] = {}
        for row in records:
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
            if nrow.get("dataset") != "tw_trading_suspension":
                continue
            venue = str(nrow.get("venue") or "")
            endpoint = str(nrow.get("api_endpoint") or meta.get("api_endpoint") or "")
            parsed = parse_suspension_endpoint(venue, endpoint)
            if parsed is None:
                continue
            windows.setdefault(venue, set()).add(parsed)
            if nrow.get("record_kind") == "fetch_coverage":
                continue
            symbol = str(nrow.get("symbol") or "")
            suspended = nrow.get("suspended_date")
            if symbol and suspended:
                resumed = str(nrow["resumed_date"]) if nrow.get("resumed_date") else None
                events.setdefault(venue, set()).add((f"{symbol}.{venue}", str(suspended), resumed))
        base["windows"] = {v: [list(w) for w in sorted(ws)] for v, ws in sorted(windows.items())}
        base["events"] = {
            v: [[sym, start, end] for sym, start, end in sorted(es, key=lambda e: (e[0], e[1], e[2] or ""))]
            for v, es in sorted(events.items())
        }
        return base
    if dataset == "tw_trading_holidays":
        closed_days: dict[str, dict[str, str]] = {}
        for row in records:
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
            if nrow.get("dataset") != "tw_trading_holidays":
                continue
            venue = str(nrow.get("venue") or "")
            endpoint = str(nrow.get("api_endpoint") or meta.get("api_endpoint") or "")
            prefix = _HOLIDAY_ENDPOINT.get(venue)
            if not prefix or not endpoint.startswith(prefix):
                continue
            day = str(nrow.get("date") or "")[:10]
            if nrow.get("closed") is True and len(day) == 10:
                closed_days.setdefault(day, {}).setdefault(venue, f"{endpoint}#tw_trading_holidays/{day}")
        base["closed_days"] = {d: dict(sorted(vs.items())) for d, vs in sorted(closed_days.items())}
        return base
    if dataset == "tw_market_status_capture":
        observations: list[dict[str, Any]] = []
        for row in records:
            obs = _status_capture_observation(row)
            if obs is not None:
                observations.append(obs)
        observations.sort(key=lambda o: (str(o.get("trade_date") or ""), str(o.get("venue") or ""), str(o.get("ref") or "")))
        base["observations"] = observations
        return base
    raise KeyedDatasetError(f"unsupported survivorship summary dataset: {dataset}")


def valid_keyed_survivorship_summary(
    manifest: Mapping[str, Any] | None,
    *,
    base_dir: Path | None = None,
    upgrade: bool = True,
) -> dict[str, Any] | None:
    """Authenticate before upgrading v1. Read-only diagnostics pass upgrade=False."""
    summary = manifest.get("survivorship_summary") if isinstance(manifest, Mapping) else None
    if not isinstance(summary, Mapping):
        return None
    if upgrade and base_dir is not None and summary.get("schema_version") == LEGACY_KEYED_SUMMARY:
        upgraded = upgrade_keyed_manifest(manifest, base_dir, persist=True)
        return upgraded["survivorship_summary"] if upgraded else None
    return _validated_summary(manifest, base_dir)


def _validated_summary(manifest: Mapping[str, Any], base_dir: Path | None) -> dict[str, Any] | None:
    dataset = str(manifest.get("dataset") or "")
    if dataset not in SURVIVORSHIP_AUX_KEYED_DATASETS:
        return None
    summary = manifest.get("survivorship_summary")
    if not isinstance(summary, Mapping):
        return None
    legacy = summary.get("schema_version") == LEGACY_KEYED_SUMMARY
    if legacy and base_dir is None:
        return None
    if not legacy and summary.get("schema_version") != KEYED_SURVIVORSHIP_SUMMARY_SCHEMA_VERSION:
        return None
    if summary.get("dataset") != dataset or summary.get("partition") != manifest.get("partition"):
        return None
    digest = manifest.get("content_digest")
    if not isinstance(digest, str) or not digest or summary.get("content_digest") != digest:
        return None
    expected_binding = keyed_survivorship_summary_binding(manifest, base_dir=base_dir, legacy=legacy)
    if expected_binding is None or summary.get("binding_digest") != expected_binding:
        return None
    if dataset == "tw_trading_suspension":
        if not isinstance(summary.get("windows"), Mapping) or not isinstance(summary.get("events"), Mapping):
            return None
    elif dataset == "tw_trading_holidays":
        if not isinstance(summary.get("closed_days"), Mapping):
            return None
    elif dataset == "tw_market_status_capture":
        if not isinstance(summary.get("observations"), list):
            return None
    return dict(summary)


def upgrade_keyed_manifest(
    manifest: Mapping[str, Any], base_dir: Path, *, persist: bool = False,
) -> dict[str, Any] | None:
    """Rebind authenticated v1 data without decoding rows. Never replace a newer generation."""
    summary = _validated_summary(manifest, base_dir)
    if not summary or summary["schema_version"] != LEGACY_KEYED_SUMMARY:
        return None
    partition = _partition_value(manifest.get("partition"))
    dataset = summary["dataset"]
    if not partition or partition != manifest["partition"] or dataset != base_dir.name:
        return None
    store = KeyedDatasetStore(base_dir.parent.parent, KEYED_DATASETS[dataset])
    if store.base != base_dir:
        return None
    try:
        paths = store.committed_part_paths(manifest)
        files = [{**entry, "sha256": file_sha256(path)} for entry, path in zip(manifest["files"], paths)]
    except (FileNotFoundError, KeyedDatasetError):
        return None
    updated = {**manifest, "files": files}
    updated["survivorship_summary"] = {
        **summary, "schema_version": KEYED_SURVIVORSHIP_SUMMARY_SCHEMA_VERSION,
        "binding_digest": keyed_survivorship_summary_binding(updated, base_dir=base_dir),
    }
    if updated["survivorship_summary"]["binding_digest"] is None or _validated_summary(manifest, base_dir) is None:
        return None
    if persist:
        try:
            # Reuse the writer's lock and atomic publication protocol. On a read-only
            # mount or a busy writer the in-memory upgrade is still usable.
            with (store.manifest_dir / ".lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if (store.read_manifest(partition) == manifest and
                        _validated_summary(manifest, base_dir)):
                    store._write_manifest_atomic(partition, updated)
        except OSError:
            pass
    return updated


class KeyedDatasetError(DailyBarsError):
    """Keyed dataset write or read refused; the message is a readable reason."""


def keyed_dataset_dir(root: str | Path, dataset: str) -> Path:
    return Path(root) / "keyed" / dataset


def _partition_value(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    day = validate_trade_date(text)
    if day:
        return day
    return text if len(text) <= 10 and all(c.isalnum() or c == "-" for c in text) else None


class KeyedDatasetStore:
    """Keyed partition writer for one 6A dataset: one record per key, newer replaces older,
    an unchanged re-run writes nothing. Same protocol as DailyBarsStore (parts, then manifest LAST)."""

    def __init__(self, root: str | Path, declaration: DatasetKeyDeclaration, *, fault: Callable[[str], None] | None = None) -> None:
        if not declaration.key_aliases:
            raise KeyedDatasetError(f"dataset {declaration.dataset} has no key aliases declared")
        self.root = Path(root)
        self.declaration = declaration
        self.base = keyed_dataset_dir(root, declaration.dataset)
        self.manifest_dir = self.base / "_manifest"
        self._fault = fault
        self._lock = threading.Lock()
        self.counters = {"rows_written": 0, "days_written": 0, "days_unchanged": 0, "rejected_no_key": 0,
                         "days_preserved": 0}

    # -- key and content ---------------------------------------------------------------------
    @staticmethod
    def _sources(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        meta = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
        nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
        sources: list[Mapping[str, Any]] = [nrow, meta, record]
        raw_row = meta.get("raw_row")
        if isinstance(raw_row, Mapping):
            sources.append(raw_row)
        return sources

    @staticmethod
    def _first_alias(sources: Sequence[Mapping[str, Any]], aliases: Sequence[str]) -> Any:
        for src in sources:
            for alias in aliases:
                if src.get(alias) not in (None, ""):
                    return src[alias]
        return None

    def key_of(self, record: Mapping[str, Any]) -> tuple[tuple[str, ...], str] | None:
        """Return (key parts, partition) or None when a required key part is missing."""
        decl = self.declaration
        sources = self._sources(record)
        fallbacks = dict(decl.key_fallback_aliases)
        parts: list[str] = []
        partition: str | None = None
        for name, aliases in zip(decl.key_fields, decl.key_aliases):
            if name in fallbacks:
                # The compact record keeps a raw row only inside normalized_row when both copies are equal.
                nested = sources[0].get("raw_row")
                value = self._first_alias([*sources, nested] if isinstance(nested, Mapping) else sources, aliases)
                if value is None:
                    value = self._first_alias(sources, fallbacks[name])
            else:
                value = self._first_alias(sources, aliases)
            if name == decl.partition_field:
                partition = _partition_value(value)
                if partition is None:
                    return None
                parts.append(partition)
            elif value is None:
                if name in decl.optional_key_fields:
                    parts.append("")
                else:
                    return None
            else:
                parts.append(str(value))
        return tuple(parts), str(partition)

    @staticmethod
    def content_hash(record: Mapping[str, Any]) -> str:
        sources = KeyedDatasetStore._sources(record)
        nrow = sources[0] or sources[1]
        meta = sources[1] if len(sources) > 1 else {}
        dataset = str(nrow.get("dataset") or meta.get("dataset") or record.get("dataset") or "")
        ignored = KEYED_VOLATILE_FIELDS
        if dataset == "tw_trading_suspension" and nrow.get("record_kind") != "fetch_coverage":
            # Fetch-window query range and row ordinal vary per request even when the suspension
            # event itself is unchanged; fetch coverage is preserved separately per official range.
            ignored = ignored | _SUSPENSION_EVENT_FETCH_METADATA_FIELDS
        cleaned = {k: v for k, v in nrow.items() if k not in ignored}
        raw_row = cleaned.get("raw_row")
        if isinstance(raw_row, Mapping):
            cleaned["raw_row"] = {k: v for k, v in raw_row.items() if k not in KEYED_VOLATILE_FIELDS}
        body = cleaned.get("body")
        if isinstance(body, str) and body.startswith("{") and any(f'"{k}"' in body for k in KEYED_VOLATILE_FIELDS):
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            if isinstance(parsed, Mapping):
                cleaned["body"] = {k: v for k, v in parsed.items() if k not in KEYED_VOLATILE_FIELDS}
        if dataset == "tw_market_status_capture":
            collector = meta.get("collector") if isinstance(meta.get("collector"), Mapping) else None
            content_hash = meta.get("content_hash")
            if collector is not None or content_hash is not None:
                prov: dict[str, Any] = {
                    "content_hash": content_hash,
                    "collector_source_id": collector.get("source_id") if collector else None,
                    "bundle_status": collector.get("bundle_status") if collector else None,
                    "bundle_sha256": collector.get("bundle_sha256") if collector else None,
                }
                if nrow.get("no_data") is True and meta.get("available_time"):
                    day = str(nrow.get("trade_date") or nrow.get("date") or "")[:10]
                    try:
                        stamp = datetime.fromisoformat(str(meta["available_time"]).replace("Z", "+00:00"))
                        if stamp.tzinfo is not None and len(day) == 10:
                            prov["observed_after_day"] = stamp.astimezone(_TAIPEI_TZ).date().isoformat() > day
                    except ValueError:
                        pass
                cleaned["_status_provenance"] = prov
        if dataset == "tw_market_breadth_daily":
            # Preserve the digest of existing, unversioned daily partitions. A
            # historical publication can supersede an identical capture-time copy.
            collector = meta.get("collector") or {}
            if "skipped_index_rows" in collector:
                cleaned["_backfill_manifest"] = collector["manifest_sha256"]
            if record.get("breadth_versions"):
                cleaned["_available"] = nrow.get("available_time") or meta.get("available_time")
                cleaned["_prior"] = record["breadth_versions"]
        return _sha(cleaned)

    def _merge_breadth(self, old: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        """One market/date key, with older publications in the same bounded gzip row.

        Fold both within a pull and against the committed partition. A replay of
        the initial publication must not replace a later correction or restamp
        any version with a new ingest_time.
        """
        versions = {}
        for item in (old, incoming):
            for record in (*item.get("breadth_versions", ()), item):
                stamp = _available_time(self._sources(record))
                if stamp is None:
                    return incoming
                copy = {k: v for k, v in record.items() if k not in ("_hash", "breadth_versions")}
                previous = versions.get(stamp)
                if previous is not None:
                    # A scheduled capture at the exact publication instant must
                    # not erase the verified backfill boundary on daily replay.
                    prior_meta = previous["metadata"]
                    if ("skipped_index_rows" in prior_meta.get("collector", {})
                            and prior_meta["normalized_row"] == copy["metadata"]["normalized_row"]):
                        continue
                if previous is None or self.content_hash(previous) != self.content_hash(copy):
                    versions[stamp] = copy
        ordered = []
        for stamp in sorted(versions):
            version = versions[stamp]
            meta = version["metadata"]
            # Repeated captures of unchanged MI_INDEX counts are not revisions.
            # Compare adjacent values so A -> B -> A keeps both changes.
            if (ordered and meta.get("collector", {}).get("source_id") == "collector-tw-twse-index-breadth"
                    and ordered[-1]["metadata"]["normalized_row"] == meta["normalized_row"]):
                if "skipped_index_rows" in meta["collector"]:
                    ordered[-1] = version
                continue
            ordered.append(version)
        latest = ordered.pop()
        if ordered:
            latest["breadth_versions"] = ordered
        latest["_hash"] = self.content_hash(latest)
        return latest

    # -- files -------------------------------------------------------------------------------
    def _manifest_path(self, partition: str) -> Path:
        return self.manifest_dir / f"date={partition}.json"

    def read_manifest(self, partition: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._manifest_path(partition).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise KeyedDatasetError(f"manifest of {self.declaration.dataset} {partition} is not valid JSON") from exc

    def committed_part_paths(self, manifest: Mapping[str, Any]) -> list[Path]:
        """Return verified on-disk part paths referenced by a committed partition manifest."""
        base_resolved = self.base.resolve()
        paths: list[Path] = []
        for entry in manifest.get("files", ()):
            path = (self.base / entry["path"]).resolve()
            if not path.is_relative_to(base_resolved) or not path.is_file() or path.stat().st_size != int(entry["bytes"]):
                raise KeyedDatasetError(f"{self.declaration.dataset} file {entry['path']} is missing or has a different size")
            paths.append(path)
        return paths

    def read_partition(self, manifest: Mapping[str, Any]) -> dict[tuple[str, ...], dict[str, Any]]:
        """Read all committed records of a partition manifest, keyed by the dataset's key tuple."""
        return self._read_partition(manifest)

    def _read_partition(self, manifest: Mapping[str, Any]) -> dict[tuple[str, ...], dict[str, Any]]:
        import gzip

        same_key_fields = manifest.get("key_fields") == list(self.declaration.key_fields)
        out: dict[tuple[str, ...], dict[str, Any]] = {}
        for entry in manifest.get("files", ()):
            path = self.base / entry["path"]
            if not path.is_file() or path.stat().st_size != int(entry["bytes"]):
                raise KeyedDatasetError(f"{self.declaration.dataset} file {entry['path']} is missing or has a different size")
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        item = json.loads(line)
                        keyed = self.key_of(item)
                        if keyed is None:
                            if not same_key_fields:
                                continue
                            raise KeyedDatasetError(f"{self.declaration.dataset} file {entry['path']} holds a record without a key")
                        item["_hash"] = self.content_hash(item)  # recomputed, not stored (bytes)
                        out[keyed[0]] = item
        return out

    def records(self, partition: str) -> list[dict[str, Any]]:
        manifest = self.read_manifest(partition)
        if manifest is None:
            return []
        return [{k: v for k, v in item.items() if k != "_hash"}
                for item in self._read_partition(manifest).values()]

    def partitions(self) -> list[str]:
        if not self.manifest_dir.is_dir():
            return []
        return sorted(p.name[5:-5] for p in self.manifest_dir.glob("date=*.json"))

    def verify_partition(self, partition: str) -> dict[str, Any]:
        """Re-read one partition against its manifest: written under the declared key version, files exist with the
        recorded size, every record has a key, the row count and the content digest match. Writes nothing. ``keys`` is
        the set of key tuples."""
        try:
            manifest = self.read_manifest(partition)
        except KeyedDatasetError as exc:
            return {"partition": partition, "verified": False, "reason": str(exc), "keys": set()}
        if manifest is None:
            return {"partition": partition, "verified": False, "reason": "no_manifest", "keys": set()}
        if manifest.get("key_fields") != list(self.declaration.key_fields):
            return {"partition": partition, "verified": False, "reason": "key_fields_mismatch", "keys": set()}
        if manifest.get("key_version") != self.declaration.key_version:
            return {"partition": partition, "verified": False, "reason": "key_version_mismatch", "keys": set()}
        try:
            merged = self._read_partition(manifest)
        except (KeyedDatasetError, OSError, ValueError) as exc:
            return {"partition": partition, "verified": False, "reason": str(exc)[:200], "keys": set()}
        digest = _sha(sorted([list(k), v["_hash"]] for k, v in merged.items()))
        ok = digest == manifest.get("content_digest") and len(merged) == manifest.get("row_count")
        return {"partition": partition, "verified": ok, "reason": None if ok else "manifest_mismatch",
                "row_count": len(merged), "content_digest": manifest.get("content_digest"), "keys": set(merged)}

    def _hit(self, step: str) -> None:
        if self._fault is not None:
            self._fault(step)

    # -- write -------------------------------------------------------------------------------
    def write_records(self, records: Iterable[Mapping[str, Any]], *, ingest_run_id: str = "") -> dict[str, Any]:
        """Merge the records into their partitions. ``partitions_preserved`` lists the stored partitions written under
        another key version: they are left as they are and this call's rows for them are NOT in the keyed store."""
        by_part: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}
        coverage_seen: dict[tuple[str, str, str, str], str] = {}
        rejected = 0
        for record in records:
            if self.declaration.dataset == "tw_trading_suspension":
                sources = self._sources(record)
                nrow = sources[0] or {}
                meta = sources[1] if len(sources) > 1 else {}
                venue = str(nrow.get("venue") or meta.get("venue") or "")
                endpoint = str(nrow.get("api_endpoint") or meta.get("api_endpoint") or "")
                parsed = parse_suspension_endpoint(venue, endpoint)
                if parsed is not None:
                    first, last, ep = parsed
                    coverage_seen.setdefault(
                        (venue, first, last, ep),
                        str(record.get("connector_id") or "collector-tw-trading-suspension"),
                    )
            keyed = self.key_of(record)
            if keyed is None:
                rejected += 1
                continue
            key, partition = keyed
            part = by_part.setdefault(partition, {})
            item = {"_hash": self.content_hash(record), **dict(record)}
            if self.declaration.dataset == "tw_market_breadth_daily" and key in part:
                item = self._merge_breadth(part[key], item)
            part[key] = item
        if self.declaration.dataset == "tw_trading_suspension" and coverage_seen:
            for (venue, first, last, endpoint), connector_id in sorted(coverage_seen.items()):
                cov = _suspension_coverage_record(venue, first, last, endpoint, connector_id=connector_id)
                keyed_cov = self.key_of(cov)
                if keyed_cov is not None:
                    cov_key, cov_part = keyed_cov
                    by_part.setdefault(cov_part, {})[cov_key] = {"_hash": self.content_hash(cov), **cov}
        self.counters["rejected_no_key"] += rejected
        written: list[str] = []
        unchanged: list[str] = []
        preserved: list[str] = []
        partition_refs: dict[str, dict[str, Any]] = {}
        for partition in sorted(by_part):
            changed, ref = self._write_partition(partition, by_part[partition])
            (preserved if changed is None else written if changed else unchanged).append(partition)
            if ref is not None:
                partition_refs[partition] = ref
        return {"partitions_written": written, "partitions_unchanged": unchanged, "rejected_no_key": rejected,
                "rows": sum(len(v) for v in by_part.values()), "partition_refs": partition_refs,
                "partitions_preserved": preserved, "partitions_preserved_count": len(preserved)}

    def _write_manifest_atomic(self, partition: str, new_manifest: Mapping[str, Any]) -> None:
        manifest_path = self._manifest_path(partition)
        tmp_manifest = manifest_path.with_name(manifest_path.name + ".tmp")
        with open(tmp_manifest, "wb") as handle:
            handle.write(json.dumps(new_manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        self._hit("before_manifest_rename")
        os.replace(tmp_manifest, manifest_path)  # LAST
        _fsync_dir(self.manifest_dir)

    def _partition_ref(self, manifest: Mapping[str, Any]) -> dict[str, Any] | None:
        files = manifest.get("files") or ()
        if not files:
            return None
        entry = files[0]
        return {
            "partition": str(manifest.get("partition") or ""),
            "uri": (self.base / str(entry["path"])).as_posix(),
            "row_count": int(manifest.get("row_count") or 0),
            "bytes": int(manifest.get("bytes") or 0),
            "generation": int(manifest.get("generation") or 0),
            "content_digest": str(manifest.get("content_digest") or ""),
        }

    def _write_partition(self, partition: str, incoming: Mapping[tuple[str, ...], dict[str, Any]]) -> tuple[bool | None, dict[str, Any] | None]:
        """(True written / False unchanged / None preserved: stored under another key version, ref)."""
        import gzip

        decl = self.declaration
        wants_summary = decl.dataset in SURVIVORSHIP_AUX_KEYED_DATASETS
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.manifest_dir / ".lock", "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                manifest = self.read_manifest(partition)
                if manifest is not None and manifest.get("key_version") != decl.key_version:
                    # Rows lost under the old key cannot be told from here: keep the partition, do not mix two key rules.
                    self.counters["days_preserved"] += 1
                    return None, None
                merged = self._read_partition(manifest) if manifest else {}
                for key, item in incoming.items():
                    old = merged.get(key)
                    if decl.dataset == "tw_market_breadth_daily" and old is not None:
                        item = self._merge_breadth(old, item)
                    if old is None or old["_hash"] != item["_hash"]:
                        merged[key] = item
                digest = _sha(sorted([list(k), v["_hash"]] for k, v in merged.items()))
                if manifest and manifest.get("content_digest") == digest and manifest.get("key_fields") == list(decl.key_fields):
                    summary = _validated_summary(manifest, self.base) if wants_summary else None
                    if not wants_summary or (summary and summary["schema_version"] == KEYED_SURVIVORSHIP_SUMMARY_SCHEMA_VERSION):
                        self.counters["days_unchanged"] += 1
                        return False, self._partition_ref(manifest)
                    # Content unchanged but summary missing/stale: refresh manifest atomically under lock.
                    refreshed = dict(manifest)
                    refreshed["files"] = [{**entry, "sha256": file_sha256(self.base / entry["path"])}
                                          for entry in manifest["files"]]
                    refreshed["survivorship_summary"] = build_keyed_survivorship_summary(
                        decl.dataset, partition, refreshed, merged.values(), base_dir=self.base,
                    )
                    self._write_manifest_atomic(partition, refreshed)
                    self.counters["days_written"] += 1
                    return True, self._partition_ref(refreshed)
                generation = int(manifest.get("generation", 0)) + 1 if manifest else 1
                part_dir = self.base / f"date={partition}"
                part_dir.mkdir(parents=True, exist_ok=True)
                final = part_dir / f"part-g{generation}.jsonl.gz"
                tmp = final.with_name(final.name + ".tmp")
                with open(tmp, "wb") as raw:
                    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                        for key in sorted(merged):
                            gz.write((_canonical({k: v for k, v in merged[key].items() if k != "_hash"}) + "\n").encode("utf-8"))
                    raw.flush()
                    os.fsync(raw.fileno())
                self._hit("after_fsync")
                os.replace(tmp, final)
                _fsync_dir(part_dir)
                size = final.stat().st_size
                if decl.day_budget_bytes is not None and size > decl.day_budget_bytes:
                    final.unlink(missing_ok=True)
                    raise DailyBudgetError(decl.dataset, partition, size, decl.day_budget_bytes)
                new_manifest: dict[str, Any] = {
                    "schema_version": KEYED_SCHEMA_VERSION, "dataset": decl.dataset, "key_fields": list(decl.key_fields),
                    "partition": partition, "generation": generation, "row_count": len(merged), "bytes": size,
                    "files": [{"path": final.relative_to(self.base).as_posix(), "rows": len(merged), "bytes": size,
                               "sha256": file_sha256(final)}],
                    "content_digest": digest,
                }
                if decl.key_version is not None:
                    new_manifest["key_version"] = decl.key_version
                if wants_summary:
                    new_manifest["survivorship_summary"] = build_keyed_survivorship_summary(
                        decl.dataset, partition, new_manifest, merged.values(), base_dir=self.base,
                    )
                self._write_manifest_atomic(partition, new_manifest)
                for stale in part_dir.iterdir():
                    if stale != final:
                        stale.unlink(missing_ok=True)
                self.counters["rows_written"] += len(merged)
                self.counters["days_written"] += 1
                return True, self._partition_ref(new_manifest)
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def delete_partition(self, partition: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Delete one whole partition: manifest first (readers stop seeing it in one step), then its files."""
        with self._lock, open(self._manifest_lock_path(), "a+") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                manifest = self.read_manifest(partition)
                if manifest is None:
                    return {"partition": partition, "rows": 0, "bytes_freed": 0, "deleted": False}
                out = {"partition": partition, "rows": int(manifest.get("row_count", 0)),
                       "bytes_freed": int(manifest.get("bytes", 0)), "deleted": not dry_run}
                if dry_run:
                    return out
                self._manifest_path(partition).unlink(missing_ok=True)
                _fsync_dir(self.manifest_dir)
                self._hit("after_manifest_unlink")
                part_dir = self.base / f"date={partition}"
                if part_dir.is_dir():
                    for f in part_dir.iterdir():
                        f.unlink(missing_ok=True)
                    try:
                        part_dir.rmdir()
                    except OSError:
                        pass
                return out
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def _manifest_lock_path(self) -> Path:
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        return self.manifest_dir / ".lock"

    def budget_report(self) -> dict[str, Any]:
        sizes = []
        for part in self.partitions():
            sizes.append(int((self.read_manifest(part) or {}).get("bytes", 0)))
        limit = self.declaration.day_budget_bytes
        return {"dataset": self.declaration.dataset, "partitions": len(sizes), "total_bytes": sum(sizes),
                "max_day_bytes": max(sizes, default=0), "day_budget_bytes": limit,
                "retention_days": self.declaration.retention_days,
                "alarms": [] if limit is None or max(sizes, default=0) <= limit else [f"{self.declaration.dataset}_day_over_budget"]}


class DailyBudgetError(KeyedDatasetError):
    def __init__(self, dataset: str, partition: str, size: int, limit: int) -> None:
        super().__init__(f"{dataset} partition {partition} is {size} bytes, over the section 6A budget of {limit} bytes; nothing was published")
        self.dataset, self.partition, self.size, self.limit = dataset, partition, size, limit

    def rejection(self) -> dict[str, Any]:
        return {"dataset": self.dataset, "partition": self.partition, "bytes": self.size, "day_budget_bytes": self.limit}


def _repair_keyed_broker_top_if_needed(root: str | Path) -> dict[str, Any] | None:
    """SOURCE-BROKER-TOP-KEYED-SIDE-20261127: idempotent repair of keyed tw_broker_top partitions that were
    written with the old 3-field key (symbol, trade_date, rank) without side."""
    from scripts.rebuild_keyed_broker_top import repair_keyed_broker_top_if_needed

    return repair_keyed_broker_top_if_needed(root)


def keyed_dataset_store(root: str | Path, dataset: str) -> KeyedDatasetStore | None:
    decl = KEYED_DATASETS.get(dataset)
    if decl is None:
        return None
    if dataset == "tw_broker_top":
        try:
            _repair_keyed_broker_top_if_needed(root)
        except Exception:  # noqa: BLE001 - caller's write path handles store errors directly
            pass
    return KeyedDatasetStore(root, decl)
