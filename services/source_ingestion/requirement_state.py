"""Append-only restart truth for authoritative persona source requirements.

The store deliberately persists only a digest of the desired persona state and
the resulting requirement-to-connector bindings.  Raw persona documents,
credentials, and connector configuration payloads do not belong in this log.

Every non-blank JSONL record is checksummed independently.  Loading is strict:
one malformed historical record makes the complete log unusable instead of
silently accepting a newer suffix as authoritative truth.
"""

from __future__ import annotations

import fcntl
import hmac
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence

from .snapshot_current_store import (
    SnapshotStoreError,
    SnapshotWriteBusy,
    SqliteSnapshotBackend,
)
from .tw_close_reconcile import (
    COLLECTOR_CLOSE_KEY,
    OUTCOME_AGREE,
    OUTCOME_MISMATCH,
    collector_close_lineage,
    compare_close,
    merge_reconciliation,
    taipei_date,
)


SCHEMA_VERSION = "source_ingest_requirement_snapshot.v1"
CHECKSUM_ALGORITHM = "sha256"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_STATE_FIELDS = frozenset(
    {
        "schema_version",
        "sequence",
        "desired_state_sha256",
        "bindings",
        "binding_count",
        "persona_count",
        "authority",
        "authoritative",
    }
)
_ENVELOPE_FIELDS = frozenset({"state", "checksum_algorithm", "checksum"})


class RequirementStateError(RuntimeError):
    """Raised when authoritative requirement restart truth is invalid."""


class _DuplicateJsonKey(ValueError):
    pass


