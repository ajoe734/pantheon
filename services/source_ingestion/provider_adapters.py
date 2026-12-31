"""Allowlisted provider-owned adapter dispatch for source ingestion.

The configured connector store persists adapter names as data. This module is
the only place that maps those names to committed adapter classes, so a
connector config cannot import arbitrary code.
"""

from __future__ import annotations

import dataclasses

import json
import math
import os
import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from services.research.adapters.taiwan_market_client import MopsRouteSpec, TaiwanMarketClient, TejTableSpec

from .connectors.alpha_db import ExternalAlphaDbAdapter
from .connectors.base import SourceConnector, SourceEvidenceError, SourceRecord
from .scheduler import release_collector_delivery
from .security_listing import hosted_listing
from .connectors.crypto_coingecko import CoinGeckoSpotMarketAdapter, _coin_ids_from_symbols
from .connectors.finmind_taiwan import (
    FinMindCredentialError,
    FinMindFetchError,
    FinMindLiveFetcher,
    FinMindTaiwanBrokerBulkBackfillAdapter,
    FinMindTaiwanKBarAdapter,
    FinMindTaiwanBrokerDailyReportAdapter,
    fetch_kbar as _finmind_fetch_kbar,
    shared_kbar_budget as _finmind_shared_kbar_budget,
    FinMindTaiwanDatasetAdapter,
    FinMindTaiwanFundamentalsAdapter,
    FINMIND_FUNDAMENTAL_CATALOG,
    finmind_fundamental_venues,
    finmind_fundamental_windows,
    parse_strict_finmind_broker_date,
)
from .connectors.collector_bundle import COLLECTOR_BUNDLE_ADAPTER_TOKEN, CollectorBundleAdapter, CollectorPullResult
from .connectors.social import AdmittedSocialMediaAdapter
from .connectors.taiwan_market import MopsSourceIngestAdapter, TejSourceIngestAdapter
from .connectors.taiwan_official import (
    TAIFEX_SSF_DATASET,
    TAIFEX_SSF_MAX_RECORDS,
    TAIFEX_TX_DAILY_DATASET,
    TaifexDerivativesChipAdapter,
    TaiwanOfficialMarketDatasetAdapter,
    TdccShareholdingDistributionAdapter,
    TW_OFFICIAL_MIN_CLOSES_PER_ACTIVE_SYMBOL,
    _roc_date_to_iso,
    _rows_from_payload,
    _squash_key,
    _taifex_text_rows,
    canonical_taiwan_equity_symbol,
    governed_taiwan_calendar_evidence,
    resolve_tw_history_trading_days,
)
from .connectors.us_public import (
    FRED_API_URL,
    FinraShortSaleAdapter,
    FredMacroSeriesAdapter,
    SecEdgarFilingAdapter,
    StooqDailyOhlcvAdapter,
)
from .connectors.us_paid_broker import (
    AlphaVantageUsEquityDailyAdapter,
    IbkrBrokerReadbackAdapter,
    PolygonUsEquityDailyAdapter,
    ShioajiBrokerReadbackAdapter,
)
from .connectors.yahoo_taiwan import AnueTaiwanRssAdapter, YahooTaiwanBrokerTopAdapter, YahooTaiwanRssAdapter


Handler = Callable[[Any, Mapping[str, Any], str], tuple[SourceRecord, ...] | CollectorPullResult]


@dataclass(frozen=True)
class ProviderAdapterSpec:
    token: str
    adapter_cls: type
    handler: Handler
    config_keys: tuple[str, ...] = ()

    def build(self, connector: SourceConnector, adapter_config: Mapping[str, Any]) -> Any:
        kwargs = {key: adapter_config[key] for key in self.config_keys if key in adapter_config}
        kwargs["connector_id"] = connector.connector_id
        if "secret_ref_id" in self.config_keys and "secret_ref_id" not in kwargs and connector.secret_ref_id:
            kwargs["secret_ref_id"] = connector.secret_ref_id
        if self.adapter_cls is TaiwanOfficialMarketDatasetAdapter:
            from .chip_publication_schedule import margin_chain_wiring

            kwargs.update(margin_chain_wiring(connector.connector_id))
        return self.adapter_cls(**kwargs)


def provider_adapter_tokens() -> tuple[str, ...]:
    return tuple(sorted((*ALLOWED_PROVIDER_ADAPTERS, *PROVIDER_ADAPTER_ALIASES)))


def is_provider_adapter_allowed(token: str) -> bool:
    return _canonical_provider_adapter_token(token) in ALLOWED_PROVIDER_ADAPTERS


def validate_provider_adapter_token(token: str) -> str:
    normalized = _canonical_provider_adapter_token(token)
    if normalized not in ALLOWED_PROVIDER_ADAPTERS:
        allowed = ", ".join(provider_adapter_tokens())
        raw = str(token or "").strip()
        raise SourceEvidenceError(f"provider-owned adapter is not allowlisted: {raw or '<missing>'}; allowed={allowed}")
    return normalized


def _canonical_provider_adapter_token(token: str) -> str:
    normalized = str(token or "").strip()
    return PROVIDER_ADAPTER_ALIASES.get(normalized, normalized)


EFFECTIVE_MAX_RECORDS_KEY = "_effective_max_records"


_OFFICIAL_CHIP_DATASETS = frozenset({
    "tw_institutional_flow", "tw_margin_short_balance", "tw_securities_lending", "tw_day_trading",
})


def _chip_limit(*layers: Mapping[str, Any]) -> int:
    # A job may narrow the configured budget. Merging the dictionaries first
    # would let it erase a tighter request or adapter limit.
    limits = []
    for layer in layers:
        if "max_records" not in layer:
            continue
        value = layer["max_records"]
        if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
            value = int(value)
        if type(value) is not int or value < 1:
            raise SourceEvidenceError("chip max_records must be a positive integer")
        limits.append(value)
    return min(limits, default=100)


def _check_broker_request_dates(*layers: Mapping[str, Any]) -> None:
    # The merged request keeps one value per key and the handler reads only the
    # first alias, so every layer is compared before anything is requested.
    dates = set()
    for layer in layers:
        for key in ("trade_date", "date", "run_date"):
            value = layer.get(key)
            if value is None or not str(value).strip():
                continue
            day = parse_strict_finmind_broker_date(value)
            if day is None:
                raise SourceEvidenceError(f"invalid FinMind broker request date in {key}")
            dates.add(day)
    if len(dates) > 1:
        raise SourceEvidenceError(f"conflicting FinMind broker request dates: {sorted(dates)}")


def execute_provider_owned_adapter(
    *,
    connector: SourceConnector,
    fetch: Mapping[str, Any],
    trace_id: str,
    job_parameters: Mapping[str, Any] | None = None,
    preserve_collector_outcome: bool = False,
) -> tuple[SourceRecord, ...] | CollectorPullResult:
    """Keep tuple callers compatible; configured ingestion can retain Collector truth."""
    token = validate_provider_adapter_token(str(fetch.get("adapter") or fetch.get("provider_owned_fetcher") or ""))
    spec = ALLOWED_PROVIDER_ADAPTERS[token]
    adapter_config = _mapping(fetch.get("adapter_config"))
    fetch_request = _mapping(fetch.get("request"))
    job = _mapping(job_parameters)
    request = {**adapter_config, **fetch_request, **job}
    if spec.adapter_cls is FinMindTaiwanBrokerDailyReportAdapter:
        _check_broker_request_dates(adapter_config, fetch_request, job)
    chip = spec.adapter_cls is TaifexDerivativesChipAdapter or (
        spec.adapter_cls is TaiwanOfficialMarketDatasetAdapter
        and request.get("dataset") in _OFFICIAL_CHIP_DATASETS
    )
    if chip:
        adapter_config["max_records"] = _chip_limit(fetch, adapter_config, fetch_request, job)
    adapter = spec.build(connector, adapter_config)
    if chip:
        max_records = adapter_config["max_records"]
        if request.get("dataset") == TAIFEX_SSF_DATASET:
            max_records = min(max_records, TAIFEX_SSF_MAX_RECORDS)
    elif isinstance(adapter, (FinMindTaiwanKBarAdapter, FinMindTaiwanFundamentalsAdapter)):
        # Honor both configured and caller caps without inheriting the generic
        # 100-row default or hiding an explicit zero behind a truthy fallback.
        limits = [int(value) for value in (fetch.get("max_records"), request.get("max_records")) if value is not None]
        max_records = min(limits, default=adapter.max_records)
    else:
        max_records = int(fetch.get("max_records") or request.get("max_records") or 100)
    if max_records < 1:
        raise SourceEvidenceError("fetch.max_records must be > 0 for provider_owned_adapter")
    request[EFFECTIVE_MAX_RECORDS_KEY] = max_records
    result = spec.handler(adapter, request, trace_id)
    try:
        records = result.records if isinstance(result, CollectorPullResult) else result
        if chip:
            if len(records) > max_records:
                raise SourceEvidenceError(
                    f"{request.get('dataset')} exceeds max_records {max_records}; refusing to truncate a chip batch"
                )
        else:
            records = records[:max_records]
        source_dated = chip or isinstance(adapter, TdccShareholdingDistributionAdapter)
        records = tuple(
            _attach_run_metadata(record, token=token, request=request, source_dated=source_dated) for record in records
        )
        if preserve_collector_outcome and isinstance(result, CollectorPullResult):
            return replace(result, records=records)
        return records
    except BaseException:
        # A configured delivery holds the components store lock until it is acknowledged or released,
        # and no caller has it yet; the traceback would otherwise keep it, and the lock, alive.
        if isinstance(result, CollectorPullResult):
            release_collector_delivery(result.delivery)
        raise


def _mapping(value: Any) -> dict[str, Any]:
    if value in (None, ""):
        return {}
    if not isinstance(value, Mapping):
        raise SourceEvidenceError("provider-owned adapter config/request must be an object")
    return dict(value)


