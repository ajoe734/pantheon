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
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = "survivorship_attestation.v1"
SUSPENSION_DATASET = "tw_trading_suspension"
HOLIDAY_DATASET = "tw_trading_holidays"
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
_WINDOW_CACHE: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_WINDOW_CACHE_LOCK = threading.Lock()
MAX_ATTESTATION_SESSIONS = 800
MAX_ATTESTATION_SPAN_DAYS = 1600


def _file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _window_evidence(root: Path, window: Sequence[str]):
    """Small manifests plus exact auxiliary file signatures; never opens Parquet.

    Include stored interior sessions even when omitted by the caller, so an
    omitted session cannot be concealed by a holiday record or a weekend.
    Lineage has its own signature because it supplies capture provenance.
    """
    from .candidate_pool_market_feed import _partitions

    manifest_dir = root / "daily_bars" / "_manifest"
    stored = {p.name[5:-5] for p in manifest_dir.glob("date=*.json")
              if window[0] <= p.name[5:-5] <= window[-1]}
    manifests = []
    for session in sorted(stored | set(window)):
        path = manifest_dir / f"date={session}.json"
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
        manifests.append((session, digest, hashlib.sha256(raw).hexdigest(),
                          _file_signature(root / "lineage" / f"date={session}.json")))
    paths = {dataset: _partitions(root, dataset) for dataset in (SUSPENSION_DATASET, HOLIDAY_DATASET)}
    signature = {"sessions": list(window), "day_manifests": manifests,
                 "datasets": {d: [(p.relative_to(root).as_posix(), _file_signature(p)) for p in ps]
                              for d, ps in paths.items()}}
    digest = hashlib.sha256(json.dumps(signature, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return digest, stored, paths


def _window_failure(window: Sequence[str], reason: str, *, digest: str | None = None,
                    gaps: Sequence[Mapping[str, str]] = ()) -> dict[str, Any]:
    block = _evidence(False, [], list(gaps), [], [reason])
    return {"schema_version": SCHEMA_VERSION, "store": "daily_bars", "evidence_digest": digest,
            "includes_delisted": False, "includes_suspended": False,
            "window": {"first": window[0] if window else None, "last": window[-1] if window else None,
                       "sessions": len(window)}, "delisted": deepcopy(block), "suspended": deepcopy(block)}


def attest_daily_bars_window(root: str | Path, sessions: Sequence[str]) -> dict[str, Any]:
    """Read-only source-owned attestation of exactly these ISO trading sessions.

    Returns ``survivorship_attestation.v1`` plus ``store='daily_bars'`` and
    ``evidence_digest``. Empty, invalid, unordered, duplicate or over-limit
    windows and read errors return both flags false with reasons, never raise.
    Limits: 800 sessions / 1600 calendar days. A hit checks manifests and
    suspension/holiday signatures without reading Parquet. Successful reads
    (including evidence gaps) occupy at most eight in-process memo entries;
    failures are never memoised. Returned dictionaries are caller-owned.
    """
    window: list[str] = []
    digest = None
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
        root = Path(root).resolve()
        digest, stored, paths = _window_evidence(root, window)
        key = (str(root), digest)
        with _WINDOW_CACHE_LOCK:
            cached = _WINDOW_CACHE.get(key)
            if cached is not None:
                return deepcopy(cached)
        from .candidate_pool_market_feed import (
            _read_captures_from_daily_bars, _read_closed_days, _suspension_captures)

        captures = _read_captures_from_daily_bars(root, [s for s in window if s in stored])
        known, unknown = _suspension_captures(paths[SUSPENSION_DATASET], window, captures)
        result = attest_survivorship(window, captures, known, _read_closed_days(paths[HOLIDAY_DATASET]),
                                     suspension_unknown=unknown)
        omitted = sorted(stored - set(window))
        if omitted:
            result["delisted"]["gaps"].extend(
                {"session": s, "reason": "stored session omitted from requested window"} for s in omitted)
            for name in ("delisted", "suspended"):
                result[name]["attested"] = False
                result[name]["reasons"].append("requested window omits stored sessions")
            result["includes_delisted"] = result["includes_suspended"] = False
        result.update(store="daily_bars", evidence_digest=digest)
        # Do not publish a mixed snapshot if an ingest/retention rewrite raced
        # the evidence read. The caller can retry against the new signatures.
        if _window_evidence(root, window)[0] != digest:
            return _window_failure(window, "evidence changed during attestation; retry the window")
        with _WINDOW_CACHE_LOCK:
            _WINDOW_CACHE[key] = deepcopy(result)
            while len(_WINDOW_CACHE) > _WINDOW_CACHE_LIMIT:
                _WINDOW_CACHE.popitem(last=False)
        return result
    except Exception as exc:  # Public diagnostic reads must never escape into discovery.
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
    return {"schema_version": SCHEMA_VERSION, "includes_delisted": delisted, "includes_suspended": suspended,
            "window": {"first": window[0], "last": window[-1], "sessions": len(window)},
            "delisted": delisted_block, "suspended": suspended_block}
