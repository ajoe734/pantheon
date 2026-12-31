"""Orchestration runner connecting config, auto-pause state, spiders/pollers, and bundle writer."""

from __future__ import annotations

import fcntl
import glob
import json
import logging
import os
import re
import shutil
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .bundle import (
    _PRUNING_PREFIX,
    _RAW_ARCHIVE_PARTIAL,
    PUBLISHING_MARKER,
    BundleIntegrityError,
    BundleWriter,
    CollectedItem,
    WrittenBundle,
    _atomic_write_json,
    _parse_manifest_utc,
    measure_component_bundle_bytes,
    utc_iso,
    verify_component_bundle_directory,
    verify_component_items,
)
from .config import CollectorConfig, CollectorConfigError, SourceFetchPolicy
from .fetchers import FetchAccessBlockedError, FetchBackendUnavailableError, FetchTransport, LiveScraplingTransport
from .pollers import (
    ArxivPaperPoller,
    CbcMacroPoller,
    DbnomicsMacroPoller,
    DoclingLibraryPoller,
    GdeltRawFeedPoller,
    GeminiVideoNotesPoller,
    NdcIndicatorsPoller,
    OpenAlexPaperPoller,
    RssHubNewsPoller,
    RssHubPaperPoller,
    TwseOpenApiPoller,
    YouTubeDataApiPoller,
)
from .privacy import AuthorHasher
from .spiders import (
    _normalize_iso_date,
    CmoneyForumSpider,
    DgbasMacroSpider,
    InstagramPopularTagSpider,
    PttMirrorSpider,
    PttStockSpider,
    ThreadsWebSpider,
    TpexDailyPriceHistorySpider,
    TpexInstitutionalDailySpider,
    TwseDailyPriceHistorySpider,
    TwseIndexBreadthSpider,
    TaifexVixSpider,
    TwseTaiexHistorySpider,
    TwseT86DailySpider,
    TWSE_VOLUME_COMPONENT_REPORTS,
    TW_EXCHANGE_HOLIDAYS,
    latest_published_trading_date,
)
from .state import CollectorStateError, CollectorStateStore, SourceRuntimeState, _utc


class SourceDisabledError(CollectorConfigError):
    """Raised when attempting to run a source that is disabled in fetch-policy.json."""


class SourcePausedError(RuntimeError):
    """Raised when attempting to run a source that was auto-paused after consecutive blocks."""


class VolumeComponentsEmptyError(RuntimeError):
    """The four reports were valid but hold no row for any requested symbol; no bundle is written."""

class VolumeComponentsCapacityError(RuntimeError):
    """The stored component bundles are at their cap; nothing is written and nothing is deleted."""


class VolumeComponentsBusyError(RuntimeError):
    """Another components run holds the publish lock."""


logger = logging.getLogger("collector_stack.runner")


@dataclass(frozen=True)
class RunOutcome:
    source_id: str
    run_id: str
    status: str
    bundle: WrittenBundle
    state: SourceRuntimeState
    skipped_count: int = 0


LISTING_SOURCE_ID = "collector-tw-security-listing"

VOLUME_COMPONENTS_SOURCE = "collector-tw-twse-price-history"
# The connector keeps bundles with this run_id prefix out of the newest-close paths.
VOLUME_COMPONENTS_RUN_PREFIX = "volume-components-"
VOLUME_COMPONENTS_RUN_ID_MAX_LEN = 44  # 600 compact cursors <= 40,814 B <= 40 KiB deferred queue cap
_VOLUME_COMPONENTS_RUN_ID_RE = re.compile(r"^volume-components-[A-Za-z0-9._-]+$")
_DAILY_VOLUME_COMPONENTS_RUN_ID_RE = re.compile(
    rf"^{re.escape(VOLUME_COMPONENTS_RUN_PREFIX)}\d{{4}}-\d{{2}}-\d{{2}}$"
)


def _volume_component_date(value: Any) -> str:
    """The ISO form of a requested trade date; anything that is not a calendar date is refused."""
    day = _normalize_iso_date(value)
    try:
        return date.fromisoformat(day).isoformat()
    except ValueError as exc:
        raise CollectorConfigError(f"volume components date is not a calendar date: {value!r}") from exc


def _run_instant(value: datetime | str, field_name: str) -> datetime:
    """A run timestamp in UTC. A string must carry its offset; a naive datetime is UTC, as in ``utc_iso``."""
    if isinstance(value, str):
        return _parse_manifest_utc(value, field_name)
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def validate_volume_component_run_id(run_id: Any) -> str:
    """Validate component run_id charset and length before any lock, quota or HTTP request."""
    if (
        not isinstance(run_id, str)
        or not _VOLUME_COMPONENTS_RUN_ID_RE.fullmatch(run_id)
        or ".." in run_id
        or len(run_id) > VOLUME_COMPONENTS_RUN_ID_MAX_LEN
    ):
        raise CollectorConfigError(
            f"volume components run_id must match {_VOLUME_COMPONENTS_RUN_ID_RE.pattern}, "
            f"exclude '..', and be <= {VOLUME_COMPONENTS_RUN_ID_MAX_LEN} chars: {run_id!r}"
        )
    return run_id
# Own key in the collector state for block/pause and daily outcome, so the price source's are never touched.
VOLUME_COMPONENTS_STATE_KEY = f"{VOLUME_COMPONENTS_SOURCE}:volume-components"
VOLUME_COMPONENTS_MAX_SYMBOLS = 200  # same cap as the 1-minute capture and the Pantheon filter
# Hard caps of all stored component bundles. prune removes packed ones after archive_retention_days
# (730 days, about 488 trading days); a full store refuses new writes and deletes nothing.
VOLUME_COMPONENTS_MAX_BUNDLES = 600
VOLUME_COMPONENTS_MAX_BYTES = 1024 * 1024 * 1024
VOLUME_COMPONENTS_MAX_BYTES_PER_DATE = 4 * 1024 * 1024  # every stored bundle of one trade date together
VOLUME_COMPONENTS_MAX_REQUESTS_PER_DAY = 24  # per Taipei calendar day, manual and scheduled runs together
VOLUME_COMPONENTS_LOCK = Path("state") / "volume-components.lock"
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


@contextmanager
def _volume_components_lock(root: Path) -> Iterator[None]:
    path = root / VOLUME_COMPONENTS_LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise VolumeComponentsBusyError("another volume components run is publishing") from exc
        yield


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _volume_components_bundle_dirs(root: Path) -> list[Path]:
    """Every stored component bundle directory, prune leftovers included, with everything under it listable.

    ``glob`` and ``os.walk`` skip what they cannot read, so an incomplete count would pass for room left.
    """
    def entries(path: Path) -> list[os.DirEntry]:
        try:
            with os.scandir(path) as it:
                return list(it)
        except FileNotFoundError:
            if os.path.islink(path):
                raise
            return []

    found: list[Path] = []
    try:
        for day in entries(root / "bundles" / VOLUME_COMPONENTS_SOURCE):
            if day.is_symlink():
                os.stat(day.path)  # a broken link hides whatever it named
            if not day.is_dir():
                continue
            for entry in entries(Path(day.path)):
                if VOLUME_COMPONENTS_RUN_PREFIX not in entry.name:
                    continue
                if stat.S_ISDIR(os.stat(entry.path).st_mode):
                    for _ in os.walk(entry.path, onerror=_raise_walk_error):
                        pass
                found.append(Path(entry.path))
    except OSError as exc:
        raise VolumeComponentsCapacityError(f"volume components store cannot be listed completely: {exc}") from exc
    return sorted(found)


def _volume_components_usage(root: Path) -> tuple[int, int, int]:
    """(bundle count, file bytes, largest bundle) of everything stored, prune leftovers and pack archives included."""
    count = total = largest = 0
    for bundle_dir in _volume_components_bundle_dirs(root):
        if not bundle_dir.name.startswith((VOLUME_COMPONENTS_RUN_PREFIX, _PRUNING_PREFIX + VOLUME_COMPONENTS_RUN_PREFIX)):
            continue
        size = sum(os.lstat(os.path.join(directory, name)).st_size
                   for directory, _dirs, names in os.walk(bundle_dir, onerror=_raise_walk_error) for name in names)
        count, total, largest = count + 1, total + size, max(largest, size)
    return count, total, largest


