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
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .market_data_storage import _iter_normalized_rows, _slug, daily_price_reader_mode, normalized_dataset_base
from .survivorship_attestation import ALL_MARKET_BUNDLES, HOLIDAY_DATASET, SUSPENSION_DATASET, attest_survivorship

SCHEMA_VERSION = "candidate_pool_market.v1"
SCOPE = "all_governed_tw"
DAILY_BAR_DATASET = "tw_price_daily"
MAX_BARS_PER_SYMBOL = 504

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_CACHE_LIMIT = 8


class CandidatePoolMarketNeedsData(RuntimeError):
    """A governed dataset (or field) the rule declares is not stored."""

    def __init__(self, dataset: str, detail: str) -> None:
        super().__init__(detail)
        self.dataset = dataset
        self.detail = detail


def _partitions(root: Path, dataset: str) -> list[Path]:
    base = normalized_dataset_base(root, _slug(dataset))
    return sorted(base.glob("date=*/*.jsonl*")) if base.is_dir() else []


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


def _read_bars_from_daily_bars(root: Path) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """Bars and sessions of the newest ``MAX_BARS_PER_SYMBOL`` stored trade dates through DailyBarsReader,
    split-adjusted anchored at the newest session."""
    bars, sessions, _ = _read_bars_from_daily_bars_with_adjustment(root)
    return bars, sessions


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
    file_signatures: Mapping[Path, tuple[int, int, int] | None] | None = None,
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
    else:
        _apply_status_captures(
            captures,
            status_paths if status_paths is not None else _partitions(root, STATUS_CAPTURE_DATASET),
            include_symbols=include_symbols,
            symbols=symbols,
            use_summaries=use_summaries,
            file_signatures=file_signatures,
        )
    return captures


_HOLIDAY_ENDPOINT = {"TWSE": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?",
                     "TPEx": "https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?"}
_SUSPENSION_ENDPOINT = {"TWSE": "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?",
                        "TPEx": "https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?"}

STATUS_CAPTURE_DATASET = "tw_market_status_capture"
AUXILIARY_SUMMARY_FILENAME = "_survivorship_summary.json"
AUXILIARY_SUMMARY_SCHEMA_VERSION = "auxiliary_survivorship_summary.v1"
AUXILIARY_SUMMARY_DATASETS = frozenset({SUSPENSION_DATASET, HOLIDAY_DATASET, STATUS_CAPTURE_DATASET})
_AUXILIARY_SUMMARY_LOCK = threading.Lock()


