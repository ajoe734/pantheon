"""Shared fetch state: daily 429 recovery and policy-gated authorization pauses."""

from __future__ import annotations

import json
import os
import tempfile
import fcntl
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import wraps
from threading import RLock
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse


@contextmanager
def recollection_lock(directory: Path):
    """One foreground recollection batch at a time across both venues."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "recollection.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)

LOGIN_URL_INDICATORS = (
    "/accounts/login",
    "/login",
    "/signin",
    "/auth/login",
    "__coig_login=1",
    "is_from_rle",
    "service_login",
    "sso.cmoney.tw",
)

RATE_LIMIT_BACKOFF_SECONDS = 86400
# Newest trade dates remembered per source (the longest history, TWSE suspensions since 2024, is ~700).
KEPT_TRADE_DATE_LIMIT = 1000


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def rate_limit_retry_at(finished_at: str, retry_after: str | None = None) -> str:
    """One retry per rolling day; never shorten a provider's Retry-After."""
    finished = _utc(finished_at)
    retry = finished + timedelta(seconds=RATE_LIMIT_BACKOFF_SECONDS)
    if retry_after:
        try:
            provider = (finished + timedelta(seconds=int(retry_after))
                        if retry_after.strip().isdigit() else parsedate_to_datetime(retry_after))
            retry = max(retry, provider.astimezone(timezone.utc))
        except (ValueError, TypeError, OverflowError):
            pass
    return retry.isoformat().replace("+00:00", "Z")


