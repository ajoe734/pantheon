"""Survivorship attestation for ``candidate_pool_market.v1`` (``all_governed_tw``).

The registry marks a screened pool ``survivorship_limited`` unless the market carries
``includes_delisted is True`` and ``includes_suspended is True``.  This module is the
only production place that may produce those two values, and it derives them from the
governed stored evidence of the window - never from a default or a configuration flag.

``includes_delisted`` is true only when every session of the window comes from a dated
all-market official capture of BOTH venues (TWSE ``MI_INDEX`` all-stock page and the
TPEx ``dailyQuotes`` all-stock page, both relayed as collector bundles) so that a security
delisted later is present for the sessions it traded.  A weekday inside the window that
has no stored capture is a gap unless the governed dataset ``tw_trading_holidays`` (official
TWSE and TPEx holiday schedule) records that day as closed on both venues: otherwise the feed
cannot tell a holiday from a missing ingest and does not guess.

``includes_suspended`` is true only when each session of the window has, for both venues, its
suspended / non-traded securities known (``candidate_pool_market_feed._suspension_captures``): the
session's all-market page was stored with its no-close rows kept (the collector keeps them since
COLLECTOR-TW-SUSPENSION-HOLIDAYS-20261115), and the official dataset ``tw_trading_suspension``
(TWSE TWTAWU, TPEx sprcHis) was fetched for a range that contains the session.  An unknown
session is a gap naming the cause (``suspension_unknown``); with no dataset at all the flag is
false with the missing dataset named.

Every attestation lists the evidence references and the sessions it covers, and is
false (with readable reasons) for any window with a gap.
"""
from __future__ import annotations

from datetime import date, timedelta
from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import threading
import sys
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = "survivorship_attestation.v1"
SUSPENSION_DATASET = "tw_trading_suspension"
HOLIDAY_DATASET = "tw_trading_holidays"
STATUS_CAPTURE_DATASET = "tw_market_status_capture"
VENUES = ("TWSE", "TPEx")
# Collector bundles built from dated official per-date all-market pages.
ALL_MARKET_BUNDLES: Mapping[str, str] = {
    "TWSE": "bundle://collector-tw-twse-price-history",
    "TPEx": "bundle://collector-tw-tpex-price-history",
}
MISSING_SUSPENSION_DATASET = (
    f"{SUSPENSION_DATASET}: official suspension records for each venue (TWSE TWTAWU, TPEx sprcHis) "
    "fetched for a range containing the window, with the per-session all-market pages stored together with "
    "their rows without a close"
)
MISSING_CALENDAR = (
    "official TWSE/TPEx holiday schedule (https://www.twse.com.tw/zh/holidaySchedule/holidaySchedule) "
    "to account for weekdays without a session"
)

# (session, venue) -> evidence mapping
Captures = Mapping[tuple[str, str], Mapping[str, Any]]

# Evidence summaries only, never prices or Arrow objects. Evict oldest first;
# a process restart clears all entries. No disk cache or background writer.
_WINDOW_CACHE_LIMIT = 8
_WINDOW_CACHE_BYTE_LIMIT = 8 * 1024 * 1024
_WINDOW_CACHE: OrderedDict[tuple, tuple[int, dict[str, Any]]] = OrderedDict()
_WINDOW_CACHE_LOCK = threading.Lock()
MAX_ATTESTATION_SESSIONS = 800
MAX_ATTESTATION_SPAN_DAYS = 1600