def _partition_file_signatures(
    files: Sequence[Path],
    *,
    file_signatures: Mapping[Path, tuple[int, int, int] | None] | None = None,
) -> dict[str, list[int]]:
    sigs: dict[str, list[int]] = {}
    for p in sorted(files, key=lambda x: x.name):
        cached = file_signatures.get(p) if file_signatures is not None else None
        if cached is not None:
            sigs[p.name] = [int(cached[0]), int(cached[1]), int(cached[2])]
        else:
            st = p.stat()
            sigs[p.name] = [st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    return sigs


def _partition_files_digest(file_sigs: Mapping[str, Sequence[int]]) -> str:
    payload = [[name, int(sig[0]), int(sig[1]), int(sig[2])] for name, sig in sorted(file_sigs.items())]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _group_paths_by_dir(paths: Sequence[Path]) -> list[tuple[Path, list[Path]]]:
    grouped: dict[Path, list[Path]] = {}
    for p in paths:
        grouped.setdefault(p.parent, []).append(p)
    return [(d, sorted(ps, key=lambda x: x.name)) for d, ps in sorted(grouped.items(), key=lambda kv: str(kv[0]))]


def _parse_suspension_endpoint_range(venue: str, endpoint: str) -> tuple[str, str] | None:
    if venue not in _SUSPENSION_ENDPOINT or not endpoint.startswith(_SUSPENSION_ENDPOINT[venue]):
        return None
    if venue == "TWSE":
        start, end = re.search(r"startDate=(\d{8})", endpoint), re.search(r"endDate=(\d{8})", endpoint)
        if not (start and end):
            return None
        return (
            f"{start.group(1)[:4]}-{start.group(1)[4:6]}-{start.group(1)[6:]}",
            f"{end.group(1)[:4]}-{end.group(1)[4:6]}-{end.group(1)[6:]}",
        )
    year = re.search(r"date=(\d{4})(?:&|$)", endpoint)
    if not year:
        return None
    return f"{year.group(1)}-01-01", f"{year.group(1)}-12-31"


def _extract_suspension_from_rows(
    rows: Iterable[Mapping[str, Any]],
    windows: dict[str, set[tuple[str, str, str]]],
    events: dict[str, set[tuple[str, str, str | None]]],
) -> None:
    for row in rows:
        meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
        nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
        venue = str(nrow.get("venue") or "")
        endpoint = str(nrow.get("api_endpoint") or meta.get("api_endpoint") or "")
        if nrow.get("dataset") != SUSPENSION_DATASET or venue not in _SUSPENSION_ENDPOINT:
            continue
        parsed = _parse_suspension_endpoint_range(venue, endpoint)
        if parsed is None:
            continue
        first, last = parsed
        windows.setdefault(venue, set()).add((first, last, endpoint))
        symbol, suspended = str(nrow.get("symbol") or ""), nrow.get("suspended_date")
        if symbol and suspended:
            qualified = f"{symbol}.{venue}"
            resumed = str(nrow["resumed_date"]) if nrow.get("resumed_date") else None
            events.setdefault(venue, set()).add((qualified, str(suspended), resumed))


def _extract_holidays_from_rows(
    rows: Iterable[Mapping[str, Any]],
    per_day: dict[str, dict[str, str]],
) -> None:
    for row in rows:
        meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
        nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
        venue = str(nrow.get("venue") or "")
        endpoint = str(nrow.get("api_endpoint") or meta.get("api_endpoint") or "")
        if nrow.get("dataset") == HOLIDAY_DATASET and venue in _HOLIDAY_ENDPOINT and endpoint.startswith(_HOLIDAY_ENDPOINT[venue]):
            day = str(nrow.get("date") or "")[:10]
            if nrow.get("closed") is True and len(day) == 10:
                per_day.setdefault(day, {}).setdefault(venue, f"{endpoint}#{HOLIDAY_DATASET}/{day}")


def _extract_status_capture_from_rows(
    rows: Iterable[Mapping[str, Any]],
    entries: list[dict[str, Any]],
) -> None:
    for row in rows:
        meta = row.get("metadata") or {}
        nrow = meta.get("normalized_row") or {}
        cap = _capture(meta, nrow, dataset=STATUS_CAPTURE_DATASET)
        sha = str(nrow.get("response_sha256") or "")
        if (cap and nrow.get("schema_version") == "tw_market_status_capture.v1"
                and nrow.get("dataset") == STATUS_CAPTURE_DATASET
                and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)
                and meta.get("content_hash") == f"sha256:{sha}"
                and (meta.get("collector") or {}).get("bundle_status") == "complete"):
            non_traded = nrow.get("non_traded")
            entries.append({
                "day": cap[0][0],
                "venue": cap[0][1],
                "ref": f"{cap[1]['ref']} response-sha256:{sha}",
                "fetched_at": meta.get("available_time"),
                "status_known": nrow.get("status_known"),
                "no_data": nrow.get("no_data"),
                "row_count": nrow.get("row_count"),
                "non_traded": list(non_traded) if isinstance(non_traded, list) else None,
            })