def _transaction(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.transaction():
            return method(self, *args, **kwargs)
    return locked


def classify_access_block(
    *,
    http_status: int,
    requested_url: str,
    final_url: str | None = None,
    location_header: str | None = None,
) -> str | None:
    """Return a block reason if the response is HTTP 429, 403, or a login redirect; else None."""

    for target in (final_url, location_header):
        if not target:
            continue
        lowered = str(target).strip().lower()
        parsed_path = urlparse(lowered).path
        if any(ind in lowered or parsed_path.startswith(ind) for ind in LOGIN_URL_INDICATORS):
            return f"login_redirect:{target}"

    if int(http_status) == 429:
        return f"http_429:{requested_url}"
    if int(http_status) == 403:
        return f"http_403:{requested_url}"
    if int(http_status) in {301, 302, 303, 307, 308}:
        target = str(final_url or location_header or "").strip().lower()
        if any(ind in target for ind in LOGIN_URL_INDICATORS):
            return f"login_redirect:{target}"

    return None


@dataclass
class SourceRuntimeState:
    source_id: str
    consecutive_blocks: int = 0
    paused: bool = False
    paused_reason: str | None = None
    paused_policy_hash: str | None = None
    last_run_id: str | None = None
    last_run_at: str | None = None
    last_status: str = "idle"
    block_history: list[str] | None = None
    retry_at: str | None = None
    last_blocked_at: str | None = None
    # A 429 deadline is pending, also when the block reason names something else (a login redirect).
    rate_limited: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "source_id": self.source_id,
            "consecutive_blocks": self.consecutive_blocks,
            "paused": self.paused,
            "paused_reason": self.paused_reason,
            "paused_policy_hash": self.paused_policy_hash,
            "last_run_id": self.last_run_id,
            "last_run_at": self.last_run_at,
            "last_status": self.last_status,
            "block_history": list(self.block_history or []),
            "retry_at": self.retry_at,
        }
        if self.last_blocked_at is not None:
            payload["last_blocked_at"] = self.last_blocked_at
        if self.rate_limited:
            payload["rate_limited"] = True
        return payload

    @classmethod
    def from_dict(cls, source_id: str, data: Mapping[str, Any]) -> "SourceRuntimeState":
        if "source_id" in data:
            raw_sid = data["source_id"]
            if not isinstance(raw_sid, str) or raw_sid != source_id:
                raise ValueError(f"source_id mismatch: {raw_sid!r} != {source_id!r}")
        if "consecutive_blocks" not in data:
            consecutive_blocks = 0
        else:
            raw_cb = data["consecutive_blocks"]
            if isinstance(raw_cb, bool) or not isinstance(raw_cb, int) or raw_cb < 0:
                raise ValueError(f"invalid consecutive_blocks: {raw_cb!r}")
            consecutive_blocks = raw_cb
        if "paused" not in data:
            paused = False
        else:
            raw_paused = data["paused"]
            if not isinstance(raw_paused, bool):
                raise ValueError(f"invalid paused flag: {raw_paused!r}")
            paused = raw_paused
        if "last_status" not in data:
            last_status = "idle"
        else:
            raw_status = data["last_status"]
            if not isinstance(raw_status, str) or not raw_status.strip():
                raise ValueError(f"invalid last_status: {raw_status!r}")
            last_status = raw_status
        if "block_history" not in data:
            block_history: list[str] = []
        else:
            raw_hist = data["block_history"]
            if not isinstance(raw_hist, list) or not all(isinstance(x, str) and bool(x) for x in raw_hist):
                raise ValueError(f"invalid block_history: {raw_hist!r}")
            block_history = list(raw_hist)

        def _opt_str(key: str) -> str | None:
            if key not in data or data[key] is None:
                return None
            val = data[key]
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"invalid {key}: {val!r}")
            return val

        paused_reason = _opt_str("paused_reason")
        paused_policy_hash = _opt_str("paused_policy_hash")
        last_run_id = _opt_str("last_run_id")
        last_run_at = _opt_str("last_run_at")
        retry_at = _opt_str("retry_at")
        last_blocked_at = _opt_str("last_blocked_at")
        rate_limited = data.get("rate_limited", False)
        if not isinstance(rate_limited, bool):
            raise ValueError(f"invalid rate_limited flag: {rate_limited!r}")
        if rate_limited and (not paused or retry_at is None):
            raise ValueError("rate limited state without its pause and retry_at")
        has_429 = any(reason.startswith("http_429:") for reason in block_history)
        if "last_blocked_at" in data and data["last_blocked_at"] is None and (consecutive_blocks > 0 or paused):
            raise ValueError("explicit null last_blocked_at on blocked state")
        if paused and has_429 and "retry_at" in data and data["retry_at"] is None:
            raise ValueError("explicit null retry_at on paused 429 state")
        if not paused and (
            paused_reason is not None
            or paused_policy_hash is not None
            or retry_at is not None
            or last_status == "paused"
        ):
            raise ValueError("inconsistent unpaused state")
        return cls(
            source_id=source_id,
            consecutive_blocks=consecutive_blocks,
            paused=paused,
            paused_reason=paused_reason,
            paused_policy_hash=paused_policy_hash,
            last_run_id=last_run_id,
            last_run_at=last_run_at,
            last_status=last_status,
            block_history=block_history,
            retry_at=retry_at,
            last_blocked_at=last_blocked_at,
            rate_limited=rate_limited,
        )


class CollectorStateError(RuntimeError):
    """Persisted collector-state.json exists but is unreadable or corrupt."""


