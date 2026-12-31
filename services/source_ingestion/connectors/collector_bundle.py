"""Collector bundle adapter (SD-STRATEGY-DISCOVERY §7, task SOURCE-COLLECTOR-BUNDLE-CONNECTOR).

The single door between the separate collector host and Pantheon. The host
publishes bundles (``manifest.json`` + ``items.jsonl`` + ``raw/<sha256>.<ext>``)
behind a bearer token; this adapter is the only code that reads them.

Layout on the host::

    bundles/index.json
    bundles/<source_id>/<yyyy-mm-dd>/<run_id>/manifest.json
    bundles/<source_id>/<yyyy-mm-dd>/<run_id>/items.jsonl
    bundles/<source_id>/<yyyy-mm-dd>/<run_id>/raw/<sha256>.<ext>
    status.json

``index.json``: ``{"bundles": [{"source_id", "date", "run_id", "finished_at"}]}``.
``bundle_sha256`` = sha256 over the sorted item ``content_sha256`` values joined by ``\\n``.

Fail-closed rules:
* any hash / source id / schema mismatch rejects the whole pull; nothing is
  returned and nothing is written (raw copy happens only after every bundle
  verified and every record passed the external source contract);
* verified daily-price bundles with typed session-time failures are quarantined
  during the ordered sweep; no rows from that bundle are admitted;
* every record is research-only, ``redistribution_allowed = false``.
"""

from __future__ import annotations

import fcntl
import fnmatch
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import zlib
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import Any, Callable, Collection, Iterable, Mapping, Sequence

from services.external_egress import GuardedKeepAliveClient, open_external_url

from ..active_universe import INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION
from ..daily_bars_store import COLLECTOR_CAPTURE_TIME_FIELD, PRICE_HISTORY_SOURCE_IDS, valid_price_publication_time
from ..external_sources import validate_external_source_record
from .base import (
    AuthPolicy,
    AuthType,
    ConnectorMode,
    LicensePolicy,
    RateLimitPolicy,
    SourceConnector,
    SourceEvidenceError,
    SourceMetadata,
    SourceRecord,
    SourceType,
)
from .bounded_reader import PayloadTooLarge, read_bounded_response

COLLECTOR_BUNDLE_ADAPTER_TOKEN = "CollectorBundleAdapter.records_from_bundle"
COLLECTOR_BUNDLE_TOKEN_ENV = "PANTHEON_COLLECTOR_BUNDLE_TOKEN"
COLLECTOR_HOST_ENV = "PANTHEON_COLLECTOR_HOST"
# Placeholder until the operator provisions the host (H1); never resolves, so the
# egress canary fails closed while the real host is not configured.
COLLECTOR_HOST_PLACEHOLDER = "collector.pantheon-collector.invalid"
SUPPORTED_BUNDLE_SCHEMA_VERSIONS = frozenset({"collector_bundle.v1"})
BUNDLE_STATUSES = frozenset({"complete", "partial", "paused"})
CURSOR_LAG_DEGRADED_DAYS = 7
MAX_JSON_BYTES = 8 * 1024 * 1024  # index.json, status.json: one small object per bundle / source
# A bundle carries one whole market day, so manifest.json and items.jsonl scale with the number of
# listed securities of a venue, not with a fixed 8 MiB. The bound is derived, not a large guess:
#   rows:   a venue day is up to about 14000 rows today (hosted TPEx 2026-11-17: 13870 rows, warrants
#           included); the bound allows twice that, WHOLE_MARKET_DAY_MAX_ROWS = 28000.
#   items:  measured 16175460 bytes / 13870 rows = 1166 bytes per row (hosted); ceiling 2048 per row.
#   manifest: about 330 bytes per item entry (generated hosted shape; hosted size not measured);
#           ceiling 512 per entry.
# A file above its bound still fails closed with a message naming the file, its size and the bound.
WHOLE_MARKET_DAY_MAX_ROWS = 28000
ITEMS_JSONL_ROW_BYTES_CEILING = 2048
MANIFEST_ITEM_BYTES_CEILING = 512
MAX_ITEMS_JSONL_BYTES = WHOLE_MARKET_DAY_MAX_ROWS * ITEMS_JSONL_ROW_BYTES_CEILING  # 57,344,000
MAX_MANIFEST_BYTES = WHOLE_MARKET_DAY_MAX_ROWS * MANIFEST_ITEM_BYTES_CEILING  # 14,336,000
MAX_RAW_BYTES = 32 * 1024 * 1024
COLLECTOR_SOURCE_TYPES = frozenset({"social", "news", "paper", "macro", "filing", "market"})
COLLECTOR_BUNDLE_ROOT_ENV = "PANTHEON_COLLECTOR_BUNDLE_ROOT"


logger = logging.getLogger(__name__)


class MarketTimeEvidenceError(SourceEvidenceError):
    """A verified price bundle cannot represent a completed Taiwan session."""

    def __init__(self, reason: str, item_id: str, detail: str) -> None:
        self.reason = reason
        self.item_id = item_id
        super().__init__(f"{reason}: collector item {item_id} {detail}")

class NonMarketItemRejected(SourceEvidenceError):
    """One non-market item fails the record/PIT contract; the rest of its bundle is still valid."""

    def __init__(self, item_id: str, detail: str) -> None:
        self.item_id = item_id
        self.reason = "non_market_item_rejected"
        super().__init__(f"collector item {item_id} rejected: {detail}")


# Per-pull bound on non-market item rejections. Nothing is truncated: a pull stops before
# a bundle whose rejections would exceed it and that bundle continues on the next pull
# (one bundle's own rejections are always recorded whole, so progress never stalls).
NON_MARKET_REJECTED_ITEMS_PER_PULL = 50

# Configured ingestion owns persistence; tuple adapter callers retain their
# existing eager acknowledgement contract. ContextVar isolates concurrent pulls.
_DEFER_ACK = ContextVar("collector_defer_ack", default=False)
# Whole-operation monotonic deadline for one pull(): priority, ordered sweep, metadata and
# every transport read share it, so one request can never run past the controller boundary.
COLLECTOR_REQUEST_READ_BUDGET_SECONDS = 15.0
# Market raw reads overlap. Metadata and bundle/cursor traversal remain
# ordered; newest closes use four readers, historical sweeps at most sixteen, with no queue
# beyond that batch and no reader surviving the pull.
LATEST_CLOSE_RAW_READ_CONCURRENCY = 4
# Configured delivery also pays per-item evidence and snapshot persistence after reads.
# Bound that work even when the Collector transport is fast; the remainder continues.
LATEST_CLOSE_PERSISTED_ROWS_PER_PULL = 256
HISTORY_RAW_READ_CONCURRENCY = 16
# Upper bound on kept-alive connections (= in-flight raw reads) to the collector host within
# one raw verification window; connections close when the window ends. Equal to the existing
# history width on purpose: a narrower cap would cut hosted TPEx history from 16 to 8 rows per
# pull (the 15 s budget is already spent before the raw window; one group of 16 is read).
# Keep-alive alone removes the per-read handshake; width is unchanged.
COLLECTOR_RAW_READ_CONNECTIONS_PER_PULL = HISTORY_RAW_READ_CONCURRENCY
_OP_DEADLINE: ContextVar[float | None] = ContextVar("collector_op_deadline", default=None)
_KEEPALIVE_CLIENT: ContextVar[GuardedKeepAliveClient | None] = ContextVar("collector_keepalive", default=None)
# Process-local, shared across the short-lived adapters built by configured pulls.
# No serialized trust marker survives a restart. Bounds apply to both population
# and encoded metadata size; raw bodies are never cached here.
VERIFIED_METADATA_CACHE_ENTRIES = 16
# Counted in collector file bytes (manifest.json + items.jsonl as read). One bundle at the
# whole-market-day bound must be cacheable, otherwise every continuation tick re-reads the day.
# Measured resident cost of a parsed day is about 2.6x its file bytes.
VERIFIED_METADATA_CACHE_BYTES = MAX_ITEMS_JSONL_BYTES + MAX_MANIFEST_BYTES
_METADATA_CACHE_LOCK = RLock()
# In-memory only (nothing persisted, nothing survives a restart): bounded by count.
# Trade date and verified item hashes proven for one exact index entry: lets the priority path
# skip re-verifying earlier sessions and equivalent/already-delivered candidates even when the
# full parsed workset exceeds VERIFIED_METADATA_CACHE_BYTES.
PRIORITY_TRADE_DATE_MEMO_ENTRIES = 512
_PRIORITY_TRADE_DATE_MEMO: OrderedDict[tuple, Any] = OrderedDict()
# Per connector scope: the latest session was fully delivered for exactly this candidate index
# fingerprint and persisted state; an identical index lets the next pull skip every verification.
PRIORITY_DELIVERED_MEMO_ENTRIES = 64
# Per scope: (date, run_id) of the bundle the ordered history sweep is reading; the priority
# path's superseded-session eviction must not drop it. One entry per scope, bounded by scopes.
_HISTORY_READING: dict[tuple, set[tuple[str, str]]] = {}
_PRIORITY_DELIVERED_MEMO: OrderedDict[tuple, tuple[str, str, str, tuple[str, ...], str]] = OrderedDict()


class _MetadataCacheDict(OrderedDict):
    def clear(self) -> None:
        super().clear()
        _PRIORITY_TRADE_DATE_MEMO.clear()
        _PRIORITY_DELIVERED_MEMO.clear()
        _HISTORY_READING.clear()


_METADATA_CACHE: OrderedDict[tuple, tuple[Any, VerifiedBundle, int]] = _MetadataCacheDict()


class _DeadlineBody:
    """Response wrapper: a body stream never outlives the operation deadline.

    Raises TimeoutError between chunks once the deadline passes; partial bytes are never
    returned as data.
    """

    def __init__(self, response: Any, deadline: float) -> None:
        self._response = response
        self._deadline = deadline
        self.headers = getattr(response, "headers", None)

    def read(self, size: int = -1) -> bytes:
        if time.monotonic() >= self._deadline:
            raise TimeoutError("collector response body read exceeded the operation deadline")
        # read1 performs at most one underlying receive, so the deadline is re-checked
        # after every socket receive instead of once per (possibly many-recv) buffered
        # read; the caller loops until EOF and Content-Length truncation is still checked.
        read1 = getattr(self._response, "read1", None)
        if read1 is None:
            return self._response.read(size)
        chunk = read1(size)
        if chunk and time.monotonic() >= self._deadline:
            raise TimeoutError("collector response body read exceeded the operation deadline")
        return chunk


@contextmanager
def operation_deadline(seconds: float | None):
    if seconds is None or _OP_DEADLINE.get() is not None:
        yield
        return
    token = _OP_DEADLINE.set(time.monotonic() + max(seconds, 0.0))
    try:
        yield
    finally:
        _OP_DEADLINE.reset(token)


@contextmanager
def deferred_collector_acknowledgement():
    token = _DEFER_ACK.set(True)
    try:
        yield
    finally:
        _DEFER_ACK.reset(token)


@dataclass(frozen=True)
class CollectorDelivery:
    """In-process verified delivery, never accepted from serialized batch metadata."""

    expected: tuple[SourceRecord, ...]
    acknowledge: Callable[[], None]
    release: Callable[[], None] | None = None  # gives up what the delivery holds, when it cannot happen
    _payloads: tuple[str, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        # SourceRecord metadata contains mutable nested mappings. Snapshot the
        # verified payload so an in-place change cannot mutate its own proof.
        object.__setattr__(self, "_payloads", tuple(
            json.dumps(r.to_dict(), sort_keys=True, default=str) for r in self.expected))

    def validate(self, records: Sequence[SourceRecord]) -> None:
        if len(records) != len(self._payloads):
            raise SourceEvidenceError("collector delivery record coverage mismatch")
        for actual, snapshot in zip(records, self._payloads):
            payload = json.loads(json.dumps(actual.to_dict(), sort_keys=True, default=str))
            original = json.loads(snapshot)
            metadata = payload.pop("metadata")
            expected_metadata = original.pop("metadata")
            # The maintained provider wrapper adds these defaults after pull;
            # it cannot overwrite any value already verified by the adapter.
            for key in ("tenant_id", "provider_owned_adapter", "ingest_job", "as_of_date", "dataset", "symbol"):
                if key not in expected_metadata:
                    metadata.pop(key, None)
            if payload != original or metadata != expected_metadata:
                raise SourceEvidenceError("collector delivery identity/hash/PIT/schema mismatch")


def collector_host() -> str:
    return (os.environ.get(COLLECTOR_HOST_ENV) or COLLECTOR_HOST_PLACEHOLDER).strip().lower()


# Proof columns a volume-component raw record carries and its items.jsonl row does not.
_COMPONENT_RAW_ONLY_KEYS = frozenset({"fields", "source_rows", "report_total_row"})
# What every raw volume component record states, and its row repeats.
_COMPONENT_CONSISTENCY_KEYS = (
    "dataset", "symbol", "date", "trade_date", "exchange", "market", "category",
    "volume", "unit", "upstream_endpoint", "api_endpoint", "response_sha256",
)


# The published columns and volume column of each component report; the collector keeps the same table.
_COMPONENT_REPORT_COLUMNS = {
    "intraday_odd": (("證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "當日第一次成交價", "當日最後一次成交價",
                      "當日最高價", "當日最低價", "最後揭示買價", "最後揭示買量", "最後揭示賣價", "最後揭示賣量"), "成交股數"),
    "afterhours_odd": (("證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "成交價", "最後揭示買價", "最後揭示買量",
                        "最後揭示賣價", "最後揭示賣量"), "成交股數"),
    "afterhours_fixed": (("證券代號", "證券名稱", "成交數量", "成交筆數", "成交金額", "成交價", "最後揭示買量",
                          "最後揭示賣量"), "成交數量"),
    "block": (("證券代號", "證券名稱", "交易別", "成交價", "成交股數", "成交金額"), "成交股數"),
}


def _component_report_proven(record: Mapping[str, Any]) -> bool:
    """Whether the report columns a raw record keeps yield the volume and unit it states."""
    def amount(raw: Any) -> Decimal | None:
        text = str(raw).strip().replace(",", "")
        return Decimal(text) if re.fullmatch(r"\d+(\.\d+)?", text) else None

    category, symbol, volume = record["category"], record["symbol"], record["volume"]
    spec = _COMPONENT_REPORT_COLUMNS.get(category)
    if spec is None:
        return False
    fields, volume_field = spec
    rows, total_row, column = record["source_rows"], record["report_total_row"], fields.index(volume_field)
    if (record["fields"] != list(fields)
            or not all(isinstance(row, list) and len(row) == len(fields)
                       and str(row[0]).strip().upper() == symbol for row in rows)
            # Only the complete block report may state no row, and then only for no volume.
            or (category != "block" and len(rows) != 1) or (not rows and volume != 0)
            or len(total_row) != len(fields)
            or "".join(str(c).strip() for c in total_row[:2]) not in {"合計", "總計"}):
        return False
    total, volumes = amount(total_row[column]), [amount(row[column]) for row in rows]
    if total is None or total < volume or any(v is None or v != int(v) for v in volumes) or sum(volumes) != volume:
        return False
    unit = "shares"
    if category == "afterhours_fixed":  # stated in trading units; another unit size is never converted
        unit = "lots"
        if volume:
            price, value = (amount(rows[0][fields.index(name)]) for name in ("成交價", "成交金額"))
            if price is None or value is None:
                return False
            unit = "lots" if volume * 1000 * price == value else "unknown"
    return record["unit"] == unit


def compute_bundle_sha256(content_hashes: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(sorted(str(h) for h in content_hashes)).encode("utf-8")).hexdigest()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_RFC2822_RE = re.compile(
    r"^(?:(?P<dow>Mon|Tue|Wed|Thu|Fri|Sat|Sun), )?(?P<d>\d{1,2}) "
    r"(?P<mon>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (?P<y>\d{4}) "
    r"(?P<H>\d{2}):(?P<M>\d{2}):(?P<S>\d{2}) (?:(?P<utc>GMT|UTC?)|(?P<sign>[+-])(?P<oh>\d{2})(?P<om>\d{2}))$"
)
_RFC2822_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_RFC2822_DOWS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _strict_rfc2822_utc(text: str) -> datetime | None:
    """Strictly parse a full RFC 2822 date with GMT/UT/UTC or a 4-digit numeric offset.

    Anything else (no zone, -0000, short/oversized offsets, named zones, trailing text,
    impossible calendar values, weekday mismatch) returns None; never guesses.
    """
    m = _RFC2822_RE.match(text)
    if not m:
        return None
    if m["utc"]:
        offset = timedelta(0)
    else:
        oh, om = int(m["oh"]), int(m["om"])
        if oh > 23 or om > 59 or (m["sign"] == "-" and oh == 0 and om == 0):
            return None
        offset = (1 if m["sign"] == "+" else -1) * timedelta(hours=oh, minutes=om)
    try:
        local = datetime(int(m["y"]), _RFC2822_MONTHS.index(m["mon"]) + 1, int(m["d"]),
                         int(m["H"]), int(m["M"]), int(m["S"]))
    except ValueError:
        return None
    if m["dow"] and _RFC2822_DOWS[local.weekday()] != m["dow"]:
        return None
    try:
        return (local - offset).replace(tzinfo=timezone.utc)
    except OverflowError:
        return None


def _utc(value: Any, field_name: str, *, allow_rfc2822: bool = False) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise SourceEvidenceError(f"collector bundle {field_name} is required")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        parsed = _strict_rfc2822_utc(text) if allow_rfc2822 else None
        if parsed is None:
            raise SourceEvidenceError(f"collector bundle {field_name} must be ISO-8601: {text!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise SourceEvidenceError(f"collector bundle {field_name} is out of UTC range: {text!r}") from exc


def _component_utc(value: Any, field_name: str) -> datetime:
    """Strictly parse a component ISO-8601 timestamp with explicit timezone and Asia/Taipei range."""
    if not isinstance(value, str):
        raise SourceEvidenceError(f"collector bundle {field_name} must be an ISO-8601 string: {value!r}")
    if not value or value != value.strip() or "T" not in value:
        raise SourceEvidenceError(
            f"collector bundle {field_name} must be an ISO-8601 timestamp without surrounding whitespace: {value!r}"
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SourceEvidenceError(f"collector bundle {field_name} must be ISO-8601: {value!r}") from exc
    if parsed.tzinfo is None:
        raise SourceEvidenceError(f"collector bundle {field_name} must include timezone offset: {value!r}")
    try:
        utc_dt = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise SourceEvidenceError(f"collector bundle {field_name} is out of UTC range: {value!r}") from exc
    _taipei_date(utc_dt, field_name)
    return utc_dt


def _canonical_iso_date(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise SourceEvidenceError(f"collector bundle {field_name} must be a canonical ISO date: {value!r}")
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError("non-canonical date")
    except ValueError as exc:
        raise SourceEvidenceError(f"collector bundle {field_name} must be a canonical ISO date: {value!r}") from exc
    return value


def _taipei_date(value: datetime, field_name: str) -> date:
    try:
        return value.astimezone(_TAIPEI_TZ).date()
    except (ValueError, OverflowError) as exc:
        raise SourceEvidenceError(
            f"collector bundle {field_name} is out of Asia/Taipei range: {value.isoformat()!r}"
        ) from exc


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class BundleTransport:
    """Reads one relative path from the collector host."""

    def read(self, relative_path: str, *, max_bytes: int) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError


@dataclass(frozen=True)
class HttpBundleTransport(BundleTransport):
    """Bearer-token HTTPS reader that goes through the guarded egress client."""

    host: str
    token_env: str = COLLECTOR_BUNDLE_TOKEN_ENV
    timeout_seconds: float = 20.0

    def read(self, relative_path: str, *, max_bytes: int) -> bytes:
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise SourceEvidenceError(f"collector bundle token env {self.token_env} is not set")
        url = f"https://{self.host}/{relative_path.lstrip('/')}"
        request = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "*/*", "User-Agent": "pantheon-source-ingest/0.1"},
        )
        timeout = self.timeout_seconds
        op_deadline = _OP_DEADLINE.get()
        if op_deadline is not None:
            # A read never outlives the operation budget (1s floor keeps it a real read);
            # the body stream is held to the same floored deadline, chunk by chunk.
            timeout = min(timeout, max(op_deadline - time.monotonic(), 1.0))
            op_deadline = max(op_deadline, time.monotonic() + 1.0)
        client = _KEEPALIVE_CLIENT.get()
        if client is not None and client.host == self.host.lower().rstrip("."):
            opened = client.open(request, timeout=timeout, deadline=op_deadline)
        else:
            opened = open_external_url(
                request, caller="source_ingest.collector_bundle", timeout=timeout, deadline=op_deadline
            )
        with opened as response:
            if op_deadline is not None:
                response = _DeadlineBody(response, op_deadline)
            return read_bounded_response(response, max_bytes=max_bytes)


@dataclass(frozen=True)
class LocalDirectoryBundleTransport(BundleTransport):
    """Reads collector bundles from a local or mounted collector directory."""

    root_dir: Path | str

    def read(self, relative_path: str, *, max_bytes: int) -> bytes:
        p = PurePosixPath(str(relative_path).lstrip("/"))
        if p.is_absolute() or ".." in p.parts or not p.parts:
            raise SourceEvidenceError(f"collector bundle relative path is invalid: {relative_path!r}")
        target = Path(self.root_dir) / Path(*p.parts)
        if not target.is_file():
            raise SourceEvidenceError(f"collector bundle file not found: {target}")
        data = target.read_bytes()
        if len(data) > max_bytes:
            error = PayloadTooLarge(f"collector bundle file exceeds max_bytes={max_bytes}: {target}")
            error.limit, error.size, error.size_is_exact = max_bytes, len(data), True
            raise error
        return data


@dataclass(frozen=True)
class VerifiedBundle:
    source_id: str
    date: str
    run_id: str
    finished_at: datetime
    manifest: Mapping[str, Any]
    items: tuple[Mapping[str, Any], ...]
    manifest_items: Mapping[str, Mapping[str, Any]]
    raw_bytes: Mapping[str, bytes]  # sha256 -> bytes
    cursor: str
    # Absolute items.jsonl row index up to which raw files were verified this pull;
    # None means the whole requested window was verified (no read-budget cut).
    verified_through: int | None = None
    # manifest.json + items.jsonl bytes read for this bundle (cache accounting).
    source_bytes: int = 0
    # Why a producer-partial/paused bundle can be traversed without rows
    # ("superseded:<run_id>" or "market_closure:<date>"); empty = unresolved.
    resolution: str = ""
    # Non-market item ids rejected individually (published_at after fetched_at): their raw
    # is hash-verified in manifest order like any row but never stored or turned into a record.
    rejected_ids: frozenset[str] = frozenset()

    @property
    def status(self) -> str:
        return str(self.manifest.get("status"))

    @property
    def breadth_backfill_day(self) -> str | None:
        if self.source_id == "collector-tw-twse-index-breadth":
            day = _run_trade_date(self.run_id)
            if day and self.run_id == f"backfill-{day}":
                return day
        return None

    @property
    def unresolved_partial(self) -> bool:
        return self.status == "partial" and not self.resolution


@dataclass(frozen=True)
class CollectorPullResult:
    records: tuple[SourceRecord, ...]
    next_cursor: str | None
    bundle_count: int
    paused_reasons: tuple[str, ...] = ()
    observed: Mapping[str, Any] = field(default_factory=dict)
    feature_rejected: tuple[Mapping[str, str], ...] = ()
    complete: bool = True  # False: the output cap left raw items / derived rows for a later pull
    priority_key: str | None = None  # newest-trading-day bundle delivered ahead of the cursor sweep
    priority_delivered: int = 0  # items of that bundle delivered so far (it may exceed one pull's cap)
    priority_done: bool = False
    priority_held: tuple[str, ...] = ()  # held instrument codes the delivery order was built for
    priority_trade_date: str | None = None
    priority_items: Mapping[str, str] = field(default_factory=dict)  # persisted item id -> verified hash
    no_new_data: bool = False  # verified complete boundary agrees with the consumed cursor and host status
    delivery: CollectorDelivery | None = None


PRIORITY_LATEST_DATASETS = frozenset({"tw_price_daily"})
TW_INDEX_DATASET = "tw_index_daily"
TW_INDEX_OHLC_COLLECTOR_DATASET = "tw_index_ohlc_daily"
TW_MARKET_BREADTH_DATASET = "tw_market_breadth_daily"
# Collector row datasets that are normalized as index / breadth rows, never as per-symbol prices.
REGIME_INDEX_BREADTH_DATASETS = frozenset({TW_INDEX_DATASET, TW_INDEX_OHLC_COLLECTOR_DATASET, TW_MARKET_BREADTH_DATASET})
# TW-SUSPENSION-HOLIDAYS-INTAKE-20261115: official exchange schedule / suspension records.  Their row date
# (a holiday, a suspension day) is not their publication date: the event time is the stated publication
# (never later than the fetch) and availability is the verified fetch, so nothing is back-dated.
TW_TRADING_HOLIDAYS_DATASET = "tw_trading_holidays"
TW_TRADING_SUSPENSION_DATASET = "tw_trading_suspension"
SURVIVORSHIP_EVIDENCE_DATASETS = frozenset({TW_TRADING_HOLIDAYS_DATASET, TW_TRADING_SUSPENSION_DATASET})
CORPORATE_ACTION_DATASET = "tw_corporate_action"
# Official non-regular volume of one (date, symbol, category), read by intraday reconciliation.
VOLUME_COMPONENT_DATASET = "tw_price_daily_volume_components"
# Bundles of those rows are not price sessions: they are skipped by the newest-close paths.
VOLUME_COMPONENT_RUN_PREFIX = "volume-components-"
# The one source whose bundles carry components, so the one that checks and reports their copies.
VOLUME_COMPONENT_SOURCE_ID = "collector-tw-twse-price-history"
_VOLUME_COMPONENT_REPORTS = {  # category: (report, path, unit, selectType)
    "intraday_odd": ("TWTC7U", "/rwd/zh/afterTrading/TWTC7U", "shares", None),
    "afterhours_odd": ("TWT53U", "/rwd/zh/afterTrading/TWT53U", "shares", None),
    "afterhours_fixed": ("BFT41U", "/rwd/zh/afterTrading/BFT41U", "lots", "ALLBUT0999"),
    "block": ("BFIAUU", "/rwd/zh/block/BFIAUU", "shares", "S"),
}
# The list the 1-minute capture runs on (scripts/finmind_kbar_1m_run.py); only its symbols are stored.
VOLUME_COMPONENT_SYMBOLS_ENV = "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"
# Stored copies of the volume components under the market data root. The caps are checked before rows
# are admitted, under one store lock; nothing is deleted to make room.
VOLUME_COMPONENTS_MAX_BYTES = 4 * 1024 * 1024 * 1024
VOLUME_COMPONENTS_MAX_RUN_FILES = 5000
VOLUME_COMPONENTS_MAX_BUNDLES = 1500
VOLUME_COMPONENTS_BUNDLE_RESERVE_BYTES = 16 * 1024 * 1024  # room one more bundle must find
VOLUME_COMPONENTS_ROW_RESERVE_BYTES = 16 * 1024  # raw, normalized and cache copy of one row (measured 8.2 KiB)
# The deferred queue (<= 40 KiB) and a receipt, each written beside the file it replaces.
VOLUME_COMPONENTS_TEMP_RESERVE_BYTES = 128 * 1024
VOLUME_COMPONENTS_REPLAY_DAYS = 730  # consumed bundles older than this are past retention and never re-stored
VOLUME_COMPONENTS_MAX_DEFERRED = 600  # refused bundles waiting for room; the collector stores no more than this
VOLUME_COMPONENTS_RUN_ID_MAX_LEN = 44  # 600 compact cursors <= 40,814 B <= 40 KiB deferred queue cap
VOLUME_COMPONENTS_DEFERRED_MAX_BYTES = 40 * 1024
# Consumed bundles one pull may read again (manifest + items.jsonl each), within its read budget.
VOLUME_COMPONENTS_MAX_REREADS = 8
# Run files one pull reads for the caches their rows name; the rest is read by later pulls.
VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES = 128 * 1024 * 1024
# What a consumed bundle lists, by (scope, index entry): immutable, so it is read once per process.
_COMPONENT_ROWS: OrderedDict[tuple, tuple[tuple[str | None, str, str], ...]] = OrderedDict()
_COMPONENT_ROWS_ENTRIES = 256
# Small verdicts and attempt order for every consumed bundle of the replay horizon (the collector stores
# at most VOLUME_COMPONENTS_MAX_DEFERRED), so that judging them all terminates despite the row LRU.
_COMPONENT_VERDICTS: OrderedDict[tuple, tuple[frozenset[str], str]] = OrderedDict()
_COMPONENT_BLOCKED: OrderedDict[tuple, tuple[int, bool]] = OrderedDict()  # (turn, last read failed)
_COMPONENT_SEALED: OrderedDict[str, tuple] = OrderedDict()  # file stats of caches last hashed as intact
_COMPONENT_KEYS = 1500
_COMPONENT_LOCK = threading.Lock()
# Bundle digest -> (rows proven so far, {(trade_date, category): [report proof, known volume]}).
_COMPONENT_REPORT_PROGRESS: OrderedDict[str, tuple[int, dict]] = OrderedDict()
_COMPONENT_REPORT_PROGRESS_ENTRIES = 16
# Component keys whose rows are only partly proven: read first, so one finishes before the next starts and
# more of them than the progress cache holds cannot keep evicting each other.
_COMPONENT_PROVING: OrderedDict[tuple, None] = OrderedDict()
# (store root, cursor) refused by a store check in this process. Anything else that waits is not judged yet.
_COMPONENT_REFUSED: OrderedDict[tuple[str, str], None] = OrderedDict()
# (run file, ino, size, mtime_ns, ctime_ns) -> ((rel_file_posix, expected_sha), ...).
_COMPONENT_CITATIONS: "OrderedDict[tuple, frozenset[tuple[str, str]]]" = OrderedDict()
# (run file, ino, size, mtime_ns, ctime_ns) -> sha256 of sorted canonical row digests.
_COMPONENT_RUN_DIGESTS: "OrderedDict[tuple, str]" = OrderedDict()
# (manifest path, ino, size, mtime_ns, ctime_ns) -> {raw_filename: content_sha256}.
_COMPONENT_MANIFEST_ITEMS: "OrderedDict[tuple, dict[str, str]]" = OrderedDict()
# (root_str, "<day>/<run>") -> (turn, norm_key, raw_key, parse_bad, frozenset(missing_caches)).
_COMPONENT_DAMAGED_RUNS: "OrderedDict[tuple[str, str], tuple[int, tuple | None, tuple | None, bool, frozenset[str]]]" = OrderedDict()
# (cache_str, source_id, connector_id) -> turn.
_COMPONENT_UNVERIFIED_CACHES: "OrderedDict[tuple[str, str, str], int]" = OrderedDict()
# (cache_str, source_id, connector_id) -> (turn, last_outcome).
_COMPONENT_UNSEALED_SCANS: "OrderedDict[tuple[str, str, str], tuple[int, str]]" = OrderedDict()
_COMPONENT_SCAN_TURN = [0]


def _next_scan_turn() -> int:
    _COMPONENT_SCAN_TURN[0] += 1
    return _COMPONENT_SCAN_TURN[0]
_UNSEALED_RECOVERY_INDEX: ContextVar[tuple[Path, dict[str, tuple[str, Mapping[str, Any]]]] | None] = ContextVar(
    "collector_unsealed_recovery_index", default=None
)
_TWSE_COMPONENT_VENUES = frozenset({"TW", "TWSE"})
_NON_TWSE_COMPONENT_VENUES = frozenset({"TWO", "TPEX"})
VOLUME_COMPONENTS_LOCK = "volume-components.lock"
VOLUME_COMPONENTS_PRUNING_PREFIX = ".pruning-"
VOLUME_COMPONENTS_PARTLY_PRUNED = ".partly-pruned"  # marks a restored cache that lacks files
CORPORATE_ACTION_RAW_CACHE_MAX_BYTES = 128 * 1024 * 1024
CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES = 120
CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS = 90
CORPORATE_ACTION_KEYS = (
    "action_id", "venue", "action_type", "effective_date", "halt_start", "halt_end_inclusive", "resume_date",
    "previous_close", "reference_price", "ratio_as_published", "price_factor", "quantity_factor",
    "old_par_value", "new_par_value", "official_notice_id", "official_notice_no", "official_notice_date",
    "cash_dividend", "capital_return", "adjustment_eligible", "api_endpoint", "response_sha256", "provenance",
    "coverage_start", "coverage_end", "report",
)
# Raw source values of the two datasets, kept as the official pages state them; nothing is derived.
SURVIVORSHIP_EVIDENCE_KEYS = (
    "venue", "api_endpoint", "official_publication_ref", "holiday_name", "description", "is_closed",
    "market_status", "year", "suspended_date", "suspended_date_raw", "suspended_time_raw", "resumed_date",
    "resumed_date_raw", "resumed_time_raw", "security_category", "serial_no",
)
BREADTH_GROUPS = ("whole_market", "stocks")
BREADTH_COUNT_KEYS = ("advancers", "limit_up", "decliners", "limit_down", "unchanged", "untraded", "no_comparison")
PRIORITY_LATEST_MAX_CADENCE_SECONDS = 3600
_BUNDLE_TRADE_DATE_RE = re.compile(r"^(?:backfill|close)-(\d{4}-\d{2}-\d{2})")


_PRICE_HISTORY_PEERS = {"collector-tw-twse-price-history": "collector-tw-tpex-price-history",
                        "collector-tw-tpex-price-history": "collector-tw-twse-price-history"}
MARKET_CLOSURES_FILE = "market_closures.jsonl"


def _run_trade_date(run_id: str) -> str | None:
    match = _BUNDLE_TRADE_DATE_RE.match(run_id)
    return match.group(1) if match else None


_LEGACY_NONMARKET_RECOVERY_SOURCES = frozenset({
    "collector-gdelt", "collector-paper-arxiv", "collector-paper-openalex", "collector-papers"})


def _is_nonmarket_producer_failure(manifest: Mapping[str, Any], *, any_reason: bool = False) -> bool:
    """True when the producer recorded a failed or empty poll (not a timer/operator hold).

    ``any_reason`` keeps the legacy rule (any reason/paused_reason) for the four
    originally listed sources; other sources need a recognised failure shape.
    """
    reason = str(manifest.get("reason") or "").strip()
    paused = str(manifest.get("paused_reason") or "").strip()
    if any_reason:
        return bool(reason or paused)
    if _is_market_fetch_or_parse_failure(reason) or reason == "no_matching_records":
        return True
    return bool(paused) and (
        paused.startswith(("http_", "auto_paused_after_", "missing_export_", "fetch_failed", "parse_failed"))
        or "_http_" in paused)


def _is_market_fetch_or_parse_failure(reason: Any) -> bool:
    """True when a partial market manifest records a fetch or parse failure."""
    text = str(reason or "").strip()
    return (
        text in {"fetch_failed", "parse_failed", "parse_zero"}
        or text.startswith(("fetch_failed:", "parse_failed:"))
    )


def read_market_closures(state_dir: str | Path) -> list[dict[str, Any]]:
    """Recorded unscheduled market closures (``<raw_root>/state/market_closures.jsonl``)."""
    path = Path(state_dir) / MARKET_CLOSURES_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _held_codes(symbols: Sequence[str]) -> tuple[str, ...]:
    """Bare instrument codes (``2330.TWSE`` -> ``2330``) of the active paper symbols, sorted."""
    return tuple(sorted({str(s).strip().split(".", 1)[0].upper() for s in symbols if str(s).strip()}))


def _parse_intraday_symbol_list() -> tuple[tuple[str, ...], str]:
    """Validate the 1-minute capture symbol list and classify its status.

    Returns ``(codes, status)`` where status is ``"unavailable"`` (unset/empty), ``"invalid"``
    (malformed code, empty suffix or unknown/multi-dot venue), ``"no_twse"`` (valid list with
    only ``.TWO``/``.TPEX`` symbols), or ``"ok"`` (at least one TWSE code, capped at 200 tokens).
    """
    raw_tokens = list(dict.fromkeys(
        s.strip() for s in os.environ.get(VOLUME_COMPONENT_SYMBOLS_ENV, "").split(",") if s.strip()
    ))
    if not raw_tokens:
        return (), "unavailable"
    for raw in raw_tokens:
        code, sep, venue = raw.upper().partition(".")
        if _COMPONENT_SYMBOL_RE.fullmatch(code) is None:
            return (), "invalid"
        if sep and (not venue or (venue not in _TWSE_COMPONENT_VENUES and venue not in _NON_TWSE_COMPONENT_VENUES)):
            return (), "invalid"
    codes: list[str] = []
    for raw in raw_tokens[:INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION]:
        code, sep, venue = raw.upper().partition(".")
        if not sep or venue in _TWSE_COMPONENT_VENUES:
            codes.append(code)
    if not codes:
        return (), "no_twse"
    return tuple(sorted(set(codes))), "ok"


def _intraday_symbol_codes() -> tuple[str, ...]:
    """Validated bare TWSE codes of the 1-minute capture list, capped like the capture itself."""
    return _parse_intraday_symbol_list()[0]


_COMPONENT_DATE_DIR_RE = re.compile(r"^date=\d{4}-\d{2}-\d{2}$")


def _component_metrics(row: Mapping[str, Any]) -> dict[str, Any]:
    """A component row's metrics: an object or nothing, so what is measured is what gets written."""
    metrics = row.get("metrics")
    if not metrics:
        return {}
    if not isinstance(metrics, Mapping):
        raise SourceEvidenceError(f"collector item {row.get('id')} metrics must be an object")
    return dict(metrics)


def resolve_component_raw_uri(root: Path, raw_uri: Any) -> tuple[Path, PurePosixPath] | None:
    """Resolve a relative ``raw_uri`` strictly inside a component cache dir under ``root``."""
    if not isinstance(raw_uri, str) or not raw_uri.strip() or "\x00" in raw_uri:
        return None
    posix = PurePosixPath(raw_uri)
    if posix.is_absolute():
        return None
    try:
        root_resolved = root.resolve()
        target = (root_resolved / posix).resolve()
        rel = PurePosixPath(target.relative_to(root_resolved).as_posix())
    except (OSError, ValueError):
        return None
    parts = rel.parts
    if (
        len(parts) != 6
        or parts[0] != "raw"
        or not parts[1]
        or parts[1] in {".", ".."}
        or parts[2] != "tw_price_daily"
        or _COMPONENT_DATE_DIR_RE.fullmatch(parts[3]) is None
        or not parts[4].startswith(f"bundle-{VOLUME_COMPONENT_RUN_PREFIX}")
        or not parts[5]
        or parts[5].startswith(".")
        or parts[5] in {"manifest.json", "persisted_boundary.json"}
    ):
        return None
    try:
        date.fromisoformat(parts[3][5:])
    except ValueError:
        return None
    return target, rel


def _listed(root: Path, pattern: str, *, strict: bool) -> list[Path]:
    """``root.glob(pattern)`` that never takes a directory it cannot list for an empty one.

    ``strict``: raise OSError on an unreadable directory or a broken link; otherwise skip it.
    """
    found = [root]
    for part in pattern.split("/"):
        matched: list[Path] = []
        for parent in found:
            try:
                if not stat.S_ISDIR(os.stat(parent).st_mode):
                    if parent.is_symlink():
                        raise OSError(f"{parent} is a link to something else than a directory")
                    continue  # a stray file holds no directories
                if any(c in part for c in "*?["):
                    with os.scandir(parent) as it:
                        matched += [parent / e.name for e in it if fnmatch.fnmatchcase(e.name, part)]
                    continue
                child = parent / part
                try:
                    os.lstat(child)
                except FileNotFoundError:
                    continue
                matched.append(child)
            except OSError as exc:
                if not strict:
                    continue
                if isinstance(exc, FileNotFoundError):
                    if not parent.is_symlink():
                        if parent == root:
                            continue  # no store yet
                        raise  # it vanished while being listed
                    raise OSError(f"{parent} is a broken link") from exc
                raise
        found = matched
    if strict:
        for path in found:  # a matched directory has to be listable too
            try:
                if stat.S_ISDIR(os.stat(path).st_mode):
                    with os.scandir(path):
                        pass
            except FileNotFoundError as exc:
                if path.is_symlink():
                    raise OSError(f"{path} is a broken link") from exc
                raise
    return found


def volume_component_partitions(root: Path, *, strict: bool = True) -> list[Path]:
    """Raw and normalized ``date=`` directories of the stored components."""
    return sorted([*_listed(root, f"raw/*/{VOLUME_COMPONENT_DATASET}/date=*", strict=strict),
                   *_listed(root, f"normalized/{VOLUME_COMPONENT_DATASET}/date=*", strict=strict)])


def volume_component_bundles(root: Path, *, strict: bool = True) -> list[Path]:
    """Cached component bundles ordered by directory name (not verified cursor order)."""
    return sorted(_listed(root, f"raw/*/tw_price_daily/date=*/bundle-{VOLUME_COMPONENT_RUN_PREFIX}*", strict=strict),
                  key=lambda p: (p.parent.name, p.name))


def volume_component_leftovers(root: Path, *, strict: bool = True) -> list[Path]:
    """Directories a stopped retention run renamed and did not finish removing."""
    prefix = VOLUME_COMPONENTS_PRUNING_PREFIX
    return [*_listed(root, f"raw/*/{VOLUME_COMPONENT_DATASET}/{prefix}*", strict=strict),
            *_listed(root, f"normalized/{VOLUME_COMPONENT_DATASET}/{prefix}*", strict=strict),
            *_listed(root, f"raw/*/tw_price_daily/date=*/{prefix}bundle-{VOLUME_COMPONENT_RUN_PREFIX}*", strict=strict)]


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def tree_size(path: Path) -> int:
    """Bytes under ``path``; OSError when a part of it cannot be listed."""
    return sum(os.lstat(os.path.join(d, n)).st_size
               for d, _, names in os.walk(path, onerror=_raise_walk_error) for n in names)


def lock_volume_components(root: Path) -> Any:
    """The open, exclusively locked store lock (close it to release), or None while another holder has it."""
    root.mkdir(parents=True, exist_ok=True)
    handle = (root / VOLUME_COMPONENTS_LOCK).open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


class _ComponentsStoreBusy(Exception):
    """Another writer holds the components store; this pull goes on without the components bundles."""


class _ComponentsHold:
    """What one pull admitted; keeps the store lock until the rows are persisted and acknowledged."""

    def __init__(self) -> None:
        self.lock: Any = None
        self.claimed: set[str] = set()  # item hashes admitted from the one bundle this pull stores rows of
        self.admitted: set[str] = set()  # cursor keys of bundles delivering rows
        self.refused: set[str] = set()  # cursor keys refused for capacity
        self.unproven: set[str] = set()  # of those, held because their rows are not all judged together yet
        self.released = False  # the lock was given up with nothing to deliver; an acknowledgement takes it again
        self.unmatched: set[str] = set()  # deferred bundles with no listed row right now: still waiting
        self.damaged: set[str] = set()  # bundles whose cached copy no longer matches: left as found
        self.damaged_runs: set[str] = set()  # mismatched runs preserved because committed, protected or unverifiable
        self.damaged_run_caches: set[str] = set()  # caches backing a preserved damaged run: never sealed while damaged
        self.symbol_list_blocked: set[str] = set()  # component bundles awaiting a valid/available symbol list
        self.reserved_bytes = 0  # bytes reserved by bundles admitted earlier in this pull, not yet written
        self.rereads = 0  # consumed bundles this pull tried to read again, failures included
        self.raw_reads = 0  # raw files fetched by this pull to complete caches
        self.sealed_memo: dict[Path, bool] = {}
        self.manifest_memo: dict[Path, dict[str, str] | None] = {}
        self.raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] = {}

    def invalidate_cache(self, cache_dir: Path | None = None) -> None:
        if cache_dir is None:
            self.sealed_memo.clear()
            self.manifest_memo.clear()
            self.raw_file_memo.clear()
            return
        self.sealed_memo.pop(cache_dir, None)
        self.manifest_memo.pop(cache_dir, None)
        for path in [p for p in self.raw_file_memo if p.parent == cache_dir]:
            self.raw_file_memo.pop(path, None)

    def close(self) -> None:
        if self.lock is not None:
            self.lock.close()
            self.lock = None


def sealed_component_cache(bundle: Path, *, source_id: str | None = VOLUME_COMPONENT_SOURCE_ID,
                           connector_id: str | None = VOLUME_COMPONENT_SOURCE_ID,
                           read_counter: list[int] | None = None) -> bool:
    """A cached components bundle whose receipt binds it and that holds exactly its listed files.

    The receipt must name the manifest, source, connector and whole cursor of this very copy; the
    consumer also passes the source and connector it expects. The connector is compared exactly with
    the one the hashed manifest names, so retention and restore judge it as the consumer does (the
    directory name alone folds case and punctuation).
    """
    try:
        receipt_bytes = (bundle / "persisted_boundary.json").read_bytes()
        if read_counter is not None:
            read_counter[0] += len(receipt_bytes)
        receipt = json.loads(receipt_bytes)
        data = (bundle / "manifest.json").read_bytes()
        if read_counter is not None:
            read_counter[0] += len(data)
        manifest = json.loads(data)
        items = manifest["items"]
        run_id = bundle.name.partition("bundle-")[2]
        _parse_component_cursor(receipt["cursor"])
        if (not isinstance(items, list)
                or manifest["run_id"] != run_id
                or receipt["cache_manifest_sha256"] != _sha256(data)
                or receipt["manifest_sha256"] != manifest["producer_manifest_sha256"]
                or receipt["source_id"] != manifest["source_id"]
                or receipt["cursor"] != _cursor_key(_utc(manifest["finished_at"], "finished_at"), run_id)
                or receipt["connector_id"] != manifest["cache_connector_id"]
                or _slug(receipt["connector_id"]) != bundle.parents[2].name
                or source_id not in (None, receipt["source_id"])
                or connector_id not in (None, receipt["connector_id"])):
            return False
        files = {Path(item["raw_path"]).name: str(item["content_sha256"]).lower() for item in items}
        if {p.name for p in bundle.iterdir()} != {*files, "manifest.json", "persisted_boundary.json"}:
            return False
        for name, sha in files.items():
            raw_bytes = (bundle / name).read_bytes()
            if read_counter is not None:
                read_counter[0] += len(raw_bytes)
            if _sha256(raw_bytes) != sha:
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, SourceEvidenceError):
        return False


def sealed_component_cache_cursor_key(
    bundle: Path,
    *,
    source_id: str | None = VOLUME_COMPONENT_SOURCE_ID,
    connector_id: str | None = VOLUME_COMPONENT_SOURCE_ID,
) -> tuple[datetime, str] | None:
    """Verified ``(finished_at_utc, run_id)`` cursor key for a sealed cache, or None if unverified."""
    if not sealed_component_cache(bundle, source_id=source_id, connector_id=connector_id):
        return None
    try:
        receipt = json.loads((bundle / "persisted_boundary.json").read_bytes())
        cursor = receipt["cursor"]
        parsed = _parse_component_cursor(cursor)
        _, _, run_id = cursor.partition("#")
        return parsed, run_id
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SourceEvidenceError):
        return None


def newest_sealed_component_cache(root: Path, bundles: Sequence[Path] | None = None) -> Path | None:
    """Return the sealed component cache with the greatest verified full cursor, or None."""
    candidates: list[tuple[tuple[datetime, str], Path]] = []
    for bundle in (bundles if bundles is not None else volume_component_bundles(root)):
        cursor_key = sealed_component_cache_cursor_key(bundle)
        if cursor_key is not None:
            candidates.append((cursor_key, bundle))
    if not candidates:
        return None
    return max(candidates, key=lambda pair: pair[0])[1]


def _manifest_sha(manifest: Mapping[str, Any]) -> str:
    return _sha256(json.dumps(dict(manifest), sort_keys=True).encode())


def _check_sealed_bounded(
    cache: Path,
    source_id: str,
    connector_id: str,
    *,
    sealed_memo: dict[Path, bool] | None = None,
    read_counter: list[int] | None = None,
    budget: int | None = None,
    signature: tuple | None = None,
) -> bool | None:
    """Check whether ``cache`` is sealed; return None when cold and scan budget is exhausted."""
    if sealed_memo is not None and cache in sealed_memo:
        return sealed_memo[cache]
    if signature is None:
        try:
            with os.scandir(cache) as it:
                signature = tuple(sorted(
                    (entry.name, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                    for entry in it for st in (entry.stat(follow_symlinks=False),)))
        except OSError:
            if sealed_memo is not None:
                sealed_memo[cache] = False
            return False
    key = (str(cache), source_id, connector_id)
    with _COMPONENT_LOCK:
        if _COMPONENT_SEALED.get(key) == signature:
            _COMPONENT_SEALED.move_to_end(key)
            _COMPONENT_UNVERIFIED_CACHES.pop(key, None)
            if sealed_memo is not None:
                sealed_memo[cache] = True
            return True
    if budget is not None and read_counter is not None and read_counter[0] >= budget:
        return None
    ok = sealed_component_cache(
        cache, source_id=source_id, connector_id=connector_id, read_counter=read_counter)
    with _COMPONENT_LOCK:
        if ok:
            _COMPONENT_SEALED[key] = signature
            _COMPONENT_SEALED.move_to_end(key)
            while len(_COMPONENT_SEALED) > _COMPONENT_KEYS:
                _COMPONENT_SEALED.popitem(last=False)
            _COMPONENT_UNVERIFIED_CACHES.pop(key, None)
        else:
            _COMPONENT_SEALED.pop(key, None)
            _COMPONENT_UNVERIFIED_CACHES[key] = _next_scan_turn()
            _COMPONENT_UNVERIFIED_CACHES.move_to_end(key)
            while len(_COMPONENT_UNVERIFIED_CACHES) > VOLUME_COMPONENTS_MAX_BUNDLES:
                _COMPONENT_UNVERIFIED_CACHES.popitem(last=False)
    if sealed_memo is not None:
        sealed_memo[cache] = ok
    return ok


def _invalidate_component_cache_globals(cache_dir: Path) -> None:
    prefix = str(cache_dir)
    with _COMPONENT_LOCK:
        for k in [k for k in _COMPONENT_SEALED if k[0] == prefix]:
            _COMPONENT_SEALED.pop(k, None)
        for k in [k for k in _COMPONENT_UNVERIFIED_CACHES if k[0] == prefix]:
            _COMPONENT_UNVERIFIED_CACHES.pop(k, None)
        for k in [k for k in _COMPONENT_UNSEALED_SCANS if k[0] == prefix]:
            _COMPONENT_UNSEALED_SCANS.pop(k, None)


def _still_sealed(
    cache: Path,
    source_id: str,
    connector_id: str,
    *,
    sealed_memo: dict[Path, bool] | None = None,
) -> bool:
    """``sealed_component_cache``, hashing again only after a file of an intact copy changed."""
    return bool(_check_sealed_bounded(cache, source_id, connector_id, sealed_memo=sealed_memo))


def _read_cache_manifest_items(
    cache_dir: Path,
    *,
    source_id: str = VOLUME_COMPONENT_SOURCE_ID,
    connector_id: str = VOLUME_COMPONENT_SOURCE_ID,
    manifest_memo: dict[Path, dict[str, str] | None] | None = None,
    read_counter: list[int] | None = None,
    use_global_cache: bool = False,
) -> dict[str, str] | None:
    """Validate ``cache_dir/manifest.json`` and return ``{raw_filename: content_sha256}``, or None."""
    if manifest_memo is not None and cache_dir in manifest_memo:
        return manifest_memo[cache_dir]
    manifest_path = cache_dir / "manifest.json"
    result: dict[str, str] | None = None
    stat_key: tuple | None = None
    try:
        if use_global_cache:
            st = manifest_path.stat()
            stat_key = (str(manifest_path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            with _COMPONENT_LOCK:
                cached_items = _COMPONENT_MANIFEST_ITEMS.get(stat_key)
                if cached_items is not None:
                    _COMPONENT_MANIFEST_ITEMS.move_to_end(stat_key)
                    if manifest_memo is not None:
                        manifest_memo[cache_dir] = cached_items
                    return cached_items
        data = manifest_path.read_bytes()
        if read_counter is not None:
            read_counter[0] += len(data)
        manifest = json.loads(data)
        items = manifest.get("items") if isinstance(manifest, Mapping) else None
        run_id = cache_dir.name.removeprefix("bundle-")
        if (
            isinstance(manifest, Mapping)
            and isinstance(items, list)
            and manifest.get("source_id") == source_id
            and manifest.get("run_id") == run_id
            and manifest.get("cache_connector_id", connector_id) == connector_id
        ):
            mapping: dict[str, str] = {}
            valid = True
            for item in items:
                if not isinstance(item, Mapping):
                    valid = False
                    break
                raw_path = item.get("raw_path")
                content_sha = item.get("content_sha256")
                if (
                    not isinstance(raw_path, str) or not raw_path.strip()
                    or not isinstance(content_sha, str)
                    or _COMPONENT_SHA256_RE.fullmatch(content_sha.lower()) is None
                ):
                    valid = False
                    break
                mapping[PurePosixPath(raw_path).name] = content_sha.lower()
            if valid:
                result = mapping
    except (OSError, ValueError, TypeError, AttributeError):
        result = None
    if result is not None and use_global_cache and stat_key is not None:
        with _COMPONENT_LOCK:
            _COMPONENT_MANIFEST_ITEMS[stat_key] = result
            while len(_COMPONENT_MANIFEST_ITEMS) > VOLUME_COMPONENTS_MAX_BUNDLES:
                _COMPONENT_MANIFEST_ITEMS.popitem(last=False)
    if manifest_memo is not None:
        manifest_memo[cache_dir] = result
    return result


def _unsealed_bundle_index(
    bundle: "VerifiedBundle | None", cache_dir: Path | None
) -> tuple[Path, dict[str, tuple[str, Mapping[str, Any]]]] | None:
    """Build ``(resolved_cache_dir, {raw_name: (sha256, producer_row)})`` for an unsealed recovery."""
    if bundle is None or cache_dir is None:
        return None
    try:
        resolved_dir = cache_dir.resolve()
    except OSError:
        return None
    index: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for row in bundle.items:
        item_id = str(row.get("id") or "").strip()
        mi = bundle.manifest_items.get(item_id)
        if not isinstance(mi, Mapping):
            continue
        raw_path = mi.get("raw_path")
        sha = mi.get("content_sha256")
        if isinstance(raw_path, str) and isinstance(sha, str):
            index[PurePosixPath(raw_path).name] = (sha.lower(), row)
    return resolved_dir, index


def _check_cited_cache_entry(
    root: Path,
    rel_file: str,
    expected_sha: str,
    *,
    source_id: str = VOLUME_COMPONENT_SOURCE_ID,
    connector_id: str = VOLUME_COMPONENT_SOURCE_ID,
    sealed_memo: dict[Path, bool] | None = None,
    manifest_memo: dict[Path, dict[str, str] | None] | None = None,
    raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
    read_counter: list[int] | None = None,
    budget: int | None = None,
) -> bool | None:
    """Verify one cited cache file against its cache manifest and bytes (None if cold and over budget)."""
    cache_file = root / PurePosixPath(rel_file)
    cache_dir = cache_file.parent
    sealed_state = _check_sealed_bounded(
        cache_dir, source_id, connector_id,
        sealed_memo=sealed_memo, read_counter=read_counter, budget=budget,
    )
    if sealed_state is True:
        manifest_items = _read_cache_manifest_items(
            cache_dir,
            source_id=source_id,
            connector_id=connector_id,
            manifest_memo=manifest_memo,
            read_counter=None,  # sealed manifest lookup is stat-cached; must not starve cold scan continuation
            use_global_cache=True,
        )
        return manifest_items is not None and manifest_items.get(cache_file.name) == expected_sha
    if sealed_state is None:
        return None
    if not cache_file.is_file():
        return False
    if budget is not None and read_counter is not None and read_counter[0] >= budget:
        return None
    manifest_items = _read_cache_manifest_items(
        cache_dir,
        source_id=source_id,
        connector_id=connector_id,
        manifest_memo=manifest_memo,
        read_counter=read_counter,
        use_global_cache=True,
    )
    if manifest_items is None or manifest_items.get(cache_file.name) != expected_sha:
        return False
    cached_entry: tuple[str, Mapping[str, Any]] | None
    if raw_file_memo is not None and cache_file in raw_file_memo:
        cached_entry = raw_file_memo[cache_file]
    else:
        try:
            raw_bytes = cache_file.read_bytes()
            if read_counter is not None:
                read_counter[0] += len(raw_bytes)
            parsed = json.loads(raw_bytes)
            cached_entry = (_sha256(raw_bytes), parsed) if isinstance(parsed, Mapping) else None
        except (OSError, ValueError, TypeError):
            cached_entry = None
        if raw_file_memo is not None:
            raw_file_memo[cache_file] = cached_entry
    return cached_entry is not None and cached_entry[0] == expected_sha


def _cited_component_caches(root: Path, prefix: str) -> tuple[set[str], int]:
    """Compatibility wrapper returning ``(missing_cache_names, unchecked_count)``."""
    missing, unchecked, _ = _inspect_component_runs(root, prefix)
    return missing, unchecked


def _parse_component_lines_for_inspect(
    data: bytes,
    *,
    root: Path,
    prefix: str,
    manifest_memo: dict[Path, dict[str, str] | None],
    raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None],
    read_counter: list[int],
    collect_citations: bool,
) -> tuple[str | None, frozenset[tuple[str, str]], bool, set[str]]:
    """Parse and validate every line of a component run file in one pass.

    Returns ``(digest_or_none, citations, parse_unreadable, missing_cache_names)``.
    """
    if not data or not data.endswith(b"\n"):
        return None, frozenset(), True, set()
    digests: list[str] = []
    citations: set[tuple[str, str]] = set()
    missing_caches: set[str] = set()
    parse_unreadable = False
    valid = True
    for line in data.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            parse_unreadable = True
            valid = False
            continue
        if not isinstance(rec, Mapping):
            parse_unreadable = True
            valid = False
            continue
        meta = rec.get("metadata")
        if not isinstance(meta, Mapping):
            parse_unreadable = True
            valid = False
            continue
        raw_uri = meta.get("raw_uri")
        resolved = resolve_component_raw_uri(root, raw_uri) if raw_uri is not None else None
        if raw_uri is not None and resolved is None:
            parse_unreadable = True
            valid = False
            continue
        validated = _validated_component_meta(
            meta,
            root=root,
            manifest_memo=manifest_memo,
            raw_file_memo=raw_file_memo,
            read_counter=read_counter,
        )
        if validated is None:
            valid = False
            if resolved is not None and collect_citations:
                cache_file, rel_uri = resolved
                if rel_uri.as_posix().startswith(prefix) and not cache_file.is_file():
                    missing_caches.add(rel_uri.parent.name)
                elif rel_uri.as_posix().startswith(prefix):
                    norm_row = meta.get("normalized_row")
                    sha = norm_row.get("item_content_sha256") if isinstance(norm_row, Mapping) else None
                    if isinstance(sha, str) and _COMPONENT_SHA256_RE.fullmatch(sha) is not None:
                        manifest_items = _read_cache_manifest_items(
                            cache_file.parent, manifest_memo=manifest_memo, read_counter=read_counter)
                        if manifest_items is None or manifest_items.get(cache_file.name) != sha:
                            missing_caches.add(rel_uri.parent.name)
            continue
        sha, content_digest = validated
        digests.append(content_digest)
        if resolved is not None and collect_citations:
            citations.add((resolved[1].as_posix(), sha))
    if not valid:
        return None, frozenset(), parse_unreadable, missing_caches
    digest = _sha256("\n".join(sorted(digests)).encode("utf-8"))
    return digest, frozenset(citations), False, missing_caches


def _discover_component_runs(root: Path) -> tuple[dict[tuple[str, str], dict[str, Path]], set[str]]:
    root_key = str(root)
    runs: dict[tuple[str, str], dict[str, Path]] = {}
    for layer, pattern in (
        ("raw", f"raw/*/{VOLUME_COMPONENT_DATASET}/date=*/*"),
        ("normalized", f"normalized/{VOLUME_COMPONENT_DATASET}/date=*/*"),
    ):
        for path in root.glob(pattern):
            run = _component_run_id(path.name)
            if run is not None:
                day = path.parent.name.removeprefix("date=")
                runs.setdefault((day, run), {})[layer] = path
    live_run_keys = {f"{day}/{run}" for day, run in runs}
    with _COMPONENT_LOCK:
        for k in [k for k in _COMPONENT_DAMAGED_RUNS if k[0] == root_key and k[1] not in live_run_keys]:
            _COMPONENT_DAMAGED_RUNS.pop(k, None)
    return runs, live_run_keys


def _check_warm_run_citations(
    root: Path,
    prefix: str,
    root_key: str,
    run_id_key: str,
    norm_key: tuple,
    raw_key: tuple | None,
    norm_citations: frozenset[tuple[str, str]],
    *,
    source_id: str,
    connector_id: str,
    s_memo: dict[Path, bool],
    m_memo: dict[Path, dict[str, str] | None],
    r_memo: dict[Path, tuple[str, Mapping[str, Any]] | None],
    counter: list[int],
    budget: int | None,
) -> tuple[set[str], int, bool]:
    missing_caches: set[str] = set()
    citations_ok = True
    citations_unchecked = False
    for rel_file, expected_sha in norm_citations:
        checked = _check_cited_cache_entry(
            root,
            rel_file,
            expected_sha,
            source_id=source_id,
            connector_id=connector_id,
            sealed_memo=s_memo,
            manifest_memo=m_memo,
            raw_file_memo=r_memo,
            read_counter=counter,
            budget=budget,
        )
        if checked is None:
            citations_unchecked = True
            break
        if not checked:
            citations_ok = False
            if rel_file.startswith(prefix):
                missing_caches.add(PurePosixPath(rel_file).parent.name)
    if not citations_ok:
        with _COMPONENT_LOCK:
            _COMPONENT_DAMAGED_RUNS[(root_key, run_id_key)] = (
                _next_scan_turn(), norm_key, raw_key, False, frozenset(missing_caches)
            )
            _COMPONENT_DAMAGED_RUNS.move_to_end((root_key, run_id_key))
            while len(_COMPONENT_DAMAGED_RUNS) > VOLUME_COMPONENTS_MAX_RUN_FILES:
                _COMPONENT_DAMAGED_RUNS.popitem(last=False)
        return missing_caches, int(citations_unchecked), True
    if not citations_unchecked:
        with _COMPONENT_LOCK:
            _COMPONENT_DAMAGED_RUNS.pop((root_key, run_id_key), None)
    return missing_caches, int(citations_unchecked), False


def _inspect_one_cold_component_run(
    root: Path,
    prefix: str,
    root_key: str,
    day: str,
    run: str,
    raw_path: Path | None,
    norm_path: Path,
    raw_key: tuple | None,
    norm_key: tuple,
    *,
    m_memo: dict[Path, dict[str, str] | None],
    r_memo: dict[Path, tuple[str, Mapping[str, Any]] | None],
    counter: list[int],
) -> tuple[set[str], bool, bool]:
    run_id_key = f"{day}/{run}"
    with _COMPONENT_LOCK:
        norm_digest = _COMPONENT_RUN_DIGESTS.get(norm_key)
        norm_citations = _COMPONENT_CITATIONS.get(norm_key)
        raw_digest = _COMPONENT_RUN_DIGESTS.get(raw_key) if raw_key is not None else None
    norm_parse_bad = False
    run_missing: set[str] = set()
    if norm_digest is None or norm_citations is None:
        try:
            norm_data = norm_path.read_bytes()
            if norm_path.suffix == ".gz":
                norm_data = gzip.decompress(norm_data)
            counter[0] += len(norm_data)
            norm_digest, norm_citations, norm_parse_bad, norm_missing = _parse_component_lines_for_inspect(
                norm_data,
                root=root,
                prefix=prefix,
                manifest_memo=m_memo,
                raw_file_memo=r_memo,
                read_counter=counter,
                collect_citations=True,
            )
            run_missing.update(norm_missing)
        except FileNotFoundError:
            return set(), False, False
        except (OSError, EOFError, ValueError, AttributeError, zlib.error) as exc:
            logger.error("volume components run file %s cannot be read: %s", norm_path, exc)
            norm_digest, norm_citations, norm_parse_bad = None, frozenset(), True

    if raw_path is not None and raw_digest is None:
        try:
            raw_data = raw_path.read_bytes()
            if raw_path.suffix == ".gz":
                raw_data = gzip.decompress(raw_data)
            counter[0] += len(raw_data)
            raw_digest, _, raw_parse_bad, raw_missing = _parse_component_lines_for_inspect(
                raw_data,
                root=root,
                prefix=prefix,
                manifest_memo=m_memo,
                raw_file_memo=r_memo,
                read_counter=counter,
                collect_citations=False,
            )
            run_missing.update(raw_missing)
            if raw_parse_bad:
                norm_parse_bad = True
        except FileNotFoundError:
            raw_path, raw_key, raw_digest = None, None, None
        except (OSError, EOFError, ValueError, AttributeError, zlib.error) as exc:
            logger.error("volume components run file %s cannot be read: %s", raw_path, exc)
            raw_digest, norm_parse_bad = None, True

    if norm_digest is not None and (raw_key is None or raw_digest == norm_digest):
        with _COMPONENT_LOCK:
            _COMPONENT_RUN_DIGESTS[norm_key] = norm_digest
            while len(_COMPONENT_RUN_DIGESTS) > 2 * VOLUME_COMPONENTS_MAX_RUN_FILES:
                _COMPONENT_RUN_DIGESTS.popitem(last=False)
            if raw_key is not None and raw_digest is not None:
                _COMPONENT_RUN_DIGESTS[raw_key] = raw_digest
                while len(_COMPONENT_RUN_DIGESTS) > 2 * VOLUME_COMPONENTS_MAX_RUN_FILES:
                    _COMPONENT_RUN_DIGESTS.popitem(last=False)
            _COMPONENT_CITATIONS[norm_key] = norm_citations
            while len(_COMPONENT_CITATIONS) > VOLUME_COMPONENTS_MAX_RUN_FILES:
                _COMPONENT_CITATIONS.popitem(last=False)
            _COMPONENT_DAMAGED_RUNS.pop((root_key, run_id_key), None)
        return run_missing, norm_parse_bad, False
    with _COMPONENT_LOCK:
        _COMPONENT_DAMAGED_RUNS[(root_key, run_id_key)] = (
            _next_scan_turn(), norm_key, raw_key, norm_parse_bad, frozenset(run_missing)
        )
        _COMPONENT_DAMAGED_RUNS.move_to_end((root_key, run_id_key))
        while len(_COMPONENT_DAMAGED_RUNS) > VOLUME_COMPONENTS_MAX_RUN_FILES:
            _COMPONENT_DAMAGED_RUNS.popitem(last=False)
    return run_missing, norm_parse_bad, True


def _inspect_component_runs(
    root: Path,
    prefix: str,
    *,
    source_id: str = VOLUME_COMPONENT_SOURCE_ID,
    connector_id: str = VOLUME_COMPONENT_SOURCE_ID,
    max_bytes: int | None = None,
    read_counter: list[int] | None = None,
    sealed_memo: dict[Path, bool] | None = None,
    manifest_memo: dict[Path, dict[str, str] | None] | None = None,
    raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
) -> tuple[set[str], int, set[str]]:
    """Unified bounded scan for cited caches, unchecked run files, and damaged/mismatched runs.

    Returns ``(missing_caches, unchecked_count, damaged_run_keys)``. Cold/changed run pairs read
    at most one normalized + one raw file per pair until ``read_counter >= budget``; never-scanned
    runs execute ahead of previously-damaged runs so a damaged file never starves continuation.
    """
    root_key = str(root)
    runs, _ = _discover_component_runs(root)
    budget = VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES if max_bytes is None else max_bytes
    missing_caches: set[str] = set()
    damaged_runs: set[str] = set()
    unchecked = 0
    counter = read_counter if read_counter is not None else [0]
    s_memo = sealed_memo if sealed_memo is not None else {}
    m_memo = manifest_memo if manifest_memo is not None else {}
    r_memo = raw_file_memo if raw_file_memo is not None else {}

    cold_entries: list[tuple[tuple[int, int], int, str, str, Path | None, Path, tuple | None, tuple, Any]] = []
    for idx, ((day, run), files) in enumerate(sorted(runs.items(), reverse=True)):
        run_id_key = f"{day}/{run}"
        raw_path = files.get("raw")
        norm_path = files.get("normalized")
        try:
            raw_st = raw_path.stat() if raw_path is not None else None
        except FileNotFoundError:
            raw_path, raw_st = None, None
        except OSError:
            unchecked += 1
            damaged_runs.add(run_id_key)
            continue
        try:
            norm_st = norm_path.stat() if norm_path is not None else None
        except FileNotFoundError:
            norm_path, norm_st = None, None
        except OSError:
            unchecked += 1
            damaged_runs.add(run_id_key)
            continue
        if raw_path is None and norm_path is None:
            continue
        if norm_path is None:
            damaged_runs.add(run_id_key)
            continue

        norm_key = (str(norm_path), norm_st.st_ino, norm_st.st_size, norm_st.st_mtime_ns, norm_st.st_ctime_ns)
        raw_key = (
            (str(raw_path), raw_st.st_ino, raw_st.st_size, raw_st.st_mtime_ns, raw_st.st_ctime_ns)
            if raw_path is not None and raw_st is not None
            else None
        )
        with _COMPONENT_LOCK:
            norm_digest = _COMPONENT_RUN_DIGESTS.get(norm_key)
            norm_citations = _COMPONENT_CITATIONS.get(norm_key)
            raw_digest = _COMPONENT_RUN_DIGESTS.get(raw_key) if raw_key is not None else None
            prev_damaged = _COMPONENT_DAMAGED_RUNS.get((root_key, run_id_key))

        warm = (
            norm_digest is not None
            and norm_citations is not None
            and (raw_key is None or raw_digest is not None)
        )
        if warm:
            if raw_key is not None and raw_digest != norm_digest:
                damaged_runs.add(run_id_key)
                continue
            run_missing, unchecked_inc, is_damaged = _check_warm_run_citations(
                root, prefix, root_key, run_id_key, norm_key, raw_key, norm_citations,
                source_id=source_id, connector_id=connector_id,
                s_memo=s_memo, m_memo=m_memo, r_memo=r_memo, counter=counter, budget=budget,
            )
            missing_caches.update(run_missing)
            unchecked += unchecked_inc
            if is_damaged:
                damaged_runs.add(run_id_key)
            continue

        # Never-scanned runs (prev_damaged is None) run before previously-damaged runs (oldest turn first).
        priority = (0, idx) if prev_damaged is None else (1, prev_damaged[0])
        cold_entries.append((priority, idx, day, run, raw_path, norm_path, raw_key, norm_key, prev_damaged))

    cold_entries.sort(key=lambda item: (item[0], item[1]))
    for _priority, _idx, day, run, raw_path, norm_path, raw_key, norm_key, prev_damaged in cold_entries:
        run_id_key = f"{day}/{run}"
        if counter[0] >= budget:
            if prev_damaged is not None:
                _turn, _pnk, _prk, prev_parse_bad, prev_missing = prev_damaged
                damaged_runs.add(run_id_key)
                missing_caches.update(prev_missing)
                if prev_parse_bad:
                    unchecked += 1
            else:
                unchecked += 1
            continue
        run_missing, norm_parse_bad, is_damaged = _inspect_one_cold_component_run(
            root, prefix, root_key, day, run, raw_path, norm_path, raw_key, norm_key,
            m_memo=m_memo, r_memo=r_memo, counter=counter,
        )
        missing_caches.update(run_missing)
        if norm_parse_bad:
            unchecked += 1
        if is_damaged:
            damaged_runs.add(run_id_key)
    return missing_caches, unchecked, damaged_runs


def restore_component_leftovers(root: Path, referenced: Callable[[Path], bool] = lambda copy: False) -> None:
    """Name back what a stopped delete renamed, so stored ``raw_uri`` paths resolve again.

    Call under the store lock; nothing is deleted. Every run file left in a partition is returned; a
    cache only when it is still sealed, or when ``referenced`` says a pin or a stored row needs the
    files it has left (it is marked partly pruned, so a later sweep can still remove it).
    """
    for copy in volume_component_leftovers(root, strict=False):  # naming back destroys nothing
        path = copy.with_name(copy.name.removeprefix(VOLUME_COMPONENTS_PRUNING_PREFIX))
        if path.exists():
            continue
        if path.name.startswith("bundle-") and not sealed_component_cache(copy):
            if not referenced(copy):
                continue
            (copy / VOLUME_COMPONENTS_PARTLY_PRUNED).touch()
        copy.rename(path)


def _component_run_id(name: str) -> str | None:
    """Strip only the trailing .jsonl or .jsonl.gz extension so dotted run ids stay intact."""
    if name.endswith(".jsonl.gz"):
        return name[:-9] or None
    if name.endswith(".jsonl"):
        return name[:-6] or None
    return None


_COMPONENT_RUN_CACHE_GRACE_NS = 50_000_000  # 50 ms guard against same-tick, same-size overwrites
_COMPONENT_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_COMPONENT_SYMBOL_RE = re.compile(r"[0-9A-Z]{4,6}")


def _validated_component_meta(
    meta: Any,
    *,
    root: Path | None = None,
    unsealed_index: tuple[Path, dict[str, tuple[str, Mapping[str, Any]]]] | None = None,
    manifest_memo: dict[Path, dict[str, str] | None] | None = None,
    raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
    read_counter: list[int] | None = None,
) -> tuple[str, str] | None:
    """Validate persisted component row types, body/normalized consistency, and raw cache provenance.

    Returns ``(item_content_sha256, canonical_content_digest)`` or ``None`` if invalid/inconsistent.
    Never raises ``AttributeError`` or ``TypeError`` on malformed persisted data.

    When ``root`` is given, the cited raw file, its cache manifest entry, SHA-256, and content must
    all exist and agree. Only an active unsealed-cache recovery (``unsealed_index`` matching the
    cited cache directory) may validate a temporarily missing raw file against the verified
    producer bundle row while still verifying any file or manifest present on disk.
    """
    from urllib.parse import parse_qs, urlsplit

    if not isinstance(meta, Mapping):
        return None
    norm_row = meta.get("normalized_row")
    if not isinstance(norm_row, Mapping):
        return None
    sha = norm_row.get("item_content_sha256")
    if not isinstance(sha, str) or _COMPONENT_SHA256_RE.fullmatch(sha) is None:
        return None
    body_raw = meta.get("body")
    if not isinstance(body_raw, str):
        return None
    try:
        body = json.loads(body_raw)
    except ValueError:
        return None
    if not isinstance(body, Mapping):
        return None
    try:
        body_dict = dict(body)
        norm_dict = dict(norm_row)
        if (json.dumps(body_dict, sort_keys=True, separators=(",", ":"))
                != json.dumps(norm_dict, sort_keys=True, separators=(",", ":"))):
            return None
    except (TypeError, ValueError):
        return None
    category = body_dict.get("category")
    spec = _VOLUME_COMPONENT_REPORTS.get(category) if isinstance(category, str) else None
    if spec is None:
        return None
    report, path_expected, unit_expected, select_expected = spec
    day = body_dict.get("trade_date")
    if not isinstance(day, str) or body_dict.get("date") != day:
        return None
    try:
        if date.fromisoformat(day).isoformat() != day:
            return None
    except ValueError:
        return None
    symbol = body_dict.get("symbol")
    if not isinstance(symbol, str) or _COMPONENT_SYMBOL_RE.fullmatch(symbol) is None:
        return None
    volume = body_dict.get("volume")
    if isinstance(volume, bool) or not isinstance(volume, int) or volume < 0:
        return None
    if (body_dict.get("dataset") != VOLUME_COMPONENT_DATASET
            or body_dict.get("exchange") != "TWSE"
            or body_dict.get("market") != "TWSE"
            or body_dict.get("unit") not in (unit_expected, "unknown")):
        return None
    resp_sha = body_dict.get("response_sha256")
    if not isinstance(resp_sha, str) or _COMPONENT_SHA256_RE.fullmatch(resp_sha) is None:
        return None
    api_endpoint = body_dict.get("api_endpoint")
    if not isinstance(api_endpoint, str) or body_dict.get("upstream_endpoint") != report:
        return None
    try:
        url = urlsplit(api_endpoint)
        query = parse_qs(url.query)
    except ValueError:
        return None
    if (url.scheme != "https" or url.netloc != "www.twse.com.tw" or url.path != path_expected
            or query.get("date") != [day.replace("-", "")]
            or query.get("selectType") != ([select_expected] if select_expected else None)):
        return None
    raw_uri = meta.get("raw_uri")
    if not isinstance(raw_uri, str) or not raw_uri.strip():
        return None
    avail = meta.get("available_time")
    if avail is not None and not isinstance(avail, str):
        return None
    canonical_raw_uri = raw_uri
    if root is not None:
        resolved = resolve_component_raw_uri(root, raw_uri)
        if resolved is None:
            return None
        cache_file, rel_uri = resolved
        canonical_raw_uri = rel_uri.as_posix()
        cache_dir = cache_file.parent
        if not cache_dir.name.startswith(f"bundle-{VOLUME_COMPONENT_RUN_PREFIX}"):
            return None
        in_unsealed = unsealed_index is not None and cache_dir == unsealed_index[0]
        if in_unsealed:
            expected_entry = unsealed_index[1].get(cache_file.name)
            if expected_entry is None:
                return None
            exp_sha, producer_row = expected_entry
            if exp_sha != sha or isinstance(producer_row.get("volume"), bool):
                return None
            if any(producer_row.get(k) != body_dict.get(k) for k in _COMPONENT_CONSISTENCY_KEYS):
                return None
            if (cache_dir / "manifest.json").is_file():
                manifest_items = _read_cache_manifest_items(
                    cache_dir, manifest_memo=manifest_memo, read_counter=read_counter, use_global_cache=True)
                if manifest_items is None or (
                    cache_file.name in manifest_items and manifest_items[cache_file.name] != sha
                ):
                    return None
        else:
            if not cache_file.is_file():
                return None
            manifest_items = _read_cache_manifest_items(
                cache_dir, manifest_memo=manifest_memo, read_counter=read_counter, use_global_cache=True)
            if manifest_items is None or manifest_items.get(cache_file.name) != sha:
                return None
        if cache_file.is_file():
            cached_entry: tuple[str, Mapping[str, Any]] | None
            if raw_file_memo is not None and cache_file in raw_file_memo:
                cached_entry = raw_file_memo[cache_file]
            else:
                try:
                    raw_bytes = cache_file.read_bytes()
                    if read_counter is not None:
                        read_counter[0] += len(raw_bytes)
                    parsed = json.loads(raw_bytes)
                    cached_entry = (_sha256(raw_bytes), parsed) if isinstance(parsed, Mapping) else None
                except (OSError, ValueError, TypeError):
                    cached_entry = None
                if raw_file_memo is not None:
                    raw_file_memo[cache_file] = cached_entry
            if cached_entry is None or cached_entry[0] != sha:
                return None
            cached = cached_entry[1]
            if isinstance(cached.get("volume"), bool):
                return None
            if any(cached.get(k) != body_dict.get(k) for k in _COMPONENT_CONSISTENCY_KEYS):
                return None
    canonical = json.dumps(
        {
            "sha": sha,
            "raw_uri": canonical_raw_uri,
            "available_time": avail,
            "body": body_dict,
            "normalized_row": norm_dict,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha, _sha256(canonical)


def _parse_component_run_line(
    line: bytes,
    *,
    root: Path | None = None,
    manifest_memo: dict[Path, dict[str, str] | None] | None = None,
    raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
) -> tuple[str, str] | None:
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, Mapping):
        return None
    return _validated_component_meta(
        rec.get("metadata"),
        root=root,
        unsealed_index=_UNSEALED_RECOVERY_INDEX.get(),
        manifest_memo=manifest_memo,
        raw_file_memo=raw_file_memo,
    )


def _component_run_shas(
    path: Path,
    root: Path | None = None,
    *,
    manifest_memo: dict[Path, dict[str, str] | None] | None = None,
    raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
) -> list[str] | None:
    """Canonical content digests of a components run file; None when cut off or invalid."""
    try:
        data = gzip.decompress(path.read_bytes()) if path.name.endswith(".gz") else path.read_bytes()
        if not data or not data.endswith(b"\n"):
            return None
        parsed = [
            _parse_component_run_line(line, root=root, manifest_memo=manifest_memo, raw_file_memo=raw_file_memo)
            for line in data.splitlines()
        ]
        if any(item is None for item in parsed):
            return None
        return sorted(item[1] for item in parsed if item is not None)
    except FileNotFoundError:
        return []
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, zlib.error):
        return None


def _component_run_digest(path: Path, root: Path | None = None) -> tuple[bool, str | None]:
    """Return (exists, digest) where digest hashes sorted canonical row digests, or None if damaged."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    with _COMPONENT_LOCK:
        if key in _COMPONENT_RUN_DIGESTS:
            _COMPONENT_RUN_DIGESTS.move_to_end(key)
            return True, _COMPONENT_RUN_DIGESTS[key]
    try:
        data = gzip.decompress(path.read_bytes()) if path.name.endswith(".gz") else path.read_bytes()
        if not data or not data.endswith(b"\n"):
            digest: str | None = None
        else:
            parsed = [_parse_component_run_line(line, root=root) for line in data.splitlines()]
            if any(item is None for item in parsed):
                digest = None
            else:
                shas = sorted(item[1] for item in parsed if item is not None)
                digest = _sha256("\n".join(shas).encode("utf-8"))
    except FileNotFoundError:
        return False, None
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, zlib.error):
        digest = None
    # Never cache None so repairing a file in place heals immediately on the next pull.
    if digest is not None:
        with _COMPONENT_LOCK:
            _COMPONENT_RUN_DIGESTS[key] = digest
            while len(_COMPONENT_RUN_DIGESTS) > 2 * VOLUME_COMPONENTS_MAX_RUN_FILES:
                _COMPONENT_RUN_DIGESTS.popitem(last=False)
    return True, digest


def _damaged_component_runs(root: Path) -> set[str]:
    """Return ``<day>/<run>`` keys whose stored raw/normalized files are damaged or mismatched."""
    prefix = f"raw/{_slug(VOLUME_COMPONENT_SOURCE_ID)}/tw_price_daily/"
    return _inspect_component_runs(root, prefix)[2]


def _component_run_cache_dirs(root: Path, files: Mapping[str, Path]) -> set[Path] | None:
    """Resolved cache directories named by every complete line of a run's files; None if unverifiable."""
    try:
        caches: set[Path] = set()
        for path in files.values():
            data = gzip.decompress(path.read_bytes()) if path.name.endswith(".gz") else path.read_bytes()
            complete = data[:data.rfind(b"\n") + 1]
            for line in complete.splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                if not isinstance(rec, Mapping):
                    return None
                meta = rec.get("metadata")
                if not isinstance(meta, Mapping):
                    return None
                resolved = resolve_component_raw_uri(root, meta.get("raw_uri"))
                if resolved is None:
                    return None
                caches.add(resolved[0].parent)
        return caches or None
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, zlib.error):
        return None


def _component_run_cited_caches(root: Path, files: Iterable[Path]) -> set[Path]:
    """Resolved cache directories named by any valid complete line across raw/normalized files."""
    caches: set[Path] = set()
    for path in files:
        try:
            data = gzip.decompress(path.read_bytes()) if path.name.endswith(".gz") else path.read_bytes()
        except (OSError, EOFError, ValueError, zlib.error):
            continue
        complete = data[:data.rfind(b"\n") + 1]
        for line in complete.splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, Mapping):
                continue
            meta = rec.get("metadata")
            if not isinstance(meta, Mapping):
                continue
            resolved = resolve_component_raw_uri(root, meta.get("raw_uri"))
            if resolved is not None:
                caches.add(resolved[0].parent)
    return caches


def _preserved_component_run_scope(
    root: Path, preserved: Sequence[str]
) -> tuple[set[Path], set[str], set[tuple[str, str, str]], set[str]]:
    """Cited caches, row SHAs, (date, symbol, category) keys, and indeterminate dates for preserved runs."""
    cited_caches: set[Path] = set()
    protected_shas: set[str] = set()
    protected_keys: set[tuple[str, str, str]] = set()
    indeterminate_days: set[str] = set()
    norm_base = root / "normalized" / VOLUME_COMPONENT_DATASET
    for key in preserved:
        day_p, _, run_p = key.partition("/")
        run_files: list[Path] = [
            cand for cand in root.glob(f"raw/*/{VOLUME_COMPONENT_DATASET}/date={day_p}/*")
            if _component_run_id(cand.name) == run_p
        ]
        day_dir = norm_base / f"date={day_p}"
        if day_dir.is_dir():
            run_files.extend(
                cand for cand in day_dir.iterdir()
                if _component_run_id(cand.name) == run_p
            )
        cited_caches.update(_component_run_cited_caches(root, run_files))
        has_intact_file = False
        for path in run_files:
            try:
                data = gzip.decompress(path.read_bytes()) if path.name.endswith(".gz") else path.read_bytes()
            except (OSError, EOFError, ValueError, zlib.error):
                continue
            complete = data[:data.rfind(b"\n") + 1]
            lines = [line for line in complete.splitlines() if line.strip()]
            file_ok = bool(data) and data.endswith(b"\n") and bool(lines)
            for line in lines:
                try:
                    rec = json.loads(line)
                except ValueError:
                    file_ok = False
                    continue
                if not isinstance(rec, Mapping):
                    file_ok = False
                    continue
                meta = rec.get("metadata")
                if not isinstance(meta, Mapping):
                    file_ok = False
                    continue
                body_raw = meta.get("body")
                body_obj: Mapping[str, Any] = {}
                if isinstance(body_raw, Mapping):
                    body_obj = body_raw
                elif isinstance(body_raw, str):
                    try:
                        parsed_body = json.loads(body_raw)
                        if isinstance(parsed_body, Mapping):
                            body_obj = parsed_body
                    except ValueError:
                        pass
                norm_raw = meta.get("normalized_row")
                norm_obj: Mapping[str, Any] = norm_raw if isinstance(norm_raw, Mapping) else {}
                found_id = False
                content_hash = meta.get("content_hash")
                candidates_sha = (
                    content_hash.removeprefix("sha256:") if isinstance(content_hash, str) else None,
                    body_obj.get("item_content_sha256"),
                    norm_obj.get("item_content_sha256"),
                )
                for raw_sha in candidates_sha:
                    if isinstance(raw_sha, str):
                        sha_low = raw_sha.strip().lower()
                        if _COMPONENT_SHA256_RE.fullmatch(sha_low):
                            protected_shas.add(sha_low)
                            found_id = True
                td = body_obj.get("trade_date") or norm_obj.get("trade_date") or meta.get("trade_date") or day_p
                sym = body_obj.get("symbol") or norm_obj.get("symbol") or meta.get("symbol")
                cat = body_obj.get("category") or norm_obj.get("category") or meta.get("category")
                if isinstance(td, str) and td and isinstance(sym, str) and sym and isinstance(cat, str) and cat:
                    protected_keys.add((td, sym, cat))
                    found_id = True
                if not found_id:
                    file_ok = False
            if file_ok:
                has_intact_file = True
        if not has_intact_file:
            indeterminate_days.add(day_p)
    return cited_caches, protected_shas, protected_keys, indeterminate_days


def _path_present(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _inspect_protection_dir(path: Path) -> str:
    """Return 'dir', 'missing', or 'unreadable' (broken symlink, non-dir, permission/OS error)."""
    try:
        st = path.stat()
    except FileNotFoundError:
        try:
            path.lstat()
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "unreadable"
        return "unreadable"
    except OSError:
        return "unreadable"
    return "dir" if stat.S_ISDIR(st.st_mode) else "unreadable"


def _is_uncommitted_component_run(root: Path, files: Mapping[str, Path]) -> bool:
    """True only when every cache backing the run exists and has never been sealed or partly pruned."""
    caches = _component_run_cache_dirs(root, files)
    if not caches:
        return False
    return all(
        _inspect_protection_dir(cache) == "dir"
        and not _path_present(cache / "persisted_boundary.json")
        and not _path_present(cache.with_name(VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name))
        for cache in caches
    )


def _json_references_component_run(
    node: Any, actual_rels: frozenset[str], day_prefix: str, run: str
) -> bool:
    if isinstance(node, str):
        if node in actual_rels:
            return True
        if node.startswith(day_prefix):
            return _component_run_id(node[len(day_prefix):]) == run
        marker = f"/{day_prefix}"
        if marker in node:
            tail = node.rsplit(marker, 1)[1]
            return f"{day_prefix}{tail}" in actual_rels or _component_run_id(tail) == run
        return False
    if isinstance(node, list):
        return any(_json_references_component_run(item, actual_rels, day_prefix, run) for item in node)
    if isinstance(node, Mapping):
        return any(_json_references_component_run(val, actual_rels, day_prefix, run) for val in node.values())
    return False


def _component_run_protected(root: Path, day: str, run: str, files: Mapping[str, Path]) -> bool:
    """True if a pin, reconciliation/quarantine verdict, or unreadable protection store guards this run."""
    from ..pin_source import PinSource, PinSourceUnavailable

    try:
        pins = PinSource.from_env(run_files_root=root).read()
    except PinSourceUnavailable:
        return True
    if run in pins.run_ids or day in pins.trade_dates:
        return True
    roots = [root]
    intraday_env = os.environ.get("INTRADAY_STORE_ROOT", "").strip()
    if not intraday_env:
        return True
    intraday_root = Path(intraday_env)
    bars_dir = intraday_root / "normalized" / "tw_price_1m"
    if (
        _inspect_protection_dir(intraday_root) != "dir"
        or _inspect_protection_dir(intraday_root / "normalized") != "dir"
        or _inspect_protection_dir(bars_dir) != "dir"
    ):
        return True
    try:
        with os.scandir(bars_dir):
            pass
        roots = [intraday_root]
        if intraday_root.resolve() != root.resolve():
            roots.append(root)
    except OSError:
        return True
    day_prefix = f"date={day}/"
    actual_rels = frozenset(f"{day_prefix}{p.name}" for p in files.values())
    for base_root in roots:
        norm_dir = base_root / "normalized"
        norm_status = _inspect_protection_dir(norm_dir)
        if norm_status == "unreadable":
            return True
        if norm_status == "missing":
            continue
        for subdir in ("tw_price_1m_reconciled", "tw_price_1m_quarantine"):
            subdir_root = norm_dir / subdir
            subdir_status = _inspect_protection_dir(subdir_root)
            if subdir_status == "unreadable":
                return True
            if subdir_status == "missing":
                continue
            try:
                with os.scandir(subdir_root):
                    pass
            except OSError:
                return True
            day_dir = subdir_root / day
            day_status = _inspect_protection_dir(day_dir)
            if day_status == "unreadable":
                return True
            if day_status == "missing":
                continue
            try:
                entries = list(day_dir.iterdir())
            except OSError:
                return True
            for entry in entries:
                if entry.suffix != ".json":
                    continue
                try:
                    doc = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return True
                if _json_references_component_run(doc, actual_rels, day_prefix, run):
                    return True
    return False


def set_aside_torn_component_runs(
    root: Path,
    days: Iterable[str],
    *,
    sealed_memo: dict[Path, bool] | None = None,
    manifest_memo: dict[Path, dict[str, str] | None] | None = None,
    raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
) -> list[str]:
    """Rename both files of an uncommitted, unprotected cut-off run to ``<run>.<hash>.damaged``.

    Call under the store lock. Committed runs, runs referenced by reconciliation/quarantine or pins,
    and runs whose protection status cannot be proven are preserved in place and returned so the
    pull degrades explicitly instead of breaking stored citations.
    """
    preserved: list[str] = []
    s_memo = sealed_memo if sealed_memo is not None else {}
    m_memo = manifest_memo if manifest_memo is not None else {}
    r_memo = raw_file_memo if raw_file_memo is not None else {}
    unsealed_active = _UNSEALED_RECOVERY_INDEX.get() is not None
    for day in days:
        runs: dict[str, dict[str, Path]] = {}
        for layer, pattern in (("raw", f"raw/*/{VOLUME_COMPONENT_DATASET}/date={day}/*"),
                               ("normalized", f"normalized/{VOLUME_COMPONENT_DATASET}/date={day}/*")):
            for path in _listed(root, pattern, strict=True):
                run = _component_run_id(path.name)
                if run is not None:
                    runs.setdefault(run, {})[layer] = path
        for run, files in runs.items():
            if not unsealed_active and "normalized" in files:
                try:
                    norm_st = files["normalized"].stat()
                    norm_key = (str(files["normalized"]), norm_st.st_ino, norm_st.st_size,
                                norm_st.st_mtime_ns, norm_st.st_ctime_ns)
                    raw_key = None
                    if "raw" in files:
                        raw_st = files["raw"].stat()
                        raw_key = (str(files["raw"]), raw_st.st_ino, raw_st.st_size,
                                   raw_st.st_mtime_ns, raw_st.st_ctime_ns)
                    with _COMPONENT_LOCK:
                        norm_digest = _COMPONENT_RUN_DIGESTS.get(norm_key)
                        norm_citations = _COMPONENT_CITATIONS.get(norm_key)
                        raw_digest = _COMPONENT_RUN_DIGESTS.get(raw_key) if raw_key is not None else norm_digest
                    if (
                        norm_digest is not None
                        and norm_citations is not None
                        and raw_digest == norm_digest
                        and all(
                            _check_cited_cache_entry(
                                root, rel_file, expected_sha,
                                sealed_memo=s_memo, manifest_memo=m_memo, raw_file_memo=r_memo,
                            ) is True
                            for rel_file, expected_sha in norm_citations
                        )
                    ):
                        continue
                except OSError:
                    pass
            shas = [
                _component_run_shas(files[layer], root, manifest_memo=m_memo, raw_file_memo=r_memo)
                if layer in files else []
                for layer in ("raw", "normalized")
            ]
            if shas[0] is not None and shas[0] == shas[1]:
                continue
            if "raw" not in files and shas[1] is not None:
                continue  # raw is written first, so this is no cut-off write: retention removed the raw copy
            if not _is_uncommitted_component_run(root, files) or _component_run_protected(
                    root, day, run, files):
                logger.error(
                    "volume components run %s of %s is mismatched but preserved (committed, protected or unverifiable)",
                    run, day)
                preserved.append(f"{day}/{run}")
                continue
            logger.error("volume components run %s of %s was cut off; its files are set aside", run, day)
            _COMPONENT_VERDICTS.clear()  # rows judged as stored may no longer be
            with _COMPONENT_LOCK:
                _COMPONENT_RUN_DIGESTS.clear()
                _COMPONENT_CITATIONS.clear()
                _COMPONENT_MANIFEST_ITEMS.clear()
                _COMPONENT_DAMAGED_RUNS.clear()
                _COMPONENT_UNVERIFIED_CACHES.clear()
                _COMPONENT_UNSEALED_SCANS.clear()
            s_memo.clear()
            m_memo.clear()
            r_memo.clear()
            for path in files.values():
                path.rename(path.with_name(f"{run}.{_sha256(path.read_bytes())[:12]}.damaged"))  # outside *.jsonl*
    return sorted(preserved)


def volume_components_usage(root: str | Path) -> dict[str, Any]:
    """Every stored copy under the market data root: run files and cached bundles.

    OSError when the listing is incomplete: a partial count must not pass for room left.
    """
    root = Path(root)
    partitions = volume_component_partitions(root)
    bundles = volume_component_bundles(root)
    leftovers = volume_component_leftovers(root)
    total = sum(tree_size(p) for p in (*partitions, *bundles, *leftovers))
    total += sum(p.stat().st_size for pattern in ("volume-components-deferred-*", ".volume-components-deferred-*")
                 for p in _listed(root, pattern, strict=True))
    partitions += [p for p in leftovers if p.parent.name == VOLUME_COMPONENT_DATASET]
    bundles += [p for p in leftovers if p.parent.name.startswith("date=")]
    run_files = sum(1 for p in partitions for f in p.iterdir() if f.is_file())
    full = (total + VOLUME_COMPONENTS_BUNDLE_RESERVE_BYTES > VOLUME_COMPONENTS_MAX_BYTES
            or run_files + 2 > VOLUME_COMPONENTS_MAX_RUN_FILES or len(bundles) >= VOLUME_COMPONENTS_MAX_BUNDLES)
    return {"total_bytes": total, "run_files": run_files, "bundles": len(bundles), "capacity_full": full}


def _bundle_trade_date(entry: Mapping[str, Any], items: Sequence[Mapping[str, Any]] = ()) -> str:
    """Session identity comes from row dates, never the bundle's fetch directory."""
    days = {str(row.get("trade_date") or "") for row in items}
    declared = str(entry.get("trade_date") or "")
    if "" in days or (not days and not declared):
        raise SourceEvidenceError("price-history bundle requires row trade_date")
    day = max(days) if days else declared
    if declared and declared != day:
        raise SourceEvidenceError("collector trade_date disagrees with rows")
    try:
        for value in days:
            date.fromisoformat(value)
        return date.fromisoformat(day).isoformat()
    except ValueError as exc:
        raise SourceEvidenceError("price-history bundle has invalid trade_date") from exc


_SAFE_COMPONENT_RUN_ID_RE = re.compile(r"\Avolume-components-[A-Za-z0-9._-]+\Z")
_COMPONENT_DAILY_RUN_ID_RE = re.compile(r"\Avolume-components-(\d{4}-\d{2}-\d{2})\Z")


def _is_valid_component_run_id(run_id: Any) -> bool:
    return (
        isinstance(run_id, str)
        and bool(_SAFE_COMPONENT_RUN_ID_RE.fullmatch(run_id))
        and ".." not in run_id
        and len(run_id) <= VOLUME_COMPONENTS_RUN_ID_MAX_LEN
    )


def _raw_run_id(entry: Mapping[str, Any]) -> str:
    raw = entry.get("run_id")
    return raw if isinstance(raw, str) else str(raw or "")


def _is_component_run_id_candidate(run_id: Any) -> bool:
    if not isinstance(run_id, str):
        return False
    return run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX) or run_id.lstrip().startswith(VOLUME_COMPONENT_RUN_PREFIX)


def _cursor_key(finished_at: datetime, run_id: str) -> str:
    return f"{_iso(finished_at)}#{run_id}"


def _parse_component_cursor(key: Any) -> datetime:
    if not isinstance(key, str):
        raise ValueError("deferred cursor must be a string")
    ts, sep, run_id = key.partition("#")
    if not sep or not _is_valid_component_run_id(run_id):
        raise ValueError(f"deferred cursor has invalid component run_id: {key!r}")
    parsed = _utc(ts, "deferred finished_at")
    if key != _cursor_key(parsed, run_id):
        raise ValueError(f"deferred cursor is not canonical: {key!r}")
    return parsed


_PARTIAL_CURSOR_MARK = "|items="


def _split_cursor(cursor: str | None) -> tuple[str | None, int]:
    """Split ``<key>|items=<n>`` (a bundle partially consumed under the output cap)."""
    if not cursor or _PARTIAL_CURSOR_MARK not in cursor:
        return cursor, 0
    base, _, raw_n = cursor.rpartition(_PARTIAL_CURSOR_MARK)
    try:
        n = int(raw_n)
    except ValueError as exc:
        raise SourceEvidenceError(f"collector cursor has an invalid partial item offset: {cursor!r}") from exc
    if n < 0 or not base:
        raise SourceEvidenceError(f"collector cursor has an invalid partial item offset: {cursor!r}")
    return base, n


def _safe_raw_path(raw_path: str) -> str:
    p = PurePosixPath(str(raw_path))
    if p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] != "raw" or len(p.parts) != 2:
        raise SourceEvidenceError(f"collector bundle raw_path must be raw/<sha256>.<ext>: {raw_path!r}")
    return p.as_posix()


def _loads(data: bytes, what: str) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SourceEvidenceError(f"collector bundle {what} is not valid JSON") from exc


def _read_whole_file(transport: BundleTransport, path: str, *, max_bytes: int) -> bytes:
    """Read one bundle file within its stated bound; an oversized file fails with a readable reason."""
    try:
        data = transport.read(path, max_bytes=max_bytes)
    except PayloadTooLarge as exc:
        size = exc.size if exc.size is not None else max_bytes
        shown = f"{size} bytes" if exc.size_is_exact else f"more than {size} bytes"
        raise SourceEvidenceError(
            f"collector bundle file {path} is {shown}, above its read bound of {max_bytes} bytes") from exc
    if len(data) > max_bytes:
        raise SourceEvidenceError(
            f"collector bundle file {path} is {len(data)} bytes, above its read bound of {max_bytes} bytes")
    return data


def _reports_malformed(function: Callable[..., Any]) -> Callable[..., Any]:
    """A missing or mistyped bundle field is a source error like any other, never a crash."""
    @wraps(function)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except SourceEvidenceError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            raise SourceEvidenceError(f"collector bundle is malformed: {exc!r}") from exc
    return guarded


@_reports_malformed
def _add_component_report_row(reports: dict, record: Mapping[str, Any], fetched_at: Any) -> None:
    """Rows of one session's report must come from one response and fit inside its total.

    One response arrived once, so its rows also state one ``fetched_at``.

    ``record`` already passed ``_component_report_proven``. A subset of a report is legitimate.
    """
    day, category = record["trade_date"], record["category"]
    fields, volume_field = _COMPONENT_REPORT_COLUMNS[category]
    proof = [record["response_sha256"], record["report_total_row"],
             _component_utc(fetched_at, f"{day} {category} fetched_at")]
    held = reports.setdefault((day, category), [proof, 0])
    if held[0] != proof:
        raise SourceEvidenceError(
            f"collector bundle rows of the {day} {category} report state different responses or totals "
            "(or arrival times)")
    held[1] += record["volume"]
    if held[1] > Decimal(str(proof[1][fields.index(volume_field)]).strip().replace(",", "")):
        raise SourceEvidenceError(
            f"collector bundle rows of the {day} {category} report add up to more than its total")


@_reports_malformed
def _component_reports_proven(transport: BundleTransport, bundle: VerifiedBundle, *,
                              check_row: Callable[[Mapping[str, Any]], Any],
                              deadline: float | None, raw_read_concurrency: int) -> bool:
    """Judge every row of a components bundle together before any of them is stored.

    A symbol filter or a page cap never hides a row that contradicts an admitted one. False when the
    read budget ran out first; a later pull goes on from the rows proven so far (in this process).
    """
    key = _sha256(json.dumps([dict(bundle.manifest), list(bundle.items)], sort_keys=True).encode())
    with _COMPONENT_LOCK:
        done, held = _COMPONENT_REPORT_PROGRESS.get(key, (0, {}))
    reports = {report: list(value) for report, value in held.items()}
    rest = bundle.items[done:]
    if rest:
        window = _verify_raw_window(transport, replace(bundle, items=rest), item_window=None,
                                    deadline=deadline, raw_read_concurrency=raw_read_concurrency)
        rest = rest[:window.verified_through]
        for row in rest:
            check_row(row)  # governed provenance, also of rows a filter or a page would leave out
            sha = str(bundle.manifest_items[str(row["id"])]["content_sha256"]).strip().lower()
            _add_component_report_row(reports, _loads(window.raw_bytes[sha], f"raw record of {row['id']}"),
                                      row.get("fetched_at"))
    done += len(rest)
    with _COMPONENT_LOCK:
        _COMPONENT_REPORT_PROGRESS[key] = (done, reports)
        _COMPONENT_REPORT_PROGRESS.move_to_end(key)
        while len(_COMPONENT_REPORT_PROGRESS) > _COMPONENT_REPORT_PROGRESS_ENTRIES:
            _COMPONENT_REPORT_PROGRESS.popitem(last=False)
    return done == len(bundle.items)


def verify_bundle(
    transport: BundleTransport,
    *,
    expected_source_id: str,
    entry: Mapping[str, Any],
    item_window: tuple[int, int] | None = None,
    deadline: float | None = None,
    priority_codes: Collection[str] = (),
    raw_read_concurrency: int = 1,
) -> VerifiedBundle:
    """Fetch and verify one bundle; raises on any mismatch, returns nothing partial.

    ``item_window`` (start, stop over items.jsonl rows) bounds per-pull transport work:
    manifest, items.jsonl, id coverage and bundle_sha256 (declared hashes) are always
    verified, but raw files are fetched and hash/size checked only for the windowed rows.
    Rows outside the window are verified when a later pull's window reaches them.

    ``priority_codes`` (instrument codes such as ``2330``) reorder ``items``/the window so the
    rows whose item id ends in ``-<code>`` come first (stable, otherwise manifest order); every
    raw file is still fetched and hash/size verified, only the order of verification changes.

    ``deadline`` (monotonic seconds) is a whole-operation read budget: once it passes, no
    further raw file is fetched (at least one is always read so every pull progresses) and
    ``verified_through`` records how far verification got. Nothing is skipped or assumed.

    ``raw_read_concurrency`` overlaps a bounded batch (four for newest closes,
    sixteen for historical market sweeps). Every reader shares the operation context/deadline and joins
    before return; a timeout can retain only an ordered verified prefix.
    """

    if deadline is None:
        deadline = _OP_DEADLINE.get()
    raw_run_id = _raw_run_id(entry)
    if _is_component_run_id_candidate(raw_run_id) and not _is_valid_component_run_id(raw_run_id):
        raise SourceEvidenceError(f"collector bundle component run_id is invalid: {raw_run_id!r}")
    source_id = str(entry.get("source_id") or "").strip()
    date = str(entry.get("date") or "").strip()
    run_id = str(entry.get("run_id") or "").strip()
    if not (source_id and date and run_id) or any("/" in x or ".." in x for x in (source_id, date, run_id)):
        raise SourceEvidenceError(f"collector bundle index entry is malformed: {dict(entry)!r}")
    base = f"bundles/{source_id}/{date}/{run_id}"
    manifest_bytes = _read_whole_file(transport, f"{base}/manifest.json", max_bytes=MAX_MANIFEST_BYTES)
    manifest = _loads(manifest_bytes, "manifest.json")
    if not isinstance(manifest, dict):
        raise SourceEvidenceError("collector bundle manifest must be an object")

    if str(manifest.get("source_id") or "") != expected_source_id or source_id != expected_source_id:
        raise SourceEvidenceError(
            f"collector bundle source_id mismatch: manifest={manifest.get('source_id')!r} "
            f"index={source_id!r} expected={expected_source_id!r}"
        )
    if str(manifest.get("run_id") or "") != run_id:
        raise SourceEvidenceError("collector bundle run_id does not match its index entry")
    if str(manifest.get("schema_version") or "") not in SUPPORTED_BUNDLE_SCHEMA_VERSIONS:
        raise SourceEvidenceError(f"collector bundle schema_version is not supported: {manifest.get('schema_version')!r}")
    status = str(manifest.get("status") or "")
    if status not in BUNDLE_STATUSES:
        raise SourceEvidenceError(f"collector bundle status must be one of {sorted(BUNDLE_STATUSES)}: {status!r}")
    if "status" in entry and entry["status"] != status:
        raise SourceEvidenceError("collector bundle status does not match its index entry")
    finished_at = _utc(manifest.get("finished_at"), "finished_at")
    if finished_at != _utc(entry.get("finished_at"), "index finished_at"):
        raise SourceEvidenceError("collector bundle finished_at does not match its index entry")
    started_at = _utc(manifest.get("started_at"), "started_at")
    for required in ("terms_ref", "robots_decision", "collector_version", "fetch_policy_hash"):
        if not str(manifest.get(required) or "").strip():
            raise SourceEvidenceError(f"collector bundle manifest.{required} is required")

    manifest_items_raw = manifest.get("items")
    if not isinstance(manifest_items_raw, list):
        raise SourceEvidenceError("collector bundle manifest.items must be a list")
    manifest_items: dict[str, Mapping[str, Any]] = {}
    for item in manifest_items_raw:
        item_id = str(item.get("item_id") or "").strip() if isinstance(item, dict) else ""
        if not item_id or item_id in manifest_items:
            raise SourceEvidenceError("collector bundle manifest.items need unique item_id values")
        manifest_items[item_id] = item
    if run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX):
        if not _is_valid_component_run_id(run_id):
            raise SourceEvidenceError(f"collector bundle component run_id is invalid: {run_id!r}")
        if status != "complete":
            raise SourceEvidenceError(
                f"collector bundle volume components must have status 'complete', got {status!r}"
            )
        bundle_date = _canonical_iso_date(entry.get("date"), "index date")
        finished_at = _component_utc(manifest.get("finished_at"), "finished_at")
        index_finished_at = _component_utc(entry.get("finished_at"), "index finished_at")
        if finished_at != index_finished_at:
            raise SourceEvidenceError("collector bundle finished_at does not match its index entry")
        started_at = _component_utc(manifest.get("started_at"), "started_at")
        if finished_at < started_at:
            raise SourceEvidenceError(
                f"collector bundle finished_at ({manifest.get('finished_at')!r}) is earlier than "
                f"started_at ({manifest.get('started_at')!r})"
            )
        if finished_at.date().isoformat() != bundle_date:
            raise SourceEvidenceError(
                f"collector bundle finished_at UTC date ({finished_at.date().isoformat()}) != "
                f"directory date ({bundle_date})"
            )
        daily_match = _COMPONENT_DAILY_RUN_ID_RE.fullmatch(run_id)
        expected_daily_date = daily_match.group(1) if daily_match is not None else None
        if expected_daily_date is not None and bundle_date != expected_daily_date:
            raise SourceEvidenceError(
                f"collector bundle daily run_id date ({expected_daily_date}) != directory date ({bundle_date})"
            )
        if not manifest_items:
            raise SourceEvidenceError("collector bundle volume components manifest.items must not be empty")
        # These fields are also used without reading the raw file (capacity, cache completion).
        for item_id, item in manifest_items.items():
            size = item.get("bytes")  # required: room for a missing size must not be reserved as zero
            if not (isinstance(item.get("content_sha256"), str) and isinstance(item.get("raw_path"), str)
                    and type(size) is int and size > 0):
                raise SourceEvidenceError(f"collector bundle manifest item is malformed: {item_id}")
            if type(item.get("http_status")) is not int or item.get("http_status") != 200:
                raise SourceEvidenceError(f"collector bundle manifest item http_status must be 200: {item_id}")
            item_url = item.get("url")
            if not isinstance(item_url, str) or not item_url.strip():
                raise SourceEvidenceError(f"collector bundle manifest item url must be non-empty: {item_id}")
            _safe_raw_path(item["raw_path"])

    if compute_bundle_sha256([str(i["content_sha256"]).lower() for i in manifest_items.values()]) != str(
        manifest.get("bundle_sha256") or ""
    ).lower():
        raise SourceEvidenceError("collector bundle bundle_sha256 mismatch")
    if entry.get("bundle_sha256") and str(entry["bundle_sha256"]).lower() != str(manifest["bundle_sha256"]).lower():
        raise SourceEvidenceError("collector index bundle_sha256 mismatch")

    items_bytes = _read_whole_file(transport, f"{base}/items.jsonl", max_bytes=MAX_ITEMS_JSONL_BYTES)
    if "items_sha256" in manifest and str(manifest["items_sha256"]) != _sha256(items_bytes):
        raise SourceEvidenceError("collector bundle items_sha256 mismatch")
    source_bytes = len(manifest_bytes) + len(items_bytes)
    items: list[Mapping[str, Any]] = []
    for line in items_bytes.splitlines():
        if line.strip():
            row = _loads(line, "items.jsonl line")
            if not isinstance(row, dict):
                raise SourceEvidenceError("collector bundle items.jsonl lines must be objects")
            items.append(row)
    item_ids = [str(row.get("id") or "").strip() for row in items]
    if sorted(item_ids) != sorted(manifest_items) or len(set(item_ids)) != len(item_ids):
        raise SourceEvidenceError("collector bundle items.jsonl ids do not match manifest.items")
    if run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX):
        daily_match = _COMPONENT_DAILY_RUN_ID_RE.fullmatch(run_id)
        expected_daily_date = daily_match.group(1) if daily_match is not None else None
        # The id names the report row, so an altered row cannot drop out of the symbol filter unseen.
        for row in items:
            item_id = str(row["id"])
            if row.get("dataset") != VOLUME_COMPONENT_DATASET:
                raise SourceEvidenceError(f"collector bundle row of a volume components run has another dataset: {item_id}")
            trade_date = _canonical_iso_date(row.get("trade_date"), f"item {item_id} trade_date")
            if row.get("date") != trade_date:
                raise SourceEvidenceError(f"collector bundle item {item_id} date differs from trade_date")
            if expected_daily_date is not None and trade_date != expected_daily_date:
                raise SourceEvidenceError(
                    f"collector bundle item {item_id} trade_date ({trade_date}) != daily run_id date ({expected_daily_date})"
                )
            if item_id != f"twse-volume-component-{trade_date}-{row.get('symbol')}-{row.get('category')}":
                raise SourceEvidenceError(f"collector bundle row differs from its item id: {item_id}")
            if row.get("url") != manifest_items[item_id].get("url"):
                raise SourceEvidenceError(f"collector bundle item {item_id} url differs from manifest item")
            row_fetched = _component_utc(row.get("fetched_at"), f"item {item_id} fetched_at")
            if not started_at <= row_fetched <= finished_at:
                raise SourceEvidenceError(
                    f"collector bundle item {item_id} fetched_at is outside the run's started_at..finished_at"
                )
            if row.get("published_at") is not None:
                row_pub = _component_utc(row.get("published_at"), f"item {item_id} published_at")
                if row_pub > row_fetched:
                    raise SourceEvidenceError(
                        f"collector bundle item {item_id} published_at is after fetched_at"
                    )

    if priority_codes:
        codes = {str(c).strip().upper() for c in priority_codes if str(c).strip()}
        first = [
            r for r in items
            if str(r.get("id") or "").rsplit("-", 1)[-1].upper() in codes
            or str(r.get("symbol") or "").strip().upper() in codes
        ]
        if first:
            lead = {id(r) for r in first}
            items = first + [r for r in items if id(r) not in lead]
            item_ids = [str(row.get("id") or "").strip() for row in items]

    bundle = VerifiedBundle(source_id, date, run_id, finished_at, manifest, tuple(items), manifest_items,
                            {}, _cursor_key(finished_at, run_id), source_bytes=source_bytes)
    return _verify_raw_window(transport, bundle, item_window=item_window, deadline=deadline,
                              raw_read_concurrency=raw_read_concurrency)


@_reports_malformed
def _verify_raw_window(transport: BundleTransport, bundle: VerifiedBundle, *,
                       item_window: tuple[int, int] | None, deadline: float | None,
                       raw_read_concurrency: int) -> VerifiedBundle:
    item_ids = [str(row["id"]) for row in bundle.items]
    wanted_ids = item_ids if item_window is None else item_ids[max(item_window[0], 0):max(item_window[1], 0)]
    raw_bytes: dict[str, bytes] = {}
    verified_through: int | None = None
    window_start = max(item_window[0], 0) if item_window is not None else 0
    base = f"bundles/{bundle.source_id}/{bundle.date}/{bundle.run_id}"
    manifest_items = bundle.manifest_items
    component_rows = ({str(row["id"]): row for row in bundle.items}
                      if bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX) else {})
    def read_verified(item_id: str) -> tuple[str, bytes]:
        item = manifest_items[item_id]
        declared = str(item.get("content_sha256") or "").strip().lower()
        raw_path = _safe_raw_path(str(item.get("raw_path") or ""))
        data = transport.read(f"{base}/{raw_path}", max_bytes=MAX_RAW_BYTES)
        actual = _sha256(data)
        if declared != actual:
            raise SourceEvidenceError(f"collector bundle raw hash mismatch for item {item_id}: declared={declared} actual={actual}")
        if "bytes" in item and int(item["bytes"]) != len(data):
            raise SourceEvidenceError(f"collector bundle raw size mismatch for item {item_id}")
        row = component_rows.get(item_id)
        if row is not None:
            record, absent = _loads(data, f"raw record of {item_id}"), object()
            if (not isinstance(record, dict) or row.get("url") != item.get("url")
                    or any(type(record.get(key)) is not (int if key == "volume" else str)
                           for key in _COMPONENT_CONSISTENCY_KEYS)
                    or not all(isinstance(record.get(key), list) for key in _COMPONENT_RAW_ONLY_KEYS)
                    or any(type(row.get(key, absent)) is not type(value) or row.get(key, absent) != value
                           for key, value in record.items() if key not in _COMPONENT_RAW_ONLY_KEYS)):
                raise SourceEvidenceError(f"collector bundle row differs from its raw response: {item_id}")
            if not _component_report_proven(record):
                raise SourceEvidenceError(f"collector bundle raw response does not prove its volume: {item_id}")
        return actual, data

    width = max(1, min(raw_read_concurrency, HISTORY_RAW_READ_CONCURRENCY))
    keepalive: GuardedKeepAliveClient | None = None
    token = None
    if isinstance(transport, HttpBundleTransport) and wanted_ids:
        width = max(1, min(width, COLLECTOR_RAW_READ_CONNECTIONS_PER_PULL))
        keepalive = GuardedKeepAliveClient(
            transport.host, caller="source_ingest.collector_bundle", max_connections=width,
            timeout=transport.timeout_seconds)
        token = _KEEPALIVE_CLIENT.set(keepalive)
    verified_through = None
    try:
        verified_through = _read_window(transport, read_verified, wanted_ids, width, deadline, window_start, raw_bytes)
    finally:
        if token is not None:
            _KEEPALIVE_CLIENT.reset(token)
        if keepalive is not None:
            keepalive.close()
    return replace(bundle, raw_bytes=raw_bytes, verified_through=verified_through)


def _without_rejected_raw(bundle: VerifiedBundle) -> VerifiedBundle:
    """Drop verified raw bytes that only rejected items reference (rejected raw is never stored)."""
    def sha(item_id: str) -> str:
        return str(bundle.manifest_items[item_id].get("content_sha256") or "").strip().lower()
    kept = {sha(str(row["id"]).strip()) for row in bundle.items if str(row["id"]).strip() not in bundle.rejected_ids}
    dropped = {sha(item_id) for item_id in bundle.rejected_ids} - kept
    return replace(bundle, raw_bytes={k: v for k, v in bundle.raw_bytes.items() if k not in dropped})


def _read_window(transport, read_verified, wanted_ids, width, deadline, window_start, raw_bytes):
    verified_through = None
    # A separate context per worker preserves the *same* operation deadline and
    # egress policy. Never acknowledge out of order or discard a genuine failure
    # from a later parallel read merely because an earlier read timed out.
    with (ThreadPoolExecutor(max_workers=width) if width > 1 else nullcontext()) as readers:
        for offset in range(0, len(wanted_ids), width):
            if deadline is not None and offset > 0 and time.monotonic() >= deadline:
                verified_through = window_start + offset
                break
            group = wanted_ids[offset:offset + width]
            futures = ([readers.submit(copy_context().run, read_verified, item_id) for item_id in group]
                       if readers is not None else [None])
            outcomes: list[tuple[str, bytes] | TimeoutError] = []
            for future in futures:
                try:
                    outcomes.append(future.result() if future is not None else read_verified(group[0]))
                except TimeoutError as exc:
                    outcomes.append(exc)
            for index, outcome in enumerate(outcomes):
                if isinstance(outcome, TimeoutError):
                    # Only a contiguous verified prefix can survive a deadline cut.
                    # The missing item and any later prefetched items replay next pull.
                    if offset + index > 0 and deadline is not None and time.monotonic() >= deadline:
                        verified_through = window_start + offset + index
                        break
                    raise outcome
                actual, data = outcome
                raw_bytes[actual] = data
            if verified_through is not None:
                break
    return verified_through


def _is_complete_price_run(bundle: VerifiedBundle | None, source_id: str) -> bool:
    return (bundle is not None and bundle.source_id == source_id and bundle.status == "complete"
            and not bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX))


def observed_from_collector_status(
    status_doc: Mapping[str, Any] | None,
    *,
    source_id: str,
    cursor: str | None,
    cadence_seconds: int | None = None,
    now: datetime | None = None,
    verified_bundle: VerifiedBundle | None = None,
    delivery_complete: bool = False,
    host_run_bundle: VerifiedBundle | None = None,
) -> dict[str, Any]:
    """Project the host ``status.json`` + our cursor into health fields.

    Returns ``{"health_state", "reasons", "freshness", "last_run"}`` for
    ``SourceObservedState``. ``degraded`` when the source is paused/failing on
    the host, the newest bundle is older than twice its cadence, or our cursor
    lags the host's newest bundle by more than seven days.
    Producer ``complete`` additionally requires the verified latest bundle,
    full delivery coverage, matching run/time/cursor and a known fresh cadence.
    The cursor is matched against ``verified_bundle`` (the newest consumed
    bundle); run and time against the bundle of the run ``status.json`` names,
    which is ``host_run_bundle`` when a volume-components run published later.
    """

    now = now or datetime.now(timezone.utc)
    reasons: list[str] = []
    entry: Mapping[str, Any] = {}
    sources = (status_doc or {}).get("sources") if isinstance(status_doc, Mapping) else None
    if isinstance(sources, Mapping):
        entry = sources.get(source_id) or {}
    elif isinstance(sources, list):
        entry = next((s for s in sources if isinstance(s, Mapping) and s.get("source_id") == source_id), {})
    if not isinstance(entry, Mapping):
        raise SourceEvidenceError("collector status source entry must be an object")
    if not entry:
        reasons.append("collector_status_missing_source")

    host_status = str(entry.get("status") or "")
    if host_status in {"paused", "failed", "failing", "unavailable"}:
        reasons.append(f"collector_source_{host_status}" + (f":{entry.get('paused_reason')}" if entry.get("paused_reason") else ""))
    elif host_status not in {"ok", "healthy", "complete"}:
        reasons.append(f"collector_source_status_unverified:{host_status or 'missing'}")

    last_run_at = None
    if entry.get("last_run_at"):
        last_run_at = _utc(entry["last_run_at"], "status.last_run_at")
    else:
        reasons.append("collector_last_run_missing")
    cadence = int(cadence_seconds or entry.get("cadence_seconds") or 0)
    if last_run_at and cadence and now - last_run_at > timedelta(seconds=2 * cadence):
        reasons.append("newest_bundle_older_than_twice_cadence")

    named = verified_bundle
    if verified_bundle is not None and verified_bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX):
        named = host_run_bundle
        if not _is_complete_price_run(named, source_id):
            reasons.append("collector_price_bundle_unverified")
            named = None

    if host_status == "complete":
        # BundleWriter publishes completion of one exact run, not a blanket
        # health assertion. A status-only observation has no verified delivery.
        if (verified_bundle is None or verified_bundle.source_id != source_id
                or verified_bundle.status != "complete" or not delivery_complete
                or cursor != verified_bundle.cursor):
            reasons.append("collector_complete_boundary_unverified")
        if named is not None:
            if last_run_at != named.finished_at:
                reasons.append("collector_complete_time_mismatch")
            if entry.get("last_run_id") != named.run_id:
                reasons.append("collector_complete_run_mismatch")
        if cadence <= 0:
            reasons.append("collector_complete_cadence_missing")
        if last_run_at and last_run_at > now:
            reasons.append("collector_last_run_in_future")
        if entry.get("paused_reason"):
            reasons.append(f"collector_source_paused:{entry['paused_reason']}")

    lag_days: float | None = None
    cursor_at = None
    if cursor:
        cursor_at = _utc(cursor.split("#", 1)[0], "cursor")
    if cursor_at and last_run_at:
        lag_days = max((last_run_at - cursor_at).total_seconds(), 0.0) / 86400
        if lag_days > CURSOR_LAG_DEGRADED_DAYS:
            reasons.append("cursor_lag_over_7_days")
    elif cursor_at is None and last_run_at and now - last_run_at > timedelta(days=CURSOR_LAG_DEGRADED_DAYS):
        reasons.append("cursor_lag_over_7_days")

    return {
        "health_state": "degraded" if reasons else "healthy",
        "reasons": tuple(reasons),
        "freshness": {
            "collector_last_run_at": _iso(last_run_at) if last_run_at else None,
            "cursor": cursor,
            "cursor_lag_days": round(lag_days, 3) if lag_days is not None else None,
            "cadence_seconds": cadence or None,
        },
        "last_run": {"collector_status": host_status or None, "paused_reason": entry.get("paused_reason")},
    }


_MISSING_SOURCE_ENTRY = object()


def source_offering(
    status_doc: Mapping[str, Any] | None,
    source_id: str,
    *,
    has_consumed: bool = True,
) -> dict[str, Any]:
    """Additive host admission. Legacy status without offered retains its old behaviour.

    When ``status_doc`` was read successfully (a mapping with a valid ``sources``
    collection), has no entry for ``source_id``, and the connector has never
    consumed a collector bundle (``has_consumed=False``), return ``offered: False``
    with reason ``collector_source_not_installed`` so the scheduler skips it
    without minting failed runs or DLQ rows before the host installs the source.
    Unreadable/malformed status documents, previously consumed connectors, and
    present entries without a boolean ``offered`` field stay fail-closed.
    """
    if not isinstance(status_doc, Mapping) or "sources" not in status_doc:
        return {"offered": None, "reason": "collector_offering_unverified"}
    sources = status_doc.get("sources")
    source_key = str(source_id or "").strip()
    if isinstance(sources, list):
        entry: Any = next(
            (s for s in sources if isinstance(s, Mapping) and s.get("source_id") == source_key),
            _MISSING_SOURCE_ENTRY,
        )
        valid_sources = all(isinstance(s, Mapping) for s in sources)
    elif isinstance(sources, Mapping):
        entry = sources.get(source_key, _MISSING_SOURCE_ENTRY)
        valid_sources = all(isinstance(v, Mapping) for v in sources.values())
    else:
        return {"offered": None, "reason": "collector_offering_unverified"}
    if entry is _MISSING_SOURCE_ENTRY:
        if source_key and valid_sources and not has_consumed:
            return {"offered": False, "reason": "collector_source_not_installed"}
        return {"offered": None, "reason": "collector_offering_unverified"}
    if not isinstance(entry, Mapping) or not isinstance(entry.get("offered"), bool):
        return {"offered": None, "reason": "collector_offering_unverified"}
    state = str(entry.get("status") or "")
    reason = str(entry.get("paused_reason") or entry.get("reason") or "").strip()
    if state in {"paused", "partial"} and reason:
        # This is producer availability, never a successful empty delivery. Keep
        # it in the existing snapshot, rather than minting a failed run/DLQ on
        # every due tick. A later host state change re-admits the source.
        return {"offered": False, "reason": reason, "collector_status": state}
    return {"offered": entry["offered"], "reason": entry.get("offered_reason")}


@dataclass(frozen=True)
class CollectorBundleAdapter:
    """Pull, verify and map collector bundles for one collector source."""

    connector_id: str
    source_id: str = ""
    source_type: str = "news"
    platform: str | None = None
    publisher: str | None = None
    trust_score: float = 0.3
    attribution_required: bool = False
    license_scope: str = "collector_public_web"
    cadence_seconds: int = 86400
    dataset: str = "collector_bundle_items"
    host: str | None = None
    raw_root: str | None = None
    max_records: int = 500
    # Whole-pull raw read budget, kept below the controller's per-request timeout; the
    # remainder stays pending behind a partial cursor. None disables the budget.
    read_budget_seconds: float | None = COLLECTOR_REQUEST_READ_BUDGET_SECONDS
    history_raw_read_concurrency: int = HISTORY_RAW_READ_CONCURRENCY
    transport: BundleTransport | None = None
    # Venue-qualified instruments (e.g. ``2330.TWSE``) that bare social symbols may resolve to,
    # in addition to the symbols that have stored daily bars under the storage roots.
    known_instruments: tuple[str, ...] = ()
    # Extra provider-series mappings: (provider_series_id, dataset, field, source, period_kind).
    macro_series_map: tuple[tuple[str, str, str, str, str], ...] = ()
    # Injectable clock for ingest-time stamping (tests, replays); defaults to UTC now.
    clock: Callable[[], datetime] | None = None

    def __post_init__(self) -> None:
        if self.source_type not in COLLECTOR_SOURCE_TYPES:
            raise SourceEvidenceError(f"collector source_type must be one of {sorted(COLLECTOR_SOURCE_TYPES)}")
        if not (self.source_id or "").strip():
            raise SourceEvidenceError("collector source_id is required")

    # -- SourceConnectorProvider ------------------------------------------------
    def connector(self) -> SourceConnector:
        return SourceConnector(
            connector_id=self.connector_id,
            source_type=SourceType(self.source_type),
            provider=f"collector:{self.source_id}",
            license_scope=self.license_scope,
            auth_type=AuthType.NONE,
            supported_modes=(ConnectorMode.BATCH,),
            auth_policy=AuthPolicy(auth_type=AuthType.NONE, secret_ref=f"env://{COLLECTOR_BUNDLE_TOKEN_ENV}"),
            license_policy=LicensePolicy(
                license_scope=self.license_scope,
                allowed_use=("research", "search_index", "experiment"),
                attribution_required=self.attribution_required,
                redistribution_allowed=False,
                policy_ref=f"collector-terms://{self.source_id}",
            ),
            rate_limit_policy=RateLimitPolicy(requests_per_minute=30, burst=5, concurrency=1,
                                              policy_ref="source-ingest://policy/collector-bundle-pull-v1"),
            source_metadata=SourceMetadata(display_name=f"Collector {self.source_id}", owner="collector-host",
                                           tags=("collector", self.source_type, "research_only")),
            metadata={
                "source_class": self.source_type,
                "entitlement_tags": [f"{self.source_type}-research"],
                "access_scope": ["research"],
                "allowed_use": ["research", "search_index", "experiment"],
                "allowed_host_patterns": [self.host or collector_host()],
                **self._feature_routing(),
                "redistribution_allowed": False,
                "governance": {"direct_execution_allowed": False, "canonical_sink": "SourceRecord/EvidenceBundle"},
            },
        )

    def _feature_routing(self) -> dict[str, Any]:
        """Derived governed feature dataset routing; raw items stay a raw-only dataset."""
        derived = (
            TW_MACRO_SERIES_DATASET
            if self.dataset == TW_MACRO_SERIES_DATASET or self.source_type == "macro"
            else TW_COMMUNITY_DAILY_DATASET
            if self.dataset == TW_COMMUNITY_DAILY_DATASET or self.source_type == "social"
            else None
        )
        if derived is None:
            return {}
        original = [self.dataset if self.dataset != derived else "collector_bundle_items"]
        return {
            "normalized_datasets": [derived, *original],
            "feature_targets": [derived],
            "raw_only_datasets": original,
            "storage_targets": [f"normalized/{derived}"],
        }

    def fetch_config(self) -> Mapping[str, Any]:
        return {
            "mode": "provider_owned_adapter",
            "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
            "adapter_config": {"source_id": self.source_id, "max_records": self.max_records},
            "request": {},
            "next_watermark": None,
            "max_records": self.max_records,
        }

    # -- pull ------------------------------------------------------------------
    def _transport(self) -> BundleTransport:
        return self.transport or HttpBundleTransport(host=self.host or collector_host())

    def read_status(self) -> Mapping[str, Any] | None:
        try:
            doc = _loads(self._transport().read("status.json", max_bytes=MAX_JSON_BYTES), "status.json")
        except SourceEvidenceError:
            raise
        except Exception:  # transport failure: health shows missing status, pull proceeds to its own error
            return None
        return doc if isinstance(doc, dict) else None

    def pull(
        self,
        *,
        cursor: str | None = None,
        trace_id: str = "",
        max_records: int | None = None,
        priority_symbols: Sequence[str] = (),
    ) -> CollectorPullResult:
        """Cursor-ordered pull; price-history sources deliver the newest trading day first.

        The cursor sweep is oldest-first, so a two-year backfill would hold the newest close
        behind hundreds of older per-date bundles. For ``tw_price_daily`` the newest-trade-date
        bundle is verified and returned ahead of the sweep (its key is persisted separately), and
        the cursor sweep continues with whatever output cap remains. Replays are idempotent.
        """

        with operation_deadline(self.read_budget_seconds):
            return self._pull_bounded(
                cursor=cursor, trace_id=trace_id, max_records=max_records, priority_symbols=priority_symbols
            )

    def _pull_bounded(
        self,
        *,
        cursor: str | None = None,
        trace_id: str = "",
        max_records: int | None = None,
        priority_symbols: Sequence[str] = (),
    ) -> CollectorPullResult:
        total_cap = self.max_records if max_records is None else max(min(self.max_records, int(max_records)), 0)
        priority = self._pull_priority_latest(
            cursor, trace_id=trace_id, total_cap=total_cap, held=_held_codes(priority_symbols)
        )
        if priority is None:
            return self._release_undeliverable(
                self._pull_ordered(cursor=cursor, trace_id=trace_id, max_records=max_records))
        records, key, paused, delivered, done, held, trade_date, delivered_items = priority
        remaining = total_cap - len(records)
        op_deadline = _OP_DEADLINE.get()
        base = None
        if done and remaining > 0 and not (records and op_deadline is not None and time.monotonic() >= op_deadline):
            try:
                base = self._pull_ordered(cursor=cursor, trace_id=trace_id, max_records=remaining,
                                          priority_state={"trade_date": trade_date, "key": key, "items": delivered_items})
            except TimeoutError:
                # The shared deadline cut the ordered sweep before any of its rows verified:
                # keep the already verified priority prefix; ordered work stays pending.
                if not records or op_deadline is None or time.monotonic() < op_deadline:
                    raise
        if base is None:
            base = CollectorPullResult(
                records=(), next_cursor=cursor, bundle_count=0, complete=False,
                observed=observed_from_collector_status(
                    self.read_status(), source_id=self.source_id, cursor=cursor, cadence_seconds=self._health_cadence_seconds()
                ),
            )
        seen = {r.source_id for r in records}
        merged = (*records, *(r for r in base.records if r.source_id not in seen))
        result = CollectorPullResult(
            records=merged,
            next_cursor=base.next_cursor,
            bundle_count=base.bundle_count + 1,
            paused_reasons=(*paused, *base.paused_reasons),
            # Newest-session rows still undelivered: the controller may re-pull before the
            # finished-source cadence. Only this pull's own acknowledged outcome carries it.
            observed=({**base.observed, "continuation_pending": True, "newest_session_pending": not done}
                      if merged and (not done or not base.complete) and not paused and not base.paused_reasons
                      else base.observed),
            feature_rejected=base.feature_rejected,
            complete=base.complete,
            no_new_data=not merged and not paused and base.no_new_data,
            priority_key=key,
            priority_delivered=delivered,
            priority_done=done,
            priority_held=held,
            priority_trade_date=trade_date,
            priority_items=delivered_items,
        )
        if _DEFER_ACK.get():
            # Without its delivery: a closure naming ``result``, which holds it, would be a cycle that
            # keeps the store lock of a dropped delivery until the garbage collector runs.
            undelivered = result

            def acknowledge() -> None:
                # The ordered part may have verified a complete persisted
                # boundary. Composing priority rows must retain its native ack;
                # otherwise the next due pull rejects the consumed cursor.
                if base.delivery is not None:
                    base.delivery.acknowledge()
                self.save_resume_cursor(undelivered)

            def release() -> None:
                if base.delivery is not None and base.delivery.release is not None:
                    base.delivery.release()
            result = replace(result, delivery=CollectorDelivery(result.records, acknowledge, release))
        return self._release_undeliverable(result)

    @staticmethod
    def _release_undeliverable(result: CollectorPullResult) -> CollectorPullResult:
        """No rows and no proven empty outcome: the scheduler refuses it and never acknowledges.

        The store lock is given up here, not whenever the dropped delivery is collected.
        """
        if (not result.records and not result.no_new_data and result.delivery is not None
                and result.delivery.release is not None):
            result.delivery.release()
        return result

    def _priority_latest_enabled(self) -> bool:
        # A sub-hourly Pantheon pull cadence (price-history definitions: 30 min) means the newest
        # session must not wait behind the oldest-first backfill sweep; daily cadence keeps the
        # plain cursor order.
        return (
            self.source_type == "market"
            and self.dataset in PRIORITY_LATEST_DATASETS
            and 0 < self.cadence_seconds <= PRIORITY_LATEST_MAX_CADENCE_SECONDS
        )

    def _health_cadence_seconds(self) -> int | None:
        # The Pantheon pull cadence of a price-history source (30 min) is faster than the collector's
        # own run cadence; staleness is judged against the host's cadence from status.json.
        if self.source_type == "market" and self.dataset in PRIORITY_LATEST_DATASETS:
            return None
        return self.cadence_seconds

    def _priority_key_path(self) -> Path:
        return self._raw_root() / "state" / _slug(self.connector_id) / "latest_priority.json"

    def _metadata_scope(self, transport: BundleTransport) -> tuple:
        if isinstance(transport, HttpBundleTransport):
            namespace = (transport.host, transport.token_env,
                         _sha256(os.environ.get(transport.token_env, "").encode()))
        elif isinstance(transport, LocalDirectoryBundleTransport):
            namespace = (str(Path(transport.root_dir).resolve()),)
        else:
            namespace = (id(transport),)
        return (str(self._raw_root().resolve()), self.source_id, namespace)

    def _verified_metadata(self, transport: BundleTransport, entry: Mapping[str, Any],
                           source_id: str | None = None) -> VerifiedBundle:
        """Reuse only fully verified immutable metadata bound to the live index.

        Entries without a digest retain the full-read contract. HTTP authorization
        and local roots isolate cache populations; injected transports are held by
        reference so object-id reuse cannot alias an earlier reader.
        """
        expected = source_id or self.source_id
        digest = str(entry.get("bundle_sha256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return verify_bundle(transport, expected_source_id=expected, entry=entry, item_window=(0, 0))
        scope = self._metadata_scope(transport)
        if expected != self.source_id:
            scope = (*scope[:1], expected, *scope[2:])
        key = (*scope, json.dumps(dict(entry), sort_keys=True, separators=(",", ":")))
        with _METADATA_CACHE_LOCK:
            cached = _METADATA_CACHE.get(key)
            if cached is not None:
                _METADATA_CACHE.move_to_end(key)
                return cached[1]
        bundle = verify_bundle(transport, expected_source_id=expected, entry=entry, item_window=(0, 0))
        size = bundle.source_bytes
        if size <= VERIFIED_METADATA_CACHE_BYTES:
            with _METADATA_CACHE_LOCK:
                # A changed digest/identity for this run supersedes its old entry.
                for old_key, (_, old, _) in list(_METADATA_CACHE.items()):
                    if old_key[:3] == scope and (old.date, old.run_id) == (bundle.date, bundle.run_id):
                        del _METADATA_CACHE[old_key]
                _METADATA_CACHE[key] = (transport, bundle, size)
                while (len(_METADATA_CACHE) > VERIFIED_METADATA_CACHE_ENTRIES
                       or sum(value[2] for value in _METADATA_CACHE.values()) > VERIFIED_METADATA_CACHE_BYTES):
                    victim = next(
                        (
                            k for k, (_, cached, _) in _METADATA_CACHE.items()
                            if k != key and (cached.date, cached.run_id) not in _HISTORY_READING.get(k[:3], set())
                        ),
                        None,
                    )
                    if victim is not None:
                        del _METADATA_CACHE[victim]
                    else:
                        _METADATA_CACHE.popitem(last=False)
        return bundle

    def _verify_ordered_bundle(self, transport: BundleTransport, *, expected_source_id: str,
                               entry: Mapping[str, Any], item_window: tuple[int, int],
                               deadline: float | None = None, raw_read_concurrency: int = 1) -> VerifiedBundle:
        if not self._priority_latest_enabled():
            return verify_bundle(transport, expected_source_id=expected_source_id, entry=entry,
                                 item_window=item_window, deadline=deadline, raw_read_concurrency=raw_read_concurrency)
        bundle = self._verified_metadata(transport, entry, expected_source_id)
        return _verify_raw_window(transport, bundle, item_window=item_window,
                                  deadline=deadline if deadline is not None else _OP_DEADLINE.get(),
                                  raw_read_concurrency=raw_read_concurrency)

    def _load_priority_state(self) -> tuple[str | None, int, bool, tuple[str, ...]]:
        path = self._priority_key_path()
        try:
            doc = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        except (OSError, ValueError):
            return None, 0, False, ()
        if isinstance(doc, dict) and doc.get("source_id") == self.source_id and doc.get("key"):
            held = doc.get("held")
            return (str(doc["key"]), int(doc.get("delivered") or 0), bool(doc.get("done")),
                    tuple(str(c) for c in held) if isinstance(held, list) else ())
        return None, 0, False, ()

    def _priority_document(self) -> Mapping[str, Any]:
        try:
            doc = json.loads(self._priority_key_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) and doc.get("source_id") == self.source_id else {}

    def _validate_priority_bundle_rows(self, bundle: VerifiedBundle) -> None:
        if self.attribution_required and not str(bundle.manifest.get("attribution") or "").strip():
            raise SourceEvidenceError(
                f"collector source {self.source_id} requires attribution text in the manifest"
            )
        for row in bundle.items:
            item_id = str(row["id"]).strip()
            manifest_item = bundle.manifest_items[item_id]
            if not str(row.get("url") or manifest_item.get("url") or "").strip():
                raise SourceEvidenceError(f"collector item {item_id} has no url")
            fetched_at = _utc(row.get("fetched_at"), f"item {item_id} fetched_at")
            published_raw = row.get("published_at")
            published_at = (
                _utc(published_raw, f"item {item_id} published_at", allow_rfc2822=True)
                if published_raw
                else fetched_at
            )
            if row.get("trade_date"):
                self._market_event_time(item_id, row, published_raw, published_at, fetched_at)

    def _verified_manifest_matching_trusted(
        self,
        transport: BundleTransport,
        entry: Mapping[str, Any],
        *,
        trusted_trade_date: str,
        trusted_items: Mapping[str, str],
    ) -> bool:
        source_id = str(entry.get("source_id") or "").strip()
        date = str(entry.get("date") or "").strip()
        run_id = str(entry.get("run_id") or "").strip()
        if not (source_id and date and run_id) or any("/" in x or ".." in x for x in (source_id, date, run_id)):
            raise SourceEvidenceError(f"collector bundle index entry is malformed: {dict(entry)!r}")
        if "trade_date" in entry and str(entry.get("trade_date") or "").strip() != trusted_trade_date:
            return False
        base = f"bundles/{source_id}/{date}/{run_id}"
        manifest_bytes = _read_whole_file(transport, f"{base}/manifest.json", max_bytes=MAX_MANIFEST_BYTES)
        manifest = _loads(manifest_bytes, "manifest.json")
        if not isinstance(manifest, dict):
            raise SourceEvidenceError("collector bundle manifest must be an object")
        if str(manifest.get("source_id") or "") != self.source_id or source_id != self.source_id:
            raise SourceEvidenceError(
                f"collector bundle source_id mismatch: manifest={manifest.get('source_id')!r} "
                f"index={source_id!r} expected={self.source_id!r}"
            )
        if str(manifest.get("run_id") or "") != run_id:
            raise SourceEvidenceError("collector bundle run_id does not match its index entry")
        if str(manifest.get("schema_version") or "") not in SUPPORTED_BUNDLE_SCHEMA_VERSIONS:
            raise SourceEvidenceError(
                f"collector bundle schema_version is not supported: {manifest.get('schema_version')!r}"
            )
        status = str(manifest.get("status") or "")
        if status not in BUNDLE_STATUSES:
            raise SourceEvidenceError(f"collector bundle status must be one of {sorted(BUNDLE_STATUSES)}: {status!r}")
        if "status" in entry and entry["status"] != status:
            raise SourceEvidenceError("collector bundle status does not match its index entry")
        finished_at = _utc(manifest.get("finished_at"), "finished_at")
        if finished_at != _utc(entry.get("finished_at"), "index finished_at"):
            raise SourceEvidenceError("collector bundle finished_at does not match its index entry")
        _utc(manifest.get("started_at"), "started_at")
        for required in ("terms_ref", "robots_decision", "collector_version", "fetch_policy_hash"):
            if not str(manifest.get(required) or "").strip():
                raise SourceEvidenceError(f"collector bundle manifest.{required} is required")
        if status != "complete":
            return False
        if "trade_date" in manifest and str(manifest.get("trade_date") or "").strip() != trusted_trade_date:
            return False
        if self.attribution_required and not str(manifest.get("attribution") or "").strip():
            raise SourceEvidenceError(
                f"collector source {self.source_id} requires attribution text in the manifest"
            )
        manifest_items_raw = manifest.get("items")
        if not isinstance(manifest_items_raw, list):
            raise SourceEvidenceError("collector bundle manifest.items must be a list")
        item_hashes: dict[str, str] = {}
        for item in manifest_items_raw:
            item_id = str(item.get("item_id") or "").strip() if isinstance(item, dict) else ""
            if not item_id or item_id in item_hashes:
                raise SourceEvidenceError("collector bundle manifest.items need unique item_id values")
            _safe_raw_path(str(item.get("raw_path") or ""))
            if not str(item.get("url") or "").strip():
                return False
            sha = str(item.get("content_sha256") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", sha):
                raise SourceEvidenceError(f"collector item {item_id} has invalid content_sha256")
            item_hashes[item_id] = sha
        if compute_bundle_sha256(item_hashes.values()) != str(manifest.get("bundle_sha256") or "").lower():
            raise SourceEvidenceError("collector bundle bundle_sha256 mismatch")
        if entry.get("bundle_sha256") and str(entry["bundle_sha256"]).lower() != str(manifest["bundle_sha256"]).lower():
            raise SourceEvidenceError("collector index bundle_sha256 mismatch")
        return bool(item_hashes) and item_hashes == trusted_items

    def _pull_priority_latest(
        self, cursor: str | None, *, trace_id: str, total_cap: int, held: tuple[str, ...] = ()
    ) -> tuple[list[SourceRecord], str, tuple[str, ...], int, bool, tuple[str, ...], str, Mapping[str, str]] | None:
        if (
            not self._priority_latest_enabled()
            or self.source_type != "market"
            or self.dataset not in PRIORITY_LATEST_DATASETS
            or total_cap <= 0
        ):
            return None
        transport = self._transport()
        index = _loads(transport.read("bundles/index.json", max_bytes=MAX_JSON_BYTES), "index.json")
        entries = index.get("bundles") if isinstance(index, dict) else None
        if not isinstance(entries, list):
            raise SourceEvidenceError("collector bundle index.json must contain a bundles list")
        mine = [
            e for e in entries
            if isinstance(e, dict) and str(e.get("source_id") or "") == self.source_id
            and str(e.get("status") or "complete") == "complete"
            and not str(e.get("run_id") or "").startswith("status-recollect-")
            and not _is_component_run_id_candidate(_raw_run_id(e))
        ]
        if not mine:
            return None
        # Fetch date / dated run ids are upper bounds for candidate pruning only.
        # An actual session is admitted only after manifest/hash/id coverage and row dates verify.
        def upper_bound(e: Mapping[str, Any]) -> str:
            match = _BUNDLE_TRADE_DATE_RE.match(str(e.get("run_id") or ""))
            return str(e.get("trade_date") or (match.group(1) if match else e.get("date")) or "")

        state = self._priority_document()
        state_key, delivered, state_done, state_held = self._load_priority_state()
        scope = self._metadata_scope(transport)
        state_trade_date = str(state.get("trade_date") or "")
        state_items_raw = state.get("items") if isinstance(state.get("items"), Mapping) else {}
        state_items = {str(k): str(v).lower() for k, v in state_items_raw.items() if str(k).strip() and str(v).strip()}
        state_hash = _sha256(json.dumps(state.get("items") or {}, sort_keys=True).encode())
        base_cursor, _ = _split_cursor(cursor)
        if base_cursor and _PARTIAL_CURSOR_MARK in str(cursor):
            resumed = next(
                (
                    (str(e.get("date") or ""), str(e.get("run_id") or ""))
                    for e in mine
                    if _cursor_key(_utc(e.get("finished_at"), "index finished_at"), str(e.get("run_id") or ""))
                    == base_cursor
                ),
                None,
            )
            if resumed is not None:
                with _METADATA_CACHE_LOCK:
                    reading_set = _HISTORY_READING.setdefault(scope, set())
                    if len(reading_set) < VERIFIED_METADATA_CACHE_ENTRIES:
                        reading_set.add(resumed)

        def fingerprint(trade_day: str) -> str | None:
            # Every index entry that could still hold this session (upper bound not below it).
            # Unverifiable-by-digest entries are never memoised.
            parts = []
            for e in mine:
                if upper_bound(e) >= trade_day:
                    if not re.fullmatch(r"[0-9a-f]{64}", str(e.get("bundle_sha256") or "").lower()):
                        return None
                    parts.append(json.dumps(dict(e), sort_keys=True, separators=(",", ":")))
            return _sha256("\n".join(sorted(parts)).encode())

        with _METADATA_CACHE_LOCK:
            known_delivered = _PRIORITY_DELIVERED_MEMO.get(scope)
        if (known_delivered is not None and state.get("trade_date") == known_delivered[0]
                and state_key == known_delivered[1] and state_held == held
                and state_hash == known_delivered[4] and fingerprint(known_delivered[0]) == known_delivered[2]):
            # Same candidate index, same persisted state, session fully delivered: the full
            # verification below would find nothing pending and return None.
            return None
        trusted_by_digest: dict[str, tuple[str, Mapping[str, str]]] = {}
        receipt_digest = (
            compute_bundle_sha256(tuple(state_items.values()))
            if state_done and state_key and state_trade_date and state_items
            else ""
        )
        if receipt_digest:
            state_entry = next(
                (
                    e for e in mine
                    if _cursor_key(_utc(e.get("finished_at"), "index finished_at"), str(e.get("run_id") or ""))
                    == state_key
                ),
                None,
            )
            if state_entry is None or str(state_entry.get("bundle_sha256") or "").lower() == receipt_digest:
                trusted_by_digest[receipt_digest] = (state_trade_date, state_items)
        best: tuple[str, str] | None = None
        candidates: list[tuple[str, str, Mapping[str, Any], Mapping[str, str], VerifiedBundle | None]] = []
        for entry in sorted(mine, key=lambda e: (upper_bound(e), str(e.get("finished_at"))), reverse=True):
            if best and upper_bound(entry) < best[0]:
                continue
            key = _cursor_key(_utc(entry.get("finished_at"), "index finished_at"), str(entry.get("run_id") or ""))
            digest = str(entry.get("bundle_sha256") or "")
            digest_lower = digest.lower()
            valid_digest = bool(re.fullmatch(r"[0-9a-f]{64}", digest_lower))
            entry_sig = json.dumps(dict(entry), sort_keys=True, separators=(",", ":"))
            memo_key = (*scope, str(entry.get("run_id") or ""), digest_lower)
            known_day: str | None = None
            known_items: Mapping[str, str] | None = None
            if valid_digest:
                with _METADATA_CACHE_LOCK:
                    memo_val = _PRIORITY_TRADE_DATE_MEMO.get(memo_key)
                    if memo_val is not None:
                        _PRIORITY_TRADE_DATE_MEMO.move_to_end(memo_key)
                if isinstance(memo_val, str):
                    known_day = memo_val
                elif isinstance(memo_val, tuple) and len(memo_val) >= 3:
                    known_day = str(memo_val[0])
                    if memo_val[1] == entry_sig and isinstance(memo_val[2], Mapping):
                        known_items = memo_val[2]
                        trusted_by_digest.setdefault(digest_lower, (known_day, known_items))
            if best and known_day is not None and known_day < best[0]:
                continue  # proven earlier session for this exact bundle; not a candidate
            if known_day is not None and known_items is not None:
                candidates.append((known_day, key, entry, known_items, None))
                if best is None or (known_day, key) > best:
                    best = (known_day, key)
                continue
            cache_key = (*scope, entry_sig)
            with _METADATA_CACHE_LOCK:
                in_metadata_cache = cache_key in _METADATA_CACHE
            if not in_metadata_cache and valid_digest and digest_lower in trusted_by_digest:
                ref_day, ref_items = trusted_by_digest[digest_lower]
                if self._verified_manifest_matching_trusted(
                    transport, entry, trusted_trade_date=ref_day, trusted_items=ref_items
                ):
                    with _METADATA_CACHE_LOCK:
                        _PRIORITY_TRADE_DATE_MEMO[memo_key] = (ref_day, entry_sig, ref_items)
                        _PRIORITY_TRADE_DATE_MEMO.move_to_end(memo_key)
                        while len(_PRIORITY_TRADE_DATE_MEMO) > PRIORITY_TRADE_DATE_MEMO_ENTRIES:
                            _PRIORITY_TRADE_DATE_MEMO.popitem(last=False)
                    if best and ref_day < best[0]:
                        continue
                    candidates.append((ref_day, key, entry, ref_items, None))
                    if best is None or (ref_day, key) > best:
                        best = (ref_day, key)
                    continue
            bundle = self._verified_metadata(transport, entry)
            if bundle.status != "complete" or not bundle.items:
                continue
            trade_date = _bundle_trade_date(entry, bundle.items)
            if "trade_date" in bundle.manifest:
                _bundle_trade_date(bundle.manifest, bundle.items)
            if digest and digest_lower != str(bundle.manifest["bundle_sha256"]).lower():
                raise SourceEvidenceError("collector index bundle_sha256 mismatch")
            if best is None or trade_date >= best[0]:
                try:
                    self._validate_priority_bundle_rows(bundle)
                except Exception:
                    with _METADATA_CACHE_LOCK:
                        _METADATA_CACHE.pop(cache_key, None)
                    raise
            item_hashes: Mapping[str, str] = {
                str(r["id"]): str(bundle.manifest_items[str(r["id"])]["content_sha256"]).lower()
                for r in bundle.items
            }
            if state_items and item_hashes == state_items:
                item_hashes = state_items
            else:
                for _, _, _, existing_hashes, _ in candidates:
                    if existing_hashes == item_hashes:
                        item_hashes = existing_hashes
                        break
            if valid_digest:
                trusted_by_digest.setdefault(digest_lower, (trade_date, item_hashes))
                with _METADATA_CACHE_LOCK:
                    _PRIORITY_TRADE_DATE_MEMO[memo_key] = (trade_date, entry_sig, item_hashes)
                    _PRIORITY_TRADE_DATE_MEMO.move_to_end(memo_key)
                    while len(_PRIORITY_TRADE_DATE_MEMO) > PRIORITY_TRADE_DATE_MEMO_ENTRIES:
                        _PRIORITY_TRADE_DATE_MEMO.popitem(last=False)
            candidates.append((trade_date, key, entry, item_hashes, bundle))
            if best is None or (trade_date, key) > best:
                best = (trade_date, key)
        if best is None:
            return None
        trade_date, key = best
        if base_cursor is not None and (key < base_cursor or (key == base_cursor and _PARTIAL_CURSOR_MARK not in str(cursor))):
            return None
        if state.get("trade_date") and trade_date < state["trade_date"]:
            return None
        delivered_items = dict(state.get("items") or {}) if state.get("trade_date") == trade_date else {}
        if not state.get("trade_date") and state_key:
            # Migrate the old acknowledged prefix using its own original manifest/order,
            # never the offset in a newer run. This preserves corrections and reordered rows.
            old_entry = next((e for e in mine if _cursor_key(_utc(e.get("finished_at"), "index finished_at"),
                                                           str(e.get("run_id") or "")) == state_key), None)
            if old_entry:
                old = verify_bundle(
                    transport, expected_source_id=self.source_id, entry=old_entry, item_window=(0, 0),
                    priority_codes=state_held)
                if _bundle_trade_date(old_entry, old.items) == trade_date:
                    delivered_items = {str(r["id"]): str(old.manifest_items[str(r["id"])]["content_sha256"]).lower()
                                       for r in old.items[:delivered]}
        # A later complete run can omit an instrument. Keep the union of this
        # session's items, choosing the latest revision of each native identity.
        # Its pending tail must survive both a new run and a worker restart.
        session_item_owners: dict[str, tuple[str, Mapping[str, Any], str, VerifiedBundle | None]] = {}
        for day, cand_key, cand_entry, cand_hashes, cand_bundle in sorted(candidates, key=lambda c: c[1], reverse=True):
            if day == trade_date:
                for item_id, sha in cand_hashes.items():
                    session_item_owners.setdefault(item_id, (cand_key, cand_entry, sha, cand_bundle))
        # Release cached earlier-session metadata, except the history bundle the ordered
        # sweep is currently reading (it is not a candidate and must survive across pulls).
        # Earlier-session candidates this pull verified are kept so they are not re-read next pull.
        kept = {(str(e.get("date") or ""), str(e.get("run_id") or "")) for day, _, e, _, _ in candidates if day < trade_date}
        with _METADATA_CACHE_LOCK:
            reading = _HISTORY_READING.get(scope, set())
            for cache_key, (_, cached, _) in list(_METADATA_CACHE.items()):
                if (cache_key[:3] == scope and cached.items
                        and _bundle_trade_date({}, cached.items) < trade_date
                        and (cached.date, cached.run_id) not in reading
                        and (cached.date, cached.run_id) not in kept
                        and (*scope, cached.run_id, str(cached.manifest.get("bundle_sha256") or "").lower())
                        not in _PRIORITY_TRADE_DATE_MEMO):
                    del _METADATA_CACHE[cache_key]
            _PRIORITY_DELIVERED_MEMO.pop(scope, None)
        pending_ids = {
            item_id
            for item_id, (_, _, sha, _) in session_item_owners.items()
            if delivered_items.get(item_id) != sha
        }
        if not pending_ids:
            fp = fingerprint(trade_date)
            delivered_hash = _sha256(json.dumps(delivered_items, sort_keys=True).encode())
            if fp is not None:
                with _METADATA_CACHE_LOCK:
                    _PRIORITY_DELIVERED_MEMO[scope] = (trade_date, key, fp, held, delivered_hash)
                    _PRIORITY_DELIVERED_MEMO.move_to_end(scope)
                    while len(_PRIORITY_DELIVERED_MEMO) > PRIORITY_DELIVERED_MEMO_ENTRIES:
                        _PRIORITY_DELIVERED_MEMO.popitem(last=False)
            if state_key != key or not state.get("trade_date") or state_held != held:
                return [], key, (), len(session_item_owners), True, held, trade_date, delivered_items
            return None
        session_items: dict[str, tuple[VerifiedBundle, Mapping[str, Any]]] = {}
        needed_keys = {session_item_owners[item_id][0] for item_id in pending_ids}
        for day, cand_key, cand_entry, _, cand_bundle in sorted(candidates, key=lambda c: c[1], reverse=True):
            if day == trade_date and cand_key in needed_keys:
                resolved_bundle = cand_bundle or self._verified_metadata(transport, cand_entry)
                for row in resolved_bundle.items:
                    item_id = str(row["id"])
                    if item_id in pending_ids and session_item_owners.get(item_id, ("",))[0] == cand_key:
                        session_items.setdefault(item_id, (resolved_bundle, row))
        pending = list(session_items.values())
        pending.sort(key=lambda pair: not (
            str(pair[1].get("symbol") or "").upper() in held
            or str(pair[1]["id"]).rsplit("-", 1)[-1].upper() in held))
        if _DEFER_ACK.get():
            total_cap = min(total_cap, LATEST_CLOSE_PERSISTED_ROWS_PER_PULL)
        rows = []
        offset = 0
        deadline = _OP_DEADLINE.get()
        while offset < min(len(pending), total_cap):
            if rows and deadline is not None and time.monotonic() >= deadline:
                break
            candidate = pending[offset][0]
            end = offset + 1
            while end < min(len(pending), total_cap) and pending[end][0].cursor == candidate.cursor:
                end += 1
            items = tuple(row for _, row in pending[offset:end])
            windowed = _verify_raw_window(transport, replace(candidate, items=items), item_window=(0, len(items)),
                                          deadline=deadline, raw_read_concurrency=LATEST_CLOSE_RAW_READ_CONCURRENCY)
            stop = len(items) if windowed.verified_through is None else windowed.verified_through
            window = items[:stop]
            batch = [self._record(windowed, row, trace_id=trace_id) for row in window]
            self._write_raw([(windowed, {})], batch)
            rows.extend(batch)
            delivered_items.update({str(r["id"]): str(candidate.manifest_items[str(r["id"])]["content_sha256"]).lower()
                                    for r in window})
            offset += len(window)
            if len(window) < len(items):
                break
        count = sum(delivered_items.get(item_id) == sha
                    for item_id, (_, _, sha, _) in session_item_owners.items())
        done = count == len(session_item_owners)
        if done:
            fp = fingerprint(trade_date)
            delivered_hash = _sha256(json.dumps(delivered_items, sort_keys=True).encode())
            if fp is not None:
                with _METADATA_CACHE_LOCK:
                    _PRIORITY_DELIVERED_MEMO[scope] = (trade_date, key, fp, held, delivered_hash)
                    _PRIORITY_DELIVERED_MEMO.move_to_end(scope)
                    while len(_PRIORITY_DELIVERED_MEMO) > PRIORITY_DELIVERED_MEMO_ENTRIES:
                        _PRIORITY_DELIVERED_MEMO.popitem(last=False)
        return rows, key, (), count, done, held, trade_date, delivered_items

    def _pull_ordered(
        self,
        *,
        cursor: str | None = None,
        trace_id: str = "",
        max_records: int | None = None,
        priority_state: Mapping[str, Any] | None = None,
    ) -> CollectorPullResult:
        transport = self._transport()
        priority_state = priority_state or self._priority_document()
        index = _loads(transport.read("bundles/index.json", max_bytes=MAX_JSON_BYTES), "index.json")
        entries = index.get("bundles") if isinstance(index, dict) else None
        if not isinstance(entries, list):
            raise SourceEvidenceError("collector bundle index.json must contain a bundles list")

        base_cursor, partial_skip = _split_cursor(cursor)
        partial_cursor = _PARTIAL_CURSOR_MARK in str(cursor)
        pending: list[tuple[datetime, str, Mapping[str, Any]]] = []
        source_entries: list[tuple[str, Mapping[str, Any]]] = []
        malformed_component_entries: list[tuple[Mapping[str, Any], SourceEvidenceError]] = []
        for entry in entries:
            if not isinstance(entry, dict) or str(entry.get("source_id") or "") != self.source_id:
                continue
            is_comp_candidate = self._owns_components() and _is_component_run_id_candidate(_raw_run_id(entry))
            try:
                finished = (
                    _component_utc(entry.get("finished_at"), "index finished_at")
                    if is_comp_candidate
                    else _utc(entry.get("finished_at"), "index finished_at")
                )
            except SourceEvidenceError as exc:
                if is_comp_candidate:
                    logger.error(
                        "volume components %r has invalid index finished_at; isolating: %s",
                        _raw_run_id(entry),
                        exc,
                    )
                    malformed_component_entries.append((entry, exc))
                    continue
                raise
            key = _cursor_key(finished, str(entry.get("run_id") or ""))
            source_entries.append((key, entry))
            if base_cursor is None or key > base_cursor or (partial_cursor and key == base_cursor):
                pending.append((finished, key, entry))
        if malformed_component_entries and not source_entries:
            raise malformed_component_entries[0][1]
        pending.sort(key=lambda t: t[1])
        def run(pending, source_entries, store_busy: int = 0) -> CollectorPullResult:
            hold = _ComponentsHold()
            try:
                return self._pull_ordered_with_hold(
                    transport=transport,
                    priority_state=priority_state,
                    entries=entries,
                    cursor=cursor,
                    base_cursor=base_cursor,
                    partial_skip=partial_skip,
                    partial_cursor=partial_cursor,
                    pending=pending,
                    source_entries=source_entries,
                    trace_id=trace_id,
                    max_records=max_records,
                    hold=hold,
                    malformed_component_entries=[e for e, _ in malformed_component_entries],
                    store_busy=store_busy,
                )
            except BaseException:
                hold.close()
                raise

        try:
            return run(pending, source_entries)
        except _ComponentsStoreBusy:
            # Prices do not wait for the components store. Nothing of a components bundle is read into
            # this pull, written or acknowledged: one the price cursor passes stays without a receipt,
            # so a later pull that gets the lock stores it.
            def is_component(entry: Mapping[str, Any]) -> bool:
                return _is_component_run_id_candidate(_raw_run_id(entry))

            waiting = {key for _, key, entry in pending if is_component(entry)}
            waiting |= self._unstored_components(source_entries, base_cursor)
            return run([p for p in pending if not is_component(p[2])],
                       [p for p in source_entries if not is_component(p[1])],
                       store_busy=max(len(waiting), 1))

    def _unstored_components(
        self, source_entries: Sequence[tuple[str, Mapping[str, Any]]], base_cursor: str | None,
    ) -> set[str]:
        if base_cursor is None:
            return set()
        horizon = datetime.now(timezone.utc) - timedelta(days=VOLUME_COMPONENTS_REPLAY_DAYS)
        caches = self._raw_root() / "raw" / _slug(self.connector_id) / _slug(self.dataset)
        # Only a configured delivery writes receipts; an eager pull can only look for the cache.
        proof = "/persisted_boundary.json" if _DEFER_ACK.get() else ""
        return {
            key for key, entry in source_entries
            if _is_component_run_id_candidate(_raw_run_id(entry)) and key <= base_cursor
            and _utc(entry.get("finished_at"), "index finished_at") >= horizon
            and (
                not _is_valid_component_run_id(_raw_run_id(entry))
                or not next(caches.glob(f"*/bundle-{entry.get('run_id')}{proof}"), None)
            )
        }

    def _component_key(self, transport: BundleTransport, entry: Mapping[str, Any]) -> tuple:
        return (*self._metadata_scope(transport), json.dumps(dict(entry), sort_keys=True, separators=(",", ":")))

    def _remember_component_rows(self, key: tuple, bundle: VerifiedBundle) -> None:
        if bundle.status != "complete":
            return
        rows = tuple((row["symbol"] if isinstance(row.get("symbol"), str) else None,
                      self._item_sha(bundle, row), str(row.get("trade_date") or "")) for row in bundle.items)
        with _COMPONENT_LOCK:
            _COMPONENT_ROWS[key] = rows
            while len(_COMPONENT_ROWS) > _COMPONENT_ROWS_ENTRIES:
                _COMPONENT_ROWS.popitem(last=False)
        self._listed_rows_state(key)  # keeps the verdict after the rows leave the cache

    @staticmethod
    def _send_back(key: tuple, *, failed: bool = False) -> None:
        """Put a bundle that gave nothing behind every other one; a failed read is remembered."""
        with _COMPONENT_LOCK:
            _COMPONENT_PROVING.pop(key, None)
            turn = next(reversed(_COMPONENT_BLOCKED.values()), (0, False))[0] + 1
            failed = _COMPONENT_BLOCKED.pop(key, (0, False))[1] or failed
            _COMPONENT_BLOCKED[key] = (turn, failed)
            while len(_COMPONENT_BLOCKED) > _COMPONENT_KEYS:
                _COMPONENT_BLOCKED.popitem(last=False)

    def _forget_component(self, transport: BundleTransport, entry: Mapping[str, Any]) -> None:
        """Drop what was read from a component bundle that failed, so a repaired one is verified afresh."""
        key = self._component_key(transport, entry)  # also the key of the cached metadata
        with _METADATA_CACHE_LOCK:
            _METADATA_CACHE.pop(key, None)
        with _COMPONENT_LOCK:
            _COMPONENT_ROWS.pop(key, None)
            _COMPONENT_VERDICTS.pop(key, None)

    @staticmethod
    def _read_again(key: tuple) -> None:
        """Forget a failed read once the bundle was read or refused for another reason."""
        with _COMPONENT_LOCK:
            _COMPONENT_BLOCKED.pop(key, None)

    def _turn(self, transport: BundleTransport, entry: Mapping[str, Any]) -> tuple[int, bool]:
        with _COMPONENT_LOCK:
            return _COMPONENT_BLOCKED.get(self._component_key(transport, entry), (0, False))

    def _listed_rows_state(self, key: tuple) -> str | None:
        """``stored``, ``unlisted`` or ``missing`` from what was already read; None when a read is needed."""
        codes_tuple, sym_status = _parse_intraday_symbol_list()
        if sym_status in {"unavailable", "invalid"}:
            return None
        if sym_status == "no_twse":
            with _COMPONENT_LOCK:
                _COMPONENT_VERDICTS[key] = (frozenset(), "unlisted")
                while len(_COMPONENT_VERDICTS) > _COMPONENT_KEYS:
                    _COMPONENT_VERDICTS.popitem(last=False)
            return "unlisted"
        codes = frozenset(codes_tuple)
        with _COMPONENT_LOCK:
            rows = _COMPONENT_ROWS.get(key)
            verdict = _COMPONENT_VERDICTS.get(key)
        if rows is None:
            return verdict[1] if verdict is not None and verdict[0] == codes else None
        listed = [(sha, day) for symbol, sha, day in rows if symbol is None or symbol in codes]
        if not listed:
            state = "unlisted"
        else:
            stored = self._stored_component_shas({day for _, day in listed})
            state = "stored" if all(sha in stored for sha, _ in listed) else "missing"
        with _COMPONENT_LOCK:
            _COMPONENT_VERDICTS[key] = (codes, state)
            while len(_COMPONENT_VERDICTS) > _COMPONENT_KEYS:
                _COMPONENT_VERDICTS.popitem(last=False)
        return state

    def _replay_needed(self, transport: BundleTransport, cursor: str, entry: Mapping[str, Any],
                       deferred: set[str]) -> bool:
        if not _is_valid_component_run_id(_raw_run_id(entry)):
            return True
        state = self._listed_rows_state(self._component_key(transport, entry))
        if state not in {"stored", "unlisted"} or (state == "stored" and cursor in deferred):
            return True
        cache = (self._raw_root() / "raw" / _slug(self.connector_id) / _slug(self.dataset)
                 / f"date={entry.get('date')}" / f"bundle-{entry.get('run_id')}")
        return cache.is_dir() and not (cache / "persisted_boundary.json").is_file()  # still to be sealed

    def _missing_cited_caches(self) -> tuple[set[str], int]:
        """Caches a stored row still names that are gone, and how many run files are not checked yet.

        A republished bundle that stored no row is named by none, so it is never missed.
        """
        missing, unchecked, _ = _inspect_component_runs(
            self._raw_root(),
            f"raw/{_slug(self.connector_id)}/{_slug(self.dataset)}/",
            source_id=self.source_id,
            connector_id=self.connector_id,
        )
        return missing, unchecked

    def _cited_files(self, bundle: VerifiedBundle) -> set[str]:
        """Files of this bundle's cache that the ``raw_uri`` of a stored row names."""
        root = self._raw_root()
        try:
            cache_rel = self._raw_bundle_path(bundle).resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            return set()
        days = {match.group(0) for item_id in bundle.manifest_items
                if (match := re.search(r"\d{4}-\d{2}-\d{2}", item_id))}
        names: set[str] = set()
        for meta in self._stored_component_metadata(days):
            resolved = resolve_component_raw_uri(root, meta.get("raw_uri"))
            if resolved is not None and resolved[1].parent.as_posix() == cache_rel:
                names.add(resolved[1].name)
        return names

    def _unsealed_caches(
        self,
        claimed: set[str],
        sealing: set[str],
        *,
        read_counter: list[int] | None = None,
        budget: int | None = None,
        sealed_memo: dict[Path, bool] | None = None,
        manifest_memo: dict[Path, dict[str, str] | None] | None = None,
        raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
    ) -> tuple[set[str], set[str], int]:
        """Caches without a receipt: with rows no run file has, with all rows stored but not sealed, and unchecked count.

        Rows this pull delivers (``claimed``) and caches its acknowledgement seals (``sealing``) are not
        reported. A sealed cache that no longer matches its receipt is unverified until it is repaired.
        Cold cache verification shares ``read_counter`` and ``budget`` so no pull exceeds the scan cap.
        """
        found: set[str] = set()
        unverified: set[str] = set()
        unchecked = 0
        counter = read_counter if read_counter is not None else [0]
        s_memo = sealed_memo if sealed_memo is not None else {}
        m_memo = manifest_memo if manifest_memo is not None else {}
        r_memo = raw_file_memo if raw_file_memo is not None else {}
        base = self._raw_root() / "raw" / _slug(self.connector_id) / _slug(self.dataset)
        base_prefix = str(base) + os.sep
        live_cache_keys: set[tuple[str, str, str]] = set()
        cold_sealed: list[tuple[int, int, str, Path, tuple]] = []
        unsealed_dirs: list[Path] = []
        for cache in sorted(base.glob(f"date=*/bundle-{VOLUME_COMPONENT_RUN_PREFIX}*"), reverse=True):
            if (cache / VOLUME_COMPONENTS_PARTLY_PRUNED).is_file():
                continue
            cache_key = (str(cache), self.source_id, self.connector_id)
            live_cache_keys.add(cache_key)
            if (cache / "persisted_boundary.json").is_file():
                if cache in s_memo:
                    if not s_memo[cache]:
                        unverified.add(cache.name)
                    continue
                try:
                    with os.scandir(cache) as it:
                        signature = tuple(sorted(
                            (entry.name, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                            for entry in it for st in (entry.stat(follow_symlinks=False),)))
                except OSError:
                    s_memo[cache] = False
                    unverified.add(cache.name)
                    continue
                with _COMPONENT_LOCK:
                    if _COMPONENT_SEALED.get(cache_key) == signature:
                        _COMPONENT_SEALED.move_to_end(cache_key)
                        _COMPONENT_UNVERIFIED_CACHES.pop(cache_key, None)
                        s_memo[cache] = True
                        continue
                    prev_turn = _COMPONENT_UNVERIFIED_CACHES.get(cache_key, 0)
                cold_sealed.append((0 if prev_turn == 0 else 1, prev_turn, cache.name, cache, signature))
            else:
                unsealed_dirs.append(cache)
        with _COMPONENT_LOCK:
            stale = [
                k for k in _COMPONENT_UNVERIFIED_CACHES
                if k[0].startswith(base_prefix) and k[1] == self.source_id and k[2] == self.connector_id
                and k not in live_cache_keys
            ]
            for k in stale:
                _COMPONENT_UNVERIFIED_CACHES.pop(k, None)

        cold_sealed.sort(key=lambda item: (item[0], item[1], item[2]))
        for _prio, prev_turn, _name, cache, signature in cold_sealed:
            if budget is not None and counter[0] >= budget:
                if prev_turn > 0:
                    unverified.add(cache.name)
                    s_memo[cache] = False
                else:
                    unchecked += 1
                continue
            ok = _check_sealed_bounded(
                cache, self.source_id, self.connector_id,
                sealed_memo=s_memo, read_counter=counter, budget=budget, signature=signature,
            )
            if ok is None:
                if prev_turn > 0:
                    unverified.add(cache.name)
                    s_memo[cache] = False
                else:
                    unchecked += 1
            elif not ok:
                unverified.add(cache.name)

        for cache in unsealed_dirs:
            if budget is not None and counter[0] >= budget:
                unchecked += 1
                continue
            try:
                manifest_bytes = (cache / "manifest.json").read_bytes()
                counter[0] += len(manifest_bytes)
                items = json.loads(manifest_bytes)["items"]
                days = {match.group(0) for item in items
                        if (match := re.search(r"\d{4}-\d{2}-\d{2}", str(item["item_id"])))}
                shas = {str(item["content_sha256"]).lower() for item in items}
                if shas - claimed <= self._stored_component_shas(
                    days, manifest_memo=m_memo, raw_file_memo=r_memo, read_counter=counter
                ):
                    # Only a configured delivery writes receipts, so only it can miss one.
                    if _DEFER_ACK.get() and not shas & claimed and cache.name not in sealing:
                        unverified.add(cache.name)
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                pass  # cut off before its manifest: what it should hold is not known to be stored
            found.add(cache.name)
        return found, unverified, unchecked

    def _scan_component_caches_and_runs(
        self,
        claimed: set[str],
        sealing: set[str],
        *,
        read_counter: list[int] | None = None,
        budget: int | None = None,
        sealed_memo: dict[Path, bool] | None = None,
        manifest_memo: dict[Path, dict[str, str] | None] | None = None,
        raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
    ) -> tuple[set[str], set[str], set[str], int, set[str]]:
        """Fairly scan sealed caches, unsealed caches, and component runs under one shared byte budget.

        Returns ``(unsealed, unverified, missing_caches, unchecked, damaged_runs)``.
        Never-scanned items across all kinds execute before any previously-scanned item is retried;
        retries proceed strictly oldest-turn-first so a bad receipt or unsealed dir never starves runs.
        """
        root = self._raw_root()
        root_key = str(root)
        prefix = f"raw/{_slug(self.connector_id)}/{_slug(self.dataset)}/"
        base = root / "raw" / _slug(self.connector_id) / _slug(self.dataset)
        base_prefix = str(base) + os.sep
        counter = read_counter if read_counter is not None else [0]
        s_memo = sealed_memo if sealed_memo is not None else {}
        m_memo = manifest_memo if manifest_memo is not None else {}
        r_memo = raw_file_memo if raw_file_memo is not None else {}
        limit = VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES if budget is None else budget

        unsealed: set[str] = set()
        unverified: set[str] = set()
        missing_caches: set[str] = set()
        damaged_runs: set[str] = set()
        unchecked = 0

        # Priority tuple: (tier, prev_turn, kind_rank, tie_breaker)
        #   tier 0: never scanned; tier 1: previously scanned (oldest turn first)
        #   kind_rank: 0 sealed_cache, 1 unsealed_cache, 2 cold_run, 3 warm_run
        cold_work: list[tuple[tuple[int, int, int, str], str, tuple]] = []

        # Phase 1: caches (stat-only).
        live_cache_keys: set[tuple[str, str, str]] = set()
        for cache in sorted(base.glob(f"date=*/bundle-{VOLUME_COMPONENT_RUN_PREFIX}*"), reverse=True):
            if (cache / VOLUME_COMPONENTS_PARTLY_PRUNED).is_file():
                continue
            cache_key = (str(cache), self.source_id, self.connector_id)
            live_cache_keys.add(cache_key)
            if (cache / "persisted_boundary.json").is_file():
                if cache in s_memo:
                    if not s_memo[cache]:
                        unverified.add(cache.name)
                    continue
                try:
                    with os.scandir(cache) as it:
                        signature = tuple(sorted(
                            (entry.name, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                            for entry in it for st in (entry.stat(follow_symlinks=False),)))
                except OSError:
                    s_memo[cache] = False
                    unverified.add(cache.name)
                    continue
                with _COMPONENT_LOCK:
                    if _COMPONENT_SEALED.get(cache_key) == signature:
                        _COMPONENT_SEALED.move_to_end(cache_key)
                        _COMPONENT_UNVERIFIED_CACHES.pop(cache_key, None)
                        _COMPONENT_UNSEALED_SCANS.pop(cache_key, None)
                        s_memo[cache] = True
                        continue
                    prev_turn = _COMPONENT_UNVERIFIED_CACHES.get(cache_key, 0)
                cold_work.append((
                    (0 if prev_turn == 0 else 1, prev_turn, 0, cache.name),
                    "sealed_cache",
                    (cache, cache_key, signature, prev_turn),
                ))
            else:
                with _COMPONENT_LOCK:
                    prev_unsealed = _COMPONENT_UNSEALED_SCANS.get(cache_key)
                prev_turn = prev_unsealed[0] if prev_unsealed is not None else 0
                cold_work.append((
                    (0 if prev_turn == 0 else 1, prev_turn, 1, cache.name),
                    "unsealed_cache",
                    (cache, cache_key, prev_unsealed),
                ))
        with _COMPONENT_LOCK:
            for k in [
                k for k in _COMPONENT_UNVERIFIED_CACHES
                if k[0].startswith(base_prefix) and k[1] == self.source_id and k[2] == self.connector_id
                and k not in live_cache_keys
            ]:
                _COMPONENT_UNVERIFIED_CACHES.pop(k, None)
            for k in [
                k for k in _COMPONENT_UNSEALED_SCANS
                if k[0].startswith(base_prefix) and k[1] == self.source_id and k[2] == self.connector_id
                and k not in live_cache_keys
            ]:
                _COMPONENT_UNSEALED_SCANS.pop(k, None)

        # Phase 2: runs (stat-only).
        runs, _ = _discover_component_runs(root)
        for idx, ((day, run), files) in enumerate(sorted(runs.items(), reverse=True)):
            run_id_key = f"{day}/{run}"
            raw_path = files.get("raw")
            norm_path = files.get("normalized")
            try:
                raw_st = raw_path.stat() if raw_path is not None else None
            except FileNotFoundError:
                raw_path, raw_st = None, None
            except OSError:
                unchecked += 1
                damaged_runs.add(run_id_key)
                continue
            try:
                norm_st = norm_path.stat() if norm_path is not None else None
            except FileNotFoundError:
                norm_path, norm_st = None, None
            except OSError:
                unchecked += 1
                damaged_runs.add(run_id_key)
                continue
            if raw_path is None and norm_path is None:
                continue
            if norm_path is None:
                damaged_runs.add(run_id_key)
                continue

            norm_key = (str(norm_path), norm_st.st_ino, norm_st.st_size, norm_st.st_mtime_ns, norm_st.st_ctime_ns)
            raw_key = (
                (str(raw_path), raw_st.st_ino, raw_st.st_size, raw_st.st_mtime_ns, raw_st.st_ctime_ns)
                if raw_path is not None and raw_st is not None
                else None
            )
            with _COMPONENT_LOCK:
                norm_digest = _COMPONENT_RUN_DIGESTS.get(norm_key)
                norm_citations = _COMPONENT_CITATIONS.get(norm_key)
                raw_digest = _COMPONENT_RUN_DIGESTS.get(raw_key) if raw_key is not None else None
                prev_damaged = _COMPONENT_DAMAGED_RUNS.get((root_key, run_id_key))

            warm = (
                norm_digest is not None
                and norm_citations is not None
                and (raw_key is None or raw_digest is not None)
            )
            if warm:
                if raw_key is not None and raw_digest != norm_digest:
                    damaged_runs.add(run_id_key)
                    continue
                if all(s_memo.get(root / PurePosixPath(rel_file).parent) is True for rel_file, _ in norm_citations):
                    run_missing, unchecked_inc, is_damaged = _check_warm_run_citations(
                        root, prefix, root_key, run_id_key, norm_key, raw_key, norm_citations,
                        source_id=self.source_id, connector_id=self.connector_id,
                        s_memo=s_memo, m_memo=m_memo, r_memo=r_memo, counter=counter, budget=limit,
                    )
                    missing_caches.update(run_missing)
                    unchecked += unchecked_inc
                    if is_damaged:
                        damaged_runs.add(run_id_key)
                    continue
                prev_turn = prev_damaged[0] if prev_damaged is not None else 0
                cold_work.append((
                    (0 if prev_damaged is None else 1, prev_turn, 3, f"{idx:08d}"),
                    "warm_run",
                    (run_id_key, norm_key, raw_key, norm_citations, prev_damaged),
                ))
                continue

            prev_turn = prev_damaged[0] if prev_damaged is not None else 0
            cold_work.append((
                (0 if prev_damaged is None else 1, prev_turn, 2, f"{idx:08d}"),
                "cold_run",
                (day, run, raw_path, norm_path, raw_key, norm_key, prev_damaged),
            ))

        # Phase 3: single unified fair scan loop.
        cold_work.sort(key=lambda item: item[0])
        for _prio, kind, payload in cold_work:
            if kind == "sealed_cache":
                cache, cache_key, signature, prev_turn = payload
                if limit is not None and counter[0] >= limit:
                    if prev_turn > 0:
                        unverified.add(cache.name)
                        s_memo[cache] = False
                    else:
                        unchecked += 1
                    continue
                ok = _check_sealed_bounded(
                    cache, self.source_id, self.connector_id,
                    sealed_memo=s_memo, read_counter=counter, budget=limit, signature=signature,
                )
                if ok is None:
                    if prev_turn > 0:
                        unverified.add(cache.name)
                        s_memo[cache] = False
                    else:
                        unchecked += 1
                elif not ok:
                    unverified.add(cache.name)
            elif kind == "unsealed_cache":
                cache, cache_key, prev_unsealed = payload
                if limit is not None and counter[0] >= limit:
                    if prev_unsealed is not None:
                        _, prev_outcome = prev_unsealed
                        if prev_outcome == "unverified" and cache.name not in sealing:
                            unverified.add(cache.name)
                        elif prev_outcome == "unstored":
                            unsealed.add(cache.name)
                    else:
                        unchecked += 1
                    continue
                try:
                    manifest_bytes = (cache / "manifest.json").read_bytes()
                    counter[0] += len(manifest_bytes)
                    items = json.loads(manifest_bytes)["items"]
                    days = {match.group(0) for item in items
                            if (match := re.search(r"\d{4}-\d{2}-\d{2}", str(item["item_id"])))}
                    shas = {str(item["content_sha256"]).lower() for item in items}
                    stored = self._stored_component_shas(
                        days, manifest_memo=m_memo, raw_file_memo=r_memo, read_counter=counter
                    )
                    if shas - claimed <= stored:
                        if _DEFER_ACK.get() and not shas & claimed and cache.name not in sealing:
                            outcome = "unverified"
                            unverified.add(cache.name)
                        else:
                            outcome = "ok"
                    else:
                        outcome = "unstored"
                        unsealed.add(cache.name)
                except (OSError, ValueError, KeyError, TypeError):
                    outcome = "unstored"
                    unsealed.add(cache.name)
                with _COMPONENT_LOCK:
                    _COMPONENT_UNSEALED_SCANS[cache_key] = (_next_scan_turn(), outcome)
                    _COMPONENT_UNSEALED_SCANS.move_to_end(cache_key)
                    while len(_COMPONENT_UNSEALED_SCANS) > VOLUME_COMPONENTS_MAX_BUNDLES:
                        _COMPONENT_UNSEALED_SCANS.popitem(last=False)
            elif kind == "cold_run":
                day, run, raw_path, norm_path, raw_key, norm_key, prev_damaged = payload
                run_id_key = f"{day}/{run}"
                if limit is not None and counter[0] >= limit:
                    if prev_damaged is not None:
                        _turn, _pnk, _prk, prev_parse_bad, prev_missing = prev_damaged
                        damaged_runs.add(run_id_key)
                        missing_caches.update(prev_missing)
                        if prev_parse_bad:
                            unchecked += 1
                    else:
                        unchecked += 1
                    continue
                run_missing, norm_parse_bad, is_damaged = _inspect_one_cold_component_run(
                    root, prefix, root_key, day, run, raw_path, norm_path, raw_key, norm_key,
                    m_memo=m_memo, r_memo=r_memo, counter=counter,
                )
                missing_caches.update(run_missing)
                if norm_parse_bad:
                    unchecked += 1
                if is_damaged:
                    damaged_runs.add(run_id_key)
            else:
                run_id_key, norm_key, raw_key, norm_citations, prev_damaged = payload
                if limit is not None and counter[0] >= limit:
                    if prev_damaged is not None:
                        _turn, _pnk, _prk, prev_parse_bad, prev_missing = prev_damaged
                        damaged_runs.add(run_id_key)
                        missing_caches.update(prev_missing)
                        if prev_parse_bad:
                            unchecked += 1
                    else:
                        unchecked += 1
                    continue
                run_missing, unchecked_inc, is_damaged = _check_warm_run_citations(
                    root, prefix, root_key, run_id_key, norm_key, raw_key, norm_citations,
                    source_id=self.source_id, connector_id=self.connector_id,
                    s_memo=s_memo, m_memo=m_memo, r_memo=r_memo, counter=counter, budget=limit,
                )
                missing_caches.update(run_missing)
                unchecked += unchecked_inc
                if is_damaged:
                    damaged_runs.add(run_id_key)
        return unsealed, unverified, missing_caches, unchecked, damaged_runs

    def _owns_components(self) -> bool:
        return self.source_type == "market" and self.source_id == VOLUME_COMPONENT_SOURCE_ID

    def _pull_ordered_with_hold(
        self,
        *,
        transport: BundleTransport,
        priority_state: Mapping[str, Any],
        entries: Sequence[Mapping[str, Any]],
        cursor: str | None,
        base_cursor: str | None,
        partial_skip: int,
        partial_cursor: bool,
        pending: list[tuple[datetime, str, Mapping[str, Any]]],
        source_entries: list[tuple[str, Mapping[str, Any]]],
        trace_id: str,
        max_records: int | None,
        hold: _ComponentsHold,
        malformed_component_entries: Sequence[Mapping[str, Any]] = (),
        store_busy: int = 0,
    ) -> CollectorPullResult:
        def waiting_replays() -> list[tuple[datetime, str, Mapping[str, Any]]]:
            # Bundles refused for capacity, and components bundles at or behind the cursor that were
            # never stored and sealed. Those were consumed without rows, interrupted before their
            # acknowledgement, or registered late with their original time.
            deferred = self._deferred_components()
            wanted = deferred | self._unstored_components(source_entries, base_cursor)
            wanted -= {k for _, k, _ in pending}
            waiting_entries = [
                (k, e) for k, e in source_entries
                if k in wanted
                and _is_component_run_id_candidate(_raw_run_id(e))
                and self._replay_needed(transport, k, e, deferred)
            ]
            return in_turn([(_utc(e.get("finished_at"), "index finished_at"), k, e) for k, e in waiting_entries])

        def in_turn(items: list[tuple[datetime, str, Mapping[str, Any]]]) -> list[tuple[datetime, str, Mapping[str, Any]]]:
            # One order for every bundle read again: an unfinished report proof first, then the longest unread.
            keys = {k: self._component_key(transport, e) for _, k, e in items}
            with _COMPONENT_LOCK:
                order = {k: (keys[k] not in _COMPONENT_PROVING, _COMPONENT_BLOCKED.get(keys[k], (0,))[0], k)
                         for _, k, _ in items}
            return sorted(items, key=lambda t: order[t[1]])

        price_keys = [k for _, k, e in pending if not _is_component_run_id_candidate(_raw_run_id(e))]
        # A waiting price run goes first: these are read only once it is found unable to move the cursor.
        replays = waiting_replays() if source_entries and self._owns_components() and not price_keys else []
        replay_keys = {k for _, k, _ in replays}
        replay = bool(replays) and not pending
        # Replays that share a pull with waiting components never move the cursor.
        behind = frozenset() if replay else frozenset(replay_keys)
        rotating: set[str] = set()  # waiting bundles read again in their turn among the replays
        if replays:
            # A waiting bundle whose last read failed takes turns with the replays: neither group may
            # use up the other's time on every pull. It is read where the order puts it, as a reread.
            failed = [t for t in pending if self._turn(transport, t[2])[1]]
            rotating = {k for _, k, _ in failed}
            pending = [*(t for t in pending if t not in failed), *in_turn(replays + failed)]
        # A component bundle's view holds only rows not stored yet, so it always resumes at its start.
        if partial_skip and any(key == base_cursor and _is_component_run_id_candidate(_raw_run_id(e))
                                for key, e in source_entries):
            partial_skip = 0

        # Bound per-pull verification work to what the output cap can return: verify bundles
        # lazily and only fetch raw files for the rows that can fit under the cap. Later
        # rows/bundles are verified by the pulls that reach them (persisted resume cursor).
        total_cap = self.max_records if max_records is None else max(min(self.max_records, int(max_records)), 0)
        verified: list[VerifiedBundle] = []
        with _METADATA_CACHE_LOCK:
            _HISTORY_READING.pop(self._metadata_scope(transport), None)
        acknowledged_only_keys: set[str] = set()
        identical_skipped_keys: set[str] = set()
        rejected: list[Mapping[str, Any]] = []
        rejected_keys: set[str] = set()
        rejected_items: list[Mapping[str, Any]] = []
        rejection_bound_hit = False
        pending_rejections = 0
        window_stops: dict[str, int] = {}
        remaining = max(total_cap, 1)
        unverified_pending = False
        closures: list[dict[str, Any]] = []
        unreadable: set[str] = set()
        isolated_component_keys: set[str] = set()
        for idx, bad_entry in enumerate(malformed_component_entries):
            bad_key = f"malformed-index#{idx}:{_raw_run_id(bad_entry)}"
            unreadable.add(bad_key)
            isolated_component_keys.add(bad_key)
            self._send_back(self._component_key(transport, bad_entry), failed=True)
        deadline = _OP_DEADLINE.get()
        if deadline is None and self.read_budget_seconds is not None:
            deadline = time.monotonic() + max(self.read_budget_seconds, 0.0)
        queue = list(pending)
        deferred_failed: list[tuple[datetime, str, Mapping[str, Any]]] = []  # failed reads held for a retry
        held_keys: set[str] = set()
        stalled_replays: list[tuple[datetime, str, Mapping[str, Any]]] | None = None
        position = 0

        def price_unresolved() -> bool:
            return any(b.cursor in price_keys and b.status in {"paused", "partial"} and not b.resolution
                       for b in verified)

        def delivers(b: VerifiedBundle) -> bool:
            # Only new rows are progress the schedule is sure to save. Whether a bundle passed without
            # any is kept is settled after this loop, so it never ends the turn of the held ones.
            skipped = partial_skip if b.cursor == base_cursor else 0
            return b.status in {"complete", "partial"} and len(b.items) > skipped

        def price_stalled() -> bool:
            # An unresolved price run holds the cursor, and nothing else in this pull moves it.
            return price_unresolved() and not any(map(delivers, verified))

        while True:
            if position == len(queue):
                # No new row was read: the held ones are read again, oldest failure first.
                if any(map(delivers, verified)):
                    break
                extra = list(deferred_failed)
                held_keys.update(k for _, k, _ in extra)
                deferred_failed = []
                if stalled_replays is None and self._owns_components() and price_stalled():
                    # So are the ones behind the cursor; none past the unresolved price run is read.
                    stalled_replays = [t for t in waiting_replays() if t[1] < min(price_keys)]
                    replay_keys.update(t[1] for t in stalled_replays)
                    behind = behind | {t[1] for t in stalled_replays}
                    extra += stalled_replays
                if not extra:
                    break
                queue += in_turn(extra)  # both groups share the reread limit and the read budget
            finished, key, entry = queue[position]
            position += 1
            is_replay = key in replay_keys
            if is_replay:
                if hold.rereads >= VOLUME_COMPONENTS_MAX_REREADS:
                    continue  # the rest is read by later pulls
                if any(len(b.items) > (partial_skip if b.cursor == base_cursor else 0)
                       and b.cursor not in replay_keys for b in verified):
                    continue  # new rows go first
            if (verified or hold.rereads) and deadline is not None and time.monotonic() >= deadline:
                # Budget spent between bundles: the rest stays pending behind the cursor.
                unverified_pending = True
                break
            if remaining <= 0:
                unverified_pending = True
                break
            raw_entry_run_id = _raw_run_id(entry)
            is_component_entry = self.source_type == "market" and _is_component_run_id_candidate(raw_entry_run_id)
            if is_component_entry and not _is_valid_component_run_id(raw_entry_run_id):
                logger.error("volume components %r has invalid legacy run_id; isolating", raw_entry_run_id)
                unreadable.add(key)
                isolated_component_keys.add(key)
                self._send_back(self._component_key(transport, entry), failed=True)
                continue
            skip = partial_skip if key == base_cursor else 0
            claimed, admitted, reserved_bytes = set(hold.claimed), set(hold.admitted), hold.reserved_bytes  # returned if this bundle cannot be read
            retrying = key in rotating or (key in held_keys and position > len(pending))
            if retrying and hold.rereads >= VOLUME_COMPONENTS_MAX_REREADS:
                unreadable.add(key)
                isolated_component_keys.add(key)
                continue  # the failure order gives the others their turn in a later pull
            replayed_component = is_replay and is_component_entry
            has_later_bundle = (not is_replay) and any(k > key for _, k, _ in pending)
            # A bad bundle must not end a pull that still has something else to recover.
            isolate_component_errors = is_component_entry and bool(
                replays or has_later_bundle or verified or deferred_failed or isolated_component_keys)
            if (not is_replay and not retrying and is_component_entry and (has_later_bundle or deferred_failed)
                    and self._turn(transport, entry)[1]):
                logger.error(
                    "volume components %s previously failed; isolating to advance later bundles",
                    raw_entry_run_id,
                )
                unreadable.add(key)
                isolated_component_keys.add(key)
                deferred_failed.append((finished, key, entry))
                continue
            if retrying:
                unreadable.discard(key)
                isolated_component_keys.discard(key)
                hold.rereads += 1
            hold.rereads += replayed_component  # charged before the first read, so a failed one counts too
            try:
                if self._priority_latest_enabled() and priority_state.get("items") and key < str(priority_state.get("key") or ""):
                    scope = self._metadata_scope(transport)
                    entry_sig = json.dumps(dict(entry), sort_keys=True, separators=(",", ":"))
                    cache_key = (*scope, entry_sig)
                    digest_lower = str(entry.get("bundle_sha256") or "").lower()
                    memo_key = (*scope, str(entry.get("run_id") or ""), digest_lower)
                    with _METADATA_CACHE_LOCK:
                        in_cache = cache_key in _METADATA_CACHE
                        memo_val = _PRIORITY_TRADE_DATE_MEMO.get(memo_key)
                    if (
                        not in_cache
                        and isinstance(memo_val, tuple)
                        and len(memo_val) >= 3
                        and memo_val[1] == entry_sig
                        and isinstance(memo_val[2], Mapping)
                        and memo_val[2]
                        and str(memo_val[0]) == str(priority_state.get("trade_date") or "")
                        and all(str(item_id) in priority_state["items"] for item_id in memo_val[2])
                    ):
                        finished_dt = _utc(entry.get("finished_at"), "index finished_at")
                        verified.append(
                            VerifiedBundle(
                                source_id=self.source_id,
                                date=str(entry.get("date") or ""),
                                run_id=str(entry.get("run_id") or ""),
                                finished_at=finished_dt,
                                manifest={
                                    "source_id": self.source_id,
                                    "run_id": str(entry.get("run_id") or ""),
                                    "status": "complete",
                                    "finished_at": _iso(finished_dt),
                                    "bundle_sha256": str(entry.get("bundle_sha256") or ""),
                                },
                                manifest_items={},
                                items=(),
                                raw_bytes={},
                                cursor=key,
                            )
                        )
                        acknowledged_only_keys.add(key)
                        window_stops[key] = 0
                        continue
                metadata_bundle = None
                if self.source_type == "market" and self.dataset in PRIORITY_LATEST_DATASETS:
                    metadata_bundle = self._verified_metadata(transport, entry)
                    if metadata_bundle.status == "complete":
                        try:
                            # Validate the entire bundle before any capped prefix is emitted.
                            # An invalid tail must not leave a partly admitted price bundle.
                            for row in metadata_bundle.items:
                                fetched = _utc(row.get("fetched_at"), "fetched_at")
                                stated = row.get("published_at")
                                published = _utc(stated, "published_at", allow_rfc2822=True) if stated else fetched
                                self._market_event_time(str(row["id"]), row, stated, published, fetched)
                        except MarketTimeEvidenceError as exc:
                            if is_component_entry:
                                raise
                            rejection = self._record_market_rejection(metadata_bundle, exc)
                            rejected.append(rejection)
                            rejected_keys.add(key)
                            # Empty traversal entry advances only the sweep, never a data ack.
                            verified.append(replace(metadata_bundle, items=()))
                            window_stops[key] = 0
                            continue
                if (self.source_type == "market" and self.dataset not in PRIORITY_LATEST_DATASETS
                        and self.dataset not in SURVIVORSHIP_EVIDENCE_DATASETS
                        and self.dataset != CORPORATE_ACTION_DATASET):
                    candidate = self._verified_metadata(transport, entry)
                    day = candidate.breadth_backfill_day
                    if day and candidate.status != "paused":
                        # Manifest, items digest and id coverage are already verified. Only the
                        # retained row consumes raw-read and delivery budget, even at cap one.
                        try:
                            candidate = self._breadth_backfill(candidate, day)
                        except SourceEvidenceError as exc:
                            rejected_items.append({
                                "source_id": self.source_id, "run_id": candidate.run_id,
                                "cursor": key, "trade_date": day, "reason": str(exc)[:300],
                            })
                            # An unparseable historical page can stay broken forever.
                            # Check emptiness before dropping any rows. A later retry
                            # has its own finished_at cursor and is still eligible.
                            reason = str(candidate.manifest.get("reason") or "").strip()
                            parse_failure = (candidate.status == "partial" and not candidate.items
                                             and reason.partition(":")[0] == "parse_failed")
                            if candidate.status == "complete" or parse_failure:
                                rejected_keys.add(key)
                                resolution = "rejected_breadth_parse_failure" if parse_failure else ""
                                verified.append(replace(candidate, items=(), resolution=resolution))
                                window_stops[key] = 0
                                continue
                            candidate = replace(candidate, items=())
                    metadata_bundle = candidate
                    if candidate.status == "complete":
                        kept_rows = []
                        for row in candidate.items:
                            try:
                                fetched = _utc(row.get("fetched_at"), "fetched_at")
                                stated = row.get("published_at")
                                published = _utc(stated, "published_at", allow_rfc2822=True) if stated else fetched
                                if row.get("trade_date"):
                                    self._market_event_time(str(row["id"]), row, stated, published, fetched)
                            except MarketTimeEvidenceError as exc:
                                rejected_items.append({
                                    "source_id": self.source_id, "run_id": candidate.run_id, "cursor": candidate.cursor,
                                    "item_id": exc.item_id, "trade_date": str(row.get("trade_date")),
                                    "reason": exc.reason, "fetched_at": str(row.get("fetched_at")),
                                    "detail": str(exc)[:300]})
                                continue
                            kept_rows.append(row)
                        if len(kept_rows) != len(candidate.items):
                            metadata_bundle = replace(candidate, items=tuple(kept_rows))
                if self.source_type != "market" and metadata_bundle is None:
                    # An item whose published_at is after its fetched_at is rejected alone with its
                    # reason; it is never stored. Rejected rows keep their manifest position and their
                    # raw is hash-verified in the same ordered window as kept rows, so the existing
                    # partial cursor (``|items=n``) carries per-item progress across read budgets.
                    candidate = self._verified_metadata(transport, entry)
                    rejected_ids = self._nonmarket_rejected_ids(candidate)
                    if rejected_ids:
                        window_rows = candidate.items[skip:skip + remaining]
                        new = sum(1 for row in window_rows if str(row["id"]).strip() in rejected_ids)
                        if pending_rejections and pending_rejections + new > NON_MARKET_REJECTED_ITEMS_PER_PULL:
                            # Every rejection is recorded: this bundle waits for the next pull.
                            rejection_bound_hit = unverified_pending = True
                            break
                        pending_rejections += new
                        metadata_bundle = replace(candidate, rejected_ids=rejected_ids)
                if self._priority_latest_enabled() and priority_state.get("items") and key <= str(priority_state.get("key") or ""):
                    metadata_bundle = metadata_bundle or self._verify_ordered_bundle(
                        transport, expected_source_id=self.source_id, entry=entry, item_window=(0, 0))
                    if (metadata_bundle.items and _bundle_trade_date(entry, metadata_bundle.items) == priority_state.get("trade_date")
                            and all(str(row["id"]) in priority_state["items"] for row in metadata_bundle.items)):
                        # Every identity of this session was persisted by the newer priority run.
                        # Older revisions must not overwrite a subsequently delivered correction.
                        verified.append(replace(metadata_bundle, items=()))
                        acknowledged_only_keys.add(key)
                        window_stops[key] = 0
                        continue
                if is_component_entry:
                    metadata_bundle = metadata_bundle or self._verified_metadata(transport, entry)
                    component_key = self._component_key(transport, entry)
                    self._remember_component_rows(component_key, metadata_bundle)
                    has_later_non_component = (not is_replay) and any(
                        k > key and not _is_component_run_id_candidate(_raw_run_id(e))
                        for _, k, e in pending
                    )
                    metadata_bundle = self._components_to_store(
                        metadata_bundle,
                        hold,
                        transport=transport,
                        replay=is_replay,
                        first_page_cap=remaining,
                        page_cap=total_cap,
                        deadline=deadline,
                        defer_unavailable=(is_replay or has_later_non_component),
                        report_bundle=lambda entry=entry: self._verified_metadata(transport, entry),
                    )
                    if key in hold.refused:
                        self._read_again(component_key)
                    with _COMPONENT_LOCK:
                        if key in hold.unproven:
                            _COMPONENT_PROVING[component_key] = None  # keeps its turn until it is judged
                            while len(_COMPONENT_PROVING) > _COMPONENT_KEYS:
                                _COMPONENT_PROVING.popitem(last=False)
                        else:
                            _COMPONENT_PROVING.pop(component_key, None)
                    if is_replay and key not in hold.unproven and (
                            metadata_bundle is not None and not metadata_bundle.items):
                        self._send_back(component_key)
                    if metadata_bundle is None:
                        unverified_pending = True
                        break
                    if metadata_bundle.status == "paused":
                        # No symbol list: the bundle stays pending and the pull reports why.
                        verified.append(metadata_bundle)
                        window_stops[key] = 0
                        unverified_pending = True
                        break
                    if metadata_bundle.status == "complete" and not metadata_bundle.items:
                        # Nothing left to store: consumed without rows, a verified no-new-data bundle.
                        if not is_replay:
                            verified.append(metadata_bundle)
                            acknowledged_only_keys.add(key)
                            window_stops[key] = 0
                        continue
                if (
                    self.source_type == "market"
                    and skip == 0
                    and (
                        self.dataset in SURVIVORSHIP_EVIDENCE_DATASETS
                        or str(entry.get("run_id") or "").startswith("status-recollect-")
                    )
                ):
                    metadata_bundle = metadata_bundle or self._verified_metadata(transport, entry)
                    if (
                        metadata_bundle.status == "complete"
                        and metadata_bundle.items
                        and self._find_persisted_identical_bundle(
                            metadata_bundle, persisted_only=_DEFER_ACK.get(),
                        ) is not None
                    ):
                        # Identical re-delivered survivorship auxiliary bundle: already persisted
                        # in raw boundary and keyed store. Advance cursor with zero new files/bytes.
                        verified.append(replace(metadata_bundle, items=(), resolution="identical_bundle_skipped"))
                        acknowledged_only_keys.add(key)
                        identical_skipped_keys.add(key)
                        window_stops[key] = 0
                        continue
                partial_checked = False
                if self.source_type == "market":
                    # Resolve a producer-partial bundle from verified metadata before any raw read.
                    if metadata_bundle is None and entry.get("status") in (None, "partial"):
                        metadata_bundle = self._verified_metadata(transport, entry)
                    if metadata_bundle is not None and metadata_bundle.status == "partial":
                        partial_checked = True
                        early = self._resolve_partial_bundle(transport, metadata_bundle, source_entries, deadline)
                        if early is not None:
                            verified.append(replace(metadata_bundle, items=(), resolution=early[0]))
                            acknowledged_only_keys.add(key)
                            window_stops[key] = 0
                            if early[1] is not None:
                                closures.append(early[1])
                            continue
                with _METADATA_CACHE_LOCK:
                    # The bundle whose raw rows this pull windows is the one being backfilled.
                    reading_set = _HISTORY_READING.setdefault(self._metadata_scope(transport), set())
                    if len(reading_set) < VERIFIED_METADATA_CACHE_ENTRIES:
                        reading_set.add((str(entry.get("date") or ""), str(entry.get("run_id") or "")))
                if metadata_bundle is not None:
                    bundle = _verify_raw_window(
                        transport, metadata_bundle, item_window=(skip, skip + remaining), deadline=deadline,
                        raw_read_concurrency=(self.history_raw_read_concurrency
                                              if self.source_type == "market" else 1))
                    if bundle.rejected_ids:
                        bundle = _without_rejected_raw(bundle)
                else:
                    bundle = self._verify_ordered_bundle(
                        transport, expected_source_id=self.source_id, entry=entry, item_window=(skip, skip + remaining),
                        deadline=deadline,
                        raw_read_concurrency=self.history_raw_read_concurrency if self.source_type == "market" else 1,
                    )
                if is_component_entry:
                    # Rows are built after this loop; a bad one there would abort every later pull.
                    for row in bundle.items:
                        self._record(bundle, row, trace_id=trace_id)
            except TimeoutError as exc:
                if isolate_component_errors:  # a slow one must not stay in front of the others
                    self._send_back(self._component_key(transport, entry), failed=True)
                    hold.claimed, hold.admitted, hold.reserved_bytes = claimed, admitted, reserved_bytes
                    logger.error("volume components %s timed out: %s", raw_entry_run_id, exc)
                    unreadable.add(key)
                    isolated_component_keys.add(key)
                    if deadline is not None and time.monotonic() >= deadline:
                        if not is_replay:
                            unverified_pending = True
                        break
                    if not has_later_bundle and not is_replay:
                        unverified_pending = True
                    continue
                # A later bundle cut by the shared deadline before any of its rows verified
                # keeps the already verified prefix; that bundle stays pending (no skip, no
                # forged completion). With nothing verified yet, the timeout is not progress.
                if verified and deadline is not None and time.monotonic() >= deadline:
                    hold.claimed, hold.admitted, hold.reserved_bytes = claimed, admitted, reserved_bytes
                    unverified_pending = True
                    break
                raise
            except (SourceEvidenceError, OSError) as exc:
                if is_component_entry:
                    self._forget_component(transport, entry)
                if not isolate_component_errors:
                    raise
                self._send_back(self._component_key(transport, entry), failed=True)
                logger.error("volume components %s cannot be read: %s", raw_entry_run_id, exc)
                hold.claimed, hold.admitted, hold.reserved_bytes = claimed, admitted, reserved_bytes  # another copy of these rows may be readable
                unreadable.add(key)
                isolated_component_keys.add(key)
                if not has_later_bundle and not is_replay:
                    unverified_pending = True
                continue
            if replayed_component and bundle.raw_bytes:
                self._read_again(self._component_key(transport, entry))
            verified.append(bundle)
            window_stops[bundle.cursor] = skip + remaining
            if bundle.rejected_ids and all(str(row["id"]).strip() in bundle.rejected_ids
                                           for row in bundle.items[skip:]):
                # No deliverable row remains: traversal only, never retried forever.
                acknowledged_only_keys.add(bundle.cursor)
            if bundle.status in {"partial", "paused"} and not partial_checked:
                resolution = self._resolve_partial_bundle(transport, bundle, source_entries, deadline)
                if resolution is not None:
                    # Acknowledged without delivering its rows (traversal only, like a rejected bundle).
                    verified[-1] = replace(bundle, items=(), resolution=resolution[0])
                    window_stops[bundle.cursor] = 0
                    acknowledged_only_keys.add(bundle.cursor)
                    if resolution[1] is not None:
                        closures.append(resolution[1])
                    continue
            if bundle.verified_through is not None:
                # Read budget exhausted mid-window: later rows/bundles stay pending.
                unverified_pending = True
                break
            if bundle.status in {"paused", "partial"}:
                # Material after an unresolved bundle must remain pending.
                unverified_pending = True
                if key in price_keys and (deferred_failed or (self._owns_components() and price_stalled())):
                    del queue[position:]  # nothing past it is read; the ones before it get a turn
                    continue
                if retrying or (stalled_replays and key in replay_keys):
                    continue  # one of those: the others still get theirs
                break
            if bundle.status != "paused":
                remaining -= max(len(bundle.items) - skip, 0)

        if stalled_replays or (held_keys and (not replays or price_keys)):
            verified.sort(key=lambda b: b.cursor)  # a retried bundle was read after later ones
        elif replays:
            # Waiting bundles read out of turn still settle in cursor order; replays keep their places.
            ahead_in_order = iter(sorted((b for b in verified if b.cursor not in behind), key=lambda b: b.cursor))
            verified = [b if b.cursor in behind else next(ahead_in_order) for b in verified]
        all_records: list[SourceRecord] = []
        paused: list[str] = []
        for bundle in verified:
            if bundle.status == "paused" and not bundle.resolution:
                paused.append(f"{bundle.run_id}:{bundle.manifest.get('paused_reason') or 'paused'}")
                break
            skip = partial_skip if bundle.cursor == base_cursor else 0
            stop = min(len(bundle.items), window_stops[bundle.cursor])
            if bundle.verified_through is not None:
                stop = min(stop, bundle.verified_through)
            for row in bundle.items[skip:stop]:
                if bundle.rejected_ids and str(row["id"]).strip() in bundle.rejected_ids:
                    continue
                all_records.append(self._record(bundle, row, trace_id=trace_id))

        # The caller's output cap covers raw + derived feature/theme records together. Shrink the
        # raw budget until both fit; derived rows are acknowledged (ledger / emission
        # markers) only if actually returned, so a capped expansion stays pending.
        pending_entries = pending
        budget = total_cap
        while True:
            records, next_cursor, raw_plan = self._select_raw(
                verified, all_records, cursor, budget, skips={base_cursor: partial_skip} if partial_skip else {},
                stops=window_stops, behind=behind,
            )
            cut = verified[-1] if verified and verified[-1].verified_through is not None else None
            if cut is not None and cut.cursor not in behind and len(records) == len(all_records):
                # Everything verified is returned; resume exactly where the budget stopped.
                next_cursor = f"{cut.cursor}{_PARTIAL_CURSOR_MARK}{cut.verified_through}"
            blocked_weeks = self._blocked_theme_weeks(
                verified=verified, pending_entries=pending_entries, next_cursor=next_cursor, paused=bool(paused),
            )
            plan = self._plan_governed_features(records, blocked_theme_weeks=blocked_weeks)
            # Already-acknowledged replays are idempotent and droppable; only pending
            # rows must fit alongside the raw items.
            pending_derived = (
                sum(1 for r in plan.rows if not plan.is_acked(r))
                + sum(1 for r in plan.theme_rows if not plan.is_theme_acked(r))
            )
            overflow = pending_derived + len(records) - total_cap
            if overflow <= 0 or budget <= 0:
                break
            budget = max(min(budget - 1, total_cap - pending_derived), 0)
        if not records and all_records and budget < total_cap:
            # Even one bundle's expansion cannot fit alongside its raw items. Persist its
            # posts to the durable ledger and return only the (capped) derived rows; raw
            # items and the cursor stay put, and the unacknowledged rows flush on later
            # pulls until the bundle's raw items fit.
            first = next((b for b in verified if b.status != "paused"), None)
            if first is not None:
                first_skip = partial_skip if first.cursor == base_cursor else 0
                # Only the raw window verified by this pull may contribute to
                # derived rows, even when a bundle exceeds the public cap.
                candidate = list(all_records[: min(max(len(first.items) - first_skip, 0), total_cap)])
                candidate_cursor = (
                    first.cursor
                    if first_skip + len(candidate) >= len(first.items) and not first.unresolved_partial
                    else f"{first.cursor}{_PARTIAL_CURSOR_MARK}{first_skip + len(candidate)}"
                )
                blocked_weeks = self._blocked_theme_weeks(
                    verified=verified, pending_entries=pending_entries,
                    next_cursor=candidate_cursor, paused=bool(paused),
                )
                plan = self._plan_governed_features(candidate, blocked_theme_weeks=blocked_weeks)
        limit = max(total_cap - len(records), 0)
        selected = self._select_feature_rows(plan, limit)
        selected_themes = self._select_theme_rows(plan, max(limit - len(selected), 0))
        if _DEFER_ACK.get():
            feature_records = feature_rows_to_records(selected, connector_id=self.connector_id,
                                                     trace_id=trace_id, license_scope=self.license_scope)
            theme_records = self._theme_rows_to_records(selected_themes, trace_id=trace_id)
            derived_records = (*feature_records, *theme_records)
            feature_rejected = plan.rejected
        else:
            derived_records, feature_rejected = self._commit_governed_features(
                plan, limit=limit, trace_id=trace_id, include_themes=True,
            )
        # Cache the verified window even for a feature-only capped delivery.
        # Its provenance must already resolve; this cache is not a cursor ack.
        self._write_raw(
            [(b, {}) for b in verified if b.status != "paused" and b.cursor not in rejected_keys and b.cursor not in identical_skipped_keys],
            records,
        )
        pending_rows = (
            sum(1 for r in plan.rows if not plan.is_acked(r))
            + sum(1 for r in plan.theme_rows if not plan.is_theme_acked(r))
        )
        ahead = [b for b in verified if b.cursor not in behind]
        complete = not unverified_pending and (not ahead or next_cursor == ahead[-1].cursor) and max(total_cap - len(records), 0) >= pending_rows
        # A replay the output cap cut short is not stored yet, although the cursor lies past it.
        cut_replays: set[str] = set()
        listed = 0
        for b in verified:
            listed += sum(1 for row in b.items[:window_stops.get(b.cursor, len(b.items))]
                          if str(row["id"]).strip() not in b.rejected_ids)
            if b.cursor in behind and (listed > len(records) or window_stops.get(b.cursor, 0) < len(b.items)):
                cut_replays.add(b.cursor)
        complete = complete and not cut_replays
        # Component bundles whose every admitted row is in this delivery or already stored.
        reached, reached_skip = _split_cursor(next_cursor)
        stored_bundles = [
            b for b in verified
            if b.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX) and b.status == "complete"
            and b.cursor not in (
                hold.refused | hold.damaged | hold.damaged_run_caches
                | isolated_component_keys | hold.symbol_list_blocked | cut_replays
            )
            and reached is not None and b.cursor <= reached
            and not (b.cursor == reached and reached_skip)
        ]
        # A cache this pull could not complete (cut off earlier, the list shrank since) is not sealed.
        unfinished = {
            b.cursor for b in stored_bundles
            if self._raw_bundle_path(b).is_dir() and not self._component_cache_intact(b, complete=True)
        }
        if store_busy and not verified and not any(key <= (base_cursor or "") for key, _ in source_entries):
            complete = False  # only components wait: nothing was proven
        if replay:
            next_cursor = cursor  # a replay never moves the cursor backwards
        latest_key, latest_entry = max(source_entries, key=lambda pair: pair[0]) if source_entries else (None, None)
        boundary = (ahead[-1] if ahead and ahead[-1].cursor == latest_key
                    and latest_key not in rejected_keys else None)
        # With the components left out, the cursor may already stand on one, past the newest price run.
        at_latest = cursor == latest_key or bool(store_busy and latest_key and str(base_cursor or "") >= latest_key)
        if not records and not derived_records and not verified and at_latest and cursor and (
                not partial_cursor or store_busy):
            # The cache alone cannot acknowledge a configured delivery; the
            # persistence owner must also have committed this exact boundary.
            try:
                boundary = self._verify_ordered_bundle(transport, expected_source_id=self.source_id,
                    entry=latest_entry, item_window=(0, 0))
            except (SourceEvidenceError, OSError) as exc:
                if not _is_component_run_id_candidate(_raw_run_id(latest_entry)):
                    raise
                logger.error("volume components %s cannot be read again: %s", latest_entry.get("run_id"), exc)
                self._send_back(self._component_key(transport, latest_entry), failed=True)
                unreadable.add(latest_key)
            if boundary is not None and _is_component_run_id_candidate(boundary.run_id):
                boundary = (replace(boundary, items=()) if latest_key in (
                    self._deferred_components() if self._owns_components() else set()) | hold.refused
                            else self._components_view(boundary))
        # A volume-components run never updates status.json, which keeps naming the newest price run.
        host_run = boundary
        if boundary is not None and _is_component_run_id_candidate(boundary.run_id):
            host_run = None
            _, price_entry = max(
                (pair for pair in source_entries
                 if not _is_component_run_id_candidate(_raw_run_id(pair[1]))),
                key=lambda pair: pair[0], default=(None, None))
            if price_entry is not None:
                # It may have been rejected in an earlier pull, so its rows are judged again here.
                price_run = self._verified_metadata(transport, price_entry)
                if _is_complete_price_run(price_run, self.source_id):
                    try:
                        self._validate_priority_bundle_rows(price_run)
                        host_run = price_run
                    except MarketTimeEvidenceError:
                        pass  # a rejected price run cannot vouch for status.json
        # The components store is busy and the cursor already stands on a component: the newest price run
        # is judged by its own persisted boundary, and the component progress stays as it is.
        price_boundary_held = bool(
            store_busy and not verified and not records and at_latest and cursor != latest_key
            and boundary is not None and boundary.cursor == latest_key
            and _is_component_run_id_candidate(str(base_cursor).partition("#")[2])
            and self._has_verified_boundary(boundary, persisted_only=_DEFER_ACK.get())
        )
        observed = observed_from_collector_status(
            self.read_status(), source_id=self.source_id,
            cursor=boundary.cursor if price_boundary_held else next_cursor,
            cadence_seconds=self._health_cadence_seconds(), verified_bundle=boundary,
            delivery_complete=complete and not feature_rejected, host_run_bundle=host_run,
        )
        if price_boundary_held:
            observed = {**observed, "freshness": {**observed["freshness"], "cursor": next_cursor}}
        if rejected:
            observed = {**observed, "rejected_bundles": rejected}
        resolved = [{"run_id": b.run_id, "resolution": b.resolution} for b in verified if b.resolution]
        if resolved:
            observed = {**observed, "resolved_partial_bundles": resolved}
        if closures and not _DEFER_ACK.get():
            self._record_market_closures(closures)
        rejected_items.extend(self._consumed_rejections(verified, next_cursor, base_cursor, partial_skip))
        if rejected_items:
            observed = {**observed, "rejected_items": rejected_items, "rejected_item_count": len(rejected_items)}
        # Another source never judges, or is degraded by, the component copies of this one.
        owns_components = self._owns_components()
        _, sym_status = _parse_intraday_symbol_list() if owns_components else ((), "ok")
        has_component_entries = owns_components and any(
            _is_component_run_id_candidate(_raw_run_id(e)) for _, e in source_entries
        )
        deferred_now, queue_damaged = self._read_deferred_components() if owns_components else (set(), False)
        waiting = deferred_now - hold.admitted
        # Judged before rows held back for capacity or a damaged copy are added: those stay degraded,
        # yet the verified traversal past them must still be acknowledged.
        base_healthy = observed["health_state"] == "healthy"
        # Waiting for a reason other than this pull's capacity check. A busy store is its own reason:
        # nothing queued can be judged until it is free, and it holds back no price acknowledgement.
        queued_behind_busy = set(waiting) if store_busy else set()
        stuck = waiting - hold.refused - queued_behind_busy
        waiting |= hold.refused
        unqueued: set[str] = set()
        if owns_components:
            unqueued = self._unqueued_components(
                transport, source_entries, base_cursor,
                waiting | hold.refused | hold.damaged | unreadable | isolated_component_keys | {b.cursor for b in verified},
                hold, deadline)
        waiting |= unqueued
        symbol_list_waiting = set(hold.symbol_list_blocked)
        unjudged: set[str] = set(hold.unproven)
        if owns_components:
            store = str(self._raw_root())
            with _COMPONENT_LOCK:
                for key in hold.admitted | hold.unproven:
                    _COMPONENT_REFUSED.pop((store, key), None)
                for key in hold.refused - hold.unproven:
                    _COMPONENT_REFUSED[(store, key)] = None
                    while len(_COMPONENT_REFUSED) > _COMPONENT_KEYS:
                        _COMPONENT_REFUSED.popitem(last=False)
                # Only a bundle a store check refused counts as waiting for room.
                unchecked_keys = {key for key in waiting if (store, key) not in _COMPONENT_REFUSED}
        if waiting:
            # A bundle whose last read failed, or one not read yet, is not a capacity refusal.
            for key, entry in source_entries:
                if key not in waiting or key in hold.refused:
                    continue
                if self._turn(transport, entry)[1]:
                    unreadable.add(key)
                elif sym_status in {"invalid", "unavailable"} and key in unqueued:
                    symbol_list_waiting.add(key)
                elif key in unqueued and self._listed_rows_state(self._component_key(transport, entry)) is None \
                        and _intraday_symbol_codes():
                    unjudged.add(key)
        if owns_components:
            unjudged |= unchecked_keys - unreadable - symbol_list_waiting - queued_behind_busy
        scan_read_counter = [0]
        if owns_components:
            for b in verified:
                if (_is_component_run_id_candidate(b.run_id)
                        and b.cursor not in isolated_component_keys):
                    hold.invalidate_cache(self._raw_bundle_path(b))
            unsealed, unverified, missing_caches, unchecked, scanned_damaged_runs = (
                self._scan_component_caches_and_runs(
                    hold.claimed,
                    {f"bundle-{b.run_id}" for b in stored_bundles if b.cursor not in hold.unmatched},
                    read_counter=scan_read_counter,
                    budget=VOLUME_COMPONENTS_REFERENCE_SCAN_BYTES,
                    sealed_memo=hold.sealed_memo,
                    manifest_memo=hold.manifest_memo,
                    raw_file_memo=hold.raw_file_memo,
                )
            )
        else:
            unsealed, unverified = set(), set()
            missing_caches, unchecked, scanned_damaged_runs = set(), 0, set()
        unverified |= missing_caches
        unverified -= {self._raw_bundle_path(b).name for b in verified if b.cursor in unfinished | hold.damaged}
        if unchecked:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], f"collector_volume_components_references_unchecked:{unchecked}")}
        if unverified:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], f"collector_volume_components_cache_unverified:{len(unverified)}")}
        if unsealed:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], f"collector_volume_components_rows_unstored:{len(unsealed)}")}
        if unfinished - hold.damaged:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], f"collector_volume_components_cache_unverified:{len(unfinished - hold.damaged)}")}
        if hold.damaged:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], f"collector_volume_components_cache_unverified:{len(hold.damaged)}")}
        damaged_runs = set(hold.damaged_runs) | scanned_damaged_runs
        if damaged_runs:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], f"collector_volume_components_run_damaged:{len(damaged_runs)}")}
        if queue_damaged:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], "collector_volume_components_queue_damaged:1")}
        # Official rows exist that are not stored, or not yet judged: never reported as healthy.
        for reason, keys in (("capacity_full", waiting - unreadable - unjudged - symbol_list_waiting - queued_behind_busy),
                             ("unjudged", unjudged),
                             ("unreadable", unreadable)):
            if keys:
                observed = {**observed, "health_state": "degraded",
                            "reasons": (*observed["reasons"], f"collector_volume_components_{reason}:{len(keys)}")}
        symbol_list_degraded = bool(
            owns_components
            and sym_status in {"invalid", "unavailable"}
            and (symbol_list_waiting or (sym_status == "invalid" and has_component_entries))
        )
        latest_price = max((key for key, entry in source_entries
                            if not _is_component_run_id_candidate(_raw_run_id(entry))), default=None)
        # While a price run lies past the cursor, a bad symbol list, queue or preserved damaged run only
        # degrades health: what is passed without rows gets no receipt, so it is replayed after repair.
        price_behind = latest_price is not None and latest_price > str(base_cursor or "")
        component_hold = not price_behind and bool(
            queue_damaged or symbol_list_degraded or hold.damaged_run_caches)
        no_new_data = bool(verified and boundary is not None
                           and all(b.cursor in acknowledged_only_keys | rejected_keys for b in verified) and complete
                           and not records and not derived_records and not feature_rejected
                           # A verified step towards a price run is kept past a bundle that cannot be read:
                           # failing it would leave the cursor, and the idle replay behind it, stuck.
                           and (not unreadable or (price_behind and next_cursor != cursor))
                           and not component_hold and base_healthy
                           and (next_cursor != cursor or not stuck))
        if owns_components and sym_status == "no_twse" and has_component_entries:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], f"collector_volume_components_no_twse_symbols:{VOLUME_COMPONENT_SYMBOLS_ENV}")}
        if ((unverified_pending or not complete) and verified and any(b.rejected_ids for b in verified)
                and not records and not derived_records and not feature_rejected
                and all(b.cursor in acknowledged_only_keys or b.rejected_ids for b in verified)
                and next_cursor != cursor and _split_cursor(next_cursor)[0] == verified[-1].cursor):
            # A verified prefix (whole bundles or the manifest-ordered rows of one) holding only
            # rejected items was consumed before the per-pull rejection bound, the read deadline
            # or the output cap (max_records) stopped the pull: it holds no deliverable data, so
            # it is acknowledged and the rest continues next pull. Health stays as observed.
            no_new_data = True
            reason = ("collector_rejection_bound_continuation" if rejection_bound_hit
                      else "collector_rejection_deadline_continuation" if unverified_pending
                      else "collector_rejection_output_cap_continuation")
            observed = {**observed, "continuation_pending": True, "reasons": (*observed["reasons"], reason)}
        elif not records and not derived_records and not feature_rejected:
            # A verified prefix that stores nothing (already stored, or refused for capacity) is
            # committed up to the first bundle that is not proven, unreadable or paused. Failing it
            # would read the same prefix on every retry, hold back the price cursor and never reach
            # the replays behind it. Nothing unproven is passed or signed off, and a passed bundle
            # without a receipt is still found. With no step forward the pull stays refused.
            prefix = [b for b in ahead if b.status != "paused" or b.resolution]
            if (prefix and (unverified_pending or not complete)
                    and all(b.cursor in acknowledged_only_keys | rejected_keys for b in prefix)
                    and all(_is_component_run_id_candidate(b.run_id) for b in ahead if b not in prefix)
                    and next_cursor == prefix[-1].cursor != cursor
                    and (price_behind or not (symbol_list_degraded or hold.damaged_run_caches))):
                no_new_data = True
                reason = ("collector_volume_components_deadline_continuation"
                          if any(_is_component_run_id_candidate(b.run_id) for b in prefix)
                          else "collector_verified_prefix_continuation")
                observed = {**observed, "continuation_pending": True, "reasons": (*observed["reasons"], reason)}
        if not records and not derived_records and not verified and source_entries and cursor and (
                not partial_cursor or store_busy):
            # Revalidate the exact consumed boundary over the guarded transport. No raw
            # rows are fetched here: the acknowledged cursor represents their previous
            # consumption; manifest hashes and item coverage are verified again.
            if at_latest and boundary is not None:
                if boundary.status == "paused":
                    paused.append(f"{boundary.run_id}:{boundary.manifest.get('paused_reason') or 'paused'}")
                no_new_data = (
                    boundary.status == "complete" and (boundary.cursor == cursor or bool(store_busy)) and complete
                    and base_healthy and not unreadable and not stuck and not queue_damaged
                    and not symbol_list_degraded
                    and host_run is not None
                    and observed["freshness"]["collector_last_run_at"] == _iso(host_run.finished_at)
                    and not feature_rejected
                    and self._has_verified_boundary(boundary, persisted_only=_DEFER_ACK.get())
                )
                if not no_new_data and not waiting - queued_behind_busy and not queue_damaged and not symbol_list_waiting and not unreadable:
                    observed = {**observed, "health_state": "degraded",
                                "reasons": (*observed["reasons"], "collector_consumed_boundary_unverified")}
        if paused:
            observed = {**observed, "health_state": "degraded",
                        "reasons": (*observed["reasons"], *(f"collector_bundle_paused:{r}" for r in paused))}
        if store_busy:
            observed = {**observed, "health_state": "degraded", "reasons": (
                *observed["reasons"], f"collector_volume_components_store_busy:{store_busy}")}
        if symbol_list_degraded:
            reason_tag = f"intraday_symbol_list_{sym_status}:{VOLUME_COMPONENT_SYMBOLS_ENV}"
            if not any(reason_tag in r for r in observed["reasons"]):
                observed = {**observed, "health_state": "degraded",
                            "reasons": (*observed["reasons"], f"collector_volume_components_{reason_tag}")}
        if (self.source_type != "social" and records and not complete and not paused
                and all(b.status == "complete"
                        or (b.status == "partial" and bool(b.resolution) and not b.items)
                        for b in verified)):
            # A verified prefix cut by the output/deadline budget is ready to continue.
            # Resolved empty partials acknowledged by _resolve_partial_bundle count as
            # traversed; unresolved partial/paused bundles still wait for cadence.
            observed = {**observed, "continuation_pending": True}
        if store_busy and next_cursor and _PARTIAL_CURSOR_MARK in next_cursor:
            complete = False  # a capped pull keeps its place inside the components bundle it cannot read yet
        result = CollectorPullResult(
            records=(*derived_records, *records),
            next_cursor=next_cursor,
            bundle_count=len(verified),
            paused_reasons=tuple(paused),
            observed=observed,
            feature_rejected=feature_rejected,
            complete=complete,
            no_new_data=no_new_data,
        )
        if _DEFER_ACK.get():
            undelivered = result  # naming ``result`` in a closure its delivery holds would be a cycle

            def release() -> None:
                if hold.lock is not None:
                    hold.close()
                    hold.released = True

            def acknowledge() -> None:
                if hold.released and hold.lock is None:
                    hold.lock = lock_volume_components(self._raw_root())
                    if hold.lock is None:
                        raise SourceEvidenceError("volume components store is busy; delivery not acknowledged")
                    hold.invalidate_cache()  # the store may have changed since it was judged
                try:
                    self._record_market_closures(closures)
                    self._commit_governed_features(
                        replace(plan, rows=selected, theme_rows=selected_themes),
                        limit=None, trace_id=trace_id, persisted=True, include_themes=True,
                    )
                    if (
                        complete
                        and boundary is not None
                        and next_cursor == boundary.cursor
                        and not feature_rejected
                        and boundary.cursor not in identical_skipped_keys
                        # only the loop below, for copies this pull verified under the lock
                        and not str(boundary.run_id).startswith(VOLUME_COMPONENT_RUN_PREFIX)
                        and not (
                            not verified
                            and no_new_data
                            and self._is_survivorship_aux_bundle(boundary)
                            and not self._raw_bundle_path(boundary).is_dir()
                        )
                    ):
                        self._acknowledge_boundary(boundary)
                    # A price run this delivery moved past on its way into the components keeps its own
                    # receipt, which proves it later while the components store is busy.
                    if not feature_rejected and latest_price is not None and reached is not None:
                        for bundle in verified:
                            if (bundle.cursor == latest_price and bundle.status == "complete"
                                    and (bundle.cursor != next_cursor or not complete) and bundle.cursor not in identical_skipped_keys
                                    and (reached > bundle.cursor or not reached_skip)
                                    and self._raw_bundle_path(bundle).is_dir()):
                                self._acknowledge_boundary(bundle)
                    unstored: set[str] = set()
                    for bundle in stored_bundles:
                        self._acknowledge_boundary(bundle)
                        cache = self._raw_bundle_path(bundle)
                        if (self._cached_rows_unstored(bundle)
                                or (cache.is_dir() and not (cache / "persisted_boundary.json").is_file())):
                            unstored.add(bundle.cursor)  # not verified and sealed yet: keeps waiting
                            self._defer_components(bundle.cursor)
                    deferred_now, queue_damaged = self._read_deferred_components()
                    done = (({b.cursor for b in stored_bundles} - hold.unmatched - unstored)
                            & deferred_now)
                    if done and not queue_damaged:
                        self._save_deferred_components(deferred_now - done)
                    self.save_resume_cursor(undelivered)
                finally:
                    hold.close()
            result = replace(result, delivery=CollectorDelivery(result.records, acknowledge, release))
        else:
            hold.close()
        return result

    # -- partial bundle resolution -------------------------------------------------
    def _resolve_partial_bundle(
        self, transport: BundleTransport, bundle: VerifiedBundle,
        source_entries: Sequence[tuple[str, Mapping[str, Any]]], deadline: float | None,
    ) -> tuple[str, dict[str, Any] | None] | None:
        """Independent evidence that permits traversal of an incomplete bundle.

        Empty reasoned nonmarket failures need a verified later complete run.
        Market empty fetch/parse-failure partials need a later verified complete
        nonempty run of the same source (carrying rows for ``D`` when the partial
        names ``close-D`` or ``backfill-D``); ``no_data_for_date`` partials use a
        both-venue confirmed unscheduled closure (directly for price history, or
        already recorded in ``market_closures.jsonl`` for Taiwan market sources).
        Nonempty partials, paused holds, and the current incomplete boundary wait.
        """
        if (self.source_type == "social"
                and self.source_id in {"collector-tw-threads", "collector-tw-ptt-stock"}
                and bundle.status == "partial" and not bundle.items
                and bundle.manifest.get("reason") in {"parse_zero", "fetch_failed"}):
            # Failed polls are attempts, not historical sessions. Keep this narrow:
            # nonempty partials may contain unique rows and must remain a barrier.
            # Index status only narrows candidates; the complete status, identity,
            # item coverage and digest are proved by the actual bundle metadata.
            for key, entry in sorted(source_entries, key=lambda pair: pair[0]):
                if key <= bundle.cursor or entry.get("status", "complete") != "complete":
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("collector partial recovery exceeded the operation deadline")
                later = self._verified_metadata(transport, entry)
                if later.status == "complete" and later.items:
                    return f"recovered_empty_attempt:{later.run_id}", None
            return None
        if self.source_type != "market":
            # Nonmarket poller contract (superset of the legacy four-source rule).
            # Only an EMPTY partial/paused bundle whose producer recorded a failed
            # or empty poll (reason / paused_reason) may be traversed, and only
            # after a later same-source bundle whose manifest and item coverage
            # are fully verified (never a deadline-cut read). Holds with no
            # producer failure (YouTube timers, paused with no reason), nonempty
            # partials and the current incomplete boundary remain barriers.
            # Other social sources keep their own branch above (no inference).
            if (self.source_type == "social" or bundle.status not in {"partial", "paused"} or bundle.items):
                return None
            legacy = self.source_id in _LEGACY_NONMARKET_RECOVERY_SOURCES
            if not _is_nonmarket_producer_failure(bundle.manifest, any_reason=legacy):
                return None
            for key, entry in sorted(source_entries, key=lambda pair: pair[0]):
                if key <= bundle.cursor or entry.get("status", "complete") != "complete":
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("collector partial recovery exceeded the operation deadline")
                later = self._verified_metadata(transport, entry)
                if later.verified_through is not None or later.status != "complete":
                    continue
                # Previously listed sources: any later verified complete run.
                # Newly covered sources additionally require nonempty data.
                if legacy or later.items:
                    return f"superseded:{later.run_id}", None
            return None
        if bundle.status != "partial":
            return None
        if _is_component_run_id_candidate(bundle.run_id):
            return None
        trade_day = _run_trade_date(bundle.run_id)
        reason = bundle.manifest.get("reason")
        price_source_entries = [
            (k, e) for k, e in source_entries
            if not _is_component_run_id_candidate(_raw_run_id(e))
        ]
        ordered_entries = sorted(price_source_entries, key=lambda pair: pair[0])

        # Nonempty partials stay barriers, except the existing price-history
        # same-trade-date late-data superseding rule (PR #7663).
        if bundle.items:
            if self.source_id not in _PRICE_HISTORY_PEERS or trade_day is None or reason != "late_data":
                return None
            for key, entry in ordered_entries:
                if key <= bundle.cursor or _run_trade_date(str(entry.get("run_id") or "")) != trade_day:
                    continue
                if entry.get("status", "complete") != "complete":
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("collector partial recovery exceeded the operation deadline")
                later = self._verified_metadata(transport, entry)
                if (later.status == "complete" and later.items
                        and any(str(r.get("dataset") or "") != VOLUME_COMPONENT_DATASET for r in later.items)
                        and {str(r.get("trade_date") or "") for r in later.items} == {trade_day}):
                    return f"superseded:{later.run_id}", None
            return None

        # Empty partial with a fetch or parse failure: traverse only after a
        # later verified complete nonempty bundle of the same source (carrying
        # rows for D when the partial names a trade date close-D or backfill-D).
        if _is_market_fetch_or_parse_failure(reason):
            for key, entry in ordered_entries:
                if key <= bundle.cursor or entry.get("status", "complete") != "complete":
                    continue
                if trade_day is not None:
                    entry_day = _run_trade_date(str(entry.get("run_id") or ""))
                    if entry_day is not None and entry_day != trade_day:
                        continue
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("collector partial recovery exceeded the operation deadline")
                later = self._verified_metadata(transport, entry)
                if (later.status != "complete" or not later.items
                        or not any(str(r.get("dataset") or "") != VOLUME_COMPONENT_DATASET for r in later.items)):
                    continue
                if trade_day is not None:
                    if trade_day in {str(r.get("trade_date") or "") for r in later.items}:
                        return f"superseded:{later.run_id}", None
                    continue
                return f"recovered_empty_attempt:{later.run_id}", None
            return None

        if reason != "no_data_for_date" or trade_day is None:
            return None
        for key, entry in ordered_entries:
            if key <= bundle.cursor or entry.get("status", "complete") != "complete":
                continue
            if _run_trade_date(str(entry.get("run_id") or "")) != trade_day:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("collector partial recovery exceeded the operation deadline")
            later = self._verified_metadata(transport, entry)
            if (later.status == "complete" and later.items
                    and any(str(r.get("dataset") or "") != VOLUME_COMPONENT_DATASET for r in later.items)
                    and trade_day in {str(r.get("trade_date") or "") for r in later.items}):
                return f"superseded:{later.run_id}", None
        if self.source_id in _PRICE_HISTORY_PEERS:
            try:
                closure = self._confirm_market_closure(transport, bundle, trade_day, price_source_entries, deadline)
            except TimeoutError:
                raise
            except (SourceEvidenceError, ValueError, OSError):
                closure = None
            if closure is not None:
                return closure
        elif self.source_id.startswith("collector-tw-") and self._has_recorded_market_closure(trade_day):
            has_same_day_data = False
            for _, entry in ordered_entries:
                if _run_trade_date(str(entry.get("run_id") or "")) == trade_day and entry.get("run_id") != bundle.run_id:
                    other = self._verified_metadata(transport, entry)
                    if other.status == "complete" or other.items:
                        has_same_day_data = True
                        break
            if not has_same_day_data:
                for key, entry in ordered_entries:
                    if key <= bundle.cursor or entry.get("status", "complete") != "complete":
                        continue
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError("collector partial recovery exceeded the operation deadline")
                    later = self._verified_metadata(transport, entry)
                    if (later.status == "complete" and later.items
                            and any(str(r.get("dataset") or "") != VOLUME_COMPONENT_DATASET for r in later.items)):
                        return f"market_closure:{trade_day}", None
        for key, entry in ordered_entries:
            if key <= bundle.cursor or entry.get("status", "complete") != "complete":
                continue
            if _run_trade_date(str(entry.get("run_id") or "")) is not None:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("collector partial recovery exceeded the operation deadline")
            later = self._verified_metadata(transport, entry)
            if (later.status == "complete" and later.items
                    and any(str(r.get("dataset") or "") != VOLUME_COMPONENT_DATASET for r in later.items)
                    and trade_day in {str(r.get("trade_date") or "") for r in later.items}):
                return f"superseded:{later.run_id}", None
        return None

    def _has_recorded_market_closure(self, trade_day: str) -> bool:
        """True when ``market_closures.jsonl`` records a both-venue closure for ``trade_day``."""
        required_venues = set(_PRICE_HISTORY_PEERS)
        for rec in read_market_closures(self._market_closures_path().parent):
            if (
                isinstance(rec, Mapping)
                and rec.get("trade_date") == trade_day
                and rec.get("kind") == "unscheduled_market_closure"
                and rec.get("evidence") == "both_venues_no_data_for_date_on_scheduled_session"
            ):
                bundles = rec.get("bundles")
                if isinstance(bundles, list) and all(
                    any(isinstance(b, str) and b.startswith(f"{venue}:") for b in bundles)
                    for venue in required_venues
                ):
                    return True
        return False

    def _confirm_market_closure(
        self, transport: BundleTransport, bundle: VerifiedBundle, trade_day: str,
        source_entries: Sequence[tuple[str, Mapping[str, Any]]], deadline: float | None,
    ) -> tuple[str, dict[str, Any]] | None:
        # The sweep must not have any complete bundle of this date on this venue.
        for _, entry in source_entries:
            if _is_component_run_id_candidate(_raw_run_id(entry)):
                continue
            if _run_trade_date(str(entry.get("run_id") or "")) == trade_day and entry.get("run_id") != bundle.run_id:
                other = self._verify_ordered_bundle(
                    transport, expected_source_id=self.source_id, entry=entry, item_window=(0, 0), deadline=deadline)
                if other.status == "complete" or other.items:
                    return None
        peer_id = _PRICE_HISTORY_PEERS[self.source_id]
        peer_index = _loads(transport.read("bundles/index.json", max_bytes=MAX_JSON_BYTES), "index.json")
        peer_runs = []
        for entry in peer_index.get("bundles", []):
            if (isinstance(entry, dict) and str(entry.get("source_id") or "") == peer_id
                    and not _is_component_run_id_candidate(_raw_run_id(entry))
                    and _run_trade_date(str(entry.get("run_id") or "")) == trade_day):
                peer = self._verify_ordered_bundle(
                    transport, expected_source_id=peer_id, entry=entry, item_window=(0, 0), deadline=deadline)
                if peer.status == "complete" or peer.items:
                    return None
                peer_runs.append(peer)
        if not peer_runs or any(p.status != "partial" or p.manifest.get("reason") != "no_data_for_date" for p in peer_runs):
            return None
        day = date.fromisoformat(trade_day)
        if day.weekday() >= 5 or not self._calendar_lists_session(trade_day):
            return None
        record = {"trade_date": trade_day, "kind": "unscheduled_market_closure",
                  "evidence": "both_venues_no_data_for_date_on_scheduled_session",
                  "bundles": sorted([f"{self.source_id}:{bundle.run_id}", f"{peer_id}:{peer_runs[0].run_id}"])}
        return f"market_closure:{trade_day}", record

    def _calendar_lists_session(self, trade_day: str) -> bool:
        """The governed holiday calendar covers the year and does not close ``trade_day`` on both venues."""
        from ..candidate_pool_market_feed import _read_closed_days_from_store

        closed = _read_closed_days_from_store(self._raw_root())
        year = trade_day[:4]
        return trade_day not in closed and any(d.startswith(year) for d in closed)

    def _market_closures_path(self) -> Path:
        return self._raw_root() / "state" / MARKET_CLOSURES_FILE

    def _record_market_closures(self, closures: Sequence[Mapping[str, Any]]) -> None:
        """Append-only closure ledger (one ~300 byte line per closure date, kept indefinitely)."""
        if not closures:
            return
        path = self._market_closures_path()
        known = {r.get("trade_date") for r in read_market_closures(path.parent)}
        fresh = [c for c in closures if c["trade_date"] not in known]
        if not fresh:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for record in fresh:
                handle.write(json.dumps(record, sort_keys=True) + "\n")

    # -- durable resume cursor (capped public pulls) -------------------------------
    def _resume_cursor_path(self) -> Path:
        return self._raw_root() / "state" / _slug(self.connector_id) / "resume_cursor.json"

    def load_resume_cursor(self) -> str | None:
        if _DEFER_ACK.get():
            # Only the schedule store proves configured ingestion committed.
            # Legacy adapter cursors may have been saved by a failed raw job.
            return None
        path = self._resume_cursor_path()
        if not path.is_file():
            return None
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        value = doc.get("cursor") if isinstance(doc, dict) and doc.get("source_id") == self.source_id else None
        return str(value) if value else None

    def save_resume_cursor(self, result: CollectorPullResult) -> None:
        """Persist partial progress so a capped pull resumes instead of re-returning the head.

        Cleared once a pull reaches the end, so a finished sweep replays from scratch exactly
        like an un-cursored pull (idempotent downstream).
        """
        if _DEFER_ACK.get():
            return
        if result.priority_key:
            pri = self._priority_key_path()
            pri.parent.mkdir(parents=True, exist_ok=True)
            tmp = pri.with_name(pri.name + ".tmp")
            tmp.write_text(
                json.dumps({
                    "source_id": self.source_id, "key": result.priority_key,
                    "delivered": result.priority_delivered, "done": result.priority_done,
                    "held": list(result.priority_held),
                    "trade_date": result.priority_trade_date, "items": dict(result.priority_items),
                }),
                encoding="utf-8",
            )
            os.replace(tmp, pri)
        path = self._resume_cursor_path()
        if result.complete or not result.next_cursor:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"source_id": self.source_id, "cursor": result.next_cursor}), encoding="utf-8")
        os.replace(tmp, path)

    def _nonmarket_pit_rejection(self, row: Mapping[str, Any]) -> NonMarketItemRejected | None:
        """The one per-item rejection: a non-market published_at later than its fetched_at.

        Times are parsed exactly as ``_record`` parses them. Every other record, connector,
        entitlement or allowed-use fault is not a per-item rejection and still fails the pull.
        """
        if self.source_type == "market":
            return None
        item_id = str(row["id"]).strip()
        fetched_at = _utc(row.get("fetched_at"), f"item {item_id} fetched_at")
        published_raw = row.get("published_at")
        published_at = _utc(published_raw, f"item {item_id} published_at", allow_rfc2822=True) if published_raw else fetched_at
        if published_at <= fetched_at:
            return None
        return NonMarketItemRejected(item_id, (
            f"available_time must be >= event_time (published_at {_iso(published_at)} "
            f"is after fetched_at {_iso(fetched_at)})"))

    def _consumed_rejections(
        self, verified: Sequence[VerifiedBundle], next_cursor: str | None,
        base_cursor: str | None, partial_skip: int,
    ) -> list[dict[str, Any]]:
        """Rejections of the rows this pull's cursor moves past, each recorded exactly once.

        Bounded by NON_MARKET_REJECTED_ITEMS_PER_PULL (one bundle's verified window always
        records whole); rows behind the cursor are re-examined and recorded by a later pull.
        """
        if not next_cursor:
            return []
        reached, reached_skip = _split_cursor(next_cursor)
        partial = _PARTIAL_CURSOR_MARK in next_cursor
        out: list[dict[str, Any]] = []
        for bundle in verified:
            if not bundle.rejected_ids or reached is None or reached < bundle.cursor:
                continue
            start = partial_skip if bundle.cursor == base_cursor else 0
            end = reached_skip if (partial and reached == bundle.cursor) else len(bundle.items)
            for row in bundle.items[start:end]:
                exc = (self._nonmarket_pit_rejection(row)
                       if str(row["id"]).strip() in bundle.rejected_ids else None)
                if exc is not None:
                    out.append({
                        "source_id": self.source_id, "run_id": bundle.run_id, "cursor": bundle.cursor,
                        "item_id": exc.item_id, "reason": exc.reason,
                        "fetched_at": str(row.get("fetched_at")), "published_at": str(row.get("published_at")),
                        "detail": str(exc)[:300]})
        return out

    def _nonmarket_rejected_ids(self, bundle: VerifiedBundle) -> frozenset[str]:
        return frozenset(str(row["id"]).strip() for row in bundle.items
                         if self._nonmarket_pit_rejection(row) is not None)

    # -- mapping ---------------------------------------------------------------
    @_reports_malformed
    def _record(self, bundle: VerifiedBundle, row: Mapping[str, Any], *, trace_id: str) -> SourceRecord:
        item_id = str(row["id"]).strip()
        manifest_item = bundle.manifest_items[item_id]
        manifest = bundle.manifest
        sha = str(manifest_item["content_sha256"]).lower()
        url = str(row.get("url") or manifest_item.get("url") or "").strip()
        if not url:
            raise SourceEvidenceError(f"collector item {item_id} has no url")
        fetched_at = _utc(row.get("fetched_at"), f"item {item_id} fetched_at")
        published_raw = row.get("published_at")
        published_at = _utc(published_raw, f"item {item_id} published_at", allow_rfc2822=True) if published_raw else fetched_at
        if self.source_type == "market" and row.get("trade_date"):
            published_at = self._market_event_time(item_id, row, published_raw, published_at, fetched_at)
        rejection = self._nonmarket_pit_rejection(row)
        if rejection is not None:
            raise rejection
        text = row.get("text")
        title = str(row.get("title") or (str(text).strip()[:80] if text else "") or item_id)
        raw_ref = f"raw/{_slug(self.connector_id)}/{_slug(self.dataset)}/date={bundle.date}/bundle-{bundle.run_id}/{PurePosixPath(manifest_item['raw_path']).name}"
        attribution = str(manifest.get("attribution") or "").strip()
        if self.attribution_required and not attribution:
            raise SourceEvidenceError(f"collector source {self.source_id} requires attribution text in the manifest")

        metadata: dict[str, Any] = {
            "license_scope": self.license_scope,
            "entitlement_tags": [f"{self.source_type}-research"],
            "access_scope": ["research"],
            "event_time": _iso(published_at),
            "available_time": _iso(fetched_at),
            "ingest_time": _iso(datetime.now(timezone.utc)),
            "content_hash": f"sha256:{sha}",
            "direct_execution_allowed": False,
            "redistribution_allowed": False,
            "attribution_required": bool(attribution) or self.attribution_required,
            "license_policy": {
                "license_scope": self.license_scope,
                "attribution_required": bool(attribution) or self.attribution_required,
                "redistribution_allowed": False,
                "policy_ref": f"collector-terms://{self.source_id}",
            },
            "terms_ref": str(manifest["terms_ref"]),
            "robots_decision": str(manifest["robots_decision"]),
            "raw_uri": raw_ref,
            "lang": row.get("lang"),
            "collector": {
                "source_id": self.source_id,
                "run_id": bundle.run_id,
                "collector_version": str(manifest["collector_version"]),
                "fetch_policy_hash": str(manifest["fetch_policy_hash"]),
                "bundle_sha256": str(manifest["bundle_sha256"]).lower(),
                "bundle_status": bundle.status,
                "http_status": manifest_item.get("http_status"),
            },
            "metrics": (_component_metrics(row) if bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX)
                        else dict(row.get("metrics") or {})),
            "trace_id": trace_id,
        }
        if attribution:
            metadata["attribution_text"] = attribution
        if text:
            metadata["body"] = str(text)
        for optional in (
            "symbols",
            "symbol",
            "security_name",
            "trade_date",
            "dataset",
            "exchange",
            "source_dataset",
            "upstream_endpoint",
            "open",
            "high",
            "low",
            "close",
            "change",
            "volume_shares",
            "turnover_twd",
            "transactions",
            "foreign_net_shares",
            "investment_trust_net_shares",
            "dealer_net_shares",
            "total_institutional_net_shares",
            "index_name",
            "change_points",
            "change_percent",
            "whole_market",
            "stocks",
            "series_id",
            "period_end",
            "value",
            "unit",
            "authors",
            "doi",
            "arxiv_id",
        ):
            if row.get(optional) not in (None, "", [], {}):
                metadata[optional] = row[optional]
        if self.dataset in SURVIVORSHIP_EVIDENCE_DATASETS:
            for optional in SURVIVORSHIP_EVIDENCE_KEYS:
                if row.get(optional) not in (None, "", [], {}):
                    metadata[optional] = row[optional]

        if self.dataset == CORPORATE_ACTION_DATASET:
            for key in CORPORATE_ACTION_KEYS:
                if key in row:
                    metadata[key] = row[key]

        if self.source_type in {"macro", "social"}:
            # Provider item labels cannot turn raw evidence into a governed row.
            metadata["dataset"] = (self.dataset if self.dataset not in {
                TW_MACRO_SERIES_DATASET, TW_COMMUNITY_DAILY_DATASET} else "collector_bundle_items")

        if self.source_type == "social":
            author = str(row.get("hashed_author") or "").strip()
            if not author:
                raise SourceEvidenceError(f"collector social item {item_id} has no hashed_author")
            metadata.update(
                platform=self.platform or self.source_id,
                author_id_hash=author,
                post_id=item_id,
                platform_policy_ref=str(manifest["terms_ref"]),
                trust_score=self.trust_score,
            )
        elif self.source_type == "news":
            metadata.update(publisher=str(row.get("publisher") or self.publisher or self.source_id), published_at=_iso(published_at))
        elif self.source_type == "market":
            metrics_dict = dict(row.get("metrics") or {})
            market_row: dict[str, Any] = dict(metrics_dict)
            for market_key in (
                "symbol",
                "security_name",
                "trade_date",
                "dataset",
                "exchange",
                "source_dataset",
                "upstream_endpoint",
                "open",
                "high",
                "low",
                "close",
                "change",
                "volume_shares",
                "turnover_twd",
                "transactions",
                "foreign_net_shares",
                "investment_trust_net_shares",
                "dealer_net_shares",
                "total_institutional_net_shares",
                "index_name",
                "change_points",
                "change_percent",
                "whole_market",
                "stocks",
            ):
                if metadata.get(market_key) not in (None, "", [], {}):
                    market_row.setdefault(market_key, metadata[market_key])
            if self.dataset in SURVIVORSHIP_EVIDENCE_DATASETS:
                market_row = self._survivorship_evidence_row(item_id, market_row, metadata)
            if self.dataset == CORPORATE_ACTION_DATASET:
                from ..corporate_action_reader import SOURCE_ID, action_id
                from urllib.parse import urlsplit

                endpoint = urlsplit(url)
                valid_endpoint = (endpoint.scheme == "https" and endpoint.hostname in {"www.twse.com.tw", "www.tpex.org.tw"}
                                  and endpoint.port in (None, 443) and not endpoint.username and not endpoint.password)
                if (self.source_id != SOURCE_ID or not valid_endpoint or manifest_item.get("http_status") != 200
                        or row.get("response_sha256") != sha):
                    raise SourceEvidenceError("invalid official corporate-action provenance")
                market_row.update({k: metadata[k] for k in CORPORATE_ACTION_KEYS if k in metadata})
                market_row.update(available_time=_iso(fetched_at), bundle_run_id=bundle.run_id)
                if row.get("dataset") == "tw_corporate_action_capture":
                    market_row["dataset"] = metadata["dataset"] = "tw_corporate_action_capture"
                else:
                    expected = action_id(str(row.get("venue", "")), str(row.get("symbol", "")),
                                         str(row.get("action_type", "")), str(row.get("effective_date", "")))
                    if row.get("action_id") != expected:
                        raise SourceEvidenceError("invalid official corporate-action identity")
                    for key in ("price_factor", "quantity_factor", "previous_close", "reference_price", "old_par_value", "new_par_value"):
                        value = row.get(key)
                        if value is not None and (isinstance(value, bool) or not isinstance(value, (float,int))
                                                  or not 0 < value < float("inf")):
                            raise SourceEvidenceError("invalid corporate-action factor/price")
                    market_row["date"] = row["effective_date"]
                    if row.get("action_type") in {"cash_dividend", "rights_issue", "unclassified"} and row.get("adjustment_eligible"):
                        raise SourceEvidenceError("unsupported corporate action cannot be adjustment eligible")
            exchange = str(market_row.get("exchange") or "").upper()
            if self.dataset in PRIORITY_LATEST_DATASETS and market_row.get("symbol") and exchange in {"TWSE", "TPEX"}:
                # Same canonical identity as the official OpenAPI row, so a session's collector and
                # official closes land on one symbol series and can be compared.
                market_row.setdefault("symbol_canonical", f"{str(market_row['symbol']).strip().upper()}.{exchange}")
                market_row.setdefault("market", "TW")
            if self.source_id == TPEX_FLOW_SOURCE_ID and market_row.get("dataset") == "tw_institutional_flow":
                if exchange != "TPEX" or not market_row.get("symbol"):
                    raise SourceEvidenceError(f"collector item {item_id} is not a TPEx institutional-flow row")
                # Same identity as the daily official TPEx row (``3105.TPEX``), so history and daily rows are one series.
                market_row.update(market="TPEX", venue="TPEx",
                                  symbol_canonical=f"{str(market_row['symbol']).strip().upper()}.TPEX")
            if market_row.get("dataset") in REGIME_INDEX_BREADTH_DATASETS:
                market_row = self._regime_market_row(item_id, market_row, metadata)
                metadata["dataset"] = market_row["dataset"]
            if str(row.get("dataset") or "") == "tw_market_status_capture" or bundle.run_id.startswith("status-recollect-"):
                market_row = self._status_capture_row(row, manifest_item)
                metadata["dataset"] = "tw_market_status_capture"
            if row.get("dataset") == VOLUME_COMPONENT_DATASET:
                if not bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX):
                    # Only these runs are limited to the symbol list, so no other run may carry components.
                    raise SourceEvidenceError(f"collector item {item_id} is a volume component outside its run")
                market_row = self._volume_component_row(item_id, row, manifest_item)
                metadata["dataset"] = VOLUME_COMPONENT_DATASET
                metadata["body"] = json.dumps(market_row, sort_keys=True)
            if (self.source_id in PRICE_HISTORY_SOURCE_IDS and self.dataset in PRIORITY_LATEST_DATASETS
                    and row.get("trade_date") and metadata.get("dataset", self.dataset) == self.dataset):
                # An official daily price is available from its publication (the validated event time), the
                # same as the official OpenAPI path; when the collector fetched it is kept separately.
                metadata["available_time"] = metadata["event_time"]
                metadata[COLLECTOR_CAPTURE_TIME_FIELD] = _iso(fetched_at)
            publication = publication_available_time(
                self.source_id, str(metadata.get("dataset") or self.dataset), str(row.get("trade_date") or "").strip(),
                published_at, fetched_at)
            if bundle.breadth_backfill_day and metadata.get("dataset") == TW_MARKET_BREADTH_DATASET:
                # Same MI_INDEX report and publication convention as the index block.
                publication = publication_available_time(
                    self.source_id, TW_INDEX_DATASET, bundle.breadth_backfill_day, published_at, fetched_at)
                if publication is None:
                    raise SourceEvidenceError(f"invalid breadth publication for {bundle.run_id}")
                del metadata["raw_uri"]
                metadata["source_uri"] = url
                metadata["collector"].update(
                    skipped_index_rows=len(bundle.manifest_items) - 1,
                    manifest_sha256=_manifest_sha(bundle.manifest),
                )
            if publication is not None:
                metadata["available_time"] = _iso(publication)
                metadata[COLLECTOR_CAPTURE_TIME_FIELD] = _iso(fetched_at)
            if market_row:
                metadata.setdefault("normalized_row", market_row)
            if self.dataset in PRIORITY_LATEST_DATASETS and metadata.get("dataset") != VOLUME_COMPONENT_DATASET:
                # Exchange-website close relayed by the collector: provisional, never official truth.
                metadata["collector_close"] = {
                    "provisional": True,
                    "official": False,
                    "collector_source_id": self.source_id,
                    "exchange_endpoint": url,
                    "upstream_endpoint": row.get("upstream_endpoint"),
                    "bundle_sha256": str(manifest["bundle_sha256"]).lower(),
                    "bundle_run_id": bundle.run_id,
                    "trade_date": row.get("trade_date"),
                }
            for key, val in metrics_dict.items():
                if val not in (None, "", [], {}):
                    metadata.setdefault(key, val)

        record = SourceRecord(
            source_id=f"collector:{self.source_id}:{item_id}:{sha[:12]}",
            connector_id=self.connector_id,
            source_type=self.source_type,
            title=title,
            content_ref=url,
            metadata=metadata,
            trace_id=trace_id,
        )
        return validate_external_source_record(record, connector=self.connector(), force=True)

    @_reports_malformed
    def _volume_component_row(
        self, item_id: str, row: Mapping[str, Any], manifest_item: Mapping[str, Any],
    ) -> dict[str, Any]:
        """One official volume component with its report proof; anything unproven rejects the pull."""
        from urllib.parse import parse_qs, urlsplit

        category = row.get("category")
        spec = _VOLUME_COMPONENT_REPORTS.get(category) if isinstance(category, str) else None
        if self.source_id != VOLUME_COMPONENT_SOURCE_ID or spec is None:
            raise SourceEvidenceError(f"collector item {item_id} is not a governed volume component")
        report, path, unit, select = spec
        url = urlsplit(str(row.get("url") or ""))
        query = parse_qs(url.query)
        day, symbol, volume = str(row.get("trade_date") or ""), row.get("symbol"), row.get("volume")
        valid = (
            url.scheme == "https" and url.netloc == "www.twse.com.tw" and url.path == path
            and query.get("date") == [day.replace("-", "")]
            and query.get("selectType") == ([select] if select else None)
            and row.get("api_endpoint") == row.get("url") and row.get("upstream_endpoint") == report
            and row.get("date") == day and row.get("exchange") == "TWSE" and row.get("market") == "TWSE"
            and isinstance(symbol, str) and re.fullmatch(r"[0-9A-Z]{4,6}", symbol) is not None
            and isinstance(volume, int) and not isinstance(volume, bool) and volume >= 0
            # "unknown" is kept so reconciliation reports the unsupported unit instead of converting it.
            and row.get("unit") in (unit, "unknown")
            and re.fullmatch(r"[0-9a-f]{64}", str(row.get("response_sha256") or "")) is not None
            and manifest_item.get("http_status") == 200
        )
        if not valid:
            raise SourceEvidenceError(f"collector item {item_id} has invalid volume component evidence")
        return {
            **{k: row[k] for k in ("dataset", "symbol", "date", "trade_date", "exchange", "market", "category",
                                   "volume", "unit", "upstream_endpoint", "api_endpoint", "response_sha256")},
            "item_content_sha256": str(manifest_item["content_sha256"]).lower(),
        }

    def _status_capture_row(self, row: Mapping[str, Any], manifest_item: Mapping[str, Any]) -> dict[str, Any]:
        from urllib.parse import parse_qs, urlparse

        sources = {"collector-tw-twse-price-history": ("TWSE", "www.twse.com.tw", "/rwd/zh/afterTrading/MI_INDEX", "MI_INDEX"),
                   "collector-tw-tpex-price-history": ("TPEx", "www.tpex.org.tw", "/www/zh-tw/afterTrading/dailyQuotes", "dailyQuotes")}
        if self.source_id not in sources or self.dataset != "tw_price_daily":
            raise SourceEvidenceError("status capture requires the governed all-market connector")
        venue, host, path, upstream = sources[self.source_id]
        url = urlparse(str(row.get("url") or ""))
        query = parse_qs(url.query, keep_blank_values=True)
        day = str(row.get("trade_date") or "")
        expected_date = day.replace("-", "") if venue == "TWSE" else day.replace("-", "/")
        valid_url = (url.scheme == "https" and url.netloc == host and url.path == path
                     and query.get("date") == [expected_date]
                     and not any(query.get(k) for k in ("stockNo", "stkNo", "code"))
                     and not any(query.get("id") or [])
                     and (venue != "TWSE" or query.get("type") in (["ALLBUT0999"], ["ALL"])))
        symbols = row.get("non_traded")
        count = row.get("row_count")
        known, empty = row.get("status_known"), row.get("no_data")
        if not (row.get("schema_version") == "tw_market_status_capture.v1"
                and row.get("dataset") == "tw_market_status_capture"
                and row.get("venue") == venue and row.get("upstream_endpoint") == upstream
                and valid_url and date.fromisoformat(day).isoformat() == day
                and row.get("response_sha256") == manifest_item.get("content_sha256")
                and manifest_item.get("http_status") == 200
                and isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 60000
                and isinstance(symbols, list) and len(symbols) <= count
                and all(isinstance(s, str) and re.fullmatch(r"[0-9A-Za-z]{4,6}", s) for s in symbols)
                and len(symbols) == len(set(symbols))
                and len(json.dumps(dict(row)).encode()) <= 270 * 1024
                and ((known is True and empty is False and count > 0)
                     or (known is False and empty is True and count == 0))):
            raise SourceEvidenceError("invalid dated all-market status capture")
        return {k: row[k] for k in ("dataset", "schema_version", "trade_date", "date", "venue", "exchange",
                                   "upstream_endpoint", "response_sha256", "status_known", "no_data", "row_count", "non_traded")}

    @staticmethod
    def _survivorship_evidence_row(item_id: str, row: Mapping[str, Any], metadata: Mapping[str, Any]) -> dict[str, Any]:
        """Normalized holiday / suspension row; raw source values kept, a malformed row fails closed."""
        dataset = str(row.get("dataset") or "")
        out: dict[str, Any] = {k: v for k, v in row.items() if v not in (None, "", [], {})}
        for key in SURVIVORSHIP_EVIDENCE_KEYS:
            if metadata.get(key) not in (None, "", [], {}):
                out.setdefault(key, metadata[key])
        trade_date = str(out.get("trade_date") or "").strip()
        venue = str(out.get("venue") or "")
        if not trade_date or venue not in {"TWSE", "TPEx"} or not str(out.get("api_endpoint") or ""):
            raise SourceEvidenceError(f"collector item {item_id} lacks trade_date, venue or its official endpoint")
        out["date"] = trade_date
        out["market"] = "TW"
        if dataset == TW_TRADING_HOLIDAYS_DATASET:
            if not isinstance(out.get("is_closed"), bool):
                raise SourceEvidenceError(f"collector holiday item {item_id} has no is_closed state")
            out["closed"] = out["is_closed"]
        elif not str(out.get("symbol") or "").strip() or not (out.get("suspended_date") or out.get("resumed_date")):
            raise SourceEvidenceError(f"collector suspension item {item_id} lacks a symbol or a dated event")
        return out

    def _breadth_backfill(self, bundle: VerifiedBundle, day: str) -> VerifiedBundle:
        if bundle.status != "complete":
            raise SourceEvidenceError(str(bundle.manifest.get("reason") or "partial breadth bundle"))
        rows = [r for r in bundle.items if r.get("dataset") == TW_MARKET_BREADTH_DATASET]
        if len(rows) != 1:
            raise SourceEvidenceError(f"expected one breadth table, got {len(rows)}")
        if len(bundle.items) == 1:
            raise SourceEvidenceError("missing MI_INDEX index table")
        if any(r.get("trade_date") != day or r.get("dataset") not in (TW_INDEX_DATASET, TW_MARKET_BREADTH_DATASET)
               for r in bundle.items):
            raise SourceEvidenceError("backfill trade date or dataset mismatch")
        row = rows[0]
        self._regime_market_row(str(row["id"]), row, {})
        for group in BREADTH_GROUPS:
            counts = row[group]
            if counts["limit_up"] > counts["advancers"] or counts["limit_down"] > counts["decliners"]:
                raise SourceEvidenceError(f"invalid {group} limit count exceeds total")
        return replace(bundle, items=(row,))

    @staticmethod
    def _regime_market_row(item_id: str, row: Mapping[str, Any], metadata: Mapping[str, Any]) -> dict[str, Any]:
        """Normalized index / breadth row; raw source values are kept, nothing is derived or filled.

        Index rows (the TAIEX monthly OHLC history lands in the same ``tw_index_daily``
        dataset) are keyed by the index name as the series key. A row missing its key or a
        required close fails closed. Breadth keeps the source's whole-market and stock
        groups and adds flat per-group counts for the catalogue.
        """
        source_dataset = str(row["dataset"])
        out: dict[str, Any] = {k: v for k, v in row.items() if v not in (None, "", [], {})}
        trade_date = str(row.get("trade_date") or "").strip()
        if not trade_date:
            raise SourceEvidenceError(f"collector item {item_id} has no trade_date")
        out["date"] = trade_date
        out["market"] = "TW"
        if source_dataset == TW_MARKET_BREADTH_DATASET:
            for group in BREADTH_GROUPS:
                counts = row.get(group)
                if not isinstance(counts, Mapping):
                    raise SourceEvidenceError(f"collector breadth item {item_id} has no {group} counts")
                for key in BREADTH_COUNT_KEYS:
                    value = counts.get(key)
                    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                        raise SourceEvidenceError(f"collector breadth item {item_id} has an invalid {group}.{key}")
                    out[f"{group}_{key}"] = value
            return out
        name = str(row.get("index_name") or "").strip()
        close = row.get("close")
        if not name:
            raise SourceEvidenceError(f"collector index item {item_id} has no index_name")
        if isinstance(close, bool) or not isinstance(close, (int, float)) or not close > 0:
            raise SourceEvidenceError(f"collector index item {item_id} has no valid close")
        out["series_id"] = name
        out["source_collector_dataset"] = source_dataset
        out["dataset"] = TW_INDEX_DATASET
        return out

    def _market_event_time(
        self, item_id: str, row: Mapping[str, Any], published_raw: Any, published_at: datetime,
        fetched_at: datetime,
    ) -> datetime:
        """Point-in-time history: a market row's event time is its own trade date.

        A backfilled bundle is fetched long after the trade date, so falling back to the fetch
        time would stamp two years of history with today. The row's trade date (Taipei) is the
        event date; a stated publish time on another date is rejected, never trusted.
        Daily prices cannot be fetched before the 13:30 Taipei session close.
        A later conventional publish label is bounded by the verified observation.
        """

        try:
            trade_date = date.fromisoformat(str(row["trade_date"]).strip())
        except ValueError as exc:
            raise SourceEvidenceError(f"collector item {item_id} has an invalid trade_date") from exc
        if self.dataset in SURVIVORSHIP_EVIDENCE_DATASETS or self.dataset == CORPORATE_ACTION_DATASET:
            if published_at > fetched_at:
                raise SourceEvidenceError(f"collector item {item_id} published_at is after its fetch time")
            return published_at
        if row.get("dataset") == VOLUME_COMPONENT_DATASET:
            session_close = datetime(trade_date.year, trade_date.month, trade_date.day, 5, 30, tzinfo=timezone.utc)
            if published_raw is not None:
                strict_pub = _component_utc(published_raw, f"item {item_id} published_at")
                if strict_pub > fetched_at:
                    raise SourceEvidenceError(f"collector item {item_id} published_at is after fetched_at")
                if _taipei_date(strict_pub, f"item {item_id} published_at") != trade_date:
                    raise SourceEvidenceError(
                        f"collector item {item_id} published_at is not on its trade_date {trade_date.isoformat()}"
                    )
                if fetched_at < session_close:
                    raise MarketTimeEvidenceError("market_price_fetched_before_session_close", item_id,
                                                  f"was fetched before {_iso(session_close)}")
                if strict_pub < session_close:
                    raise MarketTimeEvidenceError("market_price_published_before_session_close", item_id,
                                                  "has a publish time before the session close")
                return strict_pub
            if fetched_at < session_close:
                raise MarketTimeEvidenceError("market_price_fetched_before_session_close", item_id,
                                              f"was fetched before {_iso(session_close)}")
            close_utc = _MARKET_EVENT_CLOSE_UTC.get(VOLUME_COMPONENT_DATASET, (6, 30))
            event_time = datetime(trade_date.year, trade_date.month, trade_date.day, *close_utc, tzinfo=timezone.utc)
            if event_time > fetched_at:
                if _taipei_date(fetched_at, f"item {item_id} fetched_at") == trade_date:
                    return fetched_at
                raise MarketTimeEvidenceError(
                    "market_row_not_final", item_id,
                    f"trade_date {trade_date.isoformat()} event_time {_iso(event_time)} is after "
                    f"fetched_at {_iso(fetched_at)}")
            return event_time
        is_price = self.dataset in PRIORITY_LATEST_DATASETS
        session_close = datetime(trade_date.year, trade_date.month, trade_date.day, 5, 30, tzinfo=timezone.utc)
        if is_price and fetched_at < session_close:
            raise MarketTimeEvidenceError("market_price_fetched_before_session_close", item_id,
                                          f"was fetched before {_iso(session_close)}")
        if published_raw:
            if _taipei_date(published_at, f"item {item_id} published_at") != trade_date:
                raise SourceEvidenceError(
                    f"collector item {item_id} published_at is not on its trade_date {trade_date.isoformat()}"
                )
            event_time = published_at
        else:
            close_utc = _MARKET_EVENT_CLOSE_UTC.get(str(row.get("dataset") or self.dataset), (6, 30))
            event_time = datetime(trade_date.year, trade_date.month, trade_date.day, *close_utc, tzinfo=timezone.utc)
        if is_price:
            if event_time < session_close:
                raise MarketTimeEvidenceError("market_price_published_before_session_close", item_id,
                                              "has a publish time before the session close")
            if event_time > fetched_at and _taipei_date(fetched_at, f"item {item_id} fetched_at") == trade_date:
                # The collector uses a conventional 14:30 publication label even when
                # the exchange supplied the close earlier. Observation is the conservative
                # event bound; availability remains the original fetch timestamp.
                return fetched_at
        elif event_time > fetched_at:
            # Index / breadth / flow rows: same principle as prices. A row fetched on its own
            # trade date at or after the session close is bounded by the fetch time; one
            # fetched earlier is not final and is refused as that single item.
            if _taipei_date(fetched_at, f"item {item_id} fetched_at") == trade_date and fetched_at >= session_close:
                return fetched_at
            raise MarketTimeEvidenceError(
                "market_row_not_final", item_id,
                f"trade_date {trade_date.isoformat()} event_time {_iso(event_time)} is after "
                f"fetched_at {_iso(fetched_at)} (before session close {_iso(session_close)} or not its trade date)")
        return event_time

    def _record_market_rejection(self, bundle: VerifiedBundle, error: MarketTimeEvidenceError) -> Mapping[str, Any]:
        """Durable quarantine evidence, separate from legacy cursor/priority state.

        This records a rejection, never proves raw verification or persistence. A
        later pull still verifies the host metadata and reevaluates the bundle.
        """
        evidence = {"source_id": self.source_id, "run_id": bundle.run_id, "date": bundle.date,
                    "cursor": bundle.cursor, "bundle_sha256": bundle.manifest["bundle_sha256"],
                    "reason": error.reason, "item_id": error.item_id, "detail": str(error)}
        root = self._raw_root() / "state" / _slug(self.connector_id) / "rejected_bundles"
        root.mkdir(parents=True, exist_ok=True)
        identity = _sha256(f"{bundle.cursor}:{bundle.manifest['bundle_sha256']}".encode())
        path = root / f"{identity}.json"
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(evidence, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
        return evidence

    def _instrument_authority(self) -> dict[str, tuple[str, ...]]:
        authority = {k: set(v) for k, v in stored_instrument_authority(self._raw_root()).items()}
        explicit = os.environ.get("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT")
        if explicit:
            for k, v in stored_instrument_authority(explicit).items():
                authority.setdefault(k, set()).update(v)
        for symbol in self.known_instruments:
            canonical = str(symbol).strip().upper()
            if "." in canonical:
                authority.setdefault(canonical.rsplit(".", 1)[0], set()).add(canonical)
        return {k: tuple(sorted(v)) for k, v in authority.items()}

    def _select_raw(
        self,
        verified: Sequence[VerifiedBundle],
        all_records: Sequence[SourceRecord],
        cursor: str | None,
        budget: int,
        skips: Mapping[str, int] | None = None,
        stops: Mapping[str, int] | None = None,
        behind: frozenset[str] = frozenset(),
    ) -> tuple[list[SourceRecord], str | None, list[tuple[VerifiedBundle, Mapping[str, Any]]]]:
        skips = skips or {}
        stops = stops or {}

        def stop_of(bundle: VerifiedBundle) -> int:
            stop = min(len(bundle.items), stops.get(bundle.cursor, len(bundle.items)))
            return stop if bundle.verified_through is None else min(stop, bundle.verified_through)

        def kept_between(bundle: VerifiedBundle, lo: int, hi: int) -> int:
            return sum(1 for row in bundle.items[lo:hi] if str(row["id"]).strip() not in bundle.rejected_ids)

        def deliverable(bundle: VerifiedBundle) -> int:
            skip = skips.get(bundle.cursor, 0)
            return kept_between(bundle, skip, len(bundle.items)) if bundle.rejected_ids else max(len(bundle.items) - skip, 0)
        raw_plan = [(b, {}) for b in verified if b.status != "paused"]
        next_cursor = cursor
        for bundle in verified:
            if bundle.status == "paused" and not bundle.resolution:
                break
            if bundle.cursor in behind:
                continue
            next_cursor = (f"{bundle.cursor}{_PARTIAL_CURSOR_MARK}{len(bundle.items)}"
                           if bundle.unresolved_partial else bundle.cursor)
        records = list(all_records[:budget])
        # Truncation must not skip unconsumed bundles: advance the cursor past whole
        # bundles fully represented in `records`. A bundle larger than the remaining
        # budget is consumed partially (``<key>|items=<n>``) so a bundle bigger than the
        # public cap still makes bounded progress instead of starving every later pull.
        if len(records) < len(all_records) or len(records) < sum(
            deliverable(b) for b in verified if b.status != "paused"
        ) or any(b.rejected_ids and stop_of(b) < len(b.items) for b in verified if b.status != "paused"):
            kept = len(records)
            next_cursor = cursor
            running = 0
            consumed_bundles: list[VerifiedBundle] = []
            for bundle in verified:
                if bundle.status == "paused" and not bundle.resolution:
                    break
                if bundle.rejected_ids:
                    # Offsets stay in manifest order; verified rejected rows are consumed
                    # with the kept rows around them (never past the verified window).
                    skip_b, stop_b = skips.get(bundle.cursor, 0), stop_of(bundle)
                    n = kept_between(bundle, skip_b, stop_b)
                    take = min(n, kept - running)
                    offset, seen = skip_b, 0
                    while offset < stop_b:
                        is_kept = str(bundle.items[offset]["id"]).strip() not in bundle.rejected_ids
                        if is_kept and seen == take:
                            break
                        seen += int(is_kept)
                        offset += 1
                    if offset > skip_b:
                        consumed_bundles.append(bundle)
                        running += take
                        if bundle.cursor not in behind:
                            next_cursor = (f"{bundle.cursor}{_PARTIAL_CURSOR_MARK}{offset}"
                                           if offset < len(bundle.items) or bundle.unresolved_partial else bundle.cursor)
                    if offset < len(bundle.items):
                        break
                    continue
                n = max(len(bundle.items) - skips.get(bundle.cursor, 0), 0)
                if running + n > kept:
                    take = kept - running
                    if take > 0:
                        if bundle.cursor not in behind:
                            next_cursor = f"{bundle.cursor}{_PARTIAL_CURSOR_MARK}{skips.get(bundle.cursor, 0) + take}"
                        consumed_bundles.append(bundle)
                        running += take
                    break
                running += n
                if bundle.cursor not in behind:
                    next_cursor = (f"{bundle.cursor}{_PARTIAL_CURSOR_MARK}{len(bundle.items)}"
                                   if bundle.unresolved_partial else bundle.cursor)
                consumed_bundles.append(bundle)
            keep_ids = {id(b) for b in consumed_bundles}
            raw_plan = [(b, x) for b, x in raw_plan if id(b) in keep_ids]
            records = records[:running]
        return records, next_cursor, raw_plan

    def _macro_emitted_path(self) -> Path:
        return self._raw_root() / "state" / _slug(self.connector_id) / "macro_emitted.jsonl"

    @staticmethod
    def _read_markers(path: Path, *, persisted_only: bool = False) -> list[tuple[str, str, str]]:
        if not path.is_file():
            return []
        return [
            (d["symbol"], d["day"], d["step"])
            for d in (json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip())
            if d.get("kind") != COMMUNITY_THEME_KIND and (not persisted_only or d.get("persisted") is True)
        ]

    @staticmethod
    def _read_theme_markers(path: Path, *, persisted_only: bool = False) -> frozenset[tuple[str, str]]:
        if not path.is_file():
            return frozenset()
        markers: set[tuple[str, str]] = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            d = json.loads(line)
            if d.get("kind") != COMMUNITY_THEME_KIND:
                continue
            if persisted_only and d.get("persisted") is not True:
                continue
            markers.add((str(d["symbol"]), str(d["day"])))
        return frozenset(markers)

    @staticmethod
    def _week_id_for_day(day: date) -> str:
        iso_year, iso_week, _ = day.isocalendar()
        return f"{iso_year:04d}-W{iso_week:02d}"

    def _blocked_theme_weeks(
        self,
        *,
        verified: Sequence[VerifiedBundle],
        pending_entries: Sequence[tuple[datetime, str, Mapping[str, Any]]],
        next_cursor: str | None,
        paused: bool,
    ) -> frozenset[str]:
        if self.source_type != "social":
            return frozenset()
        blocked: set[str] = set()
        next_base, _ = _split_cursor(next_cursor)
        is_partial_cursor = _PARTIAL_CURSOR_MARK in str(next_cursor or "")

        def add_bundle_weeks(bundle: VerifiedBundle) -> None:
            try:
                d = date.fromisoformat(bundle.date)
                blocked.add(self._week_id_for_day(d))
                if d.weekday() == 0:
                    blocked.add(self._week_id_for_day(d - timedelta(days=1)))
            except ValueError:
                pass
            for item in bundle.items:
                raw_ts = item.get("published_at") or item.get("fetched_at")
                if raw_ts:
                    try:
                        dt = _utc(raw_ts, "theme_week", allow_rfc2822=True)
                        blocked.add(self._week_id_for_day(dt.astimezone(_TAIPEI_TZ).date()))
                    except SourceEvidenceError:
                        pass

        for bundle in verified:
            if (bundle.status == "paused" and not bundle.resolution) or bundle.unresolved_partial:
                add_bundle_weeks(bundle)
            elif is_partial_cursor and next_base == bundle.cursor:
                add_bundle_weeks(bundle)
        for _, entry_key, entry in pending_entries:
            if next_base is None or entry_key > next_base or (is_partial_cursor and entry_key == next_base):
                raw_date = str(entry.get("date") or "").strip()
                if raw_date:
                    try:
                        d = date.fromisoformat(raw_date)
                        blocked.add(self._week_id_for_day(d))
                        if d.weekday() == 0:
                            blocked.add(self._week_id_for_day(d - timedelta(days=1)))
                    except ValueError:
                        pass
        return frozenset(blocked)

    def _community_ledger_path(self) -> Path:
        return self._raw_root() / "state" / _slug(self.connector_id) / "community_ledger.jsonl"

    def governed_feature_records(
        self,
        records: Sequence[SourceRecord],
        *,
        trace_id: str = "",
    ) -> tuple[tuple[SourceRecord, ...], tuple[dict[str, str], ...]]:
        """Derive storable governed feature records (macro series or community daily).

        Community rows are rebuilt from a persisted per-post ledger (de-duplicated, so
        replays and multiple pulls in one Taipei day aggregate the whole day). Returns
        ``(records, rejected)``; other datasets yield nothing.
        """
        return self._commit_governed_features(
            self._plan_governed_features(records, include_themes=False), limit=None, trace_id=trace_id,
        )

    def community_theme_records(
        self,
        records: Sequence[SourceRecord],
        *,
        trace_id: str = "",
    ) -> tuple[SourceRecord, ...]:
        """Derive completed-week community theme digest SourceRecords (design §8.2 / §8.5)."""
        if self.source_type != "social":
            return ()
        plan = self._plan_governed_features(records, include_themes=True)
        selected_themes = self._select_theme_rows(plan, None)
        path = self._community_ledger_path()
        now_dt = self.clock() if self.clock else datetime.now(timezone.utc)
        self._persist_theme_ledger_and_markers(
            path, plan.fresh_theme_entries, selected_themes, persisted=False, now=now_dt,
        )
        return self._theme_rows_to_records(selected_themes, trace_id=trace_id)

    def _theme_rows_to_records(
        self, theme_rows: Sequence[Mapping[str, Any]], *, trace_id: str = "",
    ) -> tuple[SourceRecord, ...]:
        if not theme_rows:
            return ()
        raw_dataset = (
            self.dataset
            if self.dataset not in {TW_MACRO_SERIES_DATASET, TW_COMMUNITY_DAILY_DATASET}
            else "collector_bundle_items"
        )
        records = community_theme_rows_to_records(
            theme_rows,
            connector_id=self.connector_id,
            collector_source_id=self.source_id,
            dataset=raw_dataset,
            trust_score=self.trust_score,
            license_scope=self.license_scope,
            attribution_required=self.attribution_required,
            trace_id=trace_id,
        )
        connector = self.connector()
        return tuple(validate_external_source_record(r, connector=connector, force=True) for r in records)

    def _plan_governed_features(
        self,
        records: Sequence[SourceRecord],
        *,
        include_themes: bool = True,
        blocked_theme_weeks: Collection[str] = (),
    ) -> "_FeaturePlan":
        """Derive feature and closed-week theme rows without any durable write."""
        if self.dataset == TW_MACRO_SERIES_DATASET or self.source_type == "macro":
            extra: dict[str, list] = {}
            for provider_id, dataset, field_name, source, period_kind in self.macro_series_map:
                extra.setdefault(provider_id, []).append((dataset, field_name, source, period_kind))
            rows, rejected = macro_feature_rows(records, extra_series_map=extra)
            known = frozenset(self._read_markers(self._macro_emitted_path(), persisted_only=_DEFER_ACK.get()))
            return _FeaturePlan(tuple(rows), tuple(rejected), (), known)
        if self.dataset == TW_COMMUNITY_DAILY_DATASET or self.source_type == "social":
            path = self._community_ledger_path()
            persisted_only = _DEFER_ACK.get()
            ledger = dict(load_community_ledger(path, persisted_only=persisted_only))
            now_dt = self.clock() if self.clock else datetime.now(timezone.utc)
            now = _feature_iso(now_dt)
            # Only bare tickers consult stored price history. Empty pulls still
            # rebuild closed-day ledger revisions, but need no instrument lookup.
            # Normalize exactly like resolve_social_symbol (``raw or ""``) so None,
            # False, 0 and "" stay recorded empty-symbol refusals without a scan.
            needs_authority = any(
                (text := str(symbol or "").strip()) and "." not in text
                for record in records for symbol in _social_record_symbols(record)
            )
            entries, rejected_list = community_ledger_entries(
                records, authority=self._instrument_authority() if needs_authority else {}, seen_at=now
            )
            fresh = list({e["key"]: e for e in entries if e["key"] not in ledger}.values())
            for entry in fresh:
                ledger[entry["key"]] = entry
            emitted_path = path.with_name("community_emitted.jsonl")
            done = self._read_markers(emitted_path, persisted_only=persisted_only)
            rows = community_daily_rows_from_ledger(
                ledger, {(e["symbol"], e["day"]) for e in entries}, now=_feature_time(now), emitted=done
            )
            known = set(done)
            theme_rows: tuple[dict[str, Any], ...] = ()
            fresh_theme: tuple[dict[str, Any], ...] = ()
            known_theme: frozenset[tuple[str, str]] = frozenset()
            if include_themes and self.source_type == "social":
                theme_ledger = dict(load_community_theme_ledger(path, persisted_only=persisted_only, now=now_dt))
                known_theme = self._read_theme_markers(emitted_path, persisted_only=persisted_only)
                theme_entries = community_theme_ledger_entries(
                    records,
                    seen_at=now,
                    now=now_dt,
                    default_platform=self.platform or self.source_id,
                    default_license_scope=self.license_scope,
                )
                fresh_theme_list = list(
                    {
                        e["key"]: e
                        for e in theme_entries
                        if e["key"] not in theme_ledger
                        and (
                            _theme_marker_symbol(str(e.get("tenant_id") or ""), str(e.get("platform") or "")),
                            str(e.get("week") or ""),
                        )
                        not in known_theme
                    }.values()
                )
                for entry in fresh_theme_list:
                    theme_ledger[entry["key"]] = entry
                theme_rows = community_theme_rows_from_ledger(
                    theme_ledger,
                    now=now_dt,
                    emitted=known_theme,
                    blocked_weeks=blocked_theme_weeks,
                )
                fresh_theme = tuple(fresh_theme_list)
            return _FeaturePlan(
                tuple(rows), tuple(rejected_list), tuple(fresh), frozenset(known),
                theme_rows=theme_rows, fresh_theme_entries=fresh_theme, known_theme_markers=known_theme,
            )
        return _FeaturePlan((), (), (), frozenset())

    def _persist_theme_ledger_and_markers(
        self,
        ledger_path: Path,
        fresh_theme_entries: Sequence[Mapping[str, Any]],
        selected_themes: Sequence[Mapping[str, Any]],
        *,
        persisted: bool,
        now: datetime,
    ) -> None:
        if fresh_theme_entries:
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with ledger_path.open("a", encoding="utf-8") as handle:
                for entry in fresh_theme_entries:
                    handle.write(json.dumps({**entry, "persisted": persisted}, sort_keys=True, ensure_ascii=False) + "\n")
        if ledger_path.is_file():
            # Enforce §6.4 90-day text retention even on empty/no-new-input acknowledgements;
            # _compact_community_theme_ledger is a no-op (no rewrite) unless expired/duplicate/over-cap.
            _compact_community_theme_ledger(ledger_path, now=now)
        if not selected_themes:
            return
        emitted_path = ledger_path.with_name("community_emitted.jsonl")
        known_theme = set(self._read_theme_markers(emitted_path, persisted_only=persisted))
        new_theme_markers: list[Mapping[str, Any]] = []
        for row in selected_themes:
            sym, week, step, chash = (
                str(row["marker_symbol"]), str(row["week"]), str(row["available_time"]), str(row["content_hash"])
            )
            if (sym, week) in known_theme:
                continue
            known_theme.add((sym, week))
            new_theme_markers.append({
                "kind": COMMUNITY_THEME_KIND,
                "symbol": sym,
                "day": week,
                "step": step,
                "content_hash": chash,
                "persisted": persisted,
            })
        if new_theme_markers:
            emitted_path.parent.mkdir(parents=True, exist_ok=True)
            with emitted_path.open("a", encoding="utf-8") as handle:
                for marker in new_theme_markers:
                    handle.write(json.dumps(marker, sort_keys=True) + "\n")
            _compact_community_theme_emitted(emitted_path)

    def _commit_governed_features(
        self,
        plan: "_FeaturePlan",
        *,
        limit: int | None,
        trace_id: str = "",
        persisted: bool = False,
        include_themes: bool = False,
    ) -> tuple[tuple[SourceRecord, ...], tuple[dict[str, str], ...]]:
        """Return up to ``limit`` rows; acknowledge ledger/markers only for what is returned."""
        rows = self._select_feature_rows(plan, limit)
        theme_limit = None if limit is None else max(limit - len(rows), 0)
        selected_themes = self._select_theme_rows(plan, theme_limit) if include_themes else ()
        if self.dataset == TW_COMMUNITY_DAILY_DATASET or self.source_type == "social":
            path = self._community_ledger_path()
            if plan.fresh_entries:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    for entry in plan.fresh_entries:
                        handle.write(json.dumps({**entry, "persisted": persisted}, sort_keys=True) + "\n")
            emitted_path = path.with_name("community_emitted.jsonl")
        elif self.dataset == TW_MACRO_SERIES_DATASET or self.source_type == "macro":
            emitted_path = self._macro_emitted_path()
        else:
            return (), plan.rejected
        known = set(self._read_markers(emitted_path, persisted_only=persisted))
        new_markers = []
        for r in rows:
            marker = (r["symbol"], r["event_time"], r["available_time"])
            if marker not in known:
                known.add(marker)
                new_markers.append(marker)
        if new_markers:
            emitted_path.parent.mkdir(parents=True, exist_ok=True)
            with emitted_path.open("a", encoding="utf-8") as handle:
                for m in new_markers:
                    handle.write(json.dumps({"symbol": m[0], "day": m[1], "step": m[2],
                                             "persisted": persisted}) + "\n")
        feature_records = feature_rows_to_records(rows, connector_id=self.connector_id,
                                                  trace_id=trace_id, license_scope=self.license_scope)
        theme_records: tuple[SourceRecord, ...] = ()
        if include_themes and self.source_type == "social":
            now_dt = self.clock() if self.clock else datetime.now(timezone.utc)
            self._persist_theme_ledger_and_markers(
                self._community_ledger_path(), plan.fresh_theme_entries, selected_themes,
                persisted=persisted, now=now_dt,
            )
            theme_records = self._theme_rows_to_records(selected_themes, trace_id=trace_id)
        return (*feature_records, *theme_records), plan.rejected

    @staticmethod
    def _select_feature_rows(plan: "_FeaturePlan", limit: int | None) -> tuple:
        rows = tuple(r for r in plan.rows if not plan.is_acked(r)) if _DEFER_ACK.get() else plan.rows
        if limit is not None and len(rows) > limit:
            # An output cap must never starve unacknowledged revisions: keep those first
            # (then already-acknowledged replays), preserving chronological order.
            ranked = sorted(range(len(rows)), key=lambda i: (plan.is_acked(rows[i]), i))[:limit]
            rows = tuple(rows[i] for i in sorted(ranked))
        return tuple(rows)

    @staticmethod
    def _select_theme_rows(plan: "_FeaturePlan", limit: int | None) -> tuple:
        rows = tuple(r for r in plan.theme_rows if not plan.is_theme_acked(r))
        if limit is not None and len(rows) > limit:
            rows = rows[:limit]
        return rows

    def fetch_bundle(self, *, cursor: str | None = None, trace_id: str = "") -> CollectorPullResult:
        return self.pull(cursor=cursor, trace_id=trace_id)

    # -- raw storage -----------------------------------------------------------
    @staticmethod
    def _is_empty_component_bundle(bundle: VerifiedBundle) -> bool:
        """A complete components bundle with no row left to store; the store itself proves it."""
        return (bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX)
                and bundle.status == "complete" and not bundle.items)

    def _raw_bundle_path(self, bundle: VerifiedBundle) -> Path:
        return (self._raw_root() / "raw" / _slug(self.connector_id) / _slug(self.dataset)
                / f"date={bundle.date}" / f"bundle-{bundle.run_id}")

    def _boundary_ack(self, bundle: VerifiedBundle) -> dict[str, str]:
        return {"source_id": self.source_id, "connector_id": self.connector_id, "cursor": bundle.cursor,
                "manifest_sha256": _manifest_sha(bundle.manifest)}

    def _acknowledge_boundary(self, bundle: VerifiedBundle, *, reserved: int = 0) -> None:
        # Called only by the native delivery acknowledgement, after the
        # scheduler/pipeline's existing persistence checks. Raw caching and
        # legacy eager pulls never create this receipt.
        if bundle.breadth_backfill_day:
            return  # the committed keyed row binds the manifest, no raw cache to seal
        bundle_dir = self._raw_bundle_path(bundle)
        component = bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX)
        if component and not bundle_dir.is_dir():
            return  # nothing was cached, so there is nothing to seal
        if (
            not bundle_dir.is_dir()
            and self._is_survivorship_aux_bundle(bundle)
            and self._find_persisted_identical_bundle(bundle, persisted_only=True) is not None
        ):
            return
        path = bundle_dir / "persisted_boundary.json"
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        ack = self._boundary_ack(bundle)
        if component:
            # A receipt is written once, by the pull that wrote the copy; local content is never re-signed.
            if (path.exists() or not self._component_cache_intact(bundle, complete=True)
                    or self._cached_rows_unstored(bundle)):
                return
            # lets retention verify the cached copy without the collector
            ack["cache_manifest_sha256"] = _sha256((bundle_dir / "manifest.json").read_bytes())
            ack_text = json.dumps(ack, sort_keys=True)
            if not self._components_fit(len(ack_text.encode()), reserved=reserved):
                return
        else:
            ack_text = json.dumps(ack, sort_keys=True)
        tmp.write_text(ack_text, encoding="utf-8")
        os.replace(tmp, path)
        if component:
            _invalidate_component_cache_globals(bundle_dir)
            _still_sealed(bundle_dir, self.source_id, self.connector_id)

    def _component_cache_intact(self, bundle: VerifiedBundle, *, complete: bool = False) -> bool:
        """Whether the cached copy still is what ``bundle`` names (true when there is none).

        A receipted copy must hold exactly its listed files. One without a receipt may be cut short
        by a stopped pull, unless ``complete``, but nothing in it may differ from the producer's.
        A ``complete`` copy also holds every file a stored row names in it.
        """
        cache = self._raw_bundle_path(bundle)
        if not cache.is_dir():
            return True
        try:
            receipt = cache / "persisted_boundary.json"
            if receipt.exists():
                stored = json.loads(receipt.read_bytes())
                stored.pop("cache_manifest_sha256", None)
                if stored != self._boundary_ack(bundle) or not _still_sealed(
                        cache, self.source_id, self.connector_id):
                    return False
                if not complete:
                    return True
            expected = {PurePosixPath(i["raw_path"]).name: str(i["content_sha256"]).lower()
                        for i in bundle.manifest_items.values()}
            listed: set[str] = set()
            manifest_path = cache / "manifest.json"
            if manifest_path.exists():
                manifest = json.loads(manifest_path.read_bytes())
                producer = manifest.pop("producer_manifest_sha256", None)
                if manifest.pop("cache_connector_id", None) not in (None, self.connector_id):
                    return False
                if producer not in (None, _manifest_sha(bundle.manifest)) or {
                        **manifest, "items": None} != {**bundle.manifest, "items": None} or any(
                        bundle.manifest_items.get(i["item_id"]) != i for i in manifest["items"]):
                    return False
                listed = {PurePosixPath(i["raw_path"]).name for i in manifest["items"]}
            names = {p.name for p in cache.iterdir() if not (p.name.startswith(".") and p.name.endswith(".tmp"))}
            names -= {"manifest.json", "persisted_boundary.json"}
            if complete and (not manifest_path.exists() or names != listed
                             or not self._cited_files(bundle) <= names):
                return False
            return all(name in expected and _sha256((cache / name).read_bytes()) == expected[name]
                       for name in names)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    @staticmethod
    def _verify_local_raw_file(path: Path, *, expected_sha: str, expected_bytes: int | None) -> bytes | None:
        try:
            st = path.stat()
            if not stat.S_ISREG(st.st_mode):
                return None
            size = st.st_size
            if size > MAX_RAW_BYTES or (expected_bytes is not None and size != expected_bytes):
                return None
            data = path.read_bytes()
        except OSError:
            return None
        if len(data) != size or _sha256(data) != expected_sha:
            return None
        return data

    @staticmethod
    def _raw_record_trade_date(data: bytes) -> str | None:
        if not data.lstrip().startswith(b"{"):
            return None
        try:
            doc = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(doc, Mapping):
            return None
        record = doc.get("record")
        raw_day = record.get("trade_date") if isinstance(record, Mapping) else doc.get("trade_date")
        text = str(raw_day or "").strip()
        if not text:
            compact = str(doc.get("date") or "").strip()
            if re.fullmatch(r"\d{8}", compact):
                text = f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
        return text or None

    def _verify_priority_latest_inherited_raw_files(
        self,
        bundle: VerifiedBundle,
        *,
        root: Path,
        missing: Mapping[str, tuple[str, str, int | None]],
    ) -> bool:
        bundle_trade_date = _bundle_trade_date(bundle.manifest, bundle.items)
        date.fromisoformat(bundle.date)
        raw_base = self._raw_root() / "raw" / _slug(self.connector_id) / _slug(self.dataset)
        if not raw_base.is_dir():
            return False
        missing_names = {raw_name for raw_name, _, _ in missing.values()}
        missing_shas = {sha for _, sha, _ in missing.values()}
        candidates: list[tuple[str, Path, Mapping[str, Mapping[str, Any]], set[str], bool]] = []
        for date_entry in os.scandir(raw_base):
            if not date_entry.is_dir() or not date_entry.name.startswith("date="):
                continue
            dir_date = date_entry.name[len("date="):]
            try:
                date.fromisoformat(dir_date)
            except ValueError:
                continue
            if dir_date < bundle_trade_date or dir_date > bundle.date:
                continue
            for bundle_entry in os.scandir(date_entry.path):
                if not bundle_entry.is_dir() or not bundle_entry.name.startswith("bundle-"):
                    continue
                candidate_dir = Path(bundle_entry.path)
                if candidate_dir == root:
                    continue
                dir_run_id = bundle_entry.name[len("bundle-"):]
                if dir_run_id.startswith(("status-recollect-", VOLUME_COMPONENT_RUN_PREFIX)):
                    continue
                dir_run_day = _run_trade_date(dir_run_id)
                if dir_run_day is not None and dir_run_day != bundle_trade_date:
                    continue
                try:
                    present_files = {
                        f.name
                        for f in os.scandir(candidate_dir)
                        if not f.name.startswith(".") and f.name not in ("manifest.json", "persisted_boundary.json")
                    }
                except OSError:
                    continue
                if not present_files or (
                    not (present_files & missing_names)
                    and not any(name.partition(".")[0].lower() in missing_shas for name in present_files)
                ):
                    continue
                manifest_path = candidate_dir / "manifest.json"
                try:
                    mst = manifest_path.stat()
                    if not stat.S_ISREG(mst.st_mode) or mst.st_size > MAX_MANIFEST_BYTES:
                        continue
                    other_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(other_manifest, dict):
                    continue
                if (
                    str(other_manifest.get("source_id") or "") != self.source_id
                    or str(other_manifest.get("status") or "") != "complete"
                    or str(other_manifest.get("schema_version") or "") not in SUPPORTED_BUNDLE_SCHEMA_VERSIONS
                ):
                    continue
                other_run_id = str(other_manifest.get("run_id") or "").strip()
                if not other_run_id or bundle_entry.name != f"bundle-{other_run_id}":
                    continue
                try:
                    other_finished = _utc(other_manifest.get("finished_at"), "finished_at")
                    _utc(other_manifest.get("started_at"), "started_at")
                except SourceEvidenceError:
                    continue
                other_cursor = _cursor_key(other_finished, other_run_id)
                if other_cursor >= bundle.cursor:
                    continue
                manifest_day = str(other_manifest.get("trade_date") or "").strip()
                if manifest_day and manifest_day != bundle_trade_date:
                    continue
                other_run_day = _run_trade_date(other_run_id)
                if other_run_day is not None and other_run_day != bundle_trade_date:
                    continue
                other_items_raw = other_manifest.get("items")
                if not isinstance(other_items_raw, list) or not other_items_raw:
                    continue
                other_items: dict[str, Mapping[str, Any]] = {}
                shas: list[str] = []
                valid_manifest = True
                for raw_item in other_items_raw:
                    if not isinstance(raw_item, Mapping):
                        valid_manifest = False
                        break
                    oid = str(raw_item.get("item_id") or "").strip()
                    osha = str(raw_item.get("content_sha256") or "").strip().lower()
                    if not oid or oid in other_items or not re.fullmatch(r"[0-9a-f]{64}", osha):
                        valid_manifest = False
                        break
                    other_items[oid] = raw_item
                    shas.append(osha)
                if not valid_manifest:
                    continue
                if compute_bundle_sha256(shas) != str(other_manifest.get("bundle_sha256") or "").lower():
                    continue
                day_proven_by_header = bool(manifest_day == bundle_trade_date or other_run_day == bundle_trade_date)
                candidates.append((other_cursor, candidate_dir, other_items, present_files, day_proven_by_header))

        candidates.sort(key=lambda c: c[0], reverse=True)
        remaining = dict(missing)
        for _, candidate_dir, other_items, present_files, day_proven_by_header in candidates:
            if not remaining:
                break
            resolved_ids: list[str] = []
            for item_id, (_, expected_sha, expected_bytes) in remaining.items():
                other_item = other_items.get(item_id)
                if other_item is None:
                    continue
                if str(other_item.get("content_sha256") or "").strip().lower() != expected_sha:
                    continue
                try:
                    other_bytes = int(other_item["bytes"]) if "bytes" in other_item else None
                    other_raw_name = PurePosixPath(_safe_raw_path(str(other_item.get("raw_path") or ""))).name
                except (ValueError, TypeError, SourceEvidenceError):
                    continue
                if other_bytes is not None and expected_bytes is not None and other_bytes != expected_bytes:
                    continue
                if other_raw_name not in present_files:
                    continue
                check_bytes = expected_bytes if expected_bytes is not None else other_bytes
                data = self._verify_local_raw_file(
                    candidate_dir / other_raw_name,
                    expected_sha=expected_sha,
                    expected_bytes=check_bytes,
                )
                if data is None:
                    return False
                if not day_proven_by_header:
                    raw_day = self._raw_record_trade_date(data)
                    if raw_day is not None and raw_day != bundle_trade_date:
                        continue
                resolved_ids.append(item_id)
            for item_id in resolved_ids:
                del remaining[item_id]
        return not remaining

    def _is_survivorship_aux_bundle(self, bundle: VerifiedBundle) -> bool:
        return (self.dataset in SURVIVORSHIP_EVIDENCE_DATASETS
                or bundle.run_id.startswith(("status-recollect-", VOLUME_COMPONENT_RUN_PREFIX)))

    def _keyed_aux_bundle_persisted(self, bundle: VerifiedBundle) -> bool:
        """Confirm that the keyed store already holds every partition/coverage summary of ``bundle``."""
        from ..daily_bars_store import (
            KEYED_DATASETS,
            KeyedDatasetStore,
            parse_suspension_endpoint,
            valid_keyed_survivorship_summary,
        )

        root = self._raw_root()
        if self.dataset == TW_TRADING_SUSPENSION_DATASET:
            store = KeyedDatasetStore(root, KEYED_DATASETS[TW_TRADING_SUSPENSION_DATASET])
            needed_coverage: dict[str, set[tuple[str, str, str, str]]] = {}
            needed_dates: set[str] = set()
            for row in bundle.items:
                day = str(row.get("trade_date") or row.get("date") or "")[:10]
                if len(day) == 10:
                    needed_dates.add(day)
                venue = str(row.get("venue") or "")
                endpoint = str(row.get("api_endpoint") or row.get("url") or "")
                parsed = parse_suspension_endpoint(venue, endpoint)
                if parsed is not None:
                    first, last, ep = parsed
                    needed_coverage.setdefault(last, set()).add((venue, first, last, ep))
                    needed_dates.add(last)
            if not needed_dates:
                return False
            for day in sorted(needed_dates):
                manifest = store.read_manifest(day)
                summary = valid_keyed_survivorship_summary(manifest, base_dir=store.base)
                if summary is None:
                    return False
                required = needed_coverage.get(day)
                if required:
                    windows_map = summary.get("windows") or {}
                    for venue, first, last, ep in required:
                        if [first, last, ep] not in (windows_map.get(venue) or []):
                            return False
            return True
        if self.dataset == TW_TRADING_HOLIDAYS_DATASET:
            store = KeyedDatasetStore(root, KEYED_DATASETS[TW_TRADING_HOLIDAYS_DATASET])
            needed_dates = {
                str(row.get("trade_date") or row.get("date") or "")[:10]
                for row in bundle.items
                if len(str(row.get("trade_date") or row.get("date") or "")[:10]) == 10
            }
            if not needed_dates:
                return False
            for day in sorted(needed_dates):
                if valid_keyed_survivorship_summary(store.read_manifest(day), base_dir=store.base) is None:
                    return False
            return True
        if bundle.run_id.startswith("status-recollect-"):
            store = KeyedDatasetStore(root, KEYED_DATASETS["tw_market_status_capture"])
            if not bundle.items:
                return False
            for row in bundle.items:
                day = str(row.get("trade_date") or row.get("date") or "")[:10]
                venue = str(row.get("venue") or "")
                sha = str(row.get("response_sha256") or "")
                if len(day) != 10 or not venue or len(sha) != 64:
                    return False
                summary = valid_keyed_survivorship_summary(store.read_manifest(day), base_dir=store.base)
                if summary is None:
                    return False
                if not any(
                    obs.get("trade_date") == day
                    and obs.get("venue") == venue
                    and f"response-sha256:{sha}" in str(obs.get("ref") or "")
                    for obs in summary.get("observations") or ()
                ):
                    return False
            return True
        return False

    def _components_view(self, bundle: VerifiedBundle) -> VerifiedBundle:
        """``bundle`` limited to volume components of listed symbols that are not stored yet.

        Reconciliation refuses a category stored twice, so a stored row is never delivered again,
        also when the symbol list grew since. Missing or invalid symbol lists pause the bundle; a
        valid list with only non-TWSE symbols (``.TWO``/``.TPEX``) traverses empty without pausing.
        """
        codes_tuple, sym_status = _parse_intraday_symbol_list()
        if sym_status == "unavailable":
            return self._paused_components(bundle, f"intraday_symbol_list_unavailable:{VOLUME_COMPONENT_SYMBOLS_ENV}")
        if sym_status == "invalid":
            return self._paused_components(bundle, f"intraday_symbol_list_invalid:{VOLUME_COMPONENT_SYMBOLS_ENV}")
        if sym_status == "no_twse":
            return replace(bundle, items=())
        codes = frozenset(codes_tuple)

        def listed(row: Mapping[str, Any]) -> bool:
            # Other rows, and rows without a usable symbol, go on to validation.
            symbol = row.get("symbol")
            return row.get("dataset") != VOLUME_COMPONENT_DATASET or not isinstance(symbol, str) or symbol in codes

        rows = [row for row in bundle.items if listed(row)]
        stored = self._stored_component_shas({str(row.get("trade_date") or "") for row in rows})
        return replace(bundle, items=tuple(row for row in rows if self._item_sha(bundle, row) not in stored))

    def _stored_component_metadata(
        self, days: Iterable[str], *, read_counter: list[int] | None = None
    ) -> Iterable[Mapping[str, Any]]:
        """Validated ``metadata`` mappings of every complete stored row of the sessions."""
        for day in days:
            day_dir = self._raw_root() / "normalized" / VOLUME_COMPONENT_DATASET / f"date={day}"
            if not day_dir.is_dir():
                continue
            for path in sorted(day_dir.iterdir()):
                if _component_run_id(path.name) is None:
                    continue
                opener = gzip.open if path.suffix == ".gz" else open
                file_bytes = 0
                try:
                    with opener(path, "rb") as handle:
                        for line in handle:
                            file_bytes += len(line)
                            if read_counter is not None:
                                read_counter[0] += len(line)
                            if not line.endswith(b"\n"):
                                continue
                            try:
                                rec = json.loads(line)
                            except ValueError as exc:
                                logger.error("volume components run file %s has invalid JSON line: %s", path, exc)
                                continue
                            if not isinstance(rec, Mapping):
                                logger.error("volume components run file %s has non-object line", path)
                                continue
                            meta = rec.get("metadata")
                            if not isinstance(meta, Mapping):
                                logger.error("volume components run file %s has non-object metadata", path)
                                continue
                            yield meta
                except (OSError, EOFError, ValueError, AttributeError, zlib.error) as exc:
                    if read_counter is not None and file_bytes == 0:
                        try:
                            read_counter[0] += path.stat().st_size
                        except OSError:
                            pass
                    logger.error("volume components run file %s cannot be read: %s", path, exc)

    def _stored_component_shas(
        self,
        days: Iterable[str],
        *,
        manifest_memo: dict[Path, dict[str, str] | None] | None = None,
        raw_file_memo: dict[Path, tuple[str, Mapping[str, Any]] | None] | None = None,
        read_counter: list[int] | None = None,
    ) -> set[str]:
        root = self._raw_root()
        unsealed_index = _UNSEALED_RECOVERY_INDEX.get()
        shas: set[str] = set()
        m_memo = manifest_memo if manifest_memo is not None else {}
        r_memo = raw_file_memo if raw_file_memo is not None else {}
        for meta in self._stored_component_metadata(days, read_counter=read_counter):
            validated = _validated_component_meta(
                meta,
                root=root,
                unsealed_index=unsealed_index,
                manifest_memo=m_memo,
                raw_file_memo=r_memo,
                read_counter=read_counter,
            )
            if validated is not None:
                shas.add(validated[0])
        return shas

    def _cached_rows_unstored(self, bundle: VerifiedBundle) -> bool:
        """Whether the cached copy lists a row no run file holds (its pull stopped before storing it)."""
        try:
            items = json.loads((self._raw_bundle_path(bundle) / "manifest.json").read_bytes())["items"]
            days = {match.group(0) for item in items
                    if (match := re.search(r"\d{4}-\d{2}-\d{2}", str(item["item_id"])))}
            stored = self._stored_component_shas(days)
            return any(str(item["content_sha256"]).lower() not in stored for item in items)
        except FileNotFoundError:
            return False  # no cached copy
        except (OSError, ValueError, KeyError, TypeError):
            return True

    @staticmethod
    def _item_sha(bundle: VerifiedBundle, row: Mapping[str, Any]) -> str:
        return str(bundle.manifest_items[str(row["id"]).strip()]["content_sha256"]).lower()

    @staticmethod
    def _paused_components(bundle: VerifiedBundle, reason: str) -> VerifiedBundle:
        return replace(bundle, items=(), manifest={**bundle.manifest, "status": "paused", "paused_reason": reason})

    def _components_to_store(
        self,
        bundle: VerifiedBundle,
        hold: "_ComponentsHold",
        *,
        transport: BundleTransport,
        replay: bool = False,
        first_page_cap: int | None = None,
        page_cap: int | None = None,
        deadline: float | None = None,
        defer_unavailable: bool = False,
        report_bundle: Callable[[], VerifiedBundle] | None = None,
    ) -> VerifiedBundle | None:
        """The rows of ``bundle`` this pull may store; None leaves the bundle for the next pull.

        Capacity is judged and the rows stay reserved under the store lock. A refused bundle is
        consumed without rows, so price bundles behind it flow, and is recorded to be replayed.
        A replayed bundle does not move the cursor, so it is recorded before its first page too: the
        acknowledgement of the page that stores its last row removes it.
        """
        if bundle.status != "complete":
            raise SourceEvidenceError(
                f"collector bundle volume components must have status 'complete', got {bundle.status!r}"
            )
        # Every outcome below can lead to a cache, receipt or queue write here or at acknowledgement.
        if hold.lock is None:
            hold.lock = lock_volume_components(self._raw_root())
            if hold.lock is None:
                raise _ComponentsStoreBusy()
            restore_component_leftovers(self._raw_root())  # before any row is judged against what is stored
        _, sym_status = _parse_intraday_symbol_list()
        if sym_status == "invalid" or (sym_status == "unavailable" and defer_unavailable):
            deferred_now = self._deferred_components()
            if bundle.cursor in deferred_now or self._cache_unfinished(bundle):
                hold.unmatched.add(bundle.cursor)
            hold.symbol_list_blocked.add(bundle.cursor)
            return replace(bundle, items=())
        if sym_status == "unavailable":
            return self._components_view(bundle)
        if sym_status == "no_twse":
            deferred_now = self._deferred_components()
            if bundle.cursor in deferred_now or self._cache_unfinished(bundle):
                hold.unmatched.add(bundle.cursor)
            return replace(bundle, items=())
        cache = self._raw_bundle_path(bundle)
        if cache.with_name(VOLUME_COMPONENTS_PRUNING_PREFIX + cache.name).exists():
            # A half-removed copy of this cache is the sweep's to finish: nothing is written beside it.
            self._defer_components(bundle.cursor, reserved=hold.reserved_bytes)
            hold.refused.add(bundle.cursor)
            return replace(bundle, items=())
        unsealed_bundle = (
            bundle
            if (cache.is_dir() and not (cache / "persisted_boundary.json").exists()
                and self._component_cache_intact(bundle, complete=False))
            else None
        )
        unsealed_index = _unsealed_bundle_index(unsealed_bundle, cache)
        token = _UNSEALED_RECOVERY_INDEX.set(unsealed_index)
        preserved: list[str] = []
        protected_shas: set[str] = set()
        protected_keys: set[tuple[str, str, str]] = set()
        indeterminate_days: set[str] = set()
        try:
            if _DEFER_ACK.get():  # only a configured delivery writes its rows while it holds the lock
                preserved = set_aside_torn_component_runs(
                    self._raw_root(),
                    {str(row.get("trade_date") or "") for row in bundle.items},
                    sealed_memo=hold.sealed_memo,
                    manifest_memo=hold.manifest_memo,
                    raw_file_memo=hold.raw_file_memo,
                )
                if preserved:
                    hold.damaged_runs.update(preserved)
                    # Do not seal, duplicate rows, or recreate a cache referenced by a preserved damaged run.
                    cited_caches, protected_shas, protected_keys, indeterminate_days = (
                        _preserved_component_run_scope(self._raw_root(), preserved)
                    )
                    if cache.resolve() in cited_caches:
                        hold.damaged_run_caches.add(bundle.cursor)
                        return replace(bundle, items=())
            view = self._components_view(bundle)
        finally:
            _UNSEALED_RECOVERY_INDEX.reset(token)
        if preserved and view.status == "complete" and view.items:
            allowed_rows: list[Mapping[str, Any]] = []
            blocked_rows = False
            for row in view.items:
                row_day = str(row.get("trade_date") or "")
                row_key = (row_day, str(row.get("symbol") or ""), str(row.get("category") or ""))
                if (
                    row_day in indeterminate_days
                    or self._item_sha(view, row) in protected_shas
                    or row_key in protected_keys
                ):
                    blocked_rows = True
                else:
                    allowed_rows.append(row)
            if blocked_rows:
                hold.damaged_run_caches.add(bundle.cursor)
                view = replace(view, items=tuple(allowed_rows))
        rows = tuple(row for row in view.items if self._item_sha(view, row) not in hold.claimed)
        if not self._component_cache_intact(bundle):
            hold.damaged.add(bundle.cursor)  # nothing is written over it, and it is never sealed again
            return replace(view, items=())
        if not rows:
            if not view.items and bundle.cursor not in hold.damaged_run_caches:  # otherwise another bundle stores them or a damaged run holds this cache
                self._settle_components(transport, bundle, hold, deadline=deadline,
                                        page_cap=page_cap or self.max_records)
            return replace(view, items=())
        if hold.claimed:
            return None  # one bundle's rows per pull, so the next one is judged against what is stored
        whole = report_bundle() if report_bundle else bundle
        if not _component_reports_proven(
                transport, whole, deadline=deadline, raw_read_concurrency=self.history_raw_read_concurrency,
                check_row=lambda row: self._volume_component_row(
                    str(row["id"]).strip(), row, whole.manifest_items[str(row["id"]).strip()])):
            if not defer_unavailable:
                return None
            self._defer_components(bundle.cursor, reserved=hold.reserved_bytes)  # prices behind it go on
            hold.refused.add(bundle.cursor)
            hold.unproven.add(bundle.cursor)
            return replace(view, items=())
        try:
            usage = volume_components_usage(self._raw_root())
        except OSError as exc:  # consumed without rows, so price bundles behind it flow; replayed later
            logger.error("volume components not stored for %s: the store cannot be listed: %s", bundle.run_id, exc)
            self._defer_components(bundle.cursor, reserved=hold.reserved_bytes)
            hold.refused.add(bundle.cursor)
            return replace(view, items=())
        manifest_fields_escaped = sum(
            len(json.dumps(str(view.manifest.get(k) or ""), ensure_ascii=False).encode("utf-8"))
            for k in ("attribution", "terms_ref", "robots_decision", "collector_version", "fetch_policy_hash")
        )
        needed_bytes = 0
        max_item_raw_bytes = 0
        for row in rows:
            item_raw_bytes = int((view.manifest_items.get(str(row["id"]).strip()) or {}).get("bytes") or 0)
            max_item_raw_bytes = max(max_item_raw_bytes, item_raw_bytes)
            metrics_json_bytes = len(json.dumps(
                _component_metrics(row), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
            title_json_bytes = len(json.dumps(str(row.get("title") or ""), ensure_ascii=False).encode("utf-8"))
            core_row_json_bytes = len(
                json.dumps(
                    {k: v for k, v in row.items() if k not in ("metrics", "title")},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            needed_bytes += max(
                VOLUME_COMPONENTS_ROW_RESERVE_BYTES,
                4 * item_raw_bytes + 4096,
                2 * manifest_fields_escaped
                + 4 * metrics_json_bytes
                + title_json_bytes
                + 6 * core_row_json_bytes
                + item_raw_bytes
                + 4096,
            )
        if page_cap and page_cap > 0:
            first = max(first_page_cap or page_cap, 1)
            chunks = [rows[:first], *(rows[i:i + page_cap] for i in range(first, len(rows), page_cap))]
            needed_run_files = sum(2 * len({str(r.get("trade_date") or "") for r in c}) for c in chunks if c)
            manifest_peak_multiplier = 2 if len(chunks) > 1 else 1
        else:
            needed_run_files = 2 * len({str(r.get("trade_date") or "") for r in rows})
            manifest_peak_multiplier = 1
        # The cache manifest is rewritten whole beside the old one (and per page on paged pulls).
        cache_manifest_bytes = len(self._cache_manifest_text(view, rows).encode("utf-8"))
        needed_bytes += manifest_peak_multiplier * cache_manifest_bytes + max_item_raw_bytes + VOLUME_COMPONENTS_TEMP_RESERVE_BYTES
        if (usage["total_bytes"] + hold.reserved_bytes + needed_bytes > VOLUME_COMPONENTS_MAX_BYTES
                or usage["run_files"] + needed_run_files > VOLUME_COMPONENTS_MAX_RUN_FILES
                or usage["bundles"] + (not self._raw_bundle_path(bundle).is_dir()) > VOLUME_COMPONENTS_MAX_BUNDLES):
            logger.error("volume components not stored for %s: capacity full %s", bundle.run_id, usage)
            self._defer_components(bundle.cursor, reserved=hold.reserved_bytes)  # if it does not fit, the missing receipt finds it again
            hold.refused.add(bundle.cursor)
            return replace(view, items=())
        if replay and not self._defer_components(bundle.cursor, reserved=hold.reserved_bytes) and not _DEFER_ACK.get():
            hold.refused.add(bundle.cursor)  # an eager pull could not resume the pages it leaves
            return replace(view, items=())
        hold.claimed.update(self._item_sha(view, row) for row in rows)
        hold.admitted.add(bundle.cursor)
        hold.reserved_bytes += needed_bytes
        return replace(view, items=rows)

    def _settle_components(self, transport: BundleTransport, bundle: VerifiedBundle, hold: "_ComponentsHold",
                           *, deadline: float | None, page_cap: int) -> None:
        """No row of ``bundle`` is left to store: stop waiting for it only when that is because they are stored.

        A list that matches nothing right now keeps the bundle deferred. Stored rows whose pull stopped
        before its acknowledgement get their cache verified, completed and sealed first. Cached files are
        verified where they are; only missing ones are fetched, a page per pull within its read budget.
        """
        deferred, queue_damaged = self._read_deferred_components()
        codes = frozenset(_intraday_symbol_codes())
        cache = self._raw_bundle_path(bundle)
        cited = self._cited_files(bundle) if cache.is_dir() else set()

        def needed(row: Mapping[str, Any]) -> bool:
            item = bundle.manifest_items[str(row["id"])]
            return row.get("symbol") in codes or PurePosixPath(item["raw_path"]).name in cited

        listed = tuple(row for row in bundle.items if needed(row))
        if not listed:
            # A cached copy with rows never stored keeps waiting too, for the list to name them again.
            if bundle.cursor in deferred or (self._cache_unfinished(bundle)
                                             and self._defer_components(bundle.cursor, reserved=hold.reserved_bytes)):
                hold.unmatched.add(bundle.cursor)
            return
        receipt = cache / "persisted_boundary.json"
        # Without a cache, another bundle stored these rows: there is nothing to complete.
        if _DEFER_ACK.get() and cache.is_dir() and not receipt.is_file():
            items = {str(row["id"]): bundle.manifest_items[str(row["id"])] for row in listed}
            absent = [row for row in listed
                      if not (cache / PurePosixPath(items[str(row["id"])]["raw_path"]).name).exists()]
            missing = sum(int(items[str(row["id"])]["bytes"]) for row in absent)
            # The new manifest is written beside the old one, which the usage already counts.
            missing += len(self._cache_manifest_text(bundle, listed).encode())
            if self._components_fit(missing, reserved=hold.reserved_bytes):
                wanted = tuple(absent[:max(page_cap - hold.raw_reads, 0)])
                raw: Mapping[str, bytes] = {}
                if wanted and (deadline is None or time.monotonic() < deadline):
                    hold.raw_reads += len(wanted)
                    try:
                        raw = _verify_raw_window(transport, replace(bundle, items=wanted), item_window=None,
                                                 deadline=deadline, raw_read_concurrency=1).raw_bytes
                    except TimeoutError:
                        logger.warning("volume components %s: cache completion ran out of time", bundle.run_id)
                self._write_raw([(replace(bundle, items=listed, raw_bytes=raw), {})], ())
                self._acknowledge_boundary(bundle, reserved=hold.reserved_bytes)  # seals only a complete, intact and stored copy
            if not receipt.is_file():
                hold.unmatched.add(bundle.cursor)
                self._defer_components(bundle.cursor, reserved=hold.reserved_bytes)
                return
        if not queue_damaged and bundle.cursor in deferred:
            self._save_deferred_components(deferred - {bundle.cursor}, reserved=hold.reserved_bytes)

    def _cache_unfinished(self, bundle: VerifiedBundle) -> bool:
        """An unsealed cache that lacks a file or a listed row, so it cannot be sealed as it is."""
        cache = self._raw_bundle_path(bundle)
        return (cache.is_dir() and not (cache / "persisted_boundary.json").is_file()
                and (not self._component_cache_intact(bundle, complete=True) or self._cached_rows_unstored(bundle)))

    def _unqueued_components(self, transport: BundleTransport, source_entries: Sequence[tuple[str, Mapping[str, Any]]],
                             base_cursor: str | None, known: set[str], hold: "_ComponentsHold",
                             deadline: float | None) -> set[str]:
        """Consumed bundles with rows still missing that no queue entry names (a full store takes none).

        Judged from what is stored, so a refusal stays visible on every pull without writing anything.
        A bundle not read yet waits for a pull with time and reads left, and counts as missing until then.
        """
        wanted = self._unstored_components(source_entries, base_cursor) - known
        missing: set[str] = set()
        for key, entry in sorted((pair for pair in source_entries if pair[0] in wanted),
                                 key=lambda pair: (self._turn(transport, pair[1])[0], pair[0])):
            memo = self._component_key(transport, entry)
            if not _is_valid_component_run_id(_raw_run_id(entry)):
                self._send_back(memo, failed=True)
                missing.add(key)
                continue
            state = self._listed_rows_state(memo)
            if (state is None and _intraday_symbol_codes() and hold.rereads < VOLUME_COMPONENTS_MAX_REREADS
                    and (deadline is None or time.monotonic() < deadline)):
                hold.rereads += 1
                try:
                    self._remember_component_rows(memo, self._verified_metadata(transport, entry))
                except (SourceEvidenceError, OSError) as exc:
                    logger.error("volume components %s cannot be judged: %s", entry.get("run_id"), exc)
                    self._send_back(memo, failed=True)
                state = self._listed_rows_state(memo)
            if state not in {"stored", "unlisted"}:
                missing.add(key)
        return missing

    def _deferred_components_path(self) -> Path:
        return self._raw_root() / f"volume-components-deferred-{_slug(self.connector_id)}.json"

    def _read_deferred_components(self) -> tuple[set[str], bool]:
        """(cursors within replay horizon, damaged). Corrupt/unreadable queue files never abort pulls."""
        path = self._deferred_components_path()
        try:
            with path.open("rb") as handle:
                st = os.fstat(handle.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size > VOLUME_COMPONENTS_DEFERRED_MAX_BYTES:
                    raise ValueError(
                        f"deferred queue size exceeds {VOLUME_COMPONENTS_DEFERRED_MAX_BYTES} byte cap"
                    )
                raw = handle.read(VOLUME_COMPONENTS_DEFERRED_MAX_BYTES + 1)
            if len(raw) > VOLUME_COMPONENTS_DEFERRED_MAX_BYTES:
                raise ValueError(
                    f"deferred queue size exceeds {VOLUME_COMPONENTS_DEFERRED_MAX_BYTES} byte cap"
                )
            doc = json.loads(raw.decode("utf-8"))
            if not isinstance(doc, dict) or set(doc.keys()) != {"cursors"} or not isinstance(doc.get("cursors"), list):
                raise ValueError("deferred queue must be a JSON object with only a cursors list")
            if len(doc["cursors"]) > VOLUME_COMPONENTS_MAX_DEFERRED:
                raise ValueError(
                    f"deferred queue has {len(doc['cursors'])} entries, over cap {VOLUME_COMPONENTS_MAX_DEFERRED}"
                )
            horizon = datetime.now(timezone.utc) - timedelta(days=VOLUME_COMPONENTS_REPLAY_DAYS)
            out: set[str] = set()
            for key in doc["cursors"]:
                if _parse_component_cursor(key) >= horizon:
                    out.add(key)
            return out, False
        except FileNotFoundError:
            return set(), False
        except (OSError, ValueError, KeyError, TypeError, AttributeError, SourceEvidenceError) as exc:
            logger.error("volume components deferred queue %s is unreadable or damaged: %s", path, exc)
            return set(), True

    def _deferred_components(self) -> set[str]:
        """Bundles waiting to be stored, without those past the replay horizon."""
        return self._read_deferred_components()[0]

    def _defer_components(self, cursor: str, *, reserved: int = 0) -> bool:
        """Record one waiting bundle; False when invalid, damaged, or out of room."""
        try:
            _parse_component_cursor(cursor)
        except (ValueError, SourceEvidenceError):
            logger.error("volume components refusing invalid deferred cursor: %r", cursor)
            return False
        deferred, damaged = self._read_deferred_components()
        if damaged:
            return False  # preserve corrupt queue evidence untouched
        if cursor in deferred:
            return True
        return (len(deferred) < VOLUME_COMPONENTS_MAX_DEFERRED
                and self._save_deferred_components(deferred | {cursor}, reserved=reserved))

    def _components_fit(self, added_bytes: int, *, reserved: int = 0) -> bool:
        try:
            total = volume_components_usage(self._raw_root())["total_bytes"]
        except OSError as exc:
            logger.error("volume components usage cannot be counted: %s", exc)
            return False
        return total + reserved + added_bytes <= VOLUME_COMPONENTS_MAX_BYTES

    def _save_deferred_components(self, cursors: set[str], *, reserved: int = 0) -> bool:
        if len(cursors) > VOLUME_COMPONENTS_MAX_DEFERRED:
            logger.error("volume components queue not written: %s entries exceeds %s entry cap",
                         len(cursors), VOLUME_COMPONENTS_MAX_DEFERRED)
            return False
        payload = json.dumps({"cursors": sorted(cursors)}, separators=(",", ":"))
        payload_bytes = len(payload.encode("utf-8"))
        if payload_bytes > VOLUME_COMPONENTS_DEFERRED_MAX_BYTES:
            logger.error("volume components queue not written: %s bytes exceeds %s byte cap",
                         payload_bytes, VOLUME_COMPONENTS_DEFERRED_MAX_BYTES)
            return False
        if not self._components_fit(payload_bytes, reserved=reserved):  # the new copy sits beside the old one
            logger.error("volume components queue not written: capacity full")
            return False
        path = self._deferred_components_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Written only under the store lock, so one fixed name: a stopped write leaves at most one file.
        for leftover in path.parent.glob(f".{path.name}.*tmp"):
            leftover.unlink(missing_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
        return True

    def _find_persisted_identical_bundle(
        self,
        bundle: VerifiedBundle,
        *,
        persisted_only: bool = False,
    ) -> Path | None:
        """Find an already-persisted local bundle with identical content, URLs/endpoints, and keyed coverage."""
        if not self._is_survivorship_aux_bundle(bundle) or bundle.status != "complete" or not bundle.manifest_items:
            return None
        target_sha = str(bundle.manifest.get("bundle_sha256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", target_sha):
            return None
        raw_base = self._raw_root() / "raw" / _slug(self.connector_id) / _slug(self.dataset)
        if not raw_base.is_dir():
            return None
        target_sig = sorted(
            (
                str(it.get("item_id") or ""),
                str(it.get("url") or ""),
                str(it.get("content_sha256") or "").lower(),
                int(it.get("http_status") or 0),
            )
            for it in bundle.manifest_items.values()
        )
        own_dir = self._raw_bundle_path(bundle)
        candidates: list[tuple[str, str, Path]] = []
        try:
            for date_entry in os.scandir(raw_base):
                if not date_entry.is_dir() or not date_entry.name.startswith("date="):
                    continue
                for bundle_entry in os.scandir(date_entry.path):
                    if not bundle_entry.is_dir() or not bundle_entry.name.startswith("bundle-"):
                        continue
                    candidate_dir = Path(bundle_entry.path)
                    if candidate_dir == own_dir:
                        continue
                    candidates.append((date_entry.name, bundle_entry.name, candidate_dir))
        except OSError:
            return None
        candidates.sort(reverse=True)
        for _date_name, _bundle_name, candidate_dir in candidates:
            manifest_path = candidate_dir / "manifest.json"
            try:
                mst = manifest_path.stat()
                if not stat.S_ISREG(mst.st_mode) or mst.st_size > MAX_MANIFEST_BYTES:
                    continue
                other_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(other_manifest, dict):
                continue
            if (
                str(other_manifest.get("source_id") or "") != self.source_id
                or str(other_manifest.get("status") or "") != "complete"
                or str(other_manifest.get("bundle_sha256") or "").lower() != target_sha
            ):
                continue
            other_items = other_manifest.get("items")
            if not isinstance(other_items, list) or len(other_items) != len(target_sig):
                continue
            other_sig = sorted(
                (
                    str(it.get("item_id") or ""),
                    str(it.get("url") or ""),
                    str(it.get("content_sha256") or "").lower(),
                    int(it.get("http_status") or 0),
                )
                for it in other_items
                if isinstance(it, Mapping)
            )
            if other_sig != target_sig:
                continue
            if persisted_only:
                try:
                    other_run_id = str(other_manifest.get("run_id") or "")
                    other_finished = _utc(other_manifest.get("finished_at"), "finished_at")
                    expected_ack = {
                        "source_id": self.source_id,
                        "connector_id": self.connector_id,
                        "cursor": _cursor_key(other_finished, other_run_id),
                        "manifest_sha256": _sha256(json.dumps(dict(other_manifest), sort_keys=True).encode()),
                    }
                    if json.loads((candidate_dir / "persisted_boundary.json").read_text(encoding="utf-8")) != expected_ack:
                        continue
                except (OSError, ValueError, SourceEvidenceError):
                    continue
            raw_ok = True
            for it in other_items:
                try:
                    raw_name = PurePosixPath(_safe_raw_path(str(it["raw_path"]))).name
                except (KeyError, SourceEvidenceError):
                    raw_ok = False
                    break
                expected_sha = str(it.get("content_sha256") or "").lower()
                expected_bytes = int(it["bytes"]) if "bytes" in it else None
                if self._verify_local_raw_file(
                    candidate_dir / raw_name, expected_sha=expected_sha, expected_bytes=expected_bytes,
                ) is None:
                    raw_ok = False
                    break
            if not raw_ok:
                continue
            if self._keyed_aux_bundle_persisted(bundle):
                return candidate_dir
        return None

    def _has_verified_boundary(self, bundle: VerifiedBundle, *, persisted_only: bool = False) -> bool:
        """A supplied cursor alone cannot prove that this exact bundle was consumed.

        Reuse the raw evidence written only after verification. The manifest and
        local raw hashes must still match. Configured ingestion also requires
        the native persistence acknowledgement. For priority-latest bundles, items
        whose content was unchanged from an earlier verified bundle of this
        connector for the same trade date are matched by content_sha256 and size
        against that earlier bundle's local raw file. No network raw reads are made.
        """
        if day := bundle.breadth_backfill_day:
            from ..daily_bars_store import keyed_dataset_store

            store = keyed_dataset_store(self._raw_root(), TW_MARKET_BREADTH_DATASET)
            if store is None or not store.verify_partition(day)["verified"]:
                return False
            digest = _manifest_sha(bundle.manifest)
            for record in store.records(day):
                for version in (record, *record.get("breadth_versions", ())):
                    collector = version["metadata"].get("collector", {})
                    if (version["connector_id"] == self.connector_id
                            and collector.get("manifest_sha256") == digest):
                        return True
            return False
        root = self._raw_bundle_path(bundle)
        if bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX):
            # No listed row left to store is proven by the store itself. Otherwise (the symbol list
            # grew after consumption) the earlier receipt for this exact bundle still stands.
            if not self._component_cache_intact(bundle):
                return False
            if bundle.status == "complete" and not bundle.items:
                return True
            if not persisted_only:
                return root.is_dir()
            try:
                stored = json.loads((root / "persisted_boundary.json").read_text())
                stored.pop("cache_manifest_sha256", None)
                return stored == self._boundary_ack(bundle)
            except (OSError, ValueError, AttributeError):
                return False
        if not root.is_dir() and self._is_survivorship_aux_bundle(bundle):
            return self._find_persisted_identical_bundle(bundle, persisted_only=persisted_only) is not None
        try:
            if persisted_only and json.loads((root / "persisted_boundary.json").read_text()) != self._boundary_ack(bundle):
                return False
            if json.loads((root / "manifest.json").read_text(encoding="utf-8")) != bundle.manifest:
                return False
            allow_earlier = self._priority_latest_enabled()
            own_names = {entry.name for entry in os.scandir(root)} if allow_earlier else None
            missing: dict[str, tuple[str, str, int | None]] = {}
            # Individually rejected non-market items were hash-verified but never stored.
            rejected_ids = self._nonmarket_rejected_ids(bundle)
            for item_id, item in bundle.manifest_items.items():
                if item_id in rejected_ids:
                    continue
                raw_name = PurePosixPath(_safe_raw_path(str(item["raw_path"]))).name
                expected_sha = str(item["content_sha256"]).lower()
                expected_bytes = int(item["bytes"]) if "bytes" in item else None
                if own_names is None or raw_name in own_names:
                    if self._verify_local_raw_file(
                        root / raw_name, expected_sha=expected_sha, expected_bytes=expected_bytes
                    ) is None:
                        return False
                else:
                    missing[item_id] = (raw_name, expected_sha, expected_bytes)
            if not missing:
                return True
            return self._verify_priority_latest_inherited_raw_files(bundle, root=root, missing=missing)
        except (OSError, ValueError, TypeError, KeyError, SourceEvidenceError):
            return False

    def _raw_root(self) -> Path:
        if self.raw_root:
            return Path(self.raw_root)
        if isinstance(self.transport, LocalDirectoryBundleTransport):
            return Path(self.transport.root_dir) / "raw_store"
        explicit = os.environ.get("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT")
        if explicit:
            return Path(explicit)
        return Path(os.environ.get("SOURCE_INGEST_DATA_DIR", "/data/source-ingest")) / "market_data_store"

    def _write_raw(self, plan: Sequence[tuple[VerifiedBundle, Mapping[str, Any]]], records: Sequence[SourceRecord]) -> None:
        for bundle, _ in plan:
            if bundle.breadth_backfill_day:
                continue
            if bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX) and bundle.status != "complete":
                raise SourceEvidenceError(
                    f"collector bundle volume components must have status 'complete', got {bundle.status!r}"
                )
            if self._is_empty_component_bundle(bundle):
                continue  # nothing to store: no empty receipt directory to accumulate
            target = self._raw_bundle_path(bundle)
            target.mkdir(parents=True, exist_ok=True)
            if bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX):
                # The store lock is held: temporary files here belong to a stopped pull.
                for leftover in target.glob(".*.tmp"):
                    leftover.unlink()
                (target / "persisted_boundary.json").unlink(missing_ok=True)  # sealed again once stored
            # Raw files are written per verified item (windowed pulls verify a bundle in
            # slices), each atomically; the manifest lands once the first slice does.
            for item in bundle.manifest_items.values():
                sha = str(item["content_sha256"]).lower()
                if sha not in bundle.raw_bytes:
                    continue
                dest = target / PurePosixPath(item["raw_path"]).name
                if dest.exists():
                    continue
                tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
                tmp.write_bytes(bundle.raw_bytes[sha])
                os.replace(tmp, dest)
            manifest_path = target / "manifest.json"
            component = bundle.run_id.startswith(VOLUME_COMPONENT_RUN_PREFIX)
            if component or not manifest_path.exists():
                text = (self._cache_manifest_text(bundle, bundle.items, written_only=True) if component
                        else json.dumps(bundle.manifest, sort_keys=True))
                tmp = manifest_path.with_name(f".manifest.{os.getpid()}.tmp")
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, manifest_path)
            if component:
                _invalidate_component_cache_globals(target)
        # Verification/raw caching is not accepted-ingest authority. In
        # particular, do not publish corporate actions here or from the delivery
        # acknowledgement: the pipeline publishes the consumer index only after
        # the authoritative committed source receipt in pipeline.py.
        if self.dataset == CORPORATE_ACTION_DATASET:
            protected = {self._raw_bundle_path(bundle).resolve() for bundle, _ in plan}
            self._prune_corporate_action_raw_bundles(protected)

    def _cache_manifest_text(self, bundle: VerifiedBundle, rows: Sequence[Mapping[str, Any]], *,
                             written_only: bool = False) -> str:
        """The manifest of the component cache once ``rows`` are in it, exactly as it is written.

        It lists the cached rows of every page so far; ``bundle_sha256`` stays the producer's. With
        ``written_only`` a row whose raw file is not there is left out; capacity counts them all.
        """
        target = self._raw_bundle_path(bundle)
        path = target / "manifest.json"
        items = {}
        if path.exists():
            items = {i["item_id"]: i for i in json.loads(path.read_text(encoding="utf-8"))["items"]}
        for row in rows:
            item = bundle.manifest_items[str(row["id"]).strip()]
            if not written_only or (target / PurePosixPath(item["raw_path"]).name).exists():
                items[item["item_id"]] = item
        return json.dumps({**bundle.manifest, "items": list(items.values()),
                           "producer_manifest_sha256": _manifest_sha(bundle.manifest),
                           "cache_connector_id": self.connector_id}, sort_keys=True)

    @staticmethod
    def _measure_raw_bundle_dir(bundle_dir: Path) -> tuple[int, int, bool]:
        """Return (size_bytes, latest_mtime_ns, unreadable) for a raw bundle directory."""
        size = 0
        mtime_ns = 0
        unreadable = False

        def _on_walk_error(_exc: OSError) -> None:
            nonlocal unreadable
            unreadable = True

        for dirpath, _dirnames, filenames in os.walk(bundle_dir, onerror=_on_walk_error):
            parent = Path(dirpath)
            for name in filenames:
                path = parent / name
                try:
                    st = path.lstat()
                except OSError:
                    unreadable = True
                    continue
                if stat.S_ISREG(st.st_mode):
                    size += st.st_size
                    mtime_ns = max(mtime_ns, st.st_mtime_ns)
        if mtime_ns == 0:
            try:
                mtime_ns = bundle_dir.lstat().st_mtime_ns
            except OSError:
                unreadable = True
        return size, mtime_ns, unreadable

    def _scan_corporate_action_raw_bundles(
        self,
        base: Path,
        *,
        prior_sizes: Mapping[Path, int] | None = None,
    ) -> tuple[list[tuple[int, int, str, Path, bool]], bool]:
        bundles: list[tuple[int, int, str, Path, bool]] = []
        any_unreadable = False
        try:
            with os.scandir(base) as it:
                date_entries = sorted(it, key=lambda entry: entry.name)
        except FileNotFoundError:
            return bundles, False
        except OSError:
            return bundles, True

        for date_entry in date_entries:
            if not date_entry.name.startswith("date="):
                continue
            try:
                is_date_dir = date_entry.is_dir(follow_symlinks=True)
            except OSError:
                any_unreadable = True
                continue
            if not is_date_dir:
                continue
            date_dir = Path(date_entry.path)
            try:
                with os.scandir(date_dir) as bundle_it:
                    bundle_entries = sorted(bundle_it, key=lambda entry: entry.name)
            except OSError:
                any_unreadable = True
                continue
            for bundle_entry in bundle_entries:
                if not bundle_entry.name.startswith("bundle-"):
                    continue
                try:
                    is_bundle_dir = bundle_entry.is_dir(follow_symlinks=True)
                except OSError:
                    any_unreadable = True
                    continue
                if not is_bundle_dir:
                    continue
                bundle_dir = Path(bundle_entry.path)
                size, mtime_ns, unreadable = self._measure_raw_bundle_dir(bundle_dir)
                if unreadable:
                    any_unreadable = True
                    if prior_sizes is not None:
                        size = max(size, prior_sizes.get(bundle_dir, 0))
                try:
                    has_boundary = (bundle_dir / "persisted_boundary.json").is_file()
                except OSError:
                    has_boundary = False
                    any_unreadable = True
                bundles.append((mtime_ns, size, date_entry.name, bundle_dir, has_boundary))
        return bundles, any_unreadable

    def _remove_corporate_action_raw_bundle(self, bundle_dir: Path, prior_size: int) -> tuple[bool, int]:
        """Remove a raw bundle directory and report (fully_removed, actual_remaining_bytes)."""
        shutil.rmtree(bundle_dir, ignore_errors=True)
        try:
            bundle_dir.lstat()
        except FileNotFoundError:
            return True, 0
        except OSError:
            return False, prior_size
        remaining_size, _mtime_ns, unreadable = self._measure_raw_bundle_dir(bundle_dir)
        if unreadable:
            remaining_size = max(remaining_size, prior_size)
        return False, remaining_size

    def _prune_corporate_action_raw_bundles(self, protected: set[Path]) -> None:
        """Bound and clean cached corporate-action raw bundle directories only.

        Keeps every bundle in the active pull plus the newest persisted boundary
        bundle so verified no-new-data boundary checks remain intact. Only bytes
        and bundle directories actually removed from disk are counted as reclaimed;
        failed, partial, or unreadable scans/deletions fail closed if caps remain
        exceeded or unverifiable.
        """
        base = self._raw_root() / "raw" / _slug(self.connector_id) / _slug(self.dataset)
        bundles, initial_unreadable = self._scan_corporate_action_raw_bundles(base)
        if initial_unreadable:
            raise SourceEvidenceError(
                "corporate-action raw bundle cache cap unverifiable: unreadable raw bundle cache directory"
            )
        if not bundles:
            return
        prior_sizes = {bundle_dir: size for _mtime_ns, size, _date_name, bundle_dir, _has_boundary in bundles}
        protected_resolved = {Path(p).resolve() for p in protected}
        persisted = [b for b in bundles if b[4]]
        if persisted:
            newest_persisted = max(persisted, key=lambda b: (b[2], b[0], b[3].name))
            protected_resolved.add(newest_persisted[3].resolve())
        total_bytes = sum(b[1] for b in bundles)
        total_bundles = len(bundles)
        touched_dates: set[Path] = set()
        cutoff_ns = (
            int((time.time() - CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS * 86400) * 1_000_000_000)
            if CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS > 0
            else None
        )
        unprotected: list[tuple[int, int, Path]] = []
        for mtime_ns, size, _date_name, bundle_dir, _has_boundary in bundles:
            if bundle_dir.resolve() in protected_resolved:
                continue
            if cutoff_ns is not None and mtime_ns < cutoff_ns:
                removed, remaining_size = self._remove_corporate_action_raw_bundle(bundle_dir, size)
                total_bytes = total_bytes - size + remaining_size
                if removed:
                    total_bundles -= 1
                touched_dates.add(bundle_dir.parent)
            else:
                unprotected.append((mtime_ns, size, bundle_dir))
        unprotected.sort(key=lambda b: (b[0], b[2].as_posix()))
        for _mtime_ns, size, bundle_dir in unprotected:
            if (total_bytes <= CORPORATE_ACTION_RAW_CACHE_MAX_BYTES
                    and total_bundles <= CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES):
                break
            removed, remaining_size = self._remove_corporate_action_raw_bundle(bundle_dir, size)
            total_bytes = total_bytes - size + remaining_size
            if removed:
                total_bundles -= 1
            touched_dates.add(bundle_dir.parent)
        for date_dir in touched_dates:
            try:
                if date_dir.is_dir() and not any(date_dir.iterdir()):
                    date_dir.rmdir()
            except OSError:
                pass
        retained, any_unreadable = self._scan_corporate_action_raw_bundles(base, prior_sizes=prior_sizes)
        retained_bytes = sum(b[1] for b in retained)
        retained_bundles = len(retained)
        if (retained_bytes > CORPORATE_ACTION_RAW_CACHE_MAX_BYTES
                or retained_bundles > CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES):
            raise SourceEvidenceError(
                f"corporate-action raw bundle cache cap exceeded: "
                f"bytes={retained_bytes}/{CORPORATE_ACTION_RAW_CACHE_MAX_BYTES} "
                f"bundles={retained_bundles}/{CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES}"
            )
        if any_unreadable:
            raise SourceEvidenceError(
                "corporate-action raw bundle cache cap unverifiable: unreadable retained bundle directory"
            )


@dataclass(frozen=True)
class _FeaturePlan:
    rows: tuple
    rejected: tuple
    fresh_entries: tuple
    known_markers: frozenset
    theme_rows: tuple = ()
    fresh_theme_entries: tuple = ()
    known_theme_markers: frozenset = frozenset()

    def is_acked(self, row: Mapping[str, Any]) -> bool:
        return (row["symbol"], row["event_time"], row["available_time"]) in self.known_markers

    def is_theme_acked(self, row: Mapping[str, Any]) -> bool:
        return (row["marker_symbol"], row["week"]) in self.known_theme_markers


def _slug(value: str) -> str:
    import re

    return re.sub(r"[^A-Za-z0-9_.=-]+", "-", str(value).strip().lower()).strip("-") or "unknown"


# ---------------------------------------------------------------------------
# Governed feature rows from collector bundles (task GOVERNED-FEATURE-DATASETS-20261110)
# ---------------------------------------------------------------------------

TW_MACRO_SERIES_DATASET = "tw_macro_series"
TW_COMMUNITY_DAILY_DATASET = "tw_community_daily"
COMMUNITY_ZSCORE_WINDOW_DAYS = 60  # design §8.5: attention vs 60-day mean
COMMUNITY_AUTHOR_DOMINANCE_SHARE = 0.5  # one author above this share of a day's posts => down-weighted
_ENGAGEMENT_KEYS = ("engagement", "likes", "like_count", "comments", "comment_count", "replies", "reply_count", "shares", "share_count", "push_count", "upvotes")
_THEME_ENGAGEMENT_KEYS = (*_ENGAGEMENT_KEYS, "view_count", "views", "play_count")
COMMUNITY_ZSCORE_MIN_HISTORY_DAYS = 5
COMMUNITY_THEME_KIND = "community_theme"
COMMUNITY_THEME_LEDGER_KIND = "theme_post"
COMMUNITY_THEME_MAX_POSTS = 8  # design §8.5: bounded weekly top posts per platform
COMMUNITY_THEME_MAX_POSTS_PER_AUTHOR = 2  # prevent one hashed author from dominating a weekly digest
COMMUNITY_THEME_TITLE_MAX_CHARS = 120
COMMUNITY_THEME_EXCERPT_MAX_CHARS = 280
COMMUNITY_THEME_MAX_BODY_CHARS = 4000
COMMUNITY_THEME_RETENTION_DAYS = 90  # design §6.4: raw post text kept for 90 days
COMMUNITY_THEME_MAX_LEDGER_POSTS = 2000  # per-connector cap on retained theme_post entries in community_ledger.jsonl
COMMUNITY_THEME_MAX_EMITTED_MARKERS = 520  # per-connector cap on weekly theme markers in community_emitted.jsonl
_TAIPEI_TZ = timezone(timedelta(hours=8))
# Event time of a market row without a stated publish time: the day's published close (UTC).
_MARKET_EVENT_CLOSE_UTC: dict[str, tuple[int, int]] = {"tw_institutional_flow": (8, 30)}
_BULLISH_LABELS = frozenset({"bullish", "bull", "positive", "long", "看多", "多"})
_BEARISH_LABELS = frozenset({"bearish", "bear", "negative", "short", "看空", "空"})


# SOURCE-INDEX-T86-AVAILABLE-TIME-VERSION-20261222: official production time (Taipei, on the trade date) of the two
# collector datasets whose rows are available from publication. Read 2026-12-22 on the TWSE data e-shop:
# * index closes: "約於每一交易日14:00、15:30及17:30各產生一次"
#   (https://eshop.twse.com.tw/zh/product/detail/cfec9a1470e448ec91bfde006db361e8). The product has an index block, but
#   the page does not say which of the three files carries it, and 14:00 is approximate ("約"): the conventional 14:30
#   label of the collected rows is used;
# * T86: "於每一交易日18：00(不含鉅額)及20:00(含鉅額)各產生一次"
#   (https://eshop.twse.com.tw/zh/product/detail/c4c87ac184e44896a05fcab5a9d544ec). The collected website report states
#   that it includes block trades (鉅額), so 20:00 applies and not the collector's conventional 16:30 label.
PUBLICATION_TIME_TAIPEI: dict[str, tuple[int, int]] = {TW_INDEX_DATASET: (14, 30), "tw_institutional_flow": (20, 0)}
# TPEX-INSTITUTIONAL-FLOW-HISTORY-20261222: no production time printed by TPEx is on record. Its OpenAPI file with the
# day's figures was modified at 20:00:17 Taipei (sessions 2026-11-13, 11-17 and 11-18), after 20:00, so the history rows
# take the 20:15 that ``chip_publication_schedule`` declares for the daily TPEx rows of this dataset.
TPEX_FLOW_SOURCE_ID = "collector-tw-tpex-institutional-flow"
PUBLICATION_TIME_TAIPEI_OF_SOURCE: dict[str, tuple[int, int]] = {TPEX_FLOW_SOURCE_ID: (20, 15)}
PUBLICATION_DATASET_OF_SOURCE: dict[str, str] = {
    "collector-tw-twse-index-breadth": TW_INDEX_DATASET,
    "collector-tw-twse-taiex-history": TW_INDEX_DATASET,
    "collector-tw-twse-t86": "tw_institutional_flow",
    TPEX_FLOW_SOURCE_ID: "tw_institutional_flow",
}


def publication_available_time(
    source_id: str, dataset: str, trade_date: str, event_time: datetime, capture: datetime,
) -> datetime | None:
    """Availability of one index, TWSE T86 or TPEx flow row: its publication, never after the fetch that proves it.

    The later of the row's event time and the publication time of its source or dataset, bounded by the capture time. None when the
    row is not covered by the rule or its event time is not a usable publication time (another Taipei date, before
    the 13:30 close, after the capture): no time is invented.
    """
    if PUBLICATION_DATASET_OF_SOURCE.get(source_id) != dataset:
        return None
    try:
        day = date.fromisoformat(str(trade_date))
    except ValueError:
        return None
    if not valid_price_publication_time(event_time, day.isoformat(), capture):
        return None
    hour_minute = PUBLICATION_TIME_TAIPEI_OF_SOURCE.get(source_id, PUBLICATION_TIME_TAIPEI[dataset])
    official = datetime(day.year, day.month, day.day, *hour_minute, tzinfo=_TAIPEI_TZ)
    return min(max(event_time, official), capture).astimezone(timezone.utc)


def _feature_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            raise SourceEvidenceError("feature row time is empty")
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text[-1] in "zZ" else text)
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _feature_iso(dt: datetime) -> str:
    # Distinct same-second ingestion steps must remain distinct PIT revisions.
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _month_end(year: int, month: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return nxt - timedelta(days=1)


def normalize_macro_period(raw: Any, period_kind: str) -> date:
    """Normalize a provider period (``YYYY-MM-DD``, ``YYYY-MM``, ``YYYYMM``, ``YYYY-Qn``) to its event date.

    ``day`` keeps the date; ``month`` and ``quarter`` use the period end so the declared
    availability lag counts from when the period closed (never from its first day).
    """
    import re

    text = str(raw or "").strip()
    if not text:
        raise SourceEvidenceError("macro period is empty")
    quarter = re.fullmatch(r"(\d{4})-?Q([1-4])", text, re.IGNORECASE)
    if quarter:
        year, q = int(quarter.group(1)), int(quarter.group(2))
        return _month_end(year, q * 3)
    if re.fullmatch(r"\d{6}", text):
        text = f"{text[:4]}-{text[4:]}"
    month_only = re.fullmatch(r"(\d{4})-(\d{2})", text)
    if month_only:
        return _month_end(int(month_only.group(1)), int(month_only.group(2)))
    day = _feature_time(text).astimezone(_TAIPEI_TZ).date() if "T" in text else date.fromisoformat(text[:10])
    if period_kind == "month":
        return _month_end(day.year, day.month)
    if period_kind == "quarter":
        return _month_end(day.year, (day.month - 1) // 3 * 3 + 3)
    return day


def _macro_source_value(meta: Mapping[str, Any], source: str) -> Any:
    if source == "value":
        return meta.get("value")
    if source.startswith("metrics."):
        metrics = meta.get("metrics") if isinstance(meta.get("metrics"), Mapping) else {}
        return metrics.get(source.split(".", 1)[1])
    return None


def macro_feature_rows(
    records: Sequence[SourceRecord],
    *,
    extra_series_map: Mapping[str, Sequence[Any]] | None = None,
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, str], ...]]:
    """Normalize macro bundle records (CBC / NDC / DGBAS) into governed series rows.

    Provider series ids (``CBC:BP01D01:01``, ``NDC:6099:MONITORING_SCORE``, ...) are mapped
    through ``PROVIDER_SERIES_MAP`` (plus ``extra_series_map``); one record can expand into
    several catalogue fields (NDC score + leading + coincident). Catalogue-native ids
    (``<agency>_<field>``) are also accepted. Unmapped series, non-numeric values, or
    availability earlier than the period are rejected, never imputed.
    """
    from ..feature_catalogue import MACRO_SERIES_MAP, PROVIDER_SERIES_MAP, ProviderSeriesMapping, lag_days_for

    provider_map: dict[str, tuple[Any, ...]] = {k: tuple(v) for k, v in PROVIDER_SERIES_MAP.items()}
    for key, mappings in (extra_series_map or {}).items():
        provider_map[str(key)] = tuple(
            m if isinstance(m, ProviderSeriesMapping) else ProviderSeriesMapping(*m) for m in mappings
        )
    rows: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    for record in records:
        meta = record.metadata
        series_id = str(meta.get("series_id") or "").strip()
        mappings = provider_map.get(series_id)
        if mappings is None and series_id in MACRO_SERIES_MAP:
            dataset, field_name = MACRO_SERIES_MAP[series_id]
            mappings = (ProviderSeriesMapping(dataset, field_name, "value", "day"),)
        if mappings is None:
            rejected.append({"source_id": record.source_id, "reason": f"series_id {series_id!r} is not catalogued"})
            continue
        metrics = meta.get("metrics") if isinstance(meta.get("metrics"), Mapping) else {}
        try:
            available = _feature_time(meta.get("available_time"))
            ingest = _feature_time(meta.get("ingest_time"))
        except (ValueError, SourceEvidenceError) as exc:
            rejected.append({"source_id": record.source_id, "reason": f"invalid time: {exc}"})
            continue
        for mapping in mappings:
            value = _macro_source_value(meta, mapping.source)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
                rejected.append({"source_id": record.source_id, "reason": f"{mapping.field}: value is not numeric"})
                continue
            try:
                period_raw = meta.get("period_end") or metrics.get("period") or meta.get("event_time")
                period_day = normalize_macro_period(period_raw, mapping.period_kind)
            except (ValueError, SourceEvidenceError) as exc:
                rejected.append({"source_id": record.source_id, "reason": f"invalid time: {exc}"})
                continue
            if available.date() < period_day:
                rejected.append({"source_id": record.source_id, "reason": "available_time precedes period"})
                continue
            rows.append(
                {
                    "dataset": TW_MACRO_SERIES_DATASET,
                    "catalogue_dataset": mapping.dataset,
                    "field": mapping.field,
                    "series_id": f"{mapping.dataset.removeprefix('tw_macro_')}_{mapping.field}",
                    "provider_series_id": series_id,
                    "symbol": f"{mapping.dataset.removeprefix('tw_macro_')}_{mapping.field}",
                    "event_time": period_day.isoformat(),
                    "date": period_day.isoformat(),
                    "available_time": _feature_iso(available),
                    "ingest_time": _feature_iso(ingest),
                    "availability_lag_days": lag_days_for(mapping.dataset, mapping.field),
                    "value": float(value),
                    "unit": str(meta.get("unit") or ""),
                    "source_id": record.source_id,
                    "connector_id": record.connector_id,
                    "content_hash": meta.get("content_hash"),
                    "raw_uri": meta.get("raw_uri"),
                }
            )
    return tuple(rows), tuple(rejected)


# -- community daily features -------------------------------------------------

SOCIAL_SYMBOL_AUTHORITY_DATASET = "tw_price_daily"


_DAILY_BARS_READERS: dict[str, Any] = {}


def _daily_bars_symbols(root: Path) -> list[str]:
    """Every symbol with a stored daily bar, through ``DailyBarsReader.list_symbols`` (one reader per root:
    its per-day symbol sets are cached against the day manifests, so a repeat call opens no file)."""
    from ..daily_bars_reader import DailyBarsReader
    from ..daily_bars_store import DailyBarsError

    reader = _DAILY_BARS_READERS.get(str(root))
    if reader is None:
        if len(_DAILY_BARS_READERS) >= 8:
            _DAILY_BARS_READERS.clear()
        reader = _DAILY_BARS_READERS[str(root)] = DailyBarsReader(root)
    try:
        return sorted(reader.list_symbols())
    except DailyBarsError:
        return []  # an unreadable store gives no authority; an unknown symbol is then refused, never guessed


def stored_instrument_authority(*roots: str | Path) -> dict[str, tuple[str, ...]]:
    """Governed instrument identities: venue-qualified symbols that have stored daily bars.

    Returns ``{ticker: (canonical, ...)}`` (e.g. ``{"2330": ("2330.TWSE",)}``) read from the
    normalized ``tw_price_daily`` rows under each root, or, with ``PANTHEON_DAILY_PRICE_READER=daily_bars``,
    from the symbols of the daily bars store (``DailyBarsReader.list_symbols``).
    """
    from ..market_data_storage import daily_price_reader_mode

    found: dict[str, set[str]] = {}
    from_bars = daily_price_reader_mode() == "daily_bars"
    for root in roots:
        if from_bars:
            if (Path(root) / "daily_bars").is_dir():
                for canonical in _daily_bars_symbols(Path(root)):
                    canonical = canonical.upper()
                    if "." in canonical:
                        found.setdefault(canonical.rsplit(".", 1)[0], set()).add(canonical)
            continue
        base = Path(root) / "normalized" / _slug(SOCIAL_SYMBOL_AUTHORITY_DATASET)
        if not base.is_dir():
            continue
        for path in sorted(base.glob("date=*/*.jsonl*")):
            opener = gzip.open if path.suffix == ".gz" else Path.open
            try:
                with opener(path, "rt", encoding="utf-8") as handle:  # type: ignore[operator]
                    for line in handle:
                        if not line.strip():
                            continue
                        meta = (json.loads(line) or {}).get("metadata") or {}
                        nrow = meta.get("normalized_row") or {}
                        canonical = str(meta.get("symbol_canonical") or nrow.get("symbol_canonical") or "").upper()
                        if "." in canonical:
                            found.setdefault(canonical.rsplit(".", 1)[0], set()).add(canonical)
            except (OSError, ValueError):
                continue
    return {ticker: tuple(sorted(c)) for ticker, c in found.items()}


def resolve_social_symbol(raw: Any, authority: Mapping[str, Sequence[str]]) -> str:
    """Resolve a collector symbol to its venue-qualified canonical symbol.

    Explicit suffixes (``2330.TW`` / ``.TWO``) are canonicalized. A bare ticker must match
    exactly one governed instrument; unknown or ambiguous tickers raise (never guessed).
    """
    from .taiwan_official import canonical_taiwan_equity_symbol

    text = str(raw or "").strip().upper()
    if not text:
        raise SourceEvidenceError("social symbol is empty")
    if "." in text:
        return canonical_taiwan_equity_symbol(text)
    candidates = tuple(authority.get(text) or ())
    if not candidates:
        raise SourceEvidenceError(f"symbol {text!r} has no governed instrument (no stored daily bars)")
    if len(candidates) > 1:
        raise SourceEvidenceError(f"symbol {text!r} is ambiguous across venues: {', '.join(candidates)}")
    return candidates[0]


def _social_record_symbols(record: SourceRecord) -> Sequence[Any]:
    meta = record.metadata
    symbols = meta.get("symbols") or ([meta["symbol"]] if meta.get("symbol") else [])
    return [symbols] if isinstance(symbols, str) else symbols


def community_ledger_entries(
    records: Sequence[SourceRecord],
    *,
    authority: Mapping[str, Sequence[str]],
    seen_at: str,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Per-(post, canonical symbol) ledger entries from social records; unresolvable symbols are rejected."""
    entries: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    for record in records:
        meta = record.metadata
        symbols = _social_record_symbols(record)
        try:
            event = _feature_time(meta.get("event_time"))
            available = _feature_time(meta.get("available_time"))
        except (ValueError, SourceEvidenceError) as exc:
            rejected.append({"source_id": record.source_id, "reason": f"invalid time: {exc}"})
            continue
        post_key = str(meta.get("post_id") or record.source_id)
        metrics = meta.get("metrics") if isinstance(meta.get("metrics"), Mapping) else {}
        raw_stance = metrics.get("sentiment_tag") or metrics.get("sentiment") or metrics.get("stance") or meta.get("sentiment") or ""
        if isinstance(raw_stance, Mapping):
            raw_stance = raw_stance.get("label") or ""
        stance = str(raw_stance).strip().lower()
        stance = "bull" if stance in _BULLISH_LABELS else "bear" if stance in _BEARISH_LABELS else ""
        raw_author = str(
            meta.get("author_id_hash") or meta.get("author_hash") or meta.get("author_id") or meta.get("author") or ""
        ).strip()
        author = (
            raw_author.lower()
            if len(raw_author) == 64 and all(c in "0123456789abcdefABCDEF" for c in raw_author)
            else (hashlib.sha256(raw_author.encode("utf-8")).hexdigest() if raw_author else "")
        )
        engagement = 0.0
        for k in _ENGAGEMENT_KEYS:
            try:
                v = float(metrics.get(k) if k in metrics else meta.get(k) or 0)
            except (TypeError, ValueError):
                v = 0.0
            if v > 0 and v == v and v != float("inf"):
                engagement += v
        canonical_symbols: set[str] = set()
        for raw in symbols:
            if not str(raw).strip():
                continue
            try:
                canonical_symbols.add(resolve_social_symbol(raw, authority))
            except SourceEvidenceError as exc:
                rejected.append({"source_id": record.source_id, "reason": str(exc)})
        for symbol in sorted(canonical_symbols):
            entries.append(
                {
                    "key": f"{post_key}|{symbol}",
                    "symbol": symbol,
                    "day": event.astimezone(_TAIPEI_TZ).date().isoformat(),
                    "stance": stance,
                    "author": author,
                    "engagement": engagement,
                    "available": _feature_iso(available),
                    "first_seen": seen_at,
                    "source_id": record.source_id,
                    "content_hash": meta.get("content_hash"),
                    "raw_uri": meta.get("raw_uri"),
                }
            )
    return entries, rejected


def load_community_ledger(path: Path, *, persisted_only: bool = False) -> dict[str, dict[str, Any]]:
    ledger: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return ledger
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            entry = json.loads(line)
            if entry.get("kind") == COMMUNITY_THEME_LEDGER_KIND:
                continue
            if persisted_only and entry.get("persisted") is not True:
                continue
            ledger.setdefault(str(entry["key"]), entry)  # first sight wins: replays never rewrite history
    return ledger


def _known_at(entry: Mapping[str, Any]) -> datetime:
    return max(_feature_time(entry["available"]), _feature_time(entry["first_seen"]))


def _community_post_weights(entries: Sequence[Mapping[str, Any]]) -> list[float]:
    """Per-post weights: 1.0, or 1/author_posts when one hashed author dominates the day (§8.5)."""
    n = len(entries)
    counts: dict[str, int] = {}
    for e in entries:
        if e.get("author"):
            counts[e["author"]] = counts.get(e["author"], 0) + 1
    if n and counts and max(counts.values()) / n > COMMUNITY_AUTHOR_DOMINANCE_SHARE and max(counts.values()) > 1:
        return [1.0 / counts[e["author"]] if e.get("author") else 1.0 for e in entries]
    return [1.0] * n


def community_daily_rows_from_ledger(
    ledger: Mapping[str, Mapping[str, Any]],
    touched: Iterable[tuple[str, str]] | None = None,
    *,
    now: datetime | None = None,
    emitted: Iterable[tuple[str, str, str]] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Rebuild point-in-time daily rows for ``touched`` (symbol, Taipei day) pairs from the ledger.

    Posts are de-duplicated by ledger key. A post is *known* at ``max(available, first_seen)``
    (a late-arriving or backfilled post is not retroactively visible). A day has one row per
    distinct knowledge step at or after the day close; later steps are new revisions and never
    rewrite earlier ones. Each revision only uses posts known by its own ``available_time``,
    including for the rolling history of earlier days. Revisions later than ``now`` (a day not
    yet closed) are not emitted. ``touched`` pairs always re-emit their revisions
    (deterministic, so replays are idempotent); other ledger pairs emit only revisions not in
    ``emitted`` (days that closed since they were last seen).
    """
    from statistics import mean, pstdev

    by_symbol: dict[str, list[Mapping[str, Any]]] = {}
    for entry in ledger.values():
        by_symbol.setdefault(str(entry["symbol"]), []).append(entry)
    rows: list[dict[str, Any]] = []
    touched_set = set(touched or ())
    done = {tuple(x) for x in emitted or ()}
    all_pairs = {(str(e["symbol"]), str(e["day"])) for e in ledger.values()}
    pairs = all_pairs if touched is None else (all_pairs | touched_set if emitted is not None else touched_set)
    for symbol, day in sorted(pairs):
        day_date = date.fromisoformat(day)
        close = datetime.combine(day_date + timedelta(days=1), datetime.min.time(), tzinfo=_TAIPEI_TZ)
        day_entries = [e for e in by_symbol.get(symbol, []) if e["day"] == day]
        steps = sorted({max(_known_at(e), close) for e in day_entries})
        for step in steps:
            if now is not None and step > now:
                continue
            if touched is not None and (symbol, day) not in touched_set and (symbol, day, _feature_iso(step)) in done:
                continue
            visible = [e for e in day_entries if _known_at(e) <= step]
            bull = sum(e["stance"] == "bull" for e in visible)
            bear = sum(e["stance"] == "bear" for e in visible)
            weights = _community_post_weights(visible)
            history_entries: dict[str, list[Mapping[str, Any]]] = {}
            for e in by_symbol.get(symbol, []):
                if e["day"] != day and _known_at(e) <= step:
                    history_entries.setdefault(e["day"], []).append(e)
            history_counts = {
                d: sum(_community_post_weights(es)) for d, es in history_entries.items()
            }
            history = [
                history_counts[(day_date - timedelta(days=offset)).isoformat()]
                for offset in range(1, COMMUNITY_ZSCORE_WINDOW_DAYS + 1)
                if (day_date - timedelta(days=offset)).isoformat() in history_counts
            ]
            row: dict[str, Any] = {
                "dataset": TW_COMMUNITY_DAILY_DATASET,
                "symbol": symbol,
                "symbol_canonical": symbol,
                "event_time": day,
                "date": day,
                "available_time": _feature_iso(step),
                "ingest_time": max(str(e["first_seen"]) for e in visible),
                "availability_lag_days": 0,
                "post_volume": float(len(visible)),
                "source_records": [{k: e.get(k) for k in ("source_id", "content_hash", "raw_uri")}
                                   for e in visible],
            }
            authors = {e.get("author") for e in visible if e.get("author")}
            if authors:
                row["unique_authors"] = float(len(authors))
            scored = [
                (w * (1.0 + float(e.get("engagement") or 0.0)), 1.0 if e["stance"] == "bull" else -1.0)
                for e, w in zip(visible, weights)
                if e["stance"]
            ]
            total_weight = sum(w for w, _ in scored)
            if total_weight > 0:
                row["engagement_weighted_sentiment"] = sum(w * x for w, x in scored) / total_weight
            effective_volume = sum(weights)
            if len(history) >= COMMUNITY_ZSCORE_MIN_HISTORY_DAYS:
                sd = pstdev(history)
                if sd > 0:
                    row["attention_zscore"] = (effective_volume - mean(history)) / sd
            if bull + bear > 0:
                row["bull_bear_ratio"] = (bull + 1) / (bear + 1)
            rows.append(row)
    return tuple(rows)


def community_daily_feature_rows(
    records: Sequence[SourceRecord],
    *,
    authority: Mapping[str, Sequence[str]],
    ledger: Mapping[str, Mapping[str, Any]] | None = None,
    seen_at: str | None = None,
    rejected: list[dict[str, str]] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Aggregate community posts into daily per-symbol features (design §8.5).

    Days are Asia/Taipei days; symbols are venue-qualified through ``authority``. ``ledger``
    holds previously seen posts (keyed, so replays do not double count); the rows returned
    cover every (symbol, day) touched by ``records``. ``post_volume`` is the day's post
    count, ``attention_zscore`` compares it with the preceding up to 60 observed days (needs
    5, else omitted), ``bull_bear_ratio`` is ``(bull + 1) / (bear + 1)``. A day's row is
    available only after that day closes and its latest contributing post was fetched.
    """
    merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in (ledger or {}).items()}
    entries, rej = community_ledger_entries(
        records, authority=authority, seen_at=seen_at or _feature_iso(datetime.now(timezone.utc))
    )
    if rejected is not None:
        rejected.extend(rej)
    touched: set[tuple[str, str]] = set()
    for entry in entries:
        merged.setdefault(entry["key"], entry)
        touched.add((entry["symbol"], entry["day"]))
    return community_daily_rows_from_ledger(merged, touched, now=_feature_time(seen_at) if seen_at else None)


def feature_rows_to_records(
    rows: Sequence[Mapping[str, Any]],
    *,
    connector_id: str,
    trace_id: str = "",
    license_scope: str = "collector_public_web",
) -> tuple[SourceRecord, ...]:
    """Wrap governed macro/community feature rows so the storage writer can persist them."""
    out: list[SourceRecord] = []
    for row in rows:
        dataset = str(row["dataset"])
        entity = str(row.get("series_id") or row.get("symbol") or "")
        content_hash = hashlib.sha256(json.dumps(dict(row), sort_keys=True, default=str).encode()).hexdigest()
        row_hash = content_hash[:24]
        out.append(
            SourceRecord(
                source_id=f"{connector_id}:{dataset}:{entity}:{row.get('field') or 'daily'}:{row['event_time']}:{row_hash}",
                connector_id=connector_id,
                source_type="market",
                title=f"{dataset} {entity} {row['event_time']}",
                content_ref=f"collector-feature://{dataset}/{entity}/{row['event_time']}/{row_hash}",
                metadata={
                    "dataset": dataset,
                    "symbol": entity,
                    "symbol_canonical": row.get("symbol_canonical") or entity,
                    "series_id": row.get("series_id"),
                    "date": row["event_time"],
                    "event_time": row["event_time"],
                    "available_time": row["available_time"],
                    "ingest_time": row["ingest_time"],
                    "availability_lag_days": row["availability_lag_days"],
                    "normalized_row": dict(row),
                    "body": json.dumps(dict(row), ensure_ascii=False, sort_keys=True),
                    "content_hash": f"sha256:{content_hash}",
                    "access_scope": ["research"],
                    "allowed_use": ["research", "search_index", "experiment"],
                    "entitlement_tags": ["collector-research"],
                    "direct_execution_allowed": False,
                    "redistribution_allowed": False,
                    "license_scope": license_scope,
                    "schema_hash": f"{dataset}.v1",
                },
                trace_id=trace_id,
            )
        )
    return tuple(out)


# -- weekly community theme digests (SD §8.2 / §8.5, DISCOVERY-W2-COMMUNITY-THEME-HANDOFF-20261204) --


def _collapse_excerpt(text: Any, max_chars: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat[:max_chars].strip()


def _theme_marker_symbol(tenant_id: str, platform: str) -> str:
    tenant = str(tenant_id or "").strip()
    plat = str(platform or "").strip().lower()
    return f"__theme__:{tenant}:{plat}" if tenant else f"__theme__:{plat}"


def _theme_week_bounds(week_id: str) -> tuple[date, date, datetime]:
    year_str, _, week_str = str(week_id).partition("-W")
    week_start = date.fromisocalendar(int(year_str), int(week_str), 1)
    week_end = week_start + timedelta(days=6)
    week_close = datetime.combine(week_end + timedelta(days=1), datetime.min.time(), tzinfo=_TAIPEI_TZ).astimezone(timezone.utc)
    return week_start, week_end, week_close


def _is_within_theme_retention(entry: Mapping[str, Any], now: datetime) -> bool:
    cutoff = (now.astimezone(_TAIPEI_TZ) - timedelta(days=COMMUNITY_THEME_RETENTION_DAYS)).date()
    try:
        entry_day = date.fromisoformat(str(entry["day"]))
    except (KeyError, ValueError, TypeError):
        return False
    return entry_day >= cutoff


def load_community_theme_ledger(
    path: Path,
    *,
    persisted_only: bool = False,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Load bounded, retention-checked ``theme_post`` entries from ``community_ledger.jsonl``."""
    ledger: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return ledger
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry.get("kind") != COMMUNITY_THEME_LEDGER_KIND:
            continue
        if persisted_only and entry.get("persisted") is not True:
            continue
        if now is not None and not _is_within_theme_retention(entry, now):
            continue
        ledger.setdefault(str(entry["key"]), entry)  # first sight wins
    return ledger


def _compact_community_theme_ledger(path: Path, *, now: datetime) -> None:
    """Enforce §6.4 90-day text retention and per-connector cap on ``theme_post`` lines only."""
    try:
        raw_lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return
    daily_lines: list[str] = []
    theme_by_key: dict[str, dict[str, Any]] = {}
    theme_line_count = 0
    expired_or_dup = False
    for line in raw_lines:
        try:
            doc = json.loads(line)
        except ValueError:
            daily_lines.append(line)
            continue
        if doc.get("kind") != COMMUNITY_THEME_LEDGER_KIND:
            daily_lines.append(line)
            continue
        theme_line_count += 1
        if not _is_within_theme_retention(doc, now):
            expired_or_dup = True
            continue
        key = str(doc.get("key") or "")
        existing = theme_by_key.get(key)
        if existing is None:
            theme_by_key[key] = doc
        else:
            expired_or_dup = True
            if doc.get("persisted") is True and existing.get("persisted") is not True:
                theme_by_key[key] = {**existing, "persisted": True}
    if not expired_or_dup and theme_line_count <= COMMUNITY_THEME_MAX_LEDGER_POSTS:
        return
    retained_theme = list(theme_by_key.values())
    if len(retained_theme) > COMMUNITY_THEME_MAX_LEDGER_POSTS:
        retained_theme.sort(
            key=lambda e: (str(e.get("day") or ""), str(e.get("event_time") or ""), str(e.get("key") or "")),
            reverse=True,
        )
        retained_theme = retained_theme[:COMMUNITY_THEME_MAX_LEDGER_POSTS]
        retained_theme.sort(
            key=lambda e: (str(e.get("day") or ""), str(e.get("event_time") or ""), str(e.get("key") or ""))
        )
    out_lines = [*daily_lines, *(json.dumps(e, sort_keys=True, ensure_ascii=False) for e in retained_theme)]
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
    os.replace(tmp, path)


def _compact_community_theme_emitted(path: Path) -> None:
    """Bound ``community_theme`` marker lines in ``community_emitted.jsonl`` while preserving daily markers."""
    try:
        raw_lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return
    daily_lines: list[str] = []
    theme_markers: list[dict[str, Any]] = []
    for line in raw_lines:
        try:
            doc = json.loads(line)
        except ValueError:
            daily_lines.append(line)
            continue
        if doc.get("kind") != COMMUNITY_THEME_KIND:
            daily_lines.append(line)
        else:
            theme_markers.append(doc)
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    has_dup = False
    for doc in theme_markers:
        key = (str(doc.get("symbol") or ""), str(doc.get("day") or ""))
        prev = dedup.get(key)
        if prev is None:
            dedup[key] = doc
        else:
            has_dup = True
            if doc.get("persisted") is True and prev.get("persisted") is not True:
                dedup[key] = doc
    if not has_dup and len(theme_markers) <= COMMUNITY_THEME_MAX_EMITTED_MARKERS:
        return
    retained = sorted(dedup.values(), key=lambda d: (str(d.get("day") or ""), str(d.get("step") or ""), str(d.get("symbol") or "")))
    retained = retained[-COMMUNITY_THEME_MAX_EMITTED_MARKERS:]
    out_lines = [*daily_lines, *(json.dumps(m, sort_keys=True) for m in retained)]
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
    os.replace(tmp, path)


def community_theme_ledger_entries(
    records: Sequence[SourceRecord],
    *,
    seen_at: str,
    now: datetime | None = None,
    default_platform: str | None = None,
    default_license_scope: str = "collector_public_web",
) -> list[dict[str, Any]]:
    """Build bounded, §6.4-compliant ``theme_post`` ledger entries from verified social records.

    Only complete, finance-relevant, redaction-clean social posts with hashed authors enter the
    weekly theme pool. Partial/paused bundles, raw PII/credentials, already-derived theme digests,
    and posts past the 90-day text retention boundary are excluded.
    """
    from ..l2_relevance import assess_relevance
    from ..semantic_extraction import explain_redaction_matches

    entries: list[dict[str, Any]] = []
    now_dt = now or _feature_time(seen_at)
    for record in records:
        if record.source_type.value != "social":
            continue
        meta = record.metadata
        record_kind = str(meta.get("record_kind") or meta.get("kind") or meta.get("origin") or "").strip().lower()
        if record_kind in {"theme_digest", COMMUNITY_THEME_KIND}:
            continue
        collector_meta = meta.get("collector") if isinstance(meta.get("collector"), Mapping) else {}
        bundle_status = str(collector_meta.get("bundle_status") or "").strip().lower()
        if bundle_status and bundle_status != "complete":
            continue
        try:
            event = _feature_time(meta.get("event_time"))
            available = _feature_time(meta.get("available_time"))
        except (ValueError, SourceEvidenceError):
            continue
        if available < event:
            continue
        raw_author = str(
            meta.get("author_id_hash") or meta.get("author_hash") or meta.get("author_id") or meta.get("author") or ""
        ).strip()
        if not raw_author:
            continue
        author = (
            raw_author.lower()
            if len(raw_author) == 64 and all(c in "0123456789abcdefABCDEF" for c in raw_author)
            else hashlib.sha256(raw_author.encode("utf-8")).hexdigest()
        )
        raw_body = str(meta.get("body") or meta.get("text") or "").strip()
        raw_title = str(record.title or "").strip()
        if not raw_body and not raw_title:
            continue
        relevance = assess_relevance("social", raw_title, {"body": raw_body}, listed_codes=None)
        if not relevance.relevant:
            continue
        title = _collapse_excerpt(raw_title or raw_body, COMMUNITY_THEME_TITLE_MAX_CHARS)
        excerpt = _collapse_excerpt(raw_body or raw_title, COMMUNITY_THEME_EXCERPT_MAX_CHARS)
        if not excerpt:
            continue
        combined_for_redaction = f"{title}\n{excerpt}"
        if explain_redaction_matches(combined_for_redaction, public_external_text=True):
            continue
        day_date = event.astimezone(_TAIPEI_TZ).date()
        iso_year, iso_week, _ = day_date.isocalendar()
        week_id = f"{iso_year:04d}-W{iso_week:02d}"
        platform = str(meta.get("platform") or default_platform or record.connector_id).strip().lower()
        if not platform:
            continue
        tenant_id = str(meta.get("tenant_id") or "").strip()
        post_key = str(meta.get("post_id") or record.source_id).strip()
        metrics = meta.get("metrics") if isinstance(meta.get("metrics"), Mapping) else {}
        raw_stance = metrics.get("sentiment_tag") or metrics.get("sentiment") or metrics.get("stance") or meta.get("sentiment") or ""
        if isinstance(raw_stance, Mapping):
            raw_stance = raw_stance.get("label") or ""
        stance = str(raw_stance).strip().lower()
        stance = "bull" if stance in _BULLISH_LABELS else "bear" if stance in _BEARISH_LABELS else ""
        engagement = 0.0
        for k in _THEME_ENGAGEMENT_KEYS:
            try:
                v = float(metrics.get(k) if k in metrics else meta.get(k) or 0)
            except (TypeError, ValueError):
                v = 0.0
            if v > 0 and v == v and v != float("inf"):
                engagement += v
        raw_symbols = [
            str(sym).strip().upper()
            for sym in _social_record_symbols(record)
            if str(sym or "").strip()
        ]
        symbols = sorted(set(raw_symbols))[:10]
        terms_ref = str(meta.get("platform_policy_ref") or meta.get("terms_ref") or f"collector-terms://{platform}").strip()
        entry: dict[str, Any] = {
            "kind": COMMUNITY_THEME_LEDGER_KIND,
            "key": f"{COMMUNITY_THEME_LEDGER_KIND}|{tenant_id}|{platform}|{post_key}",
            "tenant_id": tenant_id,
            "platform": platform,
            "post_id": post_key,
            "source_id": record.source_id,
            "day": day_date.isoformat(),
            "week": week_id,
            "event_time": _iso(event),
            "available": _feature_iso(available),
            "first_seen": seen_at,
            "author": author,
            "engagement": engagement,
            "stance": stance,
            "symbols": symbols,
            "matched_terms": list(relevance.matched[:5]),
            "title": title,
            "excerpt": excerpt,
            "content_hash": str(meta.get("content_hash") or ""),
            "raw_uri": str(meta.get("raw_uri") or ""),
            "url": str(record.content_ref or ""),
            "terms_ref": terms_ref,
            "robots_decision": str(meta.get("robots_decision") or ""),
            "license_scope": str(meta.get("license_scope") or default_license_scope),
            "attribution_text": str(meta.get("attribution_text") or ""),
        }
        if not _is_within_theme_retention(entry, now_dt):
            continue
        entries.append(entry)
    return entries


def community_theme_rows_from_ledger(
    ledger: Mapping[str, Mapping[str, Any]],
    *,
    now: datetime | None = None,
    emitted: Collection[tuple[str, ...]] | None = None,
    blocked_weeks: Collection[str] = (),
) -> tuple[dict[str, Any], ...]:
    """Derive closed-week bounded extractive theme digest rows per ``(tenant_id, platform, week)``.

    Enforces closed-week availability (Asia/Taipei Monday..Sunday; ``available_time >= week_close``
    and ``available_time >= max(_known_at(post))``), strictly once-per-closed-week emission per
    ``(marker_symbol, week)`` (late arrivals for an already-emitted closed ISO week do not
    re-emit a second digest or marker), author-dominance down-weighting and per-author cap,
    bounded post/body size, platform/tenant isolation, and §6.4 90-day text retention.
    """
    grouped: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for entry in ledger.values():
        if entry.get("kind") != COMMUNITY_THEME_LEDGER_KIND:
            continue
        tenant_id = str(entry.get("tenant_id") or "").strip()
        platform = str(entry.get("platform") or "").strip().lower()
        week_id = str(entry.get("week") or "").strip()
        if not (platform and week_id):
            continue
        grouped.setdefault((tenant_id, platform, week_id), []).append(entry)

    done: set[tuple[str, str]] = set()
    for item in (emitted or ()):
        tup = tuple(item)
        if len(tup) >= 2:
            done.add((str(tup[0]), str(tup[1])))
    blocked = set(blocked_weeks)
    rows: list[dict[str, Any]] = []
    for tenant_id, platform, week_id in sorted(grouped):
        if week_id in blocked:
            continue
        marker_symbol = _theme_marker_symbol(tenant_id, platform)
        if (marker_symbol, week_id) in done:
            continue
        try:
            week_start, week_end, week_close = _theme_week_bounds(week_id)
        except ValueError:
            continue
        if now is not None and week_close > now:
            continue
        visible = [
            e for e in grouped[(tenant_id, platform, week_id)]
            if (now is None or _known_at(e) <= now) and (now is None or _is_within_theme_retention(e, now))
        ]
        if not visible:
            continue
        step = max(max(_known_at(e) for e in visible), week_close)
        if now is not None and step > now:
            continue
        available_iso = _feature_iso(step)

        weights = _community_post_weights(visible)
        dominance_downweighted = any(w < 1.0 for w in weights)
        scored = [
            (
                w * (1.0 + max(float(e.get("engagement") or 0.0), 0.0)),
                max(float(e.get("engagement") or 0.0), 0.0),
                str(e.get("event_time") or ""),
                str(e.get("post_id") or ""),
                w,
                e,
            )
            for e, w in zip(visible, weights)
        ]
        scored.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
        selected: list[tuple[Mapping[str, Any], float]] = []
        per_author: dict[str, int] = {}
        for _, _, _, _, weight, entry in scored:
            author = str(entry.get("author") or "")
            if author and per_author.get(author, 0) >= COMMUNITY_THEME_MAX_POSTS_PER_AUTHOR:
                continue
            selected.append((entry, weight))
            if author:
                per_author[author] = per_author.get(author, 0) + 1
            if len(selected) >= COMMUNITY_THEME_MAX_POSTS:
                break
        if not selected:
            continue

        symbol_counts: dict[str, int] = {}
        bull_count = 0
        bear_count = 0
        for e in visible:
            for sym in e.get("symbols") or ():
                symbol_counts[str(sym)] = symbol_counts.get(str(sym), 0) + 1
            if e.get("stance") == "bull":
                bull_count += 1
            elif e.get("stance") == "bear":
                bear_count += 1
        top_symbols = sorted(symbol_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
        unique_authors = sorted({str(e["author"]) for e in visible if e.get("author")})
        aggregate_author_hash = "aggregate:" + hashlib.sha256("\n".join(unique_authors).encode("utf-8")).hexdigest()

        header_lines = [
            (
                f"Weekly community theme digest | platform={platform} | week={week_id} "
                f"({week_start.isoformat()}..{week_end.isoformat()} Asia/Taipei) | "
                f"selected={len(selected)}/{len(visible)} | unique_authors={len(unique_authors)} | "
                f"author_dominance_downweighted={'true' if dominance_downweighted else 'false'}"
            ),
            (
                "Summary signals: "
                + (
                    "symbols=" + ", ".join(f"{sym}({cnt})" for sym, cnt in top_symbols)
                    if top_symbols
                    else "symbols=none"
                )
                + f" | stance: bull={bull_count}, bear={bear_count}"
            ),
        ]
        body_lines = list(header_lines)
        included: list[tuple[Mapping[str, Any], float]] = []
        current_len = sum(len(line) + 1 for line in body_lines)
        for idx, (entry, weight) in enumerate(selected, start=1):
            post_title = str(entry.get("title") or "")
            post_excerpt = str(entry.get("excerpt") or "")
            text_part = post_excerpt if (not post_title or post_title in post_excerpt) else f"{post_title} — {post_excerpt}"
            line = (
                f"[{idx}] post_id={entry['post_id']} | date={entry['day']} | "
                f"engagement={int(round(float(entry.get('engagement') or 0.0)))} | {text_part}"
            )
            if current_len + len(line) + 1 > COMMUNITY_THEME_MAX_BODY_CHARS:
                if not included:
                    remaining_chars = max(COMMUNITY_THEME_MAX_BODY_CHARS - current_len - 1, 64)
                    line = line[:remaining_chars].rstrip()
                else:
                    break
            body_lines.append(line)
            current_len += len(line) + 1
            included.append((entry, weight))

        body = "\n".join(body_lines)[:COMMUNITY_THEME_MAX_BODY_CHARS]
        content_hash = f"sha256:{hashlib.sha256(body.encode('utf-8')).hexdigest()}"

        lead_title = str(included[0][0].get("title") or included[0][0].get("excerpt") or "")[:80]
        title = f"Weekly community theme digest ({platform} {week_id}): {lead_title}"
        event_dt = max(_feature_time(e["event_time"]) for e, _ in included)
        if event_dt > week_close:
            event_dt = week_close
        ingest_iso = max(str(e["first_seen"]) for e in visible)
        terms_refs = sorted({str(e.get("terms_ref") or "").strip() for e, _ in included if str(e.get("terms_ref") or "").strip()})
        robots_decisions = sorted({str(e.get("robots_decision") or "").strip() for e, _ in included if str(e.get("robots_decision") or "").strip()})
        license_scopes = sorted({str(e.get("license_scope") or "").strip() for e, _ in included if str(e.get("license_scope") or "").strip()})
        attributions = sorted({str(e.get("attribution_text") or "").strip() for e, _ in included if str(e.get("attribution_text") or "").strip()})
        topics: list[str] = []
        for e, _ in included:
            for term in e.get("matched_terms") or ():
                t = str(term).strip()
                if t and t not in topics:
                    topics.append(t)
        rows.append(
            {
                "kind": COMMUNITY_THEME_KIND,
                "tenant_id": tenant_id,
                "platform": platform,
                "week": week_id,
                "week_start": week_start.isoformat(),
                "week_end": week_end.isoformat(),
                "week_close_utc": _iso(week_close),
                "marker_symbol": marker_symbol,
                "title": title,
                "body": body,
                "content_hash": content_hash,
                "event_time": _iso(event_dt),
                "available_time": available_iso,
                "ingest_time": ingest_iso,
                "author_id_hash": aggregate_author_hash,
                "terms_ref": "; ".join(terms_refs) if terms_refs else f"collector-terms://{platform}",
                "robots_decision": "; ".join(robots_decisions) if robots_decisions else "allowed",
                "license_scope": license_scopes[0] if len(license_scopes) == 1 else (license_scopes[0] if license_scopes else "collector_public_web"),
                "attribution_text": "; ".join(attributions),
                "topics": topics[:12],
                "candidate_post_count": len(visible),
                "selected_post_count": len(included),
                "unique_authors": len(unique_authors),
                "author_dominance_downweighted": dominance_downweighted,
                "top_symbols": [[sym, cnt] for sym, cnt in top_symbols],
                "stance_counts": {"bull": bull_count, "bear": bear_count},
                "source_records": [
                    {
                        "source_id": str(e["source_id"]),
                        "post_id": str(e["post_id"]),
                        "content_hash": str(e.get("content_hash") or ""),
                        "raw_uri": str(e.get("raw_uri") or ""),
                        "url": str(e.get("url") or ""),
                        "event_time": str(e["event_time"]),
                        "available_time": str(e["available"]),
                        "author_id_hash": str(e["author"]),
                        "engagement": float(e.get("engagement") or 0.0),
                        "weight": round(float(w), 6),
                    }
                    for e, w in included
                ],
            }
        )
    return tuple(rows)


def community_theme_rows_to_records(
    rows: Sequence[Mapping[str, Any]],
    *,
    connector_id: str,
    collector_source_id: str,
    dataset: str = "collector_social_posts",
    trust_score: float = 0.3,
    license_scope: str = "collector_public_web",
    attribution_required: bool = False,
    trace_id: str = "",
) -> tuple[SourceRecord, ...]:
    """Convert closed-week community theme rows into governed ``SourceRecord`` handoffs for L2."""
    out: list[SourceRecord] = []
    for row in rows:
        platform = str(row["platform"])
        week_id = str(row["week"])
        tenant_id = str(row.get("tenant_id") or "").strip()
        content_hash = str(row["content_hash"])
        digest_hex = content_hash.removeprefix("sha256:")
        effective_license = str(row.get("license_scope") or license_scope)
        attribution = str(row.get("attribution_text") or "").strip()
        tenant_prefix = f"{tenant_id}:" if tenant_id else ""
        source_id = f"collector-theme:{tenant_prefix}{collector_source_id}:{platform}:{week_id}"
        content_ref = f"collector-theme://{collector_source_id}/{platform}/{week_id}/{digest_hex[:16]}"
        metadata: dict[str, Any] = {
            "record_kind": COMMUNITY_THEME_KIND,
            "kind": "theme_digest",
            "origin": COMMUNITY_THEME_KIND,
            "dataset": dataset,
            "date": str(row["week_end"]),
            "platform": platform,
            "post_id": f"theme:{platform}:{week_id}",
            "author_id_hash": str(row["author_id_hash"]),
            "platform_policy_ref": str(row["terms_ref"]),
            "terms_ref": str(row["terms_ref"]),
            "robots_decision": str(row.get("robots_decision") or "allowed"),
            "trust_score": float(trust_score),
            "license_scope": effective_license,
            "entitlement_tags": ["social-research"],
            "access_scope": ["research"],
            "allowed_use": ["research", "search_index", "experiment"],
            "direct_execution_allowed": False,
            "redistribution_allowed": False,
            "attribution_required": bool(attribution) or attribution_required,
            "license_policy": {
                "license_scope": effective_license,
                "attribution_required": bool(attribution) or attribution_required,
                "redistribution_allowed": False,
                "policy_ref": f"collector-terms://{collector_source_id}",
            },
            "event_time": str(row["event_time"]),
            "available_time": str(row["available_time"]),
            "ingest_time": str(row["ingest_time"]),
            "body": str(row["body"]),
            "content_hash": content_hash,
            "schema_hash": "community_theme_digest.v1",
            "topics": list(row.get("topics") or ()),
            "source_records": list(row["source_records"]),
            "community_theme": {
                "schema_version": "community_theme_digest.v1",
                "platform": platform,
                "collector_source_id": collector_source_id,
                "iso_week": week_id,
                "week_start": str(row["week_start"]),
                "week_end": str(row["week_end"]),
                "week_close_utc": str(row["week_close_utc"]),
                "timezone": "Asia/Taipei",
                "candidate_post_count": int(row["candidate_post_count"]),
                "selected_post_count": int(row["selected_post_count"]),
                "unique_authors": int(row["unique_authors"]),
                "author_dominance_downweighted": bool(row["author_dominance_downweighted"]),
                "top_symbols": list(row["top_symbols"]),
                "stance_counts": dict(row["stance_counts"]),
                "retention_days": COMMUNITY_THEME_RETENTION_DAYS,
            },
            "trace_id": trace_id,
        }
        if attribution:
            metadata["attribution_text"] = attribution
        if tenant_id:
            metadata["tenant_id"] = tenant_id
        out.append(
            SourceRecord(
                source_id=source_id,
                connector_id=connector_id,
                source_type="social",
                title=str(row["title"]),
                content_ref=content_ref,
                metadata=metadata,
                trace_id=trace_id,
            )
        )
    return tuple(out)
