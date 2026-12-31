"""Persistent configured-connector fetch support for source ingestion."""

from __future__ import annotations

import copy
import json
import os
import threading
import urllib.parse
import urllib.request
import urllib.error
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from services.external_egress import is_internal_host, open_external_url, open_internal_service_url

from .active_universe import (
    FINMIND_CURSOR_MAX_INCOMPLETE_ATTEMPTS,
    FINMIND_CURSOR_REASON_MAX_CHARS,
    FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS,
    FINMIND_INCOMPLETE_DEFER_DAYS,
    canonical_tw_fundamental_symbol,
    is_intraday_minute_store_job,
    parse_finmind_fundamental_cursor,
    serialize_finmind_fundamental_cursor,
)
from .connectors import SourceConnector, SourceEvidenceError, SourceRecord
from .connectors.agora_owner import AGORA_OWNER_ADAPTER_TOKEN, AGORA_PLATFORM_SOURCE_CONNECTOR_ID, AgoraOwnerAdapter
from .connectors.collector_bundle import (
    COLLECTOR_BUNDLE_ADAPTER_TOKEN, CollectorPullResult, deferred_collector_acknowledgement,
)
from .connectors.finmind_taiwan import (
    FinMindCredentialError,
    FinMindFetchError,
    FinMindLiveFetcher,
    FinMindQuotaError,
    FinMindTaiwanKBarAdapter,
    FinMindTransientError,
)
from .external_sources import validate_external_source_connector, validate_external_source_record
from .intraday_backfill import DEFAULT_UNIVERSE_SIZE, POST_CLOSE_OUTCOME_SCHEMA, run_post_close_session
from .intraday_store import IntradayStore
from .provider_adapters import execute_provider_owned_adapter, validate_provider_adapter_token
from .process_lock import exclusive_file_lock
from .scheduler import IngestBatch, release_collector_delivery

FINMIND_KBAR_ADAPTER_TOKEN = "FinMindTaiwanKBarAdapter.records_from_kbar_payload"


# TW-OFFICIAL-CHIP-FULL-MARKET-AND-SESSION-DATE-20261120: the full TWSE/TPEx chip response (~1310 rows) must fit one
# run; the profile budget is 3000 (connector_definitions.TW_OFFICIAL_CHIP_FULL_MARKET_MAX_RECORDS). Adapters with
# their own tighter guard (FinMind per-job budget in deploy_nonprod_vm.sh) keep enforcing it themselves.
PROVIDER_OWNED_ADAPTER_MAX_RECORDS = 5000

SENSITIVE_CONFIG_KEYS = {
    "api_key",
    "apikey",
    "access_token",
    "authorization",
    "bearer_token",
    "client_secret",
    "password",
    "private_key",
    "secret",
    "secret_key",
    "token",
}