def _require(value: Any, field_name: str) -> Any:
    if value in (None, "", [], {}):
        raise SourceEvidenceError(f"provider-owned adapter request.{field_name} is required")
    return value


def _string_list(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()]


def _single_symbol(request: Mapping[str, Any]) -> str | None:
    symbol = str(request.get("symbol") or "").strip().upper()
    if symbol:
        return symbol
    symbols = _string_list(request.get("symbols"))
    if len(symbols) == 1:
        return symbols[0].upper()
    return None


def _bool(value: Any, *, default: bool = False) -> bool:
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _request_value(request: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in request and request[key] not in (None, ""):
            return request[key]
    return None


def _read_json_payload_file(file_path: str, *, field_name: str) -> Any:
    path = Path(file_path)
    if not path.exists() or not path.is_file():
        raise SourceEvidenceError(f"{field_name} requires payload or an existing JSON readback file")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SourceEvidenceError(f"{field_name} could not read JSON readback file") from exc


def _provider_date(fields: Mapping[str, Any]) -> str | None:
    """Require all supplied session aliases to agree, including ROC dates."""
    dates = set()
    for key, value in fields.items():
        if _squash_key(str(key)) not in {"date", "日期", "資料日期", "tradedate", "tradingdate", "publicationdate"}:
            continue
        if value is None or not str(value).strip():
            continue
        if not re.fullmatch(r"\d{3,4}(?:([-/])\d{2}\1\d{2}|\d{4})", str(value).strip()):
            raise SourceEvidenceError(f"invalid provider date in {key}")
        try:
            dates.add(date.fromisoformat(_roc_date_to_iso(value)).isoformat())
        except ValueError as exc:
            raise SourceEvidenceError(f"invalid provider date in {key}") from exc
    if len(dates) > 1:
        raise SourceEvidenceError("conflicting provider dates")
    return next(iter(dates), None)


def _chip_payload_date(payload: Any, *, allow_inferred: bool = False, single_session: bool = False) -> str | None:
    # Some connectors silently skip undated rows. Check before normalization
    # so even a partially dated response cannot look complete.
    header = _provider_date(payload) if isinstance(payload, Mapping) else None
    sessions = set()
    for raw in _rows_from_payload(payload):
        session = _provider_date(raw) or header
        if not session and not allow_inferred:
            raise SourceEvidenceError("missing provider date for chip row")
        if header and header != session:
            raise SourceEvidenceError("conflicting payload and row dates")
        sessions.add(session)
    if single_session and len(sessions) > 1:
        raise SourceEvidenceError("mixed provider sessions in one chip snapshot")
    return header


def _check_chip_session(metadata: Mapping[str, Any]) -> None:
    row = _mapping(metadata.get("normalized_row"))
    session = row.get("date")
    try:
        if date.fromisoformat(session).isoformat() != session:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise SourceEvidenceError("missing or invalid normalized chip date") from exc
    if metadata.get("date") != session:
        raise SourceEvidenceError("conflicting metadata and normalized chip dates")
    raw = row.get("raw_market_row") or row.get("raw_row") or {}
    if _provider_date(raw) not in (None, session):
        raise SourceEvidenceError("conflicting raw and normalized chip dates")
    for source in (metadata, row):
        for key in ("trade_date", "as_of_date", "price_date", "event_time"):
            if source.get(key) not in (None, "") and str(source[key])[:10] != session:
                raise SourceEvidenceError(f"conflicting chip date in {key}")


def _attach_run_metadata(
    record: SourceRecord, *, token: str, request: Mapping[str, Any], source_dated: bool,
) -> SourceRecord:
    metadata = dict(record.metadata)
    if source_dated:
        _check_chip_session(metadata)
    metadata.setdefault("provider_owned_adapter", token)
    if request:
        job = {
            key: value
            for key, value in request.items()
            if key
            in {
                "dataset",
                "run_date",
                "date",
                "symbol",
                "symbols",
                "market",
                "cadence",
                "batch_index",
                "batch_count",
            }
        }
        if job:
            metadata.setdefault("ingest_job", job)
            if "dataset" in job:
                metadata.setdefault("dataset", job["dataset"])
            # Storage prefers as_of_date to date. Keep the requested session
            # only in ingest_job for chip snapshots and dated cash history.
            dated_bar = metadata.get("dataset") == "tw_price_daily" and (
                metadata.get("date") or metadata.get("event_time") or metadata.get("trade_date")
            )
            if not source_dated and not dated_bar:
                if "run_date" in job:
                    metadata.setdefault("as_of_date", job["run_date"])
                if "date" in job:
                    metadata.setdefault("as_of_date", job["date"])
            symbol = _single_symbol(job)
            if symbol:
                metadata.setdefault("symbol", symbol)
    return SourceRecord(
        source_id=record.source_id,
        connector_id=record.connector_id,
        source_type=record.source_type.value,
        title=record.title,
        content_ref=record.content_ref,
        status=record.status.value,
        metadata=metadata,
        trace_id=record.trace_id,
        created_at=record.created_at,
    )


def _finmind_dataset(adapter: FinMindTaiwanDatasetAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    return adapter.records_from_data_payload(
        str(_require(request.get("dataset"), "dataset")),
        _require(request.get("payload"), "payload"),
        api_endpoint=request.get("api_endpoint"),
        trace_id=trace_id,
    )


FINMIND_BROKER_REFRESH_MAX_SYMBOLS = 200
_TW_SYMBOL_SUFFIXES = (".TWSE", ".TWO", ".TW", ".TPEX", ".TPEx")


def _finmind_stock_code(symbol: str) -> str:
    """Map resolver symbols (2330.TW / 2317.TWSE / 6488.TWO) to FinMind bare data_id."""
    text = str(symbol).strip().upper()
    for suffix in _TW_SYMBOL_SUFFIXES:
        if text.endswith(suffix.upper()):
            return text[: -len(suffix)]
    return text


def _finmind_broker(
    adapter: FinMindTaiwanBrokerDailyReportAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    trade_date = request.get("trade_date") or request.get("date") or request.get("run_date")
    if request.get("payload") not in (None, "", [], {}):
        return adapter.records_from_daily_report_payload(
            request["payload"],
            symbol=_single_symbol(request),
            trade_date=trade_date,
            source_url=request.get("source_url"),
            available_time=request.get("available_time"),
            trace_id=trace_id,
        )
    # No payload: scheduled daily refresh. Fetch live per resolved active symbol
    # through FinMindLiveFetcher (token/egress/quota handling lives there).
    symbols = [_finmind_stock_code(item) for item in _string_list(request.get("symbols"))]
    single = _single_symbol(request)
    if single:
        symbols.append(_finmind_stock_code(single))
    symbols = list(dict.fromkeys(item for item in symbols if item))
    if not symbols:
        raise SourceEvidenceError("provider-owned adapter request.symbols is required")
    if len(symbols) > FINMIND_BROKER_REFRESH_MAX_SYMBOLS:
        raise SourceEvidenceError(
            f"FinMind broker refresh symbol budget exceeded ({len(symbols)} > {FINMIND_BROKER_REFRESH_MAX_SYMBOLS})"
        )
    trade_date = str(_require(trade_date, "run_date"))
    fetcher = FinMindLiveFetcher(secret_ref_id=adapter.secret_ref_id)
    if not fetcher.credential_status().get("available"):
        # Missing credential: zero network, no records, nothing mutated.
        raise FinMindCredentialError(f"missing credential at {adapter.secret_ref_id}")
    records: list[SourceRecord] = []
    covered: list[str] = []
    missing: list[str] = []
    for symbol in symbols:
        try:
            payload, quota_meta = fetcher.fetch_broker_report(symbol, trade_date)
            symbol_records = adapter.records_from_daily_report_payload(
                payload,
                symbol=symbol,
                trade_date=trade_date,
                source_url=quota_meta.get("request_url"),
                available_time=request.get("available_time"),
                trace_id=trace_id,
            )
            if symbol_records:
                records.extend(symbol_records)
                covered.append(symbol)
            else:
                missing.append(symbol)
        except FinMindCredentialError:
            raise
        except FinMindFetchError as exc:
            raise SourceEvidenceError(f"FinMind broker fetch failed for {symbol}: {exc}") from exc
    if not records:
        raise SourceEvidenceError(
            f"FinMind broker refresh returned no rows for any requested symbol: {','.join(missing)}"
        )
    # Coverage-aware outcome: records carry the requested/covered/missing split so a
    # symbol without rows is explicitly partial and never silently counted as fresh.
    coverage = {
        "status": "partial" if missing else "complete",
        "trade_date": trade_date,
        "requested_symbols": list(symbols),
        "covered_symbols": covered,
        "missing_symbols": missing,
    }
    return tuple(
        replace(record, metadata={**dict(record.metadata), "refresh_coverage": coverage})
        for record in records
    )


def _parse_symbol_history_starts(
    raw: Any,
    venues: Mapping[str, tuple[str, str]],
    run_end: str,
) -> dict[str, str]:
    """Validate optional per-symbol history start overrides (``YYYY-MM`` or ``YYYY-MM-DD``).

    Keys may be bare stock codes (``"2330"``) or venue-qualified symbols (``"2330.TW"`` /
    ``"2330.TWSE"`` / ``"6488.TWO"`` / ``"6488.TPEX"``) and must belong to ``venues`` with a
    matching venue. Returns ``{bare_code: "YYYY-MM-DD"}``.
    """
    if raw in (None, ""):
        return {}
    if not isinstance(raw, Mapping):
        raise SourceEvidenceError("provider-owned adapter request.symbol_history_starts must be an object")
    end_date = date.fromisoformat(str(run_end)[:10])
    parsed: dict[str, str] = {}
    for raw_symbol, raw_start in raw.items():
        key = str(raw_symbol or "").strip().upper()
        if not key:
            raise SourceEvidenceError("provider-owned adapter request.symbol_history_starts contains an empty symbol key")
        if "." in key:
            resolved = finmind_fundamental_venues([key])
            code, (venue, _) = next(iter(resolved.items()))
            if code not in venues:
                raise SourceEvidenceError(
                    f"provider-owned adapter request.symbol_history_starts symbol {key!r} is not in requested symbols"
                )
            if venues[code][0] != venue:
                raise SourceEvidenceError(
                    f"provider-owned adapter request.symbol_history_starts symbol {key!r} venue {venue} "
                    f"does not match requested venue {venues[code][0]}"
                )
        else:
            code = key
            if code not in venues:
                raise SourceEvidenceError(
                    f"provider-owned adapter request.symbol_history_starts symbol {key!r} is not in requested symbols"
                )
        if not isinstance(raw_start, str):
            raise SourceEvidenceError(
                f"provider-owned adapter request.symbol_history_starts[{raw_symbol!r}] must be a YYYY-MM or YYYY-MM-DD string"
            )
        text = raw_start.strip()
        if len(text) == 7 and text[4] == "-" and text[:4].isdigit() and text[5:7].isdigit():
            normalized = f"{text}-01"
        elif len(text) == 10 and text[4] == "-" and text[7] == "-" and text[:4].isdigit() and text[5:7].isdigit() and text[8:10].isdigit():
            normalized = text
        else:
            raise SourceEvidenceError(
                f"provider-owned adapter request.symbol_history_starts[{raw_symbol!r}] must be YYYY-MM or YYYY-MM-DD, got {raw_start!r}"
            )
        try:
            start_date = date.fromisoformat(normalized)
        except ValueError as exc:
            raise SourceEvidenceError(
                f"provider-owned adapter request.symbol_history_starts[{raw_symbol!r}] is not a valid calendar date: {raw_start!r}"
            ) from exc
        if start_date > end_date:
            raise SourceEvidenceError(
                f"provider-owned adapter request.symbol_history_starts[{raw_symbol!r}]={normalized} is after run_date {end_date.isoformat()}"
            )
        existing = parsed.get(code)
        if existing is not None and existing != normalized:
            raise SourceEvidenceError(
                f"provider-owned adapter request.symbol_history_starts has conflicting start dates for {code}: "
                f"{existing} vs {normalized}"
            )
        parsed[code] = normalized
    return parsed


def _finmind_fundamentals(
    adapter: FinMindTaiwanFundamentalsAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    """Governed FinMind revenue / statements / valuation for the resolved active symbols.

    The result is complete or the run fails: a record cap that cannot hold every
    resolved symbol's window raises instead of truncating, and a symbol with no rows
    is recorded as missing coverage rather than counted as fresh.
    """
    dataset = str(_require(request.get("dataset"), "dataset"))
    spec = next((item for item in FINMIND_FUNDAMENTAL_CATALOG if item["normalized_dataset"] == dataset), None)
    if spec is None:
        raise SourceEvidenceError(f"FinMind fundamentals does not admit dataset {dataset!r}")
    symbols = list(dict.fromkeys(
        item for item in (*_string_list(request.get("symbols")), *([_single_symbol(request)] if _single_symbol(request) else []))
        if item
    ))
    if not symbols:
        raise SourceEvidenceError("provider-owned adapter request.symbols is required")
    venues = finmind_fundamental_venues(symbols)
    run_date = str(_require(request.get("run_date") or request.get("date"), "run_date"))
    default_windows = finmind_fundamental_windows(dataset, run_date)
    default_end = max(w[1] for w in default_windows)
    history_starts = _parse_symbol_history_starts(request.get("symbol_history_starts"), venues, default_end)
    names = [spec["dataset"], *([spec["companion_dataset"]] if spec.get("companion_dataset") else [])]
    supplied = _mapping(request.get("payloads")) if request.get("payloads") not in (None, "") else None
    fetcher = FinMindLiveFetcher(secret_ref_id=adapter.secret_ref_id)
    if supplied is None and not fetcher.credential_status().get("available"):
        raise FinMindCredentialError(f"missing credential at {adapter.secret_ref_id}")
    rows: list[dict[str, Any]] = []
    covered: list[str] = []
    per_symbol: dict[str, dict[str, Any]] = {}
    all_starts: list[str] = []
    for code in venues:
        sym_windows = ((history_starts[code], default_end),) if code in history_starts else default_windows
        sym_start = min(w[0] for w in sym_windows)
        sym_end = max(w[1] for w in sym_windows)
        all_starts.append(sym_start)
        if supplied is not None:
            payloads = {name: [r for r in _rows_of(supplied.get(name)) if str(r.get("stock_id")) == code] for name in names}
        else:
            payloads = {}
            for name in names:
                merged: dict[str, Mapping[str, Any]] = {}
                for w_start, w_end in sym_windows:
                    try:
                        fetched, _ = fetcher.fetch_dataset(name, symbol=code, start_date=w_start, end_date=w_end)
                    except FinMindCredentialError:
                        raise
                    except FinMindFetchError as exc:
                        raise SourceEvidenceError(f"FinMind {name} fetch failed for {code}: {exc}") from exc
                    for row in _rows_of(fetched):
                        merged[json.dumps(row, sort_keys=True, default=str)] = row
                payloads[name] = list(merged.values())
        symbol_rows = adapter.rows_from_payloads(
            dataset, payloads, symbols=[venues[code][1]], ingest_time=request.get("ingest_time"))
        missing_datasets = [name for name in names if not payloads.get(name)]
        event_dates = [str(r["event_time"])[:10] for r in symbol_rows if r.get("event_time")]
        per_symbol[code] = {
            "symbol_canonical": venues[code][1],
            "requested_start": sym_start,
            "requested_end": sym_end,
            "covered": bool(symbol_rows),
            "row_count": len(symbol_rows),
            "earliest_event_time": min(event_dates) if event_dates else None,
            "latest_event_time": max(event_dates) if event_dates else None,
            "missing": not bool(symbol_rows),
            **({"missing_datasets": missing_datasets} if missing_datasets else {}),
        }
        if symbol_rows:
            rows.extend(symbol_rows)
            covered.append(code)
    raw_cap = request.get(EFFECTIVE_MAX_RECORDS_KEY)
    if raw_cap is None:
        raw_cap = request.get("max_records")
    max_records = int(adapter.max_records if raw_cap is None else raw_cap)
    if max_records < 1:
        raise SourceEvidenceError("fetch.max_records must be > 0 for provider_owned_adapter")
    if len(rows) > max_records:
        raise SourceEvidenceError(
            f"FinMind {dataset}: max_records cannot hold the complete window; required={len(rows)} "
            f"allowed={max_records}; no records emitted"
        )
    if not rows:
        raise SourceEvidenceError(f"FinMind {dataset} returned no rows for any requested symbol: {','.join(venues)}")
    missing = [code for code in venues if code not in covered]
    coverage = {
        "status": "partial" if missing else "complete",
        "dataset": dataset,
        "window_start": min(all_starts),
        "window_end": default_end,
        "windows": [list(w) for w in default_windows],
        "requested_symbols": list(venues),
        "covered_symbols": covered,
        "missing_symbols": missing,
        "symbol_history_starts": dict(history_starts),
        "per_symbol": per_symbol,
    }
    return tuple(
        replace(record, metadata={**dict(record.metadata), "refresh_coverage": coverage})
        for record in adapter.records_from_rows(rows, trace_id=trace_id)
    )


def _rows_of(payload: Any) -> list[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        payload = payload.get("data")
    return [row for row in (payload or ()) if isinstance(row, Mapping)]


def _finmind_kbar(
    adapter: FinMindTaiwanKBarAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    symbol = str(_require(request.get("symbol"), "symbol"))
    session_date = str(_require(request.get("date") or request.get("run_date"), "date"))
    payload = request.get("payload")
    quota_meta = request.get("quota_meta")
    fetched_at = request.get("fetched_at")
    if payload is None:
        # Production path: real budgeted FinMind fetch (shared 4,500/h, 402 stop).
        fetcher = FinMindLiveFetcher(secret_ref_id=adapter.secret_ref_id)
        if not fetcher.credential_status().get("available"):
            raise FinMindCredentialError(f"missing credential at {adapter.secret_ref_id}")
        result = _finmind_fetch_kbar(
            fetcher, symbol, session_date, budget=_finmind_shared_kbar_budget()
        )
        if result.status != "ok":
            raise SourceEvidenceError(
                f"FinMind KBar fetch stopped ({result.status}) for {symbol}; "
                f"resume after {result.resume_after_seconds}s; no retry in this window"
            )
        payload, quota_meta = result.payload, dict(result.quota_meta)
        fetched_at = quota_meta.get("fetched_at")
    records = adapter.records_from_kbar_payload(
        payload,
        symbol=symbol,
        session_date=session_date,
        fetched_at=_require(fetched_at, "fetched_at"),
        reconciled_at=request.get("reconciled_at"),
        provider_published_at=request.get("provider_published_at"),
        quota_meta=quota_meta,
        is_trading_day=_kbar_trading_day_gate(request),
        trace_id=trace_id,
    )
    max_records = int(request.get(EFFECTIVE_MAX_RECORDS_KEY) or request.get("max_records") or adapter.max_records)
    if len(records) > max_records:
        raise SourceEvidenceError(
            f"FinMind KBar {symbol} {session_date}: max_records cannot hold the complete symbol-day; "
            f"required={len(records)} allowed={max_records}; no records emitted"
        )
    return records


def _kbar_trading_day_gate(request: Mapping[str, Any]) -> Any:
    """Caller calendar restrictions may add closures to the governed calendar."""
    from services.execution.lean_runtime.instrument_candidates import is_trading_day

    gate = request.get("is_trading_day")
    closed = {
        str(d)[:10]
        for key in ("closed_dates", "holidays")
        for d in (request.get(key) or ())
    }
    return lambda day: (
        is_trading_day(day) and day.isoformat() not in closed
        and (not callable(gate) or bool(gate(day)))
    )


def _finmind_storage(
    adapter: FinMindTaiwanBrokerBulkBackfillAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    return adapter.records_from_storage_objects_payload(
        _require(request.get("payload"), "payload"),
        dataset=str(request.get("dataset") or "TaiwanStockTradingDailyReport"),
        date=str(_require(request.get("date") or request.get("run_date"), "date")),
        trace_id=trace_id,
    )


def _yahoo_broker(adapter: YahooTaiwanBrokerTopAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    return adapter.records_from_html(
        str(_require(_single_symbol(request), "symbol")),
        str(_require(request.get("html_text") or request.get("payload"), "html_text")),
        source_url=request.get("source_url"),
        available_time=request.get("available_time"),
        trace_id=trace_id,
    )


def _yahoo_rss(adapter: YahooTaiwanRssAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    return adapter.records_from_rss(
        str(_require(request.get("rss_xml") or request.get("payload"), "rss_xml")),
        feed_url=request.get("feed_url"),
        trace_id=trace_id,
    )


def _anue_rss(adapter: AnueTaiwanRssAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    return adapter.records_from_rss(
        str(_require(request.get("rss_xml") or request.get("payload"), "rss_xml")),
        feed_url=request.get("feed_url"),
        trace_id=trace_id,
    )


def _mops_route(payload: Mapping[str, Any]) -> MopsRouteSpec:
    return MopsRouteSpec(
        route_id=str(payload["route_id"]),
        title_zh=str(payload["title_zh"]),
        category=str(payload["category"]),
        source_type=str(payload["source_type"]),
        endpoint_path=str(payload["endpoint_path"]),
        method=str(payload.get("method") or "POST"),
        default_params=dict(payload.get("default_params") or {}),
        required_params=tuple(str(item) for item in payload.get("required_params") or ()),
        export_csv_path=payload.get("export_csv_path"),
        allow_fetch=bool(payload.get("allow_fetch", True)),
        tags=tuple(str(item) for item in payload.get("tags") or ()),
    )


_DEFAULT_FETCH_PRICE_HISTORY_PAYLOAD = TaiwanOfficialMarketDatasetAdapter.fetch_price_history_payload
_DEFAULT_FETCH_PRICE_HISTORY_RECORDS = TaiwanOfficialMarketDatasetAdapter.fetch_price_history_records


def _taiwan_official(
    adapter: TaiwanOfficialMarketDatasetAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    """Hosted connector layer of the dated security listing: when nothing else supplies a filter, the hosted
    listing (SOURCE-HOSTED-LISTING-STATE-AND-PIN-SOURCE-20261118) does. In shadow it only counts."""
    hosted = hosted_listing() if request.get("listing_filter") is None and adapter.listing_filter is None else None
    flt = hosted.filter_for_run(layer="connector") if hosted is not None else None
    if flt is None:
        return _taiwan_official_records(adapter, request, trace_id)
    try:
        return _taiwan_official_records(adapter, {**request, "listing_filter": flt}, trace_id)
    finally:
        hosted.record_run(str(request.get("ingest_run_id") or trace_id or ""), flt, layer="connector")


def _taiwan_official_records(
    adapter: TaiwanOfficialMarketDatasetAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    from .chip_publication_schedule import margin_chain_wiring

    if adapter.previous_session_lookup is None:
        wiring = margin_chain_wiring(adapter.connector_id)
        if wiring:
            adapter = dataclasses.replace(adapter, **wiring)
    request_listing_filter = request.get("listing_filter")
    if request_listing_filter is not None and request_listing_filter is not adapter.listing_filter:
        adapter = dataclasses.replace(adapter, listing_filter=request_listing_filter)
    if request.get("bundle_transport") is not None or request.get("bundle_root") not in (None, ""):
        adapter = TaiwanOfficialMarketDatasetAdapter(
            listing_filter=adapter.listing_filter,
            connector_id=adapter.connector_id,
            max_records=adapter.max_records,
            source_metadata=adapter.source_metadata,
            connector_metadata=adapter.connector_metadata,
            bundle_transport=request.get("bundle_transport") or adapter.bundle_transport,
            bundle_root=request.get("bundle_root") or adapter.bundle_root,
            previous_session_lookup=adapter.previous_session_lookup,
            accept_first_load=adapter.accept_first_load,
        )
    dataset = str(request.get("dataset") or "tw_price_daily")
    venues = _string_list(request.get("venues") or request.get("venue")) or ["TWSE", "TPEx"]
    payloads = _mapping(request.get("payloads")) if request.get("payloads") not in (None, "") else {}
    single_payload = request.get("payload")
    timeout_seconds = float(request.get("timeout_seconds") or 20.0)
    requested_priority_symbols = _string_list(request.get("priority_symbols"))
    active_priority_symbols = _string_list(
        os.getenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "").split(",")
    )
    raw_history_symbols = (
        request.get("history_symbols")
        or request.get("tw_history_symbols")
        or os.getenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", "")
    )
    if isinstance(raw_history_symbols, str):
        configured_history_symbols = _string_list(raw_history_symbols.split(","))
    else:
        configured_history_symbols = _string_list(raw_history_symbols)

    priority_symbols = tuple(
        dict.fromkeys(
            canonical_taiwan_equity_symbol(symbol)
            for symbol in (
                *active_priority_symbols,
                *configured_history_symbols,
                *requested_priority_symbols,
            )
            if str(symbol).strip()
        )
    )
    history_trading_days = resolve_tw_history_trading_days(
        request.get("history_trading_days") or request.get("tw_history_trading_days")
    )
    max_records = int(
        request.get(EFFECTIVE_MAX_RECORDS_KEY)
        or request.get("max_records")
        or getattr(adapter, "max_records", 100)
    )
    required_priority_records = (
        len(priority_symbols) * TW_OFFICIAL_MIN_CLOSES_PER_ACTIVE_SYMBOL
        if dataset == "tw_price_daily"
        else len(priority_symbols)
    )
    if required_priority_records > max_records:
        raise SourceEvidenceError(
            "bounded official refresh max_records cannot hold the minimum closes for every "
            "active Taiwan paper symbol: "
            f"symbols={','.join(priority_symbols)} "
            f"required={required_priority_records} allowed={max_records}"
        )
    # Daily coverage preferences use the existing symbol request contract without
    # turning those rows into additional monthly-history fetches.
    desired_symbols = (
        tuple(dict.fromkeys(
            canonical_taiwan_equity_symbol(symbol)
            for symbol in (*_string_list(request.get("symbols")), *_string_list(request.get("symbol")))
        ))
        if dataset == "tw_price_daily" else ()
    )
    records: list[SourceRecord] = []
    for venue in venues:
        payload = (
            payloads.get(venue, payloads.get(str(venue).upper(), single_payload))
            if dataset == "tw_price_daily"
            else payloads.get(venue) or payloads.get(str(venue).upper()) or single_payload
        )
        if payload in (None, ""):
            payload = adapter.fetch_payload(dataset, venue, timeout_seconds=timeout_seconds)
        record_limit = None
        if dataset in _OFFICIAL_CHIP_DATASETS:
            full_market = adapter._is_full_market_chip(dataset)
            # Whole-market connectors already reject overflow. Other connectors
            # need one extra row to distinguish an exact fit from truncation.
            record_limit = max_records if full_market else max_records + 1
            trade_date = _chip_payload_date(
                payload, allow_inferred=full_market and dataset == "tw_margin_short_balance",
                single_session=full_market,
            )
        else:
            trade_date = request.get("trade_date") or request.get("date") or request.get("run_date")
        records.extend(
            adapter.records_from_payload(
                dataset,
                venue,
                payload,
                source_dataset=request.get("source_dataset"),
                api_endpoint=request.get("api_endpoint"),
                trade_date=trade_date,
                max_records=record_limit,
                available_time=request.get("available_time"),
                universe_tier=str(request.get("universe_tier") or "core_universe"),
                priority_symbols=(*priority_symbols, *desired_symbols),
                trace_id=trace_id,
            )
        )
    if adapter._is_full_market_chip(dataset) and records:
        sessions = {record.metadata.get("date") for record in records}
        if len(sessions) != 1:
            raise SourceEvidenceError("mixed sessions in a full-market chip batch")
        # The connector only adds session_chain to inferred margin rows.
        # An unchecked weekday outside the governed calendar is not proof.
        inferred = [r.metadata["normalized_row"] for r in records if "session_chain" in r.metadata["normalized_row"]]
        if inferred:
            session = inferred[0]["date"]
            if not governed_taiwan_calendar_evidence(venue="TWSE", trade_date=session):
                raise SourceEvidenceError("no governed calendar for inferred margin session")
            if inferred[0]["session_chain"]["status"] == "chain_verified" and not any(
                row.get("margin_previous_balance") is not None or row.get("short_previous_balance") is not None
                for row in inferred
            ):
                raise SourceEvidenceError("no comparable previous balances for inferred margin session")
    reserved_daily: list[SourceRecord] = []
    per_symbol_depth = history_trading_days
    if dataset == "tw_price_daily":
        daily_by_symbol: dict[str, SourceRecord] = {}
        for record in records:
            symbol = str(record.metadata.get("symbol_canonical") or "").upper()
            normalized = record.metadata.get("normalized_row")
            row = normalized if isinstance(normalized, Mapping) else record.metadata
            close = row.get("close")
            event_time = str(row.get("date") or row.get("event_time") or "").strip()
            if (
                isinstance(close, (int, float))
                and not isinstance(close, bool)
                and math.isfinite(float(close))
                and float(close) > 0
                and event_time
            ):
                prior = daily_by_symbol.get(symbol)
                if prior is None or event_time > str(prior.metadata.get("event_time") or ""):
                    daily_by_symbol[symbol] = record
        missing_desired = [symbol for symbol in desired_symbols if symbol not in daily_by_symbol]
        if missing_desired:
            raise SourceEvidenceError(
                "bounded official refresh did not resolve requested Taiwan daily symbols: "
                + ", ".join(missing_desired)
            )
        reserved_daily = [daily_by_symbol[symbol] for symbol in desired_symbols if symbol not in priority_symbols]
        represented_venues = {
            str(record.metadata.get("venue") or "").upper()
            for symbol, record in daily_by_symbol.items()
            if symbol in priority_symbols or symbol in desired_symbols
        }
        # Reserve one eligible current row for an otherwise unrepresented venue
        # before sharing the remaining budget across priority history (#6907).
        # Only accepted normalized rows can establish representation.
        for symbol, record in daily_by_symbol.items():
            venue = str(record.metadata.get("venue") or "").upper()
            if venue not in represented_venues:
                reserved_daily.append(record)
                represented_venues.add(venue)
        required_records = required_priority_records + len(reserved_daily)
        if required_records > max_records:
            raise SourceEvidenceError(
                "bounded official refresh max_records cannot hold priority history and daily venue coverage: "
                f"required={required_records} allowed={max_records}"
            )
        if priority_symbols:
            per_symbol_depth = min(history_trading_days, (max_records - len(reserved_daily)) // len(priority_symbols))
    if dataset == "tw_price_daily" and priority_symbols:
        current_by_symbol = {symbol: daily_by_symbol[symbol] for symbol in priority_symbols if symbol in daily_by_symbol}
        missing = [symbol for symbol in priority_symbols if symbol not in current_by_symbol]
        if missing:
            raise SourceEvidenceError(
                "bounded official refresh did not resolve active Taiwan paper symbols: "
                + ", ".join(missing)
            )
        configured_history = _mapping(request.get("history_payloads"))
        has_bundle_transport = adapter._resolve_bundle_transport() is not None
        is_history_patched = (
            TaiwanOfficialMarketDatasetAdapter.fetch_price_history_payload
            is not _DEFAULT_FETCH_PRICE_HISTORY_PAYLOAD
            or TaiwanOfficialMarketDatasetAdapter.fetch_price_history_records
            is not _DEFAULT_FETCH_PRICE_HISTORY_RECORDS
        )
        priority_history: list[SourceRecord] = []
        for symbol in priority_symbols:
            current = current_by_symbol[symbol]
            current_row = current.metadata.get("normalized_row")
            if not isinstance(current_row, Mapping):
                raise SourceEvidenceError(
                    f"active Taiwan paper symbol has no normalized official row: {symbol}"
                )
            anchor_date = str(current_row.get("date") or current_row.get("event_time") or "")
            venue = "TWSE" if symbol.endswith(".TWSE") else "TPEx"
            supplied_payloads = configured_history.get(symbol)
            min_closes_required = TW_OFFICIAL_MIN_CLOSES_PER_ACTIVE_SYMBOL
            if supplied_payloads is None:
                if (
                    has_bundle_transport
                    or is_history_patched
                    or _bool(request.get("require_price_history_bundle"), default=False)
                ):
                    history_records = adapter.fetch_price_history_records(
                        symbol,
                        venue,
                        anchor_date=anchor_date,
                        history_trading_days=history_trading_days,
                        timeout_seconds=timeout_seconds,
                        trace_id=trace_id,
                    )
                else:
                    # OpenAPI-only daily price refresh: never contact exchange website history endpoints.
                    history_records = tuple()
                    min_closes_required = 1
            else:
                if isinstance(supplied_payloads, Mapping):
                    payload_sequence: Sequence[Any] = (supplied_payloads,)
                elif isinstance(supplied_payloads, Sequence) and not isinstance(
                    supplied_payloads,
                    (str, bytes, bytearray),
                ):
                    payload_sequence = supplied_payloads
                else:
                    raise SourceEvidenceError(
                        f"official history payloads for {symbol} must be an object or list"
                    )
                loaded: list[SourceRecord] = []
                for payload in payload_sequence:
                    if not isinstance(payload, Mapping):
                        raise SourceEvidenceError(
                            f"official history payload for {symbol} must be an object"
                        )
                    loaded.extend(
                        adapter.records_from_price_history_payload(
                            symbol,
                            venue,
                            payload,
                            available_time=anchor_date,
                            max_records=max(max_records, history_trading_days),
                            trace_id=trace_id,
                        )
                    )
                history_records = tuple(loaded)

            by_event_time: dict[str, SourceRecord] = {}
            for candidate in (*history_records, current):
                normalized = candidate.metadata.get("normalized_row")
                row = normalized if isinstance(normalized, Mapping) else candidate.metadata
                event_time = str(row.get("date") or row.get("event_time") or "").strip()
                close = row.get("close")
                if (
                    event_time
                    and isinstance(close, (int, float))
                    and not isinstance(close, bool)
                    and math.isfinite(float(close))
                    and float(close) > 0
                ):
                    by_event_time[event_time] = candidate
            selected_dates = sorted(by_event_time)[-per_symbol_depth:]
            if len(selected_dates) < min_closes_required:
                raise SourceEvidenceError(
                    "bounded official refresh did not resolve distinct finite close history for "
                    f"{symbol}: required={min_closes_required} "
                    f"resolved={len(selected_dates)}"
                )
            priority_history.extend(by_event_time[event_time] for event_time in selected_dates)

        priority_set = set(priority_symbols)
        non_priority = [
            record
            for record in records
            if str(record.metadata.get("symbol_canonical") or "").upper() not in priority_set
        ]
        records = [*priority_history, *non_priority]
    if dataset == "tw_price_daily" and len(records) > max_records:
        # Keep the old under-cap ordering. Under pressure, place the reserved
        # daily rows immediately after priority history, ahead of venue-ordered
        # filler. Reuse the records themselves so lineage stays unchanged.
        reserved_ids = {record.source_id for record in reserved_daily}
        priority_count = len(priority_history) if priority_symbols else 0
        records = [
            *records[:priority_count],
            *reserved_daily,
            *(record for record in records[priority_count:] if record.source_id not in reserved_ids),
        ]
    return tuple(records)


def _mops(adapter: MopsSourceIngestAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    client = TaiwanMarketClient()
    if request.get("route") not in (None, ""):
        route = _mops_route(_mapping(request.get("route")))
    else:
        route = client.mops_route(str(request.get("route_id") or "t05sr01_1"))
    if request.get("payload") not in (None, ""):
        payload = _mapping(request.get("payload"))
    else:
        payload = client.fetch_mops_route(route.route_id, params=_mapping(request.get("params")))
    return adapter.records_from_payload(route, payload, trace_id=trace_id)


def _tej_table(payload: Mapping[str, Any]) -> TejTableSpec:
    db_code = str(payload.get("db_code") or "")
    table_code = str(payload.get("table_code") or "")
    dataset_code = str(payload.get("dataset_code") or "")
    if dataset_code and (not db_code or not table_code) and "/" in dataset_code:
        db_code, table_code = dataset_code.split("/", 1)
    return TejTableSpec(
        db_code=db_code,
        table_code=table_code,
        title_zh=str(payload.get("title_zh") or table_code),
        group_name=str(payload.get("group_name") or "unknown"),
        source_category=str(payload.get("source_category") or "market"),
        data_range=payload.get("data_range"),
        description=payload.get("description"),
    )


def _tej(adapter: TejSourceIngestAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    table = _tej_table(_mapping(_require(request.get("table"), "table")))
    rows = _require(request.get("rows") or request.get("payload"), "rows")
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
        raise SourceEvidenceError("provider-owned adapter request.rows must be a list")
    return adapter.records_from_rows(table, rows, trace_id=trace_id)


def _sec_edgar(adapter: SecEdgarFilingAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    dataset = str(request.get("dataset") or "sec_filing_event")
    if dataset not in {"sec_filing_event", "sec_company_fact"}:
        raise SourceEvidenceError(f"unsupported SEC EDGAR dataset: {dataset}")
    payload = request.get("payload")
    if payload in (None, ""):
        requested_symbols = _string_list(request.get("symbols") or request.get("symbol"))
        requested_cik = str(request.get("cik") or "").strip()
        targets: list[tuple[str, str]] = []
        if requested_symbols:
            mapping = adapter.ticker_mapping_from_payload(adapter.fetch_company_tickers())
            for symbol in requested_symbols:
                symbol_value = str(symbol).strip().upper()
                mapped = mapping.get(symbol_value, {})
                cik = requested_cik or str(mapped.get("cik") or "").strip()
                if not cik:
                    raise SourceEvidenceError(f"SEC EDGAR could not resolve CIK for symbol={symbol_value or '<missing>'}")
                targets.append((symbol_value, cik))
        elif requested_cik:
            targets.append((str(request.get("symbol") or "").strip().upper(), requested_cik))
        else:
            mapping = adapter.ticker_mapping_from_payload(adapter.fetch_company_tickers())
            targets = [(symbol, str(mapping.get(symbol, {}).get("cik") or "").strip()) for symbol in ("AAPL", "MSFT")]
        records: list[SourceRecord] = []
        for symbol_value, cik in targets:
            if not cik:
                raise SourceEvidenceError(f"SEC EDGAR could not resolve CIK for symbol={symbol_value or '<missing>'}")
            payload = (
                adapter.fetch_companyfacts(cik)
                if dataset == "sec_company_fact"
                else adapter.fetch_submissions(cik)
            )
            records.extend(
                adapter.records_from_payload(
                    dataset,
                    payload,
                    symbol=symbol_value or None,
                    cik=cik,
                    trace_id=trace_id,
                )
            )
        return tuple(records)
    return adapter.records_from_payload(
        dataset,
        _mapping(_require(request.get("payload"), "payload")),
        symbol=request.get("symbol"),
        cik=request.get("cik"),
        trace_id=trace_id,
    )


def _fred(adapter: FredMacroSeriesAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    series_ids = _string_list(request.get("series_ids") or request.get("series_id"))
    if not series_ids:
        series_ids = [str(config.get("series_id")).upper() for config in adapter.starter_series]
    if len(series_ids) != 1 and (request.get("csv_text") not in (None, "") or request.get("payload") not in (None, "")):
        raise SourceEvidenceError("FRED fixture payload requests must target exactly one series_id")
    series_id = str(series_ids[0]).upper()
    if request.get("csv_text") not in (None, ""):
        return adapter.records_from_csv(series_id, str(request.get("csv_text")), trace_id=trace_id)
    if request.get("payload") not in (None, ""):
        return adapter.records_from_observations_payload(
            series_id,
            _mapping(_require(request.get("payload"), "payload")),
            source_url=request.get("source_url"),
            fetch_mode=str(request.get("fetch_mode") or "api_or_fixture"),
            trace_id=trace_id,
        )
    records: list[SourceRecord] = []
    for item in series_ids:
        payload = adapter.fetch_api_observations(str(item).upper())
        records.extend(
            adapter.records_from_observations_payload(
                str(item).upper(),
                payload,
                source_url=FRED_API_URL,
                fetch_mode="keyed_api",
                trace_id=trace_id,
            )
        )
    return tuple(records)


def _finra_short_sale(
    adapter: FinraShortSaleAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    text = request.get("text") or request.get("payload")
    trade_date = request.get("trade_date") or request.get("date") or request.get("run_date")
    if text in (None, ""):
        last_error: Exception | None = None
        for candidate_date in adapter.candidate_trade_dates(start_date=trade_date, count=int(request.get("lookback_days") or 5)):
            try:
                text = adapter.fetch_short_volume_text(candidate_date)
                return adapter.records_from_short_volume_text(
                    text,
                    trade_date=candidate_date,
                    source_url=adapter.short_volume_url(candidate_date),
                    trace_id=trace_id,
                )
            except Exception as exc:  # noqa: BLE001 - try previous FINRA business file.
                last_error = exc
        raise SourceEvidenceError(f"FINRA short-volume fetch failed for recent trade dates: {last_error}") from last_error
    return adapter.records_from_short_volume_text(
        str(_require(text, "text")),
        trade_date=trade_date,
        source_url=request.get("source_url"),
        trace_id=trace_id,
    )


def _stooq_daily(adapter: StooqDailyOhlcvAdapter, request: Mapping[str, Any], trace_id: str) -> tuple[SourceRecord, ...]:
    symbol = str(_require(request.get("symbol"), "symbol"))
    csv_text = request.get("csv_text") or request.get("payload")
    if csv_text in (None, ""):
        csv_text = adapter.fetch_daily_csv(
            symbol,
            start_date=request.get("start_date") or request.get("from_date"),
            end_date=request.get("end_date") or request.get("to_date"),
        )
    return adapter.records_from_csv(
        symbol,
        str(_require(csv_text, "csv_text")),
        source_url=request.get("source_url"),
        trace_id=trace_id,
    )


def _coingecko_coin_ids(request: Mapping[str, Any]) -> tuple[str, ...]:
    coin_id = str(request.get("coin_id") or request.get("id") or "").strip().lower()
    if coin_id:
        return (coin_id,)
    coin_ids = tuple(str(item).strip().lower() for item in _string_list(request.get("coin_ids")) if str(item).strip())
    if coin_ids:
        return tuple(dict.fromkeys(coin_ids))
    return _coin_ids_from_symbols(request.get("symbols") or request.get("symbol"))


def _coingecko_spot(
    adapter: CoinGeckoSpotMarketAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    coin_ids = _coingecko_coin_ids(request) or ("bitcoin",)
    dataset = str(request.get("dataset") or "crypto_spot_ohlc_and_price")
    vs_currency = str(request.get("vs_currency") or adapter.vs_currency)
    days = request.get("ohlc_days") or request.get("days") or adapter.ohlc_days
    records: list[SourceRecord] = []

    if dataset in {"crypto_spot_ohlc", "crypto_spot_ohlc_and_price"}:
        for coin_id in coin_ids:
            payload = request.get("ohlc_payload")
            if payload is None and dataset == "crypto_spot_ohlc":
                payload = request.get("payload")
            if payload is None:
                payload = adapter.fetch_ohlc(coin_id, vs_currency=vs_currency, days=days)
            records.extend(
                adapter.records_from_ohlc_payload(
                    coin_id,
                    payload,
                    vs_currency=vs_currency,
                    days=days,
                    source_url=request.get("ohlc_source_url") or request.get("source_url"),
                    trace_id=trace_id,
                )
            )

    if dataset in {"crypto_spot_price", "crypto_spot_ohlc_and_price"}:
        payload = request.get("price_payload")
        if payload is None and dataset == "crypto_spot_price":
            payload = request.get("payload")
        if payload is None:
            payload = adapter.fetch_simple_price(coin_ids, vs_currency=vs_currency)
        records.extend(
            adapter.records_from_simple_price_payload(
                payload,
                coin_ids=coin_ids,
                vs_currency=vs_currency,
                source_url=request.get("price_source_url") or request.get("source_url"),
                trace_id=trace_id,
            )
        )

    if not records:
        raise SourceEvidenceError(f"CoinGecko adapter produced no records for dataset={dataset}")
    return tuple(records)


def _polygon_daily(
    adapter: PolygonUsEquityDailyAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    symbol = str(_require(_single_symbol(request), "symbol"))
    adjusted = _bool(request.get("adjusted"), default=True)
    payload = _request_value(request, "payload", "aggs_payload")
    if payload is None:
        date = request.get("date") or request.get("run_date")
        payload = adapter.fetch_daily_aggs(
            symbol,
            start_date=str(_require(request.get("start_date") or date, "start_date")),
            end_date=str(_require(request.get("end_date") or date, "end_date")),
            adjusted=adjusted,
        )
    return adapter.records_from_aggs_payload(
        symbol,
        payload,
        source_url=request.get("source_url"),
        adjusted=adjusted,
        trace_id=trace_id,
    )


def _alpha_vantage_daily(
    adapter: AlphaVantageUsEquityDailyAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    symbol = str(_require(_single_symbol(request), "symbol"))
    payload = _request_value(request, "payload", "time_series_payload")
    if payload is None:
        payload = adapter.fetch_daily_time_series(
            symbol,
            outputsize=str(request.get("outputsize") or "compact"),
        )
    return adapter.records_from_time_series_payload(
        symbol,
        payload,
        source_url=request.get("source_url"),
        trace_id=trace_id,
    )


def _readback_file_path(
    adapter: IbkrBrokerReadbackAdapter | ShioajiBrokerReadbackAdapter,
    request: Mapping[str, Any],
) -> str:
    return str(
        request.get("file_path")
        or request.get("readback_file_path")
        or adapter.resolve_readback_path()
        or ""
    ).strip()


def _ibkr_readback(
    adapter: IbkrBrokerReadbackAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    file_path = _readback_file_path(adapter, request)
    if not file_path:
        raise SourceEvidenceError(
            "IBKR readback requires file_path, readback_file_path, or IBKR_READBACK_FILE_PATH"
        )
    payload = _request_value(request, "payload", "rows", "readback")
    if payload is None:
        payload = _read_json_payload_file(file_path, field_name="IBKR readback")
    return adapter.records_from_readback_file(file_path, payload, trace_id=trace_id)


def _shioaji_readback(
    adapter: ShioajiBrokerReadbackAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    file_path = _readback_file_path(adapter, request)
    if not file_path:
        raise SourceEvidenceError(
            "Shioaji readback requires file_path, readback_file_path, or SHIOAJI_READBACK_FILE_PATH"
        )
    payload = _request_value(request, "payload", "rows", "readback")
    if payload is None:
        payload = _read_json_payload_file(file_path, field_name="Shioaji readback")
    return adapter.records_from_readback_file(file_path, payload, trace_id=trace_id)


def _tdcc(
    adapter: TdccShareholdingDistributionAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    payload = request.get("payload") or request.get("rows") or request.get("data")
    symbols = request.get("symbols") or ([request.get("symbol")] if request.get("symbol") else None) or getattr(adapter, "symbols", None)
    if isinstance(symbols, str):
        symbols = [s.strip() for s in symbols.split(",") if s.strip()]
    source_dataset = str(request.get("source_dataset") or getattr(adapter, "source_dataset", "TDCC_OD_1-5"))
    max_records = request.get("max_records") or getattr(adapter, "max_records", 100)
    timeout_seconds = float(request.get("timeout_seconds") or 45.0)
    if payload in (None, ""):
        payload = adapter.fetch_payload(
            source_dataset=source_dataset,
            symbols=symbols,
            max_records=max_records,
            timeout_seconds=timeout_seconds,
        )
    return adapter.records_from_payload(
        payload,
        source_dataset=source_dataset,
        api_endpoint=request.get("api_endpoint"),
        trade_date=_chip_payload_date(payload),
        available_time=request.get("available_time"),
        universe_tier=str(request.get("universe_tier") or "core_universe"),
        symbols=symbols,
        max_records=max_records,
        trace_id=trace_id,
    )


def _taifex(
    adapter: TaifexDerivativesChipAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    dataset = str(request.get("dataset") or getattr(adapter, "dataset", "taifex_futures_chip"))
    contracts = request.get("contracts") or ([request.get("contract")] if request.get("contract") else None) or getattr(adapter, "contracts", None)
    if isinstance(contracts, str):
        contracts = [c.strip() for c in contracts.split(",") if c.strip()]
    source_dataset = str(request.get("source_dataset") or dataset)
    payload = _request_value(request, "payload", "rows", "data")
    max_records = request.get(EFFECTIVE_MAX_RECORDS_KEY)
    if type(max_records) is not int or max_records < 1:
        raise SourceEvidenceError("TAIFEX requires a positive effective max_records")
    # Futures/options fetch slices before the contract filter. SSF joins
    # locally and older normalizers stop as soon as the limit is reached.
    sliced_fetch = dataset in {"taifex_futures_chip", "taifex_options_chip"}
    timeout_seconds = float(request.get("timeout_seconds") or 20.0)
    if payload in (None, ""):
        payload = adapter.fetch_payload(
            dataset=dataset,
            max_records=max_records + 1 if sliced_fetch else max_records,
            timeout_seconds=timeout_seconds,
        )
        if sliced_fetch and len(payload) > max_records:
            raise SourceEvidenceError(f"{dataset} response exceeds max_records {max_records}; refusing to truncate")
    if dataset == TAIFEX_SSF_DATASET and isinstance(payload, Mapping):
        # A bad date would otherwise drop a contract before the join and
        # could turn a partial snapshot into a tombstone.
        for raw in _taifex_text_rows(payload.get("DailyMarketReportFut")):
            if not _provider_date(raw):
                raise SourceEvidenceError("missing TAIFEX market date")
    trade_date = _chip_payload_date(payload) if sliced_fetch else None
    records = adapter.records_from_payload(
        payload,
        dataset=dataset,
        source_dataset=source_dataset,
        api_endpoint=request.get("api_endpoint"),
        trade_date=trade_date,
        available_time=request.get("available_time"),
        universe_tier=str(request.get("universe_tier") or "core_universe"),
        contracts=contracts,
        max_records=max_records if dataset == TAIFEX_TX_DAILY_DATASET else max_records + 1,
        trace_id=trace_id,
    )
    if dataset == TAIFEX_SSF_DATASET and len({r.metadata.get("date") for r in records}) != 1:
        raise SourceEvidenceError("missing or mixed TAIFEX SSF snapshot dates")
    return records


def _social(
    adapter: AdmittedSocialMediaAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    payload = request.get("payload") or request.get("items") or request.get("posts") or request.get("messages")
    platform = str(request.get("platform") or getattr(adapter, "platform", "stocktwits"))
    symbols = request.get("symbols") or ([request.get("symbol")] if request.get("symbol") else None) or getattr(adapter, "symbols", None)
    if isinstance(symbols, str):
        symbols = [s.strip() for s in symbols.split(",") if s.strip()]
    max_records = request.get("max_records") or getattr(adapter, "max_records", 100)
    timeout_seconds = float(request.get("timeout_seconds") or 15.0)
    if payload in (None, ""):
        symbol = _single_symbol(request) or (symbols[0] if symbols else "AAPL")
        payload = adapter.fetch_payload(
            symbol=symbol,
            timeout_seconds=timeout_seconds,
        )
    return adapter.records_from_payload(
        payload,
        platform=platform,
        symbols=symbols,
        max_records=max_records,
        trace_id=trace_id,
    )


def _alpha_db(
    adapter: ExternalAlphaDbAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> tuple[SourceRecord, ...]:
    payload = request.get("payload") or request.get("signals") or request.get("factors") or request.get("records")
    signal_id = str(request.get("signal_id") or getattr(adapter, "signal_id", "technical_rsi_14d"))
    alpha_vendor_id = str(request.get("alpha_vendor_id") or getattr(adapter, "alpha_vendor_id", "fmp-alpha-factors"))
    signal_version = str(request.get("signal_version") or getattr(adapter, "signal_version", "v1"))
    field_schema_version = str(request.get("field_schema_version") or getattr(adapter, "field_schema_version", "v1"))
    universe = request.get("universe") or getattr(adapter, "universe", None) or ["US_EQUITY"]
    if isinstance(universe, str):
        universe = [u.strip() for u in universe.split(",") if u.strip()]
    max_records = request.get("max_records") or getattr(adapter, "max_records", 100)
    timeout_seconds = float(request.get("timeout_seconds") or 15.0)
    if payload in (None, ""):
        entity_id = _single_symbol(request) or str(request.get("entity_id") or (universe[0] if universe and universe[0] not in ("US_EQUITY", "TW_EQUITY") else "AAPL"))
        payload = adapter.fetch_payload(
            entity_id=entity_id,
            signal_id=signal_id,
            timeout_seconds=timeout_seconds,
        )
    return adapter.records_from_payload(
        payload,
        alpha_vendor_id=alpha_vendor_id,
        signal_id=signal_id,
        signal_version=signal_version,
        field_schema_version=field_schema_version,
        universe=universe,
        max_records=max_records,
        trace_id=trace_id,
    )


_HELD_BINDING_STORE_DEFAULT = "/data/runtime/runtime_bindings.json"
_HELD_MARKET_INPUT_PAUSE_PREFIX = "market_input_"


def _live_paper_held_symbols(request: Mapping[str, Any]) -> tuple[tuple[str, ...], str | None]:
    """Active paper binding symbols for this tenant, read on every pull (no cache).

    Returns ``(symbols, typed_reason)``; a failed read yields no symbols and a reason so the
    pull keeps its existing order. A binding that names another tenant never contributes.
    """
    tenant = str(
        request.get("tenant_id")
        or os.getenv("PANTHEON_TENANT_ID")
        or os.getenv("PANTHEON_BFF_TENANT_ID")
        or "default"
    ).strip()
    path = Path(os.getenv("PANTHEON_RUNTIME_BINDING_STORE_PATH") or _HELD_BINDING_STORE_DEFAULT)
    try:
        if not path.exists():
            return (), "binding_store_missing"
        bindings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return (), "binding_store_unreadable"
    if not isinstance(bindings, list):
        return (), "binding_store_malformed"
    symbols: list[str] = []
    for binding in bindings:
        if not isinstance(binding, Mapping):
            continue
        metadata = binding.get("metadata") if isinstance(binding.get("metadata"), Mapping) else {}
        mode = str(binding.get("deployment_mode") or binding.get("execution_mode") or "").strip().lower()
        status = str(binding.get("status") or "").strip().lower()
        if mode != "paper":
            continue
        if status == "paused":
            session = metadata.get("session_admission")
            reason = str(session.get("reason_code") or "") if isinstance(session, Mapping) else ""
            if not reason.startswith(_HELD_MARKET_INPUT_PAUSE_PREFIX):
                continue
        elif status != "active":
            continue
        binding_tenant = str(binding.get("tenant_id") or metadata.get("tenant_id") or "default").strip()
        if binding_tenant != tenant:
            continue
        symbol = str(binding.get("symbol") or metadata.get("symbol") or "").strip().upper()
        if symbol and symbol.rsplit(".", 1)[-1] in {"TW", "TWSE", "TWO", "TPEX"} and symbol not in symbols:
            symbols.append(symbol)
    return tuple(symbols), None


def _collector_bundle(
    adapter: CollectorBundleAdapter,
    request: Mapping[str, Any],
    trace_id: str,
) -> CollectorPullResult:
    """Pull verified bundles newer than the cursor; any mismatch raises with no write."""

    explicit = request.get("cursor") or request.get("watermark") or None
    # Tuple consumers still rely on adapter-owned partial resume. Configured scheduling
    # also retains the typed outcome and acknowledges its cursor through IngestBatch.
    cursor = explicit or adapter.load_resume_cursor()
    # Held identities: live paper bindings read at pull time, plus the env list and the request.
    live_held, held_read_reason = _live_paper_held_symbols(request)
    held_symbols = tuple(dict.fromkeys((
        *live_held,
        *_string_list(os.getenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "").split(",")),
        *_string_list(request.get("priority_symbols")),
    )))
    result = adapter.pull(
        cursor=str(cursor) if cursor else None,
        trace_id=trace_id,
        max_records=request[EFFECTIVE_MAX_RECORDS_KEY],
        priority_symbols=held_symbols,
    )
    if held_read_reason:
        result = replace(result, observed={**dict(result.observed), "held_symbols_unavailable": held_read_reason})
    if not explicit:
        adapter.save_resume_cursor(result)
    return result


PROVIDER_ADAPTER_ALIASES: dict[str, str] = {
    "TaiwanOfficialMarketDatasetAdapter": "TaiwanOfficialMarketDatasetAdapter.records_from_payload",
    "MopsSourceIngestAdapter": "MopsSourceIngestAdapter.records_from_payload",
    "TejSourceIngestAdapter": "TejSourceIngestAdapter.records_from_rows",
    "TdccShareholdingDistributionAdapter": "TdccShareholdingDistributionAdapter.records_from_payload",
    "TaifexDerivativesChipAdapter": "TaifexDerivativesChipAdapter.records_from_payload",
    "AdmittedSocialMediaAdapter": "AdmittedSocialMediaAdapter.records_from_payload",
    "ExternalAlphaDbAdapter": "ExternalAlphaDbAdapter.records_from_payload",
    "FinMindTaiwanDatasetAdapter": "FinMindTaiwanDatasetAdapter.records_from_data_payload",
    "FinMindTaiwanBrokerDailyReportAdapter": "FinMindTaiwanBrokerDailyReportAdapter.records_from_daily_report_payload",
    "FinMindTaiwanBrokerBulkBackfillAdapter": "FinMindTaiwanBrokerBulkBackfillAdapter.records_from_storage_objects_payload",
    "FinMindTaiwanKBarAdapter": "FinMindTaiwanKBarAdapter.records_from_kbar_payload",
    "FinMindTaiwanFundamentalsAdapter": "FinMindTaiwanFundamentalsAdapter.records_from_rows",
    "YahooTaiwanBrokerTopAdapter": "YahooTaiwanBrokerTopAdapter.records_from_html",
    "YahooTaiwanRssAdapter": "YahooTaiwanRssAdapter.records_from_rss",
    "AnueTaiwanRssAdapter": "AnueTaiwanRssAdapter.records_from_rss",
    "SecEdgarFilingAdapter": "SecEdgarFilingAdapter.records_from_payload",
    "FredMacroSeriesAdapter": "FredMacroSeriesAdapter.records_from_observations_payload",
    "FinraShortSaleAdapter": "FinraShortSaleAdapter.records_from_short_volume_text",
    "StooqDailyOhlcvAdapter": "StooqDailyOhlcvAdapter.records_from_csv",
    "CoinGeckoSpotMarketAdapter": "CoinGeckoSpotMarketAdapter.records_from_payload",
    "PolygonUsEquityDailyAdapter": "PolygonUsEquityDailyAdapter.records_from_aggs_payload",
    "AlphaVantageUsEquityDailyAdapter": "AlphaVantageUsEquityDailyAdapter.records_from_time_series_payload",
    "IbkrBrokerReadbackAdapter": "IbkrBrokerReadbackAdapter.records_from_readback_file",
    "ShioajiBrokerReadbackAdapter": "ShioajiBrokerReadbackAdapter.records_from_readback_file",
    "CollectorBundleAdapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
}


ALLOWED_PROVIDER_ADAPTERS: dict[str, ProviderAdapterSpec] = {
    "TaiwanOfficialMarketDatasetAdapter.records_from_payload": ProviderAdapterSpec(
        token="TaiwanOfficialMarketDatasetAdapter.records_from_payload",
        adapter_cls=TaiwanOfficialMarketDatasetAdapter,
        handler=_taiwan_official,
        config_keys=("max_records", "bundle_root", "bundle_transport"),
    ),
    "TdccShareholdingDistributionAdapter.records_from_payload": ProviderAdapterSpec(
        token="TdccShareholdingDistributionAdapter.records_from_payload",
        adapter_cls=TdccShareholdingDistributionAdapter,
        handler=_tdcc,
        config_keys=("max_records", "symbols", "source_dataset"),
    ),
    "TaifexDerivativesChipAdapter.records_from_payload": ProviderAdapterSpec(
        token="TaifexDerivativesChipAdapter.records_from_payload",
        adapter_cls=TaifexDerivativesChipAdapter,
        handler=_taifex,
        config_keys=("max_records", "dataset", "contracts"),
    ),
    "FinMindTaiwanDatasetAdapter.records_from_data_payload": ProviderAdapterSpec(
        token="FinMindTaiwanDatasetAdapter.records_from_data_payload",
        adapter_cls=FinMindTaiwanDatasetAdapter,
        handler=_finmind_dataset,
        config_keys=("secret_ref_id", "max_records", "entitlement_tier"),
    ),
    "FinMindTaiwanFundamentalsAdapter.records_from_rows": ProviderAdapterSpec(
        token="FinMindTaiwanFundamentalsAdapter.records_from_rows",
        adapter_cls=FinMindTaiwanFundamentalsAdapter,
        handler=_finmind_fundamentals,
        config_keys=("secret_ref_id", "max_records", "entitlement_tier"),
    ),
    "FinMindTaiwanBrokerDailyReportAdapter.records_from_daily_report_payload": ProviderAdapterSpec(
        token="FinMindTaiwanBrokerDailyReportAdapter.records_from_daily_report_payload",
        adapter_cls=FinMindTaiwanBrokerDailyReportAdapter,
        handler=_finmind_broker,
        config_keys=("secret_ref_id", "max_rank", "entitlement_tier"),
    ),
    "FinMindTaiwanBrokerBulkBackfillAdapter.records_from_storage_objects_payload": ProviderAdapterSpec(
        token="FinMindTaiwanBrokerBulkBackfillAdapter.records_from_storage_objects_payload",
        adapter_cls=FinMindTaiwanBrokerBulkBackfillAdapter,
        handler=_finmind_storage,
        config_keys=("secret_ref_id",),
    ),
    "FinMindTaiwanKBarAdapter.records_from_kbar_payload": ProviderAdapterSpec(
        token="FinMindTaiwanKBarAdapter.records_from_kbar_payload",
        adapter_cls=FinMindTaiwanKBarAdapter,
        handler=_finmind_kbar,
        config_keys=("secret_ref_id",),
    ),
    "YahooTaiwanBrokerTopAdapter.records_from_html": ProviderAdapterSpec(
        token="YahooTaiwanBrokerTopAdapter.records_from_html",
        adapter_cls=YahooTaiwanBrokerTopAdapter,
        handler=_yahoo_broker,
        config_keys=("max_rank",),
    ),
    "YahooTaiwanRssAdapter.records_from_rss": ProviderAdapterSpec(
        token="YahooTaiwanRssAdapter.records_from_rss",
        adapter_cls=YahooTaiwanRssAdapter,
        handler=_yahoo_rss,
        config_keys=("feed_url", "max_records"),
    ),
    "AnueTaiwanRssAdapter.records_from_rss": ProviderAdapterSpec(
        token="AnueTaiwanRssAdapter.records_from_rss",
        adapter_cls=AnueTaiwanRssAdapter,
        handler=_anue_rss,
        config_keys=("feed_url", "max_records"),
    ),
    "MopsSourceIngestAdapter.records_from_payload": ProviderAdapterSpec(
        token="MopsSourceIngestAdapter.records_from_payload",
        adapter_cls=MopsSourceIngestAdapter,
        handler=_mops,
        config_keys=("max_records",),
    ),
    "TejSourceIngestAdapter.records_from_rows": ProviderAdapterSpec(
        token="TejSourceIngestAdapter.records_from_rows",
        adapter_cls=TejSourceIngestAdapter,
        handler=_tej,
        config_keys=("secret_ref_id", "max_records"),
    ),
    "SecEdgarFilingAdapter.records_from_payload": ProviderAdapterSpec(
        token="SecEdgarFilingAdapter.records_from_payload",
        adapter_cls=SecEdgarFilingAdapter,
        handler=_sec_edgar,
        config_keys=("user_agent", "user_agent_env", "max_records"),
    ),
    "FredMacroSeriesAdapter.records_from_observations_payload": ProviderAdapterSpec(
        token="FredMacroSeriesAdapter.records_from_observations_payload",
        adapter_cls=FredMacroSeriesAdapter,
        handler=_fred,
        config_keys=("secret_ref_id", "max_records"),
    ),
    "FinraShortSaleAdapter.records_from_short_volume_text": ProviderAdapterSpec(
        token="FinraShortSaleAdapter.records_from_short_volume_text",
        adapter_cls=FinraShortSaleAdapter,
        handler=_finra_short_sale,
        config_keys=("max_records", "expected_publication_delay_hours"),
    ),
    "StooqDailyOhlcvAdapter.records_from_csv": ProviderAdapterSpec(
        token="StooqDailyOhlcvAdapter.records_from_csv",
        adapter_cls=StooqDailyOhlcvAdapter,
        handler=_stooq_daily,
        config_keys=("max_records", "connector_status", "disabled_reason"),
    ),
    "CoinGeckoSpotMarketAdapter.records_from_payload": ProviderAdapterSpec(
        token="CoinGeckoSpotMarketAdapter.records_from_payload",
        adapter_cls=CoinGeckoSpotMarketAdapter,
        handler=_coingecko_spot,
        config_keys=("api_base_url", "vs_currency", "ohlc_days", "max_records", "timeout_seconds", "user_agent"),
    ),
    "PolygonUsEquityDailyAdapter.records_from_aggs_payload": ProviderAdapterSpec(
        token="PolygonUsEquityDailyAdapter.records_from_aggs_payload",
        adapter_cls=PolygonUsEquityDailyAdapter,
        handler=_polygon_daily,
        config_keys=("secret_ref_id", "max_records"),
    ),
    "AlphaVantageUsEquityDailyAdapter.records_from_time_series_payload": ProviderAdapterSpec(
        token="AlphaVantageUsEquityDailyAdapter.records_from_time_series_payload",
        adapter_cls=AlphaVantageUsEquityDailyAdapter,
        handler=_alpha_vantage_daily,
        config_keys=("secret_ref_id", "max_records", "connector_status", "disabled_reason"),
    ),
    "IbkrBrokerReadbackAdapter.records_from_readback_file": ProviderAdapterSpec(
        token="IbkrBrokerReadbackAdapter.records_from_readback_file",
        adapter_cls=IbkrBrokerReadbackAdapter,
        handler=_ibkr_readback,
        config_keys=("readback_file_env",),
    ),
    "ShioajiBrokerReadbackAdapter.records_from_readback_file": ProviderAdapterSpec(
        token="ShioajiBrokerReadbackAdapter.records_from_readback_file",
        adapter_cls=ShioajiBrokerReadbackAdapter,
        handler=_shioaji_readback,
        config_keys=("readback_file_env",),
    ),
    "AdmittedSocialMediaAdapter.records_from_payload": ProviderAdapterSpec(
        token="AdmittedSocialMediaAdapter.records_from_payload",
        adapter_cls=AdmittedSocialMediaAdapter,
        handler=_social,
        config_keys=("max_records", "platform", "symbols", "secret_ref_id"),
    ),
    COLLECTOR_BUNDLE_ADAPTER_TOKEN: ProviderAdapterSpec(
        token=COLLECTOR_BUNDLE_ADAPTER_TOKEN,
        adapter_cls=CollectorBundleAdapter,
        handler=_collector_bundle,
        config_keys=(
            "source_id", "source_type", "platform", "publisher", "trust_score", "attribution_required",
            "license_scope", "cadence_seconds", "dataset", "host", "max_records",
        ),
    ),
    "ExternalAlphaDbAdapter.records_from_payload": ProviderAdapterSpec(
        token="ExternalAlphaDbAdapter.records_from_payload",
        adapter_cls=ExternalAlphaDbAdapter,
        handler=_alpha_db,
        config_keys=("secret_ref_id", "max_records", "alpha_vendor_id", "signal_id", "signal_version", "field_schema_version", "universe"),
    ),
}