class CollectorStateStore:
    """Persists per-source auto-pause and quota state on the collector host."""

    def __init__(self, state_file: Path | str, *, auto_pause_threshold: int = 2) -> None:
        self.state_file = Path(state_file)
        self.auto_pause_threshold = auto_pause_threshold
        self._mutex = RLock()
        self._lock_depth = 0

    @contextmanager
    def transaction(self):
        # Atomic rename protects a file, but does not protect concurrent
        # read/modify/write operations by different source timer containers.
        with self._mutex:
            if self._lock_depth:
                yield
                return
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            with self.state_file.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                    fcntl.flock(lock, fcntl.LOCK_UN)

    def _load_all(self) -> dict[str, Any]:
        try:
            text = self.state_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"sources": {}, "quotas": {}}
        except (OSError, UnicodeDecodeError) as exc:
            raise CollectorStateError(f"collector state file unreadable: {self.state_file}: {exc}") from exc
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise CollectorStateError(f"collector state file corrupt: {self.state_file}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise CollectorStateError(f"collector state file must be a JSON object: {self.state_file}")
        for section in ("sources", "quotas"):
            value = loaded.setdefault(section, {})
            if not isinstance(value, dict):
                raise CollectorStateError(f"collector state section {section!r} must be a JSON object: {self.state_file}")
        if "close_capture" in loaded and not isinstance(loaded["close_capture"], dict):
            raise CollectorStateError(f"collector state section 'close_capture' must be a JSON object: {self.state_file}")
        kept = loaded.get("kept_bundles", {})
        if not isinstance(kept, dict) or not all(
                isinstance(days, dict) and all(isinstance(entry, dict) for entry in days.values())
                for days in kept.values()):
            raise CollectorStateError(f"collector state section 'kept_bundles' is corrupt: {self.state_file}")
        return loaded

    def _save_all(self, data: Mapping[str, Any]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.state_file.name}.", dir=str(self.state_file.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True, ensure_ascii=False)
                handle.write("\n")
            os.replace(tmp_name, self.state_file)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    @_transaction
    def peek_source_state(self, source_id: str) -> SourceRuntimeState:
        """Read and validate one source's state without unpausing, migrating, or writing."""
        data = self._load_all()
        if source_id not in data["sources"]:
            raw: Mapping[str, Any] = {}
        else:
            raw = data["sources"][source_id]
            if not isinstance(raw, Mapping):
                raise CollectorStateError(f"collector state entry for source {source_id!r} must be a JSON object")
        try:
            state = SourceRuntimeState.from_dict(source_id, raw)
            if state.retry_at:
                _utc(state.retry_at)
            if state.last_run_at:
                _utc(state.last_run_at)
            if state.last_blocked_at:
                _utc(state.last_blocked_at)
        except (ValueError, TypeError) as exc:
            raise CollectorStateError(f"collector state entry for source {source_id!r} is corrupt: {exc}") from exc
        return state

    @_transaction
    def validate_quota_state(self, quota_key: str) -> None:
        """Validate every persisted date count under ``quota_key`` without mutating state."""
        data = self._load_all()
        quotas = data["quotas"]
        if quota_key not in quotas:
            return
        by_date = quotas[quota_key]
        if not isinstance(by_date, Mapping):
            raise CollectorStateError(f"collector quota entry for {quota_key!r} must be a JSON object")
        for date_str in by_date:
            self._quota_count(quotas, quota_key, str(date_str))

    @_transaction
    def get_source_state(
        self, source_id: str, *, current_policy_hash: str | None = None,
        now: datetime | None = None,
    ) -> SourceRuntimeState:
        state, unpaused = self._judge_source_state(source_id, current_policy_hash, now)
        if unpaused:
            self.save_source_state(state)
        return state

    @_transaction
    def effective_source_state(
        self, source_id: str, *, current_policy_hash: str | None = None,
        now: datetime | None = None,
    ) -> SourceRuntimeState:
        """The state ``get_source_state`` would return, without writing an unpause or a migration."""
        return self._judge_source_state(source_id, current_policy_hash, now)[0]

    def _judge_source_state(
        self, source_id: str, current_policy_hash: str | None, now: datetime | None,
    ) -> tuple[SourceRuntimeState, bool]:
        data = self._load_all()
        if source_id not in data["sources"]:
            raw: Mapping[str, Any] = {}
        else:
            raw = data["sources"][source_id]
            if not isinstance(raw, Mapping):
                raise CollectorStateError(f"collector state entry for source {source_id!r} must be a JSON object")
        try:
            state = SourceRuntimeState.from_dict(source_id, raw)
            if state.retry_at:
                _utc(state.retry_at)
            if state.last_run_at:
                _utc(state.last_run_at)
            if state.last_blocked_at:
                _utc(state.last_blocked_at)
        except (ValueError, TypeError) as exc:
            raise CollectorStateError(f"collector state entry for source {source_id!r} is corrupt: {exc}") from exc
        now = now or datetime.now(timezone.utc)
        history = state.block_history or []
        has_429 = state.rate_limited or any(reason.startswith("http_429:") for reason in history)
        has_non_429 = any(not reason.startswith("http_429:") for reason in history)
        # Migrate existing 429 pauses (where retry_at key is absent) without granting an immediate retry.
        if state.paused and has_429 and "retry_at" not in raw and state.last_run_at:
            state.retry_at = rate_limit_retry_at(state.last_run_at)
        missing_gdelt_export = (source_id == "collector-gdelt" and bool(history)
                                and all(reason.startswith("gdelt_http_404:")
                                        and reason.endswith(".export.CSV.zip") for reason in history))
        # Authorization/login pauses and 429 retry deadlines must each be satisfied independently.
        policy_changed = (
            bool(current_policy_hash)
            and bool(state.paused_policy_hash)
            and current_policy_hash != state.paused_policy_hash
        )
        retry_ready = (
            (not has_429 and state.retry_at is None)
            or (state.retry_at is not None and now >= _utc(state.retry_at))
        )
        auth_ready = (not has_non_429) or policy_changed
        can_unpause = (
            missing_gdelt_export
            or (bool(history) and auth_ready and retry_ready)
            or (not history and policy_changed and retry_ready)
        )
        if state.paused and can_unpause:
            if state.last_blocked_at is None and (state.consecutive_blocks > 0 or state.block_history) and state.last_run_at:
                state.last_blocked_at = state.last_run_at
            state.paused = False
            state.paused_reason = None
            state.paused_policy_hash = None
            state.consecutive_blocks = 0
            state.block_history = []
            state.last_status = "idle"
            state.retry_at = None
            state.rate_limited = False
            return state, True
        return state, False

    @_transaction
    def save_source_state(self, state: SourceRuntimeState) -> None:
        data = self._load_all()
        data["sources"][state.source_id] = state.to_dict()
        self._save_all(data)

    @_transaction
    def record_run_outcome(
        self,
        *,
        source_id: str,
        run_id: str,
        finished_at: str,
        policy_hash: str,
        block_reason: str | None,
        retry_after: str | None = None,
        http_status: int | None = None,
    ) -> SourceRuntimeState:
        state = self.get_source_state(source_id, current_policy_hash=policy_hash, now=_utc(finished_at))
        state.last_run_id = run_id
        state.last_run_at = finished_at

        if block_reason is None:
            state.consecutive_blocks = 0
            state.block_history = []
            state.paused = False
            state.paused_reason = None
            state.paused_policy_hash = None
            state.last_status = "complete"
            state.retry_at = None
            state.last_blocked_at = None
            state.rate_limited = False
        else:
            history = list(state.block_history or [])
            history.append(block_reason)
            state.block_history = history[-self.auto_pause_threshold :]
            state.consecutive_blocks += 1
            if state.last_blocked_at is None or _utc(finished_at) >= _utc(state.last_blocked_at):
                state.last_blocked_at = finished_at
            # A 429 that is also a login redirect carries both limits: its deadline and the policy change.
            rate_limited = block_reason.startswith("http_429:") or http_status == 429
            if rate_limited:
                state.rate_limited = True
                computed = rate_limit_retry_at(finished_at, retry_after)
                if state.retry_at:
                    earlier = _utc(state.retry_at)
                    later = _utc(computed)
                    state.retry_at = state.retry_at if earlier >= later else computed
                else:
                    state.retry_at = computed
            if rate_limited or state.consecutive_blocks >= self.auto_pause_threshold:
                state.paused = True
                state.paused_reason = (
                    f"auto_paused_after_{state.consecutive_blocks}_consecutive_blocks:"
                    + ";".join(history[-self.auto_pause_threshold :])
                )
                state.paused_policy_hash = policy_hash
                state.last_status = "paused"
            else:
                state.last_status = "partial"

        self.save_source_state(state)
        return state

    @_transaction
    def close_capture_state(self, source_id: str, trade_date: str) -> dict[str, Any]:
        close_capture = self._load_all().get("close_capture", {})
        if source_id not in close_capture:
            return {}
        snapshot = close_capture[source_id]
        if not isinstance(snapshot, Mapping):
            raise CollectorStateError(f"collector close_capture entry for {source_id!r} must be a JSON object")
        if "attempt_count" in snapshot:
            attempts = snapshot["attempt_count"]
            if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
                raise CollectorStateError(
                    f"collector close_capture attempt_count for {source_id!r} is invalid: {attempts!r}"
                )
        return dict(snapshot) if snapshot.get("trade_date") == trade_date else {}

    @_transaction
    def record_close_capture(self, source_id: str, snapshot: Mapping[str, Any]) -> bool:
        """Store one trade date's snapshot, unless a later trade date's is already stored."""
        data = self._load_all()
        entries = data.setdefault("close_capture", {})
        stored = entries.get(source_id)
        if isinstance(stored, Mapping) and str(stored.get("trade_date", "")) > str(snapshot.get("trade_date", "")):
            return False
        entries[source_id] = dict(snapshot)
        self._save_all(data)
        return True

    @_transaction
    def kept_bundles(self, source_id: str) -> dict[str, dict[str, Any]]:
        """Per trade date: the newest complete bundle that stored it, and the digest of its items."""
        return dict(self._load_all().get("kept_bundles", {}).get(source_id, {}))

    @_transaction
    def record_kept_bundles(self, source_id: str, entries: Mapping[str, Mapping[str, Any]]) -> None:
        data = self._load_all()
        stored = data.setdefault("kept_bundles", {}).setdefault(source_id, {})
        stored.update(entries)
        for day in sorted(stored)[:-KEPT_TRADE_DATE_LIMIT]:
            del stored[day]
        self._save_all(data)

    @_transaction
    def close_capture_status(self) -> dict[str, Any]:
        return dict(self._load_all().get("close_capture", {}))

    @staticmethod
    def _quota_count(quotas: Mapping[str, Any], quota_key: str, date_str: str) -> int:
        if quota_key not in quotas:
            return 0
        by_date = quotas[quota_key]
        if not isinstance(by_date, Mapping):
            raise CollectorStateError(f"collector quota entry for {quota_key!r} must be a JSON object")
        if date_str not in by_date:
            return 0
        raw = by_date[date_str]
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise CollectorStateError(f"collector quota count for {quota_key!r}/{date_str!r} is invalid: {raw!r}")
        return raw

    @_transaction
    def get_daily_quota_usage(self, quota_key: str, date_str: str) -> int:
        data = self._load_all()
        return self._quota_count(data["quotas"], quota_key, date_str)

    @_transaction
    def reserve_daily_units(self, quota_key: str, date_str: str, units: int, cap: int) -> bool:
        """Reserve ``units`` of one day's ``cap``. Only the latest day's count is kept, so the entry stays one
        line; a day before it is refused, as its count is gone and reserving would reset the later one."""
        data = self._load_all()
        quotas = data["quotas"]
        used = self._quota_count(quotas, quota_key, date_str)
        if used + units > cap or any(day > date_str for day in quotas.get(quota_key, {})):
            return False
        quotas[quota_key] = {date_str: used + units}
        self._save_all(data)
        return True

    @_transaction
    def add_daily_quota_usage(self, quota_key: str, date_str: str, units: int) -> int:
        data = self._load_all()
        quotas = data["quotas"]
        used = self._quota_count(quotas, quota_key, date_str)
        by_date = quotas.setdefault(quota_key, {})
        updated = used + int(units)
        by_date[date_str] = updated
        self._save_all(data)
        return updated
