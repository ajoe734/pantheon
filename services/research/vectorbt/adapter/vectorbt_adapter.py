"""Governed vectorbt backtesting adapter for Pantheon Research Plane.

Governance boundary:
- Input: Pantheon-governed OHLCV dataset with lineage refs
- Output: registry-ready backtest_result artifact (artifact_state=draft) + registry_entry
- vectorbt never writes directly to registry, runtime, or LEAN.
- Real backend is gated behind PANTHEON_VECTORBT_BACKEND=real environment flag.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, Sequence

from services.execution.lean_runtime.member_virtual_book import (
    FILL_CONVENTION,
    LEGACY_FILL_CONVENTION,
    NO_OPEN_PRICE,
    usable_open,
)

VECTORBT_VERSION_PIN = "1.1.1"
PRIMARY_BACKEND = "vectorbt_portfolio"
STUB_BACKEND = "stub_backtest"
REQUIRED_OHLCV_FIELDS = ("open", "high", "low", "close", "volume")
MIN_INSTRUMENTS = 2
MIN_BARS = 30
ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# --- Intraday (SD_INTRADAY_MINUTE_BARS §6-§7 / K5) -----------------------------------
TAIPEI_TZ = timezone(timedelta(hours=8))
INTRADAY_FREQUENCY_MINUTES: dict[str, int] = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}
INTRADAY_DATASETS: dict[str, str] = {f: f"tw_price_{f}" for f in INTRADAY_FREQUENCY_MINUTES}
SESSION_OPEN_MINUTE = 9 * 60
SESSION_REGULAR_MINUTES = 270  # 09:00..13:30
TRADING_SESSIONS_PER_YEAR = 252
DEFAULT_FLAT_BY_MINUTE = 13 * 60 + 25  # positions flat by 13:25 unless holding = overnight
REPLAY_LABEL = "replay"
HOLDING_MODES = ("intraday", "overnight")
_MINUTE_FREQ_PATTERN = re.compile(r"^\d+[mM]$")

# Taiwan statutory transaction cost schedule (cited in task evidence.json):
# - Broker commission ceiling: 0.1425% (14.25 bps) per fill on both buy and sell
#   (TWSE Operating Rules Art. 85 / TPEx Brokerage Fee Schedule ceiling).
# - Securities transaction tax: 0.3% (30 bps = 3‰) on ordinary equity sell fills
#   (Taiwan Securities Transaction Tax Act Art. 2 / 證券交易稅條例第2條), and
#   0.1% (10 bps = 1‰) on ETF sell fills such as 0050 (Art. 2-2).
TAIWAN_BROKER_COMMISSION_RATE = 0.001425
TAIWAN_EQUITY_TRANSACTION_TAX_RATE = 0.003
TAIWAN_ETF_TRANSACTION_TAX_RATE = 0.001
MIN_PIT_HISTORY_CALENDAR_DAYS = 730
MIN_PIT_HISTORY_TRADING_DAYS = 480
INSUFFICIENT_HISTORY_STATUS = "insufficient_history"

TAIWAN_COST_RATE_CITATIONS: dict[str, str] = {
    "broker_commission": (
        "TWSE Operating Rules Art. 85 / TPEx Brokerage Fee Schedule statutory ceiling: "
        "0.1425% (0.001425) per fill on buy and sell orders."
    ),
    "securities_transaction_tax_equity": (
        "Taiwan Securities Transaction Tax Act Art. 2 (證券交易稅條例第2條): "
        "0.3% (0.003) on corporate stock sell fills."
    ),
    "securities_transaction_tax_etf": (
        "Taiwan Securities Transaction Tax Act Art. 2-2: "
        "0.1% (0.001) on beneficiary certificate / ETF (e.g. 0050) sell fills."
    ),
}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_stable_json(value).encode("utf-8")).hexdigest()


class VectorbtWorkflowError(ValueError):
    """Raised when a governed vectorbt workflow cannot be built safely."""


class IntradayExecutionError(VectorbtWorkflowError):
    """A mandatory flatten failed; retain the real account state for diagnosis."""

    def __init__(self, *, instrument: str, bar_start: str, cash: float, position: float) -> None:
        self.reason = "mandatory_flatten_unfilled"
        self.instrument, self.bar_start = instrument, bar_start
        self.cash, self.position = cash, position
        super().__init__(
            f"intraday_execution_failed:{self.reason}: {instrument} {bar_start} "
            f"cash={cash!r} position={position!r} target=0"
        )


class IntradayDataUnavailable(VectorbtWorkflowError):
    """Governed minute data is missing/quarantined/unavailable: reported, never substituted."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"intraday_data_unavailable:{reason}" + (f": {detail}" if detail else ""))


def normalize_data_frequency(value: str) -> str:
    """``daily``/``1d`` keep the legacy path; the §6.1 minute table is intraday; other minute codes fail."""
    if value in INTRADAY_FREQUENCY_MINUTES:
        return value
    if _MINUTE_FREQ_PATTERN.fullmatch(value or ""):
        raise VectorbtWorkflowError(f"data_frequency {value!r} is not an allowed intraday bar frequency")
    return value


def is_intraday_frequency(value: str) -> bool:
    return value in INTRADAY_FREQUENCY_MINUTES


def _is_intraday(dataset: Any) -> bool:
    return is_intraday_frequency(getattr(dataset, "data_frequency", None) or "")


