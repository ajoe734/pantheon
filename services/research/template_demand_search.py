"""Persona demand driven AlphaTemplate compilation and §10 admission.

Only registered time-series templates are considered. Market observations and
the market boundary come from the governed market dataset owner (never from a
persona symbol list); this module never fills missing inputs. Passing artifacts
remain paper research candidates, not approved pool members.

A convention-bearing receipt pins the choice for the demand across snapshots.
Legacy positive-only attempts can migrate to the rank convention once.
"""
from __future__ import annotations

import copy
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import logging
import math
import os
from pathlib import Path
from queue import Queue
import threading
import time
from typing import Any, Callable, Collection, Mapping, Sequence

from services.execution.shioaji_adapter import normalize_taiwan_symbol
from services.registry.alpha_template import (
    AlphaTemplateValidationError,
    alpha_template_definition_checksum,
    evaluate_alpha_template_series,
    validate_alpha_template,
)
from services.registry.candidate_pool import (
    GATE_MARKET_FUNDAMENTAL_DATASETS,
    GATE_MARKET_FUNDAMENTAL_FIELDS,
    market_survivorship_attested,
    missing_survivorship_attestations,
)
from services.registry.strategy_artifact import validate_strategy_artifact
from services.source_ingestion.candidate_pool_market_feed import _PRICE_LIKE as _DAILY_PRICE_LIKE_DATASETS
from services.source_ingestion.hypothesis_compiler import _default_constant, _pair_defaults, attach_default_market_screen
from services.source_ingestion.survivorship_attestation import attest_daily_bars_window

FAMILY_TRIAL_BUDGET = 500
# One search per open demand per day (TEMPLATE-SEARCH-RUN-BUDGET-20261224). A demand lives 30 days, about 21
# trading days, and there are 171 registered templates: at 1 evaluation a day it reaches 21 of them, at 10 a day
# 210, so all 171 are reachable in 18 trading days. Reused receipts take no evaluation and are not counted.
RUN_BUDGET = 10
# No further evaluation starts once this long has passed since the search began (set-up and registration
# retries included). 10 evaluations at the 56 s measured for a 60x501 market are 560 s. An evaluation started
# just before the limit still finishes well inside template_search_process.TIMEOUT_SECONDS (1200 s).
RUN_TIME_BUDGET_SECONDS = 600.0
# Hard guards on one template evaluation (TEMPLATE-SEARCH-MARKET-BOUNDARY-20261125, re-derived by
# TEMPLATE-SEARCH-SCREEN-REPLAY-LINEAR-20261202 after the screen replay parses and indexes each bar once):
# 1. Template-search memory: cold bound covers the 563 MiB hosted-shape replay.
#    Each fresh interpreter counts both its own and the waiting service’s resident pages.
#    The cold bound is reserved before the first evaluation of a search process. Later evaluations in the same process
#    already hold the market and reserve the 448 MiB increment (TEMPLATE-SEARCH-RUN-BUDGET-20261224: at 60x487 the
#    child rests near 715 MiB and the largest growth of one later evaluation was about 265 MiB). The independent
#    revalidation worker uses the same 448 MiB export.
# 2. Symbol-day guard (second bound): the replay is linear in bars (0.156 ms/symbol-day at 60x240 and 0.180 ms at
#    60x485, ratio 1.15); complete evaluate_template_candidate runs took 19.8-22.2 s at 20x487, 36.1-37.8 s at 40x487,
#    45.2-46.7 s at 50x487, and 52.6-54.1 s at 58x487 (OLS 3.28 s + 1.757 ms/symbol-day -> 56.10 s at hosted 60x501
#    and 58.10 s at 60x520; screened+control diagnostic 157.6 s at 58x487 under load 5.9-9.6), well within the 287 s at
#    which the former 10x520 bound (5,200 symbol-days) was measured. MAX_EVALUATION_SYMBOL_DAYS is set to 31,200
#    (60x520, +10.5% above measured 58x487), admitting hosted 60x500 and observed 60x501 (30,060) plus 2-year calendar
#    variance; any boundary above either guard is refused before compiling or spending a trial, never truncated.
# Service cap evidence: docs/deployment/evidence/TEMPLATE-SEARCH-SCREEN-REPLAY-LINEAR-20261202/evidence.json.
# The source-attestation preflight runs before either resource guard.
EVALUATION_MEMORY_INCREMENT_BYTES = 448 * 1024 * 1024
SEARCH_COLD_BYTES = 640 * 1024 * 1024
DEFAULT_MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
MEMORY_LIMIT_ENV = "RESEARCH_TEMPLATE_SEARCH_MEMORY_LIMIT_BYTES"
CGROUP_MEMORY_MAX_PATH = Path("/sys/fs/cgroup/memory.max")
PROC_STATM_PATH = Path("/proc/self/statm")
MAX_EVALUATION_SYMBOL_DAYS = 31200
_UNSET = object()
_LOGGER = logging.getLogger(__name__)
# Provisional bound authorized by the RC2 coordinator (2026-11-30): the real
# hosted combined cold read took 64.399 s; allow 25.601 s margin (39.8%). No
# deployed p95 is available. Timeouts fail closed; never extend per template.
SURVIVORSHIP_READ_TIMEOUT_SECONDS = 90.0
SURVIVORSHIP_REFUSAL_MAX_CHARS = 2048
# At most one outstanding evidence read per process, including after timeout.
# Python cannot cancel a synchronous in-process owner read. Late results are
# discarded; subsequent runs fail closed while that read remains in flight.
_SURVIVORSHIP_READ_SLOT = threading.BoundedSemaphore(1)
# One normalized pair only (no bars, gaps or evidence arrays); accessed under
# the read slot. The owner is still called to invalidate evidence on every run.
_SURVIVORSHIP_MEMO: dict = {}


def _survivorship_failure(sessions: list[str], reason: str) -> dict:
    block = {"attested": False, "reasons": [reason], "gaps": []}
    return {"schema_version": "survivorship_attestation.v1", "store": "daily_bars",
            "evidence_digest": None, "includes_delisted": False, "includes_suspended": False,
            "window": {"first": sessions[0], "last": sessions[-1], "sessions": len(sessions)},
            "delisted": copy.deepcopy(block), "suspended": copy.deepcopy(block)}


def _validated_survivorship(owner: Mapping, sessions: list[str], memo: dict) -> dict:
    """One-entry flags memo; always re-read the owner before checking it.

    The public API returns first/last/count; the full list passed to that API is
    bound into its evidence_digest. Retain that exact list in our key as well.
    Never shortcut the source's evidence invalidation using a dataset id.
    """
    expected = {"first": sessions[0], "last": sessions[-1], "sessions": len(sessions)}
    if owner.get("window") != expected:
        result = copy.deepcopy(dict(owner))
        result["includes_delisted"] = result["includes_suspended"] = False
        for name in ("delisted", "suspended"):
            block = result.setdefault(name, {})
            block["attested"] = False
            block["reasons"] = [*(block.get("reasons") or []), "survivorship_window_mismatch"]
        memo.clear()
        return result
    digest = owner.get("evidence_digest")
    if not isinstance(digest, str) or not digest:
        memo.clear()
        result = copy.deepcopy(dict(owner))
        result["includes_delisted"] = result["includes_suspended"] = False
        for name in ("delisted", "suspended"):
            block = result.setdefault(name, {})
            block["attested"] = False
            block["reasons"] = [*(block.get("reasons") or []), "survivorship_read_error:MissingEvidenceDigest"]
        return result
    key = (tuple(sessions), digest)
    flags = (owner.get("includes_delisted") is True, owner.get("includes_suspended") is True)
    if memo.get(key) != flags:
        memo.clear()
        memo[key] = flags
    result = copy.deepcopy(dict(owner))
    result["includes_delisted"], result["includes_suspended"] = memo[key]
    return result


def _read_survivorship(root: Path, sessions: list[str], timeout_seconds: float, *,
                      symbols: list[str] | None = None) -> tuple[dict, dict]:
    started = time.monotonic()
    output: Queue = Queue(maxsize=1)
    abandoned = threading.Event()
    slot_busy = False

    def read():
        try:
            try:
                result = _validated_survivorship(
                    attest_daily_bars_window(root, sessions, **({"symbols": symbols} if symbols is not None else {})),
                    sessions, _SURVIVORSHIP_MEMO)
            except Exception as exc:
                result = _survivorship_failure(sessions, "survivorship_read_error:" + type(exc).__name__)
            if not abandoned.is_set():
                output.put_nowait(result)
        finally:
            _SURVIVORSHIP_READ_SLOT.release()

    if _SURVIVORSHIP_READ_SLOT.acquire(blocking=False):
        worker = threading.Thread(target=read, name="discovery-survivorship-read", daemon=True)
        try:
            worker.start()
        except Exception:
            _SURVIVORSHIP_READ_SLOT.release()
            raise
        worker.join(timeout_seconds)
        if worker.is_alive():
            abandoned.set()
            result = _survivorship_failure(sessions, "survivorship_read_timeout")
        else:
            result = output.get_nowait()
    else:
        # An earlier abandoned read still holds the slot: name it separately
        # from a real timeout of this read. No retry; the read is unchanged.
        slot_busy = True
        result = _survivorship_failure(sessions, "survivorship_read_busy")
    try:
        memory_peak = int(Path("/sys/fs/cgroup/memory.peak").read_text().strip())
    except (OSError, ValueError):
        memory_peak = None
    return result, {"elapsed_seconds": time.monotonic() - started, "timeout_seconds": timeout_seconds,
                    "slot_busy": slot_busy, "cgroup_memory_peak_bytes": memory_peak}


def _survivorship_refusal(market: Mapping) -> str:
    prefix = ("template_search_unavailable:survivorship_unattested:"
              + ",".join(missing_survivorship_attestations(market)))
    attestation = market.get("survivorship_attestation") or {}
    details = []
    for name in ("delisted", "suspended"):
        block = attestation.get(name) or {}
        # Separate per-field bounds ensure a long reason cannot hide all gaps.
        for field in ("reasons", "gaps"):
            values = block.get(field) or []
            if values:
                encoded = json.dumps(values, sort_keys=True, separators=(",", ":"))
                details.append(f"{name}.{field}=" + (encoded if len(encoded) <= 400 else encoded[:397] + "..."))
    return (prefix + (";" + ";".join(details) if details else ""))[:SURVIVORSHIP_REFUSAL_MAX_CHARS]


def process_rss_bytes(statm_path: Path = PROC_STATM_PATH) -> int | None:
    """Resident set size of this process in bytes from /proc/self/statm, or None when unreadable."""
    try:
        rss_pages = int(Path(statm_path).read_text(encoding="utf-8").split()[1])
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        return rss_pages * page_size if rss_pages > 0 and page_size > 0 else None
    except (OSError, ValueError, IndexError):
        return None