def _memo_size(value: Any) -> int:
    """Conservative Python-object size (shared strings counted each time)."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(_memo_size(k) + _memo_size(v) for k, v in value.items())
    elif isinstance(value, (tuple, list)):
        size += sum(_memo_size(v) for v in value)
    return size


def _memo_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _window_evidence(
    root: Path,
    window: Sequence[str],
    *,
    manifest_contents: bool = True,
    parsed_manifests: dict[str, dict[str, Any]] | None = None,
    parsed_aux_manifests: dict[str, dict[str, dict[str, Any]]] | None = None,
    force_run_files: bool = False,
):
    """Small manifests plus exact auxiliary file signatures; never opens Parquet.

    Include stored interior sessions even when omitted by the caller, so an
    omitted session cannot be concealed by a holiday record or a weekend.
    Lineage has its own signature because it supplies capture provenance.
    When an auxiliary dataset has keyed manifests, only the keyed manifests and
    keyed partitions are tracked (never scanning legacy run files).
    """
    from .daily_bars_store import LEGACY_KEYED_SUMMARY, file_content_signature, upgrade_keyed_manifest
    from .candidate_pool_market_feed import (
        _aux_keyed_manifest_paths,
        _aux_uses_keyed,
        _partitions,
        _run_file_partitions,
    )

    manifest_dir = root / "daily_bars" / "_manifest"
    stored = {p.name[5:-5] for p in manifest_dir.glob("date=*.json")
              if window[0] <= p.name[5:-5] <= window[-1]}
    manifests = []
    for session in sorted(stored | set(window)):
        path = manifest_dir / f"date={session}.json"
        lineage_path = root / "lineage" / f"date={session}.json"
        if not manifest_contents:
            # Only the in-process memo/race guard sees filesystem timestamps.
            manifests.append((session, _memo_signature(path), _memo_signature(lineage_path)))
            continue
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            if session in stored:
                raise OSError(f"day manifest disappeared for {session}")
            manifests.append((session, None, None, None))
            continue
        manifest = json.loads(raw)
        digest = manifest["content_digest"]
        if not isinstance(digest, str) or not digest:
            raise ValueError(f"day manifest has no content_digest for {session}")
        if parsed_manifests is not None:
            parsed_manifests[session] = manifest
        lineage = file_content_signature(lineage_path, manifest.get("lineage_file"))
        manifests.append((session, digest, len(raw), hashlib.sha256(raw).hexdigest(), lineage))
    prefix = str(root).rstrip("/") + "/"
    paths: dict[str, list[Path]] = {}
    dataset_sigs: dict[str, Any] = {}
    for dataset in (SUSPENSION_DATASET, HOLIDAY_DATASET, STATUS_CAPTURE_DATASET):
        if not force_run_files and _aux_uses_keyed(root, dataset):
            mpaths = _aux_keyed_manifest_paths(root, dataset)
            ppaths = _partitions(root, dataset)
            paths[dataset] = ppaths
            if not manifest_contents:
                dataset_sigs[dataset] = {
                    "mode": "keyed",
                    "manifests": [(str(p).removeprefix(prefix), _memo_signature(p)) for p in mpaths],
                    "parts": [(str(p).removeprefix(prefix), _memo_signature(p)) for p in ppaths],
                }
            else:
                aux_parsed: dict[str, dict[str, Any]] = {}
                aux_entries = []
                recorded = {}
                base = root / "keyed" / dataset
                for mpath in mpaths:
                    part = mpath.name[5:-5]
                    raw = mpath.read_bytes()
                    mobj = json.loads(raw)
                    cdigest = mobj.get("content_digest")
                    if not isinstance(cdigest, str) or not cdigest:
                        raise ValueError(f"keyed manifest has no content_digest for {dataset} {part}")
                    # Attestation is read-only. Normalize authenticated v1 summaries
                    # in memory so the old stat binding never enters the evidence.
                    summary = mobj.get("survivorship_summary")
                    if isinstance(summary, dict) and summary.get("schema_version") == LEGACY_KEYED_SUMMARY:
                        upgraded = upgrade_keyed_manifest(mobj, base)
                        if upgraded is None:
                            mobj.pop("survivorship_summary")
                        else:
                            mobj = upgraded
                        raw = json.dumps(mobj, sort_keys=True, separators=(",", ":")).encode()
                    for entry in mobj["files"]:
                        recorded[base / entry["path"]] = entry
                    aux_parsed[part] = mobj
                    aux_entries.append((part, cdigest, len(raw), hashlib.sha256(raw).hexdigest()))
                if parsed_aux_manifests is not None:
                    parsed_aux_manifests[dataset] = aux_parsed
                dataset_sigs[dataset] = {
                    "mode": "keyed",
                    "manifests": aux_entries,
                    "parts": [(str(p).removeprefix(prefix), file_content_signature(p, recorded.get(p)))
                              for p in ppaths],
                }
        else:
            ps = _run_file_partitions(root, dataset)
            paths[dataset] = ps
            signature = file_content_signature if manifest_contents else _memo_signature
            dataset_sigs[dataset] = [(str(p).removeprefix(prefix), signature(p)) for p in ps]
    signature = {"today": date.today().isoformat(), "sessions": list(window), "day_manifests": manifests,
                 "datasets": dataset_sigs}
    digest = hashlib.sha256(json.dumps(signature, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return digest, stored, paths


def _window_failure(window: Sequence[str], reason: str, *, digest: str | None = None,
                    gaps: Sequence[Mapping[str, str]] = ()) -> dict[str, Any]:
    block = _evidence(False, [], list(gaps), [], [reason])
    return {"schema_version": SCHEMA_VERSION, "store": "daily_bars", "evidence_digest": digest,
            "includes_delisted": False, "includes_suspended": False,
            "window": {"first": window[0] if window else None, "last": window[-1] if window else None,
                       "sessions": len(window)}, "delisted": deepcopy(block), "suspended": deepcopy(block)}


def attest_daily_bars_window(root: str | Path, sessions: Sequence[str], *,
                           symbols: Sequence[str] | None = None) -> dict[str, Any]:
    """Read-only source-owned attestation of exactly these ISO trading sessions.

    Returns ``survivorship_attestation.v1`` plus ``store='daily_bars'`` and
    ``evidence_digest``. Empty, invalid, unordered, duplicate or over-limit
    windows and read errors return both flags false with reasons, never raise.
    Limits: 800 sessions / 1600 calendar days. A hit checks manifests and
    suspension/holiday signatures without reading Parquet. Successful reads
    (including evidence gaps) occupy at most eight / 8 MiB in-process memo entries;
    failures are never memoised. Returned dictionaries are caller-owned.
    Optional ``symbols`` (1..500 qualified Taiwan codes) projects non-traded
    symbol details only. All dates, both venues, calendar and suspension-range
    evidence remain mandatory. Omission preserves the full-market response.
    """
    window: list[str] = []
    digest = None
    fast_digest = None
    resolved = None
    try:
        if isinstance(sessions, (str, bytes)) or not isinstance(sessions, Sequence):
            raise ValueError("sessions must be an exact list of ISO dates")
        if not 1 <= len(sessions) <= MAX_ATTESTATION_SESSIONS:
            raise ValueError(f"sessions must contain 1..{MAX_ATTESTATION_SESSIONS} dates")
        for session in sessions:
            if not isinstance(session, str) or date.fromisoformat(session).isoformat() != session:
                raise ValueError("sessions must contain canonical ISO dates")
        window = list(sessions)
        if any(a >= b for a, b in zip(window, window[1:])):
            raise ValueError("sessions must be sorted ascending without duplicates")
        if (date.fromisoformat(window[-1]) - date.fromisoformat(window[0])).days > MAX_ATTESTATION_SPAN_DAYS:
            raise ValueError(f"window exceeds {MAX_ATTESTATION_SPAN_DAYS} calendar days")
        selected = None
        if symbols is not None:
            from .candidate_pool_market_feed import _canonical
            from .daily_bars_reader import MAX_SYMBOLS

            if isinstance(symbols, (str, bytes)) or not isinstance(symbols, Sequence) or not 1 <= len(symbols) <= MAX_SYMBOLS:
                raise ValueError(f"symbols must contain 1..{MAX_SYMBOLS} qualified Taiwan codes")
            canonical = [_canonical(s) if isinstance(s, str) else None for s in symbols]
            if any(s is None for s in canonical):
                raise ValueError("symbols must contain qualified Taiwan codes")
            selected = frozenset(s.rsplit('.', 1)[0] + ('.TWSE' if s.endswith('.TW') else '.TPEx') for s in canonical)
        root = resolved = Path(root).resolve()
        # Large manifests can themselves take >1 s to parse across 486 days.
        # The fast key checks every individual manifest/lineage file (size,
        # nanosecond mtime AND ctime) plus every auxiliary partition, without
        # opening those files. A miss binds the actual manifest content digests.
        fast_digest, stored, paths = _window_evidence(root, window, manifest_contents=False)
        projection = tuple(sorted(selected)) if selected is not None else None
        key = (str(root), fast_digest, projection)
        with _WINDOW_CACHE_LOCK:
            cached = _WINDOW_CACHE.get(key)
            if cached is not None:
                return deepcopy(cached[1])
        parsed_manifests: dict[str, dict[str, Any]] = {}
        parsed_aux_manifests: dict[str, dict[str, dict[str, Any]]] = {}
        digest, stored, paths = _window_evidence(
            root, window, parsed_manifests=parsed_manifests, parsed_aux_manifests=parsed_aux_manifests,
        )
        if selected is not None:
            digest = hashlib.sha256(json.dumps([digest, projection], separators=(",", ":")).encode()).hexdigest()
        from .candidate_pool_market_feed import (
            _read_captures_from_daily_bars,
            _read_closed_days,
            _read_closed_days_from_store,
            _read_status_observations_from_store,
            _suspension_captures_from_store,
        )

        status_observations = _read_status_observations_from_store(
            root, parsed_manifests=parsed_aux_manifests.get(STATUS_CAPTURE_DATASET),
        )
        # The non-traded symbols are exposed per session and venue (additive ``suspended.non_traded``), so the
        # capture read keeps them; the memo holds only the result and is bounded by _WINDOW_CACHE_BYTE_LIMIT.
        captures = _read_captures_from_daily_bars(
            root, [s for s in window if s in stored],
            include_symbols=True, symbols=selected,
            parsed_manifests=parsed_manifests,
            status_observations=status_observations,
        )
        known, unknown = _suspension_captures_from_store(
            root, window, captures,
            symbols=selected,
            parsed_manifests=parsed_aux_manifests.get(SUSPENSION_DATASET),
        )
        if getattr(_read_closed_days, "__name__", "") == "_read_closed_days":
            closed_days = _read_closed_days_from_store(
                root,
                parsed_holiday_manifests=parsed_aux_manifests.get(HOLIDAY_DATASET),
                status_observations=status_observations,
            )
        else:
            closed_days = _read_closed_days(paths[HOLIDAY_DATASET], paths[STATUS_CAPTURE_DATASET])
        result = attest_survivorship(window, captures, known, closed_days, suspension_unknown=unknown)
        omitted = sorted(stored - set(window))
        if omitted:
            result["delisted"]["gaps"].extend(
                {"session": s, "reason": "stored session omitted from requested window"} for s in omitted)
            for name in ("delisted", "suspended"):
                result[name]["attested"] = False
                result[name]["reasons"].append("requested window omits stored sessions")
            result["includes_delisted"] = result["includes_suspended"] = False
        result.update(store="daily_bars", evidence_digest=digest)
        if selected is not None:
            result["symbol_projection"] = list(projection)
        # Do not publish a mixed snapshot if an ingest/retention rewrite raced
        # the evidence read. The caller can retry against the new signatures.
        if _window_evidence(root, window, manifest_contents=False)[0] != fast_digest:
            return _window_failure(window, "evidence changed during attestation; retry the window")
        size = _memo_size(result) + _memo_size(key)
        with _WINDOW_CACHE_LOCK:
            if size <= _WINDOW_CACHE_BYTE_LIMIT:
                _WINDOW_CACHE[key] = (size, deepcopy(result))
                while (len(_WINDOW_CACHE) > _WINDOW_CACHE_LIMIT or
                       sum(item[0] for item in _WINDOW_CACHE.values()) > _WINDOW_CACHE_BYTE_LIMIT):
                    _WINDOW_CACHE.popitem(last=False)
        return result
    except Exception as exc:  # Public diagnostic reads must never escape into discovery.
        if fast_digest is not None and resolved is not None:
            # A concurrent write_day replacement can surface as a read error (e.g. DailyBarsCorrupt on a
            # size check); if the signatures moved, this is a retryable race, not permanent corruption.
            try:
                changed = _window_evidence(resolved, window, manifest_contents=False)[0] != fast_digest
            except Exception:
                changed = False
            if changed:
                return _window_failure(window, "evidence changed during attestation; retry the window")
        return _window_failure(window, f"daily_bars window attestation refused: {type(exc).__name__}: {exc}",
                               digest=digest)


def _interior_weekdays(first: date, last: date, accounted: set[str]) -> list[str]:
    out, day = [], first
    while day <= last:
        if day.weekday() < 5 and day.isoformat() not in accounted:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _coverage(
    sessions: Sequence[str], captures: Captures, causes: Mapping[tuple[str, str], str] | None = None,
) -> tuple[list[str], list[dict[str, str]], list[str]]:
    covered, gaps, refs = [], [], set()
    for session in sessions:
        missing = [v for v in VENUES if (session, v) not in captures]
        if missing:
            why = "; ".join((causes or {}).get((session, v)) or f"no stored capture for {v}" for v in missing)
            gaps.append({"session": session, "reason": why})
            continue
        covered.append(session)
        refs.update(str(captures[(session, v)]["ref"]) for v in VENUES)
    return covered, gaps, sorted(refs)


def _evidence(attested: bool, covered: list[str], gaps: list[Any], refs: list[str], reasons: list[str],
              **extra: Any) -> dict[str, Any]:
    return {"attested": attested, "sessions_covered": len(covered),
            "first_session": covered[0] if covered else None, "last_session": covered[-1] if covered else None,
            "evidence_refs": refs, "gaps": gaps, "reasons": reasons, **extra}


def _non_traded(window: Sequence[str], suspension_captures: Captures) -> dict[str, Any]:
    """Per session and venue, the non-traded symbols the suspension evidence already computed.

    ``no_close_row`` lists symbols on the venue's all-market page without a close and ``suspension_record``
    those inside a listed official suspension; ``ref`` is the provenance of both inputs. Sessions without
    any such symbol are omitted. ``status_unknown`` lists the (venue, session) pairs for which neither input
    is known: absence there means nothing, and a consumer must not treat it as "traded".
    """
    sessions: dict[str, dict[str, Any]] = {}
    unknown: dict[str, list[str]] = {}
    for session in window:
        for venue in VENUES:
            capture = suspension_captures.get((session, venue))
            if capture is None:
                unknown.setdefault(venue, []).append(session)
                continue
            no_close, record = capture.get("no_close_row"), capture.get("suspension_record")
            if no_close or record:
                sessions.setdefault(session, {})[venue] = {
                    "ref": str(capture.get("ref") or ""),
                    "no_close_row": list(no_close or ()), "suspension_record": list(record or ())}
    return {"sessions": sessions, "status_unknown": unknown}


def attest_survivorship(
    sessions: Iterable[str], price_captures: Captures, suspension_captures: Captures,
    closed_days: Mapping[str, Mapping[str, Any]] | None = None,
    suspension_unknown: Mapping[tuple[str, str], str] | None = None,
) -> dict[str, Any]:
    """Return the attestation; a flag is true only when the evidence is complete."""
    window = sorted(set(sessions))
    if not window:
        empty = _evidence(False, [], [], [], ["window has no sessions"])
        return {"schema_version": SCHEMA_VERSION, "includes_delisted": False, "includes_suspended": False,
                "window": {"first": None, "last": None, "sessions": 0}, "delisted": empty, "suspended": empty}

    covered, gaps, refs = _coverage(window, price_captures)
    closed = dict(closed_days or {})
    calendar_gaps = _interior_weekdays(
        date.fromisoformat(window[0]), date.fromisoformat(window[-1]), set(window) | set(closed))
    refs = sorted({*refs, *(str(closed[d]["ref"]) for d in closed if window[0] <= d <= window[-1])})
    reasons = []
    if gaps:
        reasons.append(f"{len(gaps)} session(s) lack an all-market capture for a venue")
    if calendar_gaps:
        reasons.append(
            f"{len(calendar_gaps)} weekday(s) inside the window have no stored session ({calendar_gaps[0]}..): "
            f"cannot be accounted for without the {MISSING_CALENDAR}")
        gaps = [*gaps, *({"session": d, "reason": "weekday without stored session"} for d in calendar_gaps)]
    delisted = not gaps
    delisted_block = _evidence(delisted, covered, gaps, refs, reasons)

    s_covered, s_gaps, s_refs = _coverage(window, suspension_captures, suspension_unknown)
    s_reasons = []
    missing = None
    if not suspension_captures:
        missing = MISSING_SUSPENSION_DATASET
        s_reasons.append(f"missing official dataset {missing}")
    elif s_gaps:
        s_reasons.append(f"{len(s_gaps)} session(s) lack a suspension capture for a venue")
    suspended = bool(suspension_captures) and not s_gaps and delisted
    if suspension_captures and not delisted:
        s_reasons.append("suspension evidence is only attested for a window without price-capture gaps")
    suspended_block = _evidence(suspended, s_covered, s_gaps, s_refs, s_reasons,
                                **({"missing_dataset": missing} if missing else {}))
    suspended_block["non_traded"] = _non_traded(window, suspension_captures)
    return {"schema_version": SCHEMA_VERSION, "includes_delisted": delisted, "includes_suspended": suspended,
            "window": {"first": window[0], "last": window[-1], "sessions": len(window)},
            "delisted": delisted_block, "suspended": suspended_block}


def attest_daily_bars_window_full(
    root: str | Path,
    sessions: Sequence[str],
    *,
    symbols: Sequence[str] | None = None,
    aux_source: str = "auto",
) -> dict[str, Any]:
    """Read-only full-path computation bypassing per-day/per-date write-time summaries.

    Used for equivalence verification and the read-only hosted ``--compare-full`` /
    ``--compare-run-files`` probes. ``aux_source='auto'`` bypasses summaries on the
    active store; ``aux_source='run_files'`` forces reading legacy normalized run files.
    Does not read or populate ``_WINDOW_CACHE`` and never writes to storage.
    """
    window: list[str] = []
    digest = None
    try:
        if aux_source not in ("auto", "run_files"):
            raise ValueError(f"aux_source must be 'auto' or 'run_files', got {aux_source!r}")
        force_run_files = aux_source == "run_files"
        if isinstance(sessions, (str, bytes)) or not isinstance(sessions, Sequence):
            raise ValueError("sessions must be an exact list of ISO dates")
        if not 1 <= len(sessions) <= MAX_ATTESTATION_SESSIONS:
            raise ValueError(f"sessions must contain 1..{MAX_ATTESTATION_SESSIONS} dates")
        for session in sessions:
            if not isinstance(session, str) or date.fromisoformat(session).isoformat() != session:
                raise ValueError("sessions must contain canonical ISO dates")
        window = list(sessions)
        if any(a >= b for a, b in zip(window, window[1:])):
            raise ValueError("sessions must be sorted ascending without duplicates")
        if (date.fromisoformat(window[-1]) - date.fromisoformat(window[0])).days > MAX_ATTESTATION_SPAN_DAYS:
            raise ValueError(f"window exceeds {MAX_ATTESTATION_SPAN_DAYS} calendar days")
        selected = None
        if symbols is not None:
            from .candidate_pool_market_feed import _canonical
            from .daily_bars_reader import MAX_SYMBOLS

            if isinstance(symbols, (str, bytes)) or not isinstance(symbols, Sequence) or not 1 <= len(symbols) <= MAX_SYMBOLS:
                raise ValueError(f"symbols must contain 1..{MAX_SYMBOLS} qualified Taiwan codes")
            canonical = [_canonical(s) if isinstance(s, str) else None for s in symbols]
            if any(s is None for s in canonical):
                raise ValueError("symbols must contain qualified Taiwan codes")
            selected = frozenset(s.rsplit('.', 1)[0] + ('.TWSE' if s.endswith('.TW') else '.TPEx') for s in canonical)
        root = Path(root).resolve()
        fast_digest, _, _ = _window_evidence(root, window, manifest_contents=False, force_run_files=force_run_files)
        digest, stored, _paths = _window_evidence(root, window, force_run_files=force_run_files)
        projection = tuple(sorted(selected)) if selected is not None else None
        if selected is not None:
            digest = hashlib.sha256(json.dumps([digest, projection], separators=(",", ":")).encode()).hexdigest()
        from .candidate_pool_market_feed import (
            _read_captures_from_daily_bars,
            _read_closed_days_from_store,
            _read_status_observations_from_store,
            _suspension_captures_from_store,
        )

        status_observations = _read_status_observations_from_store(
            root, use_summaries=False, force_run_files=force_run_files,
        )
        captures = _read_captures_from_daily_bars(
            root, [s for s in window if s in stored],
            include_symbols=True, symbols=selected, use_summaries=False,
            status_observations=status_observations,
        )
        known, unknown = _suspension_captures_from_store(
            root, window, captures, symbols=selected,
            use_summaries=False, force_run_files=force_run_files,
        )
        closed_days = _read_closed_days_from_store(
            root, use_summaries=False, status_observations=status_observations, force_run_files=force_run_files,
        )
        result = attest_survivorship(window, captures, known, closed_days, suspension_unknown=unknown)
        omitted = sorted(stored - set(window))
        if omitted:
            result["delisted"]["gaps"].extend(
                {"session": s, "reason": "stored session omitted from requested window"} for s in omitted)
            for name in ("delisted", "suspended"):
                result[name]["attested"] = False
                result[name]["reasons"].append("requested window omits stored sessions")
            result["includes_delisted"] = result["includes_suspended"] = False
        result.update(store="daily_bars", evidence_digest=digest)
        if selected is not None:
            result["symbol_projection"] = list(projection)
        if _window_evidence(root, window, manifest_contents=False, force_run_files=force_run_files)[0] != fast_digest:
            return _window_failure(window, "evidence changed during attestation; retry the window")
        return result
    except Exception as exc:
        return _window_failure(window, f"daily_bars window attestation refused: {type(exc).__name__}: {exc}",
                               digest=digest)


def _measure_main() -> int:
    """Executable read-only cold/warm acceptance probe, run in a fresh process.

    python -m services.source_ingestion.survivorship_attestation ROOT
    Run inside the deployed image with a read-only data mount and no network.
    Prints evidence to stdout only; no API call, job, or persistent writer.
    """
    import argparse
    import resource
    import time

    parser = argparse.ArgumentParser(description="Measure exact full-store survivorship attestation")
    parser.add_argument("root", type=Path)
    parser.add_argument("--symbols", nargs="+", help="Project non-traded details to these qualified codes; coverage stays all-market")
    parser.add_argument("--first-session", help="Inclusive ISO window start (default: first stored session)")
    parser.add_argument("--last-session", help="Inclusive ISO window end (default: last stored session)")
    parser.add_argument("--recollection-inventory", action="store_true", help="Print read-only planning input; no requests")
    parser.add_argument("--require-complete", action="store_true", help="Fail unless both survivorship flags are attested")
    parser.add_argument("--cold-budget-seconds", type=float, default=90.0, help="Cold-read wall-time budget in seconds (default: 90)")
    parser.add_argument("--cold-disk-budget-mb", type=float, default=None, help="Optional cold-read disk-I/O budget in MB (from ru_inblock)")
    parser.add_argument("--compare-full", action="store_true", help="Compare summary read against old full path (flags, gaps, full payload)")
    parser.add_argument("--compare-run-files", action="store_true", help="Compare active keyed read against legacy normalized run files (flags, gaps, non_traded)")
    parser.add_argument("--no-warm", action="store_true", help="Skip warm-memo check (for full-market windows larger than the 8 MiB memo)")
    parser.add_argument("--omit-attestation", action="store_true", help="Print summary metrics without the full attestation payload")
    args = parser.parse_args()
    # Enumerate directly: do not import the builder or Arrow before the cold measurement.
    sessions = sorted(p.name[5:-5] for p in (args.root / "daily_bars" / "_manifest").glob("date=*.json"))
    if args.first_session:
        date.fromisoformat(args.first_session)
        sessions = [s for s in sessions if s >= args.first_session]
    if args.last_session:
        date.fromisoformat(args.last_session)
        sessions = [s for s in sessions if s <= args.last_session]
    if args.recollection_inventory:
        from .candidate_pool_market_feed import _read_captures_from_daily_bars, _read_closed_days_from_store

        captures = _read_captures_from_daily_bars(args.root, sessions, include_symbols=False)
        # Include days the venue-capture repair has yet to restore. This scans
        # directory names only, never the 13 GB of price run bodies.
        sessions = sorted(set(sessions) | {p.name[5:] for p in (args.root / "normalized" / "tw_price_daily").glob("date=*")})
        closed = _read_closed_days_from_store(args.root)
        print(json.dumps({"sessions": sessions,
                          "status_known": {v: sorted(s for (s, venue), cap in captures.items()
                                                     if venue == v and cap.get("non_traded") is not None) for v in VENUES},
                          "closed_days": sorted(d for d in closed if sessions and sessions[0] <= d <= sessions[-1])},
                         sort_keys=True))
        return 0 if sessions else 1
    ru_before = resource.getrusage(resource.RUSAGE_SELF)
    baseline = ru_before.ru_maxrss / 1024
    start = time.perf_counter()
    cold = attest_daily_bars_window(args.root, sessions, symbols=args.symbols)
    cold_seconds = time.perf_counter() - start
    ru_after = resource.getrusage(resource.RUSAGE_SELF)
    peak = ru_after.ru_maxrss / 1024
    cold_inblocks = max(0, ru_after.ru_inblock - ru_before.ru_inblock)
    cold_disk_read_mb = round(cold_inblocks * 512 / (1000 * 1000), 3)
    warm_seconds = 0.0
    reads: list[bool] = []
    if not args.no_warm:
        # Instrument all Parquet entry points, so the warm probe proves zero reads.
        import pyarrow.parquet as pq

        def refuse(*args, **kwargs):
            reads.append(True)
            raise RuntimeError("warm memo opened Parquet")

        orig_pf, orig_rt = pq.ParquetFile, pq.read_table
        pq.ParquetFile = pq.read_table = refuse
        try:
            start = time.perf_counter()
            warm = attest_daily_bars_window(args.root, sessions, symbols=args.symbols)
            warm_seconds = time.perf_counter() - start
        finally:
            pq.ParquetFile, pq.read_table = orig_pf, orig_rt
        warm_ok = bool(_WINDOW_CACHE and cold == warm and not reads and warm_seconds < 1)
    else:
        warm_ok = True
    passed = bool(sessions and cold.get("evidence_digest") and cold_seconds <= args.cold_budget_seconds and warm_ok)
    if args.cold_disk_budget_mb is not None:
        passed = passed and cold_disk_read_mb <= args.cold_disk_budget_mb
    if args.require_complete:
        passed = passed and cold["includes_delisted"] is True and cold["includes_suspended"] is True
    full_comparison: dict[str, Any] | None = None
    if args.compare_full:
        full_start = time.perf_counter()
        full = attest_daily_bars_window_full(args.root, sessions, symbols=args.symbols)
        full_seconds = time.perf_counter() - full_start
        flags_gaps_match = (
            cold.get("includes_delisted") == full.get("includes_delisted")
            and cold.get("includes_suspended") == full.get("includes_suspended")
            and cold.get("delisted", {}).get("gaps") == full.get("delisted", {}).get("gaps")
            and cold.get("suspended", {}).get("gaps") == full.get("suspended", {}).get("gaps")
        )
        exact_match = cold == full
        full_comparison = {
            "full_seconds": round(full_seconds, 3),
            "flags_gaps_match": flags_gaps_match,
            "exact_match": exact_match,
        }
        passed = passed and flags_gaps_match and exact_match
    run_files_comparison: dict[str, Any] | None = None
    if args.compare_run_files:
        rf_start = time.perf_counter()
        rf_full = attest_daily_bars_window_full(args.root, sessions, symbols=args.symbols, aux_source="run_files")
        rf_seconds = time.perf_counter() - rf_start
        rf_flags_gaps_match = (
            cold.get("includes_delisted") == rf_full.get("includes_delisted")
            and cold.get("includes_suspended") == rf_full.get("includes_suspended")
            and cold.get("delisted", {}).get("gaps") == rf_full.get("delisted", {}).get("gaps")
            and cold.get("suspended", {}).get("gaps") == rf_full.get("suspended", {}).get("gaps")
            and cold.get("delisted", {}).get("reasons") == rf_full.get("delisted", {}).get("reasons")
            and cold.get("suspended", {}).get("reasons") == rf_full.get("suspended", {}).get("reasons")
        )
        rf_non_traded_match = cold.get("suspended", {}).get("non_traded") == rf_full.get("suspended", {}).get("non_traded")
        run_files_comparison = {
            "run_files_seconds": round(rf_seconds, 3),
            "flags_gaps_match": rf_flags_gaps_match,
            "non_traded_match": rf_non_traded_match,
        }
        passed = passed and rf_flags_gaps_match and rf_non_traded_match
    payload: dict[str, Any] = {
        "probe": "source_survivorship_window_read.v1", "passed": passed,
        "cold_seconds": cold_seconds, "cold_budget_seconds": args.cold_budget_seconds,
        "cold_inblocks": cold_inblocks, "cold_disk_read_mb": cold_disk_read_mb,
        "warm_seconds": warm_seconds,
        "baseline_rss_mib": baseline, "process_peak_rss_mib": peak,
        "function_peak_increment_mib": max(0, peak - baseline),
        "function_process_fits_256_mib": peak < 256,
        "consumer_dataset_headroom_mib": 256 - peak,
        "warm_parquet_reads": len(reads), "memo_entries": len(_WINDOW_CACHE),
        "memo_bytes_upper_bound": sum(item[0] for item in _WINDOW_CACHE.values()),
        "includes_delisted": cold.get("includes_delisted"),
        "includes_suspended": cold.get("includes_suspended"),
        "evidence_digest": cold.get("evidence_digest"),
        "window": cold.get("window"),
    }
    if args.cold_disk_budget_mb is not None:
        payload["cold_disk_budget_mb"] = args.cold_disk_budget_mb
    if full_comparison is not None:
        payload["full_comparison"] = full_comparison
    if run_files_comparison is not None:
        payload["run_files_comparison"] = run_files_comparison
    if not args.omit_attestation:
        payload["attestation"] = cold
    print(json.dumps(payload, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(_measure_main())