@dataclass(frozen=True)
class ConnectorScheduleConfig:
    """Autonomous schedule configuration for a configured connector."""

    connector_id: str
    interval_seconds: int
    enabled: bool
    updated_at: str
    schema_version: str = "connector_schedule_config.v1"

    def __post_init__(self) -> None:
        if not str(self.connector_id).strip():
            raise SourceEvidenceError("schedule connector_id is required")
        if self.interval_seconds < 0:
            raise SourceEvidenceError("schedule interval_seconds must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "connector_id": self.connector_id,
            "interval_seconds": self.interval_seconds,
            "enabled": self.enabled,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ConnectorScheduleConfig":
        return cls(
            connector_id=str(data["connector_id"]),
            interval_seconds=int(data.get("interval_seconds", 0)),
            enabled=bool(data.get("enabled", False)),
            updated_at=str(data["updated_at"]),
            schema_version=str(data.get("schema_version", "connector_schedule_config.v1")),
        )


class JsonlConnectorScheduleStore:
    """Append/replay store for connector autonomous schedule configuration."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._lock = threading.RLock()
        self._schedules: dict[str, ConnectorScheduleConfig] = {}
        self.reload()

    def reload(self) -> None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()

    def _reload_unlocked(self) -> None:
        self._schedules = {}
        if not self.path.exists():
            return
        for line_no, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SourceEvidenceError(f"Invalid connector schedule JSONL at {self.path}:{line_no}: {exc.msg}") from exc
            record_type = str(entry.get("record_type") or "")
            payload = entry.get("payload")
            if not isinstance(payload, Mapping):
                raise SourceEvidenceError(f"Invalid connector schedule payload at {self.path}:{line_no}")
            if record_type == "connector_schedule":
                config = ConnectorScheduleConfig.from_dict(payload)
                self._schedules[config.connector_id] = config
            else:
                raise SourceEvidenceError(f"Unsupported connector schedule record: {record_type or '<missing>'}")

    def upsert_schedule(
        self,
        connector_id: str,
        *,
        interval_seconds: int,
        enabled: bool,
    ) -> ConnectorScheduleConfig:
        if not str(connector_id).strip():
            raise SourceEvidenceError("schedule connector_id is required")
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            existing = self._schedules.get(connector_id)
            if (
                existing is not None
                and existing.interval_seconds == interval_seconds
                and existing.enabled == enabled
            ):
                return existing
            config = ConnectorScheduleConfig(
                connector_id=connector_id,
                interval_seconds=interval_seconds,
                enabled=enabled,
                updated_at=_utc_now(),
            )
            self._append("connector_schedule", connector_id, config.to_dict())
            self._schedules[connector_id] = config
            return config

    def get_schedule(self, connector_id: str) -> ConnectorScheduleConfig | None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            return self._schedules.get(connector_id)

    def list_schedules(self) -> list[ConnectorScheduleConfig]:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            return list(self._schedules.values())

    def _append(self, record_type: str, record_id: str, payload: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file_preexisted = self.path.exists()
        entry = {
            "schema_version": "connector_schedule_store.v1",
            "record_type": record_type,
            "record_id": record_id,
            "payload": dict(payload),
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if not file_preexisted:
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ConfiguredConnector:
    connector: SourceConnector
    fetch: Mapping[str, Any]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector": self.connector.to_dict(),
            "fetch": dict(self.fetch),
            "updated_at": self.updated_at,
        }


class JsonlConfiguredConnectorStore:
    """Append/replay store for connector fetch configuration and fetch state."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._lock = threading.RLock()
        self._configs: dict[str, ConfiguredConnector] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._read_key: tuple[int, int, int] | None = None
        self._read_offset = 0
        self._read_line_no = 0
        self.reload()

    def reload(self) -> None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()

    def _stat_key(self) -> tuple[int, int, int] | None:
        try:
            stat = self.path.stat()
            return (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except OSError:
            return None

    def _reload_unlocked(self) -> None:
        """Bring the projections up to date with the journal.

        Same file identity and unchanged stat: nothing to read. Same inode that only grew: apply the
        appended complete lines. Anything else (replaced, truncated, same-size rewrite, missing):
        full replay. The result always equals a full replay of the file.
        """
        key = self._stat_key()
        if key is None:
            self._configs = {}
            self._states = {}
            self._read_key = None
            self._read_offset = 0
            self._read_line_no = 0
            return
        previous = self._read_key
        if previous is not None and key == previous:
            return
        if (
            previous is None
            or key[0] != previous[0]
            or key[1] < previous[1]
            or key[1] == previous[1]
        ):
            self._configs = {}
            self._states = {}
            self._read_offset = 0
            self._read_line_no = 0
        with self.path.open("rb") as handle:
            handle.seek(self._read_offset)
            while raw := handle.readline():
                complete = raw.endswith(b"\n")
                try:
                    line = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise SourceEvidenceError(
                        f"Invalid connector config JSONL at {self.path}:{self._read_line_no + 1}: {exc.reason}"
                    ) from exc
                self._apply_line_unlocked(line, self._read_line_no + 1)
                if not complete:
                    break  # unterminated tail: applied like a full replay, re-read once completed
                self._read_offset = handle.tell()
                self._read_line_no += 1
        self._read_key = key

    def _apply_line_unlocked(self, line: str, line_no: int) -> None:
        if not line.strip():
            return
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SourceEvidenceError(f"Invalid connector config JSONL at {self.path}:{line_no}: {exc.msg}") from exc
        record_type = str(entry.get("record_type") or "")
        payload = entry.get("payload")
        if not isinstance(payload, Mapping):
            raise SourceEvidenceError(f"Invalid connector config payload at {self.path}:{line_no}")
        if record_type == "connector_config":
            connector_payload = payload.get("connector")
            fetch_payload = payload.get("fetch")
            if not isinstance(connector_payload, Mapping) or not isinstance(fetch_payload, Mapping):
                raise SourceEvidenceError(f"Invalid connector config record at {self.path}:{line_no}")
            connector = validate_external_source_connector(SourceConnector.from_dict(connector_payload))
            self._configs[connector.connector_id] = ConfiguredConnector(
                connector=connector,
                fetch=dict(fetch_payload),
                updated_at=str(payload.get("updated_at") or _utc_now()),
            )
        elif record_type == "connector_fetch_state":
            connector_id = str(payload.get("connector_id") or "")
            if not connector_id:
                raise SourceEvidenceError(f"Invalid connector fetch state at {self.path}:{line_no}")
            self._states[connector_id] = dict(payload)
        else:
            raise SourceEvidenceError(f"Unsupported connector config record: {record_type or '<missing>'}")

    @staticmethod
    def _copy_config(config: ConfiguredConnector) -> ConfiguredConnector:
        return ConfiguredConnector(
            connector=config.connector, fetch=copy.deepcopy(dict(config.fetch)), updated_at=config.updated_at
        )

    def upsert_config(self, connector: SourceConnector, fetch: Mapping[str, Any]) -> ConfiguredConnector:
        connector = validate_external_source_connector(connector)
        normalized_fetch = self.normalize_fetch_config(fetch)
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            existing = self._configs.get(connector.connector_id)
            if (
                existing is not None
                and existing.connector.to_dict() == connector.to_dict()
                and dict(existing.fetch) == normalized_fetch
            ):
                return existing
            config = ConfiguredConnector(connector=connector, fetch=normalized_fetch, updated_at=_utc_now())
            self._append("connector_config", connector.connector_id, config.to_dict())
            self._configs[connector.connector_id] = config
            return self._copy_config(config)

    def normalize_fetch_config(self, fetch: Mapping[str, Any]) -> dict[str, Any]:
        """Return the persisted fetch contract without mutating the store."""
        return self._validate_fetch_config(fetch)

    def get_config(self, connector_id: str) -> ConfiguredConnector | None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            config = self._configs.get(connector_id)
            return None if config is None else self._copy_config(config)

    def list_configs(self) -> list[ConfiguredConnector]:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            return [self._copy_config(c) for c in self._configs.values()]

    def read_snapshot(self) -> tuple[list[ConfiguredConnector], dict[str, dict[str, Any]]]:
        """Read configured connectors and their fetch states in one replay."""

        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            configs = [self._copy_config(c) for c in self._configs.values()]
            fetch_states = {
                config.connector.connector_id: self._fetch_state_unlocked(
                    config.connector.connector_id
                )
                for config in configs
            }
            return configs, fetch_states

    def get_fetch_state(self, connector_id: str) -> dict[str, Any]:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            return self._fetch_state_unlocked(connector_id)

    def _fetch_state_unlocked(self, connector_id: str) -> dict[str, Any]:
        return copy.deepcopy(
            self._states.get(
                connector_id,
                {
                    "connector_id": connector_id,
                    "attempts": 0,
                    "successful_attempts": 0,
                    "failed_attempts": 0,
                    "last_error": None,
                    "updated_at": None,
                },
            )
        )

    def record_fetch_attempt(
        self, connector_id: str, *, success: bool, error: str | None = None,
        collector_outcome: Mapping[str, Any] | None = None,
        intraday_outcome: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_unlocked()
            state = self._fetch_state_unlocked(connector_id)
            state["connector_id"] = connector_id
            state["attempts"] = int(state.get("attempts") or 0) + 1
            if collector_outcome is not None:
                state["collector_outcome"] = dict(collector_outcome)
            if intraday_outcome is not None:
                state["intraday_outcome"] = dict(intraday_outcome)
            if success:
                state["successful_attempts"] = int(state.get("successful_attempts") or 0) + 1
                state["last_error"] = None
            else:
                state["failed_attempts"] = int(state.get("failed_attempts") or 0) + 1
                state["last_error"] = str(error or "configured connector fetch failed")
            state["updated_at"] = _utc_now()
            self._append("connector_fetch_state", connector_id, state)
            self._states[connector_id] = state
            return copy.deepcopy(state)

    def _validate_fetch_config(self, fetch: Mapping[str, Any]) -> dict[str, Any]:
        _reject_inline_fetch_secrets(fetch)
        mode = str(fetch.get("mode") or "").strip()
        fail_until_attempt = int(fetch.get("fail_until_attempt") or 0)
        if fail_until_attempt < 0:
            raise SourceEvidenceError("fetch.fail_until_attempt must be >= 0")
        failure_reason = str(fetch.get("failure_reason") or "configured connector fetch failed")
        allow_empty = bool(fetch.get("allow_empty", False))
        empty_reason = str(fetch.get("empty_reason") or "")
        if allow_empty and not empty_reason.strip():
            raise SourceEvidenceError("fetch.empty_reason is required when fetch.allow_empty is true")

        if mode == "static_records":
            records = fetch.get("records")
            if not isinstance(records, list):
                raise SourceEvidenceError("fetch.records must be a list")
            return {
                "mode": mode,
                "records": [dict(record) for record in records],
                "next_watermark": fetch.get("next_watermark"),
                "allow_empty": allow_empty,
                "empty_reason": empty_reason,
                "fail_until_attempt": fail_until_attempt,
                "failure_reason": failure_reason,
            }

        if mode == "external_feed":
            url = str(fetch.get("url") or "").strip()
            if not url:
                raise SourceEvidenceError("fetch.url is required for external_feed")
            _validate_feed_url(url, "fetch.url")
            allowed_prefixes = _normalized_string_list(fetch.get("allowed_url_prefixes"))
            if not allowed_prefixes:
                raise SourceEvidenceError("fetch.allowed_url_prefixes is required for external_feed")
            for prefix in allowed_prefixes:
                _validate_feed_url(prefix, "fetch.allowed_url_prefixes")
            if not _url_is_allowed(url, allowed_prefixes):
                raise SourceEvidenceError("fetch.url is outside allowed_url_prefixes")
            network_scope = str(fetch.get("network_scope") or "external").strip()
            if network_scope not in {"external", "internal_service"}:
                raise SourceEvidenceError("fetch.network_scope must be external or internal_service")
            parsed_url = urllib.parse.urlparse(url)
            if network_scope == "external" and parsed_url.scheme not in {"https", "file"}:
                raise SourceEvidenceError("external network fetch.url must use https")
            if network_scope == "internal_service" and not is_internal_host(parsed_url.hostname or ""):
                raise SourceEvidenceError("internal_service fetch.url must target an internal host")
            timeout_seconds = float(fetch.get("timeout_seconds") or 5.0)
            if timeout_seconds <= 0 or timeout_seconds > 30:
                raise SourceEvidenceError("fetch.timeout_seconds must be > 0 and <= 30")
            max_bytes = int(fetch.get("max_bytes") or 1_000_000)
            if max_bytes <= 0 or max_bytes > 10_000_000:
                raise SourceEvidenceError("fetch.max_bytes must be > 0 and <= 10000000")
            max_records = int(fetch.get("max_records") or 100)
            if max_records <= 0 or max_records > 1000:
                raise SourceEvidenceError("fetch.max_records must be > 0 and <= 1000")
            return {
                "mode": mode,
                "url": url,
                "allowed_url_prefixes": allowed_prefixes,
                "timeout_seconds": timeout_seconds,
                "max_bytes": max_bytes,
                "max_records": max_records,
                "next_watermark": fetch.get("next_watermark"),
                "default_access_scope": _normalized_string_list(fetch.get("default_access_scope")) or ["public"],
                "respect_robots_txt": bool(fetch.get("respect_robots_txt", True)),
                "network_scope": network_scope,
                "allow_empty": allow_empty,
                "empty_reason": empty_reason,
                "fail_until_attempt": fail_until_attempt,
                "failure_reason": failure_reason,
            }

        if mode == "provider_owned_adapter":
            adapter = validate_provider_adapter_token(
                str(fetch.get("adapter") or fetch.get("provider_owned_fetcher") or "")
            )
            max_records = int(fetch.get("max_records") or 100)
            if max_records <= 0 or max_records > PROVIDER_OWNED_ADAPTER_MAX_RECORDS:
                raise SourceEvidenceError(
                    f"fetch.max_records must be > 0 and <= {PROVIDER_OWNED_ADAPTER_MAX_RECORDS}"
                )
            adapter_config = fetch.get("adapter_config") or {}
            request = fetch.get("request") or {}
            if not isinstance(adapter_config, Mapping):
                raise SourceEvidenceError("fetch.adapter_config must be an object")
            if not isinstance(request, Mapping):
                raise SourceEvidenceError("fetch.request must be an object")
            return {
                "mode": mode,
                "adapter": adapter,
                "adapter_config": dict(adapter_config),
                "request": dict(request),
                "max_records": max_records,
                "next_watermark": fetch.get("next_watermark"),
                "allow_empty": allow_empty,
                "empty_reason": empty_reason,
                "fail_until_attempt": fail_until_attempt,
                "failure_reason": failure_reason,
            }

        raise SourceEvidenceError("fetch.mode must be static_records, external_feed, or provider_owned_adapter")

    def _append(self, record_type: str, record_id: str, payload: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file_preexisted = self.path.exists()
        entry = {
            "schema_version": "source_connector_config_store.v1",
            "record_type": record_type,
            "record_id": record_id,
            "payload": dict(payload),
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if not file_preexisted:
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)


class ConfiguredConnectorFetcher:
    """Fetches source batches from connector-owned service configuration."""

    def __init__(
        self,
        store: JsonlConfiguredConnectorStore,
        *,
        intraday_store_root: str | Path | None = None,
        official_daily_root: str | Path | None = None,
        latest_market_snapshot_store: Any | None = None,
        intraday_reconcile_config_path: str | Path | None = None,
    ) -> None:
        self.store = store
        self._intraday_store_root = Path(intraday_store_root) if intraday_store_root is not None else None
        self._official_daily_root = Path(official_daily_root) if official_daily_root is not None else None
        self._latest_market_snapshot_store = latest_market_snapshot_store
        self._intraday_reconcile_config_path = (
            Path(intraday_reconcile_config_path) if intraday_reconcile_config_path is not None else None
        )

    def bind_intraday_context(
        self,
        *,
        intraday_store_root: str | Path | None = None,
        official_daily_root: str | Path | None = None,
        latest_market_snapshot_store: Any | None = None,
        intraday_reconcile_config_path: str | Path | None = None,
    ) -> None:
        """Bind existing runtime storage and snapshot stores for intraday post-close dispatch."""
        if intraday_store_root is not None:
            self._intraday_store_root = Path(intraday_store_root)
        if official_daily_root is not None:
            self._official_daily_root = Path(official_daily_root)
        if latest_market_snapshot_store is not None:
            self._latest_market_snapshot_store = latest_market_snapshot_store
        if intraday_reconcile_config_path is not None:
            self._intraday_reconcile_config_path = Path(intraday_reconcile_config_path)

    def _resolve_intraday_store(self) -> IntradayStore:
        if self._intraday_store_root is not None:
            return IntradayStore(self._intraday_store_root)
        return IntradayStore.from_env()

    def _resolve_official_daily_root(self) -> Path:
        if self._official_daily_root is not None:
            return self._official_daily_root
        env_market_root = str(os.environ.get("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT") or "").strip()
        if env_market_root:
            return Path(env_market_root)
        env_data_dir = str(os.environ.get("SOURCE_INGEST_DATA_DIR") or "").strip()
        if env_data_dir:
            return Path(env_data_dir) / "market_data_store"
        return self.store.path.parent / "market_data_store"

    def _resolve_intraday_snapshot_store(self) -> Any | None:
        if self._latest_market_snapshot_store is not None:
            return self._latest_market_snapshot_store
        env_snap = str(os.environ.get("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH") or "").strip()
        if env_snap:
            from .requirement_state import LatestMarketSnapshotStore

            return LatestMarketSnapshotStore(Path(env_snap))
        return None

    def _execute_intraday_minute_post_close(
        self,
        *,
        connector: SourceConnector,
        fetch: Mapping[str, Any],
        watermark: str | None,
        job_parameters: Mapping[str, Any] | None,
    ) -> tuple[dict[str, Any], str | None, str]:
        adapter_config = dict(fetch.get("adapter_config") or {})
        fetch_request = dict(fetch.get("request") or {})
        params = dict(job_parameters or {})
        merged = {**adapter_config, **fetch_request, **params}

        secret_ref_id = str(
            adapter_config.get("secret_ref_id")
            or connector.secret_ref_id
            or "env://FINMIND_API_TOKEN"
        )
        adapter = FinMindTaiwanKBarAdapter(
            connector_id=connector.connector_id,
            secret_ref_id=secret_ref_id,
        )
        fetcher = FinMindLiveFetcher(secret_ref_id=adapter.secret_ref_id)

        limits = [
            int(value)
            for value in (fetch.get("max_records"), merged.get("max_records"))
            if value is not None
        ]
        max_records_per_symbol_day = min(limits, default=adapter.max_records)
        if max_records_per_symbol_day < 1:
            raise SourceEvidenceError("fetch.max_records must be > 0 for provider_owned_adapter")

        symbols = _normalized_string_list(merged.get("symbols"))
        single_symbol = str(merged.get("symbol") or "").strip()
        if single_symbol and single_symbol not in symbols:
            symbols.append(single_symbol)
        session_date = str(merged.get("run_date") or merged.get("date") or "").strip()
        job_meta = merged.get("metadata") if isinstance(merged.get("metadata"), Mapping) else {}
        raw_max_symbols = job_meta.get("default_universe_size")
        max_symbols = (
            min(int(raw_max_symbols), DEFAULT_UNIVERSE_SIZE)
            if raw_max_symbols not in (None, "")
            else DEFAULT_UNIVERSE_SIZE
        )
        max_requests = (
            int(merged["max_requests"])
            if merged.get("max_requests") not in (None, "")
            else None
        )
        closed_dates = _normalized_string_list(merged.get("closed_dates"))
        holidays = _normalized_string_list(merged.get("holidays"))
        is_trading_day = merged.get("is_trading_day") if callable(merged.get("is_trading_day")) else None

        result = run_post_close_session(
            store=self._resolve_intraday_store(),
            fetcher=fetcher,
            symbols=symbols,
            session_date=session_date,
            official_daily_root=self._resolve_official_daily_root(),
            snapshot_store=self._resolve_intraday_snapshot_store(),
            adapter=adapter,
            reconcile_config_path=self._intraday_reconcile_config_path,
            max_symbols=max_symbols,
            max_requests=max_requests,
            max_records_per_symbol_day=max_records_per_symbol_day,
            closed_dates=closed_dates,
            holidays=holidays,
            is_trading_day=is_trading_day,
        )
        outcome = result.compact_outcome()
        next_watermark = result.session_date if result.status == "reconciled" else watermark
        empty_reason = f"intraday_post_close:{result.status}:{result.session_date}"
        return outcome, next_watermark, empty_reason

    def fetch_batch(
        self,
        connector_id: str,
        watermark: str | None,
        *,
        trace_id: str = "",
        job_parameters: Mapping[str, Any] | None = None,
    ) -> IngestBatch:
        # Keep ownership through outcome recording and batch construction.
        with ExitStack() as pending:
            batch = self._fetch_batch(connector_id, watermark, trace_id, job_parameters, pending)
            pending.pop_all()
            return batch

    def _fetch_batch(
        self,
        connector_id: str,
        watermark: str | None,
        trace_id: str,
        job_parameters: Mapping[str, Any] | None,
        pending: ExitStack,
    ) -> IngestBatch:
        config = self.store.get_config(connector_id)
        if config is None:
            raise SourceEvidenceError(f"Connector fetch is not configured: {connector_id}")

        state = self.store.get_fetch_state(connector_id)
        attempt_number = int(state.get("attempts") or 0) + 1
        fail_until_attempt = int(config.fetch.get("fail_until_attempt") or 0)
        if attempt_number <= fail_until_attempt:
            reason = str(config.fetch.get("failure_reason") or "configured connector fetch failed")
            self.store.record_fetch_attempt(connector_id, success=False, error=reason)
            raise SourceEvidenceError(reason)

        collector_outcome = None
        collector_result = None
        intraday_outcome = None
        intraday_empty_reason = None
        is_intraday_dispatch = False
        try:
            if connector_id == AGORA_PLATFORM_SOURCE_CONNECTOR_ID:
                # Only the reconciler may supply the private adapter and its request.
                # The shared pipeline commits the returned cursor after evidence and receipt.
                adapter = AgoraOwnerAdapter()
                if (config.connector.metadata.get("tenant_id") != adapter.tenant_id
                        or config.fetch != self.store.normalize_fetch_config(adapter.fetch_config())
                        or job_parameters and dict(job_parameters) != {"tenant_id": adapter.tenant_id}):
                    raise SourceEvidenceError("invalid Agora scheduled fetch or tenant mismatch")
                request = {**config.fetch["request"], "watermark": watermark}
                records = execute_provider_owned_adapter(
                    connector=config.connector, fetch={**config.fetch, "request": request}, trace_id=trace_id,
                )
                next_watermark = records[-1].metadata["cursor"] if records else watermark
            elif config.fetch.get("mode") == "external_feed":
                payload = self._fetch_external_payload(config.fetch)
                record_payloads = payload.get("records")
                if not isinstance(record_payloads, list):
                    raise SourceEvidenceError("external feed records must be a list")
                max_records = int(config.fetch.get("max_records") or 0)
                if len(record_payloads) > max_records:
                    raise SourceEvidenceError(f"external feed records exceeds fetch.max_records={max_records}")
                next_watermark = payload.get("next_watermark", config.fetch.get("next_watermark"))
                records = tuple(
                    self._source_record_from_config(
                        payload,
                        connector=config.connector,
                        watermark=watermark,
                        fetch=config.fetch,
                    )
                    for payload in record_payloads
                )
            elif config.fetch.get("mode") == "provider_owned_adapter":
                fetch = config.fetch
                adapter_token = validate_provider_adapter_token(
                    str(fetch.get("adapter") or fetch.get("provider_owned_fetcher") or "")
                )
                if adapter_token == AGORA_OWNER_ADAPTER_TOKEN:
                    raise SourceEvidenceError("Agora adapter requires the reserved platform connector")
                has_inline_payload = bool(
                    isinstance(fetch.get("request"), Mapping)
                    and fetch["request"].get("payload") not in (None, "", [], {})
                )
                if adapter_token == FINMIND_KBAR_ADAPTER_TOKEN and is_intraday_minute_store_job(
                    config.connector.connector_id,
                    job_parameters,
                    has_inline_payload=has_inline_payload,
                ):
                    is_intraday_dispatch = True
                    intraday_outcome, next_watermark, intraday_empty_reason = (
                        self._execute_intraday_minute_post_close(
                            connector=config.connector,
                            fetch=fetch,
                            watermark=watermark,
                            job_parameters=job_parameters,
                        )
                    )
                    records = ()
                else:
                    if fetch.get("adapter") == COLLECTOR_BUNDLE_ADAPTER_TOKEN:
                        request = dict(fetch.get("request") or {})
                        request.setdefault("watermark", watermark)
                        fetch = {**fetch, "request": request}
                    rotation = (
                        job_parameters.get("gate_coverage_rotation")
                        if isinstance(job_parameters, Mapping)
                        else None
                    )
                    if (
                        connector_id in FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS
                        and isinstance(rotation, Mapping)
                        and fetch.get("adapter") != COLLECTOR_BUNDLE_ADAPTER_TOKEN
                    ):
                        records = _execute_isolated_finmind_gate_fetch(
                            connector=config.connector,
                            fetch=fetch,
                            trace_id=trace_id,
                            job_parameters=job_parameters,
                            rotation=rotation,
                        )
                        records = _order_finmind_gate_records(
                            records,
                            rotation.get("active_symbols") or (),
                        )
                        next_watermark = _advance_finmind_gate_cursor(
                            watermark=watermark,
                            records=records,
                            rotation=rotation,
                        )
                    else:
                        with deferred_collector_acknowledgement():
                            result = execute_provider_owned_adapter(
                                connector=config.connector,
                                fetch=fetch,
                                trace_id=trace_id,
                                job_parameters=job_parameters,
                                preserve_collector_outcome=True,
                            )
                            if isinstance(result, CollectorPullResult):
                                pending.callback(release_collector_delivery, result.delivery)
                        if isinstance(result, CollectorPullResult):
                            collector_result = result
                            records = result.records
                            next_watermark = result.next_cursor
                            collector_outcome = {
                                "observed": dict(result.observed), "paused_reasons": list(result.paused_reasons),
                                "complete": result.complete, "no_new_data": result.no_new_data,
                                "bundle_count": result.bundle_count, "next_cursor": result.next_cursor,
                                "feature_rejected": list(result.feature_rejected),
                            }
                            if not records and not result.no_new_data:
                                reasons = [*result.paused_reasons, *result.observed.get("reasons", ())]
                                collector_outcome["observed"] = {
                                    **result.observed, "health_state": "degraded",
                                    "reasons": [*result.observed.get("reasons", ()), "collector_empty_unproven"],
                                }
                                raise SourceEvidenceError("collector empty outcome is not verified no-new-data: "
                                                          + "; ".join(reasons or ["no complete consumed bundle evidence"]))
                        else:
                            records = result
                            next_watermark = config.fetch.get("next_watermark")
            else:
                record_payloads = config.fetch.get("records", [])
                next_watermark = config.fetch.get("next_watermark")
                records = tuple(
                    self._source_record_from_config(
                        payload,
                        connector=config.connector,
                        watermark=watermark,
                        fetch=config.fetch,
                    )
                    for payload in record_payloads
                )
        except Exception as exc:
            if (config.fetch.get("mode") == "provider_owned_adapter"
                    and config.fetch.get("adapter") == COLLECTOR_BUNDLE_ADAPTER_TOKEN
                    and collector_outcome is None):
                # Verification/transport failures must not leave a prior healthy empty
                # outcome looking current in the persisted fetch-state readback.
                collector_outcome = {
                    "observed": {"health_state": "degraded", "reasons": ["collector_pull_failed"]},
                    "complete": False, "no_new_data": False,
                }
            if is_intraday_dispatch and intraday_outcome is None:
                attached = getattr(exc, "intraday_outcome", None)
                if isinstance(attached, Mapping):
                    intraday_outcome = dict(attached)
                else:
                    intraday_outcome = {
                        "schema_version": POST_CLOSE_OUTCOME_SCHEMA,
                        "status": "failed",
                        "session_date": str((job_parameters or {}).get("run_date") or (job_parameters or {}).get("date") or "")[:10] or None,
                        "error_type": type(exc).__name__,
                        "reason": str(exc)[:200],
                    }
            self.store.record_fetch_attempt(connector_id, success=False, error=str(exc),
                                           collector_outcome=collector_outcome,
                                           intraday_outcome=intraday_outcome)
            raise
        self.store.record_fetch_attempt(connector_id, success=True, collector_outcome=collector_outcome,
                                       intraday_outcome=intraday_outcome)
        empty_ok = bool(config.fetch.get("allow_empty", False))
        empty_reason = str(config.fetch.get("empty_reason") or "") or None
        if collector_result is not None:
            empty_ok = collector_result.no_new_data
            empty_reason = "verified collector consumed cursor; no new data" if empty_ok else None
        elif intraday_outcome is not None:
            empty_ok = True
            empty_reason = intraday_empty_reason
        return IngestBatch(
            records=tuple(r for r in records if not (
                collector_result is not None and r.source_type.value == "market"
                and config.connector.source_type.value in {"macro", "social"})),
            derived_records=tuple(r for r in records if (
                collector_result is not None and r.source_type.value == "market"
                and config.connector.source_type.value in {"macro", "social"})),
            collector_delivery=collector_result.delivery if collector_result is not None else None,
            next_watermark=next_watermark,
            empty_ok=empty_ok,
            empty_reason=empty_reason,
            metadata={
                "fetch_mode": config.fetch.get("mode"),
                "job_parameters": dict(job_parameters or {}),
                **({"collector_outcome": collector_outcome} if collector_outcome is not None else {}),
                **({"intraday_outcome": intraday_outcome} if intraday_outcome is not None else {}),
            },
        )

    def _fetch_external_payload(self, fetch: Mapping[str, Any]) -> Mapping[str, Any]:
        url = str(fetch["url"])
        allowed_prefixes = _normalized_string_list(fetch.get("allowed_url_prefixes"))
        _validate_feed_url(url, "fetch.url")
        for prefix in allowed_prefixes:
            _validate_feed_url(prefix, "fetch.allowed_url_prefixes")
        if not _url_is_allowed(url, allowed_prefixes):
            raise SourceEvidenceError("external feed URL is outside allowed_url_prefixes")
        if bool(fetch.get("respect_robots_txt", True)):
            _assert_robots_allowed(
                url,
                allowed_prefixes,
                float(fetch["timeout_seconds"]),
                network_scope=str(fetch.get("network_scope") or "external"),
            )
        max_bytes = int(fetch["max_bytes"])
        raw: bytes
        if url.startswith("file://"):
            path = Path(urllib.parse.unquote(urllib.parse.urlparse(url).path))
            with path.open("rb") as handle:
                raw = handle.read(max_bytes + 1)
        else:
            request = urllib.request.Request(
                url,
                headers={"Accept": "application/json", "User-Agent": "pantheon-source-ingest/0.1"},
            )
            with _open_configured_url(
                request,
                caller="source_ingest.configured_feed",
                timeout=float(fetch["timeout_seconds"]),
                network_scope=str(fetch.get("network_scope") or "external"),
                allowed_prefixes=allowed_prefixes,
            ) as response:
                final_url = response.geturl()
                _validate_feed_url(final_url, "external feed redirect")
                if not _url_is_allowed(final_url, allowed_prefixes):
                    raise SourceEvidenceError("external feed redirect is outside allowed_url_prefixes")
                if bool(fetch.get("respect_robots_txt", True)):
                    _assert_robots_allowed(
                        final_url,
                        allowed_prefixes,
                        float(fetch["timeout_seconds"]),
                        network_scope=str(fetch.get("network_scope") or "external"),
                    )
                raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise SourceEvidenceError(f"external feed response exceeds fetch.max_bytes={max_bytes}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceEvidenceError("external feed response must be UTF-8 JSON") from exc
        if not isinstance(payload, Mapping):
            raise SourceEvidenceError("external feed response must be a JSON object")
        return payload

    def _source_record_from_config(
        self,
        payload: Mapping[str, Any],
        *,
        connector: SourceConnector,
        watermark: str | None,
        fetch: Mapping[str, Any],
    ) -> SourceRecord:
        metadata = dict(payload.get("metadata") or {})
        if watermark is not None:
            metadata.setdefault("starting_watermark", watermark)
        metadata.setdefault("license_scope", connector.license_scope)
        metadata.setdefault("access_scope", list(fetch.get("default_access_scope") or ["public"]))
        if fetch.get("mode") == "external_feed":
            metadata.setdefault("source_feed_url", fetch.get("url"))
            metadata.setdefault("source_fetch_mode", "external_feed")
        record = SourceRecord(
            source_id=str(payload["source_id"]),
            connector_id=str(payload.get("connector_id") or connector.connector_id),
            source_type=str(payload.get("source_type") or connector.source_type.value),
            title=str(payload["title"]),
            content_ref=str(payload["content_ref"]),
            status=str(payload.get("status") or "normalized"),
            metadata=metadata,
            trace_id=str(payload.get("trace_id") or ""),
            created_at=payload.get("created_at") or _utc_now(),
        )
        return validate_external_source_record(record, connector=connector)


def _is_finmind_rotation_transient(error: BaseException | None) -> bool:
    # Broker retries transport errors. Only fundamentals rotation skips JSON 5xx too.
    return isinstance(error, FinMindTransientError) or (
        type(error) is FinMindFetchError
        and error.quota_meta.get("http_status") == 200
        and error.api_status is not None
        and 500 <= error.api_status <= 599
    )


def _execute_isolated_finmind_gate_fetch(
    *,
    connector: SourceConnector,
    fetch: Mapping[str, Any],
    trace_id: str,
    job_parameters: Mapping[str, Any] | None,
    rotation: Mapping[str, Any],
) -> tuple[SourceRecord, ...]:
    """Run active symbols first, then each non-active rotation symbol in isolation.

    Failures on a non-active rotation symbol (fetch error, empty rows, or missing
    companion dataset) are recorded in ``refresh_coverage.per_symbol`` and never
    prevent active symbols or healthy peer rotation symbols from committing.
    ``FinMindCredentialError`` always propagates; ``FinMindQuotaError`` halts
    remaining rotation calls without marking skipped symbols incomplete;
    transport failures and explicit JSON 5xx skip only the affected non-active symbol without
    halting peer symbols or marking it incomplete.
    """
    params = dict(job_parameters or {})
    merged_req = {
        **dict(fetch.get("adapter_config") or {}),
        **dict(fetch.get("request") or {}),
        **params,
    }
    limits = [int(v) for v in (fetch.get("max_records"), merged_req.get("max_records")) if v is not None]
    effective_max_records = min(limits, default=500)

    active_symbols = [str(s) for s in (rotation.get("active_symbols") or ()) if str(s).strip()]
    active_canon = {canonical_tw_fundamental_symbol(s) for s in active_symbols}
    full_history_starts = dict(params.get("symbol_history_starts") or {})
    full_history_by_canon = {
        canonical_tw_fundamental_symbol(str(k)): str(v) for k, v in full_history_starts.items()
    }
    active_history_starts = {
        k: v for k, v in full_history_starts.items() if canonical_tw_fundamental_symbol(str(k)) in active_canon
    }
    non_active_page_symbols: list[str] = []
    seen_non_active_canon: set[str] = set()
    for s in (rotation.get("page_symbols") or ()):
        sym = str(s).strip()
        canon = canonical_tw_fundamental_symbol(sym)
        if not sym or not canon or canon in active_canon or canon in seen_non_active_canon:
            continue
        seen_non_active_canon.add(canon)
        non_active_page_symbols.append(sym)

    all_records: list[SourceRecord] = []
    merged_per_symbol: dict[str, dict[str, Any]] = {}
    requested_symbols: list[str] = []
    covered_symbols: list[str] = []
    missing_symbols: list[str] = []
    failed_symbols: list[str] = []
    all_window_starts: list[str] = []
    merged_history_starts: dict[str, str] = {}
    base_coverage: dict[str, Any] = {}

    def _absorb_coverage(cov: Mapping[str, Any] | None) -> None:
        nonlocal base_coverage
        if not isinstance(cov, Mapping):
            return
        if not base_coverage:
            base_coverage = {
                "dataset": cov.get("dataset"),
                "window_end": cov.get("window_end"),
                "windows": list(cov.get("windows") or ()),
            }
        ws = cov.get("window_start")
        if ws:
            all_window_starts.append(str(ws))
        for code in (cov.get("requested_symbols") or ()):
            code_str = str(code)
            if code_str and code_str not in requested_symbols:
                requested_symbols.append(code_str)
        for code in (cov.get("covered_symbols") or ()):
            code_str = str(code)
            if code_str and code_str not in covered_symbols:
                covered_symbols.append(code_str)
        for code in (cov.get("missing_symbols") or ()):
            code_str = str(code)
            if code_str and code_str not in missing_symbols:
                missing_symbols.append(code_str)
        raw_ps = cov.get("per_symbol")
        if isinstance(raw_ps, Mapping):
            for k, v in raw_ps.items():
                if isinstance(v, Mapping):
                    merged_per_symbol[str(k)] = dict(v)
        raw_hs = cov.get("symbol_history_starts")
        if isinstance(raw_hs, Mapping):
            for k, v in raw_hs.items():
                merged_history_starts[str(k)] = str(v)

    # Pass A: active symbols run together; any failure propagates unchanged.
    if active_symbols:
        active_job_params = dict(params)
        active_job_params["symbols"] = list(active_symbols)
        if active_history_starts:
            active_job_params["symbol_history_starts"] = active_history_starts
        else:
            active_job_params.pop("symbol_history_starts", None)
        active_records = execute_provider_owned_adapter(
            connector=connector,
            fetch=fetch,
            trace_id=trace_id,
            job_parameters=active_job_params,
        )
        all_records.extend(active_records)
        if active_records:
            _absorb_coverage(active_records[0].metadata.get("refresh_coverage"))

    # Pass B: each non-active rotating symbol executes in isolation.
    quota_exhausted = False
    for rot_sym in non_active_page_symbols:
        canon = canonical_tw_fundamental_symbol(rot_sym)
        code = canon.partition(".")[0]
        rot_start = full_history_starts.get(rot_sym) or full_history_by_canon.get(canon)
        if code and code not in requested_symbols:
            requested_symbols.append(code)
        if quota_exhausted:
            merged_per_symbol[code] = {
                "symbol_canonical": canon,
                "requested_start": rot_start,
                "covered": False,
                "row_count": 0,
                "missing": True,
                "skipped_reason": "quota_exhausted",
            }
            if code and code not in missing_symbols:
                missing_symbols.append(code)
            continue
        remaining_cap = effective_max_records - len(all_records)
        if remaining_cap < 1:
            merged_per_symbol[code] = {
                "symbol_canonical": canon,
                "requested_start": rot_start,
                "covered": False,
                "row_count": 0,
                "missing": True,
                "skipped_reason": "max_records_budget_exhausted",
            }
            if code and code not in missing_symbols:
                missing_symbols.append(code)
            continue
        rot_job_params = dict(params)
        rot_job_params["symbols"] = [rot_sym]
        rot_job_params["max_records"] = remaining_cap
        if rot_start is not None:
            rot_job_params["symbol_history_starts"] = {rot_sym: rot_start}
        else:
            rot_job_params.pop("symbol_history_starts", None)
        try:
            rot_records = execute_provider_owned_adapter(
                connector=connector,
                fetch=fetch,
                trace_id=trace_id,
                job_parameters=rot_job_params,
            )
        except FinMindCredentialError:
            raise
        except (SourceEvidenceError, FinMindFetchError, RuntimeError, OSError) as exc:
            cause = getattr(exc, "__cause__", None)
            msg = str(exc)
            if isinstance(exc, FinMindQuotaError) or isinstance(cause, FinMindQuotaError):
                quota_exhausted = True
                merged_per_symbol[code] = {
                    "symbol_canonical": canon,
                    "requested_start": rot_start,
                    "covered": False,
                    "row_count": 0,
                    "missing": True,
                    "skipped_reason": "quota_exhausted",
                    "error": msg[:200],
                }
            elif _is_finmind_rotation_transient(exc) or _is_finmind_rotation_transient(cause):
                merged_per_symbol[code] = {
                    "symbol_canonical": canon,
                    "requested_start": rot_start,
                    "covered": False,
                    "row_count": 0,
                    "missing": True,
                    "skipped_reason": "transient_fetch_error",
                    "error": msg[:200],
                }
                if code and code not in failed_symbols:
                    failed_symbols.append(code)
            elif "max_records cannot hold the complete window" in msg:
                merged_per_symbol[code] = {
                    "symbol_canonical": canon,
                    "requested_start": rot_start,
                    "covered": False,
                    "row_count": 0,
                    "missing": True,
                    "skipped_reason": "over_max_records_budget",
                    "error": msg[:200],
                }
            elif "returned no rows for any requested symbol" in msg:
                merged_per_symbol[code] = {
                    "symbol_canonical": canon,
                    "requested_start": rot_start,
                    "covered": False,
                    "row_count": 0,
                    "missing": True,
                    "failure_reason": "no_rows",
                }
            else:
                merged_per_symbol[code] = {
                    "symbol_canonical": canon,
                    "requested_start": rot_start,
                    "covered": False,
                    "row_count": 0,
                    "missing": True,
                    "failure_reason": "fetch_error",
                    "error": msg[:200],
                }
                if code and code not in failed_symbols:
                    failed_symbols.append(code)
            if code and code not in missing_symbols:
                missing_symbols.append(code)
            continue
        all_records.extend(rot_records)
        if rot_records:
            _absorb_coverage(rot_records[0].metadata.get("refresh_coverage"))

    if not all_records:
        raise SourceEvidenceError(
            f"FinMind {rotation.get('dataset') or connector.connector_id} returned no rows for any requested symbol: "
            + ",".join(requested_symbols)
        )

    final_missing = [code for code in requested_symbols if code not in covered_symbols]
    unified_coverage: dict[str, Any] = {
        "status": "partial" if final_missing else "complete",
        "dataset": base_coverage.get("dataset") or rotation.get("dataset"),
        "window_start": min(all_window_starts) if all_window_starts else None,
        "window_end": base_coverage.get("window_end") or rotation.get("run_date"),
        "windows": base_coverage.get("windows") or [],
        "requested_symbols": requested_symbols,
        "covered_symbols": covered_symbols,
        "missing_symbols": final_missing,
        "symbol_history_starts": merged_history_starts,
        "per_symbol": merged_per_symbol,
    }
    if failed_symbols:
        unified_coverage["failed_symbols"] = failed_symbols

    full_symbols = list(params.get("symbols") or [])
    rebuilt: list[SourceRecord] = []
    for rec in all_records:
        meta = dict(rec.metadata)
        meta["refresh_coverage"] = unified_coverage
        ingest_job = meta.get("ingest_job")
        if isinstance(ingest_job, Mapping) and full_symbols:
            meta["ingest_job"] = {**dict(ingest_job), "symbols": list(full_symbols)}
        rebuilt.append(replace(rec, metadata=meta))
    return tuple(rebuilt)


def _order_finmind_gate_records(
    records: tuple[SourceRecord, ...],
    active_symbols: Any,
) -> tuple[SourceRecord, ...]:
    active_canon = {
        canonical_tw_fundamental_symbol(str(s))
        for s in (active_symbols or ())
        if canonical_tw_fundamental_symbol(str(s))
    }
    return tuple(
        sorted(
            records,
            key=lambda rec: (
                str(rec.metadata.get("event_time") or rec.metadata.get("date") or "")[:10],
                str(rec.metadata.get("available_time") or ""),
                1
                if canonical_tw_fundamental_symbol(
                    str(rec.metadata.get("symbol_canonical") or rec.metadata.get("symbol") or "")
                )
                in active_canon
                else 0,
                str(rec.metadata.get("symbol") or ""),
            ),
        )
    )


def _advance_finmind_gate_cursor(
    *,
    watermark: str | None,
    records: tuple[SourceRecord, ...],
    rotation: Mapping[str, Any],
) -> str | None:
    if not records:
        return watermark
    coverage = records[0].metadata.get("refresh_coverage")
    per_symbol = coverage.get("per_symbol") if isinstance(coverage, Mapping) else None
    if not isinstance(per_symbol, Mapping):
        return watermark
    mode = str(rotation.get("mode") or "")
    backfill_start = str(rotation.get("backfill_start") or "2022-01")
    backfill_start_iso = f"{backfill_start}-01" if len(backfill_start) == 7 else backfill_start[:10]
    page_symbols = [str(s) for s in (rotation.get("page_symbols") or ()) if str(s).strip()]
    target_union = [str(s) for s in (rotation.get("target_union") or ()) if str(s).strip()]
    run_date = str(rotation.get("run_date") or "")[:10] or None

    cursor = parse_finmind_fundamental_cursor(watermark)
    backfilled = set(cursor.get("backfilled") or ())
    incomplete = {str(k): dict(v) for k, v in (cursor.get("incomplete") or {}).items()}
    maint_after = cursor.get("maint_after")
    changed = False

    if mode == "backfill":
        for sym in page_symbols:
            canon = canonical_tw_fundamental_symbol(sym)
            code = canon.partition(".")[0]
            info = per_symbol.get(code)
            if not isinstance(info, Mapping):
                continue
            if info.get("skipped_reason"):
                continue
            req_start = str(info.get("requested_start") or "")[:10]
            is_complete = (
                bool(info.get("covered"))
                and not info.get("missing_datasets")
                and bool(req_start)
                and req_start <= backfill_start_iso
            )
            if is_complete:
                if canon not in backfilled:
                    backfilled.add(canon)
                    changed = True
                if canon in incomplete:
                    incomplete.pop(canon, None)
                    changed = True
            else:
                missing_ds = info.get("missing_datasets")
                if missing_ds:
                    reason = "missing_datasets:" + ",".join(str(d) for d in missing_ds)
                elif info.get("failure_reason"):
                    reason = str(info.get("failure_reason"))
                elif info.get("error"):
                    reason = "fetch_error"
                elif not req_start or req_start > backfill_start_iso:
                    reason = "insufficient_requested_start"
                else:
                    reason = "no_rows"
                prev = incomplete.get(canon) or {}
                attempts = int(prev.get("attempts") or 0) + 1
                deferred_until: str | None = None
                if attempts >= FINMIND_CURSOR_MAX_INCOMPLETE_ATTEMPTS and run_date:
                    deferred_until = (
                        date.fromisoformat(run_date[:10]) + timedelta(days=FINMIND_INCOMPLETE_DEFER_DAYS)
                    ).isoformat()
                incomplete[canon] = {
                    "attempts": attempts,
                    "last_attempt_date": run_date,
                    "deferred_until": deferred_until,
                    "reason": reason[:FINMIND_CURSOR_REASON_MAX_CHARS],
                }
                changed = True
    elif mode == "maintenance":
        last_seen: str | None = None
        for sym in page_symbols:
            canon = canonical_tw_fundamental_symbol(sym)
            code = canon.partition(".")[0]
            info = per_symbol.get(code)
            if not isinstance(info, Mapping) or info.get("skipped_reason"):
                continue
            last_seen = canon
        if last_seen is not None and last_seen != maint_after:
            maint_after = last_seen
            changed = True
    else:
        return watermark

    if not changed and watermark is not None:
        return watermark
    next_cursor = {
        "v": 1,
        "start": backfill_start,
        "backfilled": sorted(backfilled),
        "incomplete": incomplete,
        "maint_after": maint_after,
        "last_run_date": run_date or cursor.get("last_run_date"),
    }
    return serialize_finmind_fundamental_cursor(next_cursor, target_universe=target_union)


def _normalized_string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _url_is_allowed(url: str, allowed_prefixes: list[str]) -> bool:
    return any(url.startswith(prefix) for prefix in allowed_prefixes)


def _validate_feed_url(url: str, field_name: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https", "file"}:
        raise SourceEvidenceError(f"{field_name} must use http, https, or file scheme")
    if parsed.scheme in {"http", "https"} and not parsed.netloc:
        raise SourceEvidenceError(f"{field_name} must include a host")
    if parsed.username or parsed.password:
        raise SourceEvidenceError(f"{field_name} must not include inline credentials")
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    sensitive_query_keys = sorted(key for key in query if key.strip().lower() in SENSITIVE_CONFIG_KEYS)
    if sensitive_query_keys:
        raise SourceEvidenceError(f"{field_name} must not include inline secret query parameters")


def _open_configured_url(
    request: urllib.request.Request,
    *,
    caller: str,
    timeout: float,
    network_scope: str,
    allowed_prefixes: list[str],
):
    if network_scope == "internal_service":
        return open_internal_service_url(
            request,
            timeout=timeout,
            allowed_prefixes=allowed_prefixes,
            error_cls=SourceEvidenceError,
        )
    return open_external_url(request, caller=caller, timeout=timeout)


def _assert_robots_allowed(
    url: str,
    allowed_prefixes: list[str],
    timeout_seconds: float,
    *,
    network_scope: str = "external",
) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return
    robots_url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "/robots.txt", "", "", ""))
    _validate_feed_url(robots_url, "robots.txt URL")
    if not _url_is_allowed(robots_url, allowed_prefixes):
        raise SourceEvidenceError("robots.txt URL is outside allowed_url_prefixes")
    try:
        request = urllib.request.Request(
            robots_url,
            headers={"Accept": "text/plain", "User-Agent": "pantheon-source-ingest/0.1"},
        )
        with _open_configured_url(
            request,
            caller="source_ingest.configured_robots",
            timeout=timeout_seconds,
            network_scope=network_scope,
            allowed_prefixes=allowed_prefixes,
        ) as response:
            if response.status >= 400:
                return
            robots_txt = response.read(100_000).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise SourceEvidenceError("robots.txt denied source-ingest access") from exc
        return
    except OSError:
        return
    user_agent = "pantheon-source-ingest"
    if not _robots_allows(robots_txt, user_agent, parsed.path or "/"):
        raise SourceEvidenceError("robots.txt disallows source-ingest access to external feed")


def _robots_allows(robots_txt: str, user_agent: str, path: str) -> bool:
    active = False
    matched = False
    rules: list[tuple[str, str]] = []
    for raw_line in robots_txt.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            active = value == "*" or value.lower() == user_agent.lower()
            matched = matched or active
            continue
        if active and key in {"allow", "disallow"}:
            rules.append((key, value))
    if not matched:
        return True
    decision = True
    longest = -1
    for key, value in rules:
        if value == "":
            continue
        if path.startswith(value) and len(value) >= longest:
            longest = len(value)
            decision = key == "allow"
    return decision


def _reject_inline_fetch_secrets(fetch: Mapping[str, Any]) -> None:
    for key, value in fetch.items():
        normalized_key = str(key).strip().lower()
        if normalized_key == "records":
            continue
        if normalized_key in SENSITIVE_CONFIG_KEYS and value not in (None, "", [], {}):
            raise SourceEvidenceError(f"fetch.{key} must use connector.secret_ref_id instead of an inline secret")
        if isinstance(value, Mapping):
            for child_key, child_value in value.items():
                child_normalized = str(child_key).strip().lower()
                if child_normalized in SENSITIVE_CONFIG_KEYS and child_value not in (None, "", [], {}):
                    raise SourceEvidenceError(
                        f"fetch.{key}.{child_key} must use connector.secret_ref_id instead of an inline secret"
                    )