def container_memory_limit_bytes(
    cgroup_path: Path = CGROUP_MEMORY_MAX_PATH,
    configured_limit: Any = DEFAULT_MEMORY_LIMIT_BYTES,
) -> int | None:
    """Container memory limit in bytes from cgroup memory.max, falling back to configured_limit when unbounded/absent.

    Returns None (fail closed) if cgroup memory.max has unreadable/invalid content or if fallback is needed and the
    configured limit is missing or not a positive integer.
    """
    try:
        raw = Path(cgroup_path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raw = "max"
    except OSError:
        return None
    if raw != "max":
        try:
            limit = int(raw)
        except ValueError:
            return None
        return limit if limit > 0 else None
    if configured_limit is None or isinstance(configured_limit, bool):
        return None
    if isinstance(configured_limit, str):
        configured_limit = configured_limit.strip()
        if not configured_limit:
            return None
    try:
        limit = int(configured_limit)
    except (TypeError, ValueError):
        return None
    return limit if limit > 0 else None


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _symbols(universe):
    if not isinstance(universe, list) or not universe:
        raise ValueError("market_boundary_symbols_missing")
    return sorted({f"{code}.{'TWO' if venue in ('TPEX', 'OTC') else 'TW'}"
                   for code, venue in map(normalize_taiwan_symbol, universe)})


# The status of the corporate-action store is one local indexed read; a slow or unreadable one is an unknown status.
CORPORATE_ACTION_READ_TIMEOUT_SECONDS = 10.0
_VENUE_OF_KEY = {"TW": "TWSE", "TWO": "TPEx"}


def _non_traded_sessions(attestation: Mapping) -> dict:
    """Per-session non-traded map from the owner's attestation, keyed by ``candidate_pool_market`` symbols.

    Additive and execution-only: screen eligibility, factors and selection never read it. A missing or
    malformed owner block is an unknown status (empty map, every venue unknown), never "traded".
    """
    from services.registry.candidate_pool import canonical_symbol

    block = (attestation.get("suspended") or {}).get("non_traded") if isinstance(attestation, Mapping) else None
    if not isinstance(block, Mapping) or not isinstance(block.get("sessions"), Mapping):
        return {"schema_version": "non_traded_sessions.v1", "status": "unknown", "sessions": {},
                "status_unknown": {}, "reason": "attestation carries no non-traded status"}
    sessions: dict[str, dict] = {}
    for session, venues in block["sessions"].items():
        for venue, item in (venues or {}).items():
            for name in ("no_close_row", "suspension_record"):
                for symbol in item.get(name) or ():
                    try:
                        key = canonical_symbol(symbol)
                    except ValueError:  # not a screenable equity: no screen decision can name it
                        continue
                    sessions.setdefault(session, {}).setdefault(key, {
                        "inputs": [], "ref": str(item.get("ref") or "")})["inputs"].append(name)
    unknown = {}
    for venue, days in (block.get("status_unknown") or {}).items():
        unknown["TW" if venue == "TWSE" else "TWO"] = list(days)
    return {"schema_version": "non_traded_sessions.v1", "status": "known", "sessions": sessions,
            "status_unknown": unknown}


def _corporate_action_halts(root: Path, symbols: list[str], sessions: list[str],
                            timeout_seconds: float = CORPORATE_ACTION_READ_TIMEOUT_SECONDS) -> dict:
    """Official half-open halt windows of the corporate-action reader; a failure or timeout is unknown."""
    from datetime import date, timedelta
    from services.source_ingestion.corporate_action_reader import MAX_SPAN_DAYS, read_corporate_actions

    result: dict = {}

    def read() -> None:
        try:
            qualified = sorted({f"{key.split('.')[0]}.{_VENUE_OF_KEY[key.split('.')[1]]}" for key in symbols})
            first, last, windows, seen = date.fromisoformat(sessions[0]), date.fromisoformat(sessions[-1]), [], set()
            while first <= last:
                stop = min(last, first + timedelta(days=MAX_SPAN_DAYS))
                got = read_corporate_actions(root, qualified, first.isoformat(), stop.isoformat())
                by_id = {a["action_id"]: a for a in got["actions"]}
                for w in got["halt_windows"]:
                    if w["action_id"] in seen:
                        continue
                    seen.add(w["action_id"])
                    action = by_id.get(w["action_id"]) or {}
                    code = w["symbol"]
                    windows.append({"symbol": f"{code}.{'TW' if w['venue'] == 'TWSE' else 'TWO'}",
                                    "halt_start": w["halt_start"], "resume_date": w["resume_date"],
                                    "action_id": w["action_id"],
                                    "ref": f"tw_corporate_action/{w['action_id']}#rev{action.get('revision_id')}"})
                first = stop + timedelta(days=1)
            result["value"] = {"schema_version": "corporate_action_halts.v1", "status": "known",
                               "windows": sorted(windows, key=lambda w: (w["symbol"], w["halt_start"]))}
        except Exception as exc:
            result["value"] = {"schema_version": "corporate_action_halts.v1", "status": "unknown", "windows": [],
                               "reason": "corporate_action_read_error:" + type(exc).__name__}

    worker = threading.Thread(target=read, name="discovery-corporate-action-read", daemon=True)
    worker.start()
    worker.join(timeout_seconds)
    if worker.is_alive() or "value" not in result:
        return {"schema_version": "corporate_action_halts.v1", "status": "unknown", "windows": [],
                "reason": "corporate_action_read_timeout"}
    return result["value"]


# Single definition of the datasets carried by ``market_from_dataset`` (the gate market).
# Reuses candidate_pool_market_feed._PRICE_LIKE (PRICE_VOLUME_DATASETS - INTRADAY_PRICE_VOLUME_DATASETS)
# plus the fundamental datasets attached below; no second hand-written dataset list. Add a dataset here
# only together with the code in ``market_from_dataset`` that attaches it.
GATE_MARKET_SERVED_DATASETS: frozenset[str] = _DAILY_PRICE_LIKE_DATASETS | GATE_MARKET_FUNDAMENTAL_DATASETS
FIRST_RELEASE_VALUE_REVISION = "first_release"
PROVIDER_LATEST_VALUE_REVISION = "provider_latest_revision_not_first_release"


# These are field-specific companions of fundamental cards, never standalone
# additions to GATE_MARKET_SERVED_DATASETS.
# TWSE 產業別 / TPEx SecuritiesIndustryCode of finance and insurance in the stored official classification.
_FINANCE_INDUSTRY_CODE = "17"
_INDEX = "tw_index_daily"
# Collector series_id. Test against regime.features without loading pandas in admission.
_TAIEX_ENTITY = "發行量加權股價指數"
_MIXED_FIELDS = {_INDEX: "close", "tw_valuation_bwibbu": "pe_ratio"}


def _input_fields(inputs: Sequence[Mapping[str, Any]] | None) -> set[tuple[str, str]]:
    return {(str(i.get("dataset") or "").strip(), str(i.get("field") or "").strip())
            for i in inputs or () if isinstance(i, Mapping)}


def _mixed_inputs(pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
    if not any(field in GATE_MARKET_FUNDAMENTAL_FIELDS.get(ds, ()) for ds, field in pairs):
        return set()
    return pairs.intersection(_MIXED_FIELDS.items())


def _read_mixed_series(root: Path, dataset: str, symbols: Collection[str]) -> dict[str, list[dict]]:
    """Stream the feed's normalized partitions through its catalogue reader.

    The generic non-filing batch reader materializes all entities and fields
    and permits catalogue default times. Here require a recorded publication
    (on collector metadata for the index) before converting each relevant row.
    """
    from services.source_ingestion.candidate_pool_market_feed import (
        _canonical, _parse_stored_available_time, _partitions,
    )
    from services.source_ingestion.feature_catalogue import FeatureCatalogueError, observations_from_row
    from services.source_ingestion.market_data_storage import _iter_normalized_rows

    field = _MIXED_FIELDS[dataset]
    latest: dict[tuple[str, str, datetime], tuple[datetime, float]] = {}
    for path in _partitions(root, dataset):
        for record in _iter_normalized_rows(path):
            meta = record.get("metadata")
            if not isinstance(meta, Mapping) or meta.get("dataset", dataset) != dataset:
                continue
            row = meta.get("normalized_row")
            if not isinstance(row, Mapping) or row.get(field) is None or row.get("market", "TW") != "TW":
                continue
            venue = str(row.get("venue") or row.get("exchange") or "").upper()
            if dataset == _INDEX:
                if (row.get("series_id") != _TAIEX_ENTITY or row.get("index_name", _TAIEX_ENTITY) != _TAIEX_ENTITY
                        or venue not in ("", "TWSE")):
                    continue
                entity = _TAIEX_ENTITY
            else:
                entity = _canonical(row.get("symbol_canonical") or row.get("symbol"))
                if entity is None or entity not in symbols:
                    continue
                code, suffix = entity.split(".")
                if venue and venue != _VENUE_OF_KEY[suffix].upper():
                    continue
                if row.get("symbol") and row["symbol"] != code and _canonical(row["symbol"]) != entity:
                    continue
            available = _parse_stored_available_time(row.get("available_time", meta.get("available_time")))
            ingest = _parse_stored_available_time(row.get("ingest_time", meta.get("ingest_time")))
            if available is None or ingest is None:
                continue
            if "available_time" in row and "available_time" in meta:
                envelope = _parse_stored_available_time(meta["available_time"])
                if envelope is None:
                    continue
                available = max(available, envelope)
            try:
                observations = observations_from_row(
                    dataset, {**row, "available_time": available.isoformat()}, ingest_time=ingest.isoformat())
            except (FeatureCatalogueError, OverflowError):
                continue
            for obs in observations:
                if obs["field"] != field or obs["value"] <= 0:
                    continue
                # Preserve subsecond stored times, any later catalogue floor,
                # and distinct releases. Compare ingest instants, not ISO strings.
                release = max(available, datetime.fromisoformat(obs["available_time"].replace("Z", "+00:00")))
                key = (entity, obs["event_time"], release)
                if key not in latest or ingest > latest[key][0]:
                    latest[key] = (ingest, obs["value"])

    series: dict[str, list[dict]] = {}
    for (entity, event, release), (_, value) in sorted(latest.items()):
        series.setdefault(entity, []).append({
            "event_time": event, "available_time": release.isoformat().replace("+00:00", "Z"), "value": value,
        })
    if dataset == _INDEX and series:
        return dict.fromkeys(symbols, series[_TAIEX_ENTITY])
    return series


class _CardMarket(dict):
    """Keep the trusted store path local to this market, outside its serialized payload."""

    def __init__(self, market: dict, root: Path):
        super().__init__(market)
        self._root = root
        self.mixed_reads: dict[str, str | None] = {}

    def attach_mixed(self, dataset: str) -> None:
        if dataset in self.mixed_reads:
            return
        try:
            series = _read_mixed_series(self._root, dataset, self["symbols"])
        except Exception as exc:  # noqa: BLE001 - withhold even partially read corrupt partitions
            self.mixed_reads[dataset] = f"fundamentals_read_error:{type(exc).__name__}:{exc}"[:512]
            return
        key = f"{dataset}.{_MIXED_FIELDS[dataset]}"
        for symbol, rows in series.items():
            self["symbols"][symbol].setdefault("features", {})[key] = rows
        ref = f"normalized/{dataset}"
        if series and ref not in self["source_refs"]:
            self["source_refs"].append(ref)
        self.mixed_reads[dataset] = None


def unserved_gate_market_datasets(
    inputs: Sequence[Mapping[str, Any]] | None,
    *,
    served: Collection[str] | None = None,
) -> tuple[str, ...]:
    """Sorted unique dataset names in ``strategy_logic.inputs`` not carried by ``market_from_dataset``."""
    available = GATE_MARKET_SERVED_DATASETS if served is None else served
    pairs = _input_fields(inputs)
    if served is None:
        pairs -= _mixed_inputs(pairs)
    return tuple(sorted({ds for ds, _ in pairs if ds and ds not in available}))


def _finance_symbols(symbols: Sequence[str], allowlist: Mapping[str, Mapping[str, Any]],
                     store_path: Path) -> list[str]:
    """Listed filers the newest stored official list of their venue marks as finance and insurance.

    A company without a readable classification is not in the result, so it stays required.
    """
    from services.source_ingestion.market_data_storage import latest_stored_industry_codes
    from services.source_ingestion.security_listing import bare_symbol

    codes: dict[str, Mapping[str, str]] = {}
    finance = []
    for symbol in symbols:
        code = bare_symbol(symbol)
        venue = allowlist[code]["venue"]
        if venue not in codes:
            try:
                codes[venue] = latest_stored_industry_codes(store_path, venue) or {}
            except (OSError, ValueError) as exc:
                _LOGGER.warning("Industry classification unavailable for %s (%s)", venue, type(exc).__name__)
                codes[venue] = {}
        if codes[venue].get(code) == _FINANCE_INDUSTRY_CODE:
            finance.append(symbol)
    return finance


def _fundamental_universe(symbols: Collection[str], store_path: Path) -> dict[str, Any]:
    """Project the source owner's listing once, before reading any filings.

    The listing is a sibling of market_data_store; it carries no industry, so the
    stored official classification is read for the filers. Only boundary names and
    the successful listing day survive this call, never the exchange tables.
    """
    from services.source_ingestion.security_listing import (
        HOSTED_STATE_FILENAME, ListingState, _taipei_today, bare_symbol,
    )

    ordered = sorted(symbols)
    try:
        state = ListingState.load(store_path.parent / HOSTED_STATE_FILENAME)
        fresh = state.status(_taipei_today()) == "fresh"
    except (OSError, ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError) as exc:
        _LOGGER.warning("Security listing unavailable for card fundamentals (%s)", type(exc).__name__)
        fresh = False
    if not fresh:
        return {"listing_date": None, "filers": [], "non_filers": [], "unknown_symbols": ordered, "finance": []}

    filers, non_filers, unknown = [], [], []
    for symbol in ordered:
        code = bare_symbol(symbol)
        if code in state.ordinary_share_registry:
            filers.append(symbol)
        elif code in state.allowlist:
            non_filers.append(symbol)
        else:
            unknown.append(symbol)
    return {"listing_date": state.last_success_date, "filers": filers,
            "non_filers": non_filers, "unknown_symbols": unknown,
            # The registry keeps a company's first venue and delisted names, so classify listed ones only.
            "finance": _finance_symbols([s for s in filers if state.is_listed(bare_symbol(s))],
                                        state.allowlist, store_path)}


def _attach_market_fundamentals(
    symbols: dict[str, dict],
    ordered_sessions: list[str],
    store_path: Path,
    filers: Collection[str],
    finance: Collection[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    """Attach stored point-in-time monthly revenue & quarterly statements via the shared feed reader."""
    from services.registry.candidate_pool import FINANCE_NOT_APPLICABLE_FIELDS, _cutoff
    from services.registry.factor_rule import (
        FactorRuleValidationError,
        _parse_timestamp_utc,
        get_feature_definition,
    )
    from services.source_ingestion.candidate_pool_market_feed import (
        _canonical,
        _parse_stored_available_time,
        _partitions,
        _read_observations,
        _storage_dataset,
    )

    first_session = date.fromisoformat(ordered_sessions[0])
    in_sample_cutoff = _cutoff(first_session)
    boundary_symbols = sorted(filers)
    eligible = set(filers)
    boundary_count = len(boundary_symbols)
    fundamentals_meta: dict[str, Any] = {}
    extra_source_refs: list[str] = []

    for dataset, allowed_fields in GATE_MARKET_FUNDAMENTAL_FIELDS.items():
        storage_dataset = _storage_dataset(dataset)
        read_error: str | None = None
        paths: list[Path] = []
        observed: dict[str, list[dict[str, Any]]] = {}
        try:
            paths = _partitions(store_path, dataset)
            if paths:
                observed = _read_observations(paths, dataset)
        except Exception as exc:  # noqa: BLE001 - isolate corrupt/unreadable fundamental dataset
            read_error = f"fundamentals_read_error:{type(exc).__name__}:{exc}"[:512]
            _LOGGER.warning(
                "Withholding fundamental dataset %s (%s) after read error: %s",
                dataset,
                storage_dataset,
                read_error,
            )
            paths = []
            observed = {}
        ds_source_refs = [f"normalized/{storage_dataset}"] if paths and read_error is None else []
        for ref in ds_source_refs:
            if ref not in extra_source_refs:
                extra_source_refs.append(ref)

        by_field_symbol: dict[str, dict[str, list[tuple[datetime, datetime, dict[str, Any]]]]] = {
            f: {} for f in allowed_fields
        }
        revisions: set[str] = set()
        fallback_revisions: set[str] = set()
        missing_revision_seen = False
        fallback_missing_revision_seen = False
        ds_stored_covered: set[str] = set()
        ds_in_sample_covered: set[str] = set()
        ds_first_avail: tuple[datetime, str] | None = None

        for key, series in observed.items():
            field, _, entity = key.partition("\x00")
            if field not in by_field_symbol:
                continue
            symbol = _canonical(entity)
            for obs in series:
                rev = obs.get("value_revision")
                rev_clean = rev.strip() if isinstance(rev, str) and rev.strip() else None
                if rev_clean:
                    fallback_revisions.add(rev_clean)
                else:
                    fallback_missing_revision_seen = True
                if symbol not in eligible or symbol not in symbols:
                    continue
                val = obs.get("value")
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    continue
                avail_raw = obs.get("available_time")
                event_raw = obs.get("event_time")
                if not isinstance(avail_raw, str) or not isinstance(event_raw, str):
                    continue
                avail_dt = _parse_stored_available_time(avail_raw)
                if avail_dt is None:
                    continue
                try:
                    event_dt = _parse_timestamp_utc(event_raw, is_decision_time=False)
                except FactorRuleValidationError:
                    continue
                if rev_clean:
                    revisions.add(rev_clean)
                else:
                    missing_revision_seen = True
                by_field_symbol[field].setdefault(symbol, []).append(
                    (avail_dt, event_dt, {"event_time": event_raw, "available_time": avail_raw, "value": float(val)})
                )

        fields_meta: dict[str, Any] = {}
        for field in allowed_fields:
            cat_def = get_feature_definition(dataset, field)
            cat_lag = cat_def.min_availability_lag_days if cat_def is not None else 0
            cat_lag_delta = timedelta(days=cat_lag)
            sym_entries = by_field_symbol[field]
            stored_covered: list[str] = []
            in_sample_covered: set[str] = set()
            field_first_avail: tuple[datetime, str] | None = None
            not_applicable = (eligible.intersection(finance)
                              if (dataset, field) in FINANCE_NOT_APPLICABLE_FIELDS else set())
            for symbol in sorted(sym_entries.keys() - not_applicable):
                items = sym_entries[symbol]
                # Deduplicate identical (event_dt, avail_dt) alias copies while keeping
                # distinct available_time restatements so later revisions never overwrite earlier PIT releases.
                dedup: dict[tuple[datetime, datetime], tuple[datetime, datetime, dict[str, Any]]] = {}
                for avail_dt, event_dt, item in items:
                    dedup[(event_dt, avail_dt)] = (avail_dt, event_dt, item)
                ordered_items = sorted(dedup.values(), key=lambda triple: (triple[1], triple[0]))
                if not ordered_items:
                    continue
                stored_covered.append(symbol)
                ds_stored_covered.add(symbol)
                series_out = [triple[2] for triple in ordered_items]
                symbols[symbol].setdefault("features", {})[f"{dataset}.{field}"] = series_out
                for avail_dt, event_dt, item in ordered_items:
                    if field_first_avail is None or avail_dt < field_first_avail[0]:
                        field_first_avail = (avail_dt, item["available_time"])
                    if ds_first_avail is None or avail_dt < ds_first_avail[0]:
                        ds_first_avail = (avail_dt, item["available_time"])
                    if avail_dt <= in_sample_cutoff and event_dt + cat_lag_delta <= in_sample_cutoff:
                        in_sample_covered.add(symbol)
                        ds_in_sample_covered.add(symbol)
            field_boundary = [s for s in boundary_symbols if s not in not_applicable]
            uncovered = [s for s in field_boundary if s not in in_sample_covered]
            fields_meta[field] = {
                "stored_covered_symbols": len(stored_covered),
                "covered_symbols": len(in_sample_covered),
                "boundary_symbols": len(field_boundary),
                "coverage": f"{len(in_sample_covered)}/{len(field_boundary)}",
                "uncovered_symbols": uncovered,
                "not_applicable_symbols": sorted(not_applicable),
                "first_available_time": field_first_avail[1] if field_first_avail else None,
            }

        rev_set = revisions or fallback_revisions
        any_missing_rev = (
            missing_revision_seen if (revisions or missing_revision_seen) else fallback_missing_revision_seen
        )
        if len(rev_set) == 1:
            value_revision: Any = next(iter(rev_set))
        elif len(rev_set) > 1:
            value_revision = sorted(rev_set)
        else:
            value_revision = None

        if read_error is not None:
            first_release_attested = False
            availability_basis = "unavailable_read_error"
            revision_limitation: str | None = "read_error"
        elif not ds_stored_covered:
            first_release_attested = False
            availability_basis = "no_observations"
            revision_limitation = "no_fundamental_observations"
        elif rev_set == {FIRST_RELEASE_VALUE_REVISION} and not any_missing_rev:
            first_release_attested = True
            availability_basis = "first_release_timestamp"
            revision_limitation = None
        else:
            first_release_attested = False
            availability_basis = "statutory_or_stored_availability_not_first_release"
            if PROVIDER_LATEST_VALUE_REVISION in rev_set:
                revision_limitation = (
                    "provider_latest_revision_not_first_release:restated_values_may_introduce_look_ahead_bias"
                )
            elif any_missing_rev or not rev_set:
                revision_limitation = "missing_value_revision:first_release_not_attested"
            else:
                revision_limitation = "unattested_value_revision:first_release_not_attested"

        fundamentals_meta[dataset] = {
            "dataset": dataset,
            "storage_dataset": storage_dataset,
            "status": "read_error" if read_error else "ok",
            "read_error": read_error,
            "covered_symbols": len(ds_stored_covered),
            "in_sample_covered_symbols": len(ds_in_sample_covered),
            "boundary_symbols": boundary_count,
            "coverage": f"{len(ds_stored_covered)}/{boundary_count}",
            "in_sample_coverage": f"{len(ds_in_sample_covered)}/{boundary_count}",
            "in_sample_start": ordered_sessions[0],
            "first_available_time": ds_first_avail[1] if ds_first_avail else None,
            "source_refs": ds_source_refs,
            "value_revision": value_revision,
            "first_release_attested": first_release_attested,
            "availability_basis": availability_basis,
            "revision_limitation": revision_limitation,
            "fields": fields_meta,
        }

    return fundamentals_meta, extra_source_refs


def _parse_iso_day(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _canonical_boundary_symbol(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        return _symbols([text])[0]
    except (ValueError, TypeError):
        return text


def _governed_records_boundary(dataset: Mapping[str, Any] | None) -> tuple[bool, set[str], date | None]:
    if not isinstance(dataset, Mapping):
        return False, set(), None
    records = dataset.get("records")
    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)) or not records:
        return False, set(), None
    record_symbols: set[str] = set()
    first_day: date | None = None
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        sym = _canonical_boundary_symbol(rec.get("instrument"))
        if sym:
            record_symbols.add(sym)
        day = _parse_iso_day(rec.get("date"))
        if day is not None and (first_day is None or day < first_day):
            first_day = day
    return True, record_symbols, first_day


def _effective_fundamental_input_lag(item: Mapping[str, Any], ds: str, fld: str) -> tuple[str, int | None]:
    """Return ``(lag_unit, effective_lag)`` matching ``factor_rule.resolve_point_in_time_inputs``."""
    from services.registry.factor_rule import get_feature_definition

    cat_def = get_feature_definition(ds, fld)
    if cat_def is not None and cat_def.availability_lag_unit == "minutes":
        raw_lag = item.get("availability_lag_minutes")
        if raw_lag is None:
            item_lag = 0
        elif isinstance(raw_lag, bool) or not isinstance(raw_lag, int) or raw_lag < 0:
            return ("minutes", None)
        else:
            item_lag = raw_lag
        return ("minutes", max(item_lag, int(cat_def.min_availability_lag or 0)))

    raw_lag = item.get("availability_lag_days")
    if raw_lag is None:
        item_lag = 0
    elif isinstance(raw_lag, bool) or not isinstance(raw_lag, int) or raw_lag < 0:
        return ("days", None)
    else:
        item_lag = raw_lag
    min_lag = cat_def.min_availability_lag_days if cat_def is not None else 0
    return ("days", max(item_lag, min_lag))


def _series_has_visible_pre_is_observation(
    series: Any,
    *,
    in_sample_cutoff: datetime,
    lag_unit: str,
    effective_lag: int | None,
) -> bool:
    """True when ``series`` is a valid dated list with >=1 visible numeric observation at ``in_sample_cutoff``."""
    from services.registry.factor_rule import (
        FactorRuleValidationError,
        _filter_point_in_time_series,
        _latest_visible_versions,
        _parse_timestamp_utc,
    )
    from services.source_ingestion.candidate_pool_market_feed import _parse_stored_available_time

    if effective_lag is None or not isinstance(series, list) or not series:
        return False

    for obs in series:
        if not isinstance(obs, Mapping):
            return False
        event_raw = obs.get("event_time")
        avail_raw = obs.get("available_time")
        if not event_raw or not avail_raw or _parse_stored_available_time(avail_raw) is None:
            return False
        try:
            _parse_timestamp_utc(event_raw, is_decision_time=False)
        except FactorRuleValidationError:
            return False

    visible = _latest_visible_versions(
        series,
        availability_lag_days=effective_lag,
        decision_time=in_sample_cutoff,
        lag_unit=lag_unit,
    )
    if not visible:
        return False
    try:
        values = _filter_point_in_time_series(
            visible,
            input_name="coverage_probe",
            availability_lag_days=effective_lag,
            decision_time=in_sample_cutoff,
            lag_unit=lag_unit,
        )
    except FactorRuleValidationError:
        return False
    return bool(values) and all(math.isfinite(val) for val in values)


def gate_market_fundamental_coverage_gaps(
    inputs: Sequence[Mapping[str, Any]] | None,
    market: Mapping[str, Any] | None,
    *,
    dataset: Mapping[str, Any] | None = None,
    load_mixed: bool = True,
    before_mixed_read: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Check filings on filers and mixed daily inputs on the full PIT history boundary."""
    from services.registry.candidate_pool import FINANCE_NOT_APPLICABLE_FIELDS, _cutoff

    mixed = _mixed_inputs(_input_fields(inputs))
    requested_lags: dict[tuple[str, str], tuple[str, int | None]] = {}
    for item in (inputs or ()):
        if not isinstance(item, Mapping):
            continue
        ds = str(item.get("dataset") or "").strip()
        fld = str(item.get("field") or "").strip()
        if (ds not in GATE_MARKET_FUNDAMENTAL_DATASETS and (ds, fld) not in mixed) or not fld:
            continue
        lag_unit, lag_val = _effective_fundamental_input_lag(item, ds, fld)
        key = (ds, fld)
        if key not in requested_lags:
            requested_lags[key] = (lag_unit, lag_val)
        else:
            prev_unit, prev_val = requested_lags[key]
            if prev_val is None or lag_val is None:
                requested_lags[key] = (prev_unit, None)
            else:
                requested_lags[key] = (prev_unit, max(prev_val, lag_val))

    # Preserve existing filing gaps and avoid daily scans when the card
    # already lacks disclosures. A mixed input never substitutes for one.
    requested = sorted(requested_lags.items(), key=lambda pair: (pair[0] in mixed, pair[0]))
    if not requested:
        return []
    if market is None and isinstance(dataset, Mapping) and isinstance(dataset.get("candidate_pool_market"), Mapping):
        market = dataset["candidate_pool_market"]

    has_records, record_symbols, record_first_day = _governed_records_boundary(dataset)

    market_by_sym: dict[str, Mapping[str, Any]] = {}
    raw_symbols = market.get("symbols") if isinstance(market, Mapping) else None
    if isinstance(raw_symbols, Mapping):
        for raw_sym, payload in raw_symbols.items():
            if not isinstance(payload, Mapping):
                continue
            canon = _canonical_boundary_symbol(raw_sym) or str(raw_sym).strip()
            if canon:
                market_by_sym[canon] = payload

    market_first_day: date | None = None
    sessions = market.get("trading_sessions") if isinstance(market, Mapping) else None
    if isinstance(sessions, Sequence) and not isinstance(sessions, (str, bytes)) and sessions:
        parsed_sessions = [_parse_iso_day(s) for s in sessions]
        if all(d is not None for d in parsed_sessions):
            market_first_day = min(d for d in parsed_sessions if d is not None)

    full_boundary = sorted(record_symbols | set(market_by_sym))
    boundary = full_boundary
    finance: set[str] = set()
    if boundary:
        universe = market.get("fundamental_universe") if isinstance(market, Mapping) else None
        if not isinstance(universe, Mapping) or not universe.get("listing_date"):
            return [{"dataset": "instrument_type", "reason": "needs_data:instrument_type:listing_unavailable"}]
        # A subset or inconsistent inline market cannot silently shrink the records boundary.
        groups = [universe.get(key) for key in ("filers", "non_filers", "unknown_symbols")]
        if not all(isinstance(group, list) and all(isinstance(s, str) for s in group) for group in groups):
            return [{"dataset": "instrument_type", "reason": "needs_data:instrument_type:listing_unavailable"}]
        filers, non_filers, unclassified = map(set, groups)
        unknown = [s for s in boundary if s in unclassified or (s in filers) == (s in non_filers)]
        if unknown:
            return [{"dataset": "instrument_type", "reason": f"needs_data:instrument_type:{symbol}"}
                    for symbol in unknown]
        boundary = [symbol for symbol in boundary if symbol in filers]
        finance = set(universe.get("finance") or ()).intersection(boundary)
    records_ok = (not has_records) or (bool(record_symbols) and record_first_day is not None)
    market_ok = bool(market_by_sym) and (market_first_day is not None)
    fund_meta = market.get("fundamentals") if isinstance(market, Mapping) else None

    def required_for(key: tuple[str, str]) -> tuple[list[str], dict[str, list[str]]]:
        # The non-filer and not-applicable exemptions belong only to disclosures, never to daily inputs.
        if key in mixed:
            return full_boundary, {}
        if key in FINANCE_NOT_APPLICABLE_FIELDS and finance:
            return [s for s in boundary if s not in finance], {"not_applicable": sorted(finance)}
        return boundary, {}

    if not boundary or not records_ok or not market_ok:
        fail_gaps: list[dict[str, Any]] = []
        for (ds, fld), _ in requested:
            required, exempt = required_for((ds, fld))
            boundary_count = len(required)
            gap_entry: dict[str, Any] = {
                **exempt,
                "dataset": ds,
                "field": fld,
                "covered": 0,
                "boundary": boundary_count,
                "uncovered_symbols": list(required),
                "reason": f"needs_data:{ds}.{fld}:coverage=0/{boundary_count}",
            }
            ds_meta = fund_meta.get(ds) if isinstance(fund_meta, Mapping) else None
            if isinstance(ds_meta, Mapping) and ds_meta.get("read_error"):
                gap_entry["read_error"] = ds_meta["read_error"]
            fail_gaps.append(gap_entry)
        return fail_gaps

    first_session = min(d for d in (record_first_day, market_first_day) if d is not None)
    in_sample_cutoff = _cutoff(first_session)
    gaps: list[dict[str, Any]] = []
    for (ds, fld), (lag_unit, effective_lag) in requested:
        feature_key = f"{ds}.{fld}"
        is_mixed = (ds, fld) in mixed
        if is_mixed and any(gap["dataset"] in GATE_MARKET_FUNDAMENTAL_DATASETS for gap in gaps):
            break
        # Match vectorbt._measure_pit_history.
        required, exempt = required_for((ds, fld))
        boundary_count = len(required)
        read_error = None
        if is_mixed:
            if not isinstance(market, _CardMarket):
                # An inline market cannot attest which index or venue was read.
                read_error = "mixed_input_source_unverified"
            else:
                if ds not in market.mixed_reads:
                    if not load_mixed:
                        # The post-admission tally only reports gaps from reads already attempted.
                        continue
                    if before_mixed_read is not None:
                        # Resource deferrals must never be cached as source errors.
                        before_mixed_read()
                    market.attach_mixed(ds)
                read_error = market.mixed_reads.get(ds, "mixed_input_not_loaded")
        covered = 0
        uncovered: list[str] = []
        checked: dict[int, bool] = {}
        for sym in required:
            payload = market_by_sym.get(sym)
            feats = payload.get("features") if isinstance(payload, Mapping) else None
            series = feats.get(feature_key) if isinstance(feats, Mapping) else None
            if read_error:
                series = None
            if id(series) not in checked:
                checked[id(series)] = _series_has_visible_pre_is_observation(
                    series, in_sample_cutoff=in_sample_cutoff, lag_unit=lag_unit, effective_lag=effective_lag,
                )
            if checked[id(series)]:
                covered += 1
            else:
                uncovered.append(sym)
        # A boundary emptied by the exemption has nothing to evaluate, so it stays held.
        if covered < boundary_count or not required:
            gap_entry = {
                **exempt,
                "dataset": ds,
                "field": fld,
                "covered": covered,
                "boundary": boundary_count,
                "uncovered_symbols": uncovered,
                "reason": f"needs_data:{ds}.{fld}:coverage={covered}/{boundary_count}",
            }
            ds_meta = fund_meta.get(ds) if isinstance(fund_meta, Mapping) else None
            if isinstance(ds_meta, Mapping) and ds_meta.get("read_error"):
                gap_entry["read_error"] = ds_meta["read_error"]
            if read_error:
                gap_entry["read_error"] = read_error
            gaps.append(gap_entry)
    return gaps


def format_fundamental_coverage_reason(gaps: Sequence[Mapping[str, Any]]) -> str | None:
    """Format fundamental coverage gaps into a deterministic ``needs_data:...`` reason."""
    if not gaps:
        return None
    parts: list[str] = []
    for gap in gaps:
        base = str(gap["reason"])
        uncovered = gap.get("uncovered_symbols") or ()
        if uncovered:
            parts.append(f"{base}:uncovered={','.join(str(s) for s in uncovered)}")
        else:
            parts.append(base)
        if gap.get("not_applicable"):
            parts[-1] += f":not_applicable={','.join(str(s) for s in gap['not_applicable'])}"
    return "; ".join(parts)


class _SharedReadOnlyMarket(dict):
    """Read-only view of candidate_pool_market shared across adapter folds without deepcopy."""

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def _readonly(self, *args, **kwargs):
        raise TypeError("candidate_pool_market is read-only during template evaluation")

    __setitem__ = __delitem__ = pop = popitem = clear = update = setdefault = __ior__ = _readonly


def market_from_dataset(dataset: Mapping, *, root: str | Path | None = None,
                        timeout_seconds: float = SURVIVORSHIP_READ_TIMEOUT_SECONDS,
                        project_non_traded: bool = False, classify_filers: bool = True) -> dict:
    """``candidate_pool_market.v1`` of the governed boundary, from the dataset's own stored bars only.

    The source owner attests the exact sessions carried by this payload once,
    before any template is evaluated. Errors and mismatched windows fail closed.
    A bar without a stored ``available_time`` is left out; nothing is invented or imputed.
    Card markets classify the whole boundary once. Template search keeps
    its original unclassified market and projects only non-traded codes.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("invalid_survivorship_read_timeout")
    symbols: dict[str, dict] = {}
    sessions: set[str] = set()
    skipped_symbols: set[str] = set()
    event_times: dict[str, str] = {}
    avail_times: dict[str, str] = {}
    for r in dataset.get("records") or []:
        close, available = r.get("close"), r.get("available_time")
        if not isinstance(available, str) or not isinstance(close, (int, float)) or isinstance(close, bool) \
                or not math.isfinite(close) or close <= 0:
            if classify_filers and (symbol := _canonical_boundary_symbol(r.get("instrument"))):
                skipped_symbols.add(symbol)
            continue
        day = r["date"]
        event_time = event_times.get(day)
        if event_time is None:
            event_time = f"{day}T13:30:00+08:00"
            event_times[day] = event_time
        avail_time = avail_times.setdefault(available, available)
        bar: dict[str, Any] = {"event_time": event_time, "available_time": avail_time, "close": close}
        for field in ("open", "high", "low", "volume", "traded_value"):
            v = r.get(field)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                bar[field] = v
        if "volume" in bar:
            bar["suspended"] = bar["volume"] <= 0
        sessions.add(day)
        symbols.setdefault(_symbols([r["instrument"]])[0], {"dataset": "tw_price_daily", "bars": []})["bars"].append(bar)
    if not symbols:
        raise ValueError("governed_market_data_missing")
    for payload in symbols.values():
        payload["bars"].sort(key=lambda b: b["event_time"])
    ordered = sorted(sessions)
    from services.research.governed_market_dataset import store_root

    store_path = Path(root) if root is not None else store_root()
    attestation, measurement = _read_survivorship(
        store_path, ordered, timeout_seconds,
        symbols=sorted(symbols) if project_non_traded else None)
    universe = _fundamental_universe(symbols.keys() | skipped_symbols, store_path) if classify_filers else None
    fundamentals_meta, extra_source_refs = _attach_market_fundamentals(
        symbols, ordered, store_path, universe["filers"] if universe is not None else symbols,
        universe["finance"] if universe is not None else ())
    source_refs = list(dataset["source_dataset_refs"])
    for ref in extra_source_refs:
        if ref not in source_refs:
            source_refs.append(ref)
    market = {"schema_version": "candidate_pool_market.v1", "scope": "all_governed_tw",
            "source_refs": source_refs, "trading_sessions": ordered,
            "calendar_coverage_through": ordered[-1], "symbols": symbols,
            "fundamentals": fundamentals_meta,
            **({"fundamental_universe": universe} if universe is not None else {}),
            "non_traded_sessions": _non_traded_sessions(attestation),
            "corporate_action_halts": _corporate_action_halts(
                store_path, sorted(symbols), ordered),
            "includes_delisted": attestation["includes_delisted"],
            "includes_suspended": attestation["includes_suspended"],
            "survivorship_attestation": attestation, "survivorship_read": measurement,
            **({"price_adjustment": copy.deepcopy(dataset["price_adjustment"])}
               if isinstance(dataset.get("price_adjustment"), Mapping) else {})}
    return _CardMarket(market, store_path) if classify_filers else market


_COMPILE_CONVENTION = ("positive_signal_long_v1", "whole_governed_tw_boundary.v1", "flat_exit_actual_inventory.v1")
_RANK_CONVENTION = "monthly_liquidity60_template10_v1"


def _in_sample_calendar(market, dataset, ratio):
    """Use the screened replication split, including sessions without prices."""
    if not 0 < ratio < 1:
        raise ValueError("invalid_in_sample_ratio")
    sessions = set((market or {}).get("trading_sessions", ()))
    sessions.update(r["date"] for r in dataset["records"])
    return sorted(sessions)[:int(len(sessions) * ratio)]


def _compile_choice(template, market, dataset, symbols, ratio):
    """Score only IS symbol-days. The decision on session i sees bars through i-1.

    Use the next session close for the forward return, including the last IS
    close only as an outcome. Never pair across a missing session.
    """
    from services.registry.candidate_pool import _cutoff
    from services.registry.factor_rule import _parse_timestamp_utc
    from services.research.replication.mechanism_tests import _ranks, pearson

    positive_rule = {"convention_id": _COMPILE_CONVENTION[0]}
    params = {}
    attach_default_market_screen({}, params, [])
    history = params["hc_default_history"]
    if len(symbols) < params["hc_default_min_size"] or not dataset.get("records"):
        return positive_rule
    # The registered daily templates have zero lag. Never evaluate a lagged
    # input as if it were visible on the observation date.
    if any(i["availability_lag_days"] or i.get("availability_lag_minutes") for i in template["inputs"]):
        return positive_rule
    days = _in_sample_calendar(market, dataset, ratio)
    if len(days) <= history:
        return positive_rule
    cutoff = {day: _cutoff(date.fromisoformat(day) + timedelta(days=1)) for day in days}
    next_day = dict(zip(days, days[1:]))
    # Direct compiler callers may have only governed records. Search uses
    # the already materialized market, including its availability timestamps.
    by_symbol = defaultdict(list)
    if not market:
        for row in dataset["records"]:
            if row["date"] in cutoff:
                by_symbol[_symbols([row["instrument"]])[0]].append((row["date"], row))
    pairs = defaultdict(list)
    positive = total = 0
    for symbol in symbols:
        if market:
            for bar in market["symbols"].get(symbol, {}).get("bars", ()):
                day = bar["event_time"][:10]
                if day > days[-1]:
                    break
                if day in cutoff:
                    by_symbol[symbol].append((day, bar))
        series = sorted(by_symbol.pop(symbol, ()), key=lambda item: item[0])
        visible = {day: bar for day, bar in series if bar.get("available_time")
                   and _parse_timestamp_utc(bar["available_time"]) <= cutoff[day]}
        observations = [day for day in visible if day in next_day]
        if len(observations) < history:
            continue
        try:
            env = {i["name"]: [visible[day][i["field"]] for day in observations] for i in template["inputs"]}
            values = evaluate_alpha_template_series(template, env)
        except (KeyError, AlphaTemplateValidationError, ArithmeticError):
            continue
        for day, value in zip(observations[history - 1:], values[history - 1:]):
            if not math.isfinite(value):
                continue
            total += 1
            positive += value > 0
            following = visible.get(next_day[day])
            if following and visible[day]["close"] > 0:
                pairs[day].append((value, following["close"] / visible[day]["close"] - 1))
    if not total:
        return positive_rule
    share = positive / total
    if 0.05 <= share <= 0.95:
        return {**positive_rule, "positive_share": share}
    correlations = []
    for observations in pairs.values():
        scores, returns = zip(*observations)
        rho = pearson(_ranks(scores), _ranks(returns))
        if rho is not None:
            correlations.append(rho)
    mean = math.fsum(correlations) / len(correlations) if correlations else None
    return {"convention_id": _RANK_CONVENTION, "positive_share": share,
            "mean_rank_correlation": mean, "rank_side": "bottom" if mean is not None and mean < 0 else "top"}


def _rank_strategy(logic, params, controls, signal, side):
    """Keep default eligibility and delegate all trading rules to the screen-only pairing."""
    volume = "rank_volume"
    while any(i["name"] == volume for i in logic["inputs"]):
        volume += "_"
    logic["inputs"].append({"name": volume, "dataset": "tw_price_volume", "field": "volume",
                            "availability_lag_days": 0})
    liquidity = {"op": "ts_mean", "args": [
        {"op": "mul", "args": [{"ref": "hc_default_close"}, {"ref": volume}]},
        {"const_param": "hc_default_liquidity_window"}]}
    logic["screen"]["steps"] = [
        {"kind": "rank", "refresh": "monthly", "side": "top", "expression": liquidity,
         "count": _default_constant(params, controls, "liquid_count", 60)},
        {"kind": "rank", "refresh": "monthly", "side": side, "expression": signal,
         "count": _default_constant(params, controls, "pick_count", 10)},
    ]
    paired, _ = _pair_defaults({"strategy_logic": logic, "parameters": params,
                                "mutation_surface": {"controls": controls}},
                               {"screen_idea": logic["screen"]})
    return paired["strategy_logic"], paired["parameters"], paired["mutation_surface"]["controls"]


def compile_template(template: Mapping, *, universe: list[str], demand: Mapping,
                     source_ref: str, dataset: Mapping, choice: Mapping | None = None) -> dict:
    """Lift constants and compile the IS choice, preserving legacy positive artifacts exactly."""
    from services.research.replication.gate_config import GateConfig

    template = validate_alpha_template(template)
    if template["scope"] != "time_series":
        raise ValueError("cross_sectional_template")
    symbols = _symbols(universe)
    if choice is None:
        choice = _compile_choice(template, dataset.get("candidate_pool_market"), dataset, symbols,
                                 GateConfig.DEFAULT_IN_SAMPLE_RATIO)
    rank = choice["convention_id"] == _RANK_CONVENTION
    params = copy.deepcopy(template["parameters"])
    zero_key = "demand_zero"
    while zero_key in params:
        zero_key += "_"
    if not rank:
        params[zero_key] = 0.0

    def lift(node):
        if "const" in node:
            key = f"literal_{len(params)}"
            while key in params:
                key += "_"
            params[key] = node["const"]
            return {"const_param": key}
        return {k: [lift(a) for a in v] if k == "args" else v for k, v in node.items()}

    signal = lift(template["expression"])
    controls = [{"parameter_key": k, "value_type": "integer" if type(v) is int else "number",
                 "current_value": v, "allowed_range": {"min": v, "max": v}, "step": 1}
                for k, v in params.items()]
    # The existing whole_governed_tw_boundary.v1 screen, from the code hypothesis_compiler uses for its
    # default (not a copy). Its constants join the declared controls; the template signal is untouched.
    logic = {"inputs": copy.deepcopy(template["inputs"])}
    screen_params: dict[str, Any] = {}
    attach_default_market_screen(logic, screen_params, controls)
    screen_params.pop("market")
    params.update(screen_params)
    if rank:
        logic["kind"] = "factor_rule_v1"
        logic, params, controls = _rank_strategy(logic, params, controls, signal, choice["rank_side"])
        # The dataset id binds the governed snapshot. Later bar values are not compile inputs.
        snapshot = [dataset["dataset_id"], dataset["source_dataset_refs"]]
        convention = [_RANK_CONVENTION, logic["screen"]]
    else:
        snapshot = dataset
        convention = _COMPILE_CONVENTION[:2]
        logic = {
            "kind": "factor_rule_v1", "inputs": logic["inputs"], "screen": logic["screen"], "signal": signal,
            "entry": {"long_when": {"op": "gt", "args": [{"ref": "signal"}, {"const_param": zero_key}]},
                      "short_when": None},
            "exit": {"max_holding_bars": None,
                     "flat_when": {"op": "not", "args": [{"op": "gt", "args": [{"ref": "signal"}, {"const_param": zero_key}]}]}},
            "strength": {"op": "clip01", "args": [{"op": "abs", "args": [{"ref": "signal"}]}]},
        }
    parameters = {**params, "market": "TW", "symbols": symbols, "bar_frequency": "1d",
                  "data_source": str(dataset["dataset_id"]), "order_quantity": 10, "quantity_type": "SHARES"}
    identity = _digest([demand["tenant_id"], demand["demand_id"], source_ref, template,
                        symbols, snapshot, parameters, signal, *convention])[:24]
    artifact = {
        "artifact_schema_version": "1.0", "artifact_id": "template-demand-" + identity,
        "strategy_id": "template-" + _digest([demand["tenant_id"], template["template_id"]])[:20],
        "version": "1.0.0",
        "algorithm_ref": {
            "engine": "lean", "repository": "ajoe734/pantheon",
            "commit": "1cfaf933fbcc119605a455ebea483d54d2521ebb",
            "path": "services/registry/strategy_artifact.py",
            "entrypoint": "services.registry.strategy_artifact:evaluate_strategy_action",
            "logic_interpreter": "services.registry.strategy_artifact:evaluate_strategy_action",
            "signal_interface": "services.execution.lean_runtime.paper_signal_producer:Strategy",
            "signal_schema_version": "1.0",
        },
        "strategy_logic": logic,
        "parameters": parameters,
        "mutation_surface": {"controls": controls,
                             "immutable_parameters": [k for k in parameters if k not in params]},
        "lineage": {"source_strategy_spec_id": "template-demand-" + identity,
                    "source_run_ids": [demand["demand_id"]],
                    "source_dataset_refs": list(dataset["source_dataset_refs"])},
        "provenance_refs": [source_ref, "research-demand:" + demand["demand_id"]],
    }
    validate_strategy_artifact(artifact)
    return artifact


def usable_symbols(template: Mapping, universe: list[str], dataset: Mapping) -> tuple[list[str], dict[str, str]]:
    """Judge a template by the fields present over the eligible boundary (``universe``).

    A boundary symbol is usable when it has rows and every input field is an observed finite number on
    every row; a symbol that lacks the data stays out with its reason (nothing is imputed, no OHLC/VWAP
    substitute). One incomplete symbol no longer rejects the template. Returns ``(usable, excluded)``;
    ``usable`` is empty when the template's dataset is not served by this authority.
    """
    wanted = _symbols(universe)
    if any(inp["dataset"] != "tw_price_volume" for inp in template["inputs"]):
        return [], {s: "template_dataset_not_served" for s in wanted}  # this bar authority serves price-volume only
    by_symbol: dict[str, list] = {s: [] for s in wanted}
    for row in dataset.get("records") or []:
        symbol = _symbols([row["instrument"]])[0]
        if symbol in by_symbol:
            by_symbol[symbol].append(row)
    usable: list[str] = []
    excluded: dict[str, str] = {}
    for symbol, rows in by_symbol.items():
        if not rows:
            excluded[symbol] = "no_bars"
            continue
        bad = next((inp["field"] for inp in template["inputs"]
                    if any(not isinstance(r.get(inp["field"]), (int, float))
                           or isinstance(r.get(inp["field"]), bool)
                           or not math.isfinite(r[inp["field"]]) for r in rows)), None)
        if bad is not None:
            excluded[symbol] = "field_incomplete:" + bad
        else:
            usable.append(symbol)
    return usable, excluded


def evaluation_cost(usable: list[str], dataset: Mapping) -> tuple[int, int]:
    """(symbols, trading days) of one evaluation over the usable symbols; nothing is sampled or trimmed."""
    wanted = set(usable)
    days = {r["date"] for r in dataset.get("records") or [] if _symbols([r["instrument"]])[0] in wanted}
    return len(wanted), len(days)


def inputs_available(template: Mapping, universe: list[str], dataset: Mapping) -> bool:
    return bool(usable_symbols(template, universe, dataset)[0])




def _gate_digest(gate) -> str:
    config = getattr(gate, "config", None)
    if config is None or isinstance(config, Mapping):
        return _digest(config)
    # GateConfig.to_dict() includes criteria but omits daily numeric thresholds.
    return _digest([config.to_dict(), {k: v for k, v in vars(config).items()
                                      if k not in ("required_criteria", "optional_criteria")}])


def _reusable_attempts(rows, demand, day):
    sources = {}
    for row in rows:
        if (row["status"] != "open" or row["tenant_id"] != demand["tenant_id"]
                or row["demand_id"] == demand["demand_id"]):
            continue
        search = (row.get("discovery") or {}).get("template_search") or {}
        for aid, receipt in (search.get("attempts") or {}).items():
            if not isinstance(receipt, dict) or receipt.get("attempt_day") != day or "reused_from" in receipt:
                continue
            gate = receipt.get("gate")
            status = receipt.get("status")
            if (status not in ("rejected", "insufficient_history") or not isinstance(gate, dict)
                    or not gate.get("gate_run_id") or gate.get("admission_status", status) != status
                    or gate.get("replication_status", "failed") not in ("failed", "insufficient_history")
                    or gate.get("passed") is True or "artifact" in receipt):
                continue
            key = receipt.get("reuse_key")
            if not isinstance(key, str):
                continue
            summary = str(gate.get("summary") or status)[:96]
            if len(json.dumps(summary)) > 100:
                summary = status
            sources[key] = {
                "reused_from": {"demand_id": row["demand_id"], "attempt_id": aid,
                                "gate_run_id": gate["gate_run_id"]},
                "status": status, "summary": summary,
            }
    return sources


def _registration_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}:{str(exc)[:200]}"


MATCH_REQUEST_LIMIT = 8
MATCH_EVALUATION_LIMIT = 16  # per demand: a demand lives days and a persona re-matches at most a few specs
TERMINAL_MATCH_STATUSES = ("registered", "gate_rejected", "no_eligible_template")


def _family_key(family_id):
    family = str(family_id or "")
    return family.rsplit(":", 1)[-1].lower() if family.startswith("template:") else ""


def _pending_match_requests(demand, evaluations):
    """Match requests without a terminal outcome: this cycle's requests plus still-open ones carried in evaluations.

    A carried open match keeps its original binding even when the persona no longer sends it.
    """
    last = ((demand.get("discovery") or {}).get("last_run") or {})
    rows = last.get("match_requests") if isinstance(last, Mapping) else None
    out, seen_ids = [], set()

    def add(mid, obj_type, obj_id, fams):
        if not isinstance(mid, str) or not mid or mid in seen_ids or len(out) >= MATCH_REQUEST_LIMIT:
            return
        if (evaluations.get(mid) or {}).get("status") in TERMINAL_MATCH_STATUSES:
            return  # decided once: never evaluated or retried again
        seen_ids.add(mid)
        families = sorted({str(f).lower() for f in fams or [] if isinstance(f, str) and f})
        out.append({"match_id": mid, "matched_object_type": obj_type,
                    "matched_object_id": obj_id, "families": families})
    for row in (rows if isinstance(rows, list) else [])[:MATCH_REQUEST_LIMIT]:
        if isinstance(row, Mapping):
            add(row.get("match_id"), row.get("matched_object_type"), row.get("matched_object_id"),
                row.get("families"))
    for mid, ev in evaluations.items():
        if isinstance(ev, Mapping):
            add(mid, ev.get("matched_object_type"), ev.get("matched_object_id"), ev.get("families"))
    return out


def _bind_match_ids(pending, family_id):
    """The one pending match this actual evaluation answers.

    An attempt is one evaluation of one template for the demand, so it belongs to exactly one match: the lowest
    match_id among those that asked for the family (independent of request order). Other matches of the same
    family get no shared outcome from it.
    """
    key = _family_key(family_id)
    asked = sorted(req["match_id"] for req in pending if key and key in req["families"])
    return asked[:1]


def _closed_matches_only(receipt, evaluations):
    """True when every match this receipt was bound to already has a terminal outcome (nothing left to retry for)."""
    ids = receipt.get("match_ids") or []
    return bool(ids) and all((evaluations.get(m) or {}).get("status") in TERMINAL_MATCH_STATUSES for m in ids)


def _match_evaluations(requests, attempts, entries, tenant_id, seen, tried, excluded):
    """One outcome per match request, from only the attempts bound to that request when they were evaluated.

    Attempts of the same family made for another match, an earlier run or no match at all never count.
    """
    skipped = {item.get("template_id") for item in excluded if item.get("template_id")}

    def untried(family):
        for view in entries:
            entry = view["entry"]
            tpl = (entry.get("metadata") or {}).get("alpha_template") or {}
            if (entry.get("artifact_type") != "alpha_template" or str(tpl.get("family") or "").lower() != family
                    or entry.get("owner_tenant") not in (tenant_id, "__builtin__")
                    or tpl.get("scope") != "time_series" or tpl.get("status") in ("retired", "rejected")
                    or tpl.get("template_id") in seen or tpl.get("template_id") in skipped):
                continue
            if f"template:{(tpl.get('origin') or {}).get('library')}:{tpl.get('family')}" not in tried:
                return True
        return False

    def has_template(family):
        for view in entries:
            entry = view["entry"]
            tpl = (entry.get("metadata") or {}).get("alpha_template") or {}
            if (entry.get("artifact_type") == "alpha_template" and str(tpl.get("family") or "").lower() == family
                    and entry.get("owner_tenant") in (tenant_id, "__builtin__")
                    and tpl.get("scope") == "time_series" and tpl.get("status") not in ("retired", "rejected")):
                return True
        return False

    out = {}
    for req in requests:
        mid, fams = req["match_id"], req["families"]
        rows = {aid: a for aid, a in attempts.items()
                if isinstance(a, Mapping) and mid in (a.get("match_ids") or ())}
        base = {"matched_object_type": req["matched_object_type"], "matched_object_id": req["matched_object_id"],
                "families": fams, "attempts": sorted(rows)[:8]}
        approved = [aid for aid, a in rows.items() if (a.get("registration") or {}).get("status") == "approved"]
        admitted = [aid for aid, a in rows.items() if a.get("status") == "admitted"]
        if approved:
            out[mid] = {**base, "status": "registered", "registered": sorted(approved)[:8]}
        elif admitted:
            out[mid] = {**base, "status": "admitted_unregistered",
                        "reason": "registration_pending_retry"}  # retried first on the next run
        elif not fams:
            out[mid] = {**base, "status": "no_eligible_template", "reason": "match_without_family"}
        elif any(untried(f) for f in fams):
            out[mid] = {**base, "status": "pending", "reason": "templates_awaiting_evaluation"}
        elif rows:
            out[mid] = {**base, "status": "gate_rejected", "reason": f"gate_not_passed:{len(rows)}_attempts"}
        elif not any(has_template(f) for f in fams):
            out[mid] = {**base, "status": "no_eligible_template",
                        "reason": "no_registered_template_for_families:" + ",".join(fams)}
        else:  # templates exist but every evaluation of them was bound to another match or to none
            out[mid] = {**base, "status": "no_eligible_template",
                        "reason": "no_unbound_evaluation_for_families:" + ",".join(fams)}
    return out


def _training_sample(market, dataset, ratio):
    """Bound the ordering hint to an aligned prefix of the screened gate's IS calendar."""
    from services.registry.factor_rule import _parse_timestamp_utc

    symbols = market.get("symbols") or {}
    if not isinstance(ratio, (float, int)) or not 0 < ratio < 1:
        return None
    params = {}
    attach_default_market_screen({}, params, [])
    size, history = params["hc_default_min_size"], params["hc_default_history"]
    if len(symbols) < size:
        return None
    # As in run_replication_backtest_protocol, cut on shared sessions, never
    # an individual symbol's bar count. Reserve the last IS day for next-open fills.
    calendar = _in_sample_calendar(market, dataset, ratio)
    stop = min(history + 30, len(calendar) - 1)
    if stop <= history:
        return None
    days = calendar[:stop]
    sample = []
    for symbol in sorted(symbols):
        bars = (symbols[symbol].get("bars") or [])[:stop]
        # The numeric series evaluator is safe only for same-day visible,
        # gap-free inputs. Never backfill a late observation into an earlier day.
        try:
            aligned = len(bars) == stop and all(
                bar["event_time"][:10] == day and
                _parse_timestamp_utc(bar["available_time"]) <= _parse_timestamp_utc(day, is_decision_time=True)
                for day, bar in zip(days, bars))
        except (KeyError, ValueError, TypeError):
            continue
        if not aligned:
            continue
        sample.append(bars)
        if len(sample) == size:
            return history, sample
    return None


def _signal_pattern(template, sample):
    """Ordering hint from sampled signs or ranks, never grounds for exclusion."""
    if any(i["dataset"] != "tw_price_volume" or i["availability_lag_days"]
           or i.get("availability_lag_minutes") for i in template["inputs"]):
        return None
    history, symbols = sample
    pattern = bytearray()
    scores = []
    for bars in symbols:
        try:
            env = {i["name"]: [bar[i["field"]] for bar in bars] for i in template["inputs"]}
            series = evaluate_alpha_template_series(template, env)
        except (KeyError, AlphaTemplateValidationError, ArithmeticError):
            return None
        scores.append(series[history:])
        pattern.extend(2 if not math.isfinite(v) else int(v > 0) for v in scores[-1])
    finite = len(pattern) - pattern.count(2)
    if not finite:
        return None
    if 0.05 <= pattern.count(1) / finite <= 0.95:
        return bytes(pattern)

    # Keep ranks distinct from sign patterns. _training_sample supplies symbols
    # in lexical order, so stable sorting breaks ties by symbol. Zero is missing.
    ranks = bytearray(b"R")
    for day in zip(*scores):
        positions = bytearray(len(day))
        present = (i for i, value in enumerate(day) if math.isfinite(value))
        for rank, i in enumerate(sorted(present, key=day.__getitem__, reverse=True), 1):
            positions[i] = rank
        ranks.extend(positions)
    return bytes(ranks)


def _ordered_template_views(entries, priority, tenant_id, seen, *, sample=None, expired=lambda: False):
    """Rotate formulas in their family slots, then prefer new signals within each priority tier."""
    def order(view):
        entry = view["entry"]
        tpl = (entry.get("metadata") or {}).get("alpha_template") or {}
        return (str(tpl.get("family") or "").lower() not in priority, entry["registry_id"])

    ordered = sorted(entries, key=order)
    slots = defaultdict(list)
    first = {}
    seen_counts = Counter()
    candidate_slots, covered = set(), set()
    for index, view in enumerate(ordered):
        entry = view["entry"]
        if (entry.get("artifact_type") != "alpha_template"
                or entry.get("owner_tenant") not in (tenant_id, "__builtin__")):
            continue
        tpl = (entry.get("metadata") or {}).get("alpha_template") or {}
        if tpl.get("scope") != "time_series" or tpl.get("status") in ("retired", "rejected"):
            continue
        # Leave invalid entries at their original positions for the usual refusal path.
        try:
            if alpha_template_definition_checksum(tpl) != entry.get("checksum"):
                continue
        except AlphaTemplateValidationError:
            continue
        family = (tpl["origin"]["library"], tpl["family"])
        # The expression references parameter names. Their values vary across siblings.
        shape = _digest([family, tpl["expression"], sorted(tpl["inputs"], key=lambda inp: inp["name"])])
        first.setdefault(shape, index)
        if tpl["template_id"] in seen:
            seen_counts[shape] += 1
            if sample and not expired() and (pattern := _signal_pattern(tpl, sample)) is not None:
                covered.add(pattern)
        else:
            slots[family].append((index, shape))
            if sample:
                candidate_slots.add(index)

    for positions in slots.values():
        # One of each shape per round. Resume a partial round with the least
        # represented shapes first, breaking ties by their first registry id.
        rounds = Counter()
        ranked = []
        for index, shape in positions:
            ranked.append((rounds[shape], seen_counts[shape], first[shape], index))
            rounds[shape] += 1
        variants = [ordered[index] for *_, index in sorted(ranked)]
        for (index, _), view in zip(positions, variants):
            ordered[index] = view
    # Drain deferred matches before ordinary candidates. Rebuild coverage
    # from receipt ids on this same prefix, never historical metrics.
    deferred = []
    for index, view in enumerate(ordered):
        if deferred and order(view)[0] != order(deferred[0])[0]:
            yield from deferred
            deferred.clear()
        pattern = None
        if index in candidate_slots and not expired():
            tpl = view["entry"]["metadata"]["alpha_template"]
            pattern = _signal_pattern(tpl, sample)
        if pattern in covered:
            deferred.append(view)
            continue
        yield view
        # The caller adds only terminal attempts and reuses to seen. A
        # refused or exhausted family must not displace another candidate.
        if pattern is not None and tpl["template_id"] in seen:
            covered.add(pattern)
    yield from deferred


def day_receipts(demand, day):
    """Only owner receipts within this demand and UTC day, including pre-checkpoint rows."""
    search = (demand.get("discovery") or {}).get("template_search") or {}
    return {
        aid: receipt for aid, receipt in (search.get("attempts") or {}).items()
        if isinstance(receipt, Mapping) and receipt.get("attempt_day") == day
        and receipt.get("demand_ref") == demand["demand_id"]
        and all(receipt.get(key, demand[key]) == demand[key] for key in ("tenant_id", "persona_id"))
    }


def search_checkpoint(demand, run_id, started_at, *, carried=()):
    """Rebuild the logical view from the locked demand, independently of process search_id."""
    prior = (demand.get("discovery") or {}).get("template_search") or {}
    daily = day_receipts(demand, started_at[:10])
    same = prior.get("logical_run_id") == run_id and prior.get("run_at", "")[:10] == started_at[:10]
    ids = set(carried)
    if same:
        ids.update(prior.get("run_attempt_ids") or ())
    own = [aid for aid, receipt in daily.items() if receipt.get("logical_run_id") == run_id
           or (aid in ids and "logical_run_id" not in receipt)]
    return {"logical_run_id": run_id, "run_at": started_at, "run_attempt_ids": own,
            "templates_attempted": sum("reused_from" not in daily[aid] for aid in own)}


class TemplateDemandSearch:
    """One bounded search, using the same durable gate counters as replication."""

    def __init__(self, *, store, gate, context_loader, lock_path: Path,
                 registrar=None, family_budget=FAMILY_TRIAL_BUDGET, run_budget=RUN_BUDGET,
                 max_symbol_days=MAX_EVALUATION_SYMBOL_DAYS,
                 memory_limit_bytes: Any = _UNSET,
                 memory_increment_bytes: int = SEARCH_COLD_BYTES,
                 cgroup_memory_max_path: Path = CGROUP_MEMORY_MAX_PATH,
                 statm_path: Path = PROC_STATM_PATH,
                 service_statm_path: Path | None = None,
                 clock=time.monotonic):
        if not 0 < family_budget <= FAMILY_TRIAL_BUDGET or not 0 < run_budget <= RUN_BUDGET:
            raise ValueError("invalid_template_search_budget")
        self.store, self.gate, self.context_loader = store, gate, context_loader
        self.registrar = registrar
        self.lock_path = Path(lock_path)
        self.family_budget, self.run_budget = family_budget, run_budget
        if not 0 < max_symbol_days <= MAX_EVALUATION_SYMBOL_DAYS:
            raise ValueError("invalid_template_search_evaluation_limit")
        self.max_symbol_days = max_symbol_days
        if not isinstance(memory_increment_bytes, int) or isinstance(memory_increment_bytes, bool) \
                or memory_increment_bytes < EVALUATION_MEMORY_INCREMENT_BYTES:
            raise ValueError("invalid_template_search_memory_increment")
        self.memory_increment_bytes = max(SEARCH_COLD_BYTES, memory_increment_bytes)
        if memory_limit_bytes is _UNSET:
            env_limit = os.getenv(MEMORY_LIMIT_ENV)
            self.memory_limit_bytes = env_limit if env_limit is not None else DEFAULT_MEMORY_LIMIT_BYTES
        else:
            self.memory_limit_bytes = memory_limit_bytes
        self.cgroup_memory_max_path = Path(cgroup_memory_max_path)
        self.statm_path = Path(statm_path)
        self.service_statm_path = service_statm_path
        self.clock = clock

    def run(self, demand, *, checkpoint=None):
        started = self.clock()
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Refresh after acquiring the search lock: concurrent persona cycles
            # must see the prior receipt before they can run the same candidate.
            rows = self.store.list(demand["tenant_id"])
            demand = next(r for r in rows
                          if r["demand_id"] == demand["demand_id"] and r["persona_id"] == demand["persona_id"])
            if demand["status"] != "open":
                return demand
            now = self.store._now().astimezone(timezone.utc)
            timestamp = now.isoformat()
            spent = 0
            if checkpoint:
                timestamp = checkpoint["run_at"]
                # Refresh under flock even when another worker dispatched with a stale snapshot.
                checkpoint = search_checkpoint(demand, checkpoint["logical_run_id"], timestamp,
                                               carried=checkpoint["run_attempt_ids"])
                spent = sum("reused_from" not in receipt for receipt in day_receipts(demand, timestamp[:10]).values())
                started = min(started, self.clock() - (now - datetime.fromisoformat(timestamp)).total_seconds())
            sources = _reusable_attempts(rows, demand, timestamp[:10])
            del rows  # retain only compact references while running a backtest
            return self._run(demand, timestamp, sources, started, checkpoint, spent)

    def _run(self, demand, timestamp, sources, started, checkpoint, spent):
        from services.research.alpha_replication.admission import evaluate_template_candidate
        from services.research.alpha_replication.revalidation_worker import release_free_memory
        from services.research.candidate_registration import TemplateProofCapturingGate

        previous = ((demand.get("discovery") or {}).get("template_search") or {}).get("attempts") or {}
        seen = {r.get("template_id") for r in previous.values() if isinstance(r, Mapping) and r.get("convention_id")}
        legacy = {r.get("template_id") for r in previous.values() if isinstance(r, Mapping)} - seen
        record = {"run_at": timestamp, "attempts": {}, "templates_attempted": 0,
                  "excluded": [], "excluded_by_reason": {}, "paper_only": True}
        if checkpoint:
            record.update(checkpoint)
        carried = record.get("run_attempt_ids", [])
        tried = set(demand["tried_families"])
        previous_evaluations = dict(((demand.get("discovery") or {}).get("template_search") or {})
                                    .get("match_evaluations") or {})
        pending_requests, match_state = [], {"entries": None}
        if previous_evaluations:  # decided outcomes ride along in every persisted record of this run
            record["match_evaluations"] = dict(list(previous_evaluations.items())[-MATCH_EVALUATION_LIMIT:])
        capturing_gate = TemplateProofCapturingGate(self.gate)
        new_attempts = 0

        def persist():
            if pending_requests and match_state["entries"] is not None:
                evaluations = _match_evaluations(
                    pending_requests, {**previous, **record["attempts"]}, match_state["entries"],
                    demand["tenant_id"], seen, tried, record["excluded"])
                merged = {**previous_evaluations, **evaluations}
                record["match_evaluations"] = dict(list(merged.items())[-MATCH_EVALUATION_LIMIT:])
            # Demand receipts are cumulative; these ids and counts belong only to this run.
            record["run_attempt_ids"] = list(dict.fromkeys([*carried, *record["attempts"]]))
            record["excluded_by_reason"] = dict(sorted(Counter(
                item["reason"] for item in record["excluded"]
            ).items()))
            return self.store.record_template_search(
                demand["tenant_id"], demand["demand_id"], record, tried_families=tried)

        def expired():
            if self.clock() - started >= RUN_TIME_BUDGET_SECONDS:
                return True
            if checkpoint:
                now = self.store._now().astimezone(timezone.utc)
                anchor = datetime.fromisoformat(timestamp)
                return now.date() != anchor.date() or (now - anchor).total_seconds() >= RUN_TIME_BUDGET_SECONDS
            return False

        try:
            if checkpoint and expired():
                record["reason"] = "run_time_budget_exhausted"
                return persist()
            context = self.context_loader(demand)
            dataset, universe = context["dataset"], _symbols(context["universe"])
            if not dataset.get("dataset_id") or not dataset.get("source_dataset_refs") or not dataset.get("records"):
                raise ValueError("governed_market_data_missing")
            if dataset.get("data_frequency") not in ("daily", "1d"):
                raise ValueError("template_search_requires_daily_bars")
            # A market supplied by the dataset owner is retained. Otherwise read
            # its exact-window attestation once before any template or trial.
            raw_market = dataset.get("candidate_pool_market") or market_from_dataset(
                dataset, project_non_traded=True, classify_filers=False)
            market = (raw_market if isinstance(raw_market, _SharedReadOnlyMarket)
                      else _SharedReadOnlyMarket(raw_market))
            gate_dataset = {**dataset, "candidate_pool_market": market}
            record["survivorship"] = {
                "window": (market.get("survivorship_attestation") or {}).get("window"),
                "screened_sessions_digest": _digest(market.get("trading_sessions") or []),
                "includes_delisted": market.get("includes_delisted") is True,
                "includes_suspended": market.get("includes_suspended") is True,
                "evidence_digest": (market.get("survivorship_attestation") or {}).get("evidence_digest"),
                "read": market.get("survivorship_read"),
            }
            if not market_survivorship_attested(market):
                record["reason"] = _survivorship_refusal(market)
                return persist()
            entries = context["templates"]
            del context
            gate_digest = _gate_digest(self.gate)
            pending_requests[:] = _pending_match_requests(demand, previous_evaluations)
            match_state["entries"] = entries
            if self.registrar is not None:
                for prev_aid, prev_receipt in previous.items():
                    if checkpoint and expired():
                        record["reason"] = "run_time_budget_exhausted"
                        return persist()
                    if (isinstance(prev_receipt, Mapping)
                            and prev_receipt.get("status") == "admitted"
                            and not _closed_matches_only(prev_receipt, previous_evaluations)
                            and (prev_receipt.get("registration") or {}).get("status") != "approved"
                            and isinstance(prev_receipt.get("artifact"), Mapping)):
                        tid = prev_receipt.get("template_id")
                        tpl_entry = next(
                            (v["entry"] for v in entries
                             if isinstance(v.get("entry"), Mapping)
                             and ((v["entry"].get("metadata") or {}).get("alpha_template") or {}).get("template_id") == tid),
                            None)
                        tpl = (validate_alpha_template(tpl_entry["metadata"]["alpha_template"])
                               if tpl_entry is not None
                               else {"template_id": tid, "inputs": prev_receipt["artifact"]["strategy_logic"]["inputs"]})
                        updated = copy.deepcopy(dict(prev_receipt))
                        try:
                            reg = self.registrar.register_passed_attempt(
                                demand=demand, template=tpl, artifact=updated["artifact"], receipt=updated)
                        except Exception as exc:  # a failed retry never stops the search
                            updated["registration_error"] = _registration_error(exc)
                        else:
                            updated.pop("registration_error", None)
                            updated.update(registration=reg, registry_id=reg["registry_id"],
                                           baseline_ref=reg["approval_decision_id"])
                        record["attempts"][prev_aid] = updated
                        persist()
            previous = {
                prev_aid: (
                    {k: prev_receipt[k] for k in ("status", "match_ids", "registration") if k in prev_receipt}
                    if isinstance(prev_receipt, Mapping)
                    else prev_receipt
                )
                for prev_aid, prev_receipt in previous.items()
            }
            # Persona match requests (mid-score seed/spec matches) steer which registered templates are evaluated
            # first; the evaluation, gate and registrar are the unchanged template path below.
            priority = {fam for req in pending_requests for fam in req["families"]}

            release_free_memory()
            ratio = getattr(getattr(self.gate, "config", None), "in_sample_ratio", None)
            sample = _training_sample(market, dataset, ratio)
            if ratio is None:
                from services.research.replication.gate_config import GateConfig
                ratio = GateConfig.DEFAULT_IN_SAMPLE_RATIO
            for view in _ordered_template_views(entries, priority, demand["tenant_id"], seen,
                                                sample=sample, expired=expired):
                if checkpoint and expired():
                    record["reason"] = "run_time_budget_exhausted"
                    break
                entry = view["entry"]
                if entry.get("artifact_type") != "alpha_template":
                    continue
                if entry.get("owner_tenant") not in (demand["tenant_id"], "__builtin__"):
                    record["excluded"].append({"registry_id": entry["registry_id"], "reason": "template_tenant_mismatch"})
                    continue
                template = validate_alpha_template(entry["metadata"]["alpha_template"])
                tid = template["template_id"]
                if alpha_template_definition_checksum(template) != entry.get("checksum"):
                    record["excluded"].append({"template_id": tid, "reason": "template_checksum_mismatch"})
                    continue
                if template["scope"] != "time_series" or template["status"] in ("retired", "rejected"):
                    record["excluded"].append({"template_id": tid, "reason": "template_ineligible"})
                    continue
                family = f"template:{template['origin']['library']}:{template['family']}"
                if family in tried or self.gate.get_family_total_trial_count(family) >= self.family_budget:
                    tried.add(family)
                    record["excluded"].append({"template_id": tid, "family_id": family, "reason": "family_tried"})
                    continue
                if tid in seen:
                    continue  # A convention-bearing receipt pins this template across snapshots.
                usable, dropped = usable_symbols(template, universe, dataset)
                if not usable:
                    record["excluded"].append({"template_id": tid, "reason": "template_inputs_missing"})
                    continue
                choice = _compile_choice(template, market, dataset, usable, ratio)
                convention = _COMPILE_CONVENTION
                if choice["convention_id"] == _RANK_CONVENTION:
                    convention = (_RANK_CONVENTION, choice["rank_side"], _COMPILE_CONVENTION[-1])
                elif tid in legacy:
                    seen.add(tid)
                    continue
                key = _digest([tid, entry["checksum"], dataset["dataset_id"], usable, convention, gate_digest])
                identity = {**choice, "template_id": tid, "family_id": family, "dataset_id": dataset["dataset_id"],
                            "attempt_day": timestamp[:10], "demand_ref": demand["demand_id"]}
                if checkpoint:
                    identity["logical_run_id"] = checkpoint["logical_run_id"]
                if dataset.get("store_version_id") is not None:
                    identity["store_version_id"] = dataset["store_version_id"]
                if key in sources:
                    aid = "reuse-" + _digest([demand["demand_id"], key])[:24]
                    seen.add(tid)
                    # This run's identity (incl. store_version_id) wins over anything an old receipt carried.
                    record["attempts"][aid] = {**sources[key], **identity}
                    continue
                if spent + new_attempts >= self.run_budget:
                    record["reason"] = "run_budget_exhausted"
                    break
                if expired():
                    record["reason"] = "run_time_budget_exhausted"
                    break
                if new_attempts:
                    # Return the previous backtest's freed pages before the guard measures this process. Measured with
                    # the governed loader at 60x487: 10 evaluations rest at 758 MiB without this, 715 MiB with it.
                    release_free_memory()
                # The market is already resident once this process has evaluated a template.
                increment = EVALUATION_MEMORY_INCREMENT_BYTES if new_attempts else self.memory_increment_bytes
                rss = process_rss_bytes(self.statm_path)
                if self.service_statm_path is not None:
                    service_rss = process_rss_bytes(self.service_statm_path)
                    rss = None if rss is None or service_rss is None else rss + service_rss
                mem_limit = container_memory_limit_bytes(self.cgroup_memory_max_path, self.memory_limit_bytes)
                if rss is None or mem_limit is None or (rss + increment) * 10 > mem_limit * 9:
                    # Fail closed before compiling or spending a trial when RSS + increment exceeds 90% of the limit
                    # or when either RSS or the memory limit cannot be read.
                    record["refused_template_id"] = tid
                    rss_label = "unreadable" if rss is None else str(rss)
                    limit_label = "unreadable" if mem_limit is None else str(mem_limit)
                    record["reason"] = (
                        f"market_evaluation_over_memory:{rss_label}+{increment}:{limit_label}"
                    )
                    break
                n_symbols, n_days = evaluation_cost(usable, dataset)
                if n_symbols * n_days > self.max_symbol_days:
                    # Second bound: fail closed before compiling or spending a trial; the boundary is never truncated.
                    record["refused_template_id"] = tid
                    record["reason"] = f"market_evaluation_over_limit:{n_symbols}x{n_days}:{self.max_symbol_days}"
                    break
                artifact = compile_template(template, universe=usable, demand=demand,
                                            source_ref="registry:" + entry["registry_id"], dataset=dataset, choice=choice)
                aid = artifact["artifact_id"]
                if aid in previous:
                    continue
                if checkpoint and expired():
                    record["reason"] = "run_time_budget_exhausted"
                    break
                new_attempts += 1
                before = self.gate.get_family_total_trial_count(family)
                response = evaluate_template_candidate(
                    gate=capturing_gate, artifact=artifact, dataset=dict(gate_dataset), demand=demand,
                    family_id=family, source_ref="registry:" + entry["registry_id"], timestamp=timestamp)
                # Incomplete histories / invalid backtests return before the gate's
                # numeric trial check. They still consumed one compiled-template trial.
                if self.gate.get_family_total_trial_count(family) == before:
                    self.gate.record_family_trial(family)
                total = self.gate.get_family_total_trial_count(family)
                bound = _bind_match_ids(pending_requests, family)
                receipt = {**identity, "reuse_key": key, "family_trial_count": total,
                           "template_checksum": entry["checksum"],
                           "persona_id": demand["persona_id"],
                           "tenant_id": demand["tenant_id"], "paper_only": True,
                           "boundary_symbols": len(usable),
                           "symbols_without_inputs": len(dropped),
                           "status": response.admission_status.value, "gate": response.to_dict()}
                if bound:
                    receipt["match_ids"] = bound  # this attempt is the evaluation those matches asked for
                if response.passed:
                    receipt.update(artifact=artifact, mechanism_status="mechanism_untested",
                                   mechanism_support=None)
                seen.add(tid)
                record["attempts"][aid] = receipt
                record["templates_attempted"] += 1
                # Commit each terminal receipt before starting registration or the next backtest.
                if total >= self.family_budget:
                    tried.add(family)
                persist()
                if response.passed and self.registrar is not None:
                    try:
                        reg = self.registrar.register_passed_attempt(
                            demand=demand, template=template, artifact=artifact, receipt=receipt,
                            backtest_evaluation=capturing_gate.last_evaluation)
                    except Exception as exc:  # attempt stays admitted; retried first on the next run
                        receipt["registration_error"] = _registration_error(exc)
                    else:
                        receipt.update(registration=reg, registry_id=reg["registry_id"],
                                       baseline_ref=reg["approval_decision_id"])
                    persist()
                capturing_gate.last_evaluation = None
                for captured_id in list(capturing_gate.evaluations) + list(capturing_gate.proofs):
                    capturing_gate.release(captured_id)
                artifact = response = receipt = None
            integrity_excluded = sum(item["reason"] in (
                "template_checksum_mismatch", "template_tenant_mismatch"
            ) for item in record["excluded"])
            if not record["templates_attempted"] and record.get("reason", "").startswith((
                "market_evaluation_over_memory:", "market_evaluation_over_limit:",
            )):
                record["reason"] = "template_search_unavailable:" + record["reason"]
            elif not record["templates_attempted"] and integrity_excluded:
                record["reason"] = (
                    "template_search_unavailable:template_integrity_mismatch:"
                    + str(integrity_excluded)
                )
            record.setdefault("reason", "search_completed")
        except Exception as exc:
            record["reason"] = f"template_search_unavailable:{type(exc).__name__}:{str(exc)[:160]}"
        return persist()
