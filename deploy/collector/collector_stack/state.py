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

    def to_dict(self) -> dict[str, Any]:
        return {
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

    @classmethod
    def from_dict(cls, source_id: str, data: Mapping[str, Any]) -> "SourceRuntimeState":
        return cls(
            source_id=source_id,
            consecutive_blocks=int(data.get("consecutive_blocks") or 0),
            paused=bool(data.get("paused", False)),
            paused_reason=str(data["paused_reason"]) if data.get("paused_reason") else None,
            paused_policy_hash=(
                str(data["paused_policy_hash"]) if data.get("paused_policy_hash") else None
            ),
            last_run_id=str(data["last_run_id"]) if data.get("last_run_id") else None,
            last_run_at=str(data["last_run_at"]) if data.get("last_run_at") else None,
            last_status=str(data.get("last_status") or "idle"),
            block_history=[str(x) for x in (data.get("block_history") or [])],
            retry_at=str(data["retry_at"]) if data.get("retry_at") else None,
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
    def get_source_state(
        self, source_id: str, *, current_policy_hash: str | None = None,
        now: datetime | None = None,
    ) -> SourceRuntimeState:
        data = self._load_all()
        raw = data["sources"].get(source_id)
        if raw is None:
            raw = {}
        elif not isinstance(raw, Mapping):
            raise CollectorStateError(f"collector state entry for source {source_id!r} must be a JSON object")
        try:
            state = SourceRuntimeState.from_dict(source_id, raw)
            if state.retry_at:
                _utc(state.retry_at)
            if state.last_run_at:
                _utc(state.last_run_at)
        except (ValueError, TypeError) as exc:
            raise CollectorStateError(f"collector state entry for source {source_id!r} is corrupt: {exc}") from exc
        now = now or datetime.now(timezone.utc)
        history = state.block_history or []
        rate_limited = bool(history) and all(reason.startswith("http_429:") for reason in history)
        # Migrate existing 429 pauses without granting an immediate retry before cooldown.
        if state.paused and rate_limited and not state.retry_at and state.last_run_at:
            state.retry_at = rate_limit_retry_at(state.last_run_at)
        missing_gdelt_export = (source_id == "collector-gdelt" and bool(history)
                                and all(reason.startswith("gdelt_http_404:")
                                        and reason.endswith(".export.CSV.zip") for reason in history))
        # Authorization/login blocks still need an explicit policy change. Only a
        # purely transient rate limit (or the old missing-export bug) auto-recovers.
        if (
            state.paused
            and ((current_policy_hash and state.paused_policy_hash
                  and current_policy_hash != state.paused_policy_hash)
                 or missing_gdelt_export
                 or (rate_limited and state.retry_at and now >= _utc(state.retry_at)))
        ):
            state.paused = False
            state.paused_reason = None
            state.paused_policy_hash = None
            state.consecutive_blocks = 0
            state.block_history = []
            state.last_status = "idle"
            state.retry_at = None
            self.save_source_state(state)
        return state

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
        else:
            history = list(state.block_history or [])
            history.append(block_reason)
            state.block_history = history[-self.auto_pause_threshold :]
            state.consecutive_blocks += 1
            if block_reason.startswith("http_429:") or state.consecutive_blocks >= self.auto_pause_threshold:
                state.paused = True
                state.paused_reason = (
                    f"auto_paused_after_{state.consecutive_blocks}_consecutive_blocks:"
                    + ";".join(history[-self.auto_pause_threshold :])
                )
                state.paused_policy_hash = policy_hash
                state.last_status = "paused"
                state.retry_at = (rate_limit_retry_at(finished_at, retry_after)
                                  if all(reason.startswith("http_429:") for reason in history) else None)
            else:
                state.last_status = "partial"

        self.save_source_state(state)
        return state

    @_transaction
    def close_capture_state(self, source_id: str, trade_date: str) -> dict[str, Any]:
        snapshot = self._load_all().get("close_capture", {}).get(source_id)
        if snapshot is None:
            return {}
        if not isinstance(snapshot, Mapping):
            raise CollectorStateError(f"collector close_capture entry for {source_id!r} must be a JSON object")
        return dict(snapshot) if snapshot.get("trade_date") == trade_date else {}

    @_transaction
    def record_close_capture(self, source_id: str, snapshot: Mapping[str, Any]) -> None:
        data = self._load_all()
        data.setdefault("close_capture", {})[source_id] = dict(snapshot)
        self._save_all(data)

    @_transaction
    def close_capture_status(self) -> dict[str, Any]:
        return dict(self._load_all().get("close_capture", {}))

    @staticmethod
    def _quota_count(quotas: Mapping[str, Any], quota_key: str, date_str: str) -> int:
        by_date = quotas.get(quota_key)
        if by_date is None:
            return 0
        if not isinstance(by_date, Mapping):
            raise CollectorStateError(f"collector quota entry for {quota_key!r} must be a JSON object")
        raw = by_date.get(date_str)
        if raw is None:
            return 0
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise CollectorStateError(f"collector quota count for {quota_key!r}/{date_str!r} is invalid: {raw!r}")
        return raw

    @_transaction
    def get_daily_quota_usage(self, quota_key: str, date_str: str) -> int:
        data = self._load_all()
        return self._quota_count(data["quotas"], quota_key, date_str)

    @_transaction
    def reserve_daily_units(self, quota_key: str, date_str: str, units: int, cap: int) -> bool:
        """Reserve ``units`` of one day's ``cap``. Only that day's count is kept, so the entry stays one line."""
        data = self._load_all()
        quotas = data["quotas"]
        used = self._quota_count(quotas, quota_key, date_str)
        if used + units > cap:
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