def _valid_auxiliary_summary(
    doc: Any, dataset: str, expected_digest: str,
) -> Mapping[str, Any] | None:
    if not isinstance(doc, Mapping):
        return None
    if doc.get("schema_version") != AUXILIARY_SUMMARY_SCHEMA_VERSION or doc.get("dataset") != dataset:
        return None
    if doc.get("files_digest") != expected_digest:
        return None
    files = doc.get("files")
    if not isinstance(files, Mapping):
        return None
    if dataset == SUSPENSION_DATASET:
        wins, evs = doc.get("windows"), doc.get("events")
        if not isinstance(wins, Mapping) or not isinstance(evs, Mapping):
            return None
        for venue, items in wins.items():
            if venue not in _SUSPENSION_ENDPOINT or not isinstance(items, list):
                return None
            for item in items:
                if (not isinstance(item, list) or len(item) != 3
                        or not all(isinstance(x, str) for x in item)
                        or _parse_suspension_endpoint_range(venue, item[2]) != (item[0], item[1])):
                    return None
        for venue, items in evs.items():
            if venue not in _SUSPENSION_ENDPOINT or not isinstance(items, list):
                return None
            for item in items:
                if (not isinstance(item, list) or len(item) != 3
                        or not isinstance(item[0], str) or not isinstance(item[1], str)
                        or (item[2] is not None and not isinstance(item[2], str))):
                    return None
        return doc
    if dataset == HOLIDAY_DATASET:
        closed = doc.get("closed")
        if not isinstance(closed, Mapping):
            return None
        for day, venues in closed.items():
            if not isinstance(day, str) or len(day) != 10 or not isinstance(venues, Mapping):
                return None
            for venue, ref in venues.items():
                if venue not in _HOLIDAY_ENDPOINT or not isinstance(ref, str):
                    return None
        return doc
    if dataset == STATUS_CAPTURE_DATASET:
        entries = doc.get("entries")
        if not isinstance(entries, list):
            return None
        for item in entries:
            if not isinstance(item, Mapping):
                return None
            day, venue = item.get("day"), item.get("venue")
            if (not isinstance(day, str) or len(day) != 10 or venue not in _ALL_MARKET_UPSTREAM
                    or not isinstance(item.get("ref"), str)):
                return None
            nt = item.get("non_traded")
            if nt is not None and (not isinstance(nt, list) or not all(isinstance(s, str) for s in nt)):
                return None
        return doc
    return None


def _load_auxiliary_summary(
    date_dir: Path,
    dataset: str,
    files: Sequence[Path],
    *,
    file_signatures: Mapping[Path, tuple[int, int, int] | None] | None = None,
) -> Mapping[str, Any] | None:
    summary_path = date_dir / AUXILIARY_SUMMARY_FILENAME
    try:
        raw = summary_path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    expected_digest = _partition_files_digest(_partition_file_signatures(files, file_signatures=file_signatures))
    return _valid_auxiliary_summary(doc, dataset, expected_digest)


def has_fresh_auxiliary_summary(root: Path, dataset: str, date_str: str) -> bool:
    """Read-only: True when ``normalized/<dataset>/date=<date_str>`` has no run files or a fresh summary."""
    date_dir = Path(root) / "normalized" / dataset / f"date={date_str}"
    if not date_dir.is_dir():
        return True
    files = sorted(p for p in date_dir.glob("*.jsonl*") if p.is_file())
    if not files:
        return True
    return _load_auxiliary_summary(date_dir, dataset, files) is not None


def auxiliary_partition_dates(root: Path, dataset: str) -> list[str]:
    """Sorted date strings with at least one normalized run file under ``normalized/<dataset>/date=*``."""
    base = Path(root) / "normalized" / dataset
    if not base.is_dir():
        return []
    out: list[str] = []
    for p in base.glob("date=*"):
        if p.is_dir() and any(f.is_file() for f in p.glob("*.jsonl*")):
            out.append(p.name[5:])
    return sorted(out)