def _pack_archive_peak_bytes(loose_sizes: Sequence[tuple[str, int]]) -> int:
    """Upper bound on raw.zip / .raw.zip.partial bytes for one unpacked bundle."""
    if not loose_sizes:
        return 0
    raw_total = sum(size for _, size in loose_sizes)
    members = raw_total // (256 * 1024) + 2  # at most 1 block per 256 KiB + 1 tail + index.json
    index_bytes = 96 + sum(len(name.encode("utf-8")) + 16 for name, _ in loose_sizes)
    deflate_overhead = 5 * ((raw_total + index_bytes) // 16383 + members) + 16 * members
    zip_overhead = 128 * members + 64
    return raw_total + index_bytes + deflate_overhead + zip_overhead


def _volume_components_date_usage(
    root: Path, requested: Iterable[str] = ()
) -> tuple[dict[str, int], dict[str, int]]:
    """(stored bytes, extra packing peak bytes) per trade date, leftovers of stopped runs included.

    A loose raw file named for one date counts for that date only. Every other byte of a bundle (rows,
    manifest, archive, interrupted copies) counts in full for each date the bundle holds. Because
    ``pack_bundles`` holds one lock and overwrites ``.raw.zip.partial`` in place, the extra peak on a
    date is the largest ``max(0, archive_upper_bound - existing_partial)`` among its unpacked bundles.

    The manifest assigns dates only when the whole bundle verifies (manifest, items.jsonl rows and raw
    records agree) and no loose raw file is left unlisted. Any other bundle may hold any date: the bytes
    no file name assigns, and its packing peak, count against every ``requested`` and every other known date.
    """
    totals: dict[str, int] = {}
    pack_peaks: dict[str, int] = {}
    unknown = unknown_peak = 0
    unknown_days: set[str] = set()  # fetch dates of those bundles, listed even with no other bytes
    for bundle_dir in _volume_components_bundle_dirs(root):
        sizes: dict[Path, int] = {}
        for directory, _dirs, names in os.walk(bundle_dir, onerror=_raise_walk_error):
            for name in names:
                sizes[Path(directory, name)] = os.lstat(os.path.join(directory, name)).st_size
        owners = {path: {found.group(0)} for path in sizes if (found := _DATE_RE.search(path.name))}
        days: set[str] = set()
        proven = False
        try:
            manifest = verify_component_bundle_directory(bundle_dir, allow_publishing=True)
            listed: dict[Path, set[str]] = {}
            for item in manifest["items"]:  # verified: the id carries the row's and the raw record's date
                day = _DATE_RE.search(item["item_id"]).group(0)
                listed.setdefault(bundle_dir / item["raw_path"], set()).add(day)
            unlisted = [path for path in sizes if path.parent == bundle_dir / "raw" and path not in listed]
            if unlisted:
                raise BundleIntegrityError(f"{len(unlisted)} raw files are not in the manifest")
            days = set().union(*listed.values())
            for raw, held in listed.items():
                if raw in sizes:  # raw files are content addressed; the manifest says whose they are
                    owners.setdefault(raw, set()).update(held)
            proven = True
        except Exception as exc:  # noqa: BLE001 - whatever stops the proof (a bad zip too), no date is assigned
            logger.error("dates of components bundle %s cannot be proven: %s", bundle_dir, exc)
        days = days.union(*owners.values())
        shared = sum(sizes.values()) - sum(sizes[path] for path in owners)
        raw_dir = bundle_dir / "raw"
        loose = [(f"raw/{path.name}", sizes[path]) for path in sizes if path.parent == raw_dir]
        extra_peak = 0
        if loose and not bundle_dir.name.startswith("."):
            partial_size = sizes.get(bundle_dir / _RAW_ARCHIVE_PARTIAL, 0)
            extra_peak = max(0, _pack_archive_peak_bytes(loose) - partial_size)
        if not proven:
            unknown += shared
            unknown_peak = max(unknown_peak, extra_peak)
            unknown_days.add(bundle_dir.parent.name)
        for day in days:
            totals[day] = (totals.get(day, 0) + (shared if proven else 0)
                           + sum(sizes[p] for p, held in owners.items() if day in held))
            if proven and extra_peak:
                pack_peaks[day] = max(pack_peaks.get(day, 0), extra_peak)
    if unknown or unknown_peak:
        for day in unknown_days.union(totals, requested):
            totals[day] = totals.get(day, 0) + unknown
            pack_peaks[day] = max(pack_peaks.get(day, 0), unknown_peak)
    return totals, pack_peaks


def _volume_components_date_bytes(root: Path) -> dict[str, int]:
    """Upper bound of stored bytes per trade date, leftovers of stopped runs included."""
    return _volume_components_date_usage(root)[0]


def _indexed_component_runs(root: Path) -> set[tuple[str, str]] | None:
    """Published runs listed in the index; None when there is no index to judge by."""
    try:
        entries = json.loads((root / "bundles" / "index.json").read_text(encoding="utf-8"))["bundles"]
        return {
            (str(e.get("date")), str(e.get("run_id")))
            for e in entries
            if e.get("source_id") == VOLUME_COMPONENTS_SOURCE
        }
    except FileNotFoundError:
        return None


def _remove_unpublished_component_bundles(root: Path) -> None:
    """Drop directories a stopped run left without a manifest. Only call while holding the publish lock.

    A directory goes only when it is proven unpublished: it still carries the writer's publishing marker
    (removed once the index lists it), and neither the index nor the day ledger names its run. Anything
    else without a manifest is kept as evidence.
    """
    indexed = _indexed_component_runs(root) or set()
    recorded = {str(e.get("run_id")) for e in _load(_ledger_path(root, VOLUME_COMPONENTS_LEDGER)).values()}
    for bundle_dir in (root / "bundles" / VOLUME_COMPONENTS_SOURCE).glob(f"*/{VOLUME_COMPONENTS_RUN_PREFIX}*"):
        if not bundle_dir.is_dir() or (bundle_dir / "manifest.json").is_file():
            continue
        if ((bundle_dir / PUBLISHING_MARKER).is_file() and (bundle_dir.parent.name, bundle_dir.name) not in indexed
                and bundle_dir.name not in recorded):
            shutil.rmtree(bundle_dir)
        else:
            logger.error("components bundle without manifest is kept as evidence: %s", bundle_dir)


class _DailyQuotaTransport(FetchTransport):
    """Charges each components request to the day it is sent: after any pause or wait for the host gate."""

    def __init__(self, inner: FetchTransport, reserve: Callable[[], None]) -> None:
        self._inner = inner
        self._reserve = reserve

    def request(self, url: str, **kwargs: Any) -> Any:
        self._reserve()  # persisted before sending, so a restart never gets the unit back
        return self._inner.request(url, **kwargs)


class _ComponentsBundleWriter(BundleWriter):
    """Components share the price source's id; its host status entry belongs to the price runs."""

    publishing_marker = PUBLISHING_MARKER

    def update_host_status(self, **kwargs: Any) -> dict[str, Any]:
        return {}

# collector-tw-tpex-institutional-flow is left out on purpose. It loads history, and the listing only knows
# shares seen since its first refresh, so shares delisted before that and every delisted ETF would be dropped.
# Its page already excludes warrants, which are what this filter is for.
LISTING_FILTERED_SOURCES = frozenset(
    {
        "collector-tw-twse-t86",
        "collector-tw-twse-price-history",
        "collector-tw-tpex-price-history",
        "collector-tw-trading-suspension",
    }
)


_LISTING_REL = Path("services") / "source_ingestion" / "security_listing.py"


def _security_listing_candidates(runner_file: Path) -> list[Path]:
    """Where the shared module lives: the image layout (runner at <app>/collector_stack/runner.py, module copied
    to <app>/services/source_ingestion/) first, then the repo checkout (runner at deploy/collector/collector_stack/).
    Never indexes past the filesystem root (a shallow path used to raise IndexError)."""
    parents = runner_file.parents
    return [parents[n] / _LISTING_REL for n in (1, 3) if n < len(parents)]


def load_security_listing_module() -> Any:
    """Load the ONE shared parser (services/source_ingestion/security_listing.py, stdlib only) by path, so the
    collector host and hosted run the same code. Override with PANTHEON_SECURITY_LISTING_MODULE."""
    import importlib
    import importlib.util

    if not os.environ.get("PANTHEON_SECURITY_LISTING_MODULE"):
        try:  # repo checkout / hosted image: the very same module object
            return importlib.import_module("services.source_ingestion.security_listing")
        except ImportError:
            pass
    override = os.environ.get("PANTHEON_SECURITY_LISTING_MODULE")
    candidates = [Path(override)] if override else _security_listing_candidates(Path(__file__).resolve())
    path = next((c for c in candidates if c.is_file()), None)
    if path is None:
        looked = ", ".join(str(c) for c in candidates)
        raise CollectorConfigError(f"security_listing module not found at {looked}")
    spec = importlib.util.spec_from_file_location("security_listing", path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    import sys

    sys.modules.setdefault("security_listing", mod)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class CollectorRunner:
    """Executes one collector source run with policy enforcement, auto-pause, and bundle output."""

    tick_clock_start: float | None = None  # monotonic reading at the moment a tick's ``now`` names

    def __init__(
        self,
        config: CollectorConfig,
        *,
        root_dir: Path | str,
        state_file: Path | str | None = None,
        library_dir: Path | str | None = None,
        hasher: AuthorHasher,
        transport: FetchTransport | None = None,
        listing_state_path: Path | str | None = None,
        warrants_mode: str | None = None,
    ) -> None:
        self.config = config
        # SOURCE-WARRANT-LISTING-EXPIRY: warrants are collected while listed (listed_only); "off" is the
        # rollback to the previous behaviour (no listing filter at all).
        self.warrants_mode = (warrants_mode or os.environ.get("COLLECTOR_WARRANTS_MODE") or "listed_only").strip()
        if self.warrants_mode not in {"listed_only", "off"}:
            raise CollectorConfigError(f"warrants mode must be listed_only or off, got {self.warrants_mode!r}")
        self.root_dir = Path(root_dir)
        self.library_dir = Path(library_dir) if library_dir else (self.root_dir / "library" / "books")
        self.state_store = CollectorStateStore(
            state_file or (self.root_dir / "state" / "collector-state.json"),
            auto_pause_threshold=config.auto_pause_consecutive_blocks,
        )
        self.bundle_writer = BundleWriter(
            self.root_dir, collector_version=config.collector_version, state_store=self.state_store
        )
        self.hasher = hasher
        self.transport = transport or LiveScraplingTransport()
        self.listing_state_path = Path(listing_state_path) if listing_state_path else (
            self.root_dir / "state" / "security-listing.json"
        )

    def listing_symbols(self, today: str) -> list[str] | None:
        """Allowed symbols for the listing filter, or None while the listing was never initialised on this
        host (rollout shadow: unfiltered, logged; the daily refresh initialises it). Once a listing exists it
        is fail closed: older than 3 trading days raises ListingUnavailable (``listing_unavailable``)."""
        sl = load_security_listing_module()
        state = sl.ListingState.load(self.listing_state_path)
        if state.last_success_date is None:
            logger.warning("security listing not initialised at %s: collecting unfiltered", self.listing_state_path)
            return None
        state.require_collectable(today)
        # listed now, plus every symbol ever listed as an ordinary share: a delisted share keeps its daily
        # history (survivorship); only expired warrants and codes in no listing are skipped.
        return sorted(state.listed_symbols() | set(state.ordinary_share_registry))

    def refresh_security_listing(self, fetch_page: Callable[[str], str], *, listing_date: str) -> dict[str, Any]:
        sl = load_security_listing_module()
        state = sl.ListingState.load(self.listing_state_path)
        result = sl.refresh_listing(state, fetch_page, listing_date=listing_date, state_path=self.listing_state_path)
        if result.get("ok"):
            result["published"] = self.publish_security_listing()
        return result

    def listing_fetch_policy(self) -> SourceFetchPolicy:
        """Policy for the two ISIN pages: same checks as any source (base_urls allow list, <= 1 connection,
        >= 5 s apart, collector contact User-Agent, no cookies). The URLs come from fetch-policy.json
        ``warrants.listing_sources`` through the module constants, so there is one list."""
        sl = load_security_listing_module()
        urls = (sl.TWSE_LISTED_URL, sl.TPEX_URL)
        return SourceFetchPolicy(
            source_id=LISTING_SOURCE_ID, section_ref="4.3",
            description="TWSE ISIN security listing pages (strMode=2 listed, strMode=4 OTC), once per trading day",
            base_urls=urls, cadence="daily", cadence_seconds=86400, max_requests_per_run=2,
            min_interval_seconds=5.0, fetcher="http", respect_robots=True, robots_decision="allowed",
            terms_ref="https://isin.twse.com.tw/", attribution_required=True,
            attribution="臺灣證券交易所國際證券辨識號碼公告 (ISIN)", logged_in=False, enabled=True, max_connections=1,
            raw_config={"source_id": LISTING_SOURCE_ID, "base_urls": list(urls)},
        )

    def refresh_listing_for_day(
        self, listing_date: str, *, sleep_fn: Callable[[float], None] | None = None, now: datetime | None = None
    ) -> dict[str, Any]:
        """CLI entry: refresh + publish the listing for one trading day, idempotent, outcome in status.json.

        ok=True/skipped covers: already refreshed and published for this day (no fetch), or not a trading day.
        Failures keep the previous allowlist (fail closed) and are recorded as status ``failed``."""
        from .fetchers import PolicyEnforcedFetcher
        from .spiders import TW_EXCHANGE_HOLIDAYS

        sl = load_security_listing_module()
        now_iso = utc_iso(now)
        day = datetime.strptime(listing_date, "%Y-%m-%d").date()
        run_id = f"listing-{listing_date}"

        def record(status: str, reason: str | None) -> None:
            self.bundle_writer.update_host_status(
                source_id=LISTING_SOURCE_ID, status=status, last_run_at=now_iso, last_run_id=run_id, reason=reason,
            )

        if day.weekday() >= 5 or listing_date in TW_EXCHANGE_HOLIDAYS:
            result: dict[str, Any] = {"ok": True, "skipped": "not_a_trading_day", "listing_date": listing_date}
            record("skipped", "not_a_trading_day")
            return result
        state = sl.ListingState.load(self.listing_state_path)
        target = self.root_dir / sl.BUNDLE_STATE_PATH
        if state.last_success_date and state.last_success_date > listing_date:
            result = {"ok": False, "reason": f"listing already at newer day {state.last_success_date}",
                      "listing_date": listing_date}
            record("failed", result["reason"])
            return result
        if state.last_success_date == listing_date:
            try:
                same = target.read_bytes() == self.listing_state_path.read_bytes()
            except OSError:
                same = False
            if same:
                result = {"ok": True, "skipped": "already_refreshed", "listing_date": listing_date}
                record("ok", "already_refreshed")
                return result
            result = self.publish_security_listing()
            result.update(listing_date=listing_date, republished=True)
            record("ok" if result.get("ok") else "failed", None if result.get("ok") else result.get("reason"))
            return result

        fetcher = PolicyEnforcedFetcher(
            self.listing_fetch_policy(), transport=self.transport,
            contact_user_agent=self.config.contact_user_agent, sleep_fn=sleep_fn,
            request_gate_dir=self.state_store.state_file.parent / "request-gates",
        )

        def fetch_page(url: str) -> str:
            response = fetcher.fetch(url)
            if response.http_status != 200:
                raise RuntimeError(f"http {response.http_status} for {url}")
            return sl.decode_isin_bytes(response.body)

        result = self.refresh_security_listing(fetch_page, listing_date=listing_date)
        published = result.get("published") or {}
        ok = bool(result.get("ok")) and bool(published.get("ok"))
        result["ok"] = ok
        record("ok" if ok else "failed", None if ok else str(result.get("reason") or published.get("reason")))
        return result

    def publish_security_listing(self) -> dict[str, Any]:
        """Publish the dated listing state in the bundle tree (``bundles/security-listing.json``) so hosted reads it
        through the read only bundle server it already pulls from: one fetch (here), one dated listing, no exchange
        fetch from hosted. The bytes are the state file's bytes, replaced in one step; never more than the size cap."""
        sl = load_security_listing_module()
        try:
            data = self.listing_state_path.read_bytes()
        except OSError as exc:
            return {"ok": False, "reason": f"listing state not readable: {exc}"}
        if len(data) > sl.MAX_STATE_BYTES:
            return {"ok": False, "reason": f"listing state is {len(data)} bytes, over the {sl.MAX_STATE_BYTES} byte cap"}
        target = self.root_dir / sl.BUNDLE_STATE_PATH
        sl.write_state_bytes(target, data)
        return {"ok": True, "path": sl.BUNDLE_STATE_PATH, "bytes": len(data)}

    def build_collector(self, policy: SourceFetchPolicy) -> Any:
        collector = self._build_collector(policy)
        for fetcher in _fetchers(collector):
            fetcher.request_gate_dir = self.state_store.state_file.parent / "request-gates"
        return collector

    def _build_collector(self, policy: SourceFetchPolicy) -> Any:
        sid = policy.source_id
        ua = self.config.contact_user_agent
        if sid == "collector-tw-threads":
            return ThreadsWebSpider(
                policy, transport=self.transport, hasher=self.hasher, contact_user_agent=ua
            )
        if sid == "collector-tw-instagram-popular":
            return InstagramPopularTagSpider(
                policy, transport=self.transport, hasher=self.hasher, contact_user_agent=ua
            )
        if sid == "collector-tw-cmoney-forum":
            return CmoneyForumSpider(
                policy, transport=self.transport, hasher=self.hasher, contact_user_agent=ua
            )
        if sid == "collector-tw-ptt-stock":
            return PttStockSpider(
                policy, transport=self.transport, hasher=self.hasher, contact_user_agent=ua
            )
        if sid == "collector-tw-ptt-mirrors":
            return PttMirrorSpider(
                policy, transport=self.transport, hasher=self.hasher, contact_user_agent=ua
            )
        if sid == "collector-tw-macro-dgbas":
            return DgbasMacroSpider(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-tw-macro-cbc":
            return CbcMacroPoller(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-tw-macro-ndc":
            return NdcIndicatorsPoller(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-tw-twse-openapi":
            return TwseOpenApiPoller(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-tw-twse-t86":
            return TwseT86DailySpider(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-tw-twse-price-history":
            return TwseDailyPriceHistorySpider(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-tw-tpex-price-history":
            return TpexDailyPriceHistorySpider(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == TpexInstitutionalDailySpider.source_id:
            return TpexInstitutionalDailySpider(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid in {TwseIndexBreadthSpider.source_id, TwseTaiexHistorySpider.source_id}:
            cls = TwseTaiexHistorySpider if sid == TwseTaiexHistorySpider.source_id else TwseIndexBreadthSpider
            return cls(policy, transport=self.transport, contact_user_agent=ua)
        if sid == TaifexVixSpider.source_id:
            return TaifexVixSpider(policy, transport=self.transport, contact_user_agent=ua,
                                   state_path=self.root_dir / "state" / "taifex-vix" / "ledger.json")
        if sid == "collector-gdelt":
            return GdeltRawFeedPoller(
                policy, transport=self.transport, contact_user_agent=ua,
                cache_dir=self.root_dir / "state" / "gdelt-feed"
            )
        if sid == "collector-macro-dbnomics":
            return DbnomicsMacroPoller(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-paper-arxiv":
            return ArxivPaperPoller(
                policy, transport=self.transport, contact_user_agent=ua,
            )
        if sid == "collector-paper-openalex":
            return OpenAlexPaperPoller(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-paper-nber-rss":
            return RssHubPaperPoller(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-news-rss":
            return RssHubNewsPoller(
                policy, transport=self.transport, contact_user_agent=ua
            )
        if sid == "collector-youtube-finance":
            return YouTubeDataApiPoller(
                policy,
                transport=self.transport,
                hasher=self.hasher,
                state_store=self.state_store,
                contact_user_agent=ua,
            )
        if sid == "collector-youtube-gemini-notes":
            return GeminiVideoNotesPoller(
                policy,
                transport=self.transport,
                state_store=self.state_store,
                contact_user_agent=ua,
            )
        if sid == "collector-library-books":
            return DoclingLibraryPoller(policy, library_dir=self.library_dir)
        if sid == "collector-papers":
            return _CompositePaperCollector(
                config=self.config,
                transport=self.transport,
                contact_user_agent=ua,
            )
        raise CollectorConfigError(f"no spider or poller registered for source_id: {sid!r}")

    def _admit_source(
        self, source_id: str, started_iso: str, *, allow_disabled: bool = False, read_only: bool = False
    ) -> tuple[SourceFetchPolicy, SourceRuntimeState]:
        """Policy and auto-pause checks every run passes before building its collector."""
        policy = self.config.get_source(source_id)
        if not policy.enabled and not allow_disabled:
            raise SourceDisabledError(
                f"source {source_id!r} is disabled by default in fetch-policy.json"
            )
        judge = self.state_store.effective_source_state if read_only else self.state_store.get_source_state
        current_state = judge(
            source_id, current_policy_hash=policy.policy_hash,
            now=datetime.fromisoformat(started_iso.replace("Z", "+00:00")),
        )
        if current_state.paused:
            raise SourcePausedError(
                f"source {source_id!r} is auto-paused ({current_state.paused_reason}); "
                f"retry_at={current_state.retry_at}; authorization blocks require a policy change"
            )
        return policy, current_state

    def run_volume_components(
        self,
        *,
        run_id: str,
        dates: Sequence[str],
        symbols_filter: Sequence[str] | None,
        started_at: datetime | str | None = None,
        finished_at: datetime | str | None = None,
    ) -> RunOutcome:
        """One run of the TWSE volume-component reports: one bundle for the listed symbols, or none.

        Any refusal or bad report raises before anything is written. Refusals are recorded under the
        components' own state key, shared with the scheduled run; the price source's run state and
        host status are not updated.
        """
        validate_volume_component_run_id(run_id)
        if _DAILY_VOLUME_COMPONENTS_RUN_ID_RE.fullmatch(run_id):
            raise CollectorConfigError(f"run_id {run_id!r} is reserved for the scheduled daily run")
        entered = time.monotonic()  # ``finished_at`` is stamped now; scans and requests come after it
        finished_at = finished_at or datetime.now(timezone.utc)  # unrounded: requests are dated from it
        started_at = started_at or finished_at  # one time base: waiting for the lock cannot invert the two
        with _volume_components_lock(self.root_dir):
            return self._run_volume_components_locked(
                run_id=run_id, dates=dates, symbols_filter=symbols_filter,
                started_at=started_at, finished_at=finished_at, clock_start=entered)

    def _run_volume_components_locked(
        self,
        *,
        run_id: str,
        dates: Sequence[str],
        symbols_filter: Sequence[str] | None,
        started_at: datetime | str | None,
        finished_at: datetime | str | None,
        clock_start: float,
        on_request: Callable[[], None] = lambda: None,
    ) -> RunOutcome:
        """Admission, request, publish and refusal accounting; the caller holds the publish lock.

        ``on_request`` runs once, for the first request: in the transaction that checks the price pause and
        reserves its unit. The send day is confirmed after it, so it must not release that transaction.
        ``clock_start`` is the monotonic reading at the moment ``finished_at`` names, so a refusal is
        dated when it arrived, after any earlier work of the same tick.
        """
        raw_tokens = [str(s).strip() for s in symbols_filter or () if str(s).strip()]
        symbols, problem = parse_volume_component_symbols(raw_tokens)
        if problem == "invalid_symbol_list":
            raise CollectorConfigError("invalid volume component symbol list")
        if not symbols:
            raise CollectorConfigError("volume components require an explicit symbol list")
        if len(symbols) > VOLUME_COMPONENTS_MAX_SYMBOLS:
            raise CollectorConfigError(f"volume components accept at most {VOLUME_COMPONENTS_MAX_SYMBOLS} symbols")
        validate_volume_component_run_id(run_id)
        # One spelling per trade date: dedup, request scope, per date caps and requests all key on it.
        days = list(dict.fromkeys(_volume_component_date(day) for day in dates))
        # One time base: the bundle directory, index and verification all date a publish in UTC.
        # ``sent_base`` is unrounded: a dropped fraction can date an event a day early.
        sent_base = _run_instant(finished_at, "finished_at")
        started_iso = utc_iso(_run_instant(started_at, "started_at"))
        finished_iso = utc_iso(sent_base)
        if _parse_manifest_utc(finished_iso, "finished_at") < _parse_manifest_utc(started_iso, "started_at"):
            raise CollectorConfigError("volume components finished_at is earlier than started_at")

        def clock_now() -> datetime:
            """The time now, on the clock that ``finished_at`` started."""
            return sent_base + timedelta(seconds=time.monotonic() - clock_start)

        def today() -> str:
            return clock_now().astimezone(TAIPEI).date().isoformat()

        policy = self.config.get_source(VOLUME_COMPONENTS_SOURCE)
        # Read/validate state first (read-only) so corrupt collector-state.json fails closed before any disk or index write.
        _validate_volume_components_state(self)
        _volume_components_bundle_dirs(self.root_dir)  # before any request or write
        _remove_unpublished_component_bundles(self.root_dir)
        is_manual = _DAILY_VOLUME_COMPONENTS_RUN_ID_RE.fullmatch(run_id) is None
        manual_scope = {"dates": sorted(days), "symbols": sorted(symbols)} if is_manual else None
        source_dir = self.bundle_writer.bundles_dir / VOLUME_COMPONENTS_SOURCE
        if is_manual:
            indexed = _indexed_component_runs(self.root_dir) or set()
            matching = [p for p in sorted(source_dir.glob(f"*/{glob.escape(run_id)}")) if p.is_dir()]
            if len(matching) > 1:
                raise BundleIntegrityError(f"multiple volume component bundle directories for {run_id}")
            if len(matching) == 1 and _is_unfinished_manual_bundle(matching[0], indexed):
                verified_manifest = verify_component_bundle_directory(
                    matching[0],
                    expected_source_id=VOLUME_COMPONENTS_SOURCE,
                    expected_run_id=run_id,
                    expected_trade_date=None,
                    index_path=self.bundle_writer.bundles_dir / "index.json",
                    allow_publishing=True,
                )
                if not _manual_bundle_matches_request_scope(
                    matching[0],
                    verified_manifest,
                    expected_dates=sorted(days),
                    expected_symbols=sorted(symbols),
                ):
                    raise CollectorConfigError(
                        f"volume components run_id {run_id!r} already exists for a different or unproven "
                        "request scope; not overwritten"
                    )
                written = _finish_verified_volume_bundle(self, run_id, expected_trade_date=None)
                _recover_unfinished_manual_volume_bundles(self)
                assert written is not None
                state = self.state_store.peek_source_state(VOLUME_COMPONENTS_SOURCE)
                return RunOutcome(
                    source_id=policy.source_id, run_id=run_id, status="complete", bundle=written, state=state,
                )
            _recover_unfinished_manual_volume_bundles(self)
        # The price runs own the price state: it is judged here and left for them to update.
        # Pauses and refusals are judged at the time a request would be sent, not when the run was started.
        now = clock_now()
        policy, state = self._admit_source(VOLUME_COMPONENTS_SOURCE, utc_iso(now), read_only=True)
        refusals = self.state_store.get_source_state(
            VOLUME_COMPONENTS_STATE_KEY, current_policy_hash=policy.policy_hash, now=now)
        if refusals.paused:
            raise SourcePausedError(
                f"volume components are auto-paused ({refusals.paused_reason}); retry_at={refusals.retry_at}")
        refused_at = refusals.last_blocked_at or (
            refusals.last_run_at if refusals.consecutive_blocks else None
        )
        # A refusal dated after this run's clock blocks too: a stale clock never reopens a refused day.
        if refused_at and datetime.fromisoformat(
                refused_at.replace("Z", "+00:00")).astimezone(TAIPEI).date().isoformat() >= today():
            raise SourcePausedError("volume components were refused today; no further request until tomorrow")
        if any(source_dir.glob(f"*/{glob.escape(run_id)}")):
            raise CollectorConfigError(f"volume components run_id {run_id!r} is already stored; not overwritten")
        count, used, largest = _volume_components_usage(self.root_dir)
        full = f"volume components store is full: bundles={count}/{VOLUME_COMPONENTS_MAX_BUNDLES} " \
               f"bytes={used}/{VOLUME_COMPONENTS_MAX_BYTES}"
        # One largest bundle stays free: packing holds the loose files and the archive at the same time.
        if count >= VOLUME_COMPONENTS_MAX_BUNDLES or used + largest >= VOLUME_COMPONENTS_MAX_BYTES:
            raise VolumeComponentsCapacityError(full)  # before any request
        stored, pack_peaks = _volume_components_date_usage(self.root_dir, days)
        for day in days:
            if stored.get(day, 0) + pack_peaks.get(day, 0) >= VOLUME_COMPONENTS_MAX_BYTES_PER_DATE:
                raise VolumeComponentsCapacityError(
                    f"volume components of {day} are at the per date cap: "
                    f"bytes={stored.get(day, 0)} pack_peak={pack_peaks.get(day, 0)}")
        requests = len(days) * len(TWSE_VOLUME_COMPONENT_REPORTS)
        cap_reached = f"volume components are at today's request cap of {VOLUME_COMPONENTS_MAX_REQUESTS_PER_DAY}"

        first_request = True

        def reserve_request() -> None:
            """Runs holding the host gate, right before each send."""
            nonlocal first_request
            while True:
                # No price refusal can land between the check, the reservation and the first attempt's record.
                with self.state_store.transaction():
                    # A price run may have been refused since admission; its state is only read here.
                    self._admit_source(VOLUME_COMPONENTS_SOURCE, utc_iso(clock_now()), read_only=True)
                    day = today()
                    if not self.state_store.reserve_daily_units(
                            VOLUME_COMPONENTS_STATE_KEY, day, 1, VOLUME_COMPONENTS_MAX_REQUESTS_PER_DAY):
                        raise VolumeComponentsCapacityError(cap_reached)
                    if first_request:
                        first_request = False
                        on_request()
                if today() == day:  # waiting for the state lock or writing may have crossed midnight
                    break

        # A run that cannot finish on today's allowance asks for nothing; the publish lock keeps it ours.
        if (self.state_store.get_daily_quota_usage(VOLUME_COMPONENTS_STATE_KEY, today()) + requests
                > VOLUME_COMPONENTS_MAX_REQUESTS_PER_DAY):
            raise VolumeComponentsCapacityError(cap_reached)
        collector = self.build_collector(policy)
        for fetcher in _fetchers(collector):
            fetcher.transport = _DailyQuotaTransport(fetcher.transport, reserve_request)
        try:
            items = collector.collect_volume_components(
                dates=days, symbols_filter=symbols, fetched_at=finished_iso, clock=clock_now)
        except FetchAccessBlockedError as blocked:
            # Not cut to whole seconds: the refusal keeps its own day and its full Retry-After.
            refused = clock_now().astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            self.state_store.record_run_outcome(
                source_id=VOLUME_COMPONENTS_STATE_KEY, run_id=run_id, finished_at=refused,
                policy_hash=policy.policy_hash, block_reason=blocked.block_reason,
                http_status=blocked.response.http_status,
                retry_after=next((str(v) for k, v in (blocked.response.headers or {}).items()
                                  if k.lower() == "retry-after"), None))
            raise
        if not items:
            raise VolumeComponentsEmptyError(f"no volume component rows for {symbols} on {days}")
        # The run is finished once its last response is in, however late after the tick that is.
        finished_iso = utc_iso(clock_now())
        # A bundle that would not verify is never written, indexed or counted as the day's success.
        verify_component_items(items, run_id=run_id, started_at=started_iso, finished_at=finished_iso)
        raw_by_date, shared, loose_raw_sizes = measure_component_bundle_bytes(
            policy=policy,
            collector_version=self.config.collector_version,
            run_id=run_id,
            items=items,
            started_at=started_iso,
            finished_at=finished_iso,
            request_scope=manual_scope,
        )
        incoming = sum(raw_by_date.values()) + shared
        incoming_pack_peak = _pack_archive_peak_bytes(loose_raw_sizes)
        if (any(stored.get(day, 0) + size + shared + max(pack_peaks.get(day, 0), incoming_pack_peak)
                > VOLUME_COMPONENTS_MAX_BYTES_PER_DATE
                for day, size in raw_by_date.items())
                or used + incoming + max(largest, incoming, incoming_pack_peak) > VOLUME_COMPONENTS_MAX_BYTES):
            raise VolumeComponentsCapacityError(f"{full} incoming={incoming}")
        writer = _ComponentsBundleWriter(
            self.root_dir, collector_version=self.config.collector_version, state_store=self.state_store)
        written = writer.write_bundle(
            policy=policy, run_id=run_id, items=items, started_at=started_iso, finished_at=finished_iso,
            request_scope=manual_scope)
        self.state_store.record_run_outcome(
            source_id=VOLUME_COMPONENTS_STATE_KEY, run_id=run_id, finished_at=finished_iso,
            policy_hash=policy.policy_hash, block_reason=None)
        return RunOutcome(
            source_id=policy.source_id, run_id=run_id, status="complete", bundle=written, state=state,
        )

    def run_source(
        self,
        source_id: str,
        *,
        run_id: str,
        started_at: datetime | str | None = None,
        finished_at: datetime | str | None = None,
        allow_disabled: bool = False,
        collect_kwargs: Mapping[str, Any] | None = None,
        clock_start: float | None = None,
    ) -> RunOutcome:
        """``clock_start`` is the monotonic reading at the moment ``finished_at`` names."""
        if run_id.startswith(VOLUME_COMPONENTS_RUN_PREFIX):  # before any request, on success and failure alike
            raise CollectorConfigError(
                f"run_id {run_id!r} is reserved: {VOLUME_COMPONENTS_RUN_PREFIX!r} runs are volume components only")
        started_iso = started_at if isinstance(started_at, str) else utc_iso(started_at)
        finished_iso = finished_at if isinstance(finished_at, str) else utc_iso(finished_at)
        policy, current_state = self._admit_source(source_id, started_iso, allow_disabled=allow_disabled)

        collector = self.build_collector(policy)
        kwargs = dict(collect_kwargs or {})
        kwargs.setdefault("fetched_at", finished_iso)
        if source_id in LISTING_FILTERED_SOURCES and self.warrants_mode == "listed_only":
            # fail closed: raises ListingUnavailable (reason listing_unavailable) when the allowlist is
            # missing or older than 3 trading days; price collection stops, nothing is guessed.
            allowed = self.listing_symbols(finished_iso[:10])
            if allowed is not None:
                kwargs.setdefault("symbols_filter", allowed)

        try:
            items: Sequence[CollectedItem] = collector.collect(**kwargs)
        except FetchBackendUnavailableError as unavailable:
            logger.error("source %s failed: %s", source_id, unavailable)
            self.bundle_writer.write_bundle(
                policy=policy,
                run_id=run_id,
                items=(),
                status="partial",
                paused_reason=None,
                started_at=started_iso,
                finished_at=finished_iso,
                reason="fetch_failed",
            )
            self.bundle_writer.update_host_status(
                source_id=source_id,
                status="partial",
                last_run_at=finished_iso,
                last_run_id=run_id,
                paused_reason=None,
                cadence_seconds=policy.cadence_seconds,
                consecutive_blocks=current_state.consecutive_blocks,
                reason="fetch_failed",
            )
            raise
        except FetchAccessBlockedError as blocked:
            # Retry-After counts from the refusal itself, however long after the run was started.
            refused = finished_iso
            if clock_start is not None:
                refused = (_run_instant(finished_at, "finished_at")
                           + timedelta(seconds=time.monotonic() - clock_start)).isoformat().replace("+00:00", "Z")
            elif finished_at is None:
                refused = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            updated_state = self.state_store.record_run_outcome(
                source_id=source_id,
                run_id=run_id,
                finished_at=refused,
                policy_hash=policy.policy_hash,
                block_reason=blocked.block_reason,
                http_status=blocked.response.http_status,
                retry_after=next((str(v) for k, v in (blocked.response.headers or {}).items()
                                  if k.lower() == "retry-after"), None),
            )
            bundle_status = "paused" if updated_state.paused else "partial"
            paused_reason = updated_state.paused_reason if updated_state.paused else blocked.block_reason
            written = self.bundle_writer.write_bundle(
                policy=policy,
                run_id=run_id,
                items=(),
                status=bundle_status,
                paused_reason=paused_reason,
                started_at=started_iso,
                finished_at=finished_iso,
            )
            self.bundle_writer.update_host_status(
                source_id=source_id,
                status=bundle_status,
                last_run_at=finished_iso,
                last_run_id=run_id,
                paused_reason=paused_reason,
                cadence_seconds=policy.cadence_seconds,
                consecutive_blocks=updated_state.consecutive_blocks,
                retry_at=updated_state.retry_at,
            )
            return RunOutcome(
                source_id=source_id,
                run_id=run_id,
                status=bundle_status,
                bundle=written,
                state=updated_state,
            )
        except FetchBackendUnavailableError:
            raise
        except Exception as parse_exc:  # noqa: BLE001 - a bad payload must still leave a manifest
            logger.error("source %s parse failed: %s", source_id, parse_exc)
            source_url = _first_request_url(collector) or (policy.base_urls[0] if policy.base_urls else None)
            written = self.bundle_writer.write_bundle(
                policy=policy, run_id=run_id, items=(), status="partial", paused_reason=None,
                started_at=started_iso, finished_at=finished_iso,
                reason=(f"parse_failed: {parse_exc}" if isinstance(collector, (TwseIndexBreadthSpider, TaifexVixSpider))
                        else "parse_failed"), source_url=source_url,
            )
            return RunOutcome(source_id=source_id, run_id=run_id, status="partial", bundle=written, state=current_state)

        skipped = _skipped_count(collector)
        route_errors = dict(getattr(collector, "route_errors", None) or {})
        all_routes_failed = bool(getattr(collector, "all_routes_failed", False))
        requests = _request_count(collector)
        reason: str | None = None
        if requests is not None and requests == 0:
            reason = "no_targets"  # nothing was requested, so nothing can be called complete
        elif all_routes_failed:
            reason = _all_routes_failed_reason(route_errors)
        elif requests is not None and not items:
            reason = _zero_item_reason(collector)
        bundle_status = "partial" if reason else "complete"
        if all_routes_failed:
            current_state.last_run_id = run_id
            current_state.last_run_at = finished_iso
            current_state.last_status = "partial"
            self.state_store.save_source_state(current_state)
            updated_state = current_state
        else:
            updated_state = self.state_store.record_run_outcome(
                source_id=source_id,
                run_id=run_id,
                finished_at=finished_iso,
                policy_hash=policy.policy_hash,
                block_reason=None,
            )
        written = self.bundle_writer.write_bundle(
            policy=policy,
            run_id=run_id,
            items=items,
            status=bundle_status,
            paused_reason=None,
            started_at=started_iso,
            finished_at=finished_iso,
            skipped_count=skipped,
            reason=reason,
            skip_unchanged=not route_errors,
        )
        if route_errors:
            manifest_with_errors = dict(written.manifest)
            manifest_with_errors["route_errors"] = dict(route_errors)
            _atomic_write_json(written.manifest_path, manifest_with_errors)
            written = WrittenBundle(
                source_id=written.source_id,
                date=written.date,
                run_id=written.run_id,
                bundle_dir=written.bundle_dir,
                manifest_path=written.manifest_path,
                items_path=written.items_path,
                manifest=manifest_with_errors,
            )
            with self.state_store.transaction():
                for status_path in (self.root_dir / "status.json", self.bundle_writer.bundles_dir / "status.json"):
                    if status_path.is_file():
                        status_payload = json.loads(status_path.read_text(encoding="utf-8"))
                        if isinstance(status_payload.get("sources"), dict) and source_id in status_payload["sources"]:
                            status_payload["sources"][source_id]["route_errors"] = dict(route_errors)
                            _atomic_write_json(status_path, status_payload)
        if isinstance(collector, GdeltRawFeedPoller):
            collector.acknowledge_bundle()
        if isinstance(collector, TaifexVixSpider) and bundle_status == "complete":
            collector.acknowledge_bundle()
        return RunOutcome(
            source_id=source_id,
            run_id=run_id,
            status=bundle_status,
            bundle=written,
            state=updated_state,
            skipped_count=skipped,
        )


def _all_routes_failed_reason(route_errors: Mapping[str, str]) -> str:
    if route_errors and all(str(err).startswith("invalid_xml") for err in route_errors.values()):
        return "parse_failed"
    return "fetch_failed"


def _first_request_url(collector: Any) -> str | None:
    for fetcher in _fetchers(collector):
        for entry in getattr(fetcher, "request_log", ()):
            if entry.get("url"):
                return str(entry["url"])
    return None


def _fetchers(collector: Any) -> list[Any]:
    parts = (collector, *(getattr(collector, n, None) for n in ("arxiv", "openalex", "nber")))
    return [f for f in (getattr(p, "fetcher", None) for p in parts) if f is not None]


def _zero_item_reason(collector: Any) -> str:
    """Why a run that issued requests produced no items.

    fetch_failed: a request errored or returned a non-2xx status.
    no_data_for_date: only when the collector positively confirmed the source has no data (no_data_confirmed).
    parse_zero: every response was fetched OK but nothing could be parsed into items.
    """
    if isinstance(collector, GdeltRawFeedPoller):
        return collector.empty_reason
    for fetcher in _fetchers(collector):
        for entry in getattr(fetcher, "request_log", ()):
            status = entry.get("status")
            if status is None or not 200 <= int(status) < 300:
                return "fetch_failed"
    if getattr(collector, "no_data_confirmed", False):
        return "no_data_for_date"
    return "parse_zero"


def _request_count(collector: Any) -> int | None:
    """Requests issued by a collector (composites sum parts); None when it has no fetcher (local library)."""
    total: int | None = None
    for part in (collector, *(getattr(collector, n, None) for n in ("arxiv", "openalex", "nber"))):
        fetcher = getattr(part, "fetcher", None)
        if fetcher is not None and hasattr(fetcher, "request_count"):
            total = (total or 0) + int(fetcher.request_count)
    return total


def _skipped_count(collector: Any) -> int:
    """Items a parser skipped as malformed/incomplete (composite collectors sum their parts)."""
    total = int(getattr(collector, "skipped_count", 0) or 0)
    for part in ("arxiv", "openalex", "nber"):
        total += int(getattr(getattr(collector, part, None), "skipped_count", 0) or 0)
    return total


class _CompositePaperCollector:
    """Runs arXiv, OpenAlex, and NBER RSSHub pollers under the composite collector-papers source_id."""

    def __init__(
        self,
        *,
        config: CollectorConfig,
        transport: FetchTransport,
        contact_user_agent: str,
        request_gate_dir: Path | None = None,
    ) -> None:
        self.arxiv = ArxivPaperPoller(
            config.get_source("collector-paper-arxiv"),
            transport=transport,
            contact_user_agent=contact_user_agent,
            request_gate_dir=request_gate_dir,
        )
        self.openalex = OpenAlexPaperPoller(
            config.get_source("collector-paper-openalex"),
            transport=transport,
            contact_user_agent=contact_user_agent,
        )
        self.nber = RssHubPaperPoller(
            config.get_source("collector-paper-nber-rss"),
            transport=transport,
            contact_user_agent=contact_user_agent,
        )

    def collect(self, *, fetched_at: datetime | str | None = None) -> list[CollectedItem]:
        results: list[CollectedItem] = []
        results.extend(self.arxiv.collect(fetched_at=fetched_at))
        results.extend(self.openalex.collect(fetched_at=fetched_at))
        results.extend(self.nber.collect(fetched_at=fetched_at))
        return results


# --- Same-day close capture -------------------------------------------------------------------
# The OpenAPI daily feed only publishes a day's rows the next morning, so a timer fires `capture-close`
# every ten minutes from 14:40 to 17:00 Taipei, then every twenty through 23:00.
# A ledger marks completed dates; missing venues retry until the window closes.
# One connection, one request per source, >= the policy ``min_interval_seconds``
# between the two sources.

CLOSE_CAPTURE_SOURCES = (
    "collector-tw-twse-price-history",
    "collector-tw-tpex-price-history",
)
TAIPEI = timezone(timedelta(hours=8))
WINDOW_START = dtime(14, 40)
WINDOW_END = dtime(23, 0)
FINAL_TICK_GRACE_END = dtime(23, 5)
LATE_RETRY_START = dtime(17, 0)
CLOSE_LEDGER_LIMIT = 400


@dataclass
class CloseCaptureResult:
    trade_date: str
    state: str  # outside_window | not_trading_day | attempted
    sources: dict[str, str] = field(default_factory=dict)

    @property
    def retry_needed(self) -> bool:
        settled = {"captured", "already_captured", "disabled", "gave_up", "not_configured"}
        return any(v not in settled for v in self.sources.values())

    def to_dict(self) -> dict[str, Any]:
        return {"trade_date": self.trade_date, "state": self.state, "sources": dict(self.sources)}


def _listing_unavailable_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = []
    try:
        from services.source_ingestion.security_listing import ListingUnavailable

        types.append(ListingUnavailable)
    except Exception:  # noqa: BLE001
        pass
    try:
        cls = load_security_listing_module().ListingUnavailable
        if cls not in types:
            types.append(cls)
    except Exception:  # noqa: BLE001
        pass
    return tuple(types)


def _ledger_path(root: Path, source_id: str) -> Path:
    return root / "state" / "same-day-close" / f"{source_id}.json"


def _load(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8")).get("completed", {})) if path.is_file() else {}


def _mark(path: Path, trade_date: str, run_id: str) -> None:
    done = _load(path)
    done[trade_date] = {"run_id": run_id}
    done = {day: done[day] for day in sorted(done)[-CLOSE_LEDGER_LIMIT:]}
    _atomic_write_json(path, {"completed": done})


def capture_same_day_close(
    runner: CollectorRunner,
    *,
    now: datetime,
    sources: Iterable[str] = CLOSE_CAPTURE_SOURCES,
    holidays: Iterable[str] = TW_EXCHANGE_HOLIDAYS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> CloseCaptureResult:
    clock_start = time.monotonic() if runner.tick_clock_start is None else runner.tick_clock_start
    local = now.astimezone(TAIPEI)
    trade_date = local.date().isoformat()
    clock = dtime(local.hour, local.minute)
    if local.weekday() >= 5 or trade_date in set(holidays):
        return CloseCaptureResult(trade_date, "not_trading_day")
    if not WINDOW_START <= clock < FINAL_TICK_GRACE_END:
        return CloseCaptureResult(trade_date, "outside_window")

    final_tick = clock >= WINDOW_END
    result = CloseCaptureResult(trade_date, "attempted")
    requested = False
    listing_exc_types = _listing_unavailable_types()
    for source_id in sources:
        ledger = _ledger_path(runner.root_dir, source_id)
        previous = runner.state_store.close_capture_state(source_id, trade_date)

        def publish(state: str, reason: str | None, *, attempted: bool = False) -> None:
            snapshot = dict(previous)
            snapshot.update(trade_date=trade_date, state=state, last_reason=reason)
            snapshot.setdefault("attempt_count", 0)
            snapshot.setdefault("first_failure_at", None)
            if attempted:
                snapshot["attempt_count"] += 1
                snapshot["last_attempt_at"] = utc_iso(now)
                if state != "captured" and not snapshot["first_failure_at"]:
                    snapshot["first_failure_at"] = utc_iso(now)
            if runner.state_store.record_close_capture(source_id, snapshot):
                # Reuse existing status publication, retaining ordinary source outcome fields.
                runner.bundle_writer.publish_close_capture(now=utc_iso(now))

        if trade_date in _load(ledger):
            result.sources[source_id] = "already_captured"
            publish("captured", None)
            continue
        # A tick older than the stored day sends nothing: it would move the cooldown and host status back.
        if str(runner.state_store.close_capture_status().get(source_id, {}).get("trade_date", "")) > trade_date:
            result.sources[source_id] = "gave_up"
            continue
        late = clock > LATE_RETRY_START
        if late and previous.get("last_attempt_at"):
            # Calendar slots survive systemd/startup jitter while duplicate
            # invocations in the same slot still make no request.
            slot_start = local.replace(minute=local.minute // 20 * 20, second=0, microsecond=0)
            last_attempt = datetime.fromisoformat(previous["last_attempt_at"].replace("Z", "+00:00"))
            if last_attempt >= slot_start:
                result.sources[source_id] = "retry:late_cooldown"
                if final_tick:
                    publish("gave_up", previous.get("last_reason"))
                continue
        run_id = f"close-{trade_date}-{local.strftime('%H%M')}"
        try:
            policy = runner.config.get_source(source_id)
            if policy.enabled:
                interval = float(policy.min_interval_seconds)
                if requested and interval > 0:
                    sleep_fn(interval)
                requested = True
            outcome = runner.run_source(
                source_id, run_id=run_id, started_at=now, finished_at=now,
                collect_kwargs={"dates": [trade_date]}, clock_start=clock_start,
            )
        except SourceDisabledError:
            result.sources[source_id] = "disabled"
            publish("disabled", "source_disabled")
            continue
        except (
            SourcePausedError,
            FetchAccessBlockedError,
            FetchBackendUnavailableError,
            CollectorConfigError,
            *listing_exc_types,
        ) as exc:
            result.sources[source_id] = f"failed:{type(exc).__name__}"
            publish("gave_up" if final_tick else "retrying",
                    result.sources[source_id], attempted=True)
            continue
        if outcome.status == "complete":
            _mark(ledger, trade_date, run_id)
            result.sources[source_id] = "captured"
            publish("captured", None, attempted=True)
        else:
            # Page not published yet / fetch failed: retry through the final 23:00 tick.
            result.sources[source_id] = f"retry:{outcome.bundle.manifest.get('reason') or outcome.status}"
            publish("gave_up" if final_tick else "retrying",
                    result.sources[source_id], attempted=True)
    return result


# --- SOURCE-TW-SUSPENSION-SAME-DAY-COVERAGE-BEFORE-SEARCH-20261203: post-close suspension capture -----
# The 6-hourly `run --source collector-tw-trading-suspension` asks TWTAWU only through
# `latest_published_trading_date`, so before 15:00 Taipei it never names session D and the first
# bundle that covers D was the 20:15 Taipei (12:15Z) run.  The same `capture-close` timer tick that
# fires at 15:00 Taipei now also asks, once per trading day:
#   * TWSE TWTAWU with endDate = D (start 2024-01-01, the shape of the regular request), and
#   * TPEx sprcHis for D's year (the annual query the regular run already makes),
# each as its own bundle so one venue failing never discards the other.  The request is only made
# when the existing publish rule already names D (`latest_published_trading_date(now) == D`), so a
# fetch before the D publish rule never claims D.  Every request goes through the source's
# PolicyEnforcedFetcher (allowed hosts, one connection, shared per-host gate, >= min_interval).
# Hard cap: at most POST_CLOSE_SUSPENSION_MAX_REQUESTS (2) post-close requests per trading day in
# total, failures included (each venue run is exactly one request).  A venue that failed after the
# cap is reached is not retried; the regular 6-hourly runs remain the fallback.
# State: the existing close-capture state store entry for the source (`record_close_capture`) and
# the existing `publish_close_capture` status writer -- no separate ledger file.

POST_CLOSE_SUSPENSION_SOURCE = "collector-tw-trading-suspension"
POST_CLOSE_SUSPENSION_START = dtime(15, 0)
POST_CLOSE_SUSPENSION_TWSE_START_DATE = "2024-01-01"
POST_CLOSE_SUSPENSION_MAX_REQUESTS = 2
POST_CLOSE_SUSPENSION_VENUES = ("TWSE", "TPEX")


def post_close_suspension_collect_kwargs(venue: str, trade_date: str) -> dict[str, Any]:
    """The exact request of the post-close capture for one venue (TWTAWU endDate = D; sprcHis year of D)."""
    if venue == "TWSE":
        return {"venues": ("TWSE",), "start_date": POST_CLOSE_SUSPENSION_TWSE_START_DATE, "end_date": trade_date}
    if venue == "TPEX":
        return {"venues": ("TPEX",), "years": (int(trade_date[:4]),)}
    raise CollectorConfigError(f"unknown post-close suspension venue {venue!r}")


def capture_post_close_suspension(
    runner: CollectorRunner,
    *,
    now: datetime,
    holidays: Iterable[str] = TW_EXCHANGE_HOLIDAYS,
    sleep_fn: Callable[[float], None] = time.sleep,
    after_requests: bool = False,
) -> CloseCaptureResult:
    """Fetch session D's official suspension lists once after the 15:00 Taipei publish rule."""
    clock_start = time.monotonic() if runner.tick_clock_start is None else runner.tick_clock_start
    local = now.astimezone(TAIPEI)
    trade_date = local.date().isoformat()
    clock = dtime(local.hour, local.minute)
    holiday_set = set(holidays)
    if local.weekday() >= 5 or trade_date in holiday_set:
        return CloseCaptureResult(trade_date, "not_trading_day")
    if not POST_CLOSE_SUSPENSION_START <= clock < FINAL_TICK_GRACE_END:
        return CloseCaptureResult(trade_date, "outside_window")
    # Coverage rule unchanged: D is requested only once the existing publish rule names D.
    if latest_published_trading_date(utc_iso(now), holidays=holiday_set) != trade_date:
        return CloseCaptureResult(trade_date, "outside_window")

    result = CloseCaptureResult(trade_date, "attempted")
    newest = runner.state_store.close_capture_status().get(POST_CLOSE_SUSPENSION_SOURCE, {}).get("trade_date", "")
    if str(newest) > trade_date:  # a stale tick could not count its requests against the day's cap
        result.sources = {f"{POST_CLOSE_SUSPENSION_SOURCE}:{v}": "gave_up" for v in POST_CLOSE_SUSPENSION_VENUES}
        return result
    snapshot = runner.state_store.close_capture_state(POST_CLOSE_SUSPENSION_SOURCE, trade_date)
    snapshot.update(trade_date=trade_date)
    snapshot.setdefault("attempt_count", 0)
    snapshot.setdefault("first_failure_at", None)
    venues = dict(snapshot.get("venues") or {})
    changed = False
    requested = after_requests
    listing_exc_types = _listing_unavailable_types()
    for venue in POST_CLOSE_SUSPENSION_VENUES:
        key = f"{POST_CLOSE_SUSPENSION_SOURCE}:{venue}"
        if venues.get(venue) == "captured":
            result.sources[key] = "already_captured"
            continue
        if int(snapshot["attempt_count"]) >= POST_CLOSE_SUSPENSION_MAX_REQUESTS:
            # Total daily cap reached (failures included); the 6-hourly runs stay the fallback.
            result.sources[key] = "gave_up"
            if venues.get(venue) != "gave_up":
                venues[venue] = "gave_up"
                changed = True
            continue
        run_id = f"postclose-{venue.lower()}-{trade_date}-{local.strftime('%H%M')}"
        try:
            policy = runner.config.get_source(POST_CLOSE_SUSPENSION_SOURCE)
            if not policy.enabled:
                raise SourceDisabledError(POST_CLOSE_SUSPENSION_SOURCE)
            interval = float(policy.min_interval_seconds)
            if requested and interval > 0:
                sleep_fn(interval)
            requested = True
            # Counted and persisted before the request so a crash or unhandled exception can never exceed the cap.
            snapshot["attempt_count"] = int(snapshot["attempt_count"]) + 1
            snapshot["last_attempt_at"] = utc_iso(now)
            snapshot["venues"] = dict(venues)
            runner.state_store.record_close_capture(POST_CLOSE_SUSPENSION_SOURCE, snapshot)
            changed = True
            outcome = runner.run_source(
                POST_CLOSE_SUSPENSION_SOURCE, run_id=run_id, started_at=now, finished_at=now,
                collect_kwargs=post_close_suspension_collect_kwargs(venue, trade_date),
                clock_start=clock_start,
            )
        except SourceDisabledError:
            result.sources[key] = "disabled"
            continue
        except (
            SourcePausedError,
            FetchAccessBlockedError,
            FetchBackendUnavailableError,
            CollectorConfigError,
            *listing_exc_types,
        ) as exc:
            result.sources[key] = f"failed:{type(exc).__name__}"
            changed = True
        else:
            if outcome.status == "complete":
                result.sources[key] = "captured"
                snapshot.setdefault("captured_run_ids", {})
                snapshot["captured_run_ids"] = {**snapshot["captured_run_ids"], venue: run_id}
            else:
                result.sources[key] = f"retry:{outcome.bundle.manifest.get('reason') or outcome.status}"
        venues[venue] = "captured" if result.sources[key] == "captured" else result.sources[key]
        if result.sources[key] != "captured":
            snapshot["first_failure_at"] = snapshot["first_failure_at"] or utc_iso(now)
            snapshot["last_reason"] = result.sources[key]
        # Persist after every request so the outcome survives a crash between venues.
        snapshot["venues"] = dict(venues)
        runner.state_store.record_close_capture(POST_CLOSE_SUSPENSION_SOURCE, snapshot)
    if changed:
        snapshot["venues"] = dict(venues)
        done = all(v == "captured" for v in venues.values()) and len(venues) == len(POST_CLOSE_SUSPENSION_VENUES)
        snapshot["state"] = "captured" if done else (
            "gave_up" if int(snapshot["attempt_count"]) >= POST_CLOSE_SUSPENSION_MAX_REQUESTS else "retrying")
        runner.state_store.record_close_capture(POST_CLOSE_SUSPENSION_SOURCE, snapshot)
        # Reuse the existing close-capture status publication (no new writer).
        runner.bundle_writer.publish_close_capture(now=utc_iso(now))
    return result


# --- Daily volume components (INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-6) ---------------
# The same `capture-close` timer tick runs `run_volume_components` for the listed symbols, once per
# trading day. Block trading closes at 17:00 Taipei, so nothing is requested before 18:00.
VOLUME_COMPONENTS_START = dtime(18, 0)
VOLUME_COMPONENTS_MAX_ATTEMPTS = 6  # per trading day, 4 requests each at most
VOLUME_COMPONENTS_SYMBOLS_FILE = Path("state") / "volume-component-symbols.txt"
VOLUME_COMPONENTS_SYMBOLS_MAX_BYTES = 16 * 1024
VOLUME_COMPONENTS_LEDGER = "volume-components"
_SYMBOL_RE = re.compile(r"[0-9A-Z]{4,6}")
_TWSE_VOLUME_VENUES = frozenset({"TW", "TWSE"})
_NON_TWSE_VOLUME_VENUES = frozenset({"TWO", "TPEX"})


def parse_volume_component_symbols(tokens: Iterable[str]) -> tuple[list[str], str | None]:
    """Validate and filter tokens to unique bare TWSE codes.

    Bare codes and ``.TW``/``.TWSE`` are kept. ``.TWO``/``.TPEX`` are valid non-TWSE entries and
    are skipped so TWSE reports are never fetched for them. Empty suffixes (e.g. ``2330.``) and
    unknown or malformed entries return ``([], 'invalid_symbol_list')``.
    """
    codes: list[str] = []
    for raw in tokens:
        token = str(raw).strip().upper()
        if not token:
            continue
        code, sep, venue = token.partition(".")
        if not _SYMBOL_RE.fullmatch(code):
            return [], "invalid_symbol_list"
        if sep:
            if not venue:
                return [], "invalid_symbol_list"
            if venue in _TWSE_VOLUME_VENUES:
                codes.append(code)
            elif venue in _NON_TWSE_VOLUME_VENUES:
                continue
            else:
                return [], "invalid_symbol_list"
        else:
            codes.append(code)
    codes = list(dict.fromkeys(codes))
    return codes, None if codes else "no_symbol_list"


def load_volume_component_symbols(root: Path) -> tuple[list[str], str | None]:
    """(symbols, problem) from the host's list: comma or whitespace separated.

    The first 200 distinct entries of any venue are the capture range, as the 1-minute capture and
    the Pantheon filter count it; the TWSE symbols among them are returned.
    """
    path = root / VOLUME_COMPONENTS_SYMBOLS_FILE
    try:
        with path.open("rb") as handle:
            data = handle.read(VOLUME_COMPONENTS_SYMBOLS_MAX_BYTES + 1)
        text = data.decode("utf-8")
    except FileNotFoundError:
        return [], "no_symbol_list"
    except (OSError, UnicodeDecodeError):
        return [], "invalid_symbol_list"
    if len(data) > VOLUME_COMPONENTS_SYMBOLS_MAX_BYTES:
        return [], "invalid_symbol_list"
    tokens = list(dict.fromkeys(token for token in re.split(r"[\s,]+", text.strip()) if token))
    if parse_volume_component_symbols(tokens)[1] == "invalid_symbol_list":
        return [], "invalid_symbol_list"  # anywhere in the list, as the Pantheon filter judges it
    return parse_volume_component_symbols(tokens[:VOLUME_COMPONENTS_MAX_SYMBOLS])


def _verify_daily_component_bundle(
    bundle_dir: Path, run_id: str, trade_date: str, *, index_path: Path | None = None
) -> dict[str, Any]:
    """The manifest, when the stored bundle is this day's complete run: every row present and equal to its raw."""
    return verify_component_bundle_directory(
        bundle_dir,
        expected_source_id=VOLUME_COMPONENTS_SOURCE,
        expected_run_id=run_id,
        expected_trade_date=trade_date,
        index_path=index_path,
    )


def _is_unfinished_manual_bundle(bundle_dir: Path, indexed: set[tuple[str, str]]) -> bool:
    return (
        bundle_dir.is_dir()
        and _DAILY_VOLUME_COMPONENTS_RUN_ID_RE.fullmatch(bundle_dir.name) is None
        and (bundle_dir / "manifest.json").is_file()
        and ((bundle_dir / PUBLISHING_MARKER).is_file() or (bundle_dir.parent.name, bundle_dir.name) not in indexed)
    )


def _validate_volume_components_state(runner: CollectorRunner) -> None:
    """Validate collector-state.json entries read-only before any recovery, index, or disk mutation."""
    with runner.state_store.transaction():
        runner.state_store.peek_source_state(VOLUME_COMPONENTS_SOURCE)
        runner.state_store.peek_source_state(VOLUME_COMPONENTS_STATE_KEY)
        runner.state_store.validate_quota_state(VOLUME_COMPONENTS_STATE_KEY)


def _manual_bundle_matches_request_scope(
    bundle_dir: Path,
    manifest: Mapping[str, Any],
    *,
    expected_dates: Sequence[str],
    expected_symbols: Sequence[str],
) -> bool:
    """True only when a stored manual bundle proves it matches the retried dates and symbols."""
    scope = manifest.get("request_scope")
    if not isinstance(scope, Mapping):
        return False
    raw_dates = scope.get("dates")
    raw_symbols = scope.get("symbols")
    if not isinstance(raw_dates, list) or not isinstance(raw_symbols, list):
        return False
    if not all(isinstance(d, str) and bool(d) for d in raw_dates):
        return False
    if not all(isinstance(s, str) and bool(s) for s in raw_symbols):
        return False
    try:
        from datetime import date as _date

        if not all(_date.fromisoformat(d).isoformat() == d for d in raw_dates):
            return False
    except ValueError:
        return False
    expected_dates_sorted = sorted(set(expected_dates))
    expected_symbols_sorted = sorted(set(expected_symbols))
    if sorted(set(raw_dates)) != expected_dates_sorted or sorted(set(raw_symbols)) != expected_symbols_sorted:
        return False
    allowed_dates = set(expected_dates_sorted)
    allowed_symbols = set(expected_symbols_sorted)
    try:
        lines = (bundle_dir / "items.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return False
        if not isinstance(row, Mapping):
            return False
        if row.get("trade_date") not in allowed_dates or row.get("symbol") not in allowed_symbols:
            return False
    return True


def _finish_verified_volume_bundle(
    runner: CollectorRunner, run_id: str, *, expected_trade_date: str | None
) -> WrittenBundle | None:
    """Verify and finish indexing an existing component bundle without a request.

    The caller holds the publish lock. A damaged bundle raises and is left as evidence.
    """
    index_path = runner.bundle_writer.bundles_dir / "index.json"
    candidates = [
        p for p in sorted((runner.bundle_writer.bundles_dir / VOLUME_COMPONENTS_SOURCE).glob(f"*/{glob.escape(run_id)}"))
        if p.is_dir()
    ]
    if len(candidates) > 1:
        raise BundleIntegrityError(f"multiple volume component bundle directories for {run_id}")
    if not candidates:
        return None
    bundle_dir = candidates[0]
    manifest = verify_component_bundle_directory(
        bundle_dir,
        expected_source_id=VOLUME_COMPONENTS_SOURCE,
        expected_run_id=run_id,
        expected_trade_date=expected_trade_date,
        index_path=index_path,
        allow_publishing=True,
    )
    finished_dt = _parse_manifest_utc(manifest["finished_at"], "finished_at")
    with runner.state_store.transaction():
        # Validate state read-only BEFORE updating index.json or removing .publishing.
        runner.state_store.peek_source_state(VOLUME_COMPONENTS_SOURCE)
        state = runner.state_store.peek_source_state(VOLUME_COMPONENTS_STATE_KEY)
        runner.state_store.validate_quota_state(VOLUME_COMPONENTS_STATE_KEY)
        runner.bundle_writer._update_index(
            source_id=VOLUME_COMPONENTS_SOURCE, date_str=bundle_dir.parent.name, run_id=run_id,
            finished_at=manifest["finished_at"], status=manifest["status"],
            bundle_sha256=manifest["bundle_sha256"],
        )
        (bundle_dir / PUBLISHING_MARKER).unlink(missing_ok=True)
        # Never clear a newer refusal, pause, or outcome recorded at/after this publish.
        if (
            not state.paused
            and (not state.last_run_at or _utc(state.last_run_at) < finished_dt)
            and (not state.last_blocked_at or _utc(state.last_blocked_at) < finished_dt)
            and (state.consecutive_blocks == 0 or bool(state.last_blocked_at or state.last_run_at))
        ):
            runner.state_store.record_run_outcome(
                source_id=VOLUME_COMPONENTS_STATE_KEY, run_id=run_id, finished_at=manifest["finished_at"],
                policy_hash=manifest["fetch_policy_hash"], block_reason=None)
    return WrittenBundle(
        source_id=VOLUME_COMPONENTS_SOURCE,
        date=bundle_dir.parent.name,
        run_id=run_id,
        bundle_dir=bundle_dir,
        manifest_path=bundle_dir / "manifest.json",
        items_path=bundle_dir / "items.jsonl",
        manifest=manifest,
    )


def _recover_volume_bundle(runner: CollectorRunner, run_id: str, trade_date: str) -> bool:
    """Finish an interrupted publish without a request. True when a verified bundle of this run exists.

    The caller holds the publish lock. A damaged published bundle raises and is left as evidence.
    """
    _validate_volume_components_state(runner)
    _remove_unpublished_component_bundles(runner.root_dir)
    return _finish_verified_volume_bundle(runner, run_id, expected_trade_date=trade_date) is not None


def _recover_unfinished_manual_volume_bundles(runner: CollectorRunner) -> list[WrittenBundle]:
    """Index verified unfinished manual component bundles without refetching or marking the daily ledger."""
    _validate_volume_components_state(runner)
    _remove_unpublished_component_bundles(runner.root_dir)
    indexed = _indexed_component_runs(runner.root_dir) or set()
    recovered: list[WrittenBundle] = []
    source_dir = runner.bundle_writer.bundles_dir / VOLUME_COMPONENTS_SOURCE
    for bundle_dir in sorted(source_dir.glob(f"*/{VOLUME_COMPONENTS_RUN_PREFIX}*")):
        if not _is_unfinished_manual_bundle(bundle_dir, indexed):
            continue
        try:
            finished = _finish_verified_volume_bundle(runner, bundle_dir.name, expected_trade_date=None)
            if finished is not None:
                recovered.append(finished)
                indexed.add((finished.date, finished.run_id))
        except (OSError, BundleIntegrityError) as exc:
            logger.error("unfinished manual volume components bundle not recovered: %s: %s", bundle_dir, exc)
    return recovered


def _recover_earlier_volume_bundles(runner: CollectorRunner, trade_date: str) -> None:
    """Index earlier days' complete bundles whose publish was cut off with no later tick that day."""
    _validate_volume_components_state(runner)
    indexed = _indexed_component_runs(runner.root_dir) or set()
    source_dir = runner.bundle_writer.bundles_dir / VOLUME_COMPONENTS_SOURCE
    for bundle_dir in sorted(source_dir.glob(f"*/{VOLUME_COMPONENTS_RUN_PREFIX}????-??-??")):
        day = bundle_dir.name.removeprefix(VOLUME_COMPONENTS_RUN_PREFIX)
        has_publishing = (bundle_dir / PUBLISHING_MARKER).is_file()
        if day >= trade_date or (not has_publishing and (bundle_dir.parent.name, bundle_dir.name) in indexed):
            continue
        try:
            if (bundle_dir / "manifest.json").is_file() and _recover_volume_bundle(runner, bundle_dir.name, day):
                _mark(_ledger_path(runner.root_dir, VOLUME_COMPONENTS_LEDGER), day, bundle_dir.name)
        except (OSError, BundleIntegrityError) as exc:  # kept as it is; today's run goes on
            logger.error("earlier volume components bundle not recovered: %s: %s", bundle_dir, exc)


def capture_volume_components(
    runner: CollectorRunner,
    *,
    now: datetime,
    holidays: Iterable[str] = TW_EXCHANGE_HOLIDAYS,
    clock_start: float | None = None,
) -> CloseCaptureResult:
    """Publish trading day D's volume components at most once, retrying on later ticks."""
    clock_start = time.monotonic() if clock_start is None else clock_start
    local = now.astimezone(TAIPEI)
    trade_date = local.date().isoformat()
    clock = dtime(local.hour, local.minute)
    if local.weekday() >= 5 or trade_date in set(holidays):
        return CloseCaptureResult(trade_date, "not_trading_day")
    if not VOLUME_COMPONENTS_START <= clock < FINAL_TICK_GRACE_END:
        return CloseCaptureResult(trade_date, "outside_window")

    result = CloseCaptureResult(trade_date, "attempted")
    try:
        # Decision, reservation, request, publish, refusal and accounting are one critical section.
        with _volume_components_lock(runner.root_dir):
            _capture_volume_components_locked(runner, result, now=now, clock_start=clock_start)
    except VolumeComponentsBusyError:
        result.sources[VOLUME_COMPONENTS_STATE_KEY] = "retry:busy"
    except CollectorStateError as exc:
        logger.error("volume components for %s refused: %s", trade_date, exc)
        result.sources[VOLUME_COMPONENTS_STATE_KEY] = "failed:CollectorStateError"
    return result


def _capture_volume_components_locked(
    runner: CollectorRunner, result: CloseCaptureResult, *, now: datetime, clock_start: float
) -> None:
    local = now.astimezone(TAIPEI)
    trade_date = result.trade_date
    clock = dtime(local.hour, local.minute)
    key = VOLUME_COMPONENTS_STATE_KEY
    ledger = _ledger_path(runner.root_dir, VOLUME_COMPONENTS_LEDGER)
    snapshot = runner.state_store.close_capture_state(key, trade_date)
    snapshot.update(trade_date=trade_date)
    snapshot.setdefault("attempt_count", 0)
    snapshot.setdefault("first_failure_at", None)

    def publish(state: str, reason: str | None) -> None:
        snapshot.update(state=state, last_reason=reason)
        if state != "captured" and not snapshot["first_failure_at"]:
            snapshot["first_failure_at"] = utc_iso(now)
        if runner.state_store.record_close_capture(key, snapshot):
            runner.bundle_writer.publish_close_capture(now=utc_iso(now))

    def done(outcome: str, state: str, reason: str | None) -> None:
        result.sources[key] = outcome
        publish(state, reason)

    def count_attempt() -> None:
        # Counted and persisted before the request so a crash can never exceed the daily cap.
        snapshot["attempt_count"] = int(snapshot["attempt_count"]) + 1
        snapshot["last_attempt_at"] = utc_iso(now)
        runner.state_store.record_close_capture(key, snapshot)

    _validate_volume_components_state(runner)
    try:
        _volume_components_bundle_dirs(runner.root_dir)  # recovery writes, so it needs a complete listing too
    except VolumeComponentsCapacityError as exc:
        if trade_date in _load(ledger):
            return done("already_captured", "captured", None)
        logger.warning("volume components for %s failed: %s", trade_date, exc)
        reason = f"failed:{type(exc).__name__}"
        return done(reason, "gave_up" if clock >= WINDOW_END else "retrying", reason)
    _recover_unfinished_manual_volume_bundles(runner)
    _recover_earlier_volume_bundles(runner, trade_date)
    if trade_date in _load(ledger):
        return done("already_captured", "captured", None)

    final_tick = clock >= WINDOW_END
    run_id = f"{VOLUME_COMPONENTS_RUN_PREFIX}{trade_date}"
    try:
        # Recovery needs no request, so it runs before a day that gave up (or used every attempt) stops.
        if _recover_volume_bundle(runner, run_id, trade_date):
            _mark(ledger, trade_date, run_id)
            return done("captured", "captured", None)
        # A tick older than the stored day sends nothing: its attempts could no longer be counted.
        newest = runner.state_store.close_capture_status().get(key, {}).get("trade_date", "")
        if snapshot.get("state") == "gave_up" or str(newest) > trade_date:
            result.sources[key] = "gave_up"
            return
        symbols, problem = load_volume_component_symbols(runner.root_dir)
        if problem == "no_symbol_list":
            return done("not_configured", "not_configured", problem)
        if problem:
            return done(f"failed:{problem}", "gave_up" if final_tick else "retrying", problem)
        if snapshot.get("last_attempt_at"):
            slot_start = local.replace(minute=local.minute // 20 * 20, second=0, microsecond=0)
            if datetime.fromisoformat(snapshot["last_attempt_at"].replace("Z", "+00:00")) >= slot_start:
                result.sources[key] = "retry:cooldown"
                return
        if int(snapshot["attempt_count"]) >= VOLUME_COMPONENTS_MAX_ATTEMPTS:
            return done("gave_up", "gave_up", snapshot.get("last_reason"))
        runner._run_volume_components_locked(
            run_id=run_id, dates=[trade_date], symbols_filter=symbols, started_at=now, finished_at=now,
            clock_start=clock_start, on_request=count_attempt)
    except SourceDisabledError:
        return done("disabled", "disabled", "source_disabled")
    except CollectorStateError:
        raise
    except FetchAccessBlockedError as blocked:
        # A refusal is never retried the same day; two in a row (or a 429) pause later days too.
        return done("gave_up", "gave_up", blocked.block_reason)
    except Exception as exc:  # noqa: BLE001 - nothing was published; the price capture result must survive
        logger.warning("volume components for %s failed: %s", trade_date, exc)
        reason = f"failed:{type(exc).__name__}"
        if isinstance(exc, (SourcePausedError, VolumeComponentsCapacityError, BundleIntegrityError)):
            return done(reason, "gave_up" if final_tick else "retrying", reason)
        final = final_tick or int(snapshot["attempt_count"]) >= VOLUME_COMPONENTS_MAX_ATTEMPTS
        return done(reason, "gave_up" if final else "retrying", reason)
    _mark(ledger, trade_date, run_id)
    done("captured", "captured", None)
