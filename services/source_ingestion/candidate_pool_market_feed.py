"""Source builder for ``candidate_pool_market.v1`` (scope ``all_governed_tw``).

Reads the governed normalized partitions that the Source writer already stores
(``<root>/normalized/<dataset>/date=*/<run>.jsonl[.gz]``) through the existing
storage reader, and returns the whole-market input a screened pool member needs:
dated daily bars (``available_time``, ``suspended``, ``traded_value``), the
trading calendar and the catalogued point-in-time observations the rule declares.

Nothing is imputed.  A bar without a volume carries no ``suspended`` flag and a
bar without a TWD value carries no ``traded_value``; the screen then excludes the
symbol with its own recorded reason.  A missing dataset or catalogued field is
``CandidatePoolMarketNeedsData`` naming the dataset.

The work is bounded per completed daily bar: results are memoised on the
partition signature (file count, size, newest mtime) so a 60 second tick re-reads
nothing until a new partition lands.

The per-symbol institutional-flow datasets hold the whole market every day, so they are served only for
declared ``symbols`` (at most ``MAX_FLOW_SYMBOLS``) and only over the newest ``MAX_BARS_PER_SYMBOL`` sessions.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .market_data_storage import (
    SURVIVORSHIP_AUX_KEYED_DATASETS,
    _iter_normalized_rows,
    _slug,
    daily_price_reader_mode,
    normalized_dataset_base,
)
from .survivorship_attestation import ALL_MARKET_BUNDLES, HOLIDAY_DATASET, SUSPENSION_DATASET, attest_survivorship

SCHEMA_VERSION = "candidate_pool_market.v1"
SCOPE = "all_governed_tw"
DAILY_BAR_DATASET = "tw_price_daily"
_FUNDAMENTALS = frozenset({"tw_monthly_revenue", "tw_quarterly_statements"})
_FLOW_DATASETS = frozenset({"tw_institutional_flows", "tpex_institutional_flows"})
MAX_BARS_PER_SYMBOL = 504
MAX_FLOW_SYMBOLS = 60

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_CACHE_LIMIT = 8
# Flow series only (never the bars), keyed by symbols and window. The bound is on the stored values because their
# number per request varies (fields, revisions): four full requests of 60 symbols x 504 sessions x 3 fields.
_FLOW_CACHE: dict[tuple[Any, ...], dict[tuple[str, str], dict[str, list[dict[str, Any]]]]] = {}
_FLOW_CACHE_MAX_VALUES = 4 * MAX_FLOW_SYMBOLS * MAX_BARS_PER_SYMBOL * 3


class CandidatePoolMarketNeedsData(RuntimeError):
    """A governed dataset (or field) the rule declares is not stored."""

    def __init__(self, dataset: str, detail: str) -> None:
        super().__init__(detail)
        self.dataset = dataset
        self.detail = detail


class CandidatePoolMarketSymbolsError(ValueError):
    """The requested ``symbols`` are malformed or more than the per-symbol flow bound."""


def _aux_keyed_manifest_paths(root: Path, dataset: str) -> list[Path]:
    mdir = Path(root) / "keyed" / _slug(dataset) / "_manifest"
    return sorted(mdir.glob("date=*.json")) if mdir.is_dir() else []


def _aux_uses_keyed(root: Path, dataset: str) -> bool:
    slug = _slug(dataset)
    return slug in SURVIVORSHIP_AUX_KEYED_DATASETS and bool(_aux_keyed_manifest_paths(root, slug))


def _run_file_partitions(root: Path, dataset: str) -> list[Path]:
    base = Path(root) / "normalized" / _slug(dataset)
    return sorted(base.glob("date=*/*.jsonl*")) if base.is_dir() else []


def _storage_dataset(dataset: str) -> str:
    if dataset in _FUNDAMENTALS or dataset in _FLOW_DATASETS:
        from .feature_catalogue import get_dataset_spec

        return get_dataset_spec(dataset).normalized_dataset
    return dataset


def _partitions(root: Path, dataset: str) -> list[Path]:
    slug = _slug(_storage_dataset(dataset))
    if _aux_uses_keyed(root, slug):
        base = Path(root) / "keyed" / slug
        return sorted(base.glob("date=*/part-*.jsonl.gz")) if base.is_dir() else []
    base = normalized_dataset_base(root, slug)
    return sorted(base.glob("date=*/*.jsonl*")) if base.is_dir() else []


def _aux_dataset_signature(root: Path, dataset: str) -> tuple[str, tuple[int, int, int], tuple[int, int, int]]:
    slug = _slug(dataset)
    if _aux_uses_keyed(root, slug):
        return ("keyed", _signature(_aux_keyed_manifest_paths(root, slug)), _signature(_partitions(root, slug)))
    return ("run_files", (0, 0, 0), _signature(_partitions(root, slug)))


def _signature(paths: Sequence[Path]) -> tuple[int, int, int]:
    count = size = newest = 0
    for path in paths:
        stat = path.stat()
        count += 1
        size += stat.st_size
        newest = max(newest, stat.st_mtime_ns)
    return count, size, newest


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and abs(value) != float("inf") else None


def _canonical(symbol: Any) -> str | None:
    from services.registry.candidate_pool import canonical_symbol

    try:
        return canonical_symbol(str(symbol))
    except Exception:  # noqa: BLE001 - non-equity rows are simply not in the screen universe
        return None


def _bar(meta: Mapping[str, Any], nrow: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    symbol = _canonical(nrow.get("symbol_canonical") or meta.get("symbol_canonical") or nrow.get("symbol"))
    event = str(nrow.get("date") or meta.get("event_time") or "")[:10]
    available = nrow.get("available_time") or meta.get("available_time")
    close = _number(nrow.get("close"))
    if symbol is None or len(event) != 10 or not available or close is None or close <= 0:
        return None
    bar: dict[str, Any] = {"event_time": f"{event}T13:30:00+08:00", "available_time": str(available), "close": close}
    for field in ("open", "high", "low", "volume"):
        value = _number(nrow.get(field))
        if value is not None:
            bar[field] = value
    volume = bar.get("volume")
    if volume is not None:
        bar["suspended"] = volume <= 0
    value = _number(nrow.get("value"))
    if value is None and _number(nrow.get("value_thousands")) is not None:
        value = float(nrow["value_thousands"]) * 1000
    if value is not None:
        bar["traded_value"] = value
    return symbol, bar


_EXCHANGE_VENUE = {"TWSE": "TWSE", "TPEX": "TPEx"}
# The dated all-market official pages the collector price-history spiders read.
_ALL_MARKET_UPSTREAM = {"TWSE": "MI_INDEX", "TPEx": "dailyQuotes"}


def _venue(meta: Mapping[str, Any], nrow: Mapping[str, Any]) -> str:
    return _EXCHANGE_VENUE.get(str(nrow.get("exchange") or meta.get("exchange") or "").upper(), "")


def _capture(meta: Mapping[str, Any], nrow: Mapping[str, Any], *, dataset: str) -> tuple[tuple[str, str], dict[str, Any]] | None:
    """Evidence that a row came from a dated all-market official capture of one venue.

    The identity is the collector bundle that relayed the page (``collector.source_id``) and the upstream
    page it names (``MI_INDEX`` / ``dailyQuotes``); a row from any other source or page is not a capture.
    """
    venue = _venue(meta, nrow)
    collector = meta.get("collector") if isinstance(meta.get("collector"), Mapping) else {}
    endpoint = f"bundle://{collector.get('source_id')}"
    upstream = str(nrow.get("upstream_endpoint") or meta.get("upstream_endpoint") or "")
    session = str(nrow.get("trade_date") or nrow.get("date") or "")[:10]
    if ALL_MARKET_BUNDLES.get(venue) != endpoint or upstream != _ALL_MARKET_UPSTREAM[venue] or len(session) != 10:
        return None
    return (session, venue), {"ref": f"{endpoint}/{dataset}/{session}@{upstream}#{str(collector.get('bundle_sha256') or '')[:12]}"}


def _read_bars(
    paths: Sequence[Path], *, captures_only: bool = False
) -> tuple[dict[str, list[dict[str, Any]]], set[str], dict[tuple[str, str], dict[str, Any]]]:
    """Bars, sessions and the dated all-market captures; a capture also lists the page's non-traded rows.

    A capture whose rows carry the collector's ``trading_status`` keeps the listed securities that have no
    close (suspended / not traded); ``non_traded`` is then the official list for that session and venue.
    An older capture without that field dropped those rows, so it is ``non_traded=None`` (unknown).
    """
    versions: dict[tuple[str, str], dict[str, Any]] = {}
    captures: dict[tuple[str, str], dict[str, Any]] = {}
    for path in paths:
        for row in _iter_normalized_rows(path):
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
            cap = _capture(meta, nrow, dataset=DAILY_BAR_DATASET)
            if cap is not None:
                held = captures.setdefault(*cap)
                if nrow.get("trading_status") in ("traded", "not_traded"):
                    held.setdefault("non_traded", set())
                    if nrow["trading_status"] == "not_traded":
                        held["non_traded"].add(f"{nrow.get('symbol')}.{cap[0][1]}")
            if captures_only:
                continue
            parsed = _bar(meta, nrow)
            if parsed is None:
                continue
            symbol, bar = parsed
            key = (symbol, bar["event_time"])
            held = versions.get(key)
            if held is None or bar["available_time"] >= held["available_time"]:
                versions[key] = bar
    bars: dict[str, list[dict[str, Any]]] = {}
    for (symbol, _), bar in sorted(versions.items()):
        bars.setdefault(symbol, []).append(bar)
    sessions = {event[:10] for (_, event) in versions}
    return {s: rows[-MAX_BARS_PER_SYMBOL:] for s, rows in bars.items()}, sessions, captures


def _daily_bars_signature(root: Path) -> tuple[int, int, int]:
    manifest_dir = root / "daily_bars" / "_manifest"
    return _signature(sorted(manifest_dir.glob("date=*.json")) if manifest_dir.is_dir() else [])


def _daily_bars_digest(root: Path) -> str:
    lines = []
    for path in sorted((root / "daily_bars" / "_manifest").glob("date=*.json")):
        lines.append(f"{path.name[5:-5]}:{json.loads(path.read_text(encoding='utf-8')).get('content_digest')}")
    return hashlib.sha256("|".join(lines).encode()).hexdigest()


def _read_bars_from_daily_bars_with_adjustment(
    root: Path,
) -> tuple[dict[str, list[dict[str, Any]]], set[str], dict[str, Any]]:
    """Bars, sessions, and price_adjustment metadata of the newest ``MAX_BARS_PER_SYMBOL`` stored trade dates
    through DailyBarsReader, split-adjusted via the shared adjustment function anchored at the newest session.
    Fails closed with ``CandidatePoolMarketNeedsData`` when the corporate-action reader fails or times out."""
    from .daily_bars_reader import MAX_RANGE_DAYS, MAX_SYMBOLS, PRICE_COLUMNS, DailyBarsReader
    from .daily_bars_store import DailyBarsError
    from .price_adjustment import PriceAdjustmentError, adjust_daily_bars, read_corporate_actions_for_window

    columns = [*PRICE_COLUMNS, "traded_value", "available_time"]
    reader = DailyBarsReader(root)
    dates = reader.trade_dates()[-min(MAX_BARS_PER_SYMBOL, MAX_RANGE_DAYS):]
    if not dates:
        return {}, set(), {}
    try:
        names = sorted(reader.list_symbols(dates[0], dates[-1]))
        bars: dict[str, list[dict[str, Any]]] = {}
        for i in range(0, len(names), MAX_SYMBOLS):
            for raw_symbol, rows in reader.read_range(names[i:i + MAX_SYMBOLS], dates[0], dates[-1], columns=columns).items():
                symbol = _canonical(raw_symbol)
                if symbol is None:
                    continue
                for row in rows:
                    close = _number(row.get("close"))
                    available = row.get("available_time")
                    if close is None or close <= 0 or available is None:
                        continue
                    bar: dict[str, Any] = {
                        "event_time": f"{row['trade_date']}T13:30:00+08:00",
                        "available_time": available.isoformat().replace("+00:00", "Z"), "close": close,
                    }
                    value = _number(row.get("traded_value"))
                    if value is not None:
                        bar["traded_value"] = value
                    for field in ("open", "high", "low", "volume"):
                        value = _number(row.get(field))
                        if value is not None:
                            bar[field] = value
                    if "volume" in bar:
                        bar["suspended"] = bar["volume"] <= 0
                    bars.setdefault(symbol, []).append(bar)
    except DailyBarsError as exc:
        raise CandidatePoolMarketNeedsData(DAILY_BAR_DATASET, f"daily bars read refused: {exc}") from exc
    for rows in bars.values():
        rows.sort(key=lambda b: b["event_time"])
    trimmed = {s: rows[-MAX_BARS_PER_SYMBOL:] for s, rows in bars.items()}
    sessions = {b["event_time"][:10] for rows in trimmed.values() for b in rows}
    if not trimmed or not sessions:
        return trimmed, sessions, {}
    anchor = max(sessions)
    start_session = min(sessions)
    flat_rows = [{"_symbol": sym, **b} for sym, rows in trimmed.items() for b in rows]
    try:
        ca = read_corporate_actions_for_window(root, sorted(trimmed), start_session, anchor)
        adjusted_list, adjustment = adjust_daily_bars(
            flat_rows, ca["actions"], anchor=anchor, symbol_key="_symbol", date_key="event_time",
        )
    except PriceAdjustmentError as exc:
        raise CandidatePoolMarketNeedsData("tw_corporate_action", f"price adjustment refused: {exc}") from exc
    adjusted_bars: dict[str, list[dict[str, Any]]] = {s: [] for s in trimmed}
    for item in adjusted_list:
        sym = item.pop("_symbol")
        if "volume" in item:
            item["suspended"] = item["volume"] <= 0
        adjusted_bars[sym].append(item)
    return adjusted_bars, sessions, adjustment


def _read_captures_from_daily_bars(
    root: Path,
    sessions: Sequence[str],
    *,
    include_symbols: bool = True,
    symbols: frozenset[str] | None = None,
    use_summaries: bool = True,
    parsed_manifests: Mapping[str, Mapping[str, Any]] | None = None,
    status_paths: Sequence[Path] | None = None,
    status_observations: Sequence[tuple[tuple[str, str], Mapping[str, Any]]] | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """The all-market captures of the sessions from daily bars, in the shape ``_read_bars`` returns them.

    When ``use_summaries`` is true (default), uses each day manifest's digest-bound ``survivorship_evidence``
    summary without opening lineage JSON or status-only Parquet files, while verifying status-only file
    existence and byte size. Any session with a missing or stale summary falls back to per-session lineage
    and status-only Parquet computation (cost is per day, never per window; fail-closed).
    Evidence-only callers set ``include_symbols=False`` to keep known/unknown and refs without materializing code sets.
    ``symbols`` projects only the code sets; every session and venue is still checked."""
    from .daily_bars_reader import DailyBarsReader
    from .daily_bars_store import (
        STATUS_ONLY_KIND,
        DailyBarsCorrupt,
        DailyBarsError,
        valid_day_survivorship_evidence,
    )
    from .security_listing import bare_symbol

    reader = DailyBarsReader(root)
    captures: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        for session in sessions:
            manifest: Mapping[str, Any] | None
            if parsed_manifests is not None and session in parsed_manifests:
                manifest = parsed_manifests[session]
            else:
                try:  # only the committed manifest generation backs a capture: lineage is written before the manifest swap
                    manifest = reader._manifest(session)
                except FileNotFoundError:
                    manifest = None
            lineage_path = root / "lineage" / f"date={session}.json"
            ev = (
                valid_day_survivorship_evidence(manifest, lineage_path=lineage_path)
                if use_summaries
                else None
            )
            if ev is not None:
                # Verify status-only files still exist with expected size (stat only, zero Parquet reads).
                for entry in (manifest or {}).get("files", ()):
                    if entry.get("kind") != STATUS_ONLY_KIND:
                        continue
                    status_path = reader.bars_dir / entry["path"]
                    if not status_path.is_file() or os.path.getsize(status_path) != int(entry["bytes"]):
                        raise DailyBarsCorrupt(
                            f"daily bars file {entry['path']} has a different size than its manifest"
                        )
                for venue, info in ev["captures"].items():
                    cap_entry: dict[str, Any] = {"ref": str(info["ref"])}
                    if info.get("status_known"):
                        if include_symbols:
                            cap_entry["non_traded"] = {
                                sym for sym in info.get("non_traded") or ()
                                if symbols is None or sym in symbols
                            }
                        else:
                            cap_entry["non_traded"] = set()
                    captures[(session, venue)] = cap_entry
                reader._manifest_cache.clear()
                continue

            # Fallback for a single unsummarized/stale session (or explicit use_summaries=False).
            bound = (manifest or {}).get("lineage_captures")
            bound = bound if isinstance(bound, dict) else None
            refs = (manifest or {}).get("lineage_refs")
            if bound is not None:
                runs = {rid: {"captures": caps} for rid, caps in bound.items()}
            else:
                runs = (reader.read_lineage(session).get("runs") or {})
            not_traded = reader.read_not_traded(session)

            def valid(cap: Mapping[str, Any]) -> bool:
                venue = str(cap.get("venue") or "")
                return (venue in _ALL_MARKET_UPSTREAM and ALL_MARKET_BUNDLES.get(venue) == f"bundle://{cap.get('collector_source_id')}"
                        and str(cap.get("upstream_endpoint") or "") == _ALL_MARKET_UPSTREAM[venue])

            # Legacy price-only days can have thousands of row capture IDs but
            # no status rows. They still need the lineage/venue/status checks,
            # but no row-to-capture join. Build that index only when it is used.
            row_venues: dict[tuple[str, str], set[str]] = {}
            prefix_venues: dict[str, list[tuple[str, str]]] = {}
            for run_id in sorted(runs):
                for cap in runs[run_id].get("captures", ()):
                    if not valid(cap) or (bound is None and refs is not None and run_id not in refs):
                        continue
                    if not_traded:
                        ids = [cap.get("row_source_id")] if "row_source_id" in cap or "row_source_ids" not in cap else []
                        ids += list(cap.get("row_source_ids") or ())
                        for sid in ids:
                            row_venues.setdefault((run_id, sid), set()).add(cap["venue"])
                        if cap.get("row_source_prefix"):  # one entry covers every row of the collector
                            prefix_venues.setdefault(run_id, []).append((str(cap["row_source_prefix"]), cap["venue"]))
                    key = (session, cap["venue"])
                    held = captures.get(key)
                    if held is None:
                        held = captures[key] = {"ref": (
                            f"bundle://{cap['collector_source_id']}/{DAILY_BAR_DATASET}/{session}@{cap['upstream_endpoint']}"
                            f"#{str(cap.get('bundle_sha12') or '')[:12]}")}
                    if cap.get("status_known") and "non_traded" not in held:
                        held["non_traded"] = set()
            for row in not_traded:
                venues = set(row_venues.get((row["lineage_ref"], row["source_id"]), ()))
                venues.update(v for p, v in prefix_venues.get(row["lineage_ref"], ()) if str(row["source_id"] or "").startswith(p))
                if len(venues) == 1:  # a row that cannot be tied to one venue's capture is not counted
                    venue = next(iter(venues))
                    non_traded = captures.setdefault((session, venue), {"ref": ""}).setdefault("non_traded", set())
                    symbol = f"{bare_symbol(row['symbol'])}.{venue}"
                    if include_symbols and (symbols is None or symbol in symbols):
                        non_traded.add(symbol)
            # This reader is local to the scan. Retaining every parsed day manifest
            # (including row-to-capture identities) grows with the whole history.
            reader._manifest_cache.clear()
    except DailyBarsError as exc:
        raise CandidatePoolMarketNeedsData(DAILY_BAR_DATASET, f"daily bars read refused: {exc}") from exc
    if status_observations is not None:
        _apply_status_observations(captures, status_observations, include_symbols=include_symbols, symbols=symbols)
    elif status_paths is not None:
        _apply_status_captures(captures, status_paths, include_symbols=include_symbols, symbols=symbols)
    else:
        _apply_status_observations(
            captures,
            _read_status_observations_from_store(root, use_summaries=use_summaries),
            include_symbols=include_symbols,
            symbols=symbols,
        )
    return captures


_HOLIDAY_ENDPOINT = {"TWSE": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?",
                     "TPEx": "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?"}
_SUSPENSION_ENDPOINT = {"TWSE": "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?",
                        "TPEx": "https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?"}

STATUS_CAPTURE_DATASET = "tw_market_status_capture"


def _status_captures(paths: Sequence[Path]):
    """Only normalized observations from the raw-verified all-market connectors."""
    for path in paths:
        for row in _iter_normalized_rows(path):
            meta = row.get("metadata") or {}
            nrow = meta.get("normalized_row") or {}
            cap = _capture(meta, nrow, dataset=STATUS_CAPTURE_DATASET)
            sha = str(nrow.get("response_sha256") or "")
            if (cap and nrow.get("schema_version") == "tw_market_status_capture.v1"
                    and nrow.get("dataset") == STATUS_CAPTURE_DATASET
                    and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)
                    and meta.get("content_hash") == f"sha256:{sha}"
                    and (meta.get("collector") or {}).get("bundle_status") == "complete"):
                yield cap[0], {**nrow, "ref": f"{cap[1]['ref']} response-sha256:{sha}",
                               "fetched_at": meta.get("available_time")}


def _apply_status_observations(
    captures,
    observations: Iterable[tuple[tuple[str, str], Mapping[str, Any]]],
    *,
    include_symbols: bool = True,
    symbols: frozenset[str] | None = None,
) -> None:
    # Status proves no prices. A missing price capture remains missing, owned
    # by the venue-capture repair, even after a successful recollection.
    for key, summary in observations:
        if (key in captures and summary.get("status_known") is True and summary.get("no_data") is False
                and summary.get("row_count", 0) > 0 and isinstance(summary.get("non_traded"), list)):
            # Evidence-only window reads need known/unknown, not a second
            # in-memory copy of every non-traded symbol over two years.
            captures[key]["non_traded"] = ({f"{s}.{key[1]}" for s in summary["non_traded"]
                                              if symbols is None or f"{s}.{key[1]}" in symbols}
                                             if include_symbols else set())
            captures[key]["ref"] += f" + {summary['ref']}"


def _apply_status_captures(
    captures,
    paths,
    *,
    include_symbols: bool = True,
    symbols: frozenset[str] | None = None,
):
    _apply_status_observations(captures, _status_captures(paths), include_symbols=include_symbols, symbols=symbols)


def _official_rows(paths: Sequence[Path], dataset: str, endpoints: Mapping[str, str]):
    """Normalized rows of a governed dataset whose venue and official endpoint agree."""
    for path in paths:
        for row in _iter_normalized_rows(path):
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
            venue = str(nrow.get("venue") or "")
            endpoint = str(nrow.get("api_endpoint") or meta.get("api_endpoint") or "")
            if nrow.get("dataset") == dataset and venue in endpoints and endpoint.startswith(endpoints[venue]):
                yield venue, endpoint, nrow


def _iter_aux_keyed_summaries(
    root: Path,
    dataset: str,
    *,
    use_summaries: bool = True,
    parsed_manifests: Mapping[str, Mapping[str, Any]] | None = None,
) -> Iterable[dict[str, Any]]:
    """Yield per-date survivorship summaries from the keyed store, failing closed per date.

    When a manifest's ``survivorship_summary`` is missing or stale (or ``use_summaries=False``),
    recomputes ONLY that single date's summary from its keyed partition (never scanning the
    whole window or treating an unverified partition as attested).
    """
    from .daily_bars_store import (
        KEYED_DATASETS,
        KeyedDatasetError,
        KeyedDatasetStore,
        build_keyed_survivorship_summary,
        valid_keyed_survivorship_summary,
    )

    store = KeyedDatasetStore(root, KEYED_DATASETS[dataset])
    for mpath in _aux_keyed_manifest_paths(root, dataset):
        part = mpath.name[5:-5]
        if parsed_manifests is not None and part in parsed_manifests:
            manifest: Mapping[str, Any] | None = parsed_manifests[part]
        else:
            manifest = store.read_manifest(part)
        if manifest is None:
            raise KeyedDatasetError(f"{dataset} manifest disappeared for {part}")
        if use_summaries:
            summary = valid_keyed_survivorship_summary(manifest, base_dir=store.base)
            if summary is not None:
                yield summary
                continue
        rows = store.read_partition(manifest).values()
        yield build_keyed_survivorship_summary(dataset, part, manifest, rows, base_dir=store.base)


def _read_status_observations_from_store(
    root: Path,
    *,
    use_summaries: bool = True,
    parsed_manifests: Mapping[str, Mapping[str, Any]] | None = None,
    force_run_files: bool = False,
) -> list[tuple[tuple[str, str], dict[str, Any]]]:
    if not force_run_files and _aux_uses_keyed(root, STATUS_CAPTURE_DATASET):
        out: list[tuple[tuple[str, str], dict[str, Any]]] = []
        for summary in _iter_aux_keyed_summaries(
            root, STATUS_CAPTURE_DATASET, use_summaries=use_summaries, parsed_manifests=parsed_manifests,
        ):
            for obs in summary.get("observations") or ():
                out.append(((str(obs["trade_date"]), str(obs["venue"])), dict(obs)))
        return out
    return list(_status_captures(_run_file_partitions(root, STATUS_CAPTURE_DATASET)))


def _closed_days_from_parts(
    per_day: dict[str, dict[str, str]],
    observations: Iterable[tuple[tuple[str, str], Mapping[str, Any]]],
    *,
    today: str | None = None,
) -> dict[str, dict[str, Any]]:
    # Do not combine a one-venue schedule with a one-venue empty page. The
    # operator's no-session rule requires TWO independent official responses.
    from datetime import datetime, timezone, timedelta

    today = today or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    empty: dict[str, dict[str, str]] = {}
    nonempty: set[str] = set()
    for (day, venue), summary in observations:
        d = date.fromisoformat(day)
        if summary.get("status_known") is True:
            nonempty.add(day)
        try:
            stamp = datetime.fromisoformat(str(summary.get("fetched_at") or "").replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                continue
            observed = stamp.astimezone(timezone(timedelta(hours=8))).date().isoformat()
        except ValueError:
            continue
        if (d.weekday() < 5 and day < today and day < observed
                and summary.get("no_data") is True and summary.get("row_count") == 0):
            empty.setdefault(day, {})[venue] = summary["ref"]
    for day, refs in empty.items():
        if day not in nonempty and set(refs) == {"TWSE", "TPEx"}:
            per_day[day] = refs
    return {day: {"ref": " + ".join(refs[v] for v in ("TWSE", "TPEx"))}
            for day, refs in per_day.items() if set(refs) == {"TWSE", "TPEx"}}


def _read_closed_days_from_store(
    root: Path,
    *,
    today: str | None = None,
    use_summaries: bool = True,
    parsed_holiday_manifests: Mapping[str, Mapping[str, Any]] | None = None,
    parsed_status_manifests: Mapping[str, Mapping[str, Any]] | None = None,
    status_observations: Sequence[tuple[tuple[str, str], Mapping[str, Any]]] | None = None,
    force_run_files: bool = False,
) -> dict[str, dict[str, Any]]:
    """Both-venue schedule closures or both official dated no-data responses.

    A day closed for one venue only is not accounted for: the other venue may have held a session.
    """
    per_day: dict[str, dict[str, str]] = {}
    if not force_run_files and _aux_uses_keyed(root, HOLIDAY_DATASET):
        for summary in _iter_aux_keyed_summaries(
            root, HOLIDAY_DATASET, use_summaries=use_summaries, parsed_manifests=parsed_holiday_manifests,
        ):
            for day, venue_refs in (summary.get("closed_days") or {}).items():
                if isinstance(venue_refs, Mapping):
                    for venue, ref in venue_refs.items():
                        per_day.setdefault(str(day), {}).setdefault(str(venue), str(ref))
    else:
        for venue, endpoint, nrow in _official_rows(
            _run_file_partitions(root, HOLIDAY_DATASET), HOLIDAY_DATASET, _HOLIDAY_ENDPOINT,
        ):
            day = str(nrow.get("date") or "")[:10]
            if nrow.get("closed") is True and len(day) == 10:
                per_day.setdefault(day, {}).setdefault(venue, f"{endpoint}#{HOLIDAY_DATASET}/{day}")
    observations = (
        status_observations
        if status_observations is not None
        else _read_status_observations_from_store(
            root,
            use_summaries=use_summaries,
            parsed_manifests=parsed_status_manifests,
            force_run_files=force_run_files,
        )
    )
    return _closed_days_from_parts(per_day, observations, today=today)


def _suspension_windows(
    paths: Sequence[Path],
    *,
    symbols: frozenset[str] | None = None,
) -> tuple[dict[str, list[tuple[str, str, str]]], dict[str, set[tuple[str, str, str | None]]]]:
    """Per venue: the date ranges an official suspension list was fetched for, and its records.

    The range is the one the request named (TWSE ``startDate``..``endDate``; TPEx ``date=<year>``), so a
    session is only covered by a list that was actually requested for it.
    """
    windows: dict[str, set[tuple[str, str, str]]] = {}
    events: dict[str, set[tuple[str, str, str | None]]] = {}
    for venue, endpoint, nrow in _official_rows(paths, SUSPENSION_DATASET, _SUSPENSION_ENDPOINT):
        if venue == "TWSE":
            start, end = re.search(r"startDate=(\d{8})", endpoint), re.search(r"endDate=(\d{8})", endpoint)
            if not (start and end):
                continue
            first = f"{start.group(1)[:4]}-{start.group(1)[4:6]}-{start.group(1)[6:]}"
            last = f"{end.group(1)[:4]}-{end.group(1)[4:6]}-{end.group(1)[6:]}"
        else:
            year = re.search(r"date=(\d{4})(?:&|$)", endpoint)
            if not year:
                continue
            first, last = f"{year.group(1)}-01-01", f"{year.group(1)}-12-31"
        windows.setdefault(venue, set()).add((first, last, endpoint))
        if nrow.get("record_kind") == "fetch_coverage":
            continue
        symbol, suspended = str(nrow.get("symbol") or ""), nrow.get("suspended_date")
        # Recollections repeat the same records. Retain each relevant interval
        # once before the session loop; never project the official range proof.
        qualified = f"{symbol}.{venue}"
        if symbol and suspended and (symbols is None or qualified in symbols):
            events.setdefault(venue, set()).add((qualified, str(suspended), str(nrow["resumed_date"]) if nrow.get("resumed_date") else None))
    return {v: sorted(w) for v, w in windows.items()}, events


def _read_suspension_windows_from_store(
    root: Path,
    *,
    symbols: frozenset[str] | None = None,
    use_summaries: bool = True,
    parsed_manifests: Mapping[str, Mapping[str, Any]] | None = None,
    force_run_files: bool = False,
) -> tuple[dict[str, list[tuple[str, str, str]]], dict[str, set[tuple[str, str, str | None]]]]:
    if not force_run_files and _aux_uses_keyed(root, SUSPENSION_DATASET):
        windows: dict[str, set[tuple[str, str, str]]] = {}
        events: dict[str, set[tuple[str, str, str | None]]] = {}
        for summary in _iter_aux_keyed_summaries(
            root, SUSPENSION_DATASET, use_summaries=use_summaries, parsed_manifests=parsed_manifests,
        ):
            for venue, win_list in (summary.get("windows") or {}).items():
                for item in win_list:
                    if isinstance(item, (list, tuple)) and len(item) == 3:
                        windows.setdefault(str(venue), set()).add((str(item[0]), str(item[1]), str(item[2])))
            for venue, ev_list in (summary.get("events") or {}).items():
                for item in ev_list:
                    if isinstance(item, (list, tuple)) and len(item) == 3:
                        qualified = str(item[0])
                        if symbols is None or qualified in symbols:
                            events.setdefault(str(venue), set()).add(
                                (qualified, str(item[1]), str(item[2]) if item[2] else None)
                            )
        return {v: sorted(w) for v, w in windows.items()}, events
    return _suspension_windows(_run_file_partitions(root, SUSPENSION_DATASET), symbols=symbols)


def _suspension_captures_from_windows(
    windows: Mapping[str, Sequence[tuple[str, str, str]]],
    events: Mapping[str, Iterable[tuple[str, str, str | None]]],
    window: Sequence[str],
    price_captures: Mapping[tuple[str, str], Mapping[str, Any]],
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], str]]:
    known: dict[tuple[str, str], dict[str, Any]] = {}
    unknown: dict[tuple[str, str], str] = {}
    for session in window:
        for venue in ("TWSE", "TPEx"):
            capture = price_captures.get((session, venue))
            if capture is None:
                continue  # the price gap is reported by the attestation itself
            covering = [w for w in windows.get(venue, []) if w[0] <= session <= w[1]]
            if capture.get("non_traded") is None:
                unknown[(session, venue)] = (
                    f"{venue} all-market page was stored without its no-close rows (pre-intake format)")
            elif not covering:
                unknown[(session, venue)] = f"no official {SUSPENSION_DATASET} list fetched for {venue} covering {session}"
            else:
                listed = {sym for sym, start, end in events.get(venue, ())
                          if start <= session and (end is None or session < end)}
                known[(session, venue)] = {
                    "ref": f"{capture['ref']} + {covering[0][2]}",
                    "suspended_symbols": sorted(set(capture["non_traded"]) | listed),
                    # Which of the two inputs names each symbol (exposed by the attestation; nothing new is read).
                    "no_close_row": sorted(capture["non_traded"]),
                    "suspension_record": sorted(listed)}
    return known, unknown


def _suspension_captures_from_store(
    root: Path,
    window: Sequence[str],
    price_captures: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    symbols: frozenset[str] | None = None,
    use_summaries: bool = True,
    parsed_manifests: Mapping[str, Mapping[str, Any]] | None = None,
    force_run_files: bool = False,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], str]]:
    """Sessions whose suspended / non-traded securities are known, per venue, with the unknown ones' cause.

    Known only when (1) the session's all-market page was stored with its no-close rows kept
    (``non_traded`` is not None) and (2) the official suspension list was fetched for a range that
    contains the session.  The list is the page's non-traded rows plus the listed suspension records in force.
    """
    windows, events = _read_suspension_windows_from_store(
        root,
        symbols=symbols,
        use_summaries=use_summaries,
        parsed_manifests=parsed_manifests,
        force_run_files=force_run_files,
    )
    return _suspension_captures_from_windows(windows, events, window, price_captures)


def _parse_stored_available_time(value: Any) -> datetime | None:
    """Parse an explicit timezone-aware ISO-8601 stored available_time to UTC, preserving microseconds."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) <= 10 or not any(sep in text for sep in ("T", "t", " ")):
        return None
    if text[-1] in "zZ":
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(timezone.utc)