def _canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _checksum(state: Mapping[str, Any]) -> str:
    return sha256(_canonical_json(state).encode("utf-8")).hexdigest()


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateJsonKey(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def _require_nonempty_string(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RequirementStateError(f"{field_name} must be a non-empty string")
    if any(character in value for character in ("\x00", "\n", "\r")):
        raise RequirementStateError(f"{field_name} contains a control character")
    return value


def _normalize_digest(value: Any) -> str:
    if not isinstance(value, str):
        raise RequirementStateError("desired_state_sha256 must be a 64-character SHA-256 hex digest")
    normalized = value.lower()
    if _SHA256_RE.fullmatch(normalized) is None:
        raise RequirementStateError("desired_state_sha256 must be a 64-character SHA-256 hex digest")
    return normalized


def _normalize_bindings(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise RequirementStateError("bindings must map requirement ids to connector ids")
    normalized: dict[str, str] = {}
    for requirement_id, connector_id in value.items():
        requirement = _require_nonempty_string(requirement_id, field_name="binding requirement id")
        connector = _require_nonempty_string(connector_id, field_name="binding connector id")
        normalized[requirement] = connector
    return dict(sorted(normalized.items()))


def _require_nonnegative_int(value: Any, *, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise RequirementStateError(f"{field_name} must be a non-negative integer")
    return value


@dataclass(frozen=True)
class RequirementSnapshot:
    """Sanitized authoritative desired-state restart snapshot."""

    sequence: int
    desired_state_sha256: str
    bindings: Mapping[str, str]
    persona_count: int
    authority: str
    authoritative: bool = True
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        # Prevent a caller from mutating the in-memory authority record after
        # its checksum has been written.
        object.__setattr__(self, "bindings", MappingProxyType(dict(self.bindings)))

    @property
    def binding_count(self) -> int:
        return len(self.bindings)

    @property
    def sequence_no(self) -> int:
        """Compatibility spelling used by other controller state models."""

        return self.sequence

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "sequence": self.sequence,
            "desired_state_sha256": self.desired_state_sha256,
            "bindings": dict(sorted(self.bindings.items())),
            "binding_count": self.binding_count,
            "persona_count": self.persona_count,
            "authority": self.authority,
            "authoritative": self.authoritative,
        }

    def same_content_as(self, other: "RequirementSnapshot") -> bool:
        return (
            self.desired_state_sha256 == other.desired_state_sha256
            and dict(self.bindings) == dict(other.bindings)
            and self.persona_count == other.persona_count
            and self.authority == other.authority
            and self.authoritative is other.authoritative
        )


def _snapshot_from_state(state: Any) -> RequirementSnapshot:
    if not isinstance(state, Mapping):
        raise RequirementStateError("state must be an object")
    if set(state) != _STATE_FIELDS:
        missing = sorted(_STATE_FIELDS - set(state))
        unexpected = sorted(set(state) - _STATE_FIELDS)
        raise RequirementStateError(
            f"state schema fields do not match (missing={missing}, unexpected={unexpected})"
        )
    if state.get("schema_version") != SCHEMA_VERSION:
        raise RequirementStateError("unsupported requirement snapshot schema")

    sequence = state.get("sequence")
    if type(sequence) is not int or sequence < 1:
        raise RequirementStateError("sequence must be a positive integer")
    digest = _normalize_digest(state.get("desired_state_sha256"))
    # On disk the digest must already be canonical; accepting uppercase here
    # would make the checksummed representation differ from append output.
    if state.get("desired_state_sha256") != digest:
        raise RequirementStateError("desired_state_sha256 must use lowercase hex")
    bindings = _normalize_bindings(state.get("bindings"))
    if dict(state.get("bindings")) != bindings:
        raise RequirementStateError("bindings must be stored in canonical requirement-id order")
    binding_count = _require_nonnegative_int(state.get("binding_count"), field_name="binding_count")
    if binding_count != len(bindings):
        raise RequirementStateError("binding_count does not match bindings")
    persona_count = _require_nonnegative_int(state.get("persona_count"), field_name="persona_count")
    authority = _require_nonempty_string(state.get("authority"), field_name="authority")
    authoritative = state.get("authoritative")
    if type(authoritative) is not bool:
        raise RequirementStateError("authoritative must be a boolean")

    return RequirementSnapshot(
        sequence=sequence,
        desired_state_sha256=digest,
        bindings=bindings,
        persona_count=persona_count,
        authority=authority,
        authoritative=authoritative,
    )


def _snapshots_from_lines(lines: Iterable[str], *, path: Path) -> list[RequirementSnapshot]:
    snapshots: list[RequirementSnapshot] = []
    previous_sequence = 0
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            envelope = json.loads(line, object_pairs_hook=_reject_duplicate_json_keys)
        except (json.JSONDecodeError, _DuplicateJsonKey) as exc:
            raise RequirementStateError(
                f"requirement snapshot log is malformed at {path}:{line_number}: {exc}"
            ) from exc
        try:
            if not isinstance(envelope, Mapping) or set(envelope) != _ENVELOPE_FIELDS:
                raise RequirementStateError("snapshot envelope schema is invalid")
            if envelope.get("checksum_algorithm") != CHECKSUM_ALGORITHM:
                raise RequirementStateError("snapshot checksum algorithm must be sha256")
            state = envelope.get("state")
            if not isinstance(state, Mapping):
                raise RequirementStateError("snapshot state must be an object")
            expected_checksum = envelope.get("checksum")
            if not isinstance(expected_checksum, str) or _SHA256_RE.fullmatch(expected_checksum) is None:
                raise RequirementStateError("snapshot checksum must be a lowercase SHA-256 digest")
            actual_checksum = _checksum(state)
            if not hmac.compare_digest(expected_checksum, actual_checksum):
                raise RequirementStateError("snapshot checksum mismatch")
            snapshot = _snapshot_from_state(state)
            if snapshot.sequence <= previous_sequence:
                raise RequirementStateError(
                    f"snapshot sequence regression: {snapshot.sequence} follows {previous_sequence}"
                )
        except RequirementStateError as exc:
            raise RequirementStateError(
                f"requirement snapshot log is invalid at {path}:{line_number}: {exc}"
            ) from exc
        snapshots.append(snapshot)
        previous_sequence = snapshot.sequence
    return snapshots


class RequirementSnapshotStore:
    """Append-only checksummed JSONL store for desired-state authority."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._latest: RequirementSnapshot | None = None
        self.reload()

    @property
    def latest(self) -> RequirementSnapshot | None:
        with self._lock:
            return self._latest

    def reload(self) -> RequirementSnapshot | None:
        """Validate the complete historical log and return its latest state."""

        with self._lock:
            if not self.path.exists():
                self._latest = None
                return None
            try:
                with self.path.open("r", encoding="utf-8") as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                    try:
                        snapshots = _snapshots_from_lines(handle, path=self.path)
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except RequirementStateError:
                self._latest = None
                raise
            except (OSError, UnicodeError) as exc:
                self._latest = None
                raise RequirementStateError(f"requirement snapshot log is unreadable: {self.path}") from exc
            self._latest = snapshots[-1] if snapshots else None
            return self._latest

    def append(
        self,
        desired_state_sha256: str,
        bindings: Mapping[str, str],
        persona_count: int,
        authority: str,
        authoritative: bool = True,
    ) -> RequirementSnapshot:
        """Append a new sanitized snapshot, or return the exact current one.

        The file is locked across validation and append so separate store
        instances cannot allocate the same sequence.  A fully authoritative
        empty ``bindings`` mapping is valid and records removal of all prior
        requirements.
        """

        digest = _normalize_digest(desired_state_sha256)
        normalized_bindings = _normalize_bindings(bindings)
        normalized_persona_count = _require_nonnegative_int(persona_count, field_name="persona_count")
        normalized_authority = _require_nonempty_string(authority, field_name="authority")
        if type(authoritative) is not bool:
            raise RequirementStateError("authoritative must be a boolean")

        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                file_preexisted = self.path.exists()
                with self.path.open("a+", encoding="utf-8") as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        handle.seek(0)
                        snapshots = _snapshots_from_lines(handle, path=self.path)
                        latest = snapshots[-1] if snapshots else None
                        candidate = RequirementSnapshot(
                            sequence=(latest.sequence + 1) if latest is not None else 1,
                            desired_state_sha256=digest,
                            bindings=normalized_bindings,
                            persona_count=normalized_persona_count,
                            authority=normalized_authority,
                            authoritative=authoritative,
                        )
                        if latest is not None and latest.same_content_as(candidate):
                            self._latest = latest
                            return latest

                        state = candidate.to_dict()
                        envelope = {
                            "state": state,
                            "checksum_algorithm": CHECKSUM_ALGORITHM,
                            "checksum": _checksum(state),
                        }
                        handle.seek(0, os.SEEK_END)
                        handle.write(_canonical_json(envelope) + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

                if not file_preexisted:
                    directory_fd = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            except RequirementStateError:
                self._latest = None
                raise
            except (OSError, UnicodeError) as exc:
                self._latest = None
                raise RequirementStateError(f"requirement snapshot append failed: {self.path}") from exc

            self._latest = candidate
            return candidate


# A descriptive alias for callers that name the persistence surface after the
# module rather than the snapshot object.
RequirementStateStore = RequirementSnapshotStore


# This read model is deliberately kept beside the Source requirement restart
# state rather than in a paper worker.  Source ingestion is the sole writer of
# normalized market records; paper workers only consume this bounded, stored
# projection through the Source API.
MARKET_SNAPSHOT_SCHEMA_VERSION = "source_ingest_latest_market_snapshot.v1"
# Compact storage encoding of the same logical state. Readers accept it; the writer still emits v1
# until a separate task switches it (the previous accepted release must be able to read what is written).
MARKET_SNAPSHOT_COMPACT_SCHEMA_VERSION = "source_ingest_latest_market_snapshot.v2"
MARKET_SNAPSHOT_BATCH_SCHEMA_VERSION = "source_ingest_latest_market_snapshot_batch.v1"
MARKET_SNAPSHOT_CHECKSUM_ALGORITHM = "sha256"
_MARKET_SNAPSHOT_STATE_REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "snapshot_id",
        "symbol",
        "event_time",
        "observed_at",
        "closes",
        "lineage",
        "points",
    }
)
_MARKET_SNAPSHOT_STATE_OPTIONAL_FIELDS = frozenset({"calendar_evidence", "market", "close_reconciliation", "dataset"})
_MARKET_SNAPSHOT_ENVELOPE_FIELDS = frozenset(
    {"state", "checksum_algorithm", "checksum"}
)
_MARKET_SNAPSHOT_COMPACT_REQUIRED_FIELDS = frozenset(
    {"schema_version", "symbol", "observed_at", "sources", "connectors", "runs", "points"}
)
_MARKET_SNAPSHOT_COMPACT_OPTIONAL_FIELDS = frozenset(
    {"calendar_evidence", "market", "close_reconciliation", "dataset", "markets", "collectors", "endpoints"}
)


# SD_INTRADAY_MINUTE_BARS §9 K4: latest-snapshot storage is keyed by (symbol, dataset).
DAILY_SNAPSHOT_DATASET = "tw_price_daily"
MINUTE_SNAPSHOT_DATASET = "tw_price_1m"
_FREQUENCY_SNAPSHOT_DATASETS: Mapping[str, str] = MappingProxyType(
    {"1d": DAILY_SNAPSHOT_DATASET, "1m": MINUTE_SNAPSHOT_DATASET,
     "5m": "tw_price_5m", "15m": "tw_price_15m", "30m": "tw_price_30m", "60m": "tw_price_60m"}
)
_SNAPSHOT_DATASET_FIELDS = ("dataset", "normalized_target", "normalized_dataset", "storage_dataset")
_INTRADAY_SNAPSHOT_DATASETS = frozenset(
    d for d in _FREQUENCY_SNAPSHOT_DATASETS.values() if d != DAILY_SNAPSHOT_DATASET
)


_MARKET_SNAPSHOT_WITHDRAWAL_FIELDS = frozenset(
    {"schema_version", "symbol", "dataset", "observed_at", "withdrawn"}
)


def snapshot_dataset_for_frequency(frequency: Any) -> str:
    """Map a ``frequency`` query value to its dataset; unknown values fail closed."""
    if not isinstance(frequency, str) or frequency not in _FREQUENCY_SNAPSHOT_DATASETS:
        raise MarketSnapshotStateError(
            f"unsupported snapshot frequency {frequency!r}; allowed: "
            + ", ".join(_FREQUENCY_SNAPSHOT_DATASETS)
        )
    return _FREQUENCY_SNAPSHOT_DATASETS[frequency]


def _snapshot_dataset(value: Any) -> str:
    if not isinstance(value, str) or value not in _FREQUENCY_SNAPSHOT_DATASETS.values():
        raise MarketSnapshotStateError(f"unsupported snapshot dataset {value!r}")
    return value


class MarketSnapshotStateError(RuntimeError):
    """Raised when the persisted stored-market snapshot projection is invalid."""


def _market_snapshot_text(value: Any, *, field_name: str) -> str:
    try:
        return _require_nonempty_string(value, field_name=field_name).strip()
    except RequirementStateError as exc:
        raise MarketSnapshotStateError(str(exc)) from exc


def _market_snapshot_timestamp_dt(value: Any, *, field_name: str) -> datetime:
    text = _market_snapshot_text(value, field_name=field_name)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MarketSnapshotStateError(f"{field_name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _market_snapshot_timestamp(
    value: Any,
    *,
    field_name: str,
    preserve_microseconds: bool = False,
) -> str:
    parsed = _market_snapshot_timestamp_dt(value, field_name=field_name)
    if not preserve_microseconds:
        parsed = parsed.replace(microsecond=0)
    return parsed.isoformat().replace("+00:00", "Z")


def _market_snapshot_observed_at(value: Any, *, dataset: str) -> str:
    preserve = dataset == MINUTE_SNAPSHOT_DATASET
    raw = value or (
        datetime.now(timezone.utc).isoformat()
        if preserve
        else datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    )
    return _market_snapshot_timestamp(raw, field_name="observed_at", preserve_microseconds=preserve)


def _market_snapshot_symbol(value: Any) -> str:
    return _market_snapshot_text(value, field_name="symbol").upper()


def _market_snapshot_lookup_symbol(value: Any) -> str:
    """Resolve execution aliases to one explicit stored exchange identity.

    This normalization is deliberately read-only.  Historical snapshot rows
    retain their checksummed symbol and snapshot id, while ``2330.TW`` cannot
    accidentally select an older, separately persisted ``.TW`` series when
    the official Source projection is stored as ``2330.TWSE``.
    """

    symbol = _market_snapshot_symbol(value)
    if "." not in symbol:
        return symbol
    ticker, suffix = symbol.rsplit(".", 1)
    if suffix in {"TW", "TWSE"}:
        return f"{ticker}.TWSE"
    if suffix in {"TWO", "TPEX"}:
        return f"{ticker}.TPEX"
    return symbol


_MINUTE_PROVEN_TW_VENUES = frozenset({"TWSE", "TPEX"})
_MINUTE_TW_EXCHANGE_TOKENS: Mapping[str, str] = {
    "TWSE": "TWSE",
    "TSE": "TWSE",
    "TPEX": "TPEX",
    "TWO": "TPEX",
    "OTC": "TPEX",
    "GRETAI": "TPEX",
    "GTSM": "TPEX",
    "TAIFEX": "TAIFEX",
}


def _minute_explicit_exchange(value: Any) -> str | None:
    """Return an explicit TW exchange token (TWSE/TPEX/TAIFEX), or None for coarse/non-TW tokens."""
    if not isinstance(value, str):
        return None
    raw = value.strip().lstrip(".").upper()
    return _MINUTE_TW_EXCHANGE_TOKENS.get(raw)


def _minute_symbol_parts(symbol: Any) -> tuple[str, str | None]:
    """Split a normalized lookup symbol into ``(bare_code, venue_or_none)``."""
    normalized = _market_snapshot_lookup_symbol(symbol)
    if "." not in normalized:
        return normalized, None
    ticker, suffix = normalized.rsplit(".", 1)
    return ticker, suffix


def _is_proven_tw_minute_symbol(symbol: Any) -> bool:
    """True only when the raw symbol explicitly carries ``.TWSE`` or ``.TPEX``."""
    text = _market_snapshot_symbol(symbol)
    if "." not in text:
        return False
    ticker, suffix = text.rsplit(".", 1)
    return bool(ticker) and suffix in _MINUTE_PROVEN_TW_VENUES


def _is_verified_minute_snapshot(snapshot: "LatestMarketSnapshot | None") -> bool:
    """True only when a ``tw_price_1m`` snapshot carries a proven TW exchange symbol and verified market provenance."""
    return (
        snapshot is not None
        and snapshot.dataset == MINUTE_SNAPSHOT_DATASET
        and _is_proven_tw_minute_symbol(snapshot.symbol)
        and snapshot.market == "TW"
        and bool(snapshot.points)
        and all(point.market is not None for point in snapshot.points)
    )


def _expand_minute_target_symbols(live_symbols: Iterable[str], requested: str) -> list[str]:
    """Resolve a minute cleanup target against live physical keys.

    A bare code matches every live physical key with that bare ticker.
    A suffixed code matches every live physical key with the exact raw symbol
    or the same lookup-normalized venue (e.g. ``.TW``/``.TWSE`` or ``.TWO``/``.TPEX``),
    preserving other venues and bare keys.
    """
    raw = _market_snapshot_symbol(requested)
    lookup = _market_snapshot_lookup_symbol(raw)
    if "." not in raw:
        return sorted(sym for sym in live_symbols if _minute_symbol_parts(sym)[0] == raw)
    return sorted(
        sym
        for sym in live_symbols
        if _market_snapshot_symbol(sym) == raw
        or _market_snapshot_lookup_symbol(sym) == lookup
    )


def _market_snapshot_close(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MarketSnapshotStateError("close must be a positive finite number")
    close = float(value)
    if not math.isfinite(close) or close <= 0:
        raise MarketSnapshotStateError("close must be a positive finite number")
    return close


def _market_snapshot_calendar_evidence(value: Any) -> dict[str, Any] | None:
    """Return a canonical JSON-object copy of optional source calendar proof.

    Calendar evidence is Source-owned snapshot metadata.  It remains opaque to
    this storage layer because session trust pins are enforced by the shared
    execution admission rule, but a non-object or non-JSON value cannot enter
    the checksummed source projection.  A fresh source snapshot without this
    field is intentionally valid and will fail closed at a consumer whenever a
    completed weekday gap requires governed evidence.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise MarketSnapshotStateError("calendar_evidence must be a JSON object when present")
    try:
        canonical = json.loads(_canonical_json(dict(value)))
    except (TypeError, ValueError) as exc:
        raise MarketSnapshotStateError(
            f"calendar_evidence must be canonical JSON: {exc}"
        ) from exc
    if not isinstance(canonical, dict):  # Defensive: json object input must remain an object.
        raise MarketSnapshotStateError("calendar_evidence must be a JSON object when present")
    return canonical


@dataclass(frozen=True)
class MarketSnapshotPoint:
    """One normalized close retained in the bounded Source-side projection."""

    event_time: str
    close: float
    source_id: str
    connector_id: str
    content_ref: str
    ingest_run_id: str
    market: str | None = None
    # Lineage of a close relayed by the collector from the exchange website (provisional, not official).
    collector_close: Mapping[str, Any] | None = None
    # Official session open of the same bar, carried only when the official row states it.
    # The paper daily settlement fills at the next session's open; it never substitutes a close.
    open: float | None = None
    # Session open relayed by the collector with its close: provisional, never an official open.
    # It is published as provisional_opens, never in opens, so paper settlement is unchanged.
    provisional_open: float | None = None

    def __post_init__(self) -> None:
        if self.provisional_open is not None:
            if (
                isinstance(self.provisional_open, bool)
                or not isinstance(self.provisional_open, (int, float))
                or not math.isfinite(float(self.provisional_open))
                or float(self.provisional_open) <= 0
                or self.collector_close is None
            ):
                object.__setattr__(self, "provisional_open", None)
            else:
                object.__setattr__(self, "provisional_open", float(self.provisional_open))
        if self.open is not None:
            if (
                isinstance(self.open, bool)
                or not isinstance(self.open, (int, float))
                or not math.isfinite(float(self.open))
                or float(self.open) <= 0
                or self.collector_close is not None
            ):
                object.__setattr__(self, "open", None)
            else:
                object.__setattr__(self, "open", float(self.open))
        if self.collector_close is not None:
            if not isinstance(self.collector_close, Mapping) or set(self.collector_close) != {
                "collector_source_id", "exchange_endpoint", "bundle_sha256", "trade_date"
            }:
                raise MarketSnapshotStateError("collector close lineage schema is invalid")
            validated = collector_close_lineage({COLLECTOR_CLOSE_KEY: {**dict(self.collector_close), "provisional": True, "official": False}})
            if validated is None:
                raise MarketSnapshotStateError("collector close lineage must name collector source, exchange endpoint and bundle digest")
            object.__setattr__(self, "collector_close", validated)
        object.__setattr__(
            self,
            "event_time",
            _market_snapshot_timestamp(self.event_time, field_name="point event_time"),
        )
        object.__setattr__(self, "close", _market_snapshot_close(self.close))
        for field_name in ("source_id", "connector_id", "content_ref", "ingest_run_id"):
            object.__setattr__(
                self,
                field_name,
                _market_snapshot_text(getattr(self, field_name), field_name=f"point {field_name}"),
            )
        if self.market is not None:
            clean_market = _market_snapshot_text(self.market, field_name="point market")
            object.__setattr__(self, "market", clean_market)

    @property
    def key(self) -> tuple[str, str, str, str, float]:
        return (
            self.event_time,
            self.source_id,
            self.connector_id,
            self.content_ref,
            self.close,
        )

    def to_dict(self) -> dict[str, Any]:
        data = {
            "event_time": self.event_time,
            "close": self.close,
            "source_id": self.source_id,
            "connector_id": self.connector_id,
            "content_ref": self.content_ref,
            "ingest_run_id": self.ingest_run_id,
        }
        if self.market is not None:
            data["market"] = self.market
        if self.collector_close is not None:
            data["collector_close"] = dict(self.collector_close)
        if self.open is not None:
            data["open"] = self.open
        if self.provisional_open is not None:
            data["provisional_open"] = self.provisional_open
        return data

    @property
    def is_provisional(self) -> bool:
        return self.collector_close is not None

    @classmethod
    def from_dict(cls, value: Any) -> "MarketSnapshotPoint":
        if not isinstance(value, Mapping):
            raise MarketSnapshotStateError("market snapshot point schema is invalid")
        required_keys = {
            "event_time",
            "close",
            "source_id",
            "connector_id",
            "content_ref",
            "ingest_run_id",
        }
        if not required_keys.issubset(value) or not set(value).issubset(required_keys | {"market", "collector_close", "open", "provisional_open"}):
            raise MarketSnapshotStateError("market snapshot point schema is invalid")
        if "collector_close" in value and not isinstance(value["collector_close"], Mapping):
            raise MarketSnapshotStateError("collector close lineage schema is invalid")
        return cls(
            event_time=value["event_time"],
            close=value["close"],
            source_id=value["source_id"],
            connector_id=value["connector_id"],
            content_ref=value["content_ref"],
            ingest_run_id=value["ingest_run_id"],
            market=value.get("market"),
            collector_close=value.get("collector_close"),
            open=value.get("open"),
            provisional_open=value.get("provisional_open"),
        )


@dataclass(frozen=True)
class LatestMarketSnapshot:
    """Latest bounded normalized close series for one canonical market symbol."""

    symbol: str
    points: tuple[MarketSnapshotPoint, ...]
    observed_at: str
    schema_version: str = MARKET_SNAPSHOT_SCHEMA_VERSION
    calendar_evidence: Mapping[str, Any] | None = None
    market: str | None = None
    # Official-vs-collector close comparisons for retained sessions (official always wins).
    close_reconciliation: tuple[Mapping[str, Any], ...] = ()
    dataset: str = DAILY_SNAPSHOT_DATASET

    def __post_init__(self) -> None:
        object.__setattr__(self, "dataset", _snapshot_dataset(self.dataset))
        object.__setattr__(self, "symbol", _market_snapshot_symbol(self.symbol))
        recon = tuple(dict(e) for e in (self.close_reconciliation or ()))
        for entry in recon:
            if entry.get("outcome") not in (OUTCOME_AGREE, OUTCOME_MISMATCH) or not entry.get("trade_date"):
                raise MarketSnapshotStateError("close reconciliation entry is invalid")
        object.__setattr__(self, "close_reconciliation", recon)
        points = tuple(self.points)
        if not points:
            raise MarketSnapshotStateError("market snapshot requires at least one normalized point")
        if tuple(sorted(points, key=lambda point: point.key)) != points:
            raise MarketSnapshotStateError("market snapshot points must be canonically ordered")
        if len({point.key for point in points}) != len(points):
            raise MarketSnapshotStateError("market snapshot points must be unique")
        if len({point.event_time for point in points}) != len(points):
            raise MarketSnapshotStateError(
                "market snapshot points must represent distinct event times"
            )
        object.__setattr__(self, "points", points)
        object.__setattr__(
            self,
            "observed_at",
            _market_snapshot_timestamp(
                self.observed_at,
                field_name="observed_at",
                preserve_microseconds=(self.dataset == MINUTE_SNAPSHOT_DATASET),
            ),
        )
        if self.schema_version != MARKET_SNAPSHOT_SCHEMA_VERSION:
            raise MarketSnapshotStateError("unsupported market snapshot schema")
        object.__setattr__(
            self,
            "calendar_evidence",
            _market_snapshot_calendar_evidence(self.calendar_evidence),
        )

        from services.registry.strategy_artifact import (
            StrategyArtifactValidationError,
            canonical_market_context,
        )

        point_markets = {point.market for point in points if point.market is not None}
        if len(point_markets) > 1:
            raise MarketSnapshotStateError(
                f"market snapshot points have contradictory markets: {sorted(point_markets)}"
            )
        derived_market = next(iter(point_markets)) if point_markets else None

        target_market: str | None = None
        if self.dataset == MINUTE_SNAPSHOT_DATASET:
            expected_venue = (
                _minute_explicit_exchange(self.symbol.rsplit(".", 1)[1])
                if "." in self.symbol
                else None
            )
            explicit_self = _minute_explicit_exchange(self.market) if self.market is not None else None
            if expected_venue is not None and explicit_self is not None and explicit_self != expected_venue:
                raise MarketSnapshotStateError(
                    f"explicit snapshot market {self.market!r} contradicts symbol venue {self.symbol!r}"
                )
            for pm in point_markets:
                explicit_pm = _minute_explicit_exchange(pm)
                if explicit_pm is not None:
                    if expected_venue is not None and explicit_pm != expected_venue:
                        raise MarketSnapshotStateError(
                            f"explicit point market {pm!r} contradicts symbol venue {self.symbol!r}"
                        )
                    if explicit_self is not None and explicit_pm != explicit_self:
                        raise MarketSnapshotStateError(
                            f"explicit snapshot market {self.market!r} contradicts point market {pm!r}"
                        )
        if self.market is not None:
            try:
                target_market = canonical_market_context(self.market, symbols=[self.symbol])
            except StrategyArtifactValidationError as exc:
                raise MarketSnapshotStateError(f"invalid market context {self.market!r}: {exc}") from exc
            if derived_market is not None:
                try:
                    derived_canonical = canonical_market_context(derived_market, symbols=[self.symbol])
                except StrategyArtifactValidationError as exc:
                    raise MarketSnapshotStateError(f"invalid point market context {derived_market!r}: {exc}") from exc
                if target_market != derived_canonical:
                    raise MarketSnapshotStateError(
                        f"explicit snapshot market {target_market!r} contradicts points market {derived_canonical!r}"
                    )
        elif derived_market is not None:
            try:
                target_market = canonical_market_context(derived_market, symbols=[self.symbol])
            except StrategyArtifactValidationError as exc:
                raise MarketSnapshotStateError(f"invalid point market context {derived_market!r}: {exc}") from exc

        object.__setattr__(self, "market", target_market)

    @property
    def event_time(self) -> str:
        return self.points[-1].event_time

    @property
    def closes(self) -> tuple[float, ...]:
        return tuple(point.close for point in self.points)

    @property
    def lineage(self) -> dict[str, list[Any]]:
        lineage: dict[str, list[Any]] = {
            "source_ids": sorted({point.source_id for point in self.points}),
            "connector_ids": sorted({point.connector_id for point in self.points}),
            "content_refs": sorted({point.content_ref for point in self.points}),
            "ingest_run_ids": sorted({point.ingest_run_id for point in self.points}),
        }
        provisional = [dict(point.collector_close) for point in self.points if point.collector_close is not None]
        if provisional:
            # Names the collector source, exchange endpoint and bundle digest of every relayed close.
            lineage["collector_close"] = provisional
        return lineage

    @property
    def snapshot_id(self) -> str:
        canonical = {
            "schema_version": self.schema_version,
            "symbol": self.symbol,
            "event_time": self.event_time,
            "closes": list(self.closes),
            "lineage": self.lineage,
            "points": [point.to_dict() for point in self.points],
        }
        if self.calendar_evidence is not None:
            canonical["calendar_evidence"] = self.calendar_evidence
        if self.market is not None:
            canonical["market"] = self.market
        if self.dataset != DAILY_SNAPSHOT_DATASET:  # daily ids stay byte-identical
            canonical["dataset"] = self.dataset
        return f"mss-{sha256(_canonical_json(canonical).encode('utf-8')).hexdigest()[:24]}"

    def to_dict(self) -> dict[str, Any]:
        state = {
            "schema_version": self.schema_version,
            "snapshot_id": self.snapshot_id,
            "symbol": self.symbol,
            "event_time": self.event_time,
            "observed_at": self.observed_at,
            "closes": list(self.closes),
            "lineage": self.lineage,
            "points": [point.to_dict() for point in self.points],
        }
        if self.calendar_evidence is not None:
            state["calendar_evidence"] = _market_snapshot_calendar_evidence(self.calendar_evidence)
        if self.market is not None:
            state["market"] = self.market
        if self.close_reconciliation:
            state["close_reconciliation"] = [dict(e) for e in self.close_reconciliation]
        if self.dataset != DAILY_SNAPSHOT_DATASET:
            state["dataset"] = self.dataset
        return state

    def to_public_dict(self, *, requested_symbol: Any | None = None) -> dict[str, Any]:
        public_symbol = self.symbol
        if requested_symbol is not None:
            public_symbol = _market_snapshot_symbol(requested_symbol)
            if self.dataset == MINUTE_SNAPSHOT_DATASET:
                req_bare, req_venue = _minute_symbol_parts(public_symbol)
                stored_bare, stored_venue = _minute_symbol_parts(self.symbol)
                allowed = (
                    _is_verified_minute_snapshot(self)
                    and req_bare == stored_bare
                    and (req_venue is None or req_venue == stored_venue)
                )
                if not allowed:
                    raise MarketSnapshotStateError(
                        f"requested symbol {public_symbol!r} does not resolve to "
                        f"stored snapshot symbol {self.symbol!r}"
                    )
            elif _market_snapshot_lookup_symbol(public_symbol) != self.symbol:
                raise MarketSnapshotStateError(
                    f"requested symbol {public_symbol!r} does not resolve to "
                    f"stored snapshot symbol {self.symbol!r}"
                )
        public = {
            "schema_version": self.schema_version,
            "snapshot_id": self.snapshot_id,
            "symbol": public_symbol,
            "event_time": self.event_time,
            "observed_at": self.observed_at,
            "closes": list(self.closes),
            "lineage": self.lineage,
            "source_ref": f"source-ingest://snapshots/{self.snapshot_id}",
        }
        opens = [
            {"event_time": point.event_time, "open": point.open}
            for point in self.points
            if point.open is not None
        ]
        if opens:
            public["opens"] = opens
        provisional_opens = [
            {
                "event_time": point.event_time,
                "open": point.provisional_open,
                "source_id": point.collector_close["collector_source_id"],
            }
            for point in self.points
            if point.provisional_open is not None and point.collector_close is not None
        ]
        if provisional_opens:
            public["provisional_opens"] = provisional_opens
        if self.calendar_evidence is not None:
            public["calendar_evidence"] = _market_snapshot_calendar_evidence(self.calendar_evidence)
        if self.market is not None:
            public["market"] = self.market
        if self.close_reconciliation:
            from .tw_close_reconcile import reconciliation_readback

            public["close_reconciliation"] = reconciliation_readback(self.close_reconciliation)
        if self.dataset != DAILY_SNAPSHOT_DATASET:
            public["dataset"] = self.dataset
        return public

    def to_compact_dict(self) -> dict[str, Any]:
        """Storage-only v2 encoding: no derivable field, shared provenance interned once per snapshot."""
        tables: dict[str, dict[str, int]] = {
            name: {} for name in ("sources", "connectors", "runs", "markets", "collectors", "endpoints")
        }

        def intern(name: str, value: str) -> int:
            return tables[name].setdefault(value, len(tables[name]))

        rows: list[list[Any]] = []
        for point in self.points:
            collector: list[Any] | None = None
            if point.collector_close is not None:
                cc = point.collector_close
                derived = cc["trade_date"] == _taipei_trade_date(point.event_time)
                collector = [
                    intern("collectors", cc["collector_source_id"]),
                    intern("endpoints", cc["exchange_endpoint"]),
                    cc["bundle_sha256"],
                    None if derived else cc["trade_date"],
                ]
            row: list[Any] = [
                point.event_time,
                point.close,
                intern("sources", point.source_id),
                intern("connectors", point.connector_id),
                point.content_ref,
                intern("runs", point.ingest_run_id),
                None if point.market is None else intern("markets", point.market),
                collector,
                # Collector points never carry an official open, so the slot holds the provisional one.
                point.provisional_open if point.collector_close is not None else point.open,
            ]
            while row[-1] is None:
                row.pop()
            rows.append(row)
        state: dict[str, Any] = {
            "schema_version": MARKET_SNAPSHOT_COMPACT_SCHEMA_VERSION,
            "symbol": self.symbol,
            "observed_at": self.observed_at,
            "sources": list(tables["sources"]),
            "connectors": list(tables["connectors"]),
            "runs": list(tables["runs"]),
            "points": rows,
        }
        for name in ("markets", "collectors", "endpoints"):
            if tables[name]:
                state[name] = list(tables[name])
        if self.calendar_evidence is not None:
            state["calendar_evidence"] = _market_snapshot_calendar_evidence(self.calendar_evidence)
        if self.market is not None:
            state["market"] = self.market
        if self.close_reconciliation:
            state["close_reconciliation"] = [dict(e) for e in self.close_reconciliation]
        if self.dataset != DAILY_SNAPSHOT_DATASET:
            state["dataset"] = self.dataset
        return state

    @classmethod
    def from_compact_dict(cls, value: Any) -> "LatestMarketSnapshot":
        if (
            not isinstance(value, Mapping)
            or not _MARKET_SNAPSHOT_COMPACT_REQUIRED_FIELDS.issubset(value)
            or not set(value).issubset(
                _MARKET_SNAPSHOT_COMPACT_REQUIRED_FIELDS | _MARKET_SNAPSHOT_COMPACT_OPTIONAL_FIELDS
            )
        ):
            raise MarketSnapshotStateError("market snapshot state schema is invalid")
        if value.get("schema_version") != MARKET_SNAPSHOT_COMPACT_SCHEMA_VERSION:
            raise MarketSnapshotStateError("unsupported market snapshot schema")
        tables: dict[str, list[str]] = {}
        for name in ("sources", "connectors", "runs", "markets", "collectors", "endpoints"):
            table = value.get(name, [])
            if not isinstance(table, list) or any(not isinstance(item, str) for item in table):
                raise MarketSnapshotStateError("market snapshot compact table is invalid")
            tables[name] = table

        def lookup(name: str, index: Any) -> str:
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(tables[name]):
                raise MarketSnapshotStateError("market snapshot compact table reference is invalid")
            return tables[name][index]

        rows = value.get("points")
        if not isinstance(rows, list):
            raise MarketSnapshotStateError("market snapshot points must be a list")
        points: list[MarketSnapshotPoint] = []
        for row in rows:
            if not isinstance(row, list) or not 6 <= len(row) <= 9:
                raise MarketSnapshotStateError("market snapshot point schema is invalid")
            row = row + [None] * (9 - len(row))
            event_time, close, src, conn, ref, run, market, collector, open_ = row
            collector_close: dict[str, str] | None = None
            if collector is not None:
                if not isinstance(collector, list) or len(collector) != 4:
                    raise MarketSnapshotStateError("collector close lineage schema is invalid")
                trade_date = collector[3]
                if trade_date is None:
                    if not isinstance(event_time, str):
                        raise MarketSnapshotStateError("market snapshot point schema is invalid")
                    trade_date = _taipei_trade_date(_market_snapshot_timestamp(event_time, field_name="point event_time"))
                collector_close = {
                    "collector_source_id": lookup("collectors", collector[0]),
                    "exchange_endpoint": lookup("endpoints", collector[1]),
                    "bundle_sha256": collector[2],
                    "trade_date": trade_date,
                }
            points.append(
                MarketSnapshotPoint(
                    event_time=event_time,
                    close=close,
                    source_id=lookup("sources", src),
                    connector_id=lookup("connectors", conn),
                    content_ref=ref,
                    ingest_run_id=lookup("runs", run),
                    market=None if market is None else lookup("markets", market),
                    collector_close=collector_close,
                    open=None if collector_close is not None else open_,
                    provisional_open=open_ if collector_close is not None else None,
                )
            )
        if "close_reconciliation" in value and (
            not isinstance(value["close_reconciliation"], list)
            or any(not isinstance(e, Mapping) for e in value["close_reconciliation"])
        ):
            raise MarketSnapshotStateError("close reconciliation schema is invalid")
        if "dataset" in value and value["dataset"] == DAILY_SNAPSHOT_DATASET:
            raise MarketSnapshotStateError("daily snapshot state must not carry an explicit dataset")
        return cls(
            symbol=value.get("symbol"),
            points=tuple(points),
            observed_at=value.get("observed_at"),
            calendar_evidence=value.get("calendar_evidence"),
            market=value.get("market"),
            close_reconciliation=tuple(value.get("close_reconciliation") or ()),
            dataset=value.get("dataset", DAILY_SNAPSHOT_DATASET),
        )

    @classmethod
    def from_dict(cls, value: Any) -> "LatestMarketSnapshot":
        """Accept the logical v1 state or its compact v2 storage encoding (same snapshot either way)."""
        if isinstance(value, Mapping) and value.get("schema_version") == MARKET_SNAPSHOT_COMPACT_SCHEMA_VERSION:
            return cls.from_compact_dict(value)
        if (
            not isinstance(value, Mapping)
            or not _MARKET_SNAPSHOT_STATE_REQUIRED_FIELDS.issubset(value)
            or not set(value).issubset(
                _MARKET_SNAPSHOT_STATE_REQUIRED_FIELDS | _MARKET_SNAPSHOT_STATE_OPTIONAL_FIELDS
            )
        ):
            raise MarketSnapshotStateError("market snapshot state schema is invalid")
        if value.get("schema_version") != MARKET_SNAPSHOT_SCHEMA_VERSION:
            raise MarketSnapshotStateError("unsupported market snapshot schema")
        points_value = value.get("points")
        if not isinstance(points_value, list):
            raise MarketSnapshotStateError("market snapshot points must be a list")
        if "close_reconciliation" in value and (
            not isinstance(value["close_reconciliation"], list)
            or any(not isinstance(e, Mapping) for e in value["close_reconciliation"])
        ):
            raise MarketSnapshotStateError("close reconciliation schema is invalid")
        snapshot = cls(
            symbol=value.get("symbol"),
            points=tuple(MarketSnapshotPoint.from_dict(point) for point in points_value),
            observed_at=value.get("observed_at"),
            calendar_evidence=value.get("calendar_evidence"),
            market=value.get("market"),
            close_reconciliation=tuple(value.get("close_reconciliation") or ()),
            dataset=value.get("dataset", DAILY_SNAPSHOT_DATASET),
        )
        if "dataset" in value and value["dataset"] == DAILY_SNAPSHOT_DATASET:
            raise MarketSnapshotStateError("daily snapshot state must not carry an explicit dataset")
        if value.get("event_time") != snapshot.event_time:
            raise MarketSnapshotStateError("market snapshot event_time does not match points")
        if value.get("closes") != list(snapshot.closes):
            raise MarketSnapshotStateError("market snapshot closes do not match points")
        if value.get("lineage") != snapshot.lineage:
            raise MarketSnapshotStateError("market snapshot lineage does not match points")
        if value.get("snapshot_id") != snapshot.snapshot_id:
            raise MarketSnapshotStateError("market snapshot id does not match stored state")
        return snapshot


def _taipei_trade_date(timestamp: str) -> str:
    from .tw_close_reconcile import taipei_date

    return taipei_date(timestamp)


def _market_snapshots_from_lines(
    lines: Iterable[str],
    *,
    path: Path,
) -> dict[tuple[str, str], LatestMarketSnapshot]:
    snapshots: dict[tuple[str, str], LatestMarketSnapshot] = {}
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            envelope = json.loads(line, object_pairs_hook=_reject_duplicate_json_keys)
        except (json.JSONDecodeError, _DuplicateJsonKey) as exc:
            raise MarketSnapshotStateError(
                f"market snapshot log is malformed at {path}:{line_number}: {exc}"
            ) from exc
        if not isinstance(envelope, Mapping) or set(envelope) != _MARKET_SNAPSHOT_ENVELOPE_FIELDS:
            raise MarketSnapshotStateError(
                f"market snapshot envelope is invalid at {path}:{line_number}"
            )
        if envelope.get("checksum_algorithm") != MARKET_SNAPSHOT_CHECKSUM_ALGORITHM:
            raise MarketSnapshotStateError("market snapshot checksum algorithm must be sha256")
        state = envelope.get("state")
        checksum = envelope.get("checksum")
        if not isinstance(state, Mapping) or not isinstance(checksum, str):
            raise MarketSnapshotStateError("market snapshot envelope state or checksum is invalid")
        if _SHA256_RE.fullmatch(checksum) is None or not hmac.compare_digest(checksum, _checksum(state)):
            raise MarketSnapshotStateError("market snapshot checksum mismatch")
        if state.get("withdrawn") is True:
            # Durable invalidation tombstone: the (symbol, dataset) is no longer published.
            if set(state) != _MARKET_SNAPSHOT_WITHDRAWAL_FIELDS or state.get(
                "schema_version"
            ) != MARKET_SNAPSHOT_SCHEMA_VERSION:
                raise MarketSnapshotStateError(
                    f"market snapshot withdrawal is invalid at {path}:{line_number}"
                )
            _market_snapshot_timestamp(state["observed_at"], field_name="withdrawal observed_at")
            snapshots.pop(
                (_market_snapshot_symbol(state["symbol"]), _snapshot_dataset(state["dataset"])), None
            )
            continue
        try:
            snapshot = LatestMarketSnapshot.from_dict(state)
        except MarketSnapshotStateError as exc:
            raise MarketSnapshotStateError(
                f"market snapshot state is invalid at {path}:{line_number}: {exc}"
            ) from exc
        snapshots[(snapshot.symbol, snapshot.dataset)] = snapshot
    return snapshots


MARKET_SNAPSHOT_STORE_ENV = "MARKET_SNAPSHOT_STORE"
MARKET_SNAPSHOT_STORE_MODES = ("journal", "dual", "sqlite")
# Design SD_MARKET_DATA_ONE_WRITE_PER_DAY §5.3: aggregated frequencies are derived on read, never stored.
DERIVED_ON_READ_SNAPSHOT_DATASETS = frozenset({"tw_price_5m", "tw_price_15m", "tw_price_30m", "tw_price_60m"})
NOT_STORED_DERIVE_ON_READ = "not_stored_derive_on_read"
# §6 budget row `market_snapshot_current` (phase 1).
SNAPSHOT_RECORD_BUDGET_BYTES = 12 * 1024
SNAPSHOT_RECORD_ALARM_BYTES = 16 * 1024
SNAPSHOT_LIVE_BUDGET_BYTES = 128 * 1024 * 1024
SNAPSHOT_LIVE_CEILING_BYTES = 270 * 1024 * 1024
SNAPSHOT_FILE_BUDGET_RATIO = 1.1
SNAPSHOT_FILE_ALARM_RATIO = 1.3
SNAPSHOT_WAL_BUDGET_BYTES = 64 * 1024 * 1024


# Set only while market_snapshot_writer_samples() writes the previous-reader protocol witnesses
# (journal bytes for every historical dataset name, including the never-stored derived ones).
_PROTOCOL_WITNESS_ACTIVE = False


class MarketSnapshotWriteBusy(MarketSnapshotStateError):
    """A second writer waited out the busy timeout; the caller may retry (never a data fault)."""

    retryable = True


def _window_digest(compact: Mapping[str, Any], *, include_observed_at: bool | None = None) -> str:
    """sha256 of the canonical window; ``observed_at`` is included for minute snapshots only."""
    if include_observed_at is None:
        include_observed_at = compact.get("dataset") == MINUTE_SNAPSHOT_DATASET
    if include_observed_at:
        return sha256(_canonical_json(compact).encode("utf-8")).hexdigest()
    body = {key: value for key, value in compact.items() if key != "observed_at"}
    return sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _snapshot_row(snapshot: "LatestMarketSnapshot") -> tuple[str, bytes, str]:
    """(window digest, zlib-compressed canonical compact JSON, observed_at); the digest covers the JSON."""
    compact = snapshot.to_compact_dict()
    return _window_digest(compact), zlib.compress(_canonical_json(compact).encode("utf-8"), 6), snapshot.observed_at


def _snapshot_from_row(key: tuple[str, str], row: tuple[str, bytes, str]) -> "LatestMarketSnapshot":
    digest, blob, observed_at = row
    try:
        state = json.loads(zlib.decompress(blob).decode("utf-8"), object_pairs_hook=_reject_duplicate_json_keys)
    except (json.JSONDecodeError, _DuplicateJsonKey, zlib.error, UnicodeError) as exc:
        raise MarketSnapshotStateError(f"market snapshot record is malformed for {key[0]}/{key[1]}: {exc}") from exc
    if not isinstance(state, Mapping):
        raise MarketSnapshotStateError(f"market snapshot record checksum mismatch for {key[0]}/{key[1]}")
    digest_ok = hmac.compare_digest(digest, _window_digest(state))
    if not digest_ok and state.get("dataset") == MINUTE_SNAPSHOT_DATASET:
        # Backward-compatible read of pre-existing SQLite minute rows digested without observed_at.
        digest_ok = hmac.compare_digest(digest, _window_digest(state, include_observed_at=False))
    if not digest_ok:
        raise MarketSnapshotStateError(f"market snapshot record checksum mismatch for {key[0]}/{key[1]}")
    snapshot = LatestMarketSnapshot.from_dict(state)
    if (snapshot.symbol, snapshot.dataset) != key or snapshot.observed_at != observed_at:
        raise MarketSnapshotStateError(f"market snapshot record does not match its key {key[0]}/{key[1]}")
    return snapshot


@contextmanager
def _sqlite_errors(what: str):
    try:
        yield
    except SnapshotWriteBusy as exc:
        raise MarketSnapshotWriteBusy(str(exc)) from exc
    except SnapshotStoreError as exc:
        raise MarketSnapshotStateError(f"market snapshot {what} failed: {exc}") from exc


MARKET_SNAPSHOT_COMPACT_FACTOR = 3
MARKET_SNAPSHOT_COMPACT_MIN_BYTES = 8 * 1024 * 1024
# The deployment capture probe rejects journals above this size (scripts/dev_release_artifacts.py).
MARKET_SNAPSHOT_CAPTURE_BOUND_BYTES = 256 * 1024 * 1024
MARKET_SNAPSHOT_WARN_BYTES = MARKET_SNAPSHOT_CAPTURE_BOUND_BYTES * 3 // 4
_COMPACT_CHUNK_BYTES = 4 * 1024 * 1024


def _complete_journal_lines(fd: int, start: int, end: int) -> Iterable[tuple[int, str]]:
    """Yield (end_offset, text) per newline-terminated line in [start, end); a partial tail is never yielded."""
    offset, carry = start, b""
    while offset < end:
        chunk = os.pread(fd, min(_COMPACT_CHUNK_BYTES, end - offset), offset)
        if not chunk:
            break
        offset += len(chunk)
        data = carry + chunk
        position = 0
        while (newline := data.find(b"\n", position)) != -1:
            yield offset - len(data) + newline + 1, data[position:newline].decode("utf-8")
            position = newline + 1
        carry = data[position:]


def _journal_lines(fd: int, start: int, end: int) -> Iterable[tuple[int, bytes]]:
    """Yield (offset, line-with-newline) for [start, end) using pread only."""
    offset, carry, carry_offset = start, b"", start
    while offset < end:
        chunk = os.pread(fd, min(_COMPACT_CHUNK_BYTES, end - offset), offset)
        if not chunk:
            break
        offset += len(chunk)
        data = carry + chunk
        position = 0
        while (newline := data.find(b"\n", position)) != -1:
            yield carry_offset + position, data[position : newline + 1]
            position = newline + 1
        carry, carry_offset = data[position:], carry_offset + position
    if carry:
        yield carry_offset, carry + b"\n"


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    while view:
        written = os.pwrite(fd, view, offset)
        offset += written
        view = view[written:]


def _compact_journal_in_place(fd: int, *, path: Path) -> dict[tuple[str, str], int]:
    """Rewrite the journal to its newest line per (symbol, dataset) on the same inode.

    The caller holds the exclusive flock on ``fd`` (opened without O_APPEND).
    Every intermediate file state is a journal the unchanged reader accepts
    with the identical projection, so an interrupted rewrite is safe:

    1. append the compacted block after the old bytes (newest line wins);
    2. overwrite the old bytes with blank lines at line boundaries
       (the reader skips blank lines);
    3. copy the block to the front over the blank region;
    4. truncate to the compacted length.

    Returns the byte length of the kept line per key.
    """
    before_stat = os.fstat(fd)
    size = before_stat.st_size
    before_mtime_ns = before_stat.st_mtime_ns
    last: dict[tuple[str, str], tuple[int, int]] = {}
    boundaries = [0]
    for offset, raw in _journal_lines(fd, 0, size):
        if offset - boundaries[-1] >= _COMPACT_CHUNK_BYTES:
            boundaries.append(offset)
        text = raw.decode("utf-8")
        if not text.strip():
            continue
        one = _market_snapshots_from_lines([text], path=path)
        if one:
            (key,) = one
            last.pop(key, None)
            last[key] = (offset, len(raw))
        else:  # withdrawal tombstone
            state = json.loads(text)["state"]
            last.pop((_market_snapshot_symbol(state["symbol"]), _snapshot_dataset(state["dataset"])), None)
    boundaries.append(size)
    kept_lengths = {key: length for key, (_offset, length) in last.items()}
    compacted = sum(kept_lengths.values())
    if compacted >= size:
        return kept_lengths

    # 1. compacted block after the old bytes
    position = size
    batch: list[bytes] = []
    pending = 0
    for offset, length in last.values():
        batch.append(os.pread(fd, length, offset))
        pending += length
        if pending >= _COMPACT_CHUNK_BYTES:
            _pwrite_all(fd, b"".join(batch), position)
            position += pending
            batch, pending = [], 0
    if batch:
        _pwrite_all(fd, b"".join(batch), position)
    os.fsync(fd)
    # 2. blank the old bytes, whole lines at a time
    for begin, finish in zip(boundaries, boundaries[1:]):
        if finish > begin:
            _pwrite_all(fd, b" " * (finish - begin - 1) + b"\n", begin)
            os.fsync(fd)
    # 3. copy the block to the front (compacted <= size, so no overlap)
    destination = 0
    batch, pending = [], 0
    for _offset, raw in _journal_lines(fd, size, size + compacted):
        batch.append(raw)
        pending += len(raw)
        if pending >= _COMPACT_CHUNK_BYTES:
            _pwrite_all(fd, b"".join(batch), destination)
            os.fsync(fd)
            destination += pending
            batch, pending = [], 0
    if batch:
        _pwrite_all(fd, b"".join(batch), destination)
        os.fsync(fd)
    # 4. drop the blank region and the tail copy
    os.ftruncate(fd, compacted)
    os.fsync(fd)
    after_stat = os.fstat(fd)
    if after_stat.st_mtime_ns <= before_mtime_ns:
        next_mtime_ns = max(time.time_ns(), before_mtime_ns + 1)
        os.utime(fd, ns=(after_stat.st_atime_ns, next_mtime_ns))
        os.fsync(fd)
    return kept_lengths


_READER_SWITCH_INTERVAL_SECONDS = 0.005
_SQLITE_INITIALIZED_META_KEY = "sqlite_initialized"
_SQLITE_INITIALIZED_DONE = "1"
_SQLITE_INITIALIZED_SEEDING = "seeding"
_SQLITE_DUAL_MINUTE_SIG_META_KEY = "dual_minute_journal_sig"
_ACTIVE_SQLITE_SEEDS_LOCK = threading.Lock()
_ACTIVE_SQLITE_SEEDS: dict[Path, int] = {}


class _MinuteProjectionTxn:
    """Single-lock, single-snapshot view used by ``project_reconciled_minute_snapshots``.

    Reads, supersede checks, withdrawals, and writes inside a projection callback all observe
    and mutate the same synced snapshot state so a stale instance never acts on outdated memory.
    """

    def __init__(
        self,
        store: "LatestMarketSnapshotStore",
        current: dict[tuple[str, str], LatestMarketSnapshot],
        *,
        tx: Any | None = None,
        allow_writes: bool = True,
    ) -> None:
        self._store = store
        self._current = current
        self._tx = tx
        self._allow_writes = allow_writes
        self.changed = False
        self.pending_lines: list[tuple[tuple[str, str], str | None, str]] = []
        self.upserts: dict[tuple[str, str], LatestMarketSnapshot] = {}
        self.deletes: set[tuple[str, str]] = set()
        self.shadow_targets: list[tuple[str, frozenset[str]]] = []

    def note_shadow_target(
        self, symbol: str, *, exclude_symbols: Iterable[str] | None = None
    ) -> None:
        excluded = (
            frozenset(_market_snapshot_symbol(sym) for sym in exclude_symbols)
            if exclude_symbols
            else frozenset()
        )
        self.shadow_targets.append((symbol, excluded))

    def live_symbols(self, dataset: str = MINUTE_SNAPSHOT_DATASET) -> list[str]:
        key_dataset = _snapshot_dataset(dataset)
        return sorted(sym for (sym, ds) in self._current if ds == key_dataset)

    def get_raw(self, symbol: str, dataset: str = MINUTE_SNAPSHOT_DATASET) -> LatestMarketSnapshot | None:
        key_dataset = _snapshot_dataset(dataset)
        return self._current.get((_market_snapshot_symbol(symbol), key_dataset))

    def get(self, symbol: str, dataset: str = MINUTE_SNAPSHOT_DATASET) -> LatestMarketSnapshot | None:
        key_dataset = _snapshot_dataset(dataset)
        lookup = _market_snapshot_lookup_symbol(symbol)
        if key_dataset == MINUTE_SNAPSHOT_DATASET:
            if "." not in lookup:
                matches = sorted(
                    sym
                    for (sym, ds), snap in self._current.items()
                    if ds == MINUTE_SNAPSHOT_DATASET
                    and _is_verified_minute_snapshot(snap)
                    and _minute_symbol_parts(sym)[0] == lookup
                )
                return self._current.get((matches[0], key_dataset)) if len(matches) == 1 else None
            if not _is_proven_tw_minute_symbol(lookup):
                return None
            snap = self._current.get((lookup, key_dataset))
            return snap if _is_verified_minute_snapshot(snap) else None
        return self._current.get((lookup, key_dataset))

    def withdraw_sessions(
        self,
        symbol: str,
        dataset: str,
        session_dates: Iterable[str],
        *,
        observed_at: str | None = None,
        exclude_symbols: Iterable[str] | None = None,
    ) -> bool:
        dataset = _snapshot_dataset(dataset)
        if dataset != MINUTE_SNAPSHOT_DATASET:
            raise MarketSnapshotStateError("minute projection transaction only supports tw_price_1m")
        days = {str(day) for day in session_dates}
        excluded = (
            {_market_snapshot_symbol(sym) for sym in exclude_symbols}
            if exclude_symbols
            else set()
        )
        if days:
            self.shadow_targets.append((symbol, frozenset(excluded)))
        observed = _market_snapshot_observed_at(observed_at, dataset=dataset)
        taipei = timezone(timedelta(hours=8))

        def _session(point: MarketSnapshotPoint) -> str:
            parsed = datetime.fromisoformat(point.event_time.replace("Z", "+00:00"))
            return parsed.astimezone(taipei).date().isoformat()

        live = [sym for (sym, ds) in self._current if ds == dataset]
        targets = _expand_minute_target_symbols(live, symbol)
        if excluded:
            targets = [
                target
                for target in targets
                if _market_snapshot_symbol(target) not in excluded
            ]
        changed = False
        for target in targets:
            key = (target, dataset)
            prior = self._current.get(key)
            if prior is None or not any(_session(pt) in days for pt in prior.points):
                continue
            kept = tuple(pt for pt in prior.points if _session(pt) not in days)
            candidate = (
                LatestMarketSnapshot(
                    symbol=prior.symbol,
                    points=kept,
                    observed_at=observed,
                    calendar_evidence=prior.calendar_evidence,
                    market=prior.market,
                    dataset=dataset,
                )
                if kept
                else None
            )
            if self._tx is not None:
                if candidate is None:
                    self._tx.delete(key)
                    self._current.pop(key, None)
                else:
                    self._tx.put(key, _snapshot_row(candidate))
                    self._current[key] = candidate
                self.changed = True
                changed = True
                continue
            if not self._allow_writes:
                raise MarketSnapshotStateError("cannot withdraw minute snapshot without an open journal")
            if candidate is not None:
                state = candidate.to_dict()
                self._current[key] = candidate
                self.upserts[key] = candidate
                self.deletes.discard(key)
            else:
                state = {
                    "schema_version": MARKET_SNAPSHOT_SCHEMA_VERSION,
                    "symbol": prior.symbol,
                    "dataset": dataset,
                    "observed_at": observed,
                    "withdrawn": True,
                }
                self._current.pop(key, None)
                self.upserts.pop(key, None)
                self.deletes.add(key)
            line = self._store._envelope_line(state)
            self.pending_lines.append((key, None if candidate is None else line, line))
            self.changed = True
            changed = True
        return changed

    def append_normalized_records(
        self,
        records: Sequence[Any],
        *,
        ingest_run_id: str,
        observed_at: str | None = None,
        default_market: str | None = None,
        connector: Any | None = None,
        dataset: str = MINUTE_SNAPSHOT_DATASET,
        record_context: Sequence[tuple[str, str | None]] | None = None,
        enforce_admission: bool = True,
        replace_sessions: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        dataset = _snapshot_dataset(dataset)
        if dataset != MINUTE_SNAPSHOT_DATASET:
            raise MarketSnapshotStateError("minute projection transaction only supports tw_price_1m")
        (
            run_id,
            observed,
            replace_days,
            grouped,
            accepted_record_count,
            skipped_non_member,
        ) = self._store._collect_normalized_records(
            records,
            ingest_run_id=ingest_run_id,
            observed_at=observed_at,
            default_market=default_market,
            connector=connector,
            dataset=dataset,
            record_context=record_context,
            enforce_admission=enforce_admission,
            replace_sessions=replace_sessions,
        )
        if not grouped:
            return self._store._batch_result(run_id, 0, (), skipped_non_member)
        if self._tx is None and not self._allow_writes:
            raise MarketSnapshotStateError("cannot write minute snapshot without an open journal")
        for symbol in sorted(grouped):
            self.shadow_targets.append((symbol, frozenset()))
        project_kwargs = {"replace_sessions": replace_days} if replace_days else {}
        updated: list[LatestMarketSnapshot] = []
        for symbol in sorted(grouped):
            key = (symbol, dataset)
            candidate = self._store._project_symbol(
                symbol,
                self._current.get(key),
                grouped[symbol],
                dataset,
                observed,
                **project_kwargs,
            )
            if candidate is None:
                continue
            if self._tx is not None:
                if self._tx.put(key, _snapshot_row(candidate)):
                    self._current[key] = candidate
                    self.changed = True
                    updated.append(candidate)
                continue
            line = self._store._envelope_line(candidate.to_dict())
            self.pending_lines.append((key, line, line))
            self._current[key] = candidate
            self.upserts[key] = candidate
            self.deletes.discard(key)
            self.changed = True
            updated.append(candidate)
        return self._store._batch_result(run_id, accepted_record_count, updated, skipped_non_member)


class LatestMarketSnapshotStore:
    """Append-only, checksummed Source projection for latest normalized closes.

    The store accepts only already-normalized SourceRecord data.  Its read API
    opens no connector, does no provider I/O, and has no scheduler dependency.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        max_closes: int = 60,
        compact_factor: int = MARKET_SNAPSHOT_COMPACT_FACTOR,
        compact_min_bytes: int = MARKET_SNAPSHOT_COMPACT_MIN_BYTES,
        store_mode: str | None = None,
        sqlite_path: str | Path | None = None,
        export_min_interval_seconds: float = 0.0,
    ) -> None:
        mode = store_mode if store_mode is not None else (os.getenv(MARKET_SNAPSHOT_STORE_ENV) or "journal")
        mode = str(mode).strip().lower() or "journal"
        if mode not in MARKET_SNAPSHOT_STORE_MODES:
            raise ValueError(
                f"{MARKET_SNAPSHOT_STORE_ENV} must be one of {', '.join(MARKET_SNAPSHOT_STORE_MODES)}; got {mode!r}"
            )
        if type(max_closes) is not int or max_closes < 2:
            raise ValueError("max_closes must be an integer >= 2")
        if type(compact_factor) is not int or compact_factor < 2:
            raise ValueError("compact_factor must be an integer >= 2")
        if type(compact_min_bytes) is not int or compact_min_bytes < 0:
            raise ValueError("compact_min_bytes must be a non-negative integer")
        self.path = Path(path)
        self.store_mode = mode
        self.sqlite_path = Path(sqlite_path) if sqlite_path is not None else Path(str(self.path) + ".current.sqlite3")
        self.export_min_interval_seconds = float(export_min_interval_seconds)
        self._backend: SqliteSnapshotBackend | None = None
        self._mismatch_count = 0
        self._shadow_error: str | None = None
        self._last_export_at: str | None = None
        self._last_export_monotonic: float | None = None
        self._last_export_error: str | None = None
        self._export_pending = False
        self._export_lock = threading.Lock()
        self.max_closes = max_closes
        self.compact_factor = compact_factor
        self.compact_min_bytes = compact_min_bytes
        self._lock = threading.RLock()
        self._latest_by_symbol: dict[tuple[str, str], LatestMarketSnapshot] = {}
        self._live_symbols_cache: tuple[Any, dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]] | None = None
        # (inode, size, mtime_ns) of the journal exactly as this store last
        # read or wrote it; None forces a full re-parse under the next lock.
        self._journal_signature: tuple[int, int, int] | None = None
        self._published_journal_state: (
            tuple[dict[tuple[str, str], LatestMarketSnapshot], tuple[int, int, int] | None] | None
        ) = None
        self._shadow_dirty_minute_bares: set[str] = set()
        self._dual_stale_sqlite_sig: str | None = None
        self._require_dual_mode_switch = False
        # Incremental read position: inode, consumed byte offset (always just past a
        # newline), consumed line count, and the sha256 hasher over bytes [0, offset).
        # The full-prefix hash proves the entire consumed prefix is unchanged even
        # after an in-place compaction on the same inode.
        self._consumed: tuple[int, int, int, Any] | None = None
        self._appended_lines = 0
        # Bytes of the newest line per live key; None until first needed.
        self._line_bytes: dict[tuple[str, str], int] | None = None
        self._last_compaction_at: str | None = None
        self._last_compaction_error: str | None = None
        # Optional active-universe hooks (snapshot_universe.py): ``admission`` decides which
        # symbols the daily projection keeps; ``stats_extra`` adds universe state to journal_stats.
        self.admission: Callable[[str], bool] | None = None
        self.stats_extra: Callable[[], Mapping[str, Any]] | None = None
        if mode != "journal":
            with _sqlite_errors("open"):
                self._backend = SqliteSnapshotBackend(self.sqlite_path)
                # A reader call re-acquires the GIL several times (sqlite step, inflate, parse); against a
                # CPU-bound ingest thread each wait is one switch interval (default 5 ms). Only ever lower it.
                if sys.getswitchinterval() > _READER_SWITCH_INTERVAL_SECONDS:
                    sys.setswitchinterval(_READER_SWITCH_INTERVAL_SECONDS)
        if mode == "sqlite":
            try:
                self._seed_sqlite_from_journal()
            except BaseException:
                self._backend.close()
                raise
        else:
            try:
                self._reload_journal()
                self.compact(force=False)  # startup: same size trigger as every append
                if mode == "dual":
                    self._require_dual_mode_switch = True
                    try:
                        self._dual_resync()
                    finally:
                        self._require_dual_mode_switch = False
            except BaseException:
                if self._backend is not None:
                    self._backend.close()
                raise

    @staticmethod
    def _signature(fd: int) -> tuple[int, int, int]:
        status = os.fstat(fd)
        return (status.st_ino, status.st_size, status.st_mtime_ns)

    def _invalidate(self) -> None:
        self._journal_signature = None
        self._published_journal_state = None
        self._consumed = None
        self._line_bytes = None

    @staticmethod
    def _open_exclusive(path: Path):
        """Open read/write without O_APPEND so one fd serves append and compaction."""
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
        try:
            return os.fdopen(fd, "r+", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _hash_fd_range(fd: int, start: int, end: int, base_hash: Any | None = None) -> Any | None:
        if start < 0 or end < start:
            return None
        digest = sha256() if base_hash is None else base_hash.copy()
        pos = start
        while pos < end:
            chunk = os.pread(fd, min(_COMPACT_CHUNK_BYTES, end - pos), pos)
            if not chunk:
                return None
            digest.update(chunk)
            pos += len(chunk)
        return digest

    def _mark_consumed(
        self,
        fd: int,
        size: int,
        lines: int,
        *,
        prefix_hash: Any | None = None,
        prefix_offset: int = 0,
    ) -> None:
        """Record that journal bytes [0, size) are folded into memory (size is at a line end)."""
        if prefix_hash is not None and 0 <= prefix_offset <= size:
            digest = self._hash_fd_range(fd, prefix_offset, size, prefix_hash)
        else:
            digest = self._hash_fd_range(fd, 0, size)
        if digest is None:
            self._consumed = None
            return
        self._consumed = (os.fstat(fd).st_ino, size, lines, digest)

    def _fold_new_lines(
        self, current: dict[tuple[str, str], LatestMarketSnapshot], lines: Iterable[str]
    ) -> None:
        """Apply appended lines on top of ``current`` using the unchanged journal reader.

        The reader only builds a map from scratch, so runs of snapshot lines are parsed as one
        batch (last line per key wins) and a withdrawal tombstone, which that map cannot
        express, is validated by the same reader and then applied here in order.
        """
        run: list[str] = []
        for text in lines:
            if '"withdrawn"' not in text:
                run.append(text)
                continue
            if run:
                current.update(_market_snapshots_from_lines(run, path=self.path))
                run = []
            parsed = _market_snapshots_from_lines([text], path=self.path)
            if parsed:
                current.update(parsed)
                continue
            if text.strip():
                state = json.loads(text)["state"]
                current.pop(
                    (_market_snapshot_symbol(state["symbol"]), _snapshot_dataset(state["dataset"])), None
                )
        if run:
            current.update(_market_snapshots_from_lines(run, path=self.path))

    def _sync_locked(self, fd: int) -> dict[tuple[str, str], LatestMarketSnapshot]:
        """Fold journal bytes not yet consumed into a copy of memory; full rebuild if the prefix changed.

        Caller holds a flock.  Only newline-terminated rows are consumed, so a writer's
        partial tail is read once, after it is finished.
        """
        status = os.fstat(fd)
        size = status.st_size
        sig = (status.st_ino, size, status.st_mtime_ns)
        base: dict[tuple[str, str], LatestMarketSnapshot] | None = None
        prefix_hash: Any | None = None
        offset = lines = 0
        if self._consumed is not None:
            inode, consumed_offset, consumed_lines, expected_hash = self._consumed
            if (
                inode == status.st_ino
                and consumed_offset <= size
                # Same bytes, new mtime: a same-size rewrite, never an append.
                and (size > consumed_offset or sig == self._journal_signature)
            ):
                verified_hash = self._hash_fd_range(fd, 0, consumed_offset)
                if verified_hash is not None and verified_hash.digest() == expected_hash.digest():
                    base = dict(self._latest_by_symbol)
                    prefix_hash = verified_hash
                    offset = consumed_offset
                    lines = consumed_lines
        end, count = offset, lines

        def _counted() -> Iterable[str]:
            nonlocal end, count
            for line_end, text in _complete_journal_lines(fd, offset, size):
                end = line_end
                count += 1
                yield text

        if base is not None:
            try:
                current = base
                self._fold_new_lines(current, _counted())
            except MarketSnapshotStateError:
                # Re-read from zero so the failure carries the exact line number of a fresh read.
                base = None
                prefix_hash = None
                offset = lines = end = count = 0
        if base is None:
            current = _market_snapshots_from_lines(_counted(), path=self.path)
        if base is None or end != offset:
            self._line_bytes = None
        if base is not None and prefix_hash is not None:
            self._mark_consumed(fd, end, count, prefix_hash=prefix_hash, prefix_offset=offset)
        else:
            self._mark_consumed(fd, end, count)
        self._journal_signature = sig
        self._publish(dict(current))
        return current

    def _current_locked(self, handle: Any) -> dict[tuple[str, str], LatestMarketSnapshot]:
        """Latest state under the exclusive lock; parse only bytes appended since the last read."""
        fd = handle.fileno()
        if self._journal_signature is not None and self._signature(fd) == self._journal_signature:
            return dict(self._latest_by_symbol)
        return self._sync_locked(fd)

    @staticmethod
    def _envelope_line(state: Mapping[str, Any]) -> str:
        return _canonical_json(
            {
                "state": state,
                "checksum_algorithm": MARKET_SNAPSHOT_CHECKSUM_ALGORITHM,
                "checksum": _checksum(state),
            }
        )

    def _note_line(self, key: tuple[str, str], line: str | None) -> None:
        self._appended_lines += 1
        if self._line_bytes is None:
            return
        if line is None:
            self._line_bytes.pop(key, None)
        else:
            self._line_bytes[key] = len(line.encode("utf-8")) + 1

    def _commit_locked(
        self, handle: Any, current: dict[tuple[str, str], LatestMarketSnapshot]
    ) -> None:
        handle.flush()
        fd = handle.fileno()
        os.fsync(fd)
        previous = self._consumed
        status = os.fstat(fd)
        self._journal_signature = (status.st_ino, status.st_size, status.st_mtime_ns)
        self._publish(current)
        # _current_locked synced to EOF under this lock, so our appended lines are the
        # only new bytes and each ends with a newline.
        if previous is not None:
            if previous[0] == status.st_ino and previous[1] <= status.st_size:
                self._mark_consumed(
                    fd,
                    status.st_size,
                    previous[2] + self._appended_lines,
                    prefix_hash=previous[3],
                    prefix_offset=previous[1],
                )
            else:
                self._mark_consumed(fd, status.st_size, previous[2] + self._appended_lines)
        self._appended_lines = 0
        self._maybe_compact_locked(fd, current)

    def _maybe_compact_locked(
        self, fd: int, current: Mapping[tuple[str, str], LatestMarketSnapshot]
    ) -> None:
        size = os.fstat(fd).st_size
        if size <= self.compact_min_bytes:
            return
        if self._line_bytes is None:
            self._line_bytes = {
                key: len(self._envelope_line(snapshot.to_dict()).encode("utf-8")) + 1
                for key, snapshot in current.items()
            }
        if size <= self.compact_factor * max(sum(self._line_bytes.values()), 1):
            return
        try:
            kept = _compact_journal_in_place(fd, path=self.path)
        except OSError:
            # Every intermediate state is a valid journal; just stop and re-read next time.
            self._invalidate()
            return
        self._line_bytes = kept
        self._journal_signature = self._signature(fd)
        self._published_journal_state = (self._latest_by_symbol, self._journal_signature)
        if os.fstat(fd).st_size != size:
            self._mark_consumed(fd, os.fstat(fd).st_size, len(kept))
        self._last_compaction_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    def compact(self, *, force: bool = True) -> bool:
        """Compact now (startup hook); reuses ``_compact_journal_in_place``, never a second path."""
        if self.store_mode == "sqlite":
            return False  # the journal file is a one-line-per-key export; SQLite replaces rows in place
        with self._lock:
            if not self.path.exists():
                return False
            try:
                with self._open_exclusive(self.path) as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        before = os.fstat(handle.fileno()).st_size
                        current = self._current_locked(handle)
                        pre_compact_sig = self._journal_signature
                        if not force:
                            self._maybe_compact_locked(handle.fileno(), current)
                            self._advance_dual_minute_sig_after_compact(pre_compact_sig)
                            return False
                        kept = _compact_journal_in_place(handle.fileno(), path=self.path)
                        after = os.fstat(handle.fileno()).st_size
                        self._line_bytes = kept
                        self._journal_signature = self._signature(handle.fileno())
                        if after != before:
                            self._mark_consumed(handle.fileno(), after, len(kept))
                        self._publish(dict(current))
                        self._advance_dual_minute_sig_after_compact(pre_compact_sig)
                        if after < before:
                            self._last_compaction_at = (
                                datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                            )
                        self._last_compaction_error = None
                        return after < before
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except (MarketSnapshotStateError, OSError, UnicodeError) as exc:
                self._invalidate()
                self._last_compaction_error = f"compaction failed: {type(exc).__name__}"
                return False

    def journal_stats(self) -> dict[str, Any]:
        """Journal size readback; ``warning`` precedes the deployment capture bound."""
        try:
            consumed = self._consumed  # one reference read; the tuple is replaced, never edited
            if self.store_mode != "sqlite" and consumed is not None:
                # Size and line count as of this store's last sync or write.  The health endpoint
                # reads memory only: no stat, no 500 MB scan, nothing that waits on a fsync or an
                # in-place compaction.  A foreign writer shows up after the next sync.
                size, lines = consumed[1], consumed[2]
            else:
                size = self.path.stat().st_size
                lines = 0
                if self.store_mode != "sqlite":  # the sqlite-mode file is the compat export: one line per key
                    with self.path.open("rb") as handle:
                        lines = sum(1 for raw in handle if raw.strip())
        except OSError:
            size, lines = 0, 0
        current_stats = self.snapshot_current_stats()
        stats: dict[str, Any] = {
            "store_mode": self.store_mode,
            "journal_bytes": size,
            "journal_lines": lines,
            "live_snapshot_count": current_stats.get("record_count", len(self._latest_by_symbol))
            if self.store_mode == "sqlite"
            else len(self._latest_by_symbol),
            "last_compaction_at": self._last_compaction_at,
            "capture_bound_bytes": MARKET_SNAPSHOT_CAPTURE_BOUND_BYTES,
            "warn_bytes": MARKET_SNAPSHOT_WARN_BYTES,
            "warning": "journal_near_capture_bound" if size >= MARKET_SNAPSHOT_WARN_BYTES else None,
        }
        if self.store_mode != "journal":
            stats["snapshot_current"] = current_stats
        if self._last_compaction_error:
            stats["last_compaction_error"] = self._last_compaction_error
        if self.stats_extra is not None:
            try:
                stats["snapshot_universe"] = dict(self.stats_extra())
            except Exception as exc:  # stats must never fail the health surface
                stats["snapshot_universe"] = {"state": "unreadable", "reason": f"stats_failed:{type(exc).__name__}"}
        return stats

    def reload(self) -> dict[tuple[str, str], LatestMarketSnapshot]:
        """Every live snapshot by (symbol, dataset): the journal's view, or SQLite's in ``sqlite`` mode."""
        if self.store_mode == "sqlite":
            return self._sqlite_snapshots()
        snapshots = self._reload_journal()
        if self.store_mode == "dual":
            snapshots = self._dual_resync()
        return snapshots

    def _reload_journal(self) -> dict[tuple[str, str], LatestMarketSnapshot]:
        with self._lock:
            if not self.path.exists():
                self._latest_by_symbol = {}
                self._invalidate()
                return {}
            try:
                with self.path.open("rb") as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                    try:
                        snapshots = self._sync_locked(handle.fileno())
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except MarketSnapshotStateError:
                self._latest_by_symbol = {}
                self._invalidate()
                raise
            except (OSError, UnicodeError) as exc:
                self._latest_by_symbol = {}
                self._invalidate()
                raise MarketSnapshotStateError(
                    f"market snapshot log is unreadable: {self.path}"
                ) from exc
            return dict(snapshots)

    # -- SQLite current-record backend (modes ``dual`` and ``sqlite``) ----------------------
    def _sqlite_snapshots(self) -> dict[tuple[str, str], LatestMarketSnapshot]:
        with _sqlite_errors("read"):
            return {key: _snapshot_from_row(key, row) for key, row in self._backend.iter_records()}

    @staticmethod
    def _sqlite_tx_keys(tx: Any, dataset: str) -> list[tuple[str, str]]:
        """Read live keys for ``dataset`` from the open write transaction connection."""
        try:
            rows = tx._conn.execute(
                "SELECT symbol, dataset FROM snapshot_current WHERE dataset=? ORDER BY symbol",
                (dataset,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise SnapshotStoreError(f"snapshot current store read failed: {exc}") from exc
        return [(s, d) for s, d in rows]

    def _sqlite_get_bare_minute(self, bare: str) -> LatestMarketSnapshot | None:
        """Resolve bare-code uniqueness and fetch the row in one SQLite WAL read snapshot."""
        prefix = f"{bare}."
        upper = f"{bare}/"
        with _sqlite_errors("read"):
            try:
                rows = self._backend._rconn().execute(
                    "SELECT symbol, digest, record, observed_at FROM snapshot_current"
                    " WHERE symbol >= ? AND symbol < ? AND dataset = ?"
                    " ORDER BY symbol",
                    (prefix, upper, MINUTE_SNAPSHOT_DATASET),
                ).fetchall()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"snapshot current store read failed: {exc}") from exc
        verified: list[LatestMarketSnapshot] = []
        for sym, digest, record, observed_at in rows:
            if not (_is_proven_tw_minute_symbol(sym) and _minute_symbol_parts(sym)[0] == bare):
                continue
            snap = _snapshot_from_row((sym, MINUTE_SNAPSHOT_DATASET), (digest, bytes(record), observed_at))
            if _is_verified_minute_snapshot(snap):
                verified.append(snap)
        return verified[0] if len(verified) == 1 else None

    def _sqlite_get_minute(self, lookup: str) -> LatestMarketSnapshot | None:
        if not _is_proven_tw_minute_symbol(lookup):
            return None
        snap = self._sqlite_get((lookup, MINUTE_SNAPSHOT_DATASET))
        return snap if _is_verified_minute_snapshot(snap) else None

    def _sqlite_get(self, key: tuple[str, str]) -> LatestMarketSnapshot | None:
        with _sqlite_errors("read"):
            row = self._backend.get(*key)
        return None if row is None else _snapshot_from_row(key, row)

    def _push_snapshots(
        self,
        snapshots: Mapping[tuple[str, str], LatestMarketSnapshot],
        deletes: Sequence[tuple[str, str]] = (),
        *,
        dual_minute_sig: str | None = None,
    ) -> None:
        """Write rows in transactions of at most 500 keys (a collector batch)."""
        items = [(key, _snapshot_row(snap)) for key, snap in snapshots.items()]
        with _sqlite_errors("write"):
            if dual_minute_sig is not None and len(items) + len(deletes) <= 500:
                with self._backend.transaction() as tx:
                    for key, row in items:
                        tx.put(key, row)
                    for key in deletes:
                        tx.delete(key)
                    tx._conn.execute(
                        "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                        (_SQLITE_DUAL_MINUTE_SIG_META_KEY, dual_minute_sig),
                    )
                    tx._conn.execute(
                        "DELETE FROM snapshot_meta WHERE k=?",
                        (_SQLITE_INITIALIZED_META_KEY,),
                    )
                if items or deletes:
                    self._backend.maintain()
                return
            if items and deletes and len(items) + len(deletes) <= 500:
                self._backend.apply(dict(items), deletes)
                return
            if dual_minute_sig is not None:
                with self._backend.transaction() as tx:
                    tx._conn.execute(
                        "INSERT OR IGNORE INTO snapshot_meta(k, v) VALUES (?, '')",
                        (_SQLITE_DUAL_MINUTE_SIG_META_KEY,),
                    )
                    tx._conn.execute(
                        "DELETE FROM snapshot_meta WHERE k=?",
                        (_SQLITE_INITIALIZED_META_KEY,),
                    )
            for start in range(0, len(items), 500):
                self._backend.apply(dict(items[start : start + 500]))
            for start in range(0, len(deletes), 500):
                self._backend.apply({}, deletes[start : start + 500])
            if dual_minute_sig is not None:
                with self._backend.transaction() as tx:
                    tx._conn.execute(
                        "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                        (_SQLITE_DUAL_MINUTE_SIG_META_KEY, dual_minute_sig),
                    )
                    tx._conn.execute(
                        "DELETE FROM snapshot_meta WHERE k=?",
                        (_SQLITE_INITIALIZED_META_KEY,),
                    )

    @staticmethod
    def _format_journal_signature(signature: tuple[int, int, int] | None) -> str | None:
        if signature is None:
            return None
        return f"{signature[0]}:{signature[1]}:{signature[2]}"

    @staticmethod
    def _parse_journal_signature(signature: str | None) -> tuple[int, int, int] | None:
        if not signature:
            return None
        parts = signature.split(":")
        if len(parts) != 3:
            return None
        try:
            return (int(parts[0]), int(parts[1]), int(parts[2]))
        except ValueError:
            return None

    def _record_dual_stale_sqlite_sig(self) -> None:
        if self.store_mode != "dual":
            return
        try:
            sqlite_sig = self._sqlite_dual_minute_sig()
        except MarketSnapshotStateError:
            return
        if sqlite_sig != self._format_journal_signature(self._journal_signature):
            self._dual_stale_sqlite_sig = "" if sqlite_sig is None else sqlite_sig

    def _note_dual_sqlite_lag(
        self, sqlite_sig_before: str | None, synced_sig: tuple[int, int, int] | None
    ) -> None:
        synced_sig_str = self._format_journal_signature(synced_sig)
        if synced_sig_str is None:
            return
        try:
            sqlite_sig_after = self._sqlite_dual_minute_sig()
        except MarketSnapshotStateError:
            return
        if sqlite_sig_after == synced_sig_str:
            self._dual_stale_sqlite_sig = None
        elif sqlite_sig_after == sqlite_sig_before:
            self._dual_stale_sqlite_sig = "" if sqlite_sig_after is None else sqlite_sig_after

    def _dual_sqlite_is_verified_fresh(self, sqlite_sig: str | None) -> bool:
        sig_key = "" if sqlite_sig is None else sqlite_sig
        if self._dual_stale_sqlite_sig is not None and self._dual_stale_sqlite_sig == sig_key:
            return False
        if self._shadow_dirty_minute_bares and self._dual_stale_sqlite_sig is None:
            return False
        parsed_sig = self._parse_journal_signature(sqlite_sig)
        if parsed_sig is None:
            return False
        s_ino, s_size, _s_mtime = parsed_sig
        if s_size < 0:
            return False
        prefix_minute_digests: dict[str, str] | None = None
        for _attempt in range(3):
            try:
                with self.path.open("rb") as handle:
                    fd = handle.fileno()
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False
                    try:
                        try:
                            path_stat = os.stat(self.path)
                        except FileNotFoundError:
                            return False
                        st = os.fstat(fd)
                        if (path_stat.st_dev, path_stat.st_ino) != (st.st_dev, st.st_ino):
                            continue
                        if st.st_ino != s_ino or st.st_size <= s_size:
                            return False
                        if s_size > 0 and os.pread(fd, 1, s_size - 1) != b"\n":
                            return False
                        for _end, text in _complete_journal_lines(fd, s_size, st.st_size):
                            if not text.strip():
                                continue
                            try:
                                parsed = _market_snapshots_from_lines([text], path=self.path)
                                if parsed:
                                    if any(ds == MINUTE_SNAPSHOT_DATASET for _sym, ds in parsed):
                                        self._dual_stale_sqlite_sig = sig_key
                                        return False
                                    continue
                                state = json.loads(text)["state"]
                                if _snapshot_dataset(state["dataset"]) == MINUTE_SNAPSHOT_DATASET:
                                    self._dual_stale_sqlite_sig = sig_key
                                    return False
                            except (MarketSnapshotStateError, KeyError, TypeError, ValueError, UnicodeError):
                                continue
                        prefix_snaps = _market_snapshots_from_lines(
                            (text for _end, text in _complete_journal_lines(fd, 0, s_size)),
                            path=self.path,
                        )
                        prefix_minute_digests = {
                            sym: _window_digest(snap.to_compact_dict())
                            for (sym, ds), snap in prefix_snaps.items()
                            if ds == MINUTE_SNAPSHOT_DATASET
                        }
                        break
                    finally:
                        fcntl.flock(fd, fcntl.LOCK_UN)
            except (MarketSnapshotStateError, OSError, UnicodeError):
                return False
        if prefix_minute_digests is None:
            return False
        try:
            sqlite_minute_digests = self._sqlite_dataset_digests(MINUTE_SNAPSHOT_DATASET)
        except MarketSnapshotStateError:
            return False
        if prefix_minute_digests != sqlite_minute_digests:
            self._dual_stale_sqlite_sig = sig_key
            return False
        return True

    def _disk_journal_signature(self) -> tuple[int, int, int] | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_ino, st.st_size, st.st_mtime_ns)

    def _sqlite_dual_minute_sig(self, conn: sqlite3.Connection | None = None) -> str | None:
        with _sqlite_errors("read"):
            try:
                target = self._backend._rconn() if conn is None else conn
                rows = target.execute(
                    "SELECT v FROM snapshot_meta WHERE k=?",
                    (_SQLITE_DUAL_MINUTE_SIG_META_KEY,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"snapshot current store read failed: {exc}") from exc
        return None if not rows else str(rows[0][0])

    def _advance_dual_minute_sig_after_compact(self, pre_compact_sig: tuple[int, int, int] | None) -> None:
        if self.store_mode != "dual" or self._journal_signature == pre_compact_sig:
            return
        pre_sig_str = self._format_journal_signature(pre_compact_sig)
        post_sig_str = self._format_journal_signature(self._journal_signature)
        if pre_sig_str is None or post_sig_str is None:
            return
        try:
            if self._sqlite_dual_minute_sig() == pre_sig_str:
                self._push_snapshots({}, (), dual_minute_sig=post_sig_str)
        except MarketSnapshotStateError:
            pass

    @staticmethod
    def _snapshots_differ(
        a: LatestMarketSnapshot | None, b: LatestMarketSnapshot | None
    ) -> bool:
        return (a is None) != (b is None) or (a is not None and a.to_dict() != b.to_dict())

    def _journal_minute_view(
        self,
        published: Mapping[tuple[str, str], LatestMarketSnapshot],
        lookup: str,
        *,
        is_bare: bool,
    ) -> LatestMarketSnapshot | None:
        if is_bare:
            j_key = self._resolve_minute_key_journal(published, lookup)
            snap = None if j_key is None else published.get((j_key, MINUTE_SNAPSHOT_DATASET))
            return snap if _is_verified_minute_snapshot(snap) else None
        if not _is_proven_tw_minute_symbol(lookup):
            return None
        snap = published.get((lookup, MINUTE_SNAPSHOT_DATASET))
        return snap if _is_verified_minute_snapshot(snap) else None

    def _dual_sync_journal_for_read(
        self,
    ) -> tuple[dict[tuple[str, str], LatestMarketSnapshot], tuple[int, int, int] | None] | None:
        """Sync the journal view for a stale ``dual`` minute read without blocking on ``self._lock`` or ``flock``."""
        acquired = self._lock.acquire(blocking=False)
        try:
            for _attempt in range(3):
                try:
                    with self.path.open("rb") as handle:
                        fd = handle.fileno()
                        try:
                            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        except BlockingIOError:
                            return None
                        try:
                            try:
                                path_stat = os.stat(self.path)
                            except FileNotFoundError:
                                return None
                            status = os.fstat(fd)
                            if (path_stat.st_dev, path_stat.st_ino) != (status.st_dev, status.st_ino):
                                continue
                            if acquired:
                                current = self._sync_locked(fd)
                                return current, self._journal_signature
                            current = _market_snapshots_from_lines(
                                (text for _end, text in _complete_journal_lines(fd, 0, status.st_size)),
                                path=self.path,
                            )
                            return current, (status.st_ino, status.st_size, status.st_mtime_ns)
                        finally:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                except (MarketSnapshotStateError, OSError, UnicodeError):
                    return None
            return None
        finally:
            if acquired:
                self._lock.release()

    def _sqlite_init_state(self, conn: sqlite3.Connection | None = None) -> str | None:
        with _sqlite_errors("read"):
            try:
                target = self._backend._rconn() if conn is None else conn
                rows = target.execute(
                    "SELECT v FROM snapshot_meta WHERE k=?",
                    (_SQLITE_INITIALIZED_META_KEY,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"snapshot current store read failed: {exc}") from exc
        if not rows:
            return None
        state = rows[0][0]
        if state in (_SQLITE_INITIALIZED_DONE, _SQLITE_INITIALIZED_SEEDING):
            return state
        raise MarketSnapshotStateError(f"unsupported sqlite_initialized state: {state!r}")

    def _sqlite_mode_state(self, conn: sqlite3.Connection | None = None) -> tuple[str | None, str | None, bool]:
        """Read ``(sqlite_initialized, dual_minute_journal_sig, has_rows)`` in one WAL snapshot."""
        with _sqlite_errors("read"):
            try:
                target = self._backend._rconn() if conn is None else conn
                rows = target.execute(
                    "SELECT k, v FROM snapshot_meta WHERE k IN (?, ?)"
                    " UNION ALL SELECT '__has_rows__', CASE WHEN EXISTS(SELECT 1 FROM snapshot_current) THEN '1' ELSE '0' END",
                    (_SQLITE_INITIALIZED_META_KEY, _SQLITE_DUAL_MINUTE_SIG_META_KEY),
                ).fetchall()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"snapshot current store read failed: {exc}") from exc
        meta = dict(rows)
        state = meta.get(_SQLITE_INITIALIZED_META_KEY)
        if state is not None and state not in (_SQLITE_INITIALIZED_DONE, _SQLITE_INITIALIZED_SEEDING):
            raise MarketSnapshotStateError(f"unsupported sqlite_initialized state: {state!r}")
        dual_sig = meta.get(_SQLITE_DUAL_MINUTE_SIG_META_KEY)
        return state, (None if dual_sig is None else str(dual_sig)), meta.get("__has_rows__") == "1"

    def _dual_allows_journal_write(self, conn: sqlite3.Connection | None = None) -> bool:
        """True when a future ``sqlite`` startup is guaranteed to reconcile SQLite against the journal."""
        init_state, dual_sig, has_rows = self._sqlite_mode_state(conn)
        return init_state is None and (dual_sig is not None or not has_rows)

    def _ensure_dual_mode_persisted(self) -> None:
        """Persist the dual-mode shadow marker in SQLite before accepting journal writes."""
        if self.store_mode != "dual" or self._dual_allows_journal_write():
            return
        with _sqlite_errors("write"), self._backend.transaction() as tx:
            tx._conn.execute(
                "INSERT OR IGNORE INTO snapshot_meta(k, v) VALUES (?, '')",
                (_SQLITE_DUAL_MINUTE_SIG_META_KEY,),
            )
            tx._conn.execute(
                "DELETE FROM snapshot_meta WHERE k=?",
                (_SQLITE_INITIALIZED_META_KEY,),
            )

    def _sqlite_is_initialized(self) -> bool:
        return self._sqlite_init_state() == _SQLITE_INITIALIZED_DONE

    def _mark_sqlite_initialized(self) -> None:
        with _sqlite_errors("write"), self._backend.transaction() as tx:
            tx._conn.execute(
                "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                (_SQLITE_INITIALIZED_META_KEY, _SQLITE_INITIALIZED_DONE),
            )
            tx._conn.execute(
                "DELETE FROM snapshot_meta WHERE k=?",
                (_SQLITE_DUAL_MINUTE_SIG_META_KEY,),
            )

    @contextmanager
    def _seed_journal_lock(self):
        resolved_db = self.sqlite_path.resolve()
        tid = threading.get_ident()
        with _ACTIVE_SQLITE_SEEDS_LOCK:
            if _ACTIVE_SQLITE_SEEDS.get(resolved_db) == tid:
                raise MarketSnapshotWriteBusy(
                    "snapshot current store initial seed is already in progress on this thread; retry"
                )
        timeout_seconds = max(float(self._backend.busy_timeout_ms) / 1000.0, 0.0)
        deadline = time.monotonic() + timeout_seconds
        handle = None
        while True:
            if self._sqlite_is_initialized():
                yield None
                return
            try:
                candidate = self.path.open("rb")
            except FileNotFoundError:
                yield None
                return
            try:
                fcntl.flock(candidate.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                candidate.close()
                if time.monotonic() >= deadline:
                    raise MarketSnapshotWriteBusy(
                        f"snapshot current store initial seed is busy (lock held > {self._backend.busy_timeout_ms} ms); retry"
                    )
                time.sleep(0.005)
                continue
            except BaseException:
                candidate.close()
                raise
            try:
                path_stat = os.stat(self.path)
            except FileNotFoundError:
                try:
                    fcntl.flock(candidate.fileno(), fcntl.LOCK_UN)
                finally:
                    candidate.close()
                yield None
                return
            fd_stat = os.fstat(candidate.fileno())
            if (path_stat.st_dev, path_stat.st_ino) != (fd_stat.st_dev, fd_stat.st_ino):
                try:
                    fcntl.flock(candidate.fileno(), fcntl.LOCK_UN)
                finally:
                    candidate.close()
                continue
            with _ACTIVE_SQLITE_SEEDS_LOCK:
                if _ACTIVE_SQLITE_SEEDS.get(resolved_db) == tid:
                    try:
                        fcntl.flock(candidate.fileno(), fcntl.LOCK_UN)
                    finally:
                        candidate.close()
                    raise MarketSnapshotWriteBusy(
                        "snapshot current store initial seed is already in progress on this thread; retry"
                    )
                _ACTIVE_SQLITE_SEEDS[resolved_db] = tid
            handle = candidate
            break
        try:
            yield handle
        finally:
            if handle is not None:
                with _ACTIVE_SQLITE_SEEDS_LOCK:
                    if _ACTIVE_SQLITE_SEEDS.get(resolved_db) == tid:
                        _ACTIVE_SQLITE_SEEDS.pop(resolved_db, None)
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()

    def _seed_sqlite_from_journal(self) -> None:
        """First start in ``sqlite`` mode: an uninitialized empty database or ``dual`` shadow
        (``dual_minute_journal_sig`` present) verifies and reconciles against the locked journal;
        once initialized (or already populated without dual metadata), SQLite is the record even
        when emptied by withdrawals."""
        with self._lock:
            try:
                if self._sqlite_is_initialized():
                    return
                for _attempt in range(3):
                    if self._sqlite_is_initialized():
                        return
                    with self._seed_journal_lock() as handle:
                        if self._sqlite_is_initialized():
                            return
                        if handle is None:
                            retry_lock = False
                            with _sqlite_errors("write"), self._backend.transaction() as tx:
                                state = self._sqlite_init_state(tx._conn)
                                dual_sig = self._sqlite_dual_minute_sig(tx._conn)
                                if state == _SQLITE_INITIALIZED_DONE:
                                    return
                                if state == _SQLITE_INITIALIZED_SEEDING:
                                    if self.path.exists():
                                        retry_lock = True
                                    else:
                                        raise MarketSnapshotStateError(
                                            f"market snapshot initial seed is incomplete and journal is missing: {self.path}"
                                        )
                                elif dual_sig is not None:
                                    if self.path.exists():
                                        retry_lock = True
                                    else:
                                        raise MarketSnapshotStateError(
                                            f"market snapshot dual shadow cannot verify freshness because journal is missing: {self.path}"
                                        )
                                else:
                                    count = tx._conn.execute("SELECT COUNT(*) FROM snapshot_current").fetchone()[0]
                                    if count > 0 or not self.path.exists():
                                        tx._conn.execute(
                                            "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                                            (_SQLITE_INITIALIZED_META_KEY, _SQLITE_INITIALIZED_DONE),
                                        )
                                        return
                                    retry_lock = True
                            if retry_lock:
                                continue
                        with _sqlite_errors("write"), self._backend.transaction() as tx:
                            state = self._sqlite_init_state(tx._conn)
                            dual_sig = self._sqlite_dual_minute_sig(tx._conn)
                            if state == _SQLITE_INITIALIZED_DONE:
                                return
                            count = tx._conn.execute("SELECT COUNT(*) FROM snapshot_current").fetchone()[0]
                            if state is None and dual_sig is None and count > 0:
                                tx._conn.execute(
                                    "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                                    (_SQLITE_INITIALIZED_META_KEY, _SQLITE_INITIALIZED_DONE),
                                )
                                return
                        try:
                            snapshots = self._sync_locked(handle.fileno())
                        except MarketSnapshotStateError:
                            raise
                        except (OSError, UnicodeError) as exc:
                            raise MarketSnapshotStateError(
                                f"market snapshot log is unreadable: {self.path}"
                            ) from exc
                        expected_digests = {
                            key: _window_digest(snap.to_compact_dict())
                            for key, snap in snapshots.items()
                        }
                        with _sqlite_errors("read"):
                            stored_digests = self._backend.digests()
                        changed_items = [
                            (key, _snapshot_row(snap))
                            for key, snap in snapshots.items()
                            if stored_digests.get(key) != expected_digests[key]
                        ]
                        extra_deletes = [key for key in stored_digests if key not in expected_digests]
                        with _sqlite_errors("write"):
                            if len(changed_items) + len(extra_deletes) <= 500:
                                with self._backend.transaction() as tx:
                                    state = self._sqlite_init_state(tx._conn)
                                    dual_sig = self._sqlite_dual_minute_sig(tx._conn)
                                    if state == _SQLITE_INITIALIZED_DONE:
                                        return
                                    count = tx._conn.execute("SELECT COUNT(*) FROM snapshot_current").fetchone()[0]
                                    if state is None and dual_sig is None and count > 0:
                                        tx._conn.execute(
                                            "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                                            (_SQLITE_INITIALIZED_META_KEY, _SQLITE_INITIALIZED_DONE),
                                        )
                                        return
                                    for key, row in changed_items:
                                        tx.put(key, row)
                                    for key in extra_deletes:
                                        tx.delete(key)
                                    actual_digests = {
                                        (s, d): g
                                        for s, d, g in tx._conn.execute(
                                            "SELECT symbol, dataset, digest FROM snapshot_current"
                                        )
                                    }
                                    if actual_digests != expected_digests:
                                        raise MarketSnapshotStateError(
                                            "market snapshot initial seed verification mismatch"
                                        )
                                    tx._conn.execute(
                                        "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                                        (_SQLITE_INITIALIZED_META_KEY, _SQLITE_INITIALIZED_DONE),
                                    )
                                    tx._conn.execute(
                                        "DELETE FROM snapshot_meta WHERE k=?",
                                        (_SQLITE_DUAL_MINUTE_SIG_META_KEY,),
                                    )
                                if changed_items or extra_deletes:
                                    self._backend.maintain()
                            else:
                                with self._backend.transaction() as tx:
                                    state = self._sqlite_init_state(tx._conn)
                                    dual_sig = self._sqlite_dual_minute_sig(tx._conn)
                                    if state == _SQLITE_INITIALIZED_DONE:
                                        return
                                    count = tx._conn.execute("SELECT COUNT(*) FROM snapshot_current").fetchone()[0]
                                    if state is None and dual_sig is None and count > 0:
                                        tx._conn.execute(
                                            "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                                            (_SQLITE_INITIALIZED_META_KEY, _SQLITE_INITIALIZED_DONE),
                                        )
                                        return
                                    tx._conn.execute(
                                        "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                                        (_SQLITE_INITIALIZED_META_KEY, _SQLITE_INITIALIZED_SEEDING),
                                    )
                                for start in range(0, len(changed_items), 500):
                                    self._backend.apply(dict(changed_items[start : start + 500]))
                                for start in range(0, len(extra_deletes), 500):
                                    self._backend.apply({}, extra_deletes[start : start + 500])
                                with self._backend.transaction() as tx:
                                    state = self._sqlite_init_state(tx._conn)
                                    if state == _SQLITE_INITIALIZED_DONE:
                                        return
                                    if state != _SQLITE_INITIALIZED_SEEDING:
                                        raise MarketSnapshotStateError(
                                            f"market snapshot initial seed state changed unexpectedly: {state!r}"
                                        )
                                    actual_digests = {
                                        (s, d): g
                                        for s, d, g in tx._conn.execute(
                                            "SELECT symbol, dataset, digest FROM snapshot_current"
                                        )
                                    }
                                    if actual_digests != expected_digests:
                                        raise MarketSnapshotStateError(
                                            "market snapshot initial seed verification mismatch"
                                        )
                                    tx._conn.execute(
                                        "INSERT OR REPLACE INTO snapshot_meta(k, v) VALUES (?, ?)",
                                        (_SQLITE_INITIALIZED_META_KEY, _SQLITE_INITIALIZED_DONE),
                                    )
                                    tx._conn.execute(
                                        "DELETE FROM snapshot_meta WHERE k=?",
                                        (_SQLITE_DUAL_MINUTE_SIG_META_KEY,),
                                    )
                        return
                if not self._sqlite_is_initialized():
                    raise MarketSnapshotWriteBusy(
                        "snapshot current store initial seed did not converge; retry"
                    )
            finally:
                self._latest_by_symbol = {}
                self._invalidate()

    def _dual_digests(self) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], str]]:
        journal = {key: _window_digest(snap.to_compact_dict()) for key, snap in self._latest_by_symbol.items()}
        with _sqlite_errors("read"):
            return journal, self._backend.digests()

    def _dual_resync(self, *, require_mode_switch: bool | None = None) -> dict[tuple[str, str], LatestMarketSnapshot]:
        """Shadow phase: re-verify the latest journal and align SQLite under the shared exclusive flock."""
        if require_mode_switch is None:
            require_mode_switch = self._require_dual_mode_switch
        def _sync_sqlite_to_published(published: Mapping[tuple[str, str], LatestMarketSnapshot]) -> None:
            try:
                journal = {key: _window_digest(snap.to_compact_dict()) for key, snap in published.items()}
                with _sqlite_errors("read"):
                    stored = self._backend.digests()
                changed = {
                    key: snap
                    for key, snap in published.items()
                    if stored.get(key) != journal[key]
                }
                deletes = [key for key in stored if key not in journal]
                sig_str = self._format_journal_signature(self._journal_signature)
                init_state, dual_sig, _has_rows = self._sqlite_mode_state()
                if changed or deletes:
                    self._push_snapshots(changed, deletes, dual_minute_sig=sig_str)
                elif sig_str is not None and (dual_sig != sig_str or init_state is not None):
                    self._push_snapshots({}, (), dual_minute_sig=sig_str)
                with _sqlite_errors("read"):
                    stored_after = self._backend.digests()
                self._mismatch_count = sum(
                    1
                    for key in journal.keys() | stored_after.keys()
                    if journal.get(key) != stored_after.get(key)
                )
                self._shadow_error = None
                self._shadow_dirty_minute_bares.clear()
                self._dual_stale_sqlite_sig = None
            except MarketSnapshotStateError as exc:
                self._shadow_error = str(exc)
                self._mismatch_count = max(self._mismatch_count, 1)
                self._record_dual_stale_sqlite_sig()
                if require_mode_switch:
                    try:
                        allowed = self._dual_allows_journal_write()
                    except MarketSnapshotStateError:
                        allowed = False
                    if not allowed:
                        raise

        with self._lock:
            try:
                with self.path.open("rb") as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        snapshots = self._sync_locked(handle.fileno())
                        _sync_sqlite_to_published(snapshots)
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return dict(snapshots)
            except FileNotFoundError:
                self._latest_by_symbol = {}
                self._invalidate()
                try:
                    with _sqlite_errors("read"):
                        stored = self._backend.digests()
                except MarketSnapshotStateError as exc:
                    self._shadow_error = str(exc)
                    self._mismatch_count = max(self._mismatch_count, 1)
                    self._record_dual_stale_sqlite_sig()
                    if require_mode_switch:
                        raise
                    return {}
                if not stored:
                    try:
                        init_state, dual_sig, _has_rows = self._sqlite_mode_state()
                        if dual_sig is not None or init_state is not None:
                            with _sqlite_errors("write"), self._backend.transaction() as tx:
                                tx._conn.execute(
                                    "DELETE FROM snapshot_meta WHERE k IN (?, ?)",
                                    (_SQLITE_DUAL_MINUTE_SIG_META_KEY, _SQLITE_INITIALIZED_META_KEY),
                                )
                    except MarketSnapshotStateError as exc:
                        self._shadow_error = str(exc)
                        self._mismatch_count = max(self._mismatch_count, 1)
                        self._record_dual_stale_sqlite_sig()
                        if require_mode_switch:
                            try:
                                allowed = self._dual_allows_journal_write()
                            except MarketSnapshotStateError:
                                allowed = False
                            if not allowed:
                                raise
                        return {}
                    self._mismatch_count = 0
                    self._shadow_error = None
                    self._shadow_dirty_minute_bares.clear()
                    self._dual_stale_sqlite_sig = None
                    return {}
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self._open_exclusive(self.path) as handle:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                        try:
                            snapshots = self._sync_locked(handle.fileno())
                            _sync_sqlite_to_published(snapshots)
                        finally:
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    return dict(snapshots)
                except MarketSnapshotStateError:
                    self._latest_by_symbol = {}
                    self._invalidate()
                    raise
                except (OSError, UnicodeError) as exc:
                    self._latest_by_symbol = {}
                    self._invalidate()
                    raise MarketSnapshotStateError(
                        f"market snapshot log is unreadable: {self.path}"
                    ) from exc
            except MarketSnapshotStateError:
                self._latest_by_symbol = {}
                self._invalidate()
                raise
            except (OSError, UnicodeError) as exc:
                self._latest_by_symbol = {}
                self._invalidate()
                raise MarketSnapshotStateError(
                    f"market snapshot log is unreadable: {self.path}"
                ) from exc

    def _sqlite_dataset_digests(self, dataset: str) -> dict[str, str]:
        with _sqlite_errors("read"):
            try:
                rows = self._backend._rconn().execute(
                    "SELECT symbol, digest FROM snapshot_current WHERE dataset=?",
                    (dataset,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"snapshot current store read failed: {exc}") from exc
        return {sym: digest for sym, digest in rows}

    def _dual_journal_is_current(self, signature: tuple[int, int, int] | None) -> bool:
        """True when this store's published journal map still matches the journal file on disk."""
        if signature is None:
            return False
        return self._disk_journal_signature() == signature

    def _collect_stale_minute_shadow_diff(
        self,
        current: Mapping[tuple[str, str], LatestMarketSnapshot],
    ) -> tuple[dict[tuple[str, str], LatestMarketSnapshot], list[tuple[str, str]]]:
        """Compute full SQLite->journal diff for ``tw_price_1m``."""
        sqlite_minute_digests = self._sqlite_dataset_digests(MINUTE_SNAPSHOT_DATASET)
        all_minute = sorted(
            {*(sym for sym, ds in current if ds == MINUTE_SNAPSHOT_DATASET), *sqlite_minute_digests}
        )
        upserts: dict[tuple[str, str], LatestMarketSnapshot] = {}
        deletes: list[tuple[str, str]] = []
        for sym in all_minute:
            key = (sym, MINUTE_SNAPSHOT_DATASET)
            expected = current.get(key)
            stored_digest = sqlite_minute_digests.get(sym)
            if expected is None:
                if stored_digest is not None:
                    deletes.append(key)
            elif stored_digest != _window_digest(expected.to_compact_dict()):
                upserts[key] = expected
        return upserts, deletes

    def _shadow_apply_with_minute_sync(
        self,
        current: Mapping[tuple[str, str], LatestMarketSnapshot],
        *,
        pre_write_sig: tuple[int, int, int] | None,
        upserts: Mapping[tuple[str, str], LatestMarketSnapshot],
        deletes: Sequence[tuple[str, str]] = (),
    ) -> None:
        """``dual`` non-minute write: also heal SQLite minute state when the durable watermark lags."""
        if self.store_mode != "dual":
            return
        combined_upserts = dict(upserts)
        combined_deletes = list(deletes)
        dirty_bares = frozenset(self._shadow_dirty_minute_bares)
        pre_sig_str = self._format_journal_signature(pre_write_sig)
        post_sig_str = self._format_journal_signature(self._journal_signature)
        try:
            sqlite_minute_sig = self._sqlite_dual_minute_sig()
        except MarketSnapshotStateError as exc:
            self._shadow_error = str(exc)
            self._mismatch_count += max(len(combined_upserts) + len(combined_deletes), len(dirty_bares), 1)
            self._record_dual_stale_sqlite_sig()
            return
        minute_stale = bool(dirty_bares) or (pre_sig_str is not None and sqlite_minute_sig != pre_sig_str)
        if minute_stale:
            try:
                min_upserts, min_deletes = self._collect_stale_minute_shadow_diff(current)
            except MarketSnapshotStateError as exc:
                self._shadow_error = str(exc)
                self._mismatch_count += max(len(combined_upserts) + len(combined_deletes), len(dirty_bares), 1)
                self._record_dual_stale_sqlite_sig()
                return
            combined_upserts.update(min_upserts)
            delete_seen = set(combined_deletes)
            for key in min_deletes:
                if key not in delete_seen:
                    combined_deletes.append(key)
                    delete_seen.add(key)
            changed_bares = {
                _minute_symbol_parts(sym)[0] for sym, _ds in (*min_upserts, *min_deletes)
            }
            self._shadow_dirty_minute_bares.difference_update(dirty_bares - changed_bares)
        if combined_upserts or combined_deletes:
            self._shadow_apply(combined_upserts, combined_deletes)
        elif post_sig_str is not None and sqlite_minute_sig != post_sig_str:
            try:
                self._push_snapshots({}, (), dual_minute_sig=post_sig_str)
            except MarketSnapshotStateError as exc:
                self._shadow_error = str(exc)
                self._mismatch_count += 1
                self._record_dual_stale_sqlite_sig()
            else:
                self._dual_stale_sqlite_sig = None

    def _shadow_reconcile_targets(
        self,
        current: Mapping[tuple[str, str], LatestMarketSnapshot],
        *,
        dataset: str,
        target_specs: Sequence[tuple[str, frozenset[str]]],
        extra_upserts: Mapping[tuple[str, str], LatestMarketSnapshot] | None = None,
        extra_deletes: Iterable[tuple[str, str]] = (),
        pre_write_sig: tuple[int, int, int] | None = None,
    ) -> None:
        """``dual``: reconcile target keys in SQLite against the committed journal view."""
        if self.store_mode != "dual":
            return
        extra_delete_list = list(extra_deletes)
        is_minute = dataset == MINUTE_SNAPSHOT_DATASET
        dirty_bares = frozenset(self._shadow_dirty_minute_bares)
        target_bares: set[str] = set()
        if is_minute:
            target_bares.update(dirty_bares)
            for requested, _excluded in target_specs:
                target_bares.add(_minute_symbol_parts(requested)[0])
            for sym, ds in (extra_upserts or ()):
                if ds == dataset:
                    target_bares.add(_minute_symbol_parts(sym)[0])
            for sym, ds in extra_delete_list:
                if ds == dataset:
                    target_bares.add(_minute_symbol_parts(sym)[0])
        pre_sig_str = self._format_journal_signature(pre_write_sig)
        post_sig_str = self._format_journal_signature(self._journal_signature)
        try:
            sqlite_minute_sig = self._sqlite_dual_minute_sig()
        except MarketSnapshotStateError as exc:
            self._shadow_error = str(exc)
            self._mismatch_count += max(
                len(extra_upserts or ()) + len(extra_delete_list), len(target_specs), len(target_bares), 1
            )
            if is_minute:
                self._shadow_dirty_minute_bares.update(target_bares)
            self._record_dual_stale_sqlite_sig()
            return
        sig_needs_update = post_sig_str is not None and sqlite_minute_sig != post_sig_str
        sqlite_globally_stale = (
            (pre_sig_str is not None and sqlite_minute_sig != pre_sig_str)
            or (pre_sig_str is None and sqlite_minute_sig is not None)
        )
        if (
            not target_specs
            and not extra_upserts
            and not extra_delete_list
            and not dirty_bares
            and not sig_needs_update
            and not sqlite_globally_stale
        ):
            return
        try:
            sqlite_digests = self._sqlite_dataset_digests(dataset)
        except MarketSnapshotStateError as exc:
            self._shadow_error = str(exc)
            self._mismatch_count += max(
                len(extra_upserts or ()) + len(extra_delete_list), len(target_specs), len(target_bares), 1
            )
            if is_minute:
                self._shadow_dirty_minute_bares.update(target_bares)
            self._record_dual_stale_sqlite_sig()
            return
        if is_minute and pre_sig_str is None and sqlite_digests:
            sqlite_globally_stale = True
        target_symbols: set[str] = set()
        if is_minute:
            all_live = sorted({*(sym for sym, ds in current if ds == dataset), *sqlite_digests})
            if sqlite_globally_stale:
                target_symbols.update(all_live)
                target_bares.update(_minute_symbol_parts(sym)[0] for sym in target_symbols)
            else:
                for sym in all_live:
                    if _minute_symbol_parts(sym)[0] in target_bares:
                        target_symbols.add(sym)
        else:
            for requested, excluded in target_specs:
                for sym in [_market_snapshot_lookup_symbol(requested)]:
                    if _market_snapshot_lookup_symbol(sym) not in excluded:
                        target_symbols.add(sym)
        for sym, ds in (extra_upserts or ()):
            if ds == dataset:
                target_symbols.add(sym)
        for sym, ds in extra_delete_list:
            if ds == dataset:
                target_symbols.add(sym)
        shadow_upserts: dict[tuple[str, str], LatestMarketSnapshot] = {}
        shadow_deletes: list[tuple[str, str]] = []
        for sym in sorted(target_symbols):
            key = (sym, dataset)
            expected = current.get(key)
            stored_digest = sqlite_digests.get(sym)
            if expected is None:
                if stored_digest is not None:
                    shadow_deletes.append(key)
            elif stored_digest != _window_digest(expected.to_compact_dict()):
                shadow_upserts[key] = expected
        if not is_minute and (bool(dirty_bares) or sqlite_globally_stale):
            try:
                min_upserts, min_deletes = self._collect_stale_minute_shadow_diff(current)
            except MarketSnapshotStateError as exc:
                self._shadow_error = str(exc)
                self._mismatch_count += max(
                    len(shadow_upserts) + len(shadow_deletes), len(dirty_bares), 1
                )
                self._record_dual_stale_sqlite_sig()
                return
            shadow_upserts.update(min_upserts)
            delete_seen = set(shadow_deletes)
            for key in min_deletes:
                if key not in delete_seen:
                    shadow_deletes.append(key)
                    delete_seen.add(key)
            changed_min_bares = {
                _minute_symbol_parts(sym)[0] for sym, _ds in (*min_upserts, *min_deletes)
            }
            self._shadow_dirty_minute_bares.difference_update(dirty_bares - changed_min_bares)
        if is_minute:
            changed_bares = {
                _minute_symbol_parts(sym)[0] for sym, _ds in (*shadow_upserts, *shadow_deletes)
            }
            self._shadow_dirty_minute_bares.difference_update(target_bares - changed_bares)
        if shadow_upserts or shadow_deletes:
            self._shadow_apply(shadow_upserts, shadow_deletes)
        elif sig_needs_update:
            try:
                self._push_snapshots({}, (), dual_minute_sig=post_sig_str)
            except MarketSnapshotStateError as exc:
                self._shadow_error = str(exc)
                self._mismatch_count += 1
                self._record_dual_stale_sqlite_sig()
            else:
                self._dual_stale_sqlite_sig = None

    def _shadow_apply(
        self, upserts: Mapping[tuple[str, str], LatestMarketSnapshot], deletes: Sequence[tuple[str, str]]
    ) -> None:
        """``dual``: the journal commit already succeeded; mirror it into SQLite (a failure is counted, not raised)."""
        if self.store_mode != "dual" or not (upserts or deletes):
            return
        minute_bares = {
            _minute_symbol_parts(sym)[0]
            for sym, ds in (*upserts, *deletes)
            if ds == MINUTE_SNAPSHOT_DATASET
        }
        try:
            self._push_snapshots(
                upserts,
                list(deletes),
                dual_minute_sig=self._format_journal_signature(self._journal_signature),
            )
        except MarketSnapshotStateError as exc:
            self._shadow_error = str(exc)
            self._mismatch_count += len(upserts) + len(deletes)
            if minute_bares:
                self._shadow_dirty_minute_bares.update(minute_bares)
            self._record_dual_stale_sqlite_sig()
        else:
            if minute_bares:
                self._shadow_dirty_minute_bares.difference_update(minute_bares)
            self._dual_stale_sqlite_sig = None

    def delete_symbols(self, symbols: Iterable[str], *, reason: str, observed_at: str | None = None) -> list[str]:
        """Delete every dataset's record of symbols the caller marked ``delisted`` or ``expired``.

        In ``sqlite`` mode this is one transaction; the listing lookup belongs to the caller.
        Returns the symbols that had at least one record.
        """
        if reason not in ("delisted", "expired"):
            raise MarketSnapshotStateError("snapshot delete reason must be 'delisted' or 'expired'")
        raw_wanted = sorted({_market_snapshot_symbol(sym) for sym in symbols})
        if not raw_wanted:
            return []
        lookup_wanted = sorted({_market_snapshot_lookup_symbol(sym) for sym in raw_wanted})
        removed: set[str] = set()
        if self.store_mode == "sqlite":
            datasets = sorted(_FREQUENCY_SNAPSHOT_DATASETS.values())
            with self._lock:
                with _sqlite_errors("delete"), self._backend.transaction() as tx:
                    for dataset in datasets:
                        if dataset == MINUTE_SNAPSHOT_DATASET:
                            minute_live = [sym for sym, _ds in self._sqlite_tx_keys(tx, dataset)]
                            targets = sorted(
                                {
                                    target
                                    for req in raw_wanted
                                    for target in _expand_minute_target_symbols(minute_live, req)
                                }
                            )
                            for target in targets:
                                if tx.delete((target, dataset)):
                                    removed.add(target)
                        else:
                            for lookup in lookup_wanted:
                                if tx.delete((lookup, dataset)):
                                    removed.add(lookup)
                if removed:
                    self._backend.maintain()
                    self._export_after_write()
            return sorted(removed)
        for dataset in sorted(_FREQUENCY_SNAPSHOT_DATASETS.values()):
            removed.update(
                self.withdraw_symbols(raw_wanted, dataset=dataset, observed_at=observed_at)
            )
        return sorted(removed)

    # -- compat export for the previous reader (``sqlite`` mode) ------------------------------
    def _export_after_write(self) -> None:
        """Interval 0: export before the write returns (tests, small stores). Otherwise at most once per
        interval, from a daemon thread that holds no writer lock (design 4.2 S2: never blocks the writer)."""
        self._export_pending = True
        if self.export_min_interval_seconds <= 0:
            self.export_compat()
            return
        due = (
            self._last_export_monotonic is None
            or time.monotonic() - self._last_export_monotonic >= self.export_min_interval_seconds
        )
        if due and not self._export_lock.locked():
            threading.Thread(target=self.export_compat, name="snapshot-compat-export", daemon=True).start()

    def flush_export(self) -> bool:
        """Export now if a write is not yet in the old-format file (shutdown, rollback preparation)."""
        return self.export_compat() if self._export_pending or not self.path.exists() else False

    def export_compat(self) -> bool:
        """Write the previous format (one v1 line per key) by temp file, fsync, rename.

        Never raises: the SQLite commit is the record, the export is a rollback courtesy; a failure
        is reported in ``journal_stats``.  Returns ``True`` when the file was replaced.
        """
        if self.store_mode != "sqlite":
            return False
        with self._export_lock:
            tmp = self.path.with_name(self.path.name + ".export.tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                # One short read transaction takes a consistent copy of the raw rows; decoding then runs
                # outside it (a long read transaction would pin the WAL) and yields the GIL regularly so
                # the ingest writer and API readers sharing this process are not starved.
                rows = []
                for number, item in enumerate(self._backend.iter_records(), start=1):
                    rows.append(item)
                    if number % 100 == 0:
                        time.sleep(0.001)
                with tmp.open("w", encoding="utf-8") as handle:
                    for number, (key, row) in enumerate(rows, start=1):
                        snapshot = _snapshot_from_row(key, row)
                        handle.write(self._envelope_line(snapshot.to_dict()) + "\n")
                        if number % 25 == 0:
                            time.sleep(0.002)
                        if number % 100 == 0:
                            # Flush in ~0.4 MB slices: one ~40 MB fsync at the end would stall the writer's
                            # commit fsync on the same filesystem (journal contention, measured ~500 ms).
                            handle.flush()
                            os.fsync(handle.fileno())
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self.path)
                directory_fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except (OSError, SnapshotStoreError, MarketSnapshotStateError) as exc:
                self._last_export_error = f"export failed: {type(exc).__name__}: {exc}"
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return False
            self._export_pending = False
            self._last_export_error = None
            self._last_export_monotonic = time.monotonic()
            self._last_export_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            return True

    def snapshot_current_stats(self) -> dict[str, Any]:
        """Record count, live bytes, file bytes, mismatch count, last export time and the budget alarms."""
        if self._backend is None:
            return {"store_mode": self.store_mode}
        try:
            stats = self._backend.stats()
        except SnapshotStoreError as exc:
            return {"store_mode": self.store_mode, "state": "unreadable", "reason": str(exc)}
        live = stats["live_bytes"]
        alarms = []
        if stats["max_record_bytes"] > SNAPSHOT_RECORD_ALARM_BYTES:
            alarms.append("snapshot_record_over_16kb")
        if live > SNAPSHOT_LIVE_CEILING_BYTES:
            alarms.append("snapshot_live_over_ceiling")
        if live and stats["db_bytes"] > SNAPSHOT_FILE_ALARM_RATIO * live and stats["db_bytes"] > 8 * 1024 * 1024:
            alarms.append("snapshot_file_over_1_3x_live")
        if stats["wal_bytes"] > SNAPSHOT_WAL_BUDGET_BYTES:
            alarms.append("snapshot_wal_over_budget")
        result = {
            "store_mode": self.store_mode,
            **stats,
            "mismatch_count": self._mismatch_count,
            "last_export_at": self._last_export_at,
            "export_pending": self._export_pending,
            "budget_alarms": alarms,
        }
        if self._last_export_error:
            result["last_export_error"] = self._last_export_error
        if self._shadow_error:
            result["shadow_error"] = self._shadow_error
        return result

    def _publish(self, current: dict[tuple[str, str], LatestMarketSnapshot]) -> None:
        """Writer-side publish: build sorted per-dataset symbol lists and minute bare-code index, then swap."""
        by_dataset: dict[str, list[str]] = {}
        minute_by_bare: dict[str, list[str]] = {}
        for (sym, ds), snap in current.items():
            by_dataset.setdefault(ds, []).append(sym)
            if ds == MINUTE_SNAPSHOT_DATASET and _is_verified_minute_snapshot(snap):
                minute_by_bare.setdefault(_minute_symbol_parts(sym)[0], []).append(sym)
        self._live_symbols_cache = (
            current,
            {ds: tuple(sorted(v)) for ds, v in by_dataset.items()},
            {bare: tuple(sorted(v)) for bare, v in minute_by_bare.items()},
        )
        self._published_journal_state = (current, self._journal_signature)
        self._latest_by_symbol = current

    def _resolve_minute_key_journal(
        self, published: Mapping[tuple[str, str], LatestMarketSnapshot], bare: str
    ) -> str | None:
        cached = self._live_symbols_cache
        if cached is not None and cached[0] is published:
            matches = cached[2].get(bare, ())
        else:
            matches = tuple(
                sorted(
                    sym
                    for (sym, ds), snap in published.items()
                    if ds == MINUTE_SNAPSHOT_DATASET
                    and _is_verified_minute_snapshot(snap)
                    and _minute_symbol_parts(sym)[0] == bare
                )
            )
        return matches[0] if len(matches) == 1 else None

    def _journal_live_symbols(
        self,
        published: Mapping[tuple[str, str], LatestMarketSnapshot],
        dataset: str,
    ) -> list[str]:
        cached = self._live_symbols_cache  # (map, {dataset: sorted symbols}, ...): a tuple, replaced whole
        if cached is not None and cached[0] is published:
            return list(cached[1].get(dataset, ()))  # built by the writer at publish: O(n) copy, no walk
        return sorted(sym for (sym, ds) in published if ds == dataset)  # error-path {} / unprimed map

    def _journal_minute_published(self) -> Mapping[tuple[str, str], LatestMarketSnapshot]:
        """Return an up-to-date ``journal``-mode snapshot map for ``tw_price_1m`` without blocking readers."""
        published_state = self._published_journal_state
        published = published_state[0] if published_state is not None else self._latest_by_symbol
        published_sig = published_state[1] if published_state is not None else None
        disk_sig = self._disk_journal_signature()
        if disk_sig is None:
            return {}
        if published_sig is not None and disk_sig == published_sig:
            return published
        acquired = self._lock.acquire(blocking=False)
        try:
            if (
                acquired
                and self._journal_signature is not None
                and self._disk_journal_signature() == self._journal_signature
            ):
                return self._latest_by_symbol
            for _attempt in range(3):
                try:
                    with self.path.open("rb") as handle:
                        fd = handle.fileno()
                        try:
                            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        except BlockingIOError:
                            return {}
                        try:
                            try:
                                path_stat = os.stat(self.path)
                            except FileNotFoundError:
                                return {}
                            fd_stat = os.fstat(fd)
                            if (path_stat.st_dev, path_stat.st_ino) != (fd_stat.st_dev, fd_stat.st_ino):
                                continue
                            if acquired:
                                if (
                                    self._journal_signature is not None
                                    and self._signature(fd) == self._journal_signature
                                ):
                                    return self._latest_by_symbol
                                return self._sync_locked(fd)
                            return _market_snapshots_from_lines(
                                (text for _end, text in _complete_journal_lines(fd, 0, fd_stat.st_size)),
                                path=self.path,
                            )
                        finally:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                except (FileNotFoundError, MarketSnapshotStateError, OSError, UnicodeError):
                    return {}
            return {}
        finally:
            if acquired:
                self._lock.release()

    def _dual_minute_read_sqlite(self, lookup: str, *, is_bare: bool) -> LatestMarketSnapshot | None:
        return (
            self._sqlite_get_bare_minute(lookup)
            if is_bare
            else self._sqlite_get_minute(lookup)
        )

    def _dual_minute_live_symbols_sqlite(self) -> list[str]:
        with _sqlite_errors("read"):
            return [symbol for symbol, _ds in self._backend.keys(MINUTE_SNAPSHOT_DATASET)]

    def _dual_get_minute_for_disk_sig(
        self,
        lookup: str,
        *,
        is_bare: bool,
        disk_sig: tuple[int, int, int],
    ) -> LatestMarketSnapshot | None:
        sqlite_sig = self._sqlite_dual_minute_sig()
        if sqlite_sig == self._format_journal_signature(disk_sig):
            self._dual_stale_sqlite_sig = None
            return self._dual_minute_read_sqlite(lookup, is_bare=is_bare)
        synced = self._dual_sync_journal_for_read()
        if synced is None:
            self._mismatch_count += 1
            if self._dual_sqlite_is_verified_fresh(sqlite_sig):
                return self._dual_minute_read_sqlite(lookup, is_bare=is_bare)
            return None
        synced_map, synced_sig = synced
        self._note_dual_sqlite_lag(sqlite_sig, synced_sig)
        current = self._dual_minute_read_sqlite(lookup, is_bare=is_bare)
        journal_view = self._journal_minute_view(synced_map, lookup, is_bare=is_bare)
        if self._snapshots_differ(current, journal_view):
            self._mismatch_count += 1
        return journal_view

    def _dual_get_minute(self, lookup: str, *, is_bare: bool) -> LatestMarketSnapshot | None:
        """Read ``tw_price_1m`` in ``dual`` mode without serving stale SQLite rows across instances."""
        published_state = self._published_journal_state
        published = published_state[0] if published_state is not None else self._latest_by_symbol
        published_sig = published_state[1] if published_state is not None else None
        disk_sig_before = self._disk_journal_signature()
        if disk_sig_before is None:
            if published_sig is not None or self._sqlite_dual_minute_sig() is not None:
                self._mismatch_count += 1
            return None
        if published_sig != disk_sig_before:
            return self._dual_get_minute_for_disk_sig(lookup, is_bare=is_bare, disk_sig=disk_sig_before)
        journal_view = self._journal_minute_view(published, lookup, is_bare=is_bare)
        current = self._dual_minute_read_sqlite(lookup, is_bare=is_bare)
        if self._snapshots_differ(current, journal_view):
            if self._dual_journal_is_current(published_sig):
                self._mismatch_count += 1
                return journal_view
            disk_sig_after = self._disk_journal_signature()
            if disk_sig_after is None:
                self._mismatch_count += 1
                return None
            if disk_sig_after != published_sig:
                return self._dual_get_minute_for_disk_sig(lookup, is_bare=is_bare, disk_sig=disk_sig_after)
            self._mismatch_count += 1
            return journal_view
        return current

    def _dual_live_symbols_minute_for_disk_sig(
        self,
        disk_sig: tuple[int, int, int],
    ) -> list[str]:
        sqlite_sig = self._sqlite_dual_minute_sig()
        if sqlite_sig == self._format_journal_signature(disk_sig):
            self._dual_stale_sqlite_sig = None
            return self._dual_minute_live_symbols_sqlite()
        synced = self._dual_sync_journal_for_read()
        if synced is None:
            self._mismatch_count += 1
            if self._dual_sqlite_is_verified_fresh(sqlite_sig):
                return self._dual_minute_live_symbols_sqlite()
            return []
        synced_map, synced_sig = synced
        self._note_dual_sqlite_lag(sqlite_sig, synced_sig)
        current = self._dual_minute_live_symbols_sqlite()
        journal_live = self._journal_live_symbols(synced_map, MINUTE_SNAPSHOT_DATASET)
        if current != journal_live:
            self._mismatch_count += 1
        return journal_live

    def _dual_live_symbols_minute(self) -> list[str]:
        """List live ``tw_price_1m`` symbols in ``dual`` mode consistent with ``_dual_get_minute``."""
        published_state = self._published_journal_state
        published = published_state[0] if published_state is not None else self._latest_by_symbol
        published_sig = published_state[1] if published_state is not None else None
        disk_sig_before = self._disk_journal_signature()
        if disk_sig_before is None:
            if published_sig is not None or self._sqlite_dual_minute_sig() is not None:
                self._mismatch_count += 1
            return []
        if published_sig != disk_sig_before:
            return self._dual_live_symbols_minute_for_disk_sig(disk_sig_before)
        journal_live = self._journal_live_symbols(published, MINUTE_SNAPSHOT_DATASET)
        current = self._dual_minute_live_symbols_sqlite()
        if current != journal_live:
            if self._dual_journal_is_current(published_sig):
                self._mismatch_count += 1
                return journal_live
            disk_sig_after = self._disk_journal_signature()
            if disk_sig_after is None:
                self._mismatch_count += 1
                return []
            if disk_sig_after != published_sig:
                return self._dual_live_symbols_minute_for_disk_sig(disk_sig_after)
            self._mismatch_count += 1
            return journal_live
        return current

    def get(self, symbol: str, dataset: str = DAILY_SNAPSHOT_DATASET) -> LatestMarketSnapshot | None:
        """Latest snapshot for ``symbol`` in ``dataset`` (default: daily; never crosses datasets).

        The journal view is read without ``self._lock``.  That is safe because the published map
        ``self._latest_by_symbol`` is only ever replaced by assigning a new dict (one reference
        store, atomic under the GIL) and is never mutated in place, and ``LatestMarketSnapshot``
        values are immutable.  A reader therefore sees the map from before or after a batch,
        never a partial one, and does not wait for an append, fsync or compaction.  After a
        failed read the writer publishes ``{}``; a reader then gets ``None`` as before.
        """
        key_dataset = _snapshot_dataset(dataset)
        lookup = _market_snapshot_lookup_symbol(symbol)
        if key_dataset == MINUTE_SNAPSHOT_DATASET:
            is_bare = "." not in lookup
            if not is_bare and not _is_proven_tw_minute_symbol(lookup):
                return None
            if self.store_mode == "sqlite":
                return self._sqlite_get_bare_minute(lookup) if is_bare else self._sqlite_get_minute(lookup)
            if self.store_mode == "dual":
                return self._dual_get_minute(lookup, is_bare=is_bare)
            published = self._journal_minute_published()
            return self._journal_minute_view(published, lookup, is_bare=is_bare)
        key = (lookup, key_dataset)
        if self.store_mode == "sqlite":
            return self._sqlite_get(key)
        if self.store_mode == "dual":
            # Reads SQLite and compares with the journal; a difference is counted and reported.
            journal_view = self._latest_by_symbol.get(key)  # lock-free, see the journal branch below
            current = self._sqlite_get(key)
            if (current is None) != (journal_view is None) or (
                current is not None and current.to_dict() != journal_view.to_dict()
            ):
                self._mismatch_count += 1
            return current
        return self._latest_by_symbol.get(key)

    def withdraw_sessions(
        self,
        symbol: str,
        dataset: str,
        session_dates: Iterable[str],
        *,
        observed_at: str | None = None,
        exclude_symbols: Iterable[str] | None = None,
    ) -> bool:
        """Durably remove published points of the given Asia/Taipei sessions (intraday only).

        Appends a checksummed replacement snapshot without those points, or a withdrawal
        tombstone when nothing remains, so the invalidation survives a reload/restart.
        Returns ``True`` when something was withdrawn.  The daily dataset is never touched.
        """
        dataset = _snapshot_dataset(dataset)
        if dataset == DAILY_SNAPSHOT_DATASET:
            raise MarketSnapshotStateError("daily snapshots are not withdrawn by session")
        days = {str(day) for day in session_dates}
        excluded = (
            {_market_snapshot_symbol(sym) for sym in exclude_symbols}
            if exclude_symbols
            else set()
        )
        observed = _market_snapshot_observed_at(observed_at, dataset=dataset)
        lookup = _market_snapshot_lookup_symbol(symbol)
        taipei = timezone(timedelta(hours=8))

        def _session(point: MarketSnapshotPoint) -> str:
            parsed = datetime.fromisoformat(point.event_time.replace("Z", "+00:00"))
            return parsed.astimezone(taipei).date().isoformat()

        def _without(prior: LatestMarketSnapshot) -> LatestMarketSnapshot | None:
            kept = tuple(pt for pt in prior.points if _session(pt) not in days)
            if not kept:
                return None
            return LatestMarketSnapshot(
                symbol=prior.symbol,
                points=kept,
                observed_at=observed,
                calendar_evidence=prior.calendar_evidence,
                market=prior.market,
                dataset=dataset,
            )

        if self.store_mode == "sqlite":
            with self._lock:
                changed = False
                with _sqlite_errors("withdrawal"), self._backend.transaction() as tx:
                    if dataset == MINUTE_SNAPSHOT_DATASET:
                        live = [sym for sym, _ds in self._sqlite_tx_keys(tx, dataset)]
                        targets = _expand_minute_target_symbols(live, symbol)
                    else:
                        targets = [lookup]
                    if excluded:
                        targets = [
                            target
                            for target in targets
                            if _market_snapshot_symbol(target) not in excluded
                        ]
                    for target in targets:
                        key = (target, dataset)
                        row = tx.get(key)
                        prior = _snapshot_from_row(key, row) if row else None
                        if prior is None or not any(_session(pt) in days for pt in prior.points):
                            continue
                        candidate = _without(prior)
                        if candidate is None:
                            tx.delete(key)
                        else:
                            tx.put(key, _snapshot_row(candidate))
                        changed = True
                if not changed:
                    return False
                self._backend.maintain()
                self._export_after_write()
                return True
        with self._lock:
            try:
                if not self.path.exists():
                    return False
                with self._open_exclusive(self.path) as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        current = self._current_locked(handle)
                        pre_write_sig = self._journal_signature
                        if dataset == MINUTE_SNAPSHOT_DATASET:
                            live = [sym for (sym, ds) in current if ds == dataset]
                            targets = _expand_minute_target_symbols(live, symbol)
                        else:
                            targets = [lookup]
                        if excluded:
                            targets = [
                                target
                                for target in targets
                                if _market_snapshot_symbol(target) not in excluded
                            ]
                        upserts: dict[tuple[str, str], LatestMarketSnapshot] = {}
                        deletes: list[tuple[str, str]] = []
                        pending_writes: list[tuple[tuple[str, str], LatestMarketSnapshot | None, str]] = []
                        for target in targets:
                            key = (target, dataset)
                            prior = current.get(key)
                            if prior is None or not any(_session(pt) in days for pt in prior.points):
                                continue
                            kept = tuple(pt for pt in prior.points if _session(pt) not in days)
                            if kept:
                                candidate = LatestMarketSnapshot(
                                    symbol=prior.symbol,
                                    points=kept,
                                    observed_at=observed,
                                    calendar_evidence=prior.calendar_evidence,
                                    market=prior.market,
                                    dataset=dataset,
                                )
                                state = candidate.to_dict()
                                upserts[key] = candidate
                                line = self._envelope_line(state)
                                pending_writes.append((key, candidate, line))
                            else:
                                state = {
                                    "schema_version": MARKET_SNAPSHOT_SCHEMA_VERSION,
                                    "symbol": prior.symbol,
                                    "dataset": dataset,
                                    "observed_at": observed,
                                    "withdrawn": True,
                                }
                                deletes.append(key)
                                line = self._envelope_line(state)
                                pending_writes.append((key, None, line))
                        if not pending_writes:
                            self._publish(current)
                            if days and self.store_mode == "dual":
                                self._shadow_reconcile_targets(
                                    current,
                                    dataset=dataset,
                                    target_specs=[(symbol, frozenset(excluded))],
                                    pre_write_sig=pre_write_sig,
                                )
                            return False
                        if self.store_mode == "dual":
                            self._ensure_dual_mode_persisted()
                        handle.seek(0, os.SEEK_END)
                        for key, candidate, line in pending_writes:
                            if candidate is None:
                                current.pop(key, None)
                            else:
                                current[key] = candidate
                            handle.write(line + "\n")
                            self._note_line(key, None if candidate is None else line)
                        self._commit_locked(handle, current)
                        if self.store_mode == "dual":
                            self._shadow_reconcile_targets(
                                current,
                                dataset=dataset,
                                target_specs=[(symbol, frozenset(excluded))],
                                extra_upserts=upserts,
                                extra_deletes=deletes,
                                pre_write_sig=pre_write_sig,
                            )
                        return True
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except MarketSnapshotStateError:
                self._latest_by_symbol = {}
                self._invalidate()
                raise
            except (OSError, UnicodeError) as exc:
                self._invalidate()
                raise MarketSnapshotStateError(
                    f"market snapshot withdrawal failed: {self.path}"
                ) from exc

    def live_symbols(self, dataset: str = DAILY_SNAPSHOT_DATASET) -> list[str]:
        """Stored symbols of ``dataset`` currently live in the projection."""
        key_dataset = _snapshot_dataset(dataset)
        if self.store_mode == "dual" and key_dataset == MINUTE_SNAPSHOT_DATASET:
            return self._dual_live_symbols_minute()
        if self.store_mode != "journal":
            with _sqlite_errors("read"):
                return [symbol for symbol, _ds in self._backend.keys(key_dataset)]
        published = (
            self._journal_minute_published()
            if key_dataset == MINUTE_SNAPSHOT_DATASET
            else self._latest_by_symbol  # lock-free: published maps are never mutated in place
        )
        return self._journal_live_symbols(published, key_dataset)

    def withdraw_symbols(
        self,
        symbols: Iterable[str],
        *,
        dataset: str = DAILY_SNAPSHOT_DATASET,
        observed_at: str | None = None,
    ) -> list[str]:
        """Remove whole symbols from the projection with the existing withdrawal tombstone.

        Returns the symbols actually removed.  The tombstone is the line the deployed reader
        already understands, so no reader/writer rollout ordering is involved.
        """
        dataset = _snapshot_dataset(dataset)
        observed = _market_snapshot_observed_at(observed_at, dataset=dataset)
        raw_wanted = sorted({_market_snapshot_symbol(sym) for sym in symbols})
        if not raw_wanted:
            return []
        lookup_wanted = sorted({_market_snapshot_lookup_symbol(sym) for sym in raw_wanted})
        removed: list[str] = []
        if self.store_mode == "sqlite":
            with self._lock:
                with _sqlite_errors("withdrawal"), self._backend.transaction() as tx:
                    if dataset == MINUTE_SNAPSHOT_DATASET:
                        minute_live = [sym for sym, _ds in self._sqlite_tx_keys(tx, dataset)]
                        targets = sorted(
                            {
                                target
                                for req in raw_wanted
                                for target in _expand_minute_target_symbols(minute_live, req)
                            }
                        )
                    else:
                        targets = lookup_wanted
                    for lookup in targets:
                        row = tx.get((lookup, dataset))
                        if row is not None and tx.delete((lookup, dataset)):
                            removed.append(lookup)  # rows are stored under the canonical symbol
                if removed:
                    self._backend.maintain()
                    self._export_after_write()
            return removed
        with self._lock:
            try:
                if not self.path.exists():
                    return []
                with self._open_exclusive(self.path) as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        current = self._current_locked(handle)
                        pre_write_sig = self._journal_signature
                        if dataset == MINUTE_SNAPSHOT_DATASET:
                            minute_live = [sym for (sym, ds) in current if ds == dataset]
                            targets = sorted(
                                {
                                    target
                                    for req in raw_wanted
                                    for target in _expand_minute_target_symbols(minute_live, req)
                                }
                            )
                        else:
                            targets = lookup_wanted
                        pending_writes: list[tuple[tuple[str, str], str, str]] = []
                        for lookup in targets:
                            prior = current.get((lookup, dataset))
                            if prior is None:
                                continue
                            state = {
                                "schema_version": MARKET_SNAPSHOT_SCHEMA_VERSION,
                                "symbol": prior.symbol,
                                "dataset": dataset,
                                "observed_at": observed,
                                "withdrawn": True,
                            }
                            line = self._envelope_line(state)
                            pending_writes.append(((lookup, dataset), prior.symbol, line))
                        if pending_writes:
                            if self.store_mode == "dual":
                                self._ensure_dual_mode_persisted()
                            handle.seek(0, os.SEEK_END)
                            for key, sym, line in pending_writes:
                                handle.write(line + "\n")
                                current.pop(key, None)
                                self._note_line(key, None)
                                removed.append(sym)
                            self._commit_locked(handle, current)
                        if self.store_mode == "dual":
                            if dataset == MINUTE_SNAPSHOT_DATASET:
                                self._shadow_reconcile_targets(
                                    current,
                                    dataset=dataset,
                                    target_specs=[(req, frozenset()) for req in raw_wanted],
                                    extra_deletes=[(sym, dataset) for sym in removed],
                                    pre_write_sig=pre_write_sig,
                                )
                            else:
                                self._shadow_apply_with_minute_sync(
                                    current,
                                    pre_write_sig=pre_write_sig,
                                    upserts={},
                                    deletes=[(lookup, dataset) for lookup in lookup_wanted],
                                )
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except MarketSnapshotStateError:
                self._latest_by_symbol = {}
                self._invalidate()
                raise
            except (OSError, UnicodeError) as exc:
                self._invalidate()
                raise MarketSnapshotStateError(f"market snapshot withdrawal failed: {self.path}") from exc
        return removed

    @staticmethod
    def _point_from_record(
        record: Any,
        *,
        ingest_run_id: str,
        default_market: str | None = None,
        extra_markets: Sequence[str | None] = (),
        dataset: str = DAILY_SNAPSHOT_DATASET,
    ) -> tuple[str, MarketSnapshotPoint, dict[str, Any] | None] | None:
        metadata = getattr(record, "metadata", None)
        if not isinstance(metadata, Mapping):
            return None
        normalized = metadata.get("normalized_row")
        row = normalized if isinstance(normalized, Mapping) else metadata
        declared = {
            str(src[field]).strip()
            for src in (row, metadata)
            for field in _SNAPSHOT_DATASET_FIELDS
            if src.get(field) not in (None, "")
        }
        if dataset == DAILY_SNAPSHOT_DATASET:
            # A daily projection never accepts a minute/intraday-dataset record.
            if declared & _INTRADAY_SNAPSHOT_DATASETS:
                return None
        elif declared != {dataset}:
            # Intraday projections require an explicit, unambiguous dataset declaration.
            return None
        symbol = row.get("symbol_canonical") or row.get("symbol") or metadata.get("symbol_canonical") or metadata.get("symbol")
        close = row.get("close") if row.get("close") is not None else metadata.get("close")
        event_time = (
            row.get("event_time")
            or row.get("trade_date")
            or row.get("as_of_date")
            or metadata.get("event_time")
            or metadata.get("available_time")
            or getattr(record, "created_at", None)
        )
        if symbol in (None, "") or close is None or event_time in (None, ""):
            return None
        try:
            from services.registry.strategy_artifact import (
                StrategyArtifactValidationError,
                canonical_market_context,
            )

            normalized_symbol = _market_snapshot_symbol(symbol)
            norm_venue: str | None = None
            if dataset == MINUTE_SNAPSHOT_DATASET:
                if not _is_proven_tw_minute_symbol(normalized_symbol):
                    return None
                norm_bare, norm_venue = _minute_symbol_parts(normalized_symbol)
                for candidate_raw in (
                    row.get("symbol_canonical"),
                    row.get("symbol"),
                    metadata.get("symbol_canonical"),
                    metadata.get("symbol"),
                ):
                    if candidate_raw in (None, ""):
                        continue
                    cand_bare, cand_venue = _minute_symbol_parts(candidate_raw)
                    if cand_bare != norm_bare:
                        return None
                    if cand_venue is not None and cand_venue != norm_venue:
                        return None

            # Market context extraction with contradiction rejection
            if dataset == MINUTE_SNAPSHOT_DATASET:
                candidate_markets = [
                    str(m).strip()
                    for m in (
                        row.get("market"),
                        metadata.get("market"),
                        default_market,
                        *extra_markets,
                    )
                    if m not in (None, "")
                ]
                for m in candidate_markets:
                    explicit_exchange = _minute_explicit_exchange(m)
                    if explicit_exchange is not None and explicit_exchange != norm_venue:
                        return None
            else:
                candidate_markets = []
                if row.get("market"):
                    candidate_markets.append(str(row["market"]).strip())
                if metadata.get("market"):
                    candidate_markets.append(str(metadata["market"]).strip())
                if default_market:
                    candidate_markets.append(str(default_market).strip())

            canonical_candidates = set()
            for m in candidate_markets:
                canonical_candidates.add(canonical_market_context(m, symbols=[normalized_symbol]))

            if len(canonical_candidates) > 1:
                # Contradictory market declarations across row/metadata/connector -> reject record
                return None
            record_market = (
                next(iter(canonical_candidates))
                if canonical_candidates
                else ("TW" if dataset == MINUTE_SNAPSHOT_DATASET else None)
            )

            point = MarketSnapshotPoint(
                event_time=event_time,
                close=close,
                source_id=getattr(record, "source_id", None),
                connector_id=getattr(record, "connector_id", None),
                content_ref=getattr(record, "content_ref", None),
                ingest_run_id=ingest_run_id,
                market=record_market,
                open=row.get("open"),
            )
            # Prefer the normalized market row because it is the exact
            # source-selected record.  The metadata fallback preserves the
            # contract for connectors that place shared calendar proof beside
            # their normalized row.
            collector_lineage = None
            if isinstance(metadata.get(COLLECTOR_CLOSE_KEY), Mapping):
                collector_lineage = collector_close_lineage(metadata)
                if collector_lineage is None:
                    return None  # a relayed close without complete lineage is never admitted
            if collector_lineage is not None:
                point = MarketSnapshotPoint(
                    event_time=point.event_time,
                    close=point.close,
                    source_id=point.source_id,
                    connector_id=point.connector_id,
                    content_ref=point.content_ref,
                    ingest_run_id=point.ingest_run_id,
                    market=point.market,
                    collector_close=collector_lineage,
                    open=None,
                    provisional_open=row.get("open"),
                )
            calendar_evidence = _market_snapshot_calendar_evidence(
                row.get("calendar_evidence")
                if row.get("calendar_evidence") is not None
                else metadata.get("calendar_evidence")
            )
        except (MarketSnapshotStateError, StrategyArtifactValidationError):
            return None
        return normalized_symbol, point, calendar_evidence

    @staticmethod
    def _merge_point(
        by_time: dict[str, tuple[MarketSnapshotPoint, Any]],
        symbol: str,
        point: MarketSnapshotPoint,
        evidence: Any,
        reconciled: list[dict[str, Any]],
    ) -> None:
        """Official wins: a collector close never replaces or hides an official row for the same date.

        Official rows (OpenAPI) and collector rows carry different event-time stamps for one session,
        so they are matched on the Asia/Taipei trade date. When an official row lands on a date
        that holds a provisional collector close, the official row replaces it and the pair is
        compared (agreement or typed mismatch is recorded).
        """
        day = taipei_date(point.event_time)
        same_day = {t: pe for t, pe in by_time.items() if taipei_date(t) == day}
        if point.is_provisional:
            if any(not p.is_provisional for p, _ in same_day.values()):
                return  # official row exists for this session: the collector row is dropped
            for t in same_day:
                del by_time[t]  # a newer collector row replaces an older collector row
            by_time[point.event_time] = (point, evidence)
            return
        for t, (existing, _ev) in list(same_day.items()):
            if existing.is_provisional and existing.collector_close is not None:
                reconciled.append(
                    compare_close(
                        symbol=symbol,
                        trade_date=day,
                        collector_close=existing.close,
                        official_close=point.close,
                        lineage=existing.collector_close,
                        collector_open=existing.provisional_open,
                        official_open=point.open,
                    )
                )
                del by_time[t]
        by_time[point.event_time] = (point, evidence)

    def _project_symbol(
        self,
        symbol: str,
        prior: LatestMarketSnapshot | None,
        incoming: Sequence[tuple[MarketSnapshotPoint, dict[str, Any] | None]],
        dataset: str,
        observed: str,
        *,
        replace_sessions: frozenset[str] = frozenset(),
    ) -> LatestMarketSnapshot | None:
        """The next version of one key, or ``None`` when the window is unchanged (nothing to write)."""
        prior_points = prior.points if prior is not None else ()
        if dataset == MINUTE_SNAPSHOT_DATASET:
            prior_points = tuple(pt for pt in prior_points if pt.market is not None)
        points_by_event_time = {
            point.event_time: (point, prior.calendar_evidence)
            for point in prior_points
            if not replace_sessions or taipei_date(point.event_time) not in replace_sessions
        }
        reconciled: list[dict[str, Any]] = []
        incoming_event_times: set[str] = set()
        for point, calendar_evidence in incoming:
            # A newer normalized record for an already-seen trading day replaces that day's
            # lineage. This keeps closes chronologically distinct while retaining the exact
            # official record selected by the latest successful ingest run.
            self._merge_point(points_by_event_time, symbol, point, calendar_evidence, reconciled)
            merged = points_by_event_time.get(point.event_time)
            if merged is not None and merged[0] is point:
                incoming_event_times.add(point.event_time)
        points_with_evidence = tuple(
            sorted(points_by_event_time.values(), key=lambda item: item[0].key)[-self.max_closes :]
        )
        points = tuple(point for point, _evidence in points_with_evidence)
        incoming_retained = any(point.event_time in incoming_event_times for point, _ev in points_with_evidence)
        # Collector closes carry no calendar evidence; keep the newest governed
        # evidence rather than letting a collector point erase it.
        calendar_evidence = next((ev for _pt, ev in reversed(points_with_evidence) if ev is not None), None)
        # PIT: out-of-order/idempotent reprojection must never relabel retained newer points
        # as available earlier (or bump observed_at for evicted historical sessions).
        snapshot_observed = observed
        if dataset == MINUTE_SNAPSHOT_DATASET:
            if prior is not None and _is_verified_minute_snapshot(prior) and (
                not incoming_retained
                or _market_snapshot_timestamp_dt(prior.observed_at, field_name="observed_at")
                > _market_snapshot_timestamp_dt(observed, field_name="observed_at")
            ):
                snapshot_observed = prior.observed_at
        elif (
            dataset != DAILY_SNAPSHOT_DATASET
            and prior is not None
            and _market_snapshot_timestamp_dt(prior.observed_at, field_name="observed_at")
            > _market_snapshot_timestamp_dt(observed, field_name="observed_at")
        ):
            snapshot_observed = prior.observed_at
        candidate = LatestMarketSnapshot(
            symbol=symbol,
            points=points,
            observed_at=snapshot_observed,
            calendar_evidence=calendar_evidence,
            close_reconciliation=merge_reconciliation(
                prior.close_reconciliation if prior is not None else (),
                reconciled,
                oldest_trade_date=taipei_date(points[0].event_time),
            ),
            dataset=dataset,
        )
        if (
            prior is not None
            and prior.points == candidate.points
            and prior.calendar_evidence == candidate.calendar_evidence
            and prior.market == candidate.market
            and prior.close_reconciliation == candidate.close_reconciliation
            and (dataset != MINUTE_SNAPSHOT_DATASET or prior.observed_at == candidate.observed_at)
        ):
            return None
        return candidate

    def _collect_normalized_records(
        self,
        records: Sequence[Any],
        *,
        ingest_run_id: str,
        observed_at: str | None = None,
        default_market: str | None = None,
        connector: Any | None = None,
        dataset: str = DAILY_SNAPSHOT_DATASET,
        record_context: Sequence[tuple[str, str | None]] | None = None,
        enforce_admission: bool = True,
        replace_sessions: Iterable[str] | None = None,
    ) -> tuple[
        str,
        str,
        frozenset[str],
        dict[str, list[tuple[MarketSnapshotPoint, dict[str, Any] | None]]],
        int,
        set[str],
    ]:
        dataset = _snapshot_dataset(dataset)
        if dataset in DERIVED_ON_READ_SNAPSHOT_DATASETS and not _PROTOCOL_WITNESS_ACTIVE:
            raise MarketSnapshotStateError(
                f"{NOT_STORED_DERIVE_ON_READ}: {dataset} is derived from tw_price_1m on read and is never stored"
            )
        if replace_sessions is not None and dataset == DAILY_SNAPSHOT_DATASET:
            raise MarketSnapshotStateError("daily snapshots are not replaced by session")
        replace_days = (
            frozenset(str(day).strip() for day in replace_sessions if str(day).strip())
            if replace_sessions is not None
            else frozenset()
        )
        run_id = _market_snapshot_text(ingest_run_id, field_name="ingest_run_id")
        observed = _market_snapshot_observed_at(observed_at, dataset=dataset)
        connector_market: str | None = None
        if dataset == MINUTE_SNAPSHOT_DATASET:
            if connector is not None:
                conn_meta = getattr(connector, "metadata", None)
                if isinstance(conn_meta, Mapping) and conn_meta.get("market") not in (None, ""):
                    connector_market = str(conn_meta["market"])
        elif default_market is None and connector is not None:
            conn_meta = getattr(connector, "metadata", None)
            if isinstance(conn_meta, Mapping) and conn_meta.get("market"):
                default_market = str(conn_meta["market"]).strip()

        grouped: dict[str, list[tuple[MarketSnapshotPoint, dict[str, Any] | None]]] = {}
        accepted_record_count = 0
        skipped_non_member: set[str] = set()
        admission = self.admission if (enforce_admission and dataset == DAILY_SNAPSHOT_DATASET) else None
        if record_context is not None and len(record_context) != len(records):
            raise ValueError("record_context must align with records")
        for index, record in enumerate(records):
            if bool(getattr(record, "is_rejected", False)):
                continue
            if dataset == MINUTE_SNAPSHOT_DATASET:
                if record_context is not None:
                    rec_run_id = _market_snapshot_text(record_context[index][0], field_name="ingest_run_id")
                    rec_market = record_context[index][1]
                    rec_extra: tuple[str | None, ...] = (default_market, connector_market)
                elif default_market not in (None, ""):
                    rec_run_id = run_id
                    rec_market = default_market
                    rec_extra = (connector_market,)
                else:
                    rec_run_id = run_id
                    rec_market = connector_market
                    rec_extra = ()
            else:
                rec_run_id, rec_market = (
                    (
                        _market_snapshot_text(record_context[index][0], field_name="ingest_run_id"),
                        record_context[index][1],
                    )
                    if record_context is not None
                    else (run_id, default_market)
                )
                rec_extra = ()
            candidate = self._point_from_record(
                record,
                ingest_run_id=rec_run_id,
                default_market=rec_market,
                extra_markets=rec_extra,
                dataset=dataset,
            )
            if candidate is None:
                continue
            symbol, point, calendar_evidence = candidate
            if admission is not None and not admission(symbol):
                skipped_non_member.add(symbol)
                continue
            grouped.setdefault(symbol, []).append((point, calendar_evidence))
            accepted_record_count += 1
        return run_id, observed, replace_days, grouped, accepted_record_count, skipped_non_member

    def run_minute_projection_transaction(
        self,
        fn: Callable[[_MinuteProjectionTxn], Any],
        *,
        may_write: bool = True,
    ) -> Any:
        """Run minute-projection checks, withdrawals, and writes on one locked, synced snapshot view."""
        if self.store_mode == "sqlite":
            with self._lock:
                with _sqlite_errors("projection"), self._backend.transaction() as tx:
                    try:
                        rows = tx._conn.execute(
                            "SELECT symbol, dataset, digest, record, observed_at FROM snapshot_current"
                            " WHERE dataset=? ORDER BY symbol",
                            (MINUTE_SNAPSHOT_DATASET,),
                        ).fetchall()
                    except sqlite3.Error as exc:
                        raise SnapshotStoreError(f"snapshot current store read failed: {exc}") from exc
                    current: dict[tuple[str, str], LatestMarketSnapshot] = {
                        (sym, ds): _snapshot_from_row((sym, ds), (digest, bytes(record), observed_at))
                        for sym, ds, digest, record, observed_at in rows
                    }
                    txn = _MinuteProjectionTxn(self, current, tx=tx, allow_writes=True)
                    result = fn(txn)
                if txn.changed:
                    self._backend.maintain()
                    self._export_after_write()
                return result
        with self._lock:
            try:
                if not self.path.exists() and not may_write:
                    return fn(_MinuteProjectionTxn(self, {}, allow_writes=False))
                self.path.parent.mkdir(parents=True, exist_ok=True)
                file_preexisted = self.path.exists()
                with self._open_exclusive(self.path) as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        current = self._current_locked(handle)
                        pre_write_sig = self._journal_signature
                        txn = _MinuteProjectionTxn(self, current, allow_writes=True)
                        result = fn(txn)
                        if txn.pending_lines:
                            if self.store_mode == "dual":
                                self._ensure_dual_mode_persisted()
                            handle.seek(0, os.SEEK_END)
                            for key, note_line, raw_line in txn.pending_lines:
                                handle.write(raw_line + "\n")
                                self._note_line(key, note_line)
                            self._commit_locked(handle, current)
                            if not file_preexisted:
                                directory_fd = os.open(self.path.parent, os.O_RDONLY)
                                try:
                                    os.fsync(directory_fd)
                                finally:
                                    os.close(directory_fd)
                        if self.store_mode == "dual":
                            self._shadow_reconcile_targets(
                                current,
                                dataset=MINUTE_SNAPSHOT_DATASET,
                                target_specs=txn.shadow_targets,
                                extra_upserts=txn.upserts,
                                extra_deletes=txn.deletes,
                                pre_write_sig=pre_write_sig,
                            )
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return result
            except MarketSnapshotStateError:
                self._latest_by_symbol = {}
                self._invalidate()
                raise
            except (OSError, UnicodeError) as exc:
                self._invalidate()
                raise MarketSnapshotStateError(
                    f"market snapshot projection failed: {self.path}"
                ) from exc

    def append_normalized_records(
        self,
        records: Sequence[Any],
        *,
        ingest_run_id: str,
        observed_at: str | None = None,
        default_market: str | None = None,
        connector: Any | None = None,
        dataset: str = DAILY_SNAPSHOT_DATASET,
        record_context: Sequence[tuple[str, str | None]] | None = None,
        enforce_admission: bool = True,
        replace_sessions: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Project normalized stored closes into one bounded snapshot per (symbol, dataset).

        ``record_context`` (seeding only) gives each record its own (ingest_run_id, default_market)
        so a replay of stored partitions builds the same points a live run would have built.
        With ``enforce_admission`` the daily projection keeps only symbols the active-universe
        admission hook accepts; seeding passes ``False`` because the caller already admitted it.
        """

        dataset = _snapshot_dataset(dataset)
        (
            run_id,
            observed,
            replace_days,
            grouped,
            accepted_record_count,
            skipped_non_member,
        ) = self._collect_normalized_records(
            records,
            ingest_run_id=ingest_run_id,
            observed_at=observed_at,
            default_market=default_market,
            connector=connector,
            dataset=dataset,
            record_context=record_context,
            enforce_admission=enforce_admission,
            replace_sessions=replace_sessions,
        )

        if not grouped:
            return self._batch_result(run_id, 0, (), skipped_non_member)

        project_kwargs = {"replace_sessions": replace_days} if replace_days else {}
        updated: list[LatestMarketSnapshot] = []
        if self.store_mode == "sqlite":
            with self._lock:
                # Phase 1 (no write lock held): read the current versions and build the next ones.
                prepared: dict[tuple[str, str], tuple[str | None, LatestMarketSnapshot, tuple[str, str, str]]] = {}
                for symbol in sorted(grouped):
                    # Yield the GIL between keys: encode/compress work must not stall in-process readers.
                    time.sleep(0)
                    key = (symbol, dataset)
                    with _sqlite_errors("read"):
                        row = self._backend.get(*key)
                    candidate = self._project_symbol(
                        symbol,
                        _snapshot_from_row(key, row) if row else None,
                        grouped[symbol],
                        dataset,
                        observed,
                        **project_kwargs,
                    )
                    if candidate is not None:
                        prepared[key] = (row[0] if row else None, candidate, _snapshot_row(candidate))
                # Phase 2: ONE short transaction per batch; rows another writer changed meanwhile are a retryable conflict.
                if prepared:
                    with _sqlite_errors("append"):
                        with self._backend.transaction() as tx:
                            tx.put_many({key: (prior, new_row) for key, (prior, _c, new_row) in prepared.items()})
                        self._backend.maintain()
                    # a row whose digest equals the stored one was left untouched by put_many
                    updated.extend(cand for key, (prior, cand, row) in prepared.items() if prior != row[0])
                if updated:
                    self._export_after_write()
            return self._batch_result(run_id, accepted_record_count, updated, skipped_non_member)
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                file_preexisted = self.path.exists()
                with self._open_exclusive(self.path) as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    try:
                        current = self._current_locked(handle)
                        pre_write_sig = self._journal_signature
                        pending_writes: list[tuple[tuple[str, str], LatestMarketSnapshot, str]] = []
                        for symbol in sorted(grouped):
                            candidate = self._project_symbol(
                                symbol,
                                current.get((symbol, dataset)),
                                grouped[symbol],
                                dataset,
                                observed,
                                **project_kwargs,
                            )
                            if candidate is None:
                                continue
                            line = self._envelope_line(candidate.to_dict())
                            pending_writes.append(((symbol, dataset), candidate, line))
                        if pending_writes:
                            if self.store_mode == "dual":
                                self._ensure_dual_mode_persisted()
                            handle.seek(0, os.SEEK_END)
                            for key, candidate, line in pending_writes:
                                handle.write(line + "\n")
                                current[key] = candidate
                                self._note_line(key, line)
                                updated.append(candidate)
                        if dataset == MINUTE_SNAPSHOT_DATASET:
                            if updated:
                                self._commit_locked(handle, current)
                                if not file_preexisted:
                                    directory_fd = os.open(self.path.parent, os.O_RDONLY)
                                    try:
                                        os.fsync(directory_fd)
                                    finally:
                                        os.close(directory_fd)
                            else:
                                self._publish(current)
                            if self.store_mode == "dual":
                                self._shadow_reconcile_targets(
                                    current,
                                    dataset=dataset,
                                    target_specs=[(sym, frozenset()) for sym in sorted(grouped)],
                                    extra_upserts={(snap.symbol, snap.dataset): snap for snap in updated},
                                    pre_write_sig=pre_write_sig,
                                )
                        else:
                            self._commit_locked(handle, current)
                            if not file_preexisted:
                                directory_fd = os.open(self.path.parent, os.O_RDONLY)
                                try:
                                    os.fsync(directory_fd)
                                finally:
                                    os.close(directory_fd)
                            if self.store_mode == "dual":
                                self._shadow_apply_with_minute_sync(
                                    current,
                                    pre_write_sig=pre_write_sig,
                                    upserts={(snap.symbol, snap.dataset): snap for snap in updated},
                                )
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except MarketSnapshotStateError:
                self._latest_by_symbol = {}
                self._invalidate()
                raise
            except (OSError, UnicodeError) as exc:
                self._invalidate()
                raise MarketSnapshotStateError(
                    f"market snapshot append failed: {self.path}"
                ) from exc

        return self._batch_result(run_id, accepted_record_count, updated, skipped_non_member)

    @staticmethod
    def _batch_result(
        run_id: str,
        accepted_record_count: int,
        updated: Sequence[LatestMarketSnapshot],
        skipped_non_member: set[str],
    ) -> dict[str, Any]:
        return {
            "schema_version": MARKET_SNAPSHOT_BATCH_SCHEMA_VERSION,
            "ingest_run_id": run_id,
            "accepted_record_count": accepted_record_count,
            "updated_snapshot_count": len(updated),
            "snapshots": [snapshot.to_public_dict() for snapshot in updated],
            **({"non_member_symbol_count": len(skipped_non_member)} if skipped_non_member else {}),
        }


def market_snapshot_writer_samples() -> dict[str, str]:
    """Isolated protocol witnesses, written by the real store, never provider replay.

    Artifact admission executes this in a network-disabled container with only a
    scratch /tmp. Extend this bounded contract whenever a persisted form changes.
    The existing extended-v1 bytes and their snapshot/PIT/receipt IDs stay intact;
    no downgrade serializer exists for provisional points or withdrawals.
    """
    import tempfile
    from .connectors.base import SourceRecord

    observed = "2026-11-12T08:00:00Z"
    lineage = {
        "collector_source_id": "collector-tw-twse-price-history",
        "exchange_endpoint": "https://www.twse.com.tw/exchangeReport/MI_INDEX",
        "bundle_sha256": "a" * 64, "trade_date": "2026-11-12",
    }

    def record(*, provisional=False, dataset=DAILY_SNAPSHOT_DATASET):
        metadata = {"symbol": "2330.TWSE", "event_time": "2026-11-12T05:30:00Z",
                    "close": 100.0, "market": "TW", "dataset": dataset}
        if provisional:
            metadata[COLLECTOR_CLOSE_KEY] = {**lineage, "provisional": True, "official": False}
        return SourceRecord(
            source_id=lineage["collector_source_id"] if provisional else "official-fixture",
            connector_id="protocol-fixture", source_type="market",
            title="isolated protocol witness", content_ref="fixture://source/protocol",
            metadata=metadata, created_at=observed,
        )

    samples = {}
    saved_mode = os.environ.get("MARKET_SNAPSHOT_STORE")
    os.environ["MARKET_SNAPSHOT_STORE"] = "journal"  # witnesses are journal bytes whatever the flag says
    globals()["_PROTOCOL_WITNESS_ACTIVE"] = True
    try:
        with tempfile.TemporaryDirectory(prefix="source-protocol-") as scratch:
            for name in ("official_daily", "collector_close", "close_reconciliation", *_INTRADAY_SNAPSHOT_DATASETS):
                path = Path(scratch) / (name + ".jsonl")
                store = LatestMarketSnapshotStore(path)
                dataset = name if name in _INTRADAY_SNAPSHOT_DATASETS else DAILY_SNAPSHOT_DATASET
                provisional = name in ("collector_close", "close_reconciliation")
                store.append_normalized_records([record(provisional=provisional, dataset=dataset)],
                    ingest_run_id="fixture-provisional" if provisional else "fixture-official",
                    observed_at=observed, dataset=dataset)
                if name == "close_reconciliation":
                    store.append_normalized_records([record()], ingest_run_id="fixture-official",
                                                    observed_at=observed)
                samples[name] = path.read_text(encoding="utf-8")
                if dataset != DAILY_SNAPSHOT_DATASET:
                    if not store.withdraw_sessions("2330.TWSE", dataset, ["2026-11-12"], observed_at=observed):
                        raise MarketSnapshotStateError("protocol witness did not exercise withdrawal")
                    samples[name + "_withdrawal"] = path.read_text(encoding="utf-8")
    finally:
        globals()["_PROTOCOL_WITNESS_ACTIVE"] = False
        if saved_mode is None:
            os.environ.pop("MARKET_SNAPSHOT_STORE", None)
        else:
            os.environ["MARKET_SNAPSHOT_STORE"] = saved_mode
    return dict(sorted(samples.items()))


__all__ = [
    "DERIVED_ON_READ_SNAPSHOT_DATASETS",
    "NOT_STORED_DERIVE_ON_READ",
    "MarketSnapshotWriteBusy",
    "MARKET_SNAPSHOT_STORE_MODES",
    "CHECKSUM_ALGORITHM",
    "SCHEMA_VERSION",
    "RequirementSnapshot",
    "RequirementSnapshotStore",
    "RequirementStateError",
    "RequirementStateStore",
    "MARKET_SNAPSHOT_SCHEMA_VERSION",
    "MARKET_SNAPSHOT_COMPACT_SCHEMA_VERSION",
    "MARKET_SNAPSHOT_BATCH_SCHEMA_VERSION",
    "MARKET_SNAPSHOT_CHECKSUM_ALGORITHM",
    "MarketSnapshotStateError",
    "MarketSnapshotPoint",
    "LatestMarketSnapshot",
    "LatestMarketSnapshotStore",
    "DAILY_SNAPSHOT_DATASET",
    "MINUTE_SNAPSHOT_DATASET",
    "snapshot_dataset_for_frequency",
]