def update_auxiliary_survivorship_summary(
    root: str | Path,
    dataset: str,
    run_date: str,
    *,
    new_path: Path | None = None,
    new_rows: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute and atomically write ``_survivorship_summary.json`` for one auxiliary normalized date partition.

    Uses an O(new_rows) incremental merge when the existing summary covers all prior run files unchanged and
    only ``new_path`` was added; otherwise recomputes that single date directory from its ``*.jsonl*`` files.
    """
    from .daily_bars_store import _atomic_write_bytes

    if dataset not in AUXILIARY_SUMMARY_DATASETS:
        raise ValueError(f"unsupported auxiliary survivorship dataset {dataset!r}")
    base = Path(root) / "normalized" / dataset
    date_dir = base / f"date={run_date}"
    if not date_dir.is_dir():
        return {"dataset": dataset, "date": run_date, "written": False, "reason": "no_partition", "summary_bytes": 0}
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / ".summary.lock"
    with _AUXILIARY_SUMMARY_LOCK, open(lock_path, "a+") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        try:
            files = sorted(p for p in date_dir.glob("*.jsonl*") if p.is_file())
            summary_path = date_dir / AUXILIARY_SUMMARY_FILENAME
            if not files:
                summary_path.unlink(missing_ok=True)
                return {"dataset": dataset, "date": run_date, "written": False, "reason": "no_files", "summary_bytes": 0}
            current_sigs = _partition_file_signatures(files)
            current_digest = _partition_files_digest(current_sigs)
            existing: Mapping[str, Any] | None = None
            try:
                raw_existing = json.loads(summary_path.read_text(encoding="utf-8"))
                if (isinstance(raw_existing, Mapping)
                        and raw_existing.get("schema_version") == AUXILIARY_SUMMARY_SCHEMA_VERSION
                        and raw_existing.get("dataset") == dataset
                        and isinstance(raw_existing.get("files"), Mapping)):
                    existing_sigs = {str(k): v for k, v in raw_existing["files"].items()
                                     if isinstance(v, list) and len(v) == 3}
                    if len(existing_sigs) == len(raw_existing["files"]):
                        existing_digest = _partition_files_digest(existing_sigs)
                        existing = _valid_auxiliary_summary(raw_existing, dataset, existing_digest)
            except (OSError, ValueError):
                existing = None
            if existing is not None and existing.get("files_digest") == current_digest:
                return {"dataset": dataset, "date": run_date, "written": False, "reason": "already_fresh", "summary_bytes": 0}

            can_incremental = (
                existing is not None
                and new_path is not None
                and new_rows is not None
                and new_path.parent.resolve() == date_dir.resolve()
                and new_path.name in current_sigs
                and new_path.name not in existing["files"]
                and set(current_sigs) == set(existing["files"]) | {new_path.name}
                and all(current_sigs[name] == sig for name, sig in existing["files"].items())
                and (dataset == SUSPENSION_DATASET or new_path.name > max(existing["files"], default=""))
            )

            doc: dict[str, Any] = {
                "schema_version": AUXILIARY_SUMMARY_SCHEMA_VERSION,
                "dataset": dataset,
                "date": run_date,
                "files": current_sigs,
                "files_digest": current_digest,
            }
            if dataset == SUSPENSION_DATASET:
                windows: dict[str, set[tuple[str, str, str]]] = {}
                events: dict[str, set[tuple[str, str, str | None]]] = {}
                if can_incremental and existing is not None:
                    for v, items in existing["windows"].items():
                        windows[v] = {(a, b, c) for a, b, c in items}
                    for v, items in existing["events"].items():
                        events[v] = {(a, b, c) for a, b, c in items}
                    _extract_suspension_from_rows(new_rows or (), windows, events)
                else:
                    for p in files:
                        _extract_suspension_from_rows(_iter_normalized_rows(p), windows, events)
                doc["windows"] = {v: [list(x) for x in sorted(w)] for v, w in sorted(windows.items())}
                doc["events"] = {v: [list(x) for x in sorted(e, key=lambda t: (t[0], t[1], "" if t[2] is None else t[2]))]
                                 for v, e in sorted(events.items())}
            elif dataset == HOLIDAY_DATASET:
                per_day: dict[str, dict[str, str]] = {}
                if can_incremental and existing is not None:
                    for day, venues in existing["closed"].items():
                        per_day[day] = dict(venues)
                    _extract_holidays_from_rows(new_rows or (), per_day)
                else:
                    for p in files:
                        _extract_holidays_from_rows(_iter_normalized_rows(p), per_day)
                doc["closed"] = {day: dict(sorted(venues.items())) for day, venues in sorted(per_day.items())}
            elif dataset == STATUS_CAPTURE_DATASET:
                entries: list[dict[str, Any]] = []
                if can_incremental and existing is not None:
                    entries = [dict(item) for item in existing["entries"]]
                    _extract_status_capture_from_rows(new_rows or (), entries)
                else:
                    for p in files:
                        _extract_status_capture_from_rows(_iter_normalized_rows(p), entries)
                doc["entries"] = entries

            encoded = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            _atomic_write_bytes(summary_path, encoded)
            return {
                "dataset": dataset,
                "date": run_date,
                "written": True,
                "incremental": can_incremental,
                "summary_bytes": len(encoded),
                "files": len(files),
            }
        finally:
            fcntl.flock(lock_handle, fcntl.LOCK_UN)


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


def _read_status_captures(
    paths: Sequence[Path],
    *,
    use_summaries: bool = True,
    file_signatures: Mapping[Path, tuple[int, int, int] | None] | None = None,
) -> list[tuple[tuple[str, str], dict[str, Any]]]:
    """Read status capture observations, using per-date summaries when valid and fresh."""
    out: list[tuple[tuple[str, str], dict[str, Any]]] = []
    if not paths:
        return out
    for date_dir, dir_files in _group_paths_by_dir(paths):
        summary = (
            _load_auxiliary_summary(date_dir, STATUS_CAPTURE_DATASET, dir_files, file_signatures=file_signatures)
            if use_summaries
            else None
        )
        if summary is not None:
            for item in summary["entries"]:
                out.append(((item["day"], item["venue"]), dict(item)))
        else:
            out.extend(_status_captures(dir_files))
    return out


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
    use_summaries: bool = True,
    file_signatures: Mapping[Path, tuple[int, int, int] | None] | None = None,
):
    observations = _read_status_captures(paths, use_summaries=use_summaries, file_signatures=file_signatures)
    _apply_status_observations(captures, observations, include_symbols=include_symbols, symbols=symbols)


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


def _read_closed_days(
    paths: Sequence[Path],
    status_paths: Sequence[Path] = (),
    *,
    today: str | None = None,
    use_summaries: bool = True,
    status_observations: Sequence[tuple[tuple[str, str], Mapping[str, Any]]] | None = None,
    file_signatures: Mapping[Path, tuple[int, int, int] | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Both-venue schedule closures or both official dated no-data responses.

    A day closed for one venue only is not accounted for: the other venue may have held a session.
    """
    per_day: dict[str, dict[str, str]] = {}
    for date_dir, dir_files in _group_paths_by_dir(paths):
        summary = (
            _load_auxiliary_summary(date_dir, HOLIDAY_DATASET, dir_files, file_signatures=file_signatures)
            if use_summaries
            else None
        )
        if summary is not None:
            for day, venues in summary["closed"].items():
                target = per_day.setdefault(day, {})
                for venue, ref in venues.items():
                    target.setdefault(venue, ref)
        else:
            for venue, endpoint, nrow in _official_rows(dir_files, HOLIDAY_DATASET, _HOLIDAY_ENDPOINT):
                day = str(nrow.get("date") or "")[:10]
                if nrow.get("closed") is True and len(day) == 10:
                    per_day.setdefault(day, {}).setdefault(venue, f"{endpoint}#{HOLIDAY_DATASET}/{day}")
    # Do not combine a one-venue schedule with a one-venue empty page. The
    # operator's no-session rule requires TWO independent official responses.
    from datetime import datetime, timezone, timedelta

    today = today or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    empty: dict[str, dict[str, str]] = {}
    nonempty: set[str] = set()
    observations = (
        status_observations
        if status_observations is not None
        else _read_status_captures(status_paths, use_summaries=use_summaries, file_signatures=file_signatures)
    )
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


def _suspension_windows(
    paths: Sequence[Path],
    *,
    symbols: frozenset[str] | None = None,
    use_summaries: bool = True,
    file_signatures: Mapping[Path, tuple[int, int, int] | None] | None = None,
) -> tuple[dict[str, list[tuple[str, str, str]]], dict[str, set[tuple[str, str, str | None]]]]:
    """Per venue: the date ranges an official suspension list was fetched for, and its records.

    The range is the one the request named (TWSE ``startDate``..``endDate``; TPEx ``date=<year>``), so a
    session is only covered by a list that was actually requested for it. Uses per-date write-time summaries
    when valid and bound to the exact run-file signatures; missing or stale dates fall back per date only.
    """
    windows: dict[str, set[tuple[str, str, str]]] = {}
    events: dict[str, set[tuple[str, str, str | None]]] = {}
    for date_dir, dir_files in _group_paths_by_dir(paths):
        summary = (
            _load_auxiliary_summary(date_dir, SUSPENSION_DATASET, dir_files, file_signatures=file_signatures)
            if use_summaries
            else None
        )
        if summary is not None:
            for venue, items in summary["windows"].items():
                target = windows.setdefault(venue, set())
                for first, last, endpoint in items:
                    target.add((first, last, endpoint))
            for venue, items in summary["events"].items():
                for qualified, suspended, resumed in items:
                    if symbols is None or qualified in symbols:
                        events.setdefault(venue, set()).add((qualified, suspended, resumed))
            continue
        for venue, endpoint, nrow in _official_rows(dir_files, SUSPENSION_DATASET, _SUSPENSION_ENDPOINT):
            parsed = _parse_suspension_endpoint_range(venue, endpoint)
            if parsed is None:
                continue
            first, last = parsed
            windows.setdefault(venue, set()).add((first, last, endpoint))
            symbol, suspended = str(nrow.get("symbol") or ""), nrow.get("suspended_date")
            # Recollections repeat the same records. Retain each relevant interval
            # once before the session loop; never project the official range proof.
            qualified = f"{symbol}.{venue}"
            if symbol and suspended and (symbols is None or qualified in symbols):
                events.setdefault(venue, set()).add((qualified, str(suspended), str(nrow["resumed_date"]) if nrow.get("resumed_date") else None))
    return {v: sorted(w) for v, w in windows.items()}, events


def _suspension_captures(
    paths: Sequence[Path], window: Sequence[str], price_captures: Mapping[tuple[str, str], Mapping[str, Any]],
    *, symbols: frozenset[str] | None = None,
    use_summaries: bool = True,
    file_signatures: Mapping[Path, tuple[int, int, int] | None] | None = None,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], str]]:
    """Sessions whose suspended / non-traded securities are known, per venue, with the unknown ones' cause.

    Known only when (1) the session's all-market page was stored with its no-close rows kept
    (``non_traded`` is not None) and (2) the official suspension list was fetched for a range that
    contains the session.  The list is the page's non-traded rows plus the listed suspension records in force.
    """
    windows, events = _suspension_windows(
        paths, symbols=symbols, use_summaries=use_summaries, file_signatures=file_signatures,
    )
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