def _with_stored_available_time(dataset: str, nrow: Mapping[str, Any], meta: Mapping[str, Any]) -> Mapping[str, Any]:
    """The collector stores a T86 row's availability beside normalized_row, not in it. Without a
    usable stored time the catalogue applies the 20:00 publication, never its 18:00 default."""
    from .feature_catalogue import is_collector_flow_row

    if (is_collector_flow_row(dataset, nrow) and not nrow.get("available_time")
            and _parse_stored_available_time(meta.get("available_time")) is not None):
        return {**nrow, "available_time": meta["available_time"]}
    return nrow


def _read_observations(paths: Sequence[Path], dataset: str) -> dict[str, list[dict[str, Any]]]:
    from .feature_catalogue import FeatureCatalogueError, observations_from_row, parse_time

    out: dict[str, list[dict[str, Any]]] = {}
    # Each fundamentals run repeats history. Hold one latest-ingest version per
    # (symbol, field, event_time, effective_avail) — not per row (a later filing
    # can omit a field) — while keeping distinct available_time restatements in
    # chronological order. Dataset is fixed per call.
    fundamental = dataset in _FUNDAMENTALS
    latest: dict[tuple[str, str, str, datetime], tuple[datetime, dict[str, Any]]] = {}
    if fundamental:
        paths = sorted(paths)  # Stable first file wins an exact ingest tie.
    for path in paths:
        for row in _iter_normalized_rows(path):
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
            if not nrow:
                continue
            stored_avail: datetime | None = None
            if fundamental:
                stored_avail = _parse_stored_available_time(nrow.get("available_time"))
                if stored_avail is None:
                    continue
            ingest = meta.get("ingest_time")
            if not fundamental:
                ingest = ingest or meta.get("available_time")
                nrow = _with_stored_available_time(dataset, nrow, meta)
            try:
                observations = observations_from_row(dataset, nrow, ingest_time=str(ingest) if ingest else None)
                if not fundamental:
                    for obs in observations:
                        out.setdefault(f"{obs['field']}\x00{obs['entity']}", []).append(obs)
                    continue
                if not observations:
                    continue
                # Fields from a row share one ingest instant and symbol.
                stamp = parse_time(observations[0]["ingest_time"])
            except FeatureCatalogueError:
                continue
            assert stored_avail is not None
            entity = observations[0]["entity"]
            symbol = _canonical(entity) or entity
            for obs in observations:
                cat_avail = parse_time(obs["available_time"])
                effective_avail = stored_avail if stored_avail > cat_avail else cat_avail
                obs["available_time"] = effective_avail.isoformat().replace("+00:00", "Z")
                key = (symbol, obs["field"], obs["event_time"], effective_avail)
                held = latest.get(key)
                if held is not None and held[0] >= stamp:
                    continue
                if row.get("source_id"):
                    obs["source_id"] = row["source_id"]
                for name in ("source_dataset", "value_revision"):
                    if value := nrow.get(name) or meta.get(name):
                        obs[name] = value
                latest[key] = stamp, obs
    for key in sorted(latest):
        _, obs = latest[key]
        out.setdefault(f"{obs['field']}\x00{obs['entity']}", []).append(obs)
    return out