def bars_per_session(frequency: str) -> int:
    """Bars in a regular 09:00-13:30 session (the last bucket may be a half bucket)."""
    if is_intraday_frequency(frequency):
        return -(-SESSION_REGULAR_MINUTES // INTRADAY_FREQUENCY_MINUTES[frequency])
    return 1


def bars_per_year(frequency: str) -> int:
    """Annualisation factor: 252 sessions x bars per session (daily stays 252)."""
    return TRADING_SESSIONS_PER_YEAR * bars_per_session(frequency)


SHARPE_STD_EPSILON = 1e-12


def _return_std(returns: Sequence[float], *, ddof: int = 1) -> float:
    n = len(returns)
    denom = n - ddof
    if n == 0 or denom <= 0:
        return 0.0
    if not all(math.isfinite(r) for r in returns):
        return float("nan")
    mean = sum(returns) / n
    return (sum((r - mean) ** 2 for r in returns) / denom) ** 0.5


def _annualized_sharpe(returns: Sequence[float], periods_per_year: int, *, ddof: int = 0) -> float:
    n = len(returns)
    if n == 0:
        return 0.0
    mean = sum(returns) / n
    denom = n - ddof
    if denom <= 0:
        return 0.0
    std = (sum((r - mean) ** 2 for r in returns) / denom) ** 0.5
    return (mean / std) * (periods_per_year ** 0.5) if std > SHARPE_STD_EPSILON else 0.0


def _parse_aware(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise VectorbtWorkflowError(f"{label} must be a tz-aware ISO timestamp")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise VectorbtWorkflowError(f"{label} is not an ISO timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        raise VectorbtWorkflowError(f"{label} must be timezone-aware: {value!r}")
    return dt


def _session_of(bar_start: str) -> str:
    return datetime.fromisoformat(bar_start).astimezone(TAIPEI_TZ).date().isoformat()


def _start_minute_of_day(bar_start: str) -> int:
    local = datetime.fromisoformat(bar_start).astimezone(TAIPEI_TZ)
    return local.hour * 60 + local.minute


def _session_start_indexes(bar_starts: Sequence[str]) -> list[int]:
    """Index of the first bar of each bar's session."""
    out: list[int] = []
    prev_session: str | None = None
    start = 0
    for i, st in enumerate(bar_starts):
        sess = _session_of(st)
        if sess != prev_session:
            start, prev_session = i, sess
        out.append(start)
    return out


def _flatten_indexes(bar_starts: Sequence[str], flat_minute: int = DEFAULT_FLAT_BY_MINUTE) -> dict[str, int]:
    """Per session, the last bar that opens at or before 13:25 (forced-exit fill bar)."""
    out: dict[str, int] = {}
    for i, st in enumerate(bar_starts):
        if _start_minute_of_day(st) <= flat_minute:
            out[_session_of(st)] = i
    return out


def plan_intraday_orders(
    bar_starts: Sequence[str],
    actions: Sequence[str | None],
    quantity: float,
    *,
    holding: str = "intraday",
    flat_minute: int = DEFAULT_FLAT_BY_MINUTE,
) -> list[float]:
    """Signed per-bar order sizes filled at each bar's OPEN from the PREVIOUS bar's action.

    A signal decided on bar ``i`` (using bar ``i`` data) executes at the open of bar ``i+1``
    (never the signal bar's own close).  Unless ``holding == "overnight"`` the next bar must
    be in the same session, entries stop at the flatten bar and any open position is closed
    at that bar's open (the last bar opening at or before 13:25).  A session with no such
    bar trades nothing (fail closed).
    """
    if holding not in HOLDING_MODES:
        raise VectorbtWorkflowError(f"holding must be one of {HOLDING_MODES}, got {holding!r}")
    n = len(bar_starts)
    sizes = [float("nan")] * n
    sessions = [_session_of(s) for s in bar_starts]
    overnight = holding == "overnight"
    flatten = {} if overnight else _flatten_indexes(bar_starts, flat_minute)
    position = 0.0
    for j in range(n):
        if not overnight:
            fi = flatten.get(sessions[j])
            if fi is None or j > fi:
                continue
            if j == fi:
                if position != 0.0:
                    sizes[j] = -position
                    position = 0.0
                continue
        if j == 0 or (not overnight and sessions[j - 1] != sessions[j]):
            continue
        act = actions[j - 1]
        if act == "BUY":
            sizes[j] = quantity
            position += quantity
        elif act == "SELL":
            sizes[j] = -quantity
            position -= quantity
    return sizes


@dataclass(frozen=True)
class PreparedVectorbtDataset:
    dataset_id: str
    strategy_id: str
    source_dataset_refs: tuple[str, ...]
    source_strategy_spec_id: str | None
    instruments: tuple[str, ...]
    bars_per_instrument: dict[str, int]
    ohlcv_by_instrument: dict[str, tuple[tuple[float, float, float, float, float], ...]]
    data_frequency: str
    num_instruments: int
    total_bars: int
    dates_by_instrument: dict[str, tuple[str, ...]] = field(default_factory=dict)
    features_by_instrument: dict[str, dict[str, Any]] = field(default_factory=dict)
    candidate_pool_market: dict[str, Any] | None = None
    # Intraday only: simulated decision clock (= bar_end) per bar and the replay declaration.
    decision_clock_by_instrument: dict[str, tuple[str, ...]] = field(default_factory=dict)
    replay: dict[str, Any] | None = None
    # Intraday only: REAL bar_availability_ts per bar (provenance; never used as the simulated clock).
    real_availability_by_instrument: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def is_intraday(self) -> bool:
        return is_intraday_frequency(self.data_frequency)

    def dataset_summary(self) -> dict[str, Any]:
        summary = self._base_summary()
        if self.is_intraday:
            summary["evidence_mode"] = REPLAY_LABEL
            summary["bars_per_year"] = bars_per_year(self.data_frequency)
            summary["replay"] = copy.deepcopy(self.replay)
        return summary

    def _base_summary(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "strategy_id": self.strategy_id,
            "source_dataset_refs": list(self.source_dataset_refs),
            "source_strategy_spec_id": self.source_strategy_spec_id,
            "num_instruments": self.num_instruments,
            "total_bars": self.total_bars,
            "bars_per_instrument": dict(self.bars_per_instrument),
            "data_frequency": self.data_frequency,
            "instruments": list(self.instruments),
        }


@dataclass(frozen=True)
class BacktestConfig:
    version: str = "1.0.0"
    requested_by: str = "Claude"
    strategy_params: dict[str, Any] = field(default_factory=dict)
    # Canonical (frozen) StrategyArtifact to evaluate through the Registry
    # interpreter.  When unset the legacy unbound MA-crossover path runs.
    strategy_artifact: dict[str, Any] | None = None
    init_cash: float = 100_000.0
    fees: float = 0.001
    commission_rate: float = TAIWAN_BROKER_COMMISSION_RATE
    transaction_tax_rate: float = TAIWAN_EQUITY_TRANSACTION_TAX_RATE
    etf_transaction_tax_rate: float = TAIWAN_ETF_TRANSACTION_TAX_RATE
    apply_taiwan_fill_costs: bool = True
    # Daily decisions fill at the next session's open (shared convention).  The legacy same-bar
    # close fill exists only so the re-baseline run can record old metrics beside the new ones.
    fill_convention: str = FILL_CONVENTION
    storage_backend: str = "object_store"
    storage_path_template: str = "research/vectorbt/{strategy_id}/{version}/artifact.json"


@dataclass(frozen=True)
class BacktestRunResult:
    backend: str
    run_id: str
    per_instrument_metrics: dict[str, dict[str, Any]]
    aggregate_metrics: dict[str, Any]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class VectorbtRunResult:
    prepared_dataset: PreparedVectorbtDataset
    backtest_result: BacktestRunResult
    artifact_bundle: dict[str, Any]
    registry_entry: dict[str, Any]


class VectorbtBackendProtocol(Protocol):
    def run(
        self, dataset: PreparedVectorbtDataset, config: BacktestConfig
    ) -> BacktestRunResult: ...


class GovernedVectorbtInputAdapter:
    """Validates and normalizes OHLCV input before it reaches vectorbt.

    Governance rules:
    - All input must carry governed source_dataset_refs (no ad-hoc files).
    - Missing OHLCV fields are rejected.
    - Each instrument must have at least MIN_BARS bars.
    - At least MIN_INSTRUMENTS instruments are required.
    """

    def prepare(self, dataset: Mapping[str, Any]) -> PreparedVectorbtDataset:
        dataset_id = self._req_str(dataset, "dataset_id")
        strategy_id = self._req_str(dataset, "strategy_id")
        source_dataset_refs = self._normalize_refs(dataset)
        source_strategy_spec_id = self._opt_str(dataset.get("source_strategy_spec_id"))
        data_frequency = normalize_data_frequency(self._opt_str(dataset.get("data_frequency")) or "daily")
        intraday = is_intraday_frequency(data_frequency)
        replay = self._require_replay(dataset, data_frequency) if intraday else None

        records = dataset.get("records")
        if not isinstance(records, Sequence) or not records:
            if intraday:
                raise IntradayDataUnavailable("no_records", "no governed minute bars; no daily/synthetic substitute")
            raise VectorbtWorkflowError("dataset.records must be a non-empty list of OHLCV dicts")
        clocks_raw: dict[str, dict[str, str]] = {}
        avail_raw: dict[str, dict[str, str]] = {}

        # Collect normalized ISO dates plus OHLCV tuples so sorting does not depend on input order.
        instrument_pairs: dict[
            str, list[tuple[str, tuple[float, float, float, float, float], dict[str, Any]]]
        ] = {}
        for rec in records:
            if not isinstance(rec, Mapping):
                raise VectorbtWorkflowError("Each record must be a mapping")
            instrument = self._req_str(rec, "instrument")
            if intraday:
                date_val = self._intraday_key(rec, instrument, data_frequency, replay, clocks_raw, avail_raw)
            else:
                date_val = self._req_iso_date(rec, "date", instrument)
            bar: list[float] = []
            for f in REQUIRED_OHLCV_FIELDS:
                v = rec.get(f)
                if not isinstance(v, (int, float)):
                    raise VectorbtWorkflowError(
                        f"record for {instrument} missing numeric field '{f}'"
                    )
                bar.append(float(v))
            extra_rec_fields: dict[str, Any] = {}
            for k, v in rec.items():
                if k not in {"instrument", "date", "bar_start", "bar_end", "bar_availability_ts", *REQUIRED_OHLCV_FIELDS} and isinstance(
                    v, (int, float)
                ) and not isinstance(v, bool):
                    extra_rec_fields[str(k)] = float(v)
            if isinstance(rec.get("features"), Mapping):
                for fk, fv in rec["features"].items():
                    if isinstance(fv, (int, float)) and not isinstance(fv, bool):
                        extra_rec_fields[str(fk)] = float(fv)
            instrument_pairs.setdefault(instrument, []).append(
                (date_val, (bar[0], bar[1], bar[2], bar[3], bar[4]), extra_rec_fields)
            )

        instruments = tuple(sorted(instrument_pairs.keys()))
        if len(instruments) < MIN_INSTRUMENTS:
            raise VectorbtWorkflowError(
                f"dataset must have at least {MIN_INSTRUMENTS} instruments; got {len(instruments)}"
            )

        raw_dataset_features = dataset.get("features_by_instrument") or dataset.get("features")
        bars_per_instrument: dict[str, int] = {}
        ohlcv_by_instrument: dict[str, tuple[tuple[float, float, float, float, float], ...]] = {}
        dates_by_instrument: dict[str, tuple[str, ...]] = {}
        decision_clock_by_instrument: dict[str, tuple[str, ...]] = {}
        real_availability_by_instrument: dict[str, tuple[str, ...]] = {}
        features_by_instrument: dict[str, dict[str, Any]] = {}
        for inst in instruments:
            # Daily keys are YYYY-MM-DD (lexical == chronological); intraday keys are normalised
            # Asia/Taipei bar_start timestamps (same offset, fixed width => lexical == chronological).
            sorted_pairs = sorted(instrument_pairs[inst], key=lambda p: p[0])
            if intraday:
                decision_clock_by_instrument[inst] = tuple(clocks_raw[inst][p[0]] for p in sorted_pairs)
                real_availability_by_instrument[inst] = tuple(avail_raw[inst][p[0]] for p in sorted_pairs)
            dates = [p[0] for p in sorted_pairs]
            bars = [p[1] for p in sorted_pairs]
            extras = [p[2] for p in sorted_pairs]
            if len(bars) < MIN_BARS:
                raise VectorbtWorkflowError(
                    f"instrument {inst} has {len(bars)} bars; minimum is {MIN_BARS}"
                )
            bars_per_instrument[inst] = len(bars)
            ohlcv_by_instrument[inst] = tuple(bars)
            dates_by_instrument[inst] = tuple(dates)

            inst_features: dict[str, Any] = {
                "open": [b[0] for b in bars],
                "high": [b[1] for b in bars],
                "low": [b[2] for b in bars],
                "close": [b[3] for b in bars],
                "volume": [b[4] for b in bars],
            }
            extra_keys = {k for ex in extras for k in ex.keys()}
            for ek in sorted(extra_keys):
                if all(ek in ex for ex in extras):
                    inst_features[ek] = [ex[ek] for ex in extras]
            if isinstance(raw_dataset_features, Mapping):
                if inst in raw_dataset_features and isinstance(raw_dataset_features[inst], Mapping):
                    for fk, fv in raw_dataset_features[inst].items():
                        _reject_mixed_dated_undated(fv, str(fk))
                        inst_features[str(fk)] = fv
                else:
                    for fk, fv in raw_dataset_features.items():
                        if fk not in instruments:
                            _reject_mixed_dated_undated(fv, str(fk))
                            inst_features[str(fk)] = fv
            features_by_instrument[inst] = inst_features

        total_bars = sum(bars_per_instrument.values())
        return PreparedVectorbtDataset(
            dataset_id=dataset_id,
            strategy_id=strategy_id,
            source_dataset_refs=tuple(source_dataset_refs),
            source_strategy_spec_id=source_strategy_spec_id,
            instruments=instruments,
            bars_per_instrument=bars_per_instrument,
            ohlcv_by_instrument=ohlcv_by_instrument,
            data_frequency=data_frequency,
            num_instruments=len(instruments),
            total_bars=total_bars,
            dates_by_instrument=dates_by_instrument,
            features_by_instrument=features_by_instrument,
            candidate_pool_market=copy.deepcopy(dataset.get("candidate_pool_market")),
            decision_clock_by_instrument=decision_clock_by_instrument,
            replay=replay,
            real_availability_by_instrument=real_availability_by_instrument,
        )

    def _require_replay(self, dataset: Mapping[str, Any], frequency: str) -> dict[str, Any]:
        """Intraday runs are historical simulations: an explicit replay clock + source snapshot are mandatory."""
        replay = dataset.get("replay")
        if not isinstance(replay, Mapping):
            raise VectorbtWorkflowError("intraday dataset requires a 'replay' declaration (clock, source_snapshot)")
        if replay.get("label", REPLAY_LABEL) != REPLAY_LABEL or replay.get("clock") != "bar_end":
            raise VectorbtWorkflowError("intraday replay must declare label 'replay' and clock 'bar_end'")
        snapshot = replay.get("source_snapshot")
        if not isinstance(snapshot, Mapping) or not snapshot:
            raise VectorbtWorkflowError("intraday replay requires a non-empty source_snapshot record")
        if (
            snapshot.get("reconciled_only") is not True
            or snapshot.get("source_dataset") != "tw_price_1m"
            or not snapshot.get("content_sha256")
        ):
            raise IntradayDataUnavailable(
                "unreconciled_source_snapshot",
                "source_snapshot must be a reconciled tw_price_1m snapshot with content_sha256",
            )
        records = dataset.get("records")
        if isinstance(records, Sequence) and not isinstance(records, (str, bytes)) and records:
            if _sha256_json(list(records)) != snapshot["content_sha256"]:
                raise IntradayDataUnavailable(
                    "source_snapshot_hash_mismatch", "records do not match the source_snapshot content_sha256"
                )
        ceiling = _parse_aware(replay.get("availability_ceiling"), "replay.availability_ceiling")
        out = copy.deepcopy(dict(replay))
        out.update(
            label=REPLAY_LABEL,
            clock="bar_end",
            availability_ceiling=ceiling.isoformat(),
            bar_frequency=frequency,
            dataset=INTRADAY_DATASETS[frequency],
            live_or_paper_evidence=False,
        )
        return out

    def _intraday_key(
        self,
        rec: Mapping[str, Any],
        instrument: str,
        frequency: str,
        replay: Mapping[str, Any] | None,
        clocks_raw: dict[str, dict[str, str]],
        avail_raw: dict[str, dict[str, str]],
    ) -> str:
        """Key a bar by its real ``bar_start`` (several bars may share a date); enforce PIT inputs."""
        if rec.get("bar_start") in (None, ""):
            raise IntradayDataUnavailable(
                "missing_bar_start",
                f"{instrument} record has no bar_start; a daily/date record cannot stand in for a minute bar",
            )
        declared = rec.get("dataset")
        if declared is not None and declared != INTRADAY_DATASETS[frequency]:
            raise VectorbtWorkflowError(
                f"record for {instrument} is bound to dataset {declared!r}, expected {INTRADAY_DATASETS[frequency]!r}"
            )
        if any(rec.get(flag) for flag in ("quarantined", "unreconciled")):
            raise IntradayDataUnavailable("quarantined_or_unreconciled_bar", f"{instrument} {rec.get('bar_start')}")
        if rec.get("partial") or rec.get("waived"):
            raise IntradayDataUnavailable("partial_or_waived_bar", f"{instrument} {rec.get('bar_start')}")
        start = _parse_aware(rec.get("bar_start"), f"{instrument} bar_start").astimezone(TAIPEI_TZ)
        end = _parse_aware(rec.get("bar_end"), f"{instrument} bar_end")
        avail = _parse_aware(rec.get("bar_availability_ts"), f"{instrument} bar_availability_ts")
        if end <= start:
            raise VectorbtWorkflowError(f"{instrument} bar_end must be after bar_start")
        assert replay is not None
        if avail > _parse_aware(replay["availability_ceiling"], "availability_ceiling"):
            raise IntradayDataUnavailable(
                "bar_not_available_at_replay_ceiling", f"{instrument} {start.isoformat()} availability {avail.isoformat()}"
            )
        key = start.isoformat()
        seen = clocks_raw.setdefault(instrument, {})
        if key in seen:
            raise VectorbtWorkflowError(f"duplicate bar for ({instrument}, {key})")
        seen[key] = end.astimezone(TAIPEI_TZ).isoformat()  # replay decision clock = bar_end
        avail_raw.setdefault(instrument, {})[key] = avail.astimezone(timezone.utc).isoformat()
        return key

    def _normalize_refs(self, dataset: Mapping[str, Any]) -> list[str]:
        refs = dataset.get("source_dataset_refs")
        if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes)):
            result = [r for r in refs if isinstance(r, str) and r.strip()]
            if result:
                return result
        single = self._opt_str(dataset.get("source_dataset_ref"))
        if single:
            return [single]
        raise VectorbtWorkflowError("dataset must include source_dataset_ref or source_dataset_refs")

    def _req_str(self, payload: Mapping[str, Any], key: str) -> str:
        value = self._opt_str(payload.get(key))
        if not value:
            raise VectorbtWorkflowError(f"'{key}' must be a non-empty string")
        return value

    def _req_iso_date(self, payload: Mapping[str, Any], key: str, instrument: str) -> str:
        value = self._opt_str(payload.get(key))
        if not value:
            raise VectorbtWorkflowError(f"record for {instrument} missing non-empty '{key}'")
        if not ISO_DATE_PATTERN.fullmatch(value):
            raise VectorbtWorkflowError(
                f"record for {instrument} has invalid '{key}'; expected YYYY-MM-DD"
            )
        try:
            return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise VectorbtWorkflowError(
                f"record for {instrument} has invalid '{key}'; expected YYYY-MM-DD"
            ) from exc

    def _opt_str(self, value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise VectorbtWorkflowError(f"expected string, got {type(value).__name__}")
        return value.strip()


def _sma(closes: list[float], window: int) -> list[float | None]:
    """Simple moving average — returns None for positions without enough history."""
    result: list[float | None] = []
    for i in range(len(closes)):
        if i < window - 1:
            result.append(None)
        else:
            result.append(sum(closes[i - window + 1 : i + 1]) / window)
    return result


def _compute_instrument_metrics(
    bars: tuple[tuple[float, float, float, float, float], ...],
    config: BacktestConfig,
    short_window: int,
    long_window: int,
) -> dict[str, Any]:
    """MA-crossover backtest on a single instrument's OHLCV bars.

    Under the shared daily convention the crossover decided from the close of bar ``i`` fills at the
    open of bar ``i+1``; a bar without a usable open takes no fill (recorded, never a close fill).
    ``config.fill_convention == LEGACY_FILL_CONVENTION`` keeps the old same-bar close fill for the
    re-baseline comparison only.
    """
    legacy = config.fill_convention == LEGACY_FILL_CONVENTION
    closes = [b[3] for b in bars]
    short_ma = _sma(closes, short_window)
    long_ma = _sma(closes, long_window)

    cash = config.init_cash
    shares = 0.0
    entry_price = 0.0
    portfolio_values: list[float] = []
    trade_count = 0
    pending_long: bool | None = None
    unfilled: list[dict[str, Any]] = []

    for i, (o, h, l, c, v) in enumerate(bars):
        s = short_ma[i]
        lg = long_ma[i]
        if not legacy and pending_long is not None:
            fill_price = usable_open(o)
            in_position = shares > 0
            if fill_price is None:
                unfilled.append({"decision_index": i - 1, "fill_index": i, "reason": NO_OPEN_PRICE})
            elif pending_long and not in_position:
                buy_cost = cash * (1.0 - config.fees)
                shares = buy_cost / fill_price
                cash -= buy_cost
                entry_price = fill_price
                trade_count += 1
            elif not pending_long and in_position:
                cash += shares * fill_price * (1.0 - config.fees)
                shares = 0.0
                trade_count += 1
            pending_long = None
        if s is not None and lg is not None:
            in_position = shares > 0
            signal_long = s > lg
            if not legacy:
                pending_long = signal_long
            elif signal_long and not in_position:
                # Legacy: enter long at the decision bar's own close
                buy_cost = cash * (1.0 - config.fees)
                shares = buy_cost / c
                cash -= buy_cost
                entry_price = c
                trade_count += 1
            elif not signal_long and in_position:
                # Legacy: exit at the decision bar's own close
                proceeds = shares * c * (1.0 - config.fees)
                cash += proceeds
                shares = 0.0
                trade_count += 1
        portfolio_values.append(cash + shares * c)

    # Close any open position at last bar
    if shares > 0 and bars:
        last_close = bars[-1][3]
        cash += shares * last_close * (1.0 - config.fees)
        shares = 0.0

    final_value = cash
    total_return = (final_value - config.init_cash) / config.init_cash
    n = len(portfolio_values)

    # Daily returns for Sharpe
    daily_rets: list[float] = []
    for i in range(1, n):
        prev = portfolio_values[i - 1]
        if prev > 0:
            daily_rets.append((portfolio_values[i] - prev) / prev)

    mean_ret = sum(daily_rets) / len(daily_rets) if daily_rets else 0.0
    variance = (
        sum((r - mean_ret) ** 2 for r in daily_rets) / len(daily_rets) if daily_rets else 0.0
    )
    std_ret = variance ** 0.5
    sharpe = (mean_ret / std_ret) * (252 ** 0.5) if std_ret > 1e-12 else 0.0

    # Max drawdown
    peak = config.init_cash
    max_dd = 0.0
    for pv in portfolio_values:
        if pv > peak:
            peak = pv
        dd = (peak - pv) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    return {
        "total_return": round(total_return, 6),
        "sharpe_ratio": round(sharpe, 6),
        "max_drawdown": round(max_dd, 6),
        "final_portfolio_value": round(final_value, 4),
        "trade_count": trade_count,
        "num_bars": len(bars),
        "fill_convention": config.fill_convention,
        "unfilled_decisions": unfilled,
    }


def _compute_intraday_instrument_metrics(
    bars: tuple[tuple[float, float, float, float, float], ...],
    bar_starts: Sequence[str],
    config: BacktestConfig,
    short_window: int,
    long_window: int,
    *,
    frequency: str,
    cross_session: bool = False,
    holding: str = "intraday",
) -> dict[str, Any]:
    """Bar-keyed MA-crossover: next-bar-open fills, per-session lookback, flat by 13:25, gross and net."""
    if holding not in HOLDING_MODES:
        raise VectorbtWorkflowError(f"holding must be one of {HOLDING_MODES}, got {holding!r}")
    closes = [b[3] for b in bars]
    sess_start = _session_start_indexes(bar_starts)
    n = len(bars)

    def sma(i: int, window: int) -> float | None:
        lo = 0 if cross_session else sess_start[i]
        if i - lo + 1 < window:
            return None
        return sum(closes[i - window + 1 : i + 1]) / window

    actions: list[str | None] = [None] * n
    for i in range(n):
        s_ma, l_ma = sma(i, short_window), sma(i, long_window)
        if s_ma is not None and l_ma is not None:
            actions[i] = "BUY" if s_ma > l_ma else "SELL"
    # BUY = be long, SELL = be flat: translate to entry/exit orders on the long-only book.
    want_long = [a == "BUY" for a in actions]
    sessions = [_session_of(st) for st in bar_starts]
    flatten = {} if holding == "overnight" else _flatten_indexes(bar_starts)

    def simulate(fee: float) -> tuple[list[float], float, int]:
        cash, shares, trades = config.init_cash, 0.0, 0
        values: list[float] = []
        for j in range(n):
            o, c = bars[j][0], bars[j][3]
            fi = flatten.get(sessions[j]) if holding != "overnight" else None
            flat_now = holding != "overnight" and (fi is None or j >= fi)
            if flat_now and shares > 0 and fi is not None and j == fi:
                cash += shares * o * (1.0 - fee)
                shares, trades = 0.0, trades + 1
            elif not flat_now and j > 0 and actions[j - 1] is not None and (
                holding == "overnight" or sessions[j - 1] == sessions[j]
            ):
                if want_long[j - 1] and shares == 0:
                    spend = cash * (1.0 - fee)
                    shares, cash, trades = spend / o, cash - spend, trades + 1
                elif not want_long[j - 1] and shares > 0:
                    cash += shares * o * (1.0 - fee)
                    shares, trades = 0.0, trades + 1
            values.append(cash + shares * c)
        if shares > 0 and bars:  # only reachable with holding=overnight: mark out at the last close
            cash += shares * bars[-1][3] * (1.0 - fee)
        return values, cash, trades

    values, final_value, trade_count = simulate(config.fees)
    gross_values, gross_final, _ = simulate(0.0)
    rets = [(values[i] - values[i - 1]) / values[i - 1] for i in range(1, n) if values[i - 1] > 0]
    peak, max_dd = config.init_cash, 0.0
    for pv in values:
        peak = max(peak, pv)
        max_dd = max(max_dd, (peak - pv) / peak if peak > 0 else 0.0)
    return {
        "total_return": round((final_value - config.init_cash) / config.init_cash, 6),
        "gross_total_return": round((gross_final - config.init_cash) / config.init_cash, 6),
        "sharpe_ratio": round(_annualized_sharpe(rets, bars_per_year(frequency)), 6),
        "max_drawdown": round(max_dd, 6),
        "final_portfolio_value": round(final_value, 4),
        "gross_final_portfolio_value": round(gross_final, 4),
        "trade_count": trade_count,
        "num_bars": n,
        "bars_per_year": bars_per_year(frequency),
        "fill_rule": "next_bar_open",
    }


class StubVectorbtBackend:
    """Deterministic stub for CI and smoke tests.

    Runs the MA-crossover logic in pure Python with no external dependencies.
    """

    def run(self, dataset: PreparedVectorbtDataset, config: BacktestConfig) -> BacktestRunResult:
        if config.strategy_artifact is not None:
            raise VectorbtWorkflowError(
                "Stub backend cannot evaluate a canonical strategy artifact; "
                "use VectorbtBackend with PANTHEON_VECTORBT_BACKEND=real."
            )
        short_window = config.strategy_params.get("short_window", 5)
        long_window = config.strategy_params.get("long_window", 20)
        run_id = f"vbt-stub-{uuid.uuid4().hex[:12]}"
        per_instrument: dict[str, dict[str, Any]] = {}
        for inst in dataset.instruments:
            bars = dataset.ohlcv_by_instrument[inst]
            if _is_intraday(dataset):
                per_instrument[inst] = _compute_intraday_instrument_metrics(
                    bars,
                    dataset.dates_by_instrument[inst],
                    config,
                    short_window,
                    long_window,
                    frequency=dataset.data_frequency,
                    cross_session=bool(config.strategy_params.get("cross_session", False)),
                    holding=str(config.strategy_params.get("holding", "intraday")),
                )
                continue
            per_instrument[inst] = _compute_instrument_metrics(bars, config, short_window, long_window)

        # Aggregate: mean of per-instrument metrics
        returns = [m["total_return"] for m in per_instrument.values()]
        drawdowns = [m["max_drawdown"] for m in per_instrument.values()]
        mean_return = sum(returns) / len(returns) if returns else 0.0
        mean_drawdown = sum(drawdowns) / len(drawdowns) if drawdowns else 0.0
        total_trades = sum(m["trade_count"] for m in per_instrument.values())

        aggregate: dict[str, Any] = {
            "num_instruments": dataset.num_instruments,
            "mean_total_return": round(mean_return, 6),
            "mean_max_drawdown": round(mean_drawdown, 6),
            "total_trades": total_trades,
            **_aggregate_sharpe_metrics(per_instrument),
        }
        if not _is_intraday(dataset):
            aggregate["fill_convention"] = config.fill_convention
        if _is_intraday(dataset):
            aggregate.update(_intraday_aggregate(dataset, per_instrument))
        return BacktestRunResult(
            backend=STUB_BACKEND,
            run_id=run_id,
            per_instrument_metrics=per_instrument,
            aggregate_metrics=aggregate,
            notes=("Stub backend is intended for governed smoke tests and packaging validation.",),
        )

def _intraday_aggregate(
    dataset: PreparedVectorbtDataset, per_instrument: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """Replay label, annualisation and gross-vs-net costs for an intraday run."""
    gross = [m["gross_total_return"] for m in per_instrument.values() if "gross_total_return" in m]
    nets = [m["total_return"] for m in per_instrument.values() if "gross_total_return" in m]
    return {
        "evidence_mode": REPLAY_LABEL,
        "live_or_paper_evidence": False,
        "bar_frequency": dataset.data_frequency,
        "bars_per_year": bars_per_year(dataset.data_frequency),
        "mean_gross_total_return": round(sum(gross) / len(gross), 6) if gross else None,
        "mean_net_total_return": round(sum(nets) / len(nets), 6) if nets else None,
        "source_snapshot": copy.deepcopy((dataset.replay or {}).get("source_snapshot")),
    }


NO_TRADING_ACTIVITY = "no_trading_activity"
ZERO_RETURN_VARIANCE = "zero_return_variance"
EXPLAINED_SHARPE_UNDEFINED_REASONS = (NO_TRADING_ACTIVITY, ZERO_RETURN_VARIANCE)


def _portfolio_daily_sharpe(pf: Any) -> tuple[float, float | None]:
    """Compute per-instrument daily Sharpe with the adapter's degenerate-variance epsilon.

    vectorbt 1.1.1 returns ``inf`` for all-zero returns and huge finite numbers
    (e.g. ~2.89e16 for 30 constant 0.1% returns) for near-constant return series.
    When return std <= ``SHARPE_STD_EPSILON``, return ``nan`` so the instrument is
    classified by ``_sharpe_undefined_reason`` instead of producing a huge number.
    """
    returns_raw = pf.returns()
    if hasattr(returns_raw, "dropna"):
        returns = [float(r) for r in returns_raw.dropna()]
    else:
        returns = [float(r) for r in returns_raw]
    return_std = _return_std(returns, ddof=1)
    if math.isfinite(return_std) and return_std <= SHARPE_STD_EPSILON:
        return float("nan"), return_std
    raw_sharpe = float(pf.sharpe_ratio())
    return (round(raw_sharpe, 6) if math.isfinite(raw_sharpe) else raw_sharpe), return_std


def _sharpe_undefined_reason(
    metrics: Mapping[str, Any], *, return_std: float | None = None
) -> str | None:
    """Name why a non-finite Sharpe is a legitimate zero-activity outcome.

    Sharpe is 0/0 when nothing traded or returns never varied (including
    constant non-zero return series whose std <= ``SHARPE_STD_EPSILON``). A
    non-finite Sharpe from an instrument that traded and had non-degenerate
    return variance stays unexplained so downstream consumers keep rejecting it
    fail-closed.
    """

    if math.isfinite(metrics["sharpe_ratio"]):
        return None
    if metrics["trade_count"] == 0:
        return NO_TRADING_ACTIVITY
    if metrics["total_return"] == 0 and metrics["max_drawdown"] == 0:
        return ZERO_RETURN_VARIANCE
    if return_std is not None and math.isfinite(return_std) and return_std <= SHARPE_STD_EPSILON:
        return ZERO_RETURN_VARIANCE
    return None


def _annotate_sharpe_reason(
    metrics: dict[str, Any], *, return_std: float | None = None
) -> None:
    reason = _sharpe_undefined_reason(metrics, return_std=return_std)
    if reason is not None:
        metrics["sharpe_undefined_reason"] = reason


def _aggregate_sharpe_metrics(
    per_instrument: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Build aggregate Sharpe fields from per-instrument metrics (single source of truth).

    The mean is taken over instruments with a finite Sharpe. Instruments whose
    Sharpe is undefined for an explained reason (``no_trading_activity``,
    ``zero_return_variance``) are excluded and counted by reason. If no
    instrument has a finite Sharpe, or any instrument's non-finite Sharpe is
    unexplained, ``mean_sharpe_ratio`` stays non-finite. ``sharpe_undefined_reason``
    keeps its aggregate meaning (present only when the aggregate itself is
    undefined and every non-finite instrument is explained).
    """

    all_sharpes: list[float] = []
    finite_sharpes: list[float] = []
    excluded: dict[str, int] = {}
    has_unexplained_nonfinite = False

    for metrics in per_instrument.values():
        sharpe = float(metrics["sharpe_ratio"])
        all_sharpes.append(sharpe)
        if math.isfinite(sharpe):
            finite_sharpes.append(sharpe)
            continue
        reason = metrics.get("sharpe_undefined_reason")
        if reason in EXPLAINED_SHARPE_UNDEFINED_REASONS:
            excluded[reason] = excluded.get(reason, 0) + 1
        else:
            has_unexplained_nonfinite = True

    excluded_sorted = {reason: excluded[reason] for reason in sorted(excluded)}
    out: dict[str, Any] = {
        "sharpe_instruments_defined": len(finite_sharpes),
        "sharpe_instruments_excluded": excluded_sorted,
    }
    if not all_sharpes:
        out["mean_sharpe_ratio"] = 0.0
        return out
    if has_unexplained_nonfinite:
        out["mean_sharpe_ratio"] = sum(all_sharpes) / len(all_sharpes)
        return out
    if not finite_sharpes:
        out["mean_sharpe_ratio"] = sum(all_sharpes) / len(all_sharpes)
        if excluded_sorted:
            out["sharpe_undefined_reason"] = (
                NO_TRADING_ACTIVITY
                if NO_TRADING_ACTIVITY in excluded_sorted
                else ZERO_RETURN_VARIANCE
            )
        return out
    out["mean_sharpe_ratio"] = round(sum(finite_sharpes) / len(finite_sharpes), 6)
    return out


def _instrument_tax_rate(instrument: str, config: BacktestConfig) -> float:
    """Resolve the Taiwan securities transaction tax rate for ``instrument``."""
    if float(config.transaction_tax_rate) != TAIWAN_EQUITY_TRANSACTION_TAX_RATE:
        return float(config.transaction_tax_rate)
    code = str(instrument or "").strip().upper().split(".")[0]
    if code.startswith("00"):
        return float(config.etf_transaction_tax_rate)
    return float(config.transaction_tax_rate)


def _extract_fill_cost_summary(
    pf: Any,
    *,
    commission_rate: float,
    tax_rate: float,
) -> dict[str, Any]:
    """Compute per-fill commission and sell transaction tax paid from vectorbt orders."""
    records = pf.orders.records_readable
    buy_fills = 0
    sell_fills = 0
    commission_paid = 0.0
    tax_paid = 0.0
    if len(records) > 0:
        for _, row in records.iterrows():
            notional = float(row["Size"]) * float(row["Price"])
            side = str(row["Side"]).strip().lower()
            commission_paid += notional * commission_rate
            if side == "buy":
                buy_fills += 1
            elif side == "sell":
                sell_fills += 1
                tax_paid += notional * tax_rate
    closed_trades = int(pf.trades.closed.count())
    round_trips = max(closed_trades, min(buy_fills, sell_fills))
    total_fees = float(pf.orders.fees.sum()) if int(pf.orders.count()) > 0 else 0.0
    return {
        "commission_rate": round(float(commission_rate), 6),
        "transaction_tax_rate": round(float(tax_rate), 6),
        "buy_fill_count": buy_fills,
        "sell_fill_count": sell_fills,
        "round_trips": round_trips,
        "total_commission_paid": round(commission_paid, 6),
        "total_transaction_tax_paid": round(tax_paid, 6),
        "total_fees_paid": round(total_fees, 6),
    }


class VectorbtBackend:
    """Real upstream backend using vbt.Portfolio.from_signals().

    Requires: pip install vectorbt==1.1.1
    Gated behind PANTHEON_VECTORBT_BACKEND=real environment variable.
    """

    def run(self, dataset: PreparedVectorbtDataset, config: BacktestConfig) -> BacktestRunResult:
        if os.environ.get("PANTHEON_VECTORBT_BACKEND", "stub") != "real":
            raise VectorbtWorkflowError(
                "VectorbtBackend requires PANTHEON_VECTORBT_BACKEND=real. "
                "Use StubVectorbtBackend for CI."
            )
        try:
            import numpy as np  # type: ignore
            import pandas as pd  # type: ignore
            import vectorbt as vbt  # type: ignore
        except ImportError as exc:
            raise VectorbtWorkflowError(
                "vectorbt backend unavailable. Install services/research/vectorbt/requirements.txt."
            ) from exc

        short_window = config.strategy_params.get("short_window", 5)
        long_window = config.strategy_params.get("long_window", 20)

        if _is_intraday(dataset) and config.strategy_artifact is None:
            raise VectorbtWorkflowError(
                "intraday real-backend runs evaluate a canonical strategy artifact only; "
                "the unbound MA-crossover path is daily/stub-only"
            )
        if config.strategy_artifact is not None:
            _require_artifact_frequency(dataset, config.strategy_artifact)
        run_id = f"vbt-real-{uuid.uuid4().hex[:12]}"
        per_instrument: dict[str, dict[str, Any]] = {}
        if config.fill_convention not in (FILL_CONVENTION, LEGACY_FILL_CONVENTION):
            raise VectorbtWorkflowError(f"unsupported fill_convention {config.fill_convention!r}")
        daily_next_open = not _is_intraday(dataset) and config.fill_convention == FILL_CONVENTION
        fill_gaps: dict[str, list[dict[str, Any]]] = {}
        artifact_orders = (
            _artifact_order_sizes(dataset, config.strategy_artifact, gross_budget=config.init_cash,
                                  fill_convention=config.fill_convention, gaps=fill_gaps)
            if config.strategy_artifact is not None
            else None
        )

        for inst in artifact_orders if artifact_orders is not None else dataset.instruments:
            bars = dataset.ohlcv_by_instrument[inst]
            closes = pd.Series([b[3] for b in bars])
            inst_tax_rate = (
                _instrument_tax_rate(inst, config)
                if config.apply_taiwan_fill_costs
                else 0.0
            )
            comm_rate = (
                float(config.commission_rate)
                if config.apply_taiwan_fill_costs
                else float(config.fees)
            )
            if artifact_orders is not None:
                sizes = pd.Series(artifact_orders[inst], dtype="float64")
                flatten_idx: list[int] = []
                if _is_intraday(dataset):
                    if _artifact_holding(config.strategy_artifact) != "overnight":
                        flatten_idx = sorted(_flatten_indexes(dataset.dates_by_instrument[inst]).values())
                    # Flatten closes the ACTUALLY executed position (target 0, never reverses) so
                    # rejected / cash-limited / partial fills cannot leave or flip a residual.
                    for fi in flatten_idx:
                        sizes.iloc[fi] = 0.0
                size_types = pd.Series(0, index=sizes.index, dtype="int64")  # SizeType.Amount
                # A factor-rule FLAT decision also closes the actual inventory. It is
                # not a signed quantity: a partial/rejected entry must never turn
                # its later close into an undeclared short (or reverse a short cover).
                close_idx = [i for i, size in enumerate(sizes) if size == 0.0]
                for fi in close_idx:
                    size_types.iloc[fi] = 3  # SizeType.TargetAmount

                def _fees_for(flatten_sells: dict[int, bool]) -> Any:
                    if not config.apply_taiwan_fill_costs:
                        return config.fees
                    return pd.Series(
                        [
                            comm_rate + inst_tax_rate
                            if (
                                flatten_sells.get(i, False)
                                if i in flatten_sells
                                else (not math.isnan(float(s_)) and float(s_) < 0.0)
                            )
                            else comm_rate
                            for i, s_ in enumerate(sizes)
                        ],
                        dtype="float64",
                    )

                if _is_intraday(dataset):
                    # Orders are already shifted to the fill bar; fill at that bar's OPEN.
                    opens = pd.Series([b[0] for b in bars], dtype="float64")
                    order_freq = f"{INTRADAY_FREQUENCY_MINUTES[dataset.data_frequency]}min"
                    order_kwargs = dict(price=opens, freq=order_freq)
                elif daily_next_open:
                    # Orders are already shifted to the fill session; fill at that session's OPEN.
                    # A session without a usable open carries no order (size NaN), so the placeholder
                    # price there is never traded.
                    opens = pd.Series(
                        [usable_open(b[0]) or b[3] for b in bars], dtype="float64")
                    order_kwargs = dict(price=opens, freq="1D")
                else:
                    order_kwargs = dict(freq="1D")

                def _simulate(fees_arg: Any) -> Any:
                    return vbt.Portfolio.from_orders(
                        closes,
                        size=sizes,
                        size_type=size_types if close_idx else "amount",
                        direction="both",
                        init_cash=config.init_cash,
                        fees=fees_arg,
                        **order_kwargs,
                    )

                flatten_sells = {fi: True for fi in close_idx}
                pf = _simulate(_fees_for(flatten_sells))
                for _ in range(len(close_idx) + 1):  # tax applies only to actual close SELLs
                    if not close_idx or not config.apply_taiwan_fill_costs:
                        break
                    flows = pf.asset_flow().to_numpy()
                    actual = {fi: bool(flows[fi] < 0.0) for fi in close_idx}
                    if actual == flatten_sells:
                        break
                    flatten_sells = actual
                    pf = _simulate(_fees_for(flatten_sells))
                if flatten_idx:
                    assets, cash = pf.assets(), pf.cash()
                    for fi in flatten_idx:
                        if not math.isclose(float(assets.iloc[fi]), 0.0, abs_tol=1e-8):
                            raise IntradayExecutionError(
                                instrument=inst, bar_start=dataset.dates_by_instrument[inst][fi],
                                cash=float(cash.iloc[fi]), position=float(assets.iloc[fi]),
                            )
                cost_summary = _extract_fill_cost_summary(
                    pf,
                    commission_rate=comm_rate,
                    tax_rate=inst_tax_rate,
                )
                daily_return_std: float | None = None
                if _is_intraday(dataset):
                    sharpe_ratio = round(
                        _annualized_sharpe(
                            [float(r) for r in pf.returns().dropna()],
                            bars_per_year(dataset.data_frequency),
                            ddof=1,
                        ),
                        6,
                    )
                else:
                    sharpe_ratio, daily_return_std = _portfolio_daily_sharpe(pf)
                per_instrument[inst] = {
                    "total_return": round(float(pf.total_return()), 6),
                    "sharpe_ratio": sharpe_ratio,
                    "max_drawdown": round(abs(float(pf.max_drawdown())), 6),
                    "final_portfolio_value": round(float(pf.final_value()), 4),
                    "trade_count": int(pf.orders.count()),
                    "num_bars": len(bars),
                    "net_position": float(pf.asset_flow().sum()),
                    **cost_summary,
                }
                if _is_intraday(dataset):
                    gross_pf = _simulate(0.0)
                    per_instrument[inst].update(
                        gross_total_return=round(float(gross_pf.total_return()), 6),
                        gross_final_portfolio_value=round(float(gross_pf.final_value()), 4),
                        bars_per_year=bars_per_year(dataset.data_frequency),
                        fill_rule="next_bar_open",
                    )
                if not _is_intraday(dataset):
                    per_instrument[inst].update(
                        fill_convention=config.fill_convention,
                        fill_rule="next_open" if daily_next_open else "decision_close",
                        unfilled_decisions=list(fill_gaps.get(inst, [])),
                    )
                _annotate_sharpe_reason(per_instrument[inst], return_std=daily_return_std)
                continue
            short_ma = closes.rolling(short_window).mean()
            long_ma = closes.rolling(long_window).mean()
            entries = (short_ma > long_ma) & (short_ma.shift(1) <= long_ma.shift(1))
            exits = (short_ma < long_ma) & (short_ma.shift(1) >= long_ma.shift(1))
            signal_price = {}
            ma_gaps: list[dict[str, Any]] = []
            if daily_next_open:
                # Signals computed from the close of session D fill at the open of D+1; a session
                # without a usable open drops the signal with a recorded reason.
                dates = dataset.dates_by_instrument[inst]
                usable = [usable_open(b[0]) is not None for b in bars]
                for i in range(len(bars) - 1):
                    if (bool(entries.iloc[i]) or bool(exits.iloc[i])) and not usable[i + 1]:
                        ma_gaps.append({"decision_date": dates[i], "fill_date": dates[i + 1],
                                        "reason": NO_OPEN_PRICE})
                shifted_entries = entries.shift(1, fill_value=False).astype(bool)
                shifted_exits = exits.shift(1, fill_value=False).astype(bool)
                no_open = pd.Series([not u for u in usable])
                entries, exits = shifted_entries & ~no_open, shifted_exits & ~no_open
                signal_price = dict(price=pd.Series(
                    [usable_open(b[0]) or b[3] for b in bars], dtype="float64"))
            if config.apply_taiwan_fill_costs:
                signal_fees = pd.Series(
                    [
                        comm_rate + inst_tax_rate if bool(is_exit) else comm_rate
                        for is_exit in exits
                    ],
                    dtype="float64",
                )
            else:
                signal_fees = config.fees
            pf = vbt.Portfolio.from_signals(
                closes,
                entries=entries,
                exits=exits,
                init_cash=config.init_cash,
                fees=signal_fees,
                freq="1D",
                **signal_price,
            )
            cost_summary = _extract_fill_cost_summary(
                pf,
                commission_rate=comm_rate,
                tax_rate=inst_tax_rate,
            )
            sharpe_ratio, daily_return_std = _portfolio_daily_sharpe(pf)
            per_instrument[inst] = {
                "total_return": round(float(pf.total_return()), 6),
                "sharpe_ratio": sharpe_ratio,
                "max_drawdown": round(abs(float(pf.max_drawdown())), 6),
                "final_portfolio_value": round(float(pf.final_value()), 4),
                "trade_count": int(pf.trades.count()),
                "num_bars": len(bars),
                "fill_convention": config.fill_convention,
                "fill_rule": "next_open" if daily_next_open else "decision_close",
                "unfilled_decisions": ma_gaps,
                **cost_summary,
            }
            _annotate_sharpe_reason(per_instrument[inst], return_std=daily_return_std)

        returns = [m["total_return"] for m in per_instrument.values()]
        drawdowns = [m["max_drawdown"] for m in per_instrument.values()]
        aggregate: dict[str, Any] = {
            "num_instruments": len(per_instrument),
            "mean_total_return": round(sum(returns) / len(returns), 6) if returns else 0.0,
            "mean_max_drawdown": round(sum(drawdowns) / len(drawdowns), 6) if drawdowns else 0.0,
            "total_trades": sum(m["trade_count"] for m in per_instrument.values()),
            "total_round_trips": sum(int(m.get("round_trips", 0)) for m in per_instrument.values()),
            "commission_rate": round(float(config.commission_rate), 6),
            "transaction_tax_rate": round(float(config.transaction_tax_rate), 6),
            "total_commission_paid": round(
                sum(float(m.get("total_commission_paid", 0.0)) for m in per_instrument.values()), 6
            ),
            "total_transaction_tax_paid": round(
                sum(float(m.get("total_transaction_tax_paid", 0.0)) for m in per_instrument.values()), 6
            ),
            "total_fees_paid": round(
                sum(float(m.get("total_fees_paid", 0.0)) for m in per_instrument.values()), 6
            ),
            **_aggregate_sharpe_metrics(per_instrument),
        }
        if not _is_intraday(dataset):
            aggregate["fill_convention"] = config.fill_convention
        if _is_intraday(dataset):
            aggregate.update(_intraday_aggregate(dataset, per_instrument))
        return BacktestRunResult(
            backend=PRIMARY_BACKEND,
            run_id=run_id,
            per_instrument_metrics=per_instrument,
            aggregate_metrics=aggregate,
            notes=(
                (
                    f"vectorbt {VECTORBT_VERSION_PIN} from_orders backtest of canonical "
                    f"{config.strategy_artifact['strategy_logic']['kind']} complete.",
                )
                if config.strategy_artifact is not None
                else (f"vectorbt {VECTORBT_VERSION_PIN} MA-crossover backtest complete.",)
            ),
        )


def _is_undated_aligned_observation(obs: Any) -> bool:
    """True for numeric scalars or mappings carrying no date stamp (index-aligned to bars)."""
    if isinstance(obs, bool):
        return False
    if isinstance(obs, (int, float)):
        return True
    if isinstance(obs, Mapping):
        return not any(
            obs.get(k) is not None for k in ("event_time", "date", "as_of", "available_time")
        )
    return False


def _is_dated_observation(obs: Any) -> bool:
    """True for any timestamped observation the factor-rule interpreter accepts."""
    if isinstance(obs, Mapping):
        return any(
            obs.get(k) is not None for k in ("event_time", "date", "as_of", "available_time")
        )
    # (timestamp, value) pair format
    if isinstance(obs, (tuple, list)) and len(obs) == 2:
        ts, val = obs
        return (
            ts is not None
            and not isinstance(ts, (int, float))
            and isinstance(val, (int, float))
            and not isinstance(val, bool)
        )
    return False


def _reject_mixed_dated_undated(value: Any, path: str) -> None:
    """Reject sequences mixing dated and undated observations (availability is ambiguous)."""
    if isinstance(value, Mapping):
        for k, v in value.items():
            _reject_mixed_dated_undated(v, f"{path}.{k}")
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if any(_is_dated_observation(x) for x in value) and any(
            _is_undated_aligned_observation(x) for x in value
        ):
            raise VectorbtWorkflowError(
                f"feature {path} mixes dated and undated observations; "
                "point-in-time availability is ambiguous"
            )


def _slice_aligned_feature(value: Any, total_len: int, start: int, end: int) -> Any:
    """Slice index-aligned undated series (recursing into nested dataset.field mappings)."""
    if (
        isinstance(value, Sequence)
        and not isinstance(value, (str, bytes))
        and len(value) == total_len
        and all(_is_undated_aligned_observation(x) for x in value)
    ):
        return list(value[start:end])
    if isinstance(value, Mapping):
        return {k: _slice_aligned_feature(v, total_len, start, end) for k, v in value.items()}
    return value


def _bar_features_for_index(
    dataset: PreparedVectorbtDataset,
    instrument: str,
    index: int,
    *, replay_features: Mapping[str, Any] | None = None, session_start: int = 0,
) -> tuple[dict[str, Any], str | None]:
    """Build the point-in-time feature snapshot and decision_time for bar ``index``."""
    bars_slice = dataset.ohlcv_by_instrument[instrument][: index + 1] if replay_features is None else ()
    total_len = len(dataset.ohlcv_by_instrument[instrument])
    bar_features: dict[str, Any] = {
        "open": [b[0] for b in bars_slice],
        "high": [b[1] for b in bars_slice],
        "low": [b[2] for b in bars_slice],
        "close": [b[3] for b in bars_slice],
        "volume": [b[4] for b in bars_slice],
    }
    if replay_features is not None:
        bar_features = {name: list(replay_features[name][:index + 1]) for name in REQUIRED_OHLCV_FIELDS}
    inst_features = dataset.features_by_instrument.get(instrument) or {}
    for fk, fv in inst_features.items():
        if fk in {"open", "high", "low", "close", "volume"}:
            continue
        bar_features[fk] = _slice_aligned_feature(fv, total_len, 0, index + 1)

    if _is_intraday(dataset):
        # Replay clock: the simulated decision time of bar i is its bar_end, never later bars.
        clocks = (getattr(dataset, "decision_clock_by_instrument", None) or {}).get(instrument)
        if not clocks or index >= len(clocks):
            raise IntradayDataUnavailable("missing_replay_clock", f"{instrument} bar {index}")
        if replay_features is None:
            _attach_replay_minute_observations(dataset, instrument, index, bar_features)
        else:
            ds_name = INTRADAY_DATASETS[dataset.data_frequency]
            bar_features[ds_name] = {
                name: values[session_start:index + 1]
                for name, values in replay_features[ds_name].items()
            }
        return bar_features, clocks[index]
    dates = dataset.dates_by_instrument.get(instrument)
    decision_time = dates[index] if dates and index < len(dates) else None
    return bar_features, decision_time


def _attach_replay_minute_observations(
    dataset: PreparedVectorbtDataset, instrument: str, index: int, bar_features: dict[str, Any]
) -> None:
    """Replay-scoped governed observation bridge (SD §6.3).

    Each bar ``<= index`` becomes a dataset-bound, timezone-aware observation of the governed
    minute dataset (e.g. ``tw_price_5m.close``).  ``event_time`` is the bar close; the evaluator's
    ``available_time`` is the explicit *simulated* replay clock (bar_end) and is marked as such, while the
    bar's REAL ``bar_availability_ts`` is retained as ``real_available_time`` provenance.  Real
    availability must already be at or before the replay ceiling (enforced in ``prepare``); live
    point-in-time rules are untouched and later bars are never emitted.
    """
    replay = dataset.replay or {}
    ds_name = INTRADAY_DATASETS[dataset.data_frequency]
    clocks = dataset.decision_clock_by_instrument[instrument]
    reals = (getattr(dataset, "real_availability_by_instrument", None) or {}).get(instrument)
    if not reals or index >= len(reals):
        raise IntradayDataUnavailable("missing_bar_availability", f"{instrument} bar {index}")
    snapshot_sha = (replay.get("source_snapshot") or {}).get("content_sha256")
    bars = dataset.ohlcv_by_instrument[instrument]
    fields = ("open", "high", "low", "close", "volume")
    observations: dict[str, list[dict[str, Any]]] = {f: [] for f in fields}
    for i in range(index + 1):
        for k, name in enumerate(fields):
            observations[name].append({
                "value": bars[i][k],
                "event_time": clocks[i],
                "available_time": clocks[i],
                "dataset": ds_name,
                "field": name,
                "entity": instrument,
                "bar_start": dataset.dates_by_instrument[instrument][i],
                "real_available_time": reals[i],
                "availability_basis": "replay_simulated_bar_end",
                "evidence_mode": REPLAY_LABEL,
                "source_snapshot_sha256": snapshot_sha,
            })
    bar_features[ds_name] = observations


def _prepared_replay_features(
    dataset: PreparedVectorbtDataset, instrument: str, artifact: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, bool]:
    """Build immutable columns once per instrument/window; keep Registry PIT checks per bar.

    Only zero-lag, catalogue session-reset OHLCV inputs can use a session prefix. Their
    generated event/availability clocks equal bar_end, so older sessions cannot survive
    Registry filtering. Validate the complete referenced columns first, including old
    sessions, to retain fail-closed malformed-observation behavior. Aliases, lags, other
    inputs and cross-session declarations keep the complete visible prefix.
    """
    if not _is_intraday(dataset):
        return None, False
    from services.registry.factor_rule import (
        FactorRuleValidationError, _require_minute_observations, get_feature_definition,
    )

    features, _ = _bar_features_for_index(dataset, instrument, len(dataset.ohlcv_by_instrument[instrument]) - 1)
    ds_name = INTRADAY_DATASETS[dataset.data_frequency]
    columns = {name: tuple(features[name]) for name in REQUIRED_OHLCV_FIELDS}
    columns[ds_name] = MappingProxyType({
        name: tuple(MappingProxyType(obs) for obs in values)
        for name, values in features[ds_name].items()
    })
    logic = artifact.get("strategy_logic") or {}
    session_prefix = logic.get("kind") == "factor_rule_v1" and not _artifact_cross_session(artifact)
    inputs = logic.get("inputs") or ()
    session_prefix = session_prefix and bool(inputs)
    session_prefix = session_prefix and all(
        _session_of(start) == _session_of(clock)
        for start, clock in zip(dataset.dates_by_instrument[instrument], dataset.decision_clock_by_instrument[instrument])
    )
    for item in inputs:
        name, source, field = item["name"], item["dataset"], item["field"]
        definition = get_feature_definition(source, field)
        aliases = (name, f"{source}.{field}", f"{source}:{field}")
        if (
            source != ds_name or field not in REQUIRED_OHLCV_FIELDS
            or any(features.get(alias) is not None for alias in aliases)
            or definition is None or definition.cross_session
            or definition.availability_lag_unit != "minutes"
            or definition.min_availability_lag
            or item.get("availability_lag_minutes", 0) or item.get("availability_lag_days", 0)
        ):
            session_prefix = False
    if session_prefix:
        try:
            for item in inputs:
                _require_minute_observations(columns, name=item["name"], dataset=ds_name, field=item["field"])
        except FactorRuleValidationError as exc:
            raise VectorbtWorkflowError(f"strategy artifact evaluation failed: {exc}") from exc
    return MappingProxyType(columns), session_prefix


def _artifact_cross_session(artifact: Mapping[str, Any]) -> bool:
    """True only when the recipe/feature definitions declare ``cross_session`` (default: session reset)."""
    if (artifact.get("parameters") or {}).get("cross_session") is True:
        return True
    try:
        from services.registry.factor_rule import get_feature_definition
    except ImportError:  # pragma: no cover
        return False
    for item in (artifact.get("strategy_logic") or {}).get("inputs", ()) or ():
        if isinstance(item, Mapping):
            definition = get_feature_definition(str(item.get("dataset")), str(item.get("field")))
            if definition is not None and getattr(definition, "cross_session", False):
                return True
    return False


def _artifact_holding(artifact: Mapping[str, Any], config_params: Mapping[str, Any] | None = None) -> str:
    holding = (artifact.get("parameters") or {}).get("holding") or (config_params or {}).get("holding") or "intraday"
    if holding not in HOLDING_MODES:
        raise VectorbtWorkflowError(f"holding must be one of {HOLDING_MODES}, got {holding!r}")
    return str(holding)


def _closes_window(
    dataset: PreparedVectorbtDataset, instrument: str, index: int, cross_session: bool,
    *, closes: Sequence[float] | None = None, session_starts: Sequence[int] | None = None,
) -> list[float]:
    """Closes visible at bar ``index``; intraday lookbacks reset at the session open unless cross_session.

    ``closes`` / ``session_starts`` let a per-bar caller reuse the already-built full-series values
    instead of rebuilding them for every bar; the result is identical to the default path.
    """
    if closes is None:
        closes = [bar[3] for bar in dataset.ohlcv_by_instrument[instrument]]
    if _is_intraday(dataset) and not cross_session:
        if session_starts is None:
            session_starts = _session_start_indexes(dataset.dates_by_instrument[instrument])
        return list(closes[session_starts[index] : index + 1])
    return list(closes[: index + 1])


def _canonical_frequency(value: Any) -> str:
    return "1d" if value in (None, "", "daily", "1d") else str(value)


def _require_artifact_frequency(dataset: PreparedVectorbtDataset, artifact: Mapping[str, Any]) -> None:
    """SD 6.1: the strategy's declared bar_frequency must equal the prepared dataset frequency (fail closed)."""
    params = artifact.get("parameters")
    declared = _canonical_frequency(params.get("bar_frequency") if isinstance(params, Mapping) else None)
    actual = _canonical_frequency(dataset.data_frequency)
    if declared != actual:
        raise VectorbtWorkflowError(
            f"strategy artifact bar_frequency {declared!r} does not match prepared dataset "
            f"data_frequency {actual!r}; refusing to rebind strategy inputs"
        )


def _non_traded_explainer(market: Mapping[str, Any] | None) -> Callable[[str, str], tuple[list[dict[str, Any]], str]]:
    """``explain(symbol, session) -> (explaining inputs, why none)`` from the governed status carried by the market.

    Only the execution step asks: an input is a TWTAWU suspension record, an all-market page row without a close
    (``non_traded_sessions``) or an official half-open [halt_start, resume_date) window of the corporate-action
    reader (``corporate_action_halts``). A missing, malformed or unknown status explains nothing.
    """
    market = market if isinstance(market, Mapping) else {}
    status = market.get("non_traded_sessions")
    status = status if isinstance(status, Mapping) else {}
    sessions = status.get("sessions") if isinstance(status.get("sessions"), Mapping) else {}
    unknown = status.get("status_unknown") if isinstance(status.get("status_unknown"), Mapping) else {}
    halts = market.get("corporate_action_halts")
    halts = halts if isinstance(halts, Mapping) else {}
    halt_known = halts.get("status") == "known" and isinstance(halts.get("windows"), list)

    def explain(symbol: str, session: str) -> tuple[list[dict[str, Any]], str]:
        found: list[dict[str, Any]] = []
        entry = (sessions.get(session) or {}) if isinstance(sessions.get(session), Mapping) else {}
        listed = entry.get(symbol)
        if isinstance(listed, Mapping):
            for name in listed.get("inputs") or ():
                found.append({"input": name, "ref": str(listed.get("ref") or ""), "session": session})
        if halt_known:
            for window in halts["windows"]:
                if (isinstance(window, Mapping) and window.get("symbol") == symbol
                        and str(window.get("halt_start")) <= session < str(window.get("resume_date"))):
                    found.append({"input": "corporate_action_halt_window", "ref": str(window.get("ref") or ""),
                                  "halt_start": window.get("halt_start"), "resume_date": window.get("resume_date"),
                                  "action_id": window.get("action_id")})
        if found:
            return found, ""
        venue = symbol.rsplit(".", 1)[-1]
        if session in (unknown.get(venue) or ()):
            return [], f"governed non-trading status is unknown for {venue} on {session}"
        if not sessions and not status:
            return [], "no governed non-trading status is attached to the market"
        return [], "the governed status does not list it as non-traded"

    return explain


def _screened_artifact_view_sequence(
    dataset: PreparedVectorbtDataset, artifact: Mapping[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    return _screened_artifact_replay(dataset, artifact)[0]


def _screened_artifact_replay(
    dataset: PreparedVectorbtDataset, artifact: Mapping[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Replay the production screen evaluator with explicit virtual holdings.

    A complete market snapshot is required; parameters.symbols is a legacy
    provisioning identity and does not restrict strategy-owned screens.

    A non-HOLD decision on a session without a bar for that symbol is left unfilled, the virtual position
    unchanged and the decision listed (second result), only when the governed status explains the session
    (same as paper's ``expired_no_price``). Screen eligibility, factors and selection never read that status.
    Any other missing execution bar still refuses.
    """
    from services.registry.candidate_pool import canonical_symbol, replay_screened_views, _market
    from services.registry.strategy_artifact import validate_strategy_artifact

    _require_artifact_frequency(dataset, artifact)
    if _is_intraday(dataset):
        raise VectorbtWorkflowError("screen strategies are daily-only; no intraday screen replay is defined")
    validate_strategy_artifact(artifact)
    try:
        _, symbols = _market(dataset.candidate_pool_market)
        keyed = {canonical_symbol(inst): inst for inst in dataset.instruments}
        if set(keyed) != set(symbols):
            raise ValueError("screen backtest records must cover the complete governed market")
        dates = sorted({d for inst in dataset.instruments for d in dataset.dates_by_instrument.get(inst, ())})
        if not dates:
            raise ValueError("screen backtest requires dated bars")
        by_instrument = {inst: [] for inst in dataset.instruments}
        positions = {s: {"current_direction": "FLAT", "holding_bars": 0} for s in symbols}
        instrument_days = {inst: set(dataset.dates_by_instrument[inst]) for inst in dataset.instruments}
        explain = _non_traded_explainer(dataset.candidate_pool_market)
        unfilled: list[dict[str, Any]] = []
        def roll_holdings(_day: Any) -> None:
            for position in positions.values():
                if position["current_direction"] != "FLAT":
                    position["holding_bars"] += 1

        def record(day: Any, views: dict[str, dict[str, Any]]) -> None:
            for symbol, inst in keyed.items():
                view = views[symbol]
                if day not in instrument_days[inst]:
                    if view["action"] != "HOLD":
                        inputs, why = explain(symbol, str(day)[:10])
                        if not inputs:
                            raise ValueError(f"screen decision for {inst} lacks an execution bar on {day}"
                                             f" and {why}")
                        unfilled.append({
                            "symbol": symbol, "instrument": inst, "session": str(day)[:10],
                            "action": view["action"], "target_direction": view.get("target_direction"),
                            "outcome": "unfilled_non_traded_session", "position_unchanged": dict(positions[symbol]),
                            "explained_by": inputs})
                    continue
                by_instrument[inst].append(view)
                previous = positions[symbol]
                positions[symbol] = {
                    "current_direction": view.get("target_direction", previous["current_direction"]),
                    "holding_bars": view.get("holding_bars", previous["holding_bars"]),
                }

        replay_screened_views(artifact, dataset.candidate_pool_market, dates, positions,
                              before_day=roll_holdings, after_day=record)
        return by_instrument, unfilled
    except (ValueError, TypeError) as exc:
        raise VectorbtWorkflowError(f"screen evaluation failed: {exc}") from exc


def _portfolio_target_sequence(dataset, artifact, gross_budget=100_000.0, fill_convention=FILL_CONVENTION):
    """Paper's bar netting, allocation and expression functions on observed bars.

    Decisions computed from the close of session D fill at the open of D+1 (no usable open: no fill,
    ``no_open_price`` recorded in ``gaps``); the legacy convention fills at the decision close.

    This daily cash-share replay has no invented derivatives. Futures remain
    unavailable unless the recorded candidate input provides them.
    """
    from services.registry.candidate_pool import canonical_symbol
    from services.registry.portfolio_envelope import evaluate_portfolio_bar, required_portfolio_history
    from services.execution.lean_runtime.expression_policy import allocate_targets, decide_for_policy, is_no_trade
    from services.execution.lean_runtime.instrument_candidates import build_candidates

    _require_artifact_frequency(dataset, artifact)
    if _is_intraday(dataset):
        raise VectorbtWorkflowError("target_position_v1 requires daily bar replay")
    calendars = {tuple(dataset.dates_by_instrument[s]) for s in dataset.instruments}
    if len(calendars) != 1:
        raise VectorbtWorkflowError("portfolio target bars must be aligned")
    dates = next(iter(calendars))
    keys = {canonical_symbol(s): s for s in dataset.instruments}
    if len(keys) != len(dataset.instruments) or len(set(dates)) != len(dates):
        raise VectorbtWorkflowError("portfolio target bars contain duplicate aliases or dates")
    if any(not math.isfinite(b[3]) or b[3] <= 0 for bars in dataset.ohlcv_by_instrument.values() for b in bars):
        raise VectorbtWorkflowError("portfolio target marks must be positive and finite")
    from services.execution.lean_runtime.member_virtual_book import _COMMISSION_RATE, _EQUITY_TAX_RATE, _ETF_TAX_RATE
    orders = {inst: [float("nan")] * len(dates) for inst in dataset.instruments}
    gaps = {inst: [] for inst in dataset.instruments}
    bars, positions, cash, returns, previous_equity = [], {}, float(gross_budget), [], float(gross_budget)
    params = artifact["expression_policy"]["parameters"]
    legacy = fill_convention == LEGACY_FILL_CONVENTION
    pending: dict[str, tuple[float, str]] = {}

    def fill(symbol, delta, price, index, decided_on):
        nonlocal cash
        code = symbol.split(".")[0]
        # Taiwan statutory costs at the fill price, same as the cash fill path.
        tax = _ETF_TAX_RATE if code.startswith("00") else _EQUITY_TAX_RATE
        costs = abs(delta) * price * (_COMMISSION_RATE + (tax if delta < 0 else 0))
        positions[symbol] = positions.get(symbol, 0) + delta
        cash -= delta * price + costs
        orders[keys[symbol]][index] = float(delta)

    for index, day in enumerate(dates):
        for symbol, (delta, decided_on) in pending.items():
            open_price = usable_open(dataset.ohlcv_by_instrument[keys[symbol]][index][0])
            if open_price is None:
                gaps[keys[symbol]].append({"decision_date": decided_on, "fill_date": day,
                                           "reason": NO_OPEN_PRICE})
            else:
                fill(symbol, delta, open_price, index, decided_on)
        pending = {}
        snapshots, prices = {}, {}
        for symbol, inst in keys.items():
            features, at = _bar_features_for_index(dataset, inst, index)
            prices[symbol] = float(dataset.ohlcv_by_instrument[inst][index][3])
            snapshots[symbol] = {"closes": [b[3] for b in dataset.ohlcv_by_instrument[inst][:index + 1]],
                "features": features, "event_time": at, "source_ref": dataset.source_dataset_refs[0]}
        if index + 1 < required_portfolio_history(artifact):
            bars.append(None)
            returns.append(0.0)
            continue
        held = []
        for symbol, units in positions.items():
            if units:
                held.append({"underlying": symbol.split(".")[0], "instrument_id": "eq:" + symbol.split(".")[0],
                             "direction": "LONG", "units": units, "notional": units * prices[symbol]})
        gross_used = sum(p["notional"] for p in held)
        budget = {"gross_limit": gross_budget, "gross_used": gross_used, "available_cash": cash}
        book = {"positions": held, "gross_notional": gross_used}
        results = evaluate_portfolio_bar(artifact, snapshots, market=dataset.candidate_pool_market,
                                        held_symbols=[s for s, q in positions.items() if q])
        allocation = allocate_targets({s: r["view"] for s, r in results.items()}, budget, params)
        decisions = {}
        for symbol, result in results.items():
            code = symbol.split(".")[0]
            # Same cash candidate builder and max_units_by_risk as production.
            candidates = build_candidates(code, day[:10], book, budget,
                cash_price=prices[symbol], cash_price_date=day[:10],
                rows_reader=lambda: [])
            view = {**result["view"], "decision_id": f"backtest-{day}-{code}", "underlying": code,
                    "target_notional": allocation["targets"][symbol]}
            outcome = decide_for_policy("target_position_v1", view, candidates, book, budget, params)
            decisions[symbol] = outcome
            if is_no_trade(outcome):
                continue
            if outcome["instrument_id"] != "eq:" + code:
                raise VectorbtWorkflowError("backtest instrument requires recorded derivative inputs")
            delta = outcome["units"] * (1 if outcome["side"] == "buy" else -1)
            if positions.get(symbol, 0) + delta < 0:
                raise VectorbtWorkflowError("target replay would sell without holdings")
            if legacy:
                fill(symbol, delta, prices[symbol], index, day)
            else:
                pending[symbol] = (delta, day)
        equity = cash + sum(q * prices[s] for s, q in positions.items())
        returns.append(equity / previous_equity - 1)
        previous_equity = equity
        bars.append({"allocation": allocation, "results": results, "decisions": decisions,
                     "equity": equity, "book_before": book, "budget": budget})
    return {"bars": bars, "orders": orders, "returns": returns, "gaps": gaps,
            "fill_convention": fill_convention}


def _artifact_action_sequence(
    dataset: PreparedVectorbtDataset, artifact: Mapping[str, Any],
    *, close_actions: dict[str, set[int]] | None = None,
) -> dict[str, list[str | None]]:
    """Per-bar evaluated actions (BUY/SELL/HOLD or None on warmup bars) from the Registry interpreter.

    ``close_actions`` collects the bars whose BUY/SELL closes to FLAT (screened and intraday factor rules).
    """
    _require_artifact_frequency(dataset, artifact)
    from services.registry.portfolio_envelope import uses_target_positions
    if uses_target_positions(artifact):
        replay = _portfolio_target_sequence(dataset, artifact)
        return {inst: [None if bar is None else bar["results"].get(
                    inst.split(".")[0] + (".TWO" if inst.endswith((".TWO", ".TPEX")) else ".TW"),
                    {"view": {"action": "HOLD"}})["view"]["action"] for bar in replay["bars"]]
                for inst in dataset.instruments}
    if "screen" in artifact.get("strategy_logic", {}):
        replayed = _screened_artifact_view_sequence(dataset, artifact)
        if close_actions is not None:
            for inst, views in replayed.items():
                close_actions[inst] = {
                    i for i, v in enumerate(views)
                    if v["action"] in {"BUY", "SELL"} and v.get("target_direction") == "FLAT"}
        return {inst: [v["action"] for v in views] for inst, views in replayed.items()}

    from services.execution.shioaji_adapter import normalize_taiwan_symbol
    from services.registry.factor_rule import (
        FactorRuleValidationError, evaluate_factor_rule_view, required_history_bars,
    )
    from services.registry.strategy_artifact import (
        StrategyArtifactValidationError,
        evaluate_strategy_action,
        validate_strategy_artifact,
    )

    try:
        validate_strategy_artifact(artifact)
    except StrategyArtifactValidationError as exc:
        raise VectorbtWorkflowError(f"strategy artifact validation failed: {exc}") from exc

    parameters = artifact["parameters"]
    if parameters.get("quantity_type") != "SHARES":
        raise VectorbtWorkflowError("canonical backtests support quantity_type SHARES only")

    logic = artifact["strategy_logic"]
    kind = logic["kind"]
    if kind == "close_to_close_momentum":
        start_index = int(parameters[logic["lookback_parameter"]]) - 1
    elif kind == "factor_rule_v1":
        start_index = max(0, required_history_bars(logic, parameters) - 1)
    elif kind == "persona_portfolio_v1":
        from services.registry.portfolio_envelope import required_portfolio_history

        start_index = required_portfolio_history(artifact) - 1
    else:
        raise VectorbtWorkflowError(f"unsupported strategy_logic kind {kind!r}")

    wanted = {normalize_taiwan_symbol(symbol) for symbol in parameters["symbols"]}
    selected: dict[str, str] = {}
    for instrument in dataset.instruments:
        try:
            key = normalize_taiwan_symbol(instrument)
        except ValueError:
            continue
        if key in wanted:
            selected[instrument] = instrument
    covered = {normalize_taiwan_symbol(inst) for inst in selected}
    if covered != wanted:
        raise VectorbtWorkflowError(
            "dataset does not cover the strategy artifact symbols: "
            + ", ".join(sorted(f"{s}:{v}" for s, v in wanted - covered))
        )

    actions_by_inst: dict[str, list[str | None]] = {}
    cross_session = _artifact_cross_session(artifact)
    for instrument in selected:
        closes = [bar[3] for bar in dataset.ohlcv_by_instrument[instrument]]
        actions: list[str | None] = [None] * len(closes)
        evaluated_count = 0
        if close_actions is not None:
            close_actions[instrument] = set()
        session_starts = (
            _session_start_indexes(dataset.dates_by_instrument[instrument]) if _is_intraday(dataset) else None
        )
        replay_features, session_prefix = _prepared_replay_features(dataset, instrument, artifact)
        for index in range(start_index, len(closes)):
            if session_starts is not None and not cross_session and index - session_starts[index] < start_index:
                continue  # lookback window resets at the session open: not enough in-session history yet
            bar_features, decision_time = _bar_features_for_index(
                dataset, instrument, index, replay_features=replay_features,
                session_start=session_starts[index] if session_prefix else 0,
            )
            try:
                if close_actions is not None and _is_intraday(dataset) and kind == "factor_rule_v1":
                    # The existing Registry view exposes post-decision state. Its
                    # BUY/SELL direction alone cannot distinguish entry from close.
                    view = evaluate_factor_rule_view(
                        artifact, _closes_window(
                            dataset, instrument, index, cross_session, closes=closes, session_starts=session_starts),
                        features=bar_features, decision_time=decision_time,
                        symbol=instrument, include_position_state=True,
                    )
                    action = view["action"]
                    if action in {"BUY", "SELL"} and view["target_direction"] == "FLAT":
                        close_actions[instrument].add(index)
                else:
                    action = evaluate_strategy_action(
                        artifact,
                        _closes_window(
                            dataset, instrument, index, cross_session, closes=closes, session_starts=session_starts),
                        features=bar_features,
                        decision_time=decision_time,
                        symbol=instrument,
                    )
            except (StrategyArtifactValidationError, FactorRuleValidationError) as exc:
                msg = str(exc)
                if kind == "factor_rule_v1" and (
                    "requires sufficient" in msg or "no visible observations" in msg
                ):
                    continue
                raise VectorbtWorkflowError(f"strategy artifact evaluation failed: {exc}") from exc
            if action not in {"BUY", "SELL", "HOLD"}:
                raise VectorbtWorkflowError(f"unsupported strategy action {action!r}")
            actions[index] = action
            evaluated_count += 1
        if evaluated_count == 0:
            raise VectorbtWorkflowError(
                f"strategy artifact evaluation produced 0 valid bars for {instrument}"
            )
        actions_by_inst[instrument] = actions
    return actions_by_inst


def _shift_daily_orders_to_next_open(
    decided: Sequence[float], bars: Sequence[Sequence[float]], dates: Sequence[str],
) -> tuple[list[float], list[dict[str, Any]]]:
    """Orders decided from the close of session D, placed at the open of D+1.

    A session without a usable open takes no fill: the order is dropped and the reason is
    recorded (``no_open_price``); the decision close is never substituted.  A decision on the
    last session has no next session and is left unfilled.
    """
    filled = [float("nan")] * len(decided)
    gaps: list[dict[str, Any]] = []
    for index, size in enumerate(decided):
        if math.isnan(size):
            continue
        fill_index = index + 1
        if fill_index >= len(decided):
            continue
        if usable_open(bars[fill_index][0]) is None:
            gaps.append({"decision_date": dates[index], "fill_date": dates[fill_index],
                         "reason": NO_OPEN_PRICE})
            continue
        filled[fill_index] = size
    return filled, gaps


def _artifact_order_sizes(
    dataset: PreparedVectorbtDataset, artifact: Mapping[str, Any], *, gross_budget=100_000.0,
    fill_convention: str = FILL_CONVENTION, gaps: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, list[float]]:
    """Amount orders; zero denotes a target-zero close (intraday and screened next-open), never a zero-size fill."""
    from services.registry.portfolio_envelope import uses_target_positions
    if uses_target_positions(artifact):
        replay = _portfolio_target_sequence(dataset, artifact, gross_budget, fill_convention=fill_convention)
        if gaps is not None:
            gaps.update(replay["gaps"])
        return replay["orders"]
    close_actions: dict[str, set[int]] = {}
    actions_by_inst = _artifact_action_sequence(dataset, artifact, close_actions=close_actions)
    quantity = float(artifact["parameters"]["order_quantity"])
    sizes: dict[str, list[float]] = {}
    if _is_intraday(dataset):
        holding = _artifact_holding(artifact)
        sizes = {
            inst: plan_intraday_orders(dataset.dates_by_instrument[inst], actions, quantity, holding=holding)
            for inst, actions in actions_by_inst.items()
        }
        for inst, indexes in close_actions.items():
            for index in indexes:
                fill_index = index + 1
                if fill_index < len(sizes[inst]) and not math.isnan(sizes[inst][fill_index]):
                    sizes[inst][fill_index] = 0.0
        return sizes
    for instrument, actions in actions_by_inst.items():
        orders = [float("nan")] * len(actions)
        for index, action in enumerate(actions):
            if action == "BUY":
                orders[index] = quantity
            elif action == "SELL":
                orders[index] = -quantity
        if fill_convention == LEGACY_FILL_CONVENTION:
            sizes[instrument] = orders
            continue
        # A FLAT exit settles whatever actually filled; the legacy convention above keeps its recorded sizes.
        for index in close_actions.get(instrument, ()):
            orders[index] = 0.0
        sizes[instrument], found = _shift_daily_orders_to_next_open(
            orders, dataset.ohlcv_by_instrument[instrument], dataset.dates_by_instrument[instrument])
        if gaps is not None:
            gaps[instrument] = found
    return sizes


def run_vectorbt_workflow(
    dataset: Mapping[str, Any],
    *,
    backend: VectorbtBackendProtocol | None = None,
    config: BacktestConfig | None = None,
) -> VectorbtRunResult:
    prepared = GovernedVectorbtInputAdapter().prepare(dataset)
    backtest_config = config or BacktestConfig()
    runner = backend or StubVectorbtBackend()
    backtest_result = runner.run(prepared, backtest_config)
    artifact_bundle = _build_artifact_bundle(prepared, backtest_result, backtest_config)
    registry_entry = _build_registry_entry(prepared, backtest_result, artifact_bundle, backtest_config)
    return VectorbtRunResult(
        prepared_dataset=prepared,
        backtest_result=backtest_result,
        artifact_bundle=artifact_bundle,
        registry_entry=registry_entry,
    )


def build_intraday_replay_dataset(
    store: Any,
    *,
    dataset_id: str,
    strategy_id: str,
    symbols: Sequence[str],
    session_dates: Sequence[str],
    bar_frequency: str,
    availability_ceiling: datetime,
    availability_lag_minutes: int = 0,
    source_strategy_spec_id: str | None = None,
) -> dict[str, Any]:
    """Build a replay dataset from reconciled ``tw_price_1m`` days (K4 loader) or report unavailable.

    ``availability_ceiling`` is the explicit replay clock bound: only bars whose real
    ``bar_availability_ts`` is at or before it are used.  Missing, quarantined, waived or not-yet
    -reconciled data raises :class:`IntradayDataUnavailable`; there is no daily or synthetic fallback.
    """
    from services.research.intraday_bars import IntradayBarsError, InsufficientCleanHistory, load_bars

    if not is_intraday_frequency(bar_frequency):
        raise VectorbtWorkflowError(f"bar_frequency {bar_frequency!r} is not an intraday frequency")
    records: list[dict[str, Any]] = []
    per_symbol: dict[str, int] = {}
    for symbol in sorted(set(symbols)):
        try:
            bars = load_bars(
                store, symbol, session_dates, bar_frequency,
                decision_time=availability_ceiling, availability_lag_minutes=availability_lag_minutes,
            )
        except InsufficientCleanHistory as exc:
            raise IntradayDataUnavailable("insufficient_clean_history", str(exc)) from exc
        except IntradayBarsError as exc:
            raise IntradayDataUnavailable("loader_rejected", str(exc)) from exc
        if not bars:
            raise IntradayDataUnavailable("no_available_bars", f"{symbol} has no bar available by the replay ceiling")
        per_symbol[symbol] = len(bars)
        records.extend(
            {
                "instrument": symbol, "dataset": b.dataset, "bar_start": b.bar_start, "bar_end": b.bar_end,
                "bar_availability_ts": b.bar_availability_ts, "open": b.open, "high": b.high, "low": b.low,
                "close": b.close, "volume": b.volume, "half_bucket": b.half_bucket,
            }
            for b in bars
        )
    snapshot = {
        "source_dataset": "tw_price_1m",
        "derived_dataset": INTRADAY_DATASETS[bar_frequency],
        "reconciled_only": True,
        "sessions": sorted(set(session_dates)),
        "bars_by_symbol": per_symbol,
        "content_sha256": _sha256_json(records),
    }
    return {
        "dataset_id": dataset_id,
        "strategy_id": strategy_id,
        "source_strategy_spec_id": source_strategy_spec_id,
        "source_dataset_refs": ["source-ingest:kbar/tw_price_1m"],
        "data_frequency": bar_frequency,
        "records": records,
        "replay": {
            "label": REPLAY_LABEL,
            "clock": "bar_end",
            "availability_ceiling": availability_ceiling.isoformat(),
            "source_snapshot": snapshot,
        },
    }


def _artifact_view_strength(
    dataset: PreparedVectorbtDataset, artifact: Mapping[str, Any] | None
) -> tuple[float | dict[str, float | None] | None, dict[str, list[float | None]] | None]:
    """Compute view strength series from evaluate_strategy_view for run metadata only (never sizing)."""

    if artifact is None:
        return None, None
    from services.registry.portfolio_envelope import uses_target_positions
    if uses_target_positions(artifact):
        from services.registry.candidate_pool import canonical_symbol
        replay = _portfolio_target_sequence(dataset, artifact)
        by_instrument = {inst: [None if bar is None else bar["results"].get(
            canonical_symbol(inst), {"view": {"strength": 0.0}})["view"]["strength"]
            for bar in replay["bars"]] for inst in dataset.instruments}
        return {inst: seq[-1] for inst, seq in by_instrument.items()}, by_instrument
    if "screen" in artifact.get("strategy_logic", {}):
        views = _screened_artifact_view_sequence(dataset, artifact)
        by_instrument = {inst: [v["strength"] for v in seq] for inst, seq in views.items()}
        return {inst: seq[-1] for inst, seq in by_instrument.items() if seq}, by_instrument
    from services.execution.shioaji_adapter import normalize_taiwan_symbol
    from services.registry.factor_rule import required_history_bars
    from services.registry.strategy_artifact import (
        StrategyArtifactValidationError,
        evaluate_strategy_view,
    )

    parameters = artifact["parameters"]
    logic = artifact["strategy_logic"]
    kind = logic["kind"]
    if kind == "close_to_close_momentum":
        start_index = int(parameters[logic["lookback_parameter"]]) - 1
    elif kind == "factor_rule_v1":
        start_index = max(0, required_history_bars(logic, parameters) - 1)
    elif kind == "persona_portfolio_v1":
        from services.registry.portfolio_envelope import required_portfolio_history

        start_index = required_portfolio_history(artifact) - 1
    else:
        raise VectorbtWorkflowError(f"unsupported strategy_logic kind {kind!r}")

    wanted = {normalize_taiwan_symbol(symbol) for symbol in parameters["symbols"]}
    selected: list[str] = []
    for instrument in dataset.instruments:
        try:
            key = normalize_taiwan_symbol(instrument)
        except ValueError:
            continue
        if key in wanted:
            selected.append(instrument)
    by_instrument: dict[str, list[float | None]] = {}
    terminal: dict[str, float | None] = {}
    cross_session = _artifact_cross_session(artifact)
    for instrument in selected:
        closes = [bar[3] for bar in dataset.ohlcv_by_instrument[instrument]]
        strengths: list[float | None] = [None] * len(closes)
        session_starts = (
            _session_start_indexes(dataset.dates_by_instrument[instrument]) if _is_intraday(dataset) else None
        )
        replay_features, session_prefix = _prepared_replay_features(dataset, instrument, artifact)
        for index in range(start_index, len(closes)):
            if session_starts is not None and not cross_session and index - session_starts[index] < start_index:
                continue
            bar_features, decision_time = _bar_features_for_index(
                dataset, instrument, index, replay_features=replay_features,
                session_start=session_starts[index] if session_prefix else 0,
            )
            try:
                view = evaluate_strategy_view(
                    artifact,
                    _closes_window(
                            dataset, instrument, index, cross_session, closes=closes, session_starts=session_starts),
                    features=bar_features,
                    decision_time=decision_time,
                    symbol=instrument,
                )
            except StrategyArtifactValidationError as exc:
                msg = str(exc)
                if kind == "factor_rule_v1" and (
                    "requires sufficient" in msg or "no visible observations" in msg
                ):
                    continue
                raise VectorbtWorkflowError(
                    f"strategy artifact view evaluation failed: {exc}"
                ) from exc
            strengths[index] = view["strength"]
        by_instrument[instrument] = strengths
        terminal[instrument] = strengths[-1] if strengths else None
    if len(terminal) == 1:
        return next(iter(terminal.values())), by_instrument
    return (terminal or None), (by_instrument or None)


def _artifact_identity(artifact: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Identity (never the model body) of the artifact a backtest actually evaluated."""

    if artifact is None:
        return None
    from services.registry.strategy_artifact import strategy_artifact_checksum

    identity: dict[str, Any] = {
        "artifact_id": artifact["artifact_id"],
        "strategy_id": artifact["strategy_id"],
        "version": artifact["version"],
        "checksum": strategy_artifact_checksum(artifact),
        "strategy_kind": artifact["strategy_logic"]["kind"],
        "parameters": copy.deepcopy(artifact["parameters"]),
    }
    if "expression_policy" in artifact:
        identity["expression_policy"] = copy.deepcopy(artifact["expression_policy"])
    return identity


def _build_artifact_bundle(
    dataset: PreparedVectorbtDataset,
    result: BacktestRunResult,
    config: BacktestConfig,
) -> dict[str, Any]:
    strength_summary, _ = _artifact_view_strength(dataset, config.strategy_artifact)
    screen_evidence = {}
    if config.strategy_artifact and "screen" in config.strategy_artifact["strategy_logic"]:
        sequences, unfilled = _screened_artifact_replay(dataset, config.strategy_artifact)
        snapshots = {v["candidate_pool_digest"]: v["candidate_pool_snapshot"]
                     for seq in sequences.values() for v in seq}
        screen_evidence = {
            "unfilled_decisions": unfilled,
            "candidate_pool_snapshots": list(snapshots.values()),
            "survivorship_limited": any(s["survivorship_limited"] for s in snapshots.values()),
        }
    return {
        **screen_evidence,
        "schema_version": "1.0",
        "artifact_family": "vectorbt_backtest",
        "framework": "vectorbt",
        "framework_version": VECTORBT_VERSION_PIN,
        "created_at": utc_now(),
        "created_by": config.requested_by,
        "dataset_summary": dataset.dataset_summary(),
        "backtest_config": {
            "version": config.version,
            "strategy_params": config.strategy_params,
            "strategy_artifact": _artifact_identity(config.strategy_artifact),
            "strength": strength_summary,
            "init_cash": config.init_cash,
            "fees": config.fees,
            "commission_rate": config.commission_rate,
            "transaction_tax_rate": config.transaction_tax_rate,
            "etf_transaction_tax_rate": config.etf_transaction_tax_rate,
            "apply_taiwan_fill_costs": config.apply_taiwan_fill_costs,
            "requested_by": config.requested_by,
        },
        "per_instrument_metrics": copy.deepcopy(result.per_instrument_metrics),
        "aggregate_metrics": copy.deepcopy(result.aggregate_metrics),
        **(
            {
                "evidence_mode": REPLAY_LABEL,
                "replay": copy.deepcopy(dataset.replay),
                "not_live_or_paper_evidence": True,
            }
            if _is_intraday(dataset)
            else {}
        ),
        "governance": {
            "required_ohlcv_fields": list(REQUIRED_OHLCV_FIELDS),
            "direct_live_influence": False,
            "output_type": "backtest_result",
            "lean_consumption": "scoring_only_not_direct_action",
            "notes": list(result.notes),
        },
        "registry_hints": {
            "artifact_type": "backtest_result",
            "artifact_state": "draft",
            "deployment_stage": "none",
            "source_dataset_refs": list(dataset.source_dataset_refs),
        },
    }


def _build_registry_entry(
    dataset: PreparedVectorbtDataset,
    result: BacktestRunResult,
    artifact_bundle: Mapping[str, Any],
    config: BacktestConfig,
) -> dict[str, Any]:
    strength_summary, view_strength_by_instrument = _artifact_view_strength(
        dataset, config.strategy_artifact
    )
    storage_path = config.storage_path_template.format(
        strategy_id=dataset.strategy_id,
        version=config.version,
    )
    lineage: dict[str, Any] = {
        "source_run_ids": [result.run_id],
        "source_dataset_refs": list(dataset.source_dataset_refs),
    }
    if dataset.source_strategy_spec_id:
        lineage["source_strategy_spec_id"] = dataset.source_strategy_spec_id

    return {
        "registry_id": f"vbt-backtest-{dataset.strategy_id}-{config.version}",
        "artifact_type": "backtest_result",
        "strategy_id": dataset.strategy_id,
        "version": config.version,
        "artifact_state": "draft",
        "deployment_summary": {"current_stage": "none"},
        "created_at": artifact_bundle["created_at"],
        "lineage": lineage,
        "storage_ref": {
            "backend": config.storage_backend,
            "path": storage_path,
        },
        "checksum": f"sha256:{_sha256_json(artifact_bundle)}",
        "producer_run_id": result.run_id,
        "aggregate_metrics": copy.deepcopy(result.aggregate_metrics),
        "metadata": {
            "framework": "vectorbt",
            "framework_version": VECTORBT_VERSION_PIN,
            "backtest_backend": result.backend,
            "strategy": (
                config.strategy_artifact["strategy_logic"]["kind"]
                if config.strategy_artifact is not None
                else "ma_crossover"
            ),
            "strategy_params": config.strategy_params,
            "strategy_artifact": _artifact_identity(config.strategy_artifact),
            "strength": strength_summary,
            "view_strength_by_instrument": view_strength_by_instrument,
            "num_instruments": dataset.num_instruments,
            "total_bars": dataset.total_bars,
            "data_frequency": dataset.data_frequency,
            **(
                {
                    "evidence_mode": REPLAY_LABEL,
                    "live_or_paper_evidence": False,
                    "source_snapshot": copy.deepcopy((dataset.replay or {}).get("source_snapshot")),
                }
                if _is_intraday(dataset)
                else {}
            ),
        },
        "approved_at": None,
        "approver": None,
        "rollback_target": None,
    }


def _slice_prepared_dataset_by_sessions(
    dataset: PreparedVectorbtDataset,
    first_session: str,
    end_session: str | None,
    suffix: str,
) -> PreparedVectorbtDataset:
    """Slice onto the governed sessions ``[first_session, end_session)`` (``None``: to the end).

    Every instrument keeps every actual bar dated inside the window; unlike a position-index slice,
    unequal bar counts cannot move one instrument's window off the shared calendar.
    """
    from bisect import bisect_left

    bounds: dict[str, tuple[int, int]] = {}
    for inst in dataset.instruments:
        days = [str(d)[:10] for d in (dataset.dates_by_instrument.get(inst) or ())]
        bounds[inst] = (bisect_left(days, first_session),
                        len(days) if end_session is None else bisect_left(days, end_session))
    return _slice_prepared_dataset(dataset, 0, 0, suffix, bounds=bounds)


def _slice_prepared_dataset(
    dataset: PreparedVectorbtDataset,
    start_idx: int,
    end_idx: int,
    suffix: str,
    *,
    bounds: Mapping[str, tuple[int, int]] | None = None,
) -> PreparedVectorbtDataset:
    """Slice a PreparedVectorbtDataset onto bar range ``[start_idx, end_idx)`` (or per-instrument ``bounds``)."""
    bars_per_inst: dict[str, int] = {}
    ohlcv_by_inst: dict[str, tuple[tuple[float, float, float, float, float], ...]] = {}
    dates_by_inst: dict[str, tuple[str, ...]] = {}
    clock_by_inst: dict[str, tuple[str, ...]] = {}
    avail_by_inst: dict[str, tuple[str, ...]] = {}
    features_by_inst: dict[str, dict[str, Any]] = {}

    for inst in dataset.instruments:
        if bounds is not None:
            start_idx, end_idx = bounds[inst]
        full_bars = dataset.ohlcv_by_instrument[inst]
        total_len = len(full_bars)
        sliced_bars = full_bars[start_idx:end_idx]
        bars_per_inst[inst] = len(sliced_bars)
        ohlcv_by_inst[inst] = sliced_bars
        full_dates = dataset.dates_by_instrument.get(inst) or ()
        dates_by_inst[inst] = full_dates[start_idx:end_idx] if full_dates else ()
        full_clock = (getattr(dataset, "decision_clock_by_instrument", None) or {}).get(inst) or ()
        clock_by_inst[inst] = full_clock[start_idx:end_idx] if full_clock else ()
        full_avail = (getattr(dataset, "real_availability_by_instrument", None) or {}).get(inst) or ()
        avail_by_inst[inst] = full_avail[start_idx:end_idx] if full_avail else ()

        inst_features: dict[str, Any] = {
            "open": [b[0] for b in sliced_bars],
            "high": [b[1] for b in sliced_bars],
            "low": [b[2] for b in sliced_bars],
            "close": [b[3] for b in sliced_bars],
            "volume": [b[4] for b in sliced_bars],
        }
        raw_inst_features = dataset.features_by_instrument.get(inst) or {}
        for fk, fv in raw_inst_features.items():
            if fk in {"open", "high", "low", "close", "volume"}:
                continue
            inst_features[fk] = _slice_aligned_feature(fv, total_len, start_idx, end_idx)
        features_by_inst[inst] = inst_features

    return PreparedVectorbtDataset(
        dataset_id=f"{dataset.dataset_id}:{suffix}",
        strategy_id=dataset.strategy_id,
        source_dataset_refs=dataset.source_dataset_refs,
        source_strategy_spec_id=dataset.source_strategy_spec_id,
        instruments=dataset.instruments,
        bars_per_instrument=bars_per_inst,
        ohlcv_by_instrument=ohlcv_by_inst,
        data_frequency=dataset.data_frequency,
        num_instruments=dataset.num_instruments,
        total_bars=sum(bars_per_inst.values()),
        dates_by_instrument=dates_by_inst,
        features_by_instrument=features_by_inst,
        candidate_pool_market=copy.deepcopy(getattr(dataset, "candidate_pool_market", None)),
        decision_clock_by_instrument=clock_by_inst,
        replay=copy.deepcopy(getattr(dataset, "replay", None)),
        real_availability_by_instrument=avail_by_inst,
    )


def _collect_inputs(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, Mapping):
        inp = node.get("input")
        if isinstance(inp, str) and inp.strip():
            found.add(inp.strip())
        for val in node.values():
            found |= _collect_inputs(val)
    elif isinstance(node, (list, tuple)):
        for item in node:
            found |= _collect_inputs(item)
    return found


def _measure_pit_history(
    dataset: Mapping[str, Any],
    strategy_artifact: Mapping[str, Any],
) -> tuple[int, int, dict[str, Any]]:
    """Measure point-in-time history length (calendar days and bars) across candidate inputs."""
    from datetime import date as _date, timedelta
    from services.execution.shioaji_adapter import normalize_taiwan_symbol

    parameters = strategy_artifact.get("parameters") or {}
    screened = "screen" in (strategy_artifact.get("strategy_logic") or {})
    market_symbols = ((dataset.get("candidate_pool_market") or {}).get("symbols") or {})
    wanted = {normalize_taiwan_symbol(s) for s in (market_symbols if screened else parameters.get("symbols", []))}
    records = dataset.get("records") or []
    dates_by_symbol: dict[str, list[str]] = {}
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        inst = str(rec.get("instrument") or "").strip()
        dt_str = str(rec.get("date") or "").strip()
        if not inst or not dt_str:
            continue
        try:
            norm = normalize_taiwan_symbol(inst)
        except ValueError:
            continue
        if norm in wanted:
            dates_by_symbol.setdefault(norm[0], []).append(dt_str[:10])

    per_symbol_span: dict[str, dict[str, Any]] = {}
    if screened and {native for native, _ in wanted} - dates_by_symbol.keys():
        return 0, 0, {"per_symbol": {}, "features": {}, "missing_market_symbols": True}
    min_calendar_days: int | None = None
    min_bars: int | None = None
    for code, raw_dates in dates_by_symbol.items():
        sorted_dates = sorted(raw_dates)
        bars = len(sorted_dates)
        if len(sorted_dates) >= 2:
            d0 = _date.fromisoformat(sorted_dates[0])
            d1 = _date.fromisoformat(sorted_dates[-1])
            cal_days = (d1 - d0).days
        else:
            cal_days = 0
        per_symbol_span[code] = {
            "bars": bars,
            "calendar_days": cal_days,
            "start_date": sorted_dates[0] if sorted_dates else None,
            "end_date": sorted_dates[-1] if sorted_dates else None,
        }
        min_calendar_days = cal_days if min_calendar_days is None else min(min_calendar_days, cal_days)
        min_bars = bars if min_bars is None else min(min_bars, bars)

    if min_calendar_days is None or min_bars is None:
        return 0, 0, {"per_symbol": per_symbol_span, "features": {}}

    # Check explicit dataset-level history depth overrides if provided
    explicit_days = dataset.get("pit_history_days") or dataset.get("history_days")
    if isinstance(explicit_days, (int, float)) and not isinstance(explicit_days, bool):
        min_calendar_days = min(min_calendar_days, int(explicit_days))
    explicit_years = dataset.get("pit_history_years") or dataset.get("history_years")
    if isinstance(explicit_years, (int, float)) and not isinstance(explicit_years, bool):
        min_calendar_days = min(min_calendar_days, int(round(float(explicit_years) * 365)))

    # For factor_rule_v1, resolve the real ref graph (signal/entry/exit/strength/filters)
    # to declared inputs and measure the PIT history of every required feature.
    feature_spans: dict[str, dict[str, Any]] = {}
    logic = strategy_artifact.get("strategy_logic") or {}
    if logic.get("kind") == "factor_rule_v1":
        from services.registry.factor_rule import (
            BUILT_IN_PRICE_VOLUME_FIELDS,
            PRICE_VOLUME_DATASETS,
            _FIELD_OWNER,
            _lookup_raw_feature,
            get_feature_definition,
            collect_expression_refs_and_params,
        )

        referenced: set[str] = set()
        roots: list[Any] = [logic.get("signal"), logic.get("strength")]
        for flt in logic.get("filters") or []:
            roots.append(flt)
        for step in (logic.get("screen") or {}).get("steps", []):
            roots.append(step.get("expression"))
            group_input = (step.get("group_by") or {}).get("industry_input")
            if group_input:
                roots.append({"ref": group_input})
        for section in ("entry", "exit"):
            cfg = logic.get(section)
            if isinstance(cfg, Mapping):
                roots.extend(cfg.values())
        for root in roots:
            if isinstance(root, Mapping):
                refs, _ = collect_expression_refs_and_params(root)
                referenced |= refs
        declared = {
            str(item.get("name")): item
            for item in logic.get("inputs") or []
            if isinstance(item, Mapping)
        }
        price_fields = set(BUILT_IN_PRICE_VOLUME_FIELDS) | {"open", "high", "low", "close", "volume"}
        bar_only_record_keys = price_fields | {
            "TradeValue", "trade_value", "TradeVolume", "trade_volume", "traded_value",
            "date", "instrument", "available_time", "event_time", "features",
        }
        raw_features = dataset.get("features_by_instrument") or dataset.get("features") or {}
        if screened:
            raw_features = {s: p.get("features", {}) for s, p in market_symbols.items()}

        def _present(value: Any) -> bool:
            if value is None:
                return False
            if isinstance(value, float) and math.isnan(value):
                return False
            return True

        def _day(value: Any) -> _date | None:
            text = str(value or "").strip()[:10]
            if len(text) != 10:
                return None
            try:
                return _date.fromisoformat(text)
            except ValueError:
                return None

        def _obs_stamp(obs: Any, lag_days: int) -> tuple[bool, _date | None]:
            """Return (non-null, effective availability day).

            Effective availability = max(available_time, event_time + lag).
            """
            if isinstance(obs, Mapping):
                event = _day(obs.get("event_time") or obs.get("date") or obs.get("as_of"))
                avail = _day(obs.get("available_time"))
                ok = _present(obs["value"]) if "value" in obs else True
            elif isinstance(obs, (list, tuple)) and len(obs) == 2:
                event, avail, ok = None, _day(obs[0]), _present(obs[1])
            else:
                event, avail, ok = None, None, _present(obs)
            if event is not None:
                lagged = event + timedelta(days=max(0, lag_days))
                if avail is None or lagged > avail:
                    avail = lagged
            return ok, avail

        def _span(stamps: list[str]) -> int:
            days = sorted(d for d in (_day(x) for x in stamps) if d is not None)
            return (days[-1] - days[0]).days if len(days) >= 2 else 0

        def _usable(avail_days: list[_date], decisions: list[str]) -> tuple[int, int]:
            """(usable decision bars, calendar span) from first effective availability."""
            if not avail_days:
                return 0, 0
            first_avail = min(avail_days)
            usable = [d for d in (_day(x) for x in decisions) if d is not None and d >= first_avail]
            if len(usable) < 2:
                return len(usable), 0
            return len(usable), (max(usable) - min(usable)).days

        def _norm_key(key: Any) -> str | None:
            try:
                return normalize_taiwan_symbol(str(key))[0]
            except (ValueError, TypeError, IndexError):
                return None

        from services.registry.candidate_pool import (
            FINANCE_NOT_APPLICABLE_FIELDS,
            GATE_MARKET_FUNDAMENTAL_DATASETS,
        )

        wanted_codes = {w[0] for w in wanted}
        universe = (dataset.get("candidate_pool_market") or {}).get("fundamental_universe") or {}
        non_filers = {_norm_key(s) for s in universe.get("non_filers", ())}
        finance = {_norm_key(s) for s in universe.get("finance", ())}
        inst_maps: dict[str, Mapping[str, Any]] = {}
        global_map: dict[str, Any] = {}
        if isinstance(raw_features, Mapping):
            for k, v in raw_features.items():
                code = _norm_key(k) if isinstance(v, Mapping) else None
                if code is not None and (code in dates_by_symbol or code in wanted_codes):
                    inst_maps[code] = v
                else:
                    global_map[str(k)] = v

        def _measure_symbol(
            code: str, name: str, ds: str, fld: str, lag_days: int
        ) -> tuple[int, int | None, bool, int | None] | None:
            """Usable PIT coverage of one input for one instrument; None when absent.

            Returns (visible observations, calendar days, bar_aligned, usable decision bars).
            """
            decisions = dates_by_symbol.get(code, [])
            last_decision = _day(max(decisions)) if decisions else None
            series = None
            if code in inst_maps:
                series = _lookup_raw_feature(inst_maps[code], name=name, dataset=ds, field=fld)
            if series is None and global_map:
                series = _lookup_raw_feature(global_map, name=name, dataset=ds, field=fld)
            if isinstance(series, Sequence) and not isinstance(series, (str, bytes)):
                pairs = [_obs_stamp(o, lag_days) for o in series]
                good = [ts for ok, ts in pairs if ok]
                if good:
                    stamps = [ts for ts in good if ts is not None]
                    if not stamps:
                        # Undated values: only usable when index-aligned to the decision bars;
                        # then measure the dates of the finite non-null values. Otherwise
                        # fail closed rather than inheriting the price history.
                        ordered = sorted(decisions)
                        if len(series) != len(ordered):
                            return len(good), 0, True, 0
                        nn_days = sorted(
                            d
                            for (ok, _ts), dstr in zip(pairs, ordered)
                            if ok and (d := _day(dstr)) is not None
                        )
                        if len(nn_days) < 2:
                            return len(nn_days), 0, True, len(nn_days)
                        return len(nn_days), (nn_days[-1] - nn_days[0]).days, True, len(nn_days)
                    visible = [t for t in stamps if last_decision is None or t <= last_decision]
                    bars, days = _usable(visible, decisions)
                    return len(visible), days, False, bars
            # Fall back to non-null per-record values for this instrument.
            stamps_s: list[str] = []
            for rec in records:
                if not isinstance(rec, Mapping) or _norm_key(rec.get("instrument")) != code:
                    continue
                feats = rec.get("features") if isinstance(rec.get("features"), Mapping) else {}
                if ds in PRICE_VOLUME_DATASETS or (ds == "TWSE_Normalized" and name == fld and fld in price_fields):
                    has_val = any(_present(rec.get(k)) or _present(feats.get(k)) for k in {name, fld})
                else:
                    feats_val = _lookup_raw_feature(feats, name=name, dataset=ds, field=fld)
                    has_val = (
                        _present(feats_val)
                        or _present(rec.get(f"{ds}.{fld}"))
                        or _present(rec.get(f"{ds}:{fld}"))
                        or (
                            name not in bar_only_record_keys
                            and _FIELD_OWNER.get(name, ds) == ds
                            and _present(rec.get(name))
                        )
                    )
                if has_val:
                    stamps_s.append(str(rec.get("date") or "").strip()[:10])
            if stamps_s:
                dated = [t for t in stamps_s if len(t) == 10]
                return len(stamps_s), (_span(dated) if dated else 0), True, None
            return None

        for ref in sorted(referenced - {"signal"}):
            item = declared.get(ref)
            if item is None:
                if ref in price_fields:
                    continue
                feature_spans[ref] = {"observations": 0, "calendar_days": 0, "missing": True}
                min_calendar_days = 0
                min_bars = 0
                continue
            name, ds, fld = str(item.get("name")), str(item.get("dataset")), str(item.get("field"))
            if (ds in PRICE_VOLUME_DATASETS or (ds == "TWSE_Normalized" and name == fld)) and fld in price_fields:
                continue
            lag_days = int(item.get("availability_lag_days") or 0)
            cat_def = get_feature_definition(ds, fld)
            if cat_def is not None:
                lag_days = max(lag_days, cat_def.min_availability_lag_days)
            worst_bars: int | None = None
            per_inst: dict[str, Any] = {}
            missing_codes: list[str] = []
            worst_n: int | None = None
            worst_days: int | None = None
            bar_aligned = False
            required_codes = wanted_codes - non_filers if ds in GATE_MARKET_FUNDAMENTAL_DATASETS else wanted_codes
            if (ds, fld) in FINANCE_NOT_APPLICABLE_FIELDS:
                required_codes = required_codes - finance
            for code in sorted(required_codes):
                res = _measure_symbol(code, name, ds, fld, lag_days)
                if res is None:
                    missing_codes.append(code)
                    per_inst[code] = {"observations": 0, "calendar_days": 0, "missing": True}
                    continue
                n, d, aligned, ubars = res
                bar_aligned = bar_aligned or aligned
                per_inst[code] = {"observations": n, "calendar_days": d, "usable_bars": ubars}
                if ubars is not None:
                    worst_bars = ubars if worst_bars is None else min(worst_bars, ubars)
                worst_n = n if worst_n is None else min(worst_n, n)
                if d is not None:
                    worst_days = d if worst_days is None else min(worst_days, d)
            if missing_codes or worst_n is None:
                feature_spans[ref] = {
                    "observations": 0,
                    "calendar_days": 0,
                    "missing": True,
                    "missing_instruments": missing_codes,
                    "per_instrument": per_inst,
                }
                min_calendar_days = 0
                min_bars = 0
                continue
            feature_spans[ref] = {
                "observations": worst_n,
                "calendar_days": worst_days if worst_days is not None else min_calendar_days,
                "per_instrument": per_inst,
            }
            if worst_days is not None:
                min_calendar_days = min(min_calendar_days, worst_days)
            if worst_days is None or bar_aligned:
                min_bars = min(min_bars, worst_n)
            if worst_bars is not None:
                min_bars = min(min_bars, worst_bars)

    return (
        int(min_calendar_days),
        int(min_bars),
        {"per_symbol": per_symbol_span, "features": feature_spans},
    )


def _compute_buy_and_hold_benchmark(
    dataset: PreparedVectorbtDataset,
    instruments: Sequence[str],
    config: BacktestConfig,
) -> dict[str, Any] | None:
    """Compute buy-and-hold benchmark metrics on ``dataset`` with commission and sell tax."""
    if not instruments:
        return None
    per_inst: dict[str, dict[str, float]] = {}
    for inst in instruments:
        if inst not in dataset.ohlcv_by_instrument:
            continue
        bars = dataset.ohlcv_by_instrument[inst]
        if len(bars) < 2:
            continue
        closes = [float(b[3]) for b in bars]
        comm_rate = float(config.commission_rate)
        tax_rate = _instrument_tax_rate(inst, config)
        entry_cost_factor = 1.0 - comm_rate
        exit_cost_factor = 1.0 - (comm_rate + tax_rate)
        shares = (config.init_cash * entry_cost_factor) / closes[0] if closes[0] > 0 else 0.0
        equity_curve = [shares * c for c in closes[:-1]] + [
            shares * closes[-1] * exit_cost_factor
        ]
        total_return = (equity_curve[-1] - config.init_cash) / config.init_cash
        daily_rets: list[float] = []
        for idx in range(1, len(equity_curve)):
            prev = equity_curve[idx - 1]
            if prev > 0:
                daily_rets.append((equity_curve[idx] - prev) / prev)
        mean_ret = sum(daily_rets) / len(daily_rets) if daily_rets else 0.0
        var_ret = (
            sum((r - mean_ret) ** 2 for r in daily_rets) / (len(daily_rets) - 1)
            if len(daily_rets) > 1
            else 0.0
        )
        std_ret = math.sqrt(var_ret)
        sharpe = (mean_ret / std_ret) * math.sqrt(float(bars_per_year(dataset.data_frequency))) if std_ret > 1e-12 else 0.0
        peak = equity_curve[0] if equity_curve else config.init_cash
        max_dd = 0.0
        for val in equity_curve:
            if val > peak:
                peak = val
            dd = (peak - val) / peak if peak > 0 else 0.0
            if dd > max_dd:
                max_dd = dd
        per_inst[inst] = {
            "total_return": round(total_return, 6),
            "sharpe_ratio": round(sharpe, 6),
            "max_drawdown": round(max_dd, 6),
            "commission_rate": round(comm_rate, 6),
            "transaction_tax_rate": round(tax_rate, 6),
        }
    if not per_inst:
        return None
    rets = [m["total_return"] for m in per_inst.values()]
    sharpes = [m["sharpe_ratio"] for m in per_inst.values()]
    dds = [m["max_drawdown"] for m in per_inst.values()]
    return {
        "instruments": list(per_inst.keys()),
        "total_return": round(sum(rets) / len(rets), 6),
        "sharpe_ratio": round(sum(sharpes) / len(sharpes), 6),
        "max_drawdown": round(max(dds), 6),
        "per_instrument": per_inst,
    }


def _summarize_window_result(
    window_dataset: PreparedVectorbtDataset,
    result: BacktestRunResult,
    *,
    window_fraction: float,
) -> dict[str, Any]:
    """Build a structured metrics summary for an IS, OOS, or walk-forward window."""
    agg = result.aggregate_metrics
    first_inst = next(iter(result.per_instrument_metrics.keys()), None)
    dates = (
        window_dataset.dates_by_instrument.get(first_inst, ())
        if first_inst is not None
        else ()
    )
    sharpe = float(agg.get("mean_sharpe_ratio", 0.0))
    summary: dict[str, Any] = {
        "run_id": result.run_id,
        "start_date": dates[0] if dates else None,
        "end_date": dates[-1] if dates else None,
        "num_bars": len(dates) if dates else 0,
        "window_fraction": round(float(window_fraction), 4),
        "sharpe_ratio": round(sharpe, 6) if math.isfinite(sharpe) else sharpe,
        "total_return": round(float(agg.get("mean_total_return", 0.0)), 6),
        "max_drawdown": round(abs(float(agg.get("mean_max_drawdown", 0.0))), 6),
        "trade_count": int(agg.get("total_trades", 0)),
        "round_trips": int(agg.get("total_round_trips", 0)),
        "total_commission_paid": round(float(agg.get("total_commission_paid", 0.0)), 6),
        "total_transaction_tax_paid": round(
            float(agg.get("total_transaction_tax_paid", 0.0)), 6
        ),
        "total_fees_paid": round(float(agg.get("total_fees_paid", 0.0)), 6),
        "per_instrument_metrics": copy.deepcopy(result.per_instrument_metrics),
    }
    if "sharpe_instruments_defined" in agg:
        summary["sharpe_instruments_defined"] = int(agg["sharpe_instruments_defined"])
    if isinstance(agg.get("sharpe_instruments_excluded"), Mapping):
        summary["sharpe_instruments_excluded"] = {
            str(k): int(v) for k, v in agg["sharpe_instruments_excluded"].items()
        }
    if agg.get("sharpe_undefined_reason") is not None:
        summary["sharpe_undefined_reason"] = str(agg["sharpe_undefined_reason"])
    return summary


def run_replication_backtest_protocol(
    dataset: Mapping[str, Any],
    strategy_artifact: Mapping[str, Any],
    *,
    config: BacktestConfig | None = None,
    in_sample_fraction: float = 0.70,
    walk_forward_folds: int = 3,
    min_pit_history_days: int = MIN_PIT_HISTORY_CALENDAR_DAYS,
    min_pit_history_bars: int = MIN_PIT_HISTORY_TRADING_DAYS,
    mandate_max_drawdown: float = 0.25,
    min_oos_round_trips: int = 20,
    run_id: str | None = None,
    backend: VectorbtBackendProtocol | None = None,
) -> dict[str, Any]:
    """The §10 protocol; see ``_run_replication_backtest_protocol``.

    One call is one evaluation: its full, in-sample, out-of-sample and fold replays of the same
    screened artifact share the screen's position-independent work, released on return.
    """
    from services.registry.candidate_pool import screen_reuse_scope

    with screen_reuse_scope():
        return _run_replication_backtest_protocol(
            dataset, strategy_artifact, config=config, in_sample_fraction=in_sample_fraction,
            walk_forward_folds=walk_forward_folds, min_pit_history_days=min_pit_history_days,
            min_pit_history_bars=min_pit_history_bars, mandate_max_drawdown=mandate_max_drawdown,
            min_oos_round_trips=min_oos_round_trips, run_id=run_id, backend=backend)


def _run_replication_backtest_protocol(
    dataset: Mapping[str, Any],
    strategy_artifact: Mapping[str, Any],
    *,
    config: BacktestConfig | None = None,
    in_sample_fraction: float = 0.70,
    walk_forward_folds: int = 3,
    min_pit_history_days: int = MIN_PIT_HISTORY_CALENDAR_DAYS,
    min_pit_history_bars: int = MIN_PIT_HISTORY_TRADING_DAYS,
    mandate_max_drawdown: float = 0.25,
    min_oos_round_trips: int = 20,
    run_id: str | None = None,
    backend: VectorbtBackendProtocol | None = None,
) -> dict[str, Any]:
    """Run the §10 real Taiwan backtest protocol (70% IS, 30% OOS, 3 WF folds, statutory costs, benchmarks).

    If the candidate's inputs have less than 2 years of point-in-time history,
    returns ``status = 'insufficient_history'`` without raising or admitting.
    """
    from services.execution.shioaji_adapter import normalize_taiwan_symbol
    from services.registry.strategy_artifact import (
        StrategyArtifactValidationError,
        validate_strategy_artifact,
    )

    try:
        validate_strategy_artifact(strategy_artifact)
    except StrategyArtifactValidationError as exc:
        raise VectorbtWorkflowError(f"strategy artifact validation failed: {exc}") from exc

    market = str((strategy_artifact.get("parameters") or {}).get("market") or "TW").strip().upper()
    if market != "TW":
        raise VectorbtWorkflowError(
            f"replication backtest protocol requires governed Taiwan market ('TW'); got {market!r}"
        )

    screened = "screen" in strategy_artifact["strategy_logic"]
    if screened:
        from services.registry.candidate_pool import _market

        try:
            pool_market, _ = _market(dataset.get("candidate_pool_market"))
        except ValueError as exc:
            raise VectorbtWorkflowError(str(exc)) from exc
        if not (pool_market.get("includes_delisted") is True and pool_market.get("includes_suspended") is True):
            return {
                "status": "survivorship_limited", "survivorship_limited": True,
                "reason": "screen history does not attest delisted and suspended symbol coverage",
                "strategy_artifact": _artifact_identity(strategy_artifact),
                "source_dataset_refs": list(pool_market["source_refs"]),
            }

    pit_days, pit_bars, history_details = _measure_pit_history(dataset, strategy_artifact)
    history_sufficient = pit_days >= min_pit_history_days and pit_bars >= min_pit_history_bars
    history_check = {
        "sufficient": history_sufficient,
        "calendar_days": pit_days,
        "trading_days": pit_bars,
        "required_calendar_days": min_pit_history_days,
        "required_trading_days": min_pit_history_bars,
        "details": history_details,
    }
    if not history_sufficient:
        ih_run_id = run_id or "bt-insufficient-history"
        return {
            "status": INSUFFICIENT_HISTORY_STATUS,
            "backtest_run_id": ih_run_id,
            "artifact_ref": f"vectorbt://backtest-runs/{ih_run_id}",
            "backend": PRIMARY_BACKEND,
            "framework": "vectorbt",
            "framework_version": VECTORBT_VERSION_PIN,
            "market": "TW",
            "governed_data": True,
            "dataset_id": str(dataset.get("dataset_id") or ""),
            "source_dataset_refs": list(dataset.get("source_dataset_refs") or []),
            "strategy_artifact": _artifact_identity(strategy_artifact),
            "pit_history_days": pit_days,
            "pit_history_bars": pit_bars,
            "required_pit_history_days": min_pit_history_days,
            "required_pit_history_bars": min_pit_history_bars,
            "history_details": history_details,
            "history_check": history_check,
            "reason": (
                f"Candidate inputs have insufficient point-in-time history: "
                f"{pit_days} calendar days ({pit_bars} bars) < required 2 years "
                f"({min_pit_history_days} calendar days / {min_pit_history_bars} bars)."
            ),
        }

    prepared = GovernedVectorbtInputAdapter().prepare(dataset)
    base_cfg = config or BacktestConfig(strategy_artifact=dict(strategy_artifact))
    bt_config = BacktestConfig(
        version=base_cfg.version,
        requested_by=base_cfg.requested_by,
        strategy_params=dict(strategy_artifact.get("parameters") or {}),
        strategy_artifact=dict(strategy_artifact),
        init_cash=base_cfg.init_cash,
        fees=base_cfg.commission_rate,
        commission_rate=base_cfg.commission_rate,
        transaction_tax_rate=base_cfg.transaction_tax_rate,
        etf_transaction_tax_rate=base_cfg.etf_transaction_tax_rate,
        apply_taiwan_fill_costs=True,
        fill_convention=base_cfg.fill_convention,
        storage_backend=base_cfg.storage_backend,
        storage_path_template=base_cfg.storage_path_template,
    )

    wanted_norm = {
        normalize_taiwan_symbol(s)
        for s in (pool_market["symbols"] if screened else (strategy_artifact.get("parameters") or {}).get("symbols", []))
    }
    target_instruments = [
        inst
        for inst in prepared.instruments
        if normalize_taiwan_symbol(inst) in wanted_norm
    ]
    benchmark_0050_instruments = [
        inst
        for inst in prepared.instruments
        if inst.split(".")[0].strip() == "0050"
    ]

    if screened:
        # One governed calendar for every instrument: cut IS/OOS and fold boundaries at session dates, never at
        # per-instrument bar positions (which drop a present bar of an instrument that has fewer bars).
        calendar = sorted({str(d)[:10] for inst in target_instruments for d in prepared.dates_by_instrument[inst]}
                          | {str(d)[:10] for d in pool_market["trading_sessions"]})
        total_len = len(calendar)
        split_idx = int(total_len * in_sample_fraction)
        def cut(position: int) -> str | None:
            return calendar[position] if position < total_len else None

        is_dataset = _slice_prepared_dataset_by_sessions(prepared, calendar[0], cut(split_idx), "in_sample")
        oos_dataset = _slice_prepared_dataset_by_sessions(prepared, cut(split_idx) or "9999", None, "out_of_sample")
        fold_datasets = []
        for k in range(walk_forward_folds):
            f_start = (k * split_idx) // walk_forward_folds
            f_end = ((k + 1) * split_idx) // walk_forward_folds
            fold_datasets.append(_slice_prepared_dataset_by_sessions(
                prepared, calendar[f_start], cut(f_end), f"wf_fold_{k + 1}"))
    else:
        total_len = min(prepared.bars_per_instrument[inst] for inst in target_instruments)
        split_idx = int(total_len * in_sample_fraction)
        is_dataset = _slice_prepared_dataset(prepared, 0, split_idx, "in_sample")
        oos_dataset = _slice_prepared_dataset(prepared, split_idx, total_len, "out_of_sample")

        fold_datasets = []
        for k in range(walk_forward_folds):
            f_start = (k * split_idx) // walk_forward_folds
            f_end = ((k + 1) * split_idx) // walk_forward_folds
            fold_datasets.append(
                _slice_prepared_dataset(prepared, f_start, f_end, f"wf_fold_{k + 1}")
            )

    prev_env = os.environ.get("PANTHEON_VECTORBT_BACKEND")
    os.environ["PANTHEON_VECTORBT_BACKEND"] = "real"
    try:
        runner = backend or VectorbtBackend()
        full_workflow = run_vectorbt_workflow(dataset, backend=runner, config=bt_config)
        is_result = runner.run(is_dataset, bt_config)
        oos_result = runner.run(oos_dataset, bt_config)
        wf_results = [runner.run(f_ds, bt_config) for f_ds in fold_datasets]
    finally:
        if prev_env is None:
            os.environ.pop("PANTHEON_VECTORBT_BACKEND", None)
        else:
            os.environ["PANTHEON_VECTORBT_BACKEND"] = prev_env

    is_summary = _summarize_window_result(
        is_dataset, is_result, window_fraction=in_sample_fraction
    )
    oos_summary = _summarize_window_result(
        oos_dataset, oos_result, window_fraction=round(1.0 - in_sample_fraction, 4)
    )
    wf_summaries: list[dict[str, Any]] = []
    for idx, (f_ds, f_res) in enumerate(zip(fold_datasets, wf_results), start=1):
        fold_summary = _summarize_window_result(
            f_ds, f_res, window_fraction=round(in_sample_fraction / walk_forward_folds, 4)
        )
        fold_summary["fold_index"] = idx
        wf_summaries.append(fold_summary)

    wf_sharpes = [float(f["sharpe_ratio"]) for f in wf_summaries]
    wf_consistent_sign = (
        len(wf_sharpes) == walk_forward_folds
        and all(math.isfinite(s) and s != 0.0 for s in wf_sharpes)
        and (all(s > 0.0 for s in wf_sharpes) or all(s < 0.0 for s in wf_sharpes))
    )
    wf_all_positive = len(wf_sharpes) == walk_forward_folds and all(
        math.isfinite(s) and s > 0.0 for s in wf_sharpes
    )

    bh_same_symbols = _compute_buy_and_hold_benchmark(
        oos_dataset, target_instruments, bt_config
    )
    bh_0050 = _compute_buy_and_hold_benchmark(
        oos_dataset, benchmark_0050_instruments, bt_config
    )

    backtest_run_id = run_id or full_workflow.backtest_result.run_id
    artifact_ref = f"vectorbt://backtest-runs/{backtest_run_id}"
    full_agg = full_workflow.backtest_result.aggregate_metrics
    cost_payload = {
        "applied_on_every_fill": True,
        "commission_rate": round(float(bt_config.commission_rate), 6),
        "transaction_tax_rate": round(float(bt_config.transaction_tax_rate), 6),
        "equity_transaction_tax_rate": round(float(bt_config.transaction_tax_rate), 6),
        "etf_transaction_tax_rate": round(float(bt_config.etf_transaction_tax_rate), 6),
        "in_sample_commission_paid": is_summary["total_commission_paid"],
        "in_sample_transaction_tax_paid": is_summary["total_transaction_tax_paid"],
        "in_sample_total_fees_paid": is_summary["total_fees_paid"],
        "out_of_sample_commission_paid": oos_summary["total_commission_paid"],
        "out_of_sample_transaction_tax_paid": oos_summary["total_transaction_tax_paid"],
        "out_of_sample_total_fees_paid": oos_summary["total_fees_paid"],
        "total_commission_paid": round(
            float(full_agg.get("total_commission_paid", 0.0)), 6
        ),
        "total_transaction_tax_paid": round(
            float(full_agg.get("total_transaction_tax_paid", 0.0)), 6
        ),
        "total_fees_paid": round(float(full_agg.get("total_fees_paid", 0.0)), 6),
        "rate_citations": copy.deepcopy(TAIWAN_COST_RATE_CITATIONS),
        "citations": copy.deepcopy(TAIWAN_COST_RATE_CITATIONS),
    }

    return {
        "status": "completed",
        "backtest_run_id": backtest_run_id,
        "artifact_ref": artifact_ref,
        "registry_id": full_workflow.registry_entry["registry_id"],
        "backend": full_workflow.backtest_result.backend,
        "framework": "vectorbt",
        "framework_version": VECTORBT_VERSION_PIN,
        "market": "TW",
        "governed_data": True,
        "fill_convention": bt_config.fill_convention,
        "dataset_id": prepared.dataset_id,
        "source_dataset_refs": list(prepared.source_dataset_refs),
        "strategy_artifact": _artifact_identity(strategy_artifact),
        "pit_history_days": pit_days,
        "pit_history_bars": pit_bars,
        "required_pit_history_days": min_pit_history_days,
        "required_pit_history_bars": min_pit_history_bars,
        "history_details": history_details,
        "history_check": history_check,
        "window_protocol": {
            "in_sample_fraction": round(in_sample_fraction, 4),
            "out_of_sample_fraction": round(1.0 - in_sample_fraction, 4),
            "walk_forward_folds": walk_forward_folds,
        },
        "protocol": {
            "in_sample_ratio": round(in_sample_fraction, 4),
            "out_of_sample_ratio": round(1.0 - in_sample_fraction, 4),
            "walk_forward_folds": walk_forward_folds,
            "mandate_max_drawdown": mandate_max_drawdown,
            "min_oos_round_trips": min_oos_round_trips,
        },
        "in_sample": is_summary,
        "out_of_sample": oos_summary,
        "walk_forward_folds": wf_summaries,
        "walk_forward": {
            "folds": wf_summaries,
            "consistent_sign": wf_consistent_sign,
            "all_positive": wf_all_positive,
        },
        "walk_forward_consistent_sign": wf_consistent_sign,
        "walk_forward_all_positive": wf_all_positive,
        "costs": cost_payload,
        "transaction_costs": copy.deepcopy(cost_payload),
        "benchmarks": {
            "buy_and_hold_same_symbols": bh_same_symbols,
            "benchmark_0050": bh_0050,
            "tw_0050": bh_0050,
        },
        "artifact_bundle": full_workflow.artifact_bundle,
        "unfilled_decisions": list((full_workflow.artifact_bundle or {}).get("unfilled_decisions") or []),
        "registry_entry": full_workflow.registry_entry,
    }


def build_canonical_tw_strategy_artifact(
    *,
    strategy_id: str = "strat-tw-replication-001",
    artifact_id: str | None = None,
    version: str = "1.0.0",
    symbols: Sequence[str] = ("2330.TW",),
    lookback_bars: int = 2,
    momentum_threshold: float = 0.0,
    order_quantity: int = 10,
    source_strategy_spec_id: str | None = None,
    source_run_ids: Sequence[str] = ("replication-bootstrap-run-001",),
) -> dict[str, Any]:
    """Build a schema-valid canonical Taiwan StrategyArtifact for replication evaluation."""
    from services.execution.shioaji_adapter import normalize_taiwan_symbol

    tw_symbols: list[str] = []
    for raw_sym in symbols:
        try:
            code, suffix = normalize_taiwan_symbol(raw_sym)
            tw_symbols.append(f"{code}.{'TWO' if suffix in ('TPEX', 'OTC') else 'TW'}")
        except ValueError:
            tw_symbols.append("2330.TW")
    if not tw_symbols:
        tw_symbols = ["2330.TW"]

    resolved_artifact_id = artifact_id or f"artifact-tw-{strategy_id}-{version.replace('.', '-')}"
    lineage: dict[str, Any] = {
        "source_run_ids": list(source_run_ids),
    }
    if source_strategy_spec_id:
        lineage["source_strategy_spec_id"] = source_strategy_spec_id

    return {
        "artifact_id": resolved_artifact_id,
        "strategy_id": strategy_id,
        "version": version,
        "artifact_schema_version": "1.0",
        "lineage": lineage,
        "algorithm_ref": {
            "path": "services/registry/strategy_artifact.py",
            "commit": "1cfaf933fbcc119605a455ebea483d54d2521ebb",
            "engine": "lean",
            "entrypoint": "services.registry.strategy_artifact:evaluate_strategy_action",
            "repository": "ajoe734/pantheon",
            "signal_interface": "services.execution.lean_runtime.paper_signal_producer:Strategy",
            "logic_interpreter": "services.registry.strategy_artifact:evaluate_strategy_action",
            "signal_schema_version": "1.0",
        },
        "strategy_logic": {
            "kind": "close_to_close_momentum",
            "positive_action": "BUY",
            "non_positive_action": "SELL",
            "lookback_parameter": "lookback_bars",
            "threshold_parameter": "momentum_threshold",
        },
        "parameters": {
            "market": "TW",
            "symbols": tw_symbols,
            "data_source": "source-ingest:twse/daily-bars",
            "bar_frequency": "1d",
            "lookback_bars": int(lookback_bars),
            "quantity_type": "SHARES",
            "order_quantity": int(order_quantity),
            "momentum_threshold": float(momentum_threshold),
            "zero_momentum_action": "SELL",
        },
        "provenance_refs": ["task:REPLICATION-GATE-REAL-BACKTEST-20261110"],
        "mutation_surface": {
            "controls": [
                {
                    "parameter_key": "lookback_bars",
                    "value_type": "integer",
                    "current_value": int(lookback_bars),
                    "allowed_range": {"min": 2, "max": 60},
                    "step": 1,
                },
                {
                    "parameter_key": "momentum_threshold",
                    "value_type": "number",
                    "current_value": float(momentum_threshold),
                    "allowed_range": {"min": 0.0, "max": 0.05},
                    "step": 0.001,
                },
            ],
            "immutable_parameters": [
                "symbols",
                "bar_frequency",
                "data_source",
                "order_quantity",
                "quantity_type",
                "zero_momentum_action",
                "market",
            ],
        },
    }


def build_governed_tw_replication_dataset(
    *,
    dataset_id: str = "dataset:tw-governed-daily-v1",
    strategy_id: str = "strat-tw-replication-001",
    source_dataset_refs: Sequence[str] = ("dataset:twse-daily-ohlcv-v1",),
    source_strategy_spec_id: str | None = None,
    symbols: Sequence[str] = ("2330.TWSE",),
    num_bars: int = 760,
    trading_days: int | None = None,
    start_date_iso: str = "2023-01-01",
    up_jump: float = 0.048,
    down_drop: float = -0.046,
    oos_invert: bool = False,
    negative_oos: bool = False,
    series_profile: str = "next_open",
) -> dict[str, Any]:
    """Build a deterministic governed Taiwan OHLCV dataset (with 0050 benchmark) for replication backtests.

    ``series_profile`` fixes WHEN the big steps of the synthetic cycle occur relative to the momentum
    decisions.  ``"decision_close"`` is the original series whose jumps coincide with the decision bar
    (an edge that exists only when a decision is filled at the close of its own bar); it is kept so the
    re-baseline run can reproduce the old recorded proofs.  ``"next_open"`` (default) times the jumps two
    sessions after the confirming decisions, so an edge survives the D-close decision / D+1-open fill
    convention.  The gate verdict on either series is computed by the unchanged gate.
    """
    from datetime import date as _date, timedelta as _timedelta
    from services.execution.shioaji_adapter import normalize_taiwan_symbol

    effective_bars = int(trading_days) if trading_days is not None else int(num_bars)
    invert_oos = bool(oos_invert or negative_oos)
    start_dt = _date.fromisoformat(start_date_iso)
    split_idx = int(effective_bars * 0.70)
    # 8-bar balanced cycle: 4 BUY steps (+0.2%, +0.2%, +0.2%, +up_jump) and
    # 4 SELL steps (-0.1%, -0.1%, -0.1%, down_drop) so net position resets to 0 every 8 bars.
    if series_profile not in ("next_open", "decision_close"):
        raise VectorbtWorkflowError(f"unknown series_profile {series_profile!r}")
    if series_profile == "decision_close":
        is_cycle = [0.002, 0.002, 0.002, float(up_jump), -0.001, -0.001, -0.001, float(down_drop)]
        oos_cycle = (
            [0.002, 0.002, 0.002, -abs(float(up_jump)), -0.001, -0.001, -0.001, abs(float(down_drop))]
            if invert_oos
            else is_cycle
        )
    else:
        is_cycle = [0.002, 0.002, 0.002, 0.0, -0.001, float(up_jump), float(down_drop), 0.0]
        oos_cycle = (
            [0.002, 0.002, 0.002, 0.0, -0.001, -abs(float(up_jump)), abs(float(down_drop)), 0.0]
            if invert_oos
            else is_cycle
        )

    inst_list: list[str] = []
    for s in symbols:
        try:
            code, suffix = normalize_taiwan_symbol(s)
            inst_name = f"{code}.{'TPEX' if suffix == 'OTC' else 'TWSE'}"
        except ValueError:
            inst_name = "2330.TWSE"
        if inst_name not in inst_list:
            inst_list.append(inst_name)
    if not any(inst.startswith("0050.") for inst in inst_list):
        inst_list.append("0050.TWSE")

    records: list[dict[str, Any]] = []
    for inst in inst_list:
        is_etf = inst.startswith("0050.")
        price = 150.0 if is_etf else 500.0
        for i in range(effective_bars):
            if i > 0:
                if is_etf:
                    # 0050 mild oscillation with near-zero drift
                    step = 0.0015 if (i % 2 == 0) else -0.00148
                else:
                    cycle = oos_cycle if i >= split_idx else is_cycle
                    step = cycle[i % len(cycle)]
                price = max(10.0, round(price * (1.0 + step), 4))
            dt_str = (start_dt + _timedelta(days=i)).isoformat()
            records.append(
                {
                    "instrument": inst,
                    "date": dt_str,
                    "open": round(price * 0.999, 4),
                    "high": round(price * 1.003, 4),
                    "low": round(price * 0.997, 4),
                    "close": round(price, 4),
                    "volume": 2_000_000 + (i % 20) * 10_000,
                }
            )

    payload: dict[str, Any] = {
        "dataset_id": dataset_id,
        "strategy_id": strategy_id,
        "source_dataset_refs": list(source_dataset_refs),
        "data_frequency": "daily",
        "records": records,
    }
    if source_strategy_spec_id:
        payload["source_strategy_spec_id"] = source_strategy_spec_id
    return payload


# --- Governed Persona Backtest & Reproducibility Protocol (PERSONA-TOOL-P2-C-20261201) ---

GOVERNED_BACKTEST_ABS_TOL = 1e-9
GOVERNED_BACKTEST_REL_TOL = 1e-7
ALLOWED_GOVERNED_BACKTEST_ASSET_CLASSES = frozenset({"equity", "etf", "tw_equity", "tw_etf"})
ALLOWED_GOVERNED_BACKTEST_MARKETS = frozenset({"TW", "TWSE", "TPEX", "TAIWAN"})
_FORBIDDEN_SAMPLE_DATASET_TOKENS = (
    "sample",
    "fixture",
    "stub",
    "smoke",
    "demo",
    "strategy_dataset_sample",
    "pricing_dataset_sample",
)


class GovernedBacktestRefusal(VectorbtWorkflowError):
    """Fail-closed refusal for governed persona backtests with a machine-readable reason."""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = str(reason or "governed_backtest_refused").strip()
        super().__init__(message or self.reason)


def _has_forbidden_sample_token(value: str) -> bool:
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", str(value or "").lower()) if tok]
    if not tokens:
        return False
    token_set = set(tokens)
    joined = "_".join(tokens)
    return any(
        marker in token_set or marker in joined
        for marker in _FORBIDDEN_SAMPLE_DATASET_TOKENS
    )


def _canonicalize_for_digest(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return round(value, 12)
    if isinstance(value, Mapping):
        return {str(k): _canonicalize_for_digest(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [_canonicalize_for_digest(v) for v in value]
    return str(value)


def _sha256_canonical_prefixed(value: Any) -> str:
    encoded = json.dumps(
        _canonicalize_for_digest(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _vectorbt_code_digest() -> str:
    from pathlib import Path

    adapter_bytes = Path(__file__).read_bytes()
    return "sha256:" + hashlib.sha256(adapter_bytes).hexdigest()


def _vectorbt_runtime_versions() -> dict[str, str]:
    import platform

    versions: dict[str, str] = {"python": platform.python_version()}
    for mod_name in ("numpy", "pandas", "vectorbt"):
        try:
            mod = __import__(mod_name)
            versions[mod_name] = str(getattr(mod, "__version__", "unknown"))
        except Exception:  # noqa: BLE001
            versions[mod_name] = "unavailable"
    return versions


def _sanitize_json_numbers(value: Any) -> Any:
    """Convert non-finite floats (NaN/Inf) to None so outputs are strict RFC-8259 JSON across HTTP readback."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {k: _sanitize_json_numbers(v) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [_sanitize_json_numbers(v) for v in value]
    return value


def _deterministic_window_metrics(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Strip ephemeral run_id from a window summary for deterministic digesting."""
    cleaned = copy.deepcopy(dict(summary))
    cleaned.pop("run_id", None)
    return _sanitize_json_numbers(cleaned)


def run_governed_persona_backtest(
    dataset: Mapping[str, Any],
    *,
    research_mode: str = "exploratory",
    strategy_params: Mapping[str, Any] | None = None,
    strategy_artifact: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    dataset_manifest_digest: str | None = None,
    as_of: str | None = None,
    asset_class: str = "equity",
    market: str = "TW",
    in_sample_fraction: float = 0.70,
    init_cash: float = 100_000.0,
    commission_rate: float = TAIWAN_BROKER_COMMISSION_RATE,
    transaction_tax_rate: float = TAIWAN_EQUITY_TRANSACTION_TAX_RATE,
    etf_transaction_tax_rate: float = TAIWAN_ETF_TRANSACTION_TAX_RATE,
    fill_convention: str = FILL_CONVENTION,
    seed: int = 0,
    requested_by: str = "persona-research",
    backend: VectorbtBackendProtocol | None = None,
    strict_governed: bool = True,
) -> dict[str, Any]:
    """Run a reproducible real vectorbt backtest with prespecified OOS, cost, fill, and replay rules.

    Fail-closed invariants:
    - Refuses StubVectorbtBackend and requires PANTHEON_VECTORBT_BACKEND=real.
    - Refuses sample/fixture/demo dataset IDs and source_dataset_refs in strict governed mode.
    - Enforces Taiwan equity/ETF asset and market scope.
    - Enforces next-open fill convention and statutory Taiwan transaction costs.
    - Emits deterministic input_digest, result_digest, code_digest, env_digest independent of run_id/clock.
    - Keeps artifact_state='draft', deployment_stage='none', direct_live_influence=False.
    """
    clean_mode = str(research_mode or "").strip().lower()
    if clean_mode not in {"exploratory", "formal_experiment"}:
        raise GovernedBacktestRefusal(
            "invalid_research_mode",
            f"research_mode must be 'exploratory' or 'formal_experiment', got {research_mode!r}",
        )

    if isinstance(backend, StubVectorbtBackend):
        raise GovernedBacktestRefusal(
            "stub_worker_forbidden",
            "StubVectorbtBackend is forbidden for governed persona backtests",
        )
    if os.environ.get("PANTHEON_VECTORBT_BACKEND", "stub").strip().lower() != "real":
        raise GovernedBacktestRefusal(
            "activation_deferred",
            "real vectorbt backend is not enabled (PANTHEON_VECTORBT_BACKEND!=real)",
        )

    clean_asset = str(asset_class or "").strip().lower()
    if clean_asset not in ALLOWED_GOVERNED_BACKTEST_ASSET_CLASSES:
        raise GovernedBacktestRefusal(
            "asset_scope_denied",
            f"asset_class {asset_class!r} is outside governed backtest scope {sorted(ALLOWED_GOVERNED_BACKTEST_ASSET_CLASSES)}",
        )
    clean_market = str(market or "").strip().upper()
    if clean_market not in ALLOWED_GOVERNED_BACKTEST_MARKETS:
        raise GovernedBacktestRefusal(
            "market_scope_denied",
            f"market {market!r} is outside governed backtest scope {sorted(ALLOWED_GOVERNED_BACKTEST_MARKETS)}",
        )

    if fill_convention != FILL_CONVENTION:
        raise GovernedBacktestRefusal(
            "unsupported_fill_convention",
            f"governed backtest requires fill_convention={FILL_CONVENTION!r}, got {fill_convention!r}",
        )
    if not (0.50 <= float(in_sample_fraction) <= 0.85):
        raise GovernedBacktestRefusal(
            "invalid_oos_split",
            f"in_sample_fraction must be within [0.50, 0.85], got {in_sample_fraction!r}",
        )
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise GovernedBacktestRefusal("invalid_seed", "seed must be a non-negative integer")

    if not isinstance(dataset, Mapping):
        raise GovernedBacktestRefusal("invalid_dataset", "dataset must be a JSON object")

    prepared = GovernedVectorbtInputAdapter().prepare(dataset)
    if strict_governed:
        if _has_forbidden_sample_token(prepared.dataset_id):
            raise GovernedBacktestRefusal(
                "sample_dataset_forbidden",
                f"sample/fixture dataset_id {prepared.dataset_id!r} is forbidden in governed backtests",
            )
        for ref in prepared.source_dataset_refs:
            if _has_forbidden_sample_token(ref):
                raise GovernedBacktestRefusal(
                    "sample_dataset_forbidden",
                    f"sample/fixture source_dataset_ref {ref!r} is forbidden in governed backtests",
                )
        clean_snapshot = str(snapshot_id or dataset.get("snapshot_id") or "").strip()
        clean_manifest_digest = str(
            dataset_manifest_digest or dataset.get("dataset_manifest_digest") or ""
        ).strip()
        if not clean_snapshot and not clean_manifest_digest:
            raise GovernedBacktestRefusal(
                "governed_snapshot_required",
                "governed backtest requires snapshot_id or dataset_manifest_digest from the Source/Research owner",
            )
        if clean_snapshot and _has_forbidden_sample_token(clean_snapshot):
            raise GovernedBacktestRefusal(
                "sample_dataset_forbidden",
                f"sample/fixture snapshot_id {clean_snapshot!r} is forbidden in governed backtests",
            )
    else:
        clean_snapshot = str(snapshot_id or dataset.get("snapshot_id") or "").strip()
        clean_manifest_digest = str(
            dataset_manifest_digest or dataset.get("dataset_manifest_digest") or ""
        ).strip()

    min_len = min(prepared.bars_per_instrument.values())
    # IS/OOS split is a SESSION boundary on the shared calendar, not a per-instrument bar index:
    # unequal bar counts must not move one instrument's OOS window onto another's IS sessions.
    calendar = sorted({
        str(d)[:10]
        for inst in prepared.instruments
        for d in (prepared.dates_by_instrument.get(inst) or ())
    })
    if calendar and all(prepared.dates_by_instrument.get(inst) for inst in prepared.instruments):
        split_session = calendar[min(len(calendar) - 1, int(len(calendar) * float(in_sample_fraction)))]
        is_dataset = _slice_prepared_dataset_by_sessions(prepared, calendar[0], split_session, "in_sample")
        oos_dataset = _slice_prepared_dataset_by_sessions(prepared, split_session, None, "out_of_sample")
        split_idx = min(is_dataset.bars_per_instrument.values())
        oos_bars = min(oos_dataset.bars_per_instrument.values())
    else:
        split_idx = int(min_len * float(in_sample_fraction))
        oos_bars = min_len - split_idx
        is_dataset = _slice_prepared_dataset(prepared, 0, split_idx, "in_sample")
        oos_dataset = _slice_prepared_dataset(prepared, split_idx, min_len, "out_of_sample")
    if split_idx < 10 or oos_bars < 5:
        raise GovernedBacktestRefusal(
            "insufficient_oos_bars",
            f"governed OOS protocol requires >=10 IS bars and >=5 OOS bars; got IS={split_idx}, OOS={oos_bars}",
        )

    eff_params = dict(strategy_params or {"short_window": 5, "long_window": 20})
    if strategy_artifact is None:
        short_w = int(eff_params.get("short_window", 5))
        long_w = int(eff_params.get("long_window", 20))
        if short_w < 2 or long_w <= short_w or long_w >= split_idx:
            raise GovernedBacktestRefusal(
                "invalid_strategy_params",
                f"short_window ({short_w}) < long_window ({long_w}) < IS bars ({split_idx}) required",
            )
        eff_params = {"short_window": short_w, "long_window": long_w}

    bt_config = BacktestConfig(
        version="1.0.0",
        requested_by=str(requested_by or "persona-research"),
        strategy_params=eff_params,
        strategy_artifact=dict(strategy_artifact) if isinstance(strategy_artifact, Mapping) else None,
        init_cash=float(init_cash),
        fees=float(commission_rate),
        commission_rate=float(commission_rate),
        transaction_tax_rate=float(transaction_tax_rate),
        etf_transaction_tax_rate=float(etf_transaction_tax_rate),
        apply_taiwan_fill_costs=True,
        fill_convention=FILL_CONVENTION,
    )

    runner = backend or VectorbtBackend()
    full_workflow = run_vectorbt_workflow(dataset, backend=runner, config=bt_config)
    if full_workflow.backtest_result.backend != PRIMARY_BACKEND:
        raise GovernedBacktestRefusal(
            "stub_worker_forbidden",
            f"governed backtest requires real backend {PRIMARY_BACKEND!r}, got {full_workflow.backtest_result.backend!r}",
        )
    is_result = runner.run(is_dataset, bt_config)
    oos_result = runner.run(oos_dataset, bt_config)
    if is_result.backend != PRIMARY_BACKEND or oos_result.backend != PRIMARY_BACKEND:
        raise GovernedBacktestRefusal(
            "stub_worker_forbidden",
            "IS/OOS slices must execute on the real vectorbt backend",
        )

    is_summary = _sanitize_json_numbers(
        _summarize_window_result(is_dataset, is_result, window_fraction=float(in_sample_fraction))
    )
    oos_summary = _sanitize_json_numbers(
        _summarize_window_result(
            oos_dataset, oos_result, window_fraction=round(1.0 - float(in_sample_fraction), 4)
        )
    )

    canonical_input = {
        "dataset_id": prepared.dataset_id,
        "strategy_id": prepared.strategy_id,
        "source_dataset_refs": list(prepared.source_dataset_refs),
        "snapshot_id": clean_snapshot or None,
        "dataset_manifest_digest": clean_manifest_digest or None,
        "as_of": str(as_of or dataset.get("as_of") or "").strip() or None,
        "asset_class": clean_asset,
        "market": clean_market,
        "data_frequency": prepared.data_frequency,
        "instruments": list(prepared.instruments),
        "dates_by_instrument": {k: list(v) for k, v in sorted(prepared.dates_by_instrument.items())},
        "ohlcv_by_instrument": {
            k: [list(bar) for bar in v] for k, v in sorted(prepared.ohlcv_by_instrument.items())
        },
        "strategy_params": eff_params,
        "strategy_artifact_id": (
            str(strategy_artifact.get("artifact_id") or "") if isinstance(strategy_artifact, Mapping) else None
        ),
        "protocol": {
            "in_sample_fraction": round(float(in_sample_fraction), 4),
            "out_of_sample_fraction": round(1.0 - float(in_sample_fraction), 4),
            "fill_convention": FILL_CONVENTION,
            "init_cash": float(init_cash),
            "commission_rate": round(float(commission_rate), 6),
            "transaction_tax_rate": round(float(transaction_tax_rate), 6),
            "etf_transaction_tax_rate": round(float(etf_transaction_tax_rate), 6),
            "apply_taiwan_fill_costs": True,
            "seed": seed,
        },
    }
    input_digest = _sha256_canonical_prefixed(canonical_input)
    deterministic_results = {
        "backend": PRIMARY_BACKEND,
        "framework": "vectorbt",
        "framework_version": VECTORBT_VERSION_PIN,
        "full": _sanitize_json_numbers(
            {
                "aggregate_metrics": copy.deepcopy(full_workflow.backtest_result.aggregate_metrics),
                "per_instrument_metrics": copy.deepcopy(full_workflow.backtest_result.per_instrument_metrics),
            }
        ),
        "in_sample": _deterministic_window_metrics(is_summary),
        "out_of_sample": _deterministic_window_metrics(oos_summary),
    }
    result_digest = _sha256_canonical_prefixed(deterministic_results)
    versions = _vectorbt_runtime_versions()
    code_digest = _vectorbt_code_digest()
    env_digest = _sha256_canonical_prefixed(versions)
    backtest_run_id = full_workflow.backtest_result.run_id

    return {
        "status": "completed",
        "backtest_run_id": backtest_run_id,
        "registry_id": full_workflow.registry_entry["registry_id"],
        "artifact_ref": f"vectorbt://backtest-runs/{backtest_run_id}",
        "research_mode": clean_mode,
        "formal_experiment_allowed": clean_mode == "formal_experiment",
        "worker": "vectorbt",
        "backend": PRIMARY_BACKEND,
        "real_backend": True,
        "stub": False,
        "framework": "vectorbt",
        "framework_version": VECTORBT_VERSION_PIN,
        "asset_class": clean_asset,
        "market": clean_market,
        "dataset_id": prepared.dataset_id,
        "strategy_id": prepared.strategy_id,
        "source_dataset_refs": list(prepared.source_dataset_refs),
        "snapshot_id": clean_snapshot or None,
        "dataset_manifest_digest": clean_manifest_digest or None,
        "as_of": str(as_of or dataset.get("as_of") or "").strip() or None,
        "seed": seed,
        "protocol": {
            "in_sample_fraction": round(float(in_sample_fraction), 4),
            "out_of_sample_fraction": round(1.0 - float(in_sample_fraction), 4),
            "fill_convention": FILL_CONVENTION,
            "fill_rule": "next_open",
            "cost_model": "taiwan_statutory_fill_costs",
            "commission_rate": round(float(commission_rate), 6),
            "equity_transaction_tax_rate": round(float(transaction_tax_rate), 6),
            "etf_transaction_tax_rate": round(float(etf_transaction_tax_rate), 6),
            "rate_citations": copy.deepcopy(TAIWAN_COST_RATE_CITATIONS),
            "replay_tolerance": {
                "abs_tol": GOVERNED_BACKTEST_ABS_TOL,
                "rel_tol": GOVERNED_BACKTEST_REL_TOL,
            },
        },
        "full": deterministic_results["full"],
        "in_sample": is_summary,
        "out_of_sample": oos_summary,
        "input_digest": input_digest,
        "result_digest": result_digest,
        "code_digest": code_digest,
        "env_digest": env_digest,
        "versions": versions,
        "artifact_family": "vectorbt_backtest",
        "artifact_state": "draft",
        "deployment_stage": "none",
        "governance": {
            "direct_live_influence": False,
            "lean_consumption": "scoring_only_not_direct_action",
            "write_boundary": "research_plane_only",
            "mutates_strategy_approval": False,
            "mutates_paper_pool": False,
            "mutates_runtime_binding": False,
            "mutates_orders": False,
        },
        "artifact_bundle": full_workflow.artifact_bundle,
        "registry_entry": full_workflow.registry_entry,
    }


def _collect_numeric_leaves(value: Any, prefix: str = "") -> dict[str, float]:
    leaves: dict[str, float] = {}
    if isinstance(value, bool) or value is None:
        return leaves
    if isinstance(value, (int, float)):
        leaves[prefix] = float(value)
        return leaves
    if isinstance(value, Mapping):
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            if str(k) in {"run_id", "backtest_run_id", "registry_id"}:
                continue
            child = f"{prefix}.{k}" if prefix else str(k)
            leaves.update(_collect_numeric_leaves(v, child))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for idx, item in enumerate(value):
            leaves.update(_collect_numeric_leaves(item, f"{prefix}[{idx}]"))
    return leaves


def verify_backtest_reproducibility(
    primary: Mapping[str, Any],
    replay: Mapping[str, Any],
    *,
    abs_tol: float = GOVERNED_BACKTEST_ABS_TOL,
    rel_tol: float = GOVERNED_BACKTEST_REL_TOL,
) -> dict[str, Any]:
    """Verify two real governed vectorbt backtest runs reproduce within prespecified tolerances."""
    for label, run in (("primary", primary), ("replay", replay)):
        if not isinstance(run, Mapping):
            raise GovernedBacktestRefusal("invalid_replay_payload", f"{label} must be an object")
        if run.get("real_backend") is not True or run.get("stub") is not False:
            raise GovernedBacktestRefusal(
                "stub_worker_forbidden",
                f"{label} run is not a verified real non-stub vectorbt execution",
            )
    if str(primary.get("input_digest") or "") != str(replay.get("input_digest") or ""):
        raise GovernedBacktestRefusal(
            "replay_input_mismatch",
            "replay input_digest differs from primary governed backtest",
        )
    exact_digest = bool(
        str(primary.get("result_digest") or "").startswith("sha256:")
        and primary.get("result_digest") == replay.get("result_digest")
    )
    primary_nums = _collect_numeric_leaves(
        {
            "full": primary.get("full"),
            "in_sample": primary.get("in_sample"),
            "out_of_sample": primary.get("out_of_sample"),
        }
    )
    replay_nums = _collect_numeric_leaves(
        {
            "full": replay.get("full"),
            "in_sample": replay.get("in_sample"),
            "out_of_sample": replay.get("out_of_sample"),
        }
    )
    if set(primary_nums.keys()) != set(replay_nums.keys()):
        raise GovernedBacktestRefusal(
            "reproducibility_mismatch",
            "numeric metric key sets differ between primary and replay backtests",
        )
    max_abs_diff = 0.0
    mismatches: list[str] = []
    for key in sorted(primary_nums.keys()):
        a, b = primary_nums[key], replay_nums[key]
        if math.isnan(a) and math.isnan(b):
            continue
        if not (math.isfinite(a) and math.isfinite(b)):
            if a != b:
                mismatches.append(f"{key}: {a!r} != {b!r}")
            continue
        diff = abs(a - b)
        max_abs_diff = max(max_abs_diff, diff)
        if not math.isclose(a, b, rel_tol=rel_tol, abs_tol=abs_tol):
            mismatches.append(f"{key}: |{a} - {b}| = {diff}")
    within_tol = not mismatches
    if not (exact_digest and within_tol):
        raise GovernedBacktestRefusal(
            "reproducibility_mismatch",
            f"backtest replay failed reproducibility check: exact_digest={exact_digest}, mismatches={mismatches[:5]}",
        )
    return {
        "verified": True,
        "exact_digest_match": exact_digest,
        "within_tolerance": within_tol,
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "max_abs_diff": max_abs_diff,
        "compared_metrics": len(primary_nums),
        "input_digest": primary.get("input_digest"),
        "result_digest": primary.get("result_digest"),
        "code_digest": primary.get("code_digest"),
        "primary_run_id": primary.get("backtest_run_id"),
        "replay_run_id": replay.get("backtest_run_id"),
    }