def _read_observations(paths: Sequence[Path], dataset: str) -> dict[str, list[dict[str, Any]]]:
    from .feature_catalogue import FeatureCatalogueError, observations_from_row

    out: dict[str, list[dict[str, Any]]] = {}
    for path in paths:
        for row in _iter_normalized_rows(path):
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
            if not nrow:
                continue
            try:
                observations = observations_from_row(
                    dataset, nrow, ingest_time=str(meta.get("ingest_time") or meta.get("available_time") or "") or None,
                )
            except FeatureCatalogueError:
                continue
            for obs in observations:
                out.setdefault(f"{obs['field']}\x00{obs['entity']}", []).append(obs)
    return out


def _weekdays_between(after: date, before: date) -> list[date]:
    out, day = [], after + timedelta(days=1)
    while day < before:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def build_candidate_pool_market(
    root: str | Path, inputs: Sequence[Mapping[str, Any]], *, decision_day: str | None = None,
) -> dict[str, Any]:
    """Return ``candidate_pool_market.v1`` for the declared catalogue ``inputs``.

    With ``decision_day`` the calendar is declared to cover that day, which is only
    honest when no completed weekday between the last stored session and the
    decision day is unaccounted for (a weekday with no stored bars could be a
    holiday or a missing ingest and no governed holiday list is read here), so that
    case is ``needs_data`` naming ``tw_price_daily`` rather than a guessed calendar.

    ``inputs`` are the rule's ``{name, dataset, field}`` entries.  Raises
    ``CandidatePoolMarketNeedsData`` naming the dataset when anything is absent.
    """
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

    suspension_paths = _partitions(root, SUSPENSION_DATASET)
    holiday_paths = _partitions(root, HOLIDAY_DATASET)
    status_paths = _partitions(root, STATUS_CAPTURE_DATASET)
    from .price_adjustment import corporate_actions_store_signature

    ca_sig = corporate_actions_store_signature(root) if from_bars else None
    signature = (
        str(root), tuple(declared), decision_day, from_bars,
        _daily_bars_signature(root) if from_bars else None, ca_sig,
        None if from_bars else _signature(bar_paths),
        _signature(suspension_paths), _signature(holiday_paths), _signature(status_paths),
        tuple((d, _signature(p)) for d, p in sorted(paths_by_dataset.items())),
    )
    with _CACHE_LOCK:
        cached = _CACHE.get(signature)
    if cached is not None:
        return cached

    price_adjustment: dict[str, Any] | None = None
    if from_bars:
        # Bars, sessions and the all-market captures (status and lineage) from daily_bars: no run file is read.
        bars, sessions, price_adjustment = _read_bars_from_daily_bars_with_adjustment(root)
        price_captures = _read_captures_from_daily_bars(root, sorted(sessions)[-MAX_BARS_PER_SYMBOL:])
    else:
        bars, sessions, price_captures = _read_bars(bar_paths)
        _apply_status_captures(price_captures, status_paths)
    if not bars:
        raise CandidatePoolMarketNeedsData(DAILY_BAR_DATASET, f"{DAILY_BAR_DATASET} holds no usable daily bars")
    symbols: dict[str, dict[str, Any]] = {s: {"dataset": DAILY_BAR_DATASET, "bars": rows} for s, rows in bars.items()}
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
            if symbol not in symbols:
                continue
            for name, wanted in fields:
                if wanted == field:
                    symbols[symbol].setdefault("features", {}).setdefault(name, []).extend(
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
    suspension_known, suspension_unknown = _suspension_captures(suspension_paths, window, price_captures)
    attestation = attest_survivorship(window, price_captures, suspension_known,
                                      _read_closed_days(holiday_paths, status_paths), suspension_unknown=suspension_unknown)
    source_refs = [bars_ref]
    if price_adjustment and price_adjustment.get("digest"):
        source_refs.append(f"tw_corporate_action@{price_adjustment['digest']}")
    source_refs.extend(f"normalized/{d}" for d in feature_datasets)
    market = {
        "schema_version": SCHEMA_VERSION,
        "scope": SCOPE,
        "source_refs": source_refs,
        "trading_sessions": ordered,
        "calendar_coverage_through": coverage,
        "symbols": symbols,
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