def _requested_symbols(symbols: Any) -> tuple[str, ...]:
    """Canonical, distinct, sorted symbols; the bound applies after duplicates are removed."""
    if symbols is None:
        return ()
    if not isinstance(symbols, (list, tuple, set, frozenset)):
        raise CandidatePoolMarketSymbolsError("symbols must be a list of Taiwan equity symbols")
    out = set()
    for raw in symbols:
        symbol = _canonical(raw.strip()) if isinstance(raw, str) else None
        if symbol is None:
            raise CandidatePoolMarketSymbolsError(f"not a venue-qualified Taiwan equity symbol: {str(raw)[:40]!r}")
        out.add(symbol)
    if len(out) > MAX_FLOW_SYMBOLS:
        raise CandidatePoolMarketSymbolsError(f"{len(out)} distinct symbols; at most {MAX_FLOW_SYMBOLS} are served")
    return tuple(sorted(out))


def _flow_partitions(paths: Sequence[Path], first_session: str, coverage: str) -> list[Path]:
    """The flow files that can hold a value of the window, chosen by partition date without opening any.

    The writer names a partition by the row's trade date, else by its event or available date. None of those is
    before the trade date, so a partition older than the first session holds no session of the window. One newer
    than ``coverage`` holds either a later trade date or a row that became available after the calendar this market
    covers. Between the two, a partition that is not a session is still opened: its rows state their own trade date.
    """
    out = []
    for path in paths:
        day = path.parent.name.removeprefix("date=")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and not first_session <= day <= coverage:
            continue
        out.append(path)
    return out


_ROW_SYMBOL = re.compile(rb'"symbol(?:_canonical)?"\s*:\s*"?\s*([0-9A-Za-z]+)')


# A process-local index of the lines which contributed a value or revision. Normalized run files
# have no content manifest. A cold read must examine all of them. The keyed digest covers only the
# surviving rows, so it cannot certify either run-file coverage or the earliest publication time.
_FlowSignature = tuple[tuple[Path, int, int, int, int, int], ...]
_FlowLines = dict[Path, tuple[int, ...]]
# The 504 slots are shared across requests. A new generation of a day must
# replace its own slot, or repeated pulls evict unchanged days in scan order.
_FLOW_INDEX: dict[tuple[Any, ...], tuple[_FlowSignature, _FlowLines]] = {}
_FLOW_INDEX_MAX_FILES_PER_DAY = 128
_FLOW_INDEX_MAX_LINES_PER_DAY = 3 * MAX_FLOW_SYMBOLS


def _flow_signature(paths: Sequence[Path]) -> _FlowSignature:
    # The aggregate market signature misses same-sized replacements of an older file.
    return tuple((p, s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                 for p in paths for s in (p.stat(),))


def _iter_flow_rows(
    path: Path, codes: frozenset[bytes], offsets: tuple[int, ...] | None = None,
) -> Iterable[tuple[int, dict[str, Any]]]:
    """Positions are in the uncompressed stream. Seek only forward, including in corrected gzip files."""
    with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as handle:
        if offsets is not None:
            for offset in offsets:
                handle.seek(offset)
                yield offset, json.loads(handle.readline())
            return
        position = 0
        while block := handle.read(256 * 1024):
            if not block.endswith(b"\n"):
                block += handle.readline()
            escaped = b"\\" in block
            start = 0
            while start < len(block):
                end = block.find(b"\n", start)
                if end == -1:
                    end = len(block)
                named = _ROW_SYMBOL.findall(block, start, end)
                if (not named or not codes.isdisjoint(named)
                        or (escaped and block.find(b"\\u00", start, end) >= 0)):
                    line = block[start:end]
                    if line.strip():
                        yield position + start, json.loads(line)
                start = end + 1
            position += len(block)


_FlowField = tuple[str, str]
_FlowKey = tuple[_FlowField, str, str]
_FlowVersion = tuple[datetime, datetime, str, float, Path, int]


def _flow_versions(
    paths: Sequence[Path], fields: Sequence[_FlowField], wanted: frozenset[str], codes: frozenset[bytes],
    published: Mapping[str, datetime], index: _FlowLines | None,
) -> tuple[dict[_FlowKey, list[_FlowVersion]], bool]:
    from . import feature_catalogue as catalogue

    versions: dict[_FlowKey, list[_FlowVersion]] = {}
    datasets = sorted({dataset for dataset, _ in fields})
    declared = frozenset(fields)
    outside_window = False
    projection = [(field, catalogue.get_dataset_spec(field[0]), catalogue.get_field(*field))
                  for field in declared]
    zero_lag = all(catalogue.lag_days_for(*field) == 0 for field in declared)
    for path in paths:
        if index is not None and path not in index:
            continue
        for offset, row in _iter_flow_rows(path, codes, index[path] if index is not None else None):
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
            ingest = meta.get("ingest_time") or meta.get("available_time")
            # The collector stores the publication instant next to the normalized row.
            # Project its zero-lag fields together; the catalogue otherwise parses and
            # formats the same timestamp three times per symbol. Unusual rows (including
            # official rows and rows carrying overrides) keep the full catalogue path.
            if (zero_lag and datasets and nrow.get("dataset") == "tw_institutional_flow" and not nrow.get("date")
                    and isinstance(nrow.get("trade_date"), str) and nrow["trade_date"] in published
                    and not nrow.get("availability_lag_days")
                    and not nrow.get("available_time") and not nrow.get("ingest_time")
                    and ingest and catalogue.is_collector_flow_row(datasets[0], nrow)):
                stored = _parse_stored_available_time(meta.get("available_time"))
                if stored is not None:
                    source = catalogue._collector_flow_row(nrow)
                    symbol = _canonical(source.get("symbol_canonical") or source.get("symbol"))
                    if symbol in wanted:
                        day = source["date"]
                        available = max(stored, published[day])
                        for field, spec, entry in projection:
                            if spec.venue and str(source.get("venue") or "").upper() != spec.venue.upper():
                                continue
                            value = catalogue._row_value(spec, entry, source)
                            if value is not None:
                                versions.setdefault((field, symbol, day), []).append(
                                    (available, stored, str(ingest), value, path, offset))
                    continue
            for dataset in datasets if nrow else ():
                source = _with_stored_available_time(dataset, nrow, meta)
                try:
                    observations = catalogue.observations_from_row(dataset, source, ingest_time=str(ingest) if ingest else None)
                except catalogue.FeatureCatalogueError:
                    continue
                if not observations:
                    continue
                day, symbol = observations[0]["event_time"], _canonical(observations[0]["entity"])
                if symbol not in wanted:
                    continue
                if day not in published:
                    outside_window = True
                    continue
                stored = catalogue.parse_time(observations[0]["available_time"])
                exact = _parse_stored_available_time(source.get("available_time"))
                if exact is not None and exact > stored:
                    stored = exact  # the catalogue drops the fraction of a second of an official row
                available = max(stored, published[day])
                for obs in observations:
                    if (dataset, obs["field"]) in declared:
                        versions.setdefault(((dataset, obs["field"]), symbol, day), []).append(
                            (available, stored, obs["ingest_time"], obs["value"], path, offset))
    return versions, outside_window


def _flow_revisions(versions: dict[_FlowKey, list[_FlowVersion]]) -> Iterable[tuple[_FlowKey, _FlowVersion]]:
    """Keep the first copy of each consecutive value, including changes back and stable ingest ties."""
    for key in sorted(versions):
        previous = None
        for version in sorted(versions.pop(key), key=lambda v: v[:3]):
            if version[3] != previous:
                previous = version[3]
                yield key, version


def _read_flow_series(
    paths: Sequence[Path], fields: Sequence[_FlowField], symbols: Sequence[str], sessions: Iterable[str],
) -> dict[_FlowField, dict[str, list[dict[str, Any]]]]:
    """Read a day at a time. Only reuse offsets proven by a full scan of the very same sources."""
    from .feature_catalogue import _COLLECTOR_FLOW_HOUR, default_available_time, parse_time

    wanted = frozenset(symbols)
    # Canonical codes are digits with at most one letter. Include both cases so the
    # prefilter can compare the regex matches without allocating uppercase copies.
    bare = {symbol.partition(".")[0].encode() for symbol in symbols}
    codes = frozenset(bare | {code.lower() for code in bare})
    published = {day: parse_time(default_available_time(day, 0, hour=_COLLECTOR_FLOW_HOUR)) for day in sessions}
    ordered = sorted(paths)
    out: dict[_FlowField, dict[str, list[dict[str, Any]]]] = {field: {} for field in fields}
    texts: dict[datetime, str] = {}

    def emit(versions: dict[_FlowKey, list[_FlowVersion]]) -> _FlowLines:
        selected: dict[Path, set[int]] = {}
        for (field, symbol, day), (available, _, _, value, path, offset) in _flow_revisions(versions):
            selected.setdefault(path, set()).add(offset)
            if available not in texts:
                texts[available] = available.isoformat().replace("+00:00", "Z")
            out[field].setdefault(symbol, []).append(
                {"event_time": day, "available_time": texts[available], "value": value})
        return {p: tuple(sorted(lines)) for p, lines in selected.items()}

    request = (tuple(fields), tuple(symbols))
    for directory, group in groupby(ordered, key=lambda path: path.parent):
        runs = list(group)
        day = directory.name.removeprefix("date=")
        signature = _flow_signature(runs)
        key = (request, directory)
        with _CACHE_LOCK:
            entry = _FLOW_INDEX.get(key) if day in published else None
        index = entry[1] if entry is not None and entry[0] == signature else None
        try:
            versions, outside_window = _flow_versions(runs, fields, wanted, codes, published, index)
        except (ValueError, OSError, EOFError):
            # A replacement during an indexed seek can invalidate a line boundary.
            # Only retry when source identity actually changed. Never mask corrupt data.
            if index is None or signature == _flow_signature(runs):
                raise
            versions, outside_window = _flow_versions(runs, fields, wanted, codes, published, None)
        else:
            if index is not None and signature != _flow_signature(runs):
                versions, outside_window = _flow_versions(runs, fields, wanted, codes, published, None)
        if any(event != day for _, _, event in versions):
            # A partition can be dated by availability. A revision from another directory
            # could fall between two equal values. Restore the full, stable path order.
            out = {field: {} for field in fields}
            emit(_flow_versions(ordered, fields, wanted, codes, published, None)[0])
            break
        selected = emit(versions)
        # Reuse across rolling windows only when every relevant observation belongs
        # to this partition. Verify the source identities again after the scan.
        if (index is None and not outside_window and day in published
                and len(runs) <= _FLOW_INDEX_MAX_FILES_PER_DAY
                and sum(map(len, selected.values())) <= _FLOW_INDEX_MAX_LINES_PER_DAY
                and signature == _flow_signature(runs)):
            with _CACHE_LOCK:
                _FLOW_INDEX[key] = (signature, selected)
                while len(_FLOW_INDEX) > MAX_BARS_PER_SYMBOL:
                    _FLOW_INDEX.pop(next(iter(_FLOW_INDEX)))
    return out


def _flow_series(
    root: Path, fields: tuple[tuple[str, str], ...], symbols: tuple[str, ...], paths: Sequence[Path],
    sessions: Sequence[str], coverage: str,
) -> dict[tuple[str, str], dict[str, list[dict[str, Any]]]]:
    """``_read_flow_series`` over the window, memoised within ``_FLOW_CACHE_MAX_VALUES`` stored values."""
    paths = _flow_partitions(paths, sessions[0], coverage)
    key = (str(root), "tw_institutional_flow", fields, symbols, tuple(sessions), coverage, _flow_signature(paths))
    with _CACHE_LOCK:
        cached = _FLOW_CACHE.get(key)
    if cached is not None:
        return cached
    series = _read_flow_series(paths, fields, symbols, sessions)

    def size(entry: Mapping[Any, Mapping[str, Sequence[Any]]]) -> int:
        return sum(len(rows) for by_symbol in entry.values() for rows in by_symbol.values())

    with _CACHE_LOCK:
        _FLOW_CACHE.pop(key, None)
        if size(series) <= _FLOW_CACHE_MAX_VALUES:
            while _FLOW_CACHE and (len(_FLOW_CACHE) >= _CACHE_LIMIT or size(series) + sum(
                    size(entry) for entry in _FLOW_CACHE.values()) > _FLOW_CACHE_MAX_VALUES):
                _FLOW_CACHE.pop(next(iter(_FLOW_CACHE)))
            _FLOW_CACHE[key] = series
    return series


def _build_with_flows(
    root: Path, inputs: Sequence[Mapping[str, Any]], decision_day: str | None, symbols: tuple[str, ...],
) -> dict[str, Any]:
    """The market of the other inputs, with the declared flow series added to the requested symbols."""
    from .feature_catalogue import FeatureCatalogueError, get_field

    declared = sorted({(str(i["name"]), str(i["dataset"]), str(i["field"]))
                       for i in inputs if str(i["dataset"]) in _FLOW_DATASETS})
    if not symbols:
        dataset = declared[0][1]
        raise CandidatePoolMarketNeedsData(
            dataset, f"{dataset} is served per symbol: symbols (1 to {MAX_FLOW_SYMBOLS}) must be given")
    for _, dataset, field in declared:
        try:
            get_field(dataset, field)
        except FeatureCatalogueError as exc:
            raise CandidatePoolMarketNeedsData(dataset, str(exc)) from exc
    base = build_candidate_pool_market(
        root, [i for i in inputs if str(i["dataset"]) not in _FLOW_DATASETS], decision_day=decision_day)
    # Both catalogued views share these run files. Even a current keyed partition
    # replaces revisions and has no binding to the complete set of normalized runs.
    paths = _run_file_partitions(root, _storage_dataset(declared[0][1]))
    if not paths:
        raise CandidatePoolMarketNeedsData(
            declared[0][1], f"governed dataset {declared[0][1]} has no stored partitions")
    series = _flow_series(root, tuple(sorted({(d, f) for _, d, f in declared})), symbols, paths,
                          base["trading_sessions"][-MAX_BARS_PER_SYMBOL:], base["calendar_coverage_through"])
    # The bars are shared with the cached base market; only the entries that gain features are new.
    market_symbols = dict(base["symbols"])
    for name, dataset, field in declared:
        by_symbol = series[(dataset, field)]
        if not by_symbol:
            raise CandidatePoolMarketNeedsData(
                dataset, f"catalogued field {dataset}.{field} has no stored observations for the requested symbols")
        for symbol, rows in by_symbol.items():
            if symbol in market_symbols:
                entry = market_symbols[symbol]
                market_symbols[symbol] = {**entry, "features": {**entry.get("features", {}), name: rows}}
    refs = dict.fromkeys([*base["source_refs"], *(f"normalized/{_storage_dataset(d)}" for _, d, _ in declared)])
    return {**base, "source_refs": list(refs), "symbols": market_symbols}


def _weekdays_between(after: date, before: date) -> list[date]:
    out, day = [], after + timedelta(days=1)
    while day < before:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def build_candidate_pool_market(
    root: str | Path, inputs: Sequence[Mapping[str, Any]], *, decision_day: str | None = None,
    symbols: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Return ``candidate_pool_market.v1`` for the declared catalogue ``inputs``.

    With ``decision_day`` the calendar is declared to cover that day, which is only
    honest when no completed weekday between the last stored session and the
    decision day is unaccounted for (a weekday with no stored bars could be a
    holiday or a missing ingest and no governed holiday list is read here), so that
    case is ``needs_data`` naming ``tw_price_daily`` rather than a guessed calendar.

    ``inputs`` are the rule's ``{name, dataset, field}`` entries.  Raises
    ``CandidatePoolMarketNeedsData`` naming the dataset when anything is absent.

    ``symbols`` is needed only for the per-symbol institutional-flow datasets and limits only their values: the
    market itself always holds every symbol. Malformed or too many symbols raise ``CandidatePoolMarketSymbolsError``.
    """
    flow_symbols = _requested_symbols(symbols)
    if any(str(i["dataset"]) in _FLOW_DATASETS for i in inputs):
        return _build_with_flows(Path(root), inputs, decision_day, flow_symbols)

    from .feature_catalogue import FeatureCatalogueError, get_dataset_spec, get_field

    root = Path(root)
    declared = sorted({(str(i["name"]), str(i["dataset"]), str(i["field"])) for i in inputs})
    from_bars = daily_price_reader_mode() == "daily_bars"
    bar_paths = _partitions(root, DAILY_BAR_DATASET)
    if from_bars:
        if _daily_bars_signature(root)[0] == 0:
            raise CandidatePoolMarketNeedsData(DAILY_BAR_DATASET, "daily_bars has no stored trade date")
    elif not bar_paths:
        raise CandidatePoolMarketNeedsData(DAILY_BAR_DATASET, f"governed dataset {DAILY_BAR_DATASET} has no stored partitions")
    feature_datasets = sorted({d for _, d, _ in declared if d != DAILY_BAR_DATASET and d not in _PRICE_LIKE})
    paths_by_dataset = {d: _partitions(root, d) for d in feature_datasets}
    for dataset in feature_datasets:
        try:
            spec = get_dataset_spec(dataset)
        except FeatureCatalogueError as exc:
            raise CandidatePoolMarketNeedsData(dataset, str(exc)) from exc
        if spec.key_kind == "market":
            raise CandidatePoolMarketNeedsData(
                dataset, f"{dataset} is a market-level chip dataset; the per-symbol feed does not serve it")
        if not paths_by_dataset[dataset]:
            raise CandidatePoolMarketNeedsData(dataset, f"governed dataset {dataset} has no stored partitions")
    for _, dataset, field in declared:
        if dataset in _PRICE_LIKE or dataset == DAILY_BAR_DATASET:
            continue
        try:
            get_field(dataset, field)
        except FeatureCatalogueError as exc:
            raise CandidatePoolMarketNeedsData(dataset, str(exc)) from exc

    from .price_adjustment import corporate_actions_store_signature

    ca_sig = corporate_actions_store_signature(root) if from_bars else None
    signature = (
        str(root), tuple(declared), decision_day, from_bars,
        _daily_bars_signature(root) if from_bars else None, ca_sig,
        None if from_bars else _signature(bar_paths),
        _aux_dataset_signature(root, SUSPENSION_DATASET),
        _aux_dataset_signature(root, HOLIDAY_DATASET),
        _aux_dataset_signature(root, STATUS_CAPTURE_DATASET),
        tuple((d, _signature(p)) for d, p in sorted(paths_by_dataset.items())),
    )
    with _CACHE_LOCK:
        cached = _CACHE.get(signature)
    if cached is not None:
        return cached

    status_observations = _read_status_observations_from_store(root)
    price_adjustment: dict[str, Any] | None = None
    if from_bars:
        # Bars, sessions and the all-market captures (status and lineage) from daily_bars: no run file is read.
        bars, sessions, price_adjustment = _read_bars_from_daily_bars_with_adjustment(root)
        price_captures = _read_captures_from_daily_bars(
            root, sorted(sessions)[-MAX_BARS_PER_SYMBOL:], status_observations=status_observations,
        )
    else:
        bars, sessions, price_captures = _read_bars(bar_paths)
        _apply_status_observations(price_captures, status_observations)
    if not bars:
        raise CandidatePoolMarketNeedsData(DAILY_BAR_DATASET, f"{DAILY_BAR_DATASET} holds no usable daily bars")
    market_symbols: dict[str, dict[str, Any]] = {
        s: {"dataset": DAILY_BAR_DATASET, "bars": rows} for s, rows in bars.items()}
    for dataset in feature_datasets:
        observed = _read_observations(paths_by_dataset[dataset], dataset)
        fields = [(name, field) for name, d, field in declared if d == dataset]
        for name, field in fields:
            if not any(key.startswith(field + "\x00") for key in observed):
                raise CandidatePoolMarketNeedsData(
                    dataset, f"catalogued field {dataset}.{field} has no stored observations")
        for key, series in observed.items():
            field, _, entity = key.partition("\x00")
            symbol = _canonical(entity)
            if symbol not in market_symbols:
                continue
            for name, wanted in fields:
                if wanted == field:
                    market_symbols[symbol].setdefault("features", {}).setdefault(name, []).extend(
                        {"event_time": o["event_time"], "available_time": o["available_time"], "value": o["value"]}
                        for o in series)
    ordered = sorted(sessions)
    coverage = ordered[-1]
    if decision_day is not None:
        try:
            decision = date.fromisoformat(decision_day)
        except ValueError as exc:
            raise CandidatePoolMarketNeedsData(DAILY_BAR_DATASET, f"invalid decision_day {decision_day!r}") from exc
        last = date.fromisoformat(ordered[-1])
        if decision > last:
            gap = _weekdays_between(last, decision)
            if gap:
                raise CandidatePoolMarketNeedsData(
                    DAILY_BAR_DATASET,
                    f"{DAILY_BAR_DATASET} bars end {last}; weekdays {gap[0]}..{gap[-1]} before decision day "
                    f"{decision} have no stored bars and no governed holiday evidence")
            coverage = decision.isoformat()
    digest = hashlib.sha256("|".join(
        f"{p.relative_to(root).as_posix()}:{p.stat().st_size}"
        for p in ([] if from_bars else bar_paths) + [q for d in feature_datasets for q in paths_by_dataset[d]]
    ).encode()).hexdigest()
    bars_ref = (f"daily_bars@sha256:{_daily_bars_digest(root)}" if from_bars
                else f"normalized/{DAILY_BAR_DATASET}@sha256:{digest}")
    window = ordered[-MAX_BARS_PER_SYMBOL:]  # the sessions the carried bars span
    suspension_known, suspension_unknown = _suspension_captures_from_store(root, window, price_captures)
    closed_days = _read_closed_days_from_store(root, status_observations=status_observations)
    attestation = attest_survivorship(window, price_captures, suspension_known,
                                      closed_days, suspension_unknown=suspension_unknown)
    source_refs = [bars_ref]
    if price_adjustment and price_adjustment.get("digest"):
        source_refs.append(f"tw_corporate_action@{price_adjustment['digest']}")
    source_refs.extend(f"normalized/{_storage_dataset(d)}" for d in feature_datasets)
    market = {
        "schema_version": SCHEMA_VERSION,
        "scope": SCOPE,
        "source_refs": source_refs,
        "trading_sessions": ordered,
        "calendar_coverage_through": coverage,
        "symbols": market_symbols,
        "includes_delisted": attestation["includes_delisted"],
        "includes_suspended": attestation["includes_suspended"],
        "survivorship_attestation": attestation,
        **({"price_adjustment": price_adjustment} if price_adjustment else {}),
    }
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_LIMIT:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[signature] = market
    return market


# Declared inputs that are derived from the daily bars themselves, never read as features.
_PRICE_LIKE: frozenset[str] = frozenset()


def _init_price_like() -> None:
    global _PRICE_LIKE
    from services.registry.factor_rule import INTRADAY_PRICE_VOLUME_DATASETS, PRICE_VOLUME_DATASETS

    _PRICE_LIKE = frozenset(PRICE_VOLUME_DATASETS - INTRADAY_PRICE_VOLUME_DATASETS)


_init_price_like()
