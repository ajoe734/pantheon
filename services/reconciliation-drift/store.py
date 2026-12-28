from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import stat
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from services.foundation.postgres_json_store import PostgresJsonOwnerStore
from services.foundation.reliable_delivery import (
    ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
    _is_stale_temp_candidate,
    atomic_temp_path,
    inspect_json_object_file,
    json_values_equal,
    sweep_locked_stale_temp_siblings,
    sweep_stale_temp_siblings,
    verify_json_object_entries,
)

_LOG = logging.getLogger(__name__)


_JSON_WHITESPACE = " \t\r\n"

DEFAULT_SCHEDULED_RECONCILE_CLAIM_RETENTION_SECONDS = 24 * 3600.0
DEFAULT_TELEMETRY_CONSUME_CLAIM_RETENTION_SECONDS = 7 * 86400.0
DEFAULT_WORK_CLAIM_PRUNE_BATCH_SIZE = 500
DEFAULT_WORK_CLAIM_PRUNE_MAX_BATCHES = 10
WORK_CLAIM_MAX_BYTES = 50_000_000
WORK_CLAIM_HIGH_WATER = 45_000_000
# Completed receipts need identity, completion time and the exact replay result.
# Lease bookkeeping is only used to fence or retry unfinished work.
_COMPLETED_OVERHEAD = (
    "id", "lease_token", "lease_expires_at", "lease_acquired_at", "failed_at",
    "last_error", "updated_at", "created_at", "owner_id", "attempt_count",
)


def _compact_receipt(claim: dict) -> dict:
    if (claim.get("status") == "completed" and claim.get("completed_at")
            and claim.get("claim_id") and isinstance(claim.get("result"), dict)
            and not claim.get("lease_token") and not claim.get("lease_expires_at")
            and claim.get("work_type") in ("scheduled_reconcile", "telemetry_consume")):
        return {k: v for k, v in claim.items() if k not in _COMPLETED_OVERHEAD}
    return claim

SCHEDULED_CLAIM_RETENTION_SECONDS_ENV = (
    "RECONCILIATION_DRIFT_SCHEDULED_CLAIM_RETENTION_SECONDS"
)
SCHEDULED_CLAIM_RETENTION_HOURS_ENV = (
    "RECONCILIATION_DRIFT_SCHEDULED_CLAIM_RETENTION_HOURS"
)
TELEMETRY_CONSUME_CLAIM_RETENTION_SECONDS_ENV = (
    "RECONCILIATION_DRIFT_TELEMETRY_CONSUME_CLAIM_RETENTION_SECONDS"
)
TELEMETRY_CONSUME_CLAIM_RETENTION_DAYS_ENV = (
    "RECONCILIATION_DRIFT_TELEMETRY_CONSUME_CLAIM_RETENTION_DAYS"
)
WORK_CLAIM_PRUNE_BATCH_SIZE_ENV = "RECONCILIATION_DRIFT_WORK_CLAIM_PRUNE_BATCH_SIZE"
WORK_CLAIM_PRUNE_MAX_BATCHES_ENV = "RECONCILIATION_DRIFT_WORK_CLAIM_PRUNE_MAX_BATCHES"


class ReconciliationStoreError(RuntimeError):
    """Raised when a JSON map file cannot be safely read or written.

    Reads and writes fail closed on this error instead of silently
    treating malformed, truncated, or otherwise unrecoverable source
    bytes as an empty or partial map.
    """


def evaluation_in_window(
    record: Dict[str, Any],
    *,
    since: Optional[str] = None,
    until: Optional[str] = None,
    governed_breached_only: bool = False,
) -> bool:
    """Shared predicate for the evaluation list filters (JSON backend)."""
    evaluated_at = str(record.get("evaluated_at") or "")
    if since and evaluated_at < since:
        return False
    if until and evaluated_at > until:
        return False
    if governed_breached_only:
        return any(
            isinstance(check, dict) and check.get("governed_threshold_breached") is True
            for check in (record.get("drift_checks") or [])
        )
    return True


class ReconciliationDriftStore:
    backend: str = "json"

    def __init__(self, data_dir: str | Path, *, _sweep_on_init: bool = True) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.evaluations_path = self.data_dir / "drift_evaluations.json"
        self.alerts_path = self.data_dir / "alert_handoffs.json"
        self.reconciliation_records_path = self.data_dir / "reconciliation_records.json"
        self.drift_reports_path = self.data_dir / "drift_reports.json"
        self.work_claims_path = self.data_dir / "work_claims.json"
        self.worker_states_path = self.data_dir / "worker_states.json"
        if _sweep_on_init:
            try:
                self.sweep_stale_temps()
            except OSError:
                pass

    def sweep_stale_temps(
        self,
        *,
        min_age_seconds: float = ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
        now_ns: Optional[int] = None,
    ) -> List[Path]:
        """Remove stale temp siblings for all reconciliation JSON stores under lock."""
        removed: List[Path] = []
        for path in (
            self.evaluations_path,
            self.alerts_path,
            self.reconciliation_records_path,
            self.drift_reports_path,
            self.work_claims_path,
            self.worker_states_path,
        ):
            removed.extend(
                sweep_locked_stale_temp_siblings(
                    path,
                    lock_path=path.parent / f".{path.name}.lock",
                    keep_newer=True,
                    reclaim_corrupt_older_than_seconds=min_age_seconds,
                    allow_concatenated_objects=True,
                    now_ns=now_ns,
                )
            )
        return removed

    @contextlib.contextmanager
    def _locked(self, path: Path):
        """Hold a cross-process exclusive lock for the full transaction on `path`.

        A fresh file descriptor is opened per call so the lock is scoped to
        this transaction only (flock is per open-file-description), and it
        serializes readers and writers across every process attached to the
        same lock file, not just threads inside one process.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.parent / f".{path.name}.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _validate_map(self, path: Path, payload: Any) -> Dict[str, Dict[str, Any]]:
        if not isinstance(payload, dict):
            raise ReconciliationStoreError(
                f"{path}: expected a JSON object at the top level, got {type(payload).__name__}"
            )
        records: Dict[str, Dict[str, Any]] = {}
        for key, value in payload.items():
            if not isinstance(value, dict):
                raise ReconciliationStoreError(
                    f"{path}: record {key!r} must be a JSON object, got {type(value).__name__}"
                )
            records[str(key)] = value
        return records

    @staticmethod
    def _json_decoder(path: Path) -> json.JSONDecoder:
        """Return a strict decoder for durable store documents.

        Python's JSON defaults accept non-standard ``NaN``/``Infinity``
        constants and silently keep the last occurrence of a duplicate
        object key. Both can hide source corruption or discard a record, so
        store documents reject them explicitly. Later *complete* documents
        in a historical concatenated source are still merged in order by
        ``_read_concatenated_maps``.
        """

        def reject_constant(value: str) -> None:
            raise ReconciliationStoreError(
                f"{path}: non-standard JSON constant {value!r} is not allowed"
            )

        def parse_finite_float(value: str) -> float:
            parsed = float(value)
            if not math.isfinite(parsed):
                raise ReconciliationStoreError(
                    f"{path}: JSON number {value!r} is outside the finite float range"
                )
            return parsed

        def reject_duplicate_keys(pairs):
            payload: Dict[str, Any] = {}
            for key, value in pairs:
                if key in payload:
                    raise ReconciliationStoreError(
                        f"{path}: duplicate JSON object key {key!r} is not allowed"
                    )
                payload[key] = value
            return payload

        return json.JSONDecoder(
            parse_constant=reject_constant,
            parse_float=parse_finite_float,
            object_pairs_hook=reject_duplicate_keys,
        )

    def _read_concatenated_maps(self, path: Path, text: str) -> Dict[str, Dict[str, Any]]:
        """Recover a historical concatenated-map source file.

        Only succeeds when the entire non-whitespace input parses as one or
        more consecutive JSON documents whose values all satisfy the store
        map contract. Any malformed suffix, truncation, or invalid value
        fails closed instead of returning whatever was parsed so far. When
        the same id appears in more than one document, the later document
        wins.
        """
        decoder = self._json_decoder(path)
        documents: List[Any] = []
        offset = 0
        length = len(text)
        while offset < length:
            while offset < length and text[offset] in _JSON_WHITESPACE:
                offset += 1
            if offset >= length:
                break
            try:
                payload, offset = decoder.raw_decode(text, offset)
            except json.JSONDecodeError as exc:
                raise ReconciliationStoreError(
                    f"{path}: malformed JSON at offset {offset}: {exc}"
                ) from exc
            documents.append(payload)
        if not documents:
            raise ReconciliationStoreError(f"{path}: no JSON documents found")
        records: Dict[str, Dict[str, Any]] = {}
        for document in documents:
            records.update(self._validate_map(path, document))
        return records

    def _read_map_locked(self, path: Path) -> Dict[str, Dict[str, Any]]:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ReconciliationStoreError(f"{path}: failed to read: {exc}") from exc
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReconciliationStoreError(f"{path}: not valid UTF-8: {exc}") from exc
        if not text.strip(_JSON_WHITESPACE):
            raise ReconciliationStoreError(f"{path}: no complete JSON object found")
        decoder = self._json_decoder(path)
        try:
            payload = decoder.decode(text)
        except json.JSONDecodeError:
            return self._read_concatenated_maps(path, text)
        return self._validate_map(path, payload)

    def _read_map(self, path: Path) -> Dict[str, Dict[str, Any]]:
        with self._locked(path):
            return self._read_map_locked(path)

    @staticmethod
    def _fsync_dir(dir_path: Path) -> None:
        try:
            fd = os.open(str(dir_path), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    _FALLBACK_TEMP_SLOTS: tuple[str, ...] = ("fallback", "fallbk02")

    @classmethod
    def _temp_slot_candidates(cls, path: Path) -> tuple[Path, ...]:
        return (
            atomic_temp_path(path),
            path.with_name(f".{path.name}.tmp"),
            *(
                path.with_name(f"{path.name}.{slot}.tmp")
                for slot in cls._FALLBACK_TEMP_SLOTS
            ),
        )

    @classmethod
    def _try_open_empty_temp_slot(cls, path: Path) -> tuple[int, Path] | None:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        for candidate in cls._temp_slot_candidates(path):
            try:
                return os.open(candidate, flags, 0o666), candidate
            except FileExistsError:
                continue
        return None

    @classmethod
    def _open_exclusive_temp(cls, path: Path) -> tuple[int, Path]:
        """Open a free exclusive temp slot without deleting protected recovery files.

        Tries ``O_CREAT | O_EXCL`` across the bounded 4-slot set (``<name>.tmp``,
        ``.<name>.tmp``, ``<name>.fallback.tmp``, ``<name>.fallbk02.tmp``) under the
        caller-held exclusive store lock. All four names are recognized by
        ``_is_stale_temp_candidate`` while legacy ``sweep_local_temp`` rejects the
        two dotless fallback names as ``unknown_sibling`` instead of reclaiming them
        without content verification. When all 4 slots are occupied, runs the same
        age-and-content-gated ``sweep_stale_temp_siblings`` check (reclaiming only
        >24h corrupt/truncated or byte-identical regular temps while keeping fresh
        temps, valid differing recovery files, and non-regular entries) and retries
        ``O_EXCL`` once. If every bounded slot still holds protected data or a
        non-regular entry, fails closed with ``FileExistsError`` instead of deleting
        recovery data.
        """
        opened = cls._try_open_empty_temp_slot(path)
        if opened is not None:
            return opened
        sweep_stale_temp_siblings(
            path,
            keep_newer=True,
            reclaim_corrupt_older_than_seconds=ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
            allow_concatenated_objects=True,
        )
        opened = cls._try_open_empty_temp_slot(path)
        if opened is not None:
            return opened
        raise FileExistsError(
            f"unable to allocate exclusive temp file for {path}: "
            "all bounded temp slots hold retained or non-regular files"
        )

    def _write_map_locked(self, path: Path, payload: Dict[str, Dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Caller holds the exclusive store lock: one deterministic temp name per
        # store file, and legacy random-name leftovers are swept once per path.
        swept = self.__dict__.setdefault("_swept_temp_paths", set())
        if path not in swept:
            swept.add(path)
            sweep_stale_temp_siblings(
                path,
                keep_newer=True,
                reclaim_corrupt_older_than_seconds=ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
                allow_concatenated_objects=True,
            )
        tmp_name = ""
        try:
            # A retained newer/differing sibling may hold recovery data. Do not
            # truncate it or follow a symlink through any deterministic name.
            fd, candidate = self._open_exclusive_temp(path)
            tmp_name = str(candidate)
            try:
                handle = os.fdopen(fd, "w", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            with handle:
                if path == self.work_claims_path:
                    json.dump(payload, handle, separators=(",", ":"), allow_nan=False)
                else:
                    json.dump(payload, handle, indent=2, ensure_ascii=True, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
            tmp_name = ""
            self._fsync_dir(path.parent)
        finally:
            if tmp_name:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_name)

    @staticmethod
    def _storage_record_id(record_id: str, record: Dict[str, Any]) -> str:
        tenant_id = str(record.get("tenant_id") or "").strip()
        if not tenant_id:
            return record_id
        digest = hashlib.sha256(
            f"{tenant_id}\0{record_id}".encode("utf-8")
        ).hexdigest()
        return f"tenant-record-{digest}"

    def _put_record(self, path: Path, record_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
        if not record_id:
            raise ValueError("record_id is required")
        serializable = json.loads(json.dumps(record, allow_nan=False))
        storage_id = self._storage_record_id(record_id, serializable)
        with self._locked(path):
            records = self._read_map_locked(path)
            records[storage_id] = serializable
            self._write_map_locked(path, records)
        return records[storage_id]

    def _list_records(self, path: Path) -> List[Dict[str, Any]]:
        return list(self._read_map(path).values())

    def _count_records(self, path: Path) -> int:
        return len(self._read_map(path))

    @staticmethod
    def _record_matches_tenant(
        record: Optional[Dict[str, Any]],
        tenant_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        if record is None:
            return None
        expected_tenant = str(tenant_id or "").strip()
        if (
            expected_tenant
            and str(record.get("tenant_id") or "").strip() != expected_tenant
        ):
            return None
        return record

    def _get_record(
        self,
        path: Path,
        record_id: str,
        *,
        tenant_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        records = self._read_map(path)
        if tenant_id:
            storage_id = self._storage_record_id(
                record_id,
                {"tenant_id": tenant_id},
            )
            tenant_record = records.get(storage_id)
            tenant_record = self._record_matches_tenant(
                tenant_record,
                tenant_id,
            )
            if tenant_record is not None:
                return tenant_record
        direct = self._record_matches_tenant(
            records.get(record_id),
            tenant_id,
        )
        if direct is not None:
            return direct
        candidates = [
            record
            for record in records.values()
            if record_id
            in {
                str(record.get("id") or ""),
                str(record.get("evaluation_id") or ""),
                str(record.get("alert_id") or ""),
                str(record.get("record_id") or ""),
                str(record.get("drift_report_id") or ""),
                str(record.get("state_id") or ""),
            }
            and (not tenant_id or str(record.get("tenant_id") or "") == tenant_id)
        ]
        return candidates[0] if len(candidates) == 1 else None

    def _record_exists(
        self,
        path: Path,
        record_id: str,
        *,
        tenant_id: Optional[str] = None,
    ) -> bool:
        records = self._read_map(path)
        storage_id = self._storage_record_id(
            record_id,
            {"tenant_id": tenant_id} if tenant_id else {},
        )
        for key in {storage_id, record_id}:
            if self._record_matches_tenant(records.get(key), tenant_id) is not None:
                return True
        return False

    def evaluation_exists(
        self, evaluation_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        return self._record_exists(
            self.evaluations_path, evaluation_id, tenant_id=tenant_id
        )

    def list_evaluations_for_binding(
        self,
        binding_id: str,
        *,
        since: Optional[str] = None,
        until: Optional[str] = None,
        governed_breached_only: bool = False,
    ) -> List[Dict[str, Any]]:
        return [
            record
            for record in self._list_records(self.evaluations_path)
            if str(record.get("binding_id") or "") == binding_id
            and evaluation_in_window(
                record,
                since=since,
                until=until,
                governed_breached_only=governed_breached_only,
            )
        ]

    def drift_report_exists(
        self, report_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        return self._record_exists(
            self.drift_reports_path, report_id, tenant_id=tenant_id
        )

    def reconciliation_record_exists(
        self, record_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        return self._record_exists(
            self.reconciliation_records_path, record_id, tenant_id=tenant_id
        )

    def list_evaluations(
        self,
        *,
        since: Optional[str] = None,
        until: Optional[str] = None,
        governed_breached_only: bool = False,
    ) -> List[Dict[str, Any]]:
        return [
            record
            for record in self._list_records(self.evaluations_path)
            if evaluation_in_window(
                record,
                since=since,
                until=until,
                governed_breached_only=governed_breached_only,
            )
        ]

    def count_evaluations(self) -> int:
        return self._count_records(self.evaluations_path)

    def get_evaluation(
        self, evaluation_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_record(
            self.evaluations_path,
            evaluation_id,
            tenant_id=tenant_id,
        )

    def put_evaluation(self, evaluation: Dict[str, Any]) -> Dict[str, Any]:
        evaluation_id = str(evaluation.get("evaluation_id") or evaluation.get("id") or "").strip()
        evaluation["evaluation_id"] = evaluation_id
        evaluation["id"] = evaluation_id
        return self._put_record(self.evaluations_path, evaluation_id, evaluation)

    def list_alert_handoffs(self) -> List[Dict[str, Any]]:
        return self._list_records(self.alerts_path)

    def count_alert_handoffs(self) -> int:
        return self._count_records(self.alerts_path)

    def get_alert_handoff(
        self, alert_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_record(self.alerts_path, alert_id, tenant_id=tenant_id)

    def put_alert_handoff(self, alert: Dict[str, Any]) -> Dict[str, Any]:
        alert_id = str(alert.get("alert_id") or alert.get("id") or "").strip()
        alert["alert_id"] = alert_id
        alert["id"] = alert_id
        return self._put_record(self.alerts_path, alert_id, alert)

    def list_reconciliation_records(self) -> List[Dict[str, Any]]:
        return self._list_records(self.reconciliation_records_path)

    def count_reconciliation_records(self) -> int:
        return self._count_records(self.reconciliation_records_path)

    def get_reconciliation_record(
        self, record_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_record(
            self.reconciliation_records_path,
            record_id,
            tenant_id=tenant_id,
        )

    def put_reconciliation_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        record_id = str(record.get("record_id") or record.get("id") or "").strip()
        record["record_id"] = record_id
        record["id"] = record_id
        return self._put_record(self.reconciliation_records_path, record_id, record)

    def list_drift_reports(self) -> List[Dict[str, Any]]:
        return self._list_records(self.drift_reports_path)

    def count_drift_reports(self) -> int:
        return self._count_records(self.drift_reports_path)

    def get_drift_report(
        self, report_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_record(
            self.drift_reports_path,
            report_id,
            tenant_id=tenant_id,
        )

    def put_drift_report(self, report: Dict[str, Any]) -> Dict[str, Any]:
        report_id = str(report.get("drift_report_id") or report.get("id") or "").strip()
        report["drift_report_id"] = report_id
        report["id"] = report_id
        return self._put_record(self.drift_reports_path, report_id, report)

    def list_worker_states(self) -> List[Dict[str, Any]]:
        return self._list_records(self.worker_states_path)

    def count_worker_states(self) -> int:
        return self._count_records(self.worker_states_path)

    def get_worker_state(
        self, state_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_record(
            self.worker_states_path,
            state_id,
            tenant_id=tenant_id,
        )

    def put_worker_state(self, state: Dict[str, Any]) -> Dict[str, Any]:
        state_id = str(state.get("state_id") or state.get("id") or "").strip()
        state["state_id"] = state_id
        state["id"] = state_id
        return self._put_record(self.worker_states_path, state_id, state)

    @staticmethod
    def _work_claim_id(*, tenant_id: str, work_type: str, window_id: str) -> str:
        identity = f"{tenant_id}\0{work_type}\0{window_id}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        safe_type = "".join(
            character if character.isalnum() or character in "._-" else "-"
            for character in work_type
        ).strip("-._") or "work"
        return f"work-{safe_type[:32]}-{digest}"

    @staticmethod
    def _as_utc(value: datetime | str | None) -> datetime:
        if value is None:
            return datetime.now(timezone.utc)
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError as exc:
                raise ReconciliationStoreError(
                    f"invalid UTC timestamp in work claim: {value!r}"
                ) from exc
        else:
            raise ReconciliationStoreError(
                f"invalid UTC timestamp type in work claim: {type(value).__name__}"
            )
        if parsed.tzinfo is None:
            raise ReconciliationStoreError("work claim timestamp must include a timezone")
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _utc_iso(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _validate_work_identity(
        *, tenant_id: str, work_type: str, window_id: str, owner_id: str
    ) -> None:
        missing = [
            name
            for name, value in (
                ("tenant_id", tenant_id),
                ("work_type", work_type),
                ("window_id", window_id),
                ("owner_id", owner_id),
            )
            if not str(value).strip()
        ]
        if missing:
            raise ValueError(f"work claim missing required identity: {', '.join(missing)}")

    def _compare_and_set_work_claim(
        self,
        claim_id: str,
        expected: Optional[Dict[str, Any]],
        payload: Dict[str, Any],
    ) -> tuple[bool, Optional[Dict[str, Any]]]:
        serializable = json.loads(json.dumps(payload, allow_nan=False))
        with self._locked(self.work_claims_path):
            records = self._read_map_locked(self.work_claims_path)
            current = records.get(claim_id)
            if current != expected:
                return False, current
            records[claim_id] = serializable
            self._write_map_locked(self.work_claims_path, records)
            return True, serializable

    def _get_work_claim(self, claim_id: str) -> Optional[Dict[str, Any]]:
        return self._get_record(self.work_claims_path, claim_id)

    def list_work_claims(self) -> List[Dict[str, Any]]:
        return self._list_records(self.work_claims_path)

    def count_work_claims(self) -> int:
        return self._count_records(self.work_claims_path)

    def _delete_claim_batch(self, snapshots: dict[str, dict]) -> set[str]:
        with self._locked(self.work_claims_path):
            records = self._read_map_locked(self.work_claims_path)
            matched = {key for key, snapshot in snapshots.items() if records.get(key) == snapshot}
            if matched:
                for key in matched:
                    del records[key]
                self._write_map_locked(self.work_claims_path, records)
            return matched

    def _reclaim_claim_space(self, limit: int) -> dict:
        path = self.work_claims_path
        with self._locked(path):
            size = path.stat().st_size if path.exists() else 0
            compacted = 0
            if size >= WORK_CLAIM_HIGH_WATER:
                records = self._read_map_locked(path)
                for key, claim in records.items():
                    receipt = _compact_receipt(claim)
                    if receipt != claim:
                        records[key] = receipt
                        compacted += 1
                        if compacted >= limit:
                            break
                if compacted:
                    self._write_map_locked(path, records)
                    size = path.stat().st_size
            return {"storage_bytes": size, "compacted_count": compacted}

    def _list_candidate_work_claims(
        self,
        *,
        scheduled_cutoff_iso: Optional[str],
        consume_cutoff_iso: Optional[str],
        protected_window_ids: set[str],
        limit: Optional[int],
    ) -> List[Dict[str, Any]]:
        return self.list_work_claims()

    @staticmethod
    def _parse_positive_retention_seconds(
        value: Any,
        *,
        name: str,
        scale: float = 1.0,
    ) -> float:
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a finite number > 0")
        try:
            parsed = float(value) * scale
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a finite number > 0") from exc
        if not math.isfinite(parsed) or parsed <= 0.0:
            raise ValueError(f"{name} must be a finite number > 0")
        return parsed

    @classmethod
    def _resolve_scheduled_claim_retention_seconds(
        cls,
        *,
        seconds: Optional[float] = None,
        hours: Optional[float] = None,
    ) -> float:
        if seconds is not None:
            return cls._parse_positive_retention_seconds(
                seconds,
                name="scheduled_reconcile_max_age_seconds",
            )
        if hours is not None:
            return cls._parse_positive_retention_seconds(
                hours,
                name="scheduled_retention_hours",
                scale=3600.0,
            )
        env_seconds = os.getenv(SCHEDULED_CLAIM_RETENTION_SECONDS_ENV, "").strip()
        if env_seconds:
            return cls._parse_positive_retention_seconds(
                env_seconds,
                name=SCHEDULED_CLAIM_RETENTION_SECONDS_ENV,
            )
        env_hours = os.getenv(SCHEDULED_CLAIM_RETENTION_HOURS_ENV, "").strip()
        if env_hours:
            return cls._parse_positive_retention_seconds(
                env_hours,
                name=SCHEDULED_CLAIM_RETENTION_HOURS_ENV,
                scale=3600.0,
            )
        return DEFAULT_SCHEDULED_RECONCILE_CLAIM_RETENTION_SECONDS

    @classmethod
    def _resolve_consume_claim_retention_seconds(
        cls,
        *,
        seconds: Optional[float] = None,
        days: Optional[float] = None,
    ) -> float:
        if seconds is not None:
            return cls._parse_positive_retention_seconds(
                seconds,
                name="telemetry_consume_max_age_seconds",
            )
        if days is not None:
            return cls._parse_positive_retention_seconds(
                days,
                name="telemetry_consume_retention_days",
                scale=86400.0,
            )
        for env_name in (
            TELEMETRY_CONSUME_CLAIM_RETENTION_SECONDS_ENV,
            "RECONCILIATION_DRIFT_CONSUME_CLAIM_RETENTION_SECONDS",
        ):
            raw = os.getenv(env_name, "").strip()
            if raw:
                return cls._parse_positive_retention_seconds(raw, name=env_name)
        for env_name in (
            TELEMETRY_CONSUME_CLAIM_RETENTION_DAYS_ENV,
            "RECONCILIATION_DRIFT_CONSUME_CLAIM_RETENTION_DAYS",
        ):
            raw = os.getenv(env_name, "").strip()
            if raw:
                return cls._parse_positive_retention_seconds(
                    raw,
                    name=env_name,
                    scale=86400.0,
                )
        return DEFAULT_TELEMETRY_CONSUME_CLAIM_RETENTION_SECONDS

    @staticmethod
    def _resolve_positive_int(
        value: Any,
        *,
        env_name: str,
        default: Optional[int],
    ) -> Optional[int]:
        raw = value
        if raw is None:
            env_val = os.getenv(env_name, "").strip()
            if not env_val:
                return default
            raw = env_val
        if isinstance(raw, bool):
            raise ValueError(f"{env_name} must be an integer >= 1")
        try:
            parsed = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{env_name} must be an integer >= 1") from exc
        if parsed < 1:
            raise ValueError(f"{env_name} must be >= 1")
        return parsed

    @staticmethod
    def _extract_bucket_window_ids(bucket: Any, out: set[str]) -> None:
        if isinstance(bucket, Mapping):
            for key, record in bucket.items():
                clean_key = str(key or "").strip()
                if clean_key:
                    out.add(clean_key)
                if isinstance(record, str) and record.strip():
                    out.add(record.strip())
                elif isinstance(record, Mapping):
                    for field in ("event_id", "id", "window_id"):
                        val = str(record.get(field) or "").strip()
                        if val:
                            out.add(val)
                    event = record.get("event")
                    if isinstance(event, Mapping):
                        has_direct_id = False
                        for field in ("event_id", "id", "window_id"):
                            val = str(event.get(field) or "").strip()
                            if val:
                                out.add(val)
                                has_direct_id = True
                        if not has_direct_id and event:
                            canonical = json.dumps(
                                dict(event),
                                sort_keys=True,
                                separators=(",", ":"),
                                default=str,
                            )
                            out.add(
                                f"payload-{uuid.uuid5(uuid.NAMESPACE_URL, canonical).hex}"
                            )
                        raw_ids = event.get("telemetry_event_ids")
                        if isinstance(raw_ids, list):
                            for item in raw_ids:
                                clean_item = str(item or "").strip()
                                if clean_item:
                                    out.add(clean_item)
        elif isinstance(bucket, Iterable) and not isinstance(bucket, (str, bytes)):
            for item in bucket:
                if isinstance(item, str) and item.strip():
                    out.add(item.strip())
                elif isinstance(item, Mapping):
                    ReconciliationDriftStore._extract_bucket_window_ids(
                        {"": item},
                        out,
                    )

    def _extract_protected_window_ids(
        self,
        *,
        runtime_summaries: Optional[Iterable[Mapping[str, Any]]] = None,
        consumer_state: Any = None,
        protected_window_ids: Optional[Iterable[str]] = None,
    ) -> set[str]:
        protected: set[str] = set()
        if protected_window_ids is not None:
            for item in protected_window_ids:
                clean = str(item or "").strip()
                if clean:
                    protected.add(clean)

        if runtime_summaries is not None:
            for summary in runtime_summaries:
                if not isinstance(summary, Mapping):
                    continue
                for field in ("last_event_id", "last_heartbeat_event_id"):
                    val = str(summary.get(field) or "").strip()
                    if val:
                        protected.add(val)

        target_state = consumer_state
        if target_state is None:
            env_state_path = os.getenv(
                "RECONCILIATION_DRIFT_CONSUMER_WORKER_STATE_PATH", ""
            ).strip()
            default_state_path = self.data_dir / "consumer-worker-state.json"
            if env_state_path and Path(env_state_path).exists():
                target_state = Path(env_state_path)
            elif default_state_path.exists():
                target_state = default_state_path

        if target_state is None:
            return protected

        if isinstance(target_state, (str, Path)):
            state_path = Path(target_state)
            if not state_path.exists():
                return protected
            try:
                raw_text = state_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise ReconciliationStoreError(
                    f"{state_path}: failed to read consumer state: {exc}"
                ) from exc
            if not raw_text.strip(_JSON_WHITESPACE):
                raise ReconciliationStoreError(
                    f"{state_path}: consumer state file is empty"
                )
            decoder = self._json_decoder(state_path)
            try:
                parsed_state = decoder.decode(raw_text)
            except json.JSONDecodeError as exc:
                raise ReconciliationStoreError(
                    f"{state_path}: malformed consumer state JSON: {exc}"
                ) from exc
            if not isinstance(parsed_state, Mapping):
                raise ReconciliationStoreError(
                    f"{state_path}: consumer state must be a JSON object"
                )
            target_state = parsed_state

        load_error = getattr(target_state, "load_error", None)
        if load_error:
            raise ReconciliationStoreError(
                f"consumer state has load_error: {load_error}"
            )

        if isinstance(target_state, Mapping):
            for bucket_name in ("pending", "dead_letters", "dead_letter"):
                if bucket_name in target_state:
                    bucket = target_state.get(bucket_name)
                    if bucket is not None and not isinstance(
                        bucket, (Mapping, list, tuple, set, frozenset)
                    ):
                        raise ReconciliationStoreError(
                            f"consumer state {bucket_name} must be a mapping or collection"
                        )
                    self._extract_bucket_window_ids(bucket, protected)
        else:
            for attr in ("pending", "dead_letters"):
                if hasattr(target_state, attr):
                    self._extract_bucket_window_ids(
                        getattr(target_state, attr),
                        protected,
                    )

        return protected

    def _work_claim_prune_sort_key(
        self,
        claim: Dict[str, Any],
        *,
        observed_at: datetime,
        scheduled_cutoff: Optional[datetime],
        consume_cutoff: Optional[datetime],
        protected_window_ids: set[str],
    ) -> Optional[tuple[datetime, str]]:
        if not isinstance(claim, dict):
            return None
        claim_id = str(claim.get("claim_id") or claim.get("id") or "").strip()
        if not claim_id:
            return None
        status = str(claim.get("status") or "").strip()
        if status not in {"completed", "failed", "in_progress"}:
            return None
        raw_lease_expires_at = claim.get("lease_expires_at")
        if status == "in_progress":
            if not claim.get("lease_token") or not raw_lease_expires_at:
                return None
        elif claim.get("lease_token"):
            return None
        if raw_lease_expires_at:
            try:
                lease_expires_at = self._as_utc(raw_lease_expires_at)
            except ReconciliationStoreError:
                return None
            if lease_expires_at > observed_at:
                return None

        work_type = str(claim.get("work_type") or "").strip()
        if work_type == "scheduled_reconcile":
            cutoff = scheduled_cutoff
        elif work_type == "telemetry_consume":
            cutoff = consume_cutoff
        else:
            return None
        if cutoff is None:
            return None

        window_id = str(claim.get("window_id") or "").strip()
        if window_id and window_id in protected_window_ids:
            return None
        result = claim.get("result")
        if isinstance(result, Mapping):
            result_event_id = str(result.get("event_id") or "").strip()
            if result_event_id and result_event_id in protected_window_ids:
                return None

        if status == "in_progress":
            # Leave the entire recovery horizon after expiry, not acquisition.
            raw_finished = raw_lease_expires_at
        elif status == "completed":
            raw_finished = (
                claim.get("completed_at")
                or claim.get("updated_at")
                or claim.get("created_at")
            )
        else:
            raw_finished = (
                claim.get("failed_at")
                or claim.get("updated_at")
                or claim.get("created_at")
            )
        if not raw_finished:
            return None
        try:
            finished_at = self._as_utc(raw_finished)
        except ReconciliationStoreError:
            return None
        if finished_at >= cutoff:
            return None
        return finished_at, claim_id

    def prune_work_claims(
        self,
        *,
        now: datetime | str | None = None,
        scheduled_reconcile_max_age_seconds: Optional[float] = None,
        telemetry_consume_max_age_seconds: Optional[float] = None,
        scheduled_retention_seconds: Optional[float] = None,
        telemetry_consume_retention_seconds: Optional[float] = None,
        scheduled_retention_hours: Optional[float] = None,
        telemetry_consume_retention_days: Optional[float] = None,
        runtime_summaries: Optional[Iterable[Mapping[str, Any]]] = None,
        consumer_state: Any = None,
        protected_window_ids: Optional[Iterable[str]] = None,
        batch_size: Optional[int] = None,
        max_batches: Optional[int] = None,
        include_scheduled_reconcile: bool = True,
        include_telemetry_consume: bool = True,
    ) -> Dict[str, Any]:
        """Reclaim terminal receipts and abandoned leases in bounded CAS batches."""
        observed_at = self._as_utc(now)
        scheduled_retention_s = self._resolve_scheduled_claim_retention_seconds(
            seconds=(
                scheduled_reconcile_max_age_seconds
                if scheduled_reconcile_max_age_seconds is not None
                else scheduled_retention_seconds
            ),
            hours=scheduled_retention_hours,
        )
        consume_retention_s = self._resolve_consume_claim_retention_seconds(
            seconds=(
                telemetry_consume_max_age_seconds
                if telemetry_consume_max_age_seconds is not None
                else telemetry_consume_retention_seconds
            ),
            days=telemetry_consume_retention_days,
        )
        effective_batch_size = self._resolve_positive_int(
            batch_size,
            env_name=WORK_CLAIM_PRUNE_BATCH_SIZE_ENV,
            default=DEFAULT_WORK_CLAIM_PRUNE_BATCH_SIZE,
        )
        assert effective_batch_size is not None
        effective_max_batches = self._resolve_positive_int(
            max_batches,
            env_name=WORK_CLAIM_PRUNE_MAX_BATCHES_ENV,
            default=DEFAULT_WORK_CLAIM_PRUNE_MAX_BATCHES,
        )

        protected_ids = self._extract_protected_window_ids(
            runtime_summaries=runtime_summaries,
            consumer_state=consumer_state,
            protected_window_ids=protected_window_ids,
        )
        scheduled_cutoff = (
            observed_at - timedelta(seconds=scheduled_retention_s)
            if include_scheduled_reconcile
            else None
        )
        consume_cutoff = (
            observed_at - timedelta(seconds=consume_retention_s)
            if include_telemetry_consume
            else None
        )
        assert effective_max_batches is not None
        candidate_limit = effective_batch_size * effective_max_batches
        raw_candidates = self._list_candidate_work_claims(
            scheduled_cutoff_iso=(
                self._utc_iso(scheduled_cutoff)
                if scheduled_cutoff is not None
                else None
            ),
            consume_cutoff_iso=(
                self._utc_iso(consume_cutoff)
                if consume_cutoff is not None
                else None
            ),
            protected_window_ids=protected_ids,
            limit=candidate_limit,
        )

        eligible: List[tuple[datetime, str, Dict[str, Any]]] = []
        for claim in raw_candidates:
            sort_key = self._work_claim_prune_sort_key(
                claim,
                observed_at=observed_at,
                scheduled_cutoff=scheduled_cutoff,
                consume_cutoff=consume_cutoff,
                protected_window_ids=protected_ids,
            )
            if sort_key is not None:
                eligible.append((sort_key[0], sort_key[1], claim))

        eligible.sort(key=lambda item: (item[0], item[1]))

        batches_executed = 0
        deleted_count = 0
        cas_conflict_count = 0
        deleted_claim_ids: List[str] = []
        deleted_by_type: Dict[str, int] = {
            "scheduled_reconcile": 0,
            "telemetry_consume": 0,
        }

        for offset in range(0, len(eligible), effective_batch_size):
            if (
                effective_max_batches is not None
                and batches_executed >= effective_max_batches
            ):
                break
            batch = eligible[offset : offset + effective_batch_size]
            if not batch:
                break
            batches_executed += 1
            deleted = self._delete_claim_batch({key: row for _, key, row in batch})
            for _finished_at, claim_id, snapshot in batch:
                if claim_id in deleted:
                    deleted_count += 1
                    deleted_claim_ids.append(claim_id)
                    wtype = str(snapshot.get("work_type") or "")
                    if wtype in deleted_by_type:
                        deleted_by_type[wtype] += 1
                else:
                    cas_conflict_count += 1

        storage = self._reclaim_claim_space(candidate_limit)
        over_budget = (storage.get("storage_bytes") or 0) > WORK_CLAIM_MAX_BYTES
        return {
            **storage,
            "max_bytes": WORK_CLAIM_MAX_BYTES,
            "status": "over_budget" if over_budget else "ok",
            "observed_at": self._utc_iso(observed_at),
            "scheduled_reconcile_cutoff_at": (
                self._utc_iso(scheduled_cutoff)
                if scheduled_cutoff is not None
                else None
            ),
            "telemetry_consume_cutoff_at": (
                self._utc_iso(consume_cutoff)
                if consume_cutoff is not None
                else None
            ),
            "scheduled_reconcile_retention_seconds": scheduled_retention_s,
            "telemetry_consume_retention_seconds": consume_retention_s,
            "batch_size": effective_batch_size,
            "max_batches": effective_max_batches,
            "batches_executed": batches_executed,
            "deleted_count": deleted_count,
            "rows_deleted": deleted_count,
            "deleted_claim_ids": deleted_claim_ids,
            "deleted_by_work_type": deleted_by_type,
            "cas_conflict_count": cas_conflict_count,
            "protected_window_id_count": len(protected_ids),
        }

    @staticmethod
    def _assert_claim_identity(
        claim: Dict[str, Any],
        *,
        claim_id: str,
        tenant_id: str,
        work_type: str,
        window_id: str,
    ) -> None:
        expected = {
            "claim_id": claim_id,
            "tenant_id": tenant_id,
            "work_type": work_type,
            "window_id": window_id,
        }
        mismatched = {
            field: {"expected": value, "actual": claim.get(field)}
            for field, value in expected.items()
            if claim.get(field) != value
        }
        if mismatched:
            raise ReconciliationStoreError(
                f"durable work claim identity mismatch for {claim_id}: {mismatched}"
            )

    def claim_work(
        self,
        *,
        tenant_id: str,
        work_type: str,
        window_id: str,
        owner_id: str,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        """Atomically claim one tenant-scoped logical window.

        Completed windows are immutable idempotency receipts. Active leases
        defer competing workers, while failed or expired work may be recovered
        by a new owner. JSON uses the same transaction lock as record writes;
        Postgres overrides the CAS primitive below.
        """

        self._validate_work_identity(
            tenant_id=tenant_id,
            work_type=work_type,
            window_id=window_id,
            owner_id=owner_id,
        )
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be a finite number > 0")
        observed_at = self._as_utc(now)
        claim_id = self._work_claim_id(
            tenant_id=tenant_id,
            work_type=work_type,
            window_id=window_id,
        )
        for _attempt in range(8):
            current = self._get_work_claim(claim_id)
            if current is not None:
                self._assert_claim_identity(
                    current,
                    claim_id=claim_id,
                    tenant_id=tenant_id,
                    work_type=work_type,
                    window_id=window_id,
                )
                current_status = current.get("status")
                if current_status not in {"in_progress", "completed", "failed"}:
                    raise ReconciliationStoreError(
                        f"work claim has invalid status for {claim_id}: {current_status!r}"
                    )
                if current_status == "completed":
                    if not isinstance(current.get("result"), dict):
                        raise ReconciliationStoreError(
                            f"completed work claim has no result receipt: {claim_id}"
                        )
                    return {
                        "acquired": False,
                        "reason": "completed",
                        "claim": current,
                    }
                raw_lease_expires_at = current.get("lease_expires_at")
                if (
                    current_status == "in_progress"
                    and not raw_lease_expires_at
                ):
                    raise ReconciliationStoreError(
                        f"active work claim has no lease expiry: {claim_id}"
                    )
                lease_expires_at = self._as_utc(raw_lease_expires_at)
                if (
                    current_status == "in_progress"
                    and lease_expires_at > observed_at
                ):
                    return {
                        "acquired": False,
                        "reason": "lease_active",
                        "claim": current,
                    }

            lease_token = uuid.uuid4().hex
            attempt_count = int((current or {}).get("attempt_count") or 0) + 1
            replacement = {
                "id": claim_id,
                "claim_id": claim_id,
                "tenant_id": tenant_id,
                "work_type": work_type,
                "window_id": window_id,
                "status": "in_progress",
                "owner_id": owner_id,
                "lease_token": lease_token,
                "lease_acquired_at": self._utc_iso(observed_at),
                "lease_expires_at": self._utc_iso(
                    observed_at + timedelta(seconds=lease_seconds)
                ),
                "attempt_count": attempt_count,
                "created_at": (current or {}).get("created_at")
                or self._utc_iso(observed_at),
                "updated_at": self._utc_iso(observed_at),
                "completed_at": None,
                "failed_at": None,
                "last_error": None,
                "result": None,
            }
            changed, canonical = self._compare_and_set_work_claim(
                claim_id,
                current,
                replacement,
            )
            if changed:
                return {
                    "acquired": True,
                    "reason": "acquired" if current is None else "recovered",
                    "claim": canonical,
                }
        return {
            "acquired": False,
            "reason": "contention",
            "claim": self._get_work_claim(claim_id),
        }

    def _finish_work(
        self,
        *,
        claim_id: str,
        lease_token: str,
        status: str,
        now: datetime | str | None,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        if status not in {"completed", "failed"}:
            raise ValueError("work completion status must be completed or failed")
        if not claim_id or not lease_token:
            raise ValueError("claim_id and lease_token are required")
        observed_at = self._as_utc(now)
        current = self._get_work_claim(claim_id)
        if current is None:
            raise ReconciliationStoreError(f"work claim not found: {claim_id}")
        if (
            current.get("status") != "in_progress"
            or current.get("lease_token") != lease_token
        ):
            raise ReconciliationStoreError(
                f"work claim lease lost before {status}: {claim_id}"
            )
        replacement = dict(current)
        replacement.update(
            {
                "status": status,
                "lease_token": None,
                "lease_expires_at": None,
                "updated_at": self._utc_iso(observed_at),
                "completed_at": self._utc_iso(observed_at)
                if status == "completed"
                else None,
                "failed_at": self._utc_iso(observed_at)
                if status == "failed"
                else None,
                "last_error": error if status == "failed" else None,
                "result": json.loads(json.dumps(result, allow_nan=False))
                if result is not None
                else None,
            }
        )
        changed, canonical = self._compare_and_set_work_claim(
            claim_id,
            current,
            _compact_receipt(replacement),
        )
        if not changed or canonical is None:
            raise ReconciliationStoreError(
                f"work claim changed before {status}: {claim_id}"
            )
        return canonical

    def complete_work(
        self,
        *,
        claim_id: str,
        lease_token: str,
        result: Dict[str, Any],
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        return self._finish_work(
            claim_id=claim_id,
            lease_token=lease_token,
            status="completed",
            now=now,
            result=result,
        )

    def fail_work(
        self,
        *,
        claim_id: str,
        lease_token: str,
        error: str,
        result: Optional[Dict[str, Any]] = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        return self._finish_work(
            claim_id=claim_id,
            lease_token=lease_token,
            status="failed",
            now=now,
            result=result,
            error=error,
        )


class PostgresReconciliationDriftStore(ReconciliationDriftStore):
    """Postgres owner store for every reconciliation authority record."""

    backend: str = "postgres"

    def __init__(
        self,
        data_dir: str | Path,
        *,
        dsn: str,
        evaluations_table: str = "reconciliation_drift.drift_evaluations",
        alerts_table: str = "reconciliation_drift.alert_handoffs",
        reconciliation_records_table: str = "reconciliation_drift.reconciliation_records",
        drift_reports_table: str = "reconciliation_drift.drift_reports",
        work_claims_table: str = "reconciliation_drift.work_claims",
        worker_states_table: str = "reconciliation_drift.worker_states",
        bootstrap: bool = True,
    ) -> None:
        super().__init__(data_dir, _sweep_on_init=False)
        self._evaluation_records = PostgresJsonOwnerStore(
            dsn=dsn,
            table=evaluations_table,
            owner_service="reconciliation-drift-svc",
            bootstrap=bootstrap,
            count_index=True,
        )
        self._alert_records = PostgresJsonOwnerStore(
            dsn=dsn,
            table=alerts_table,
            owner_service="reconciliation-drift-svc",
            bootstrap=bootstrap,
        )
        self._reconciliation_records = PostgresJsonOwnerStore(
            dsn=dsn,
            table=reconciliation_records_table,
            owner_service="reconciliation-drift-svc",
            bootstrap=bootstrap,
        )
        self._drift_reports = PostgresJsonOwnerStore(
            dsn=dsn,
            table=drift_reports_table,
            owner_service="reconciliation-drift-svc",
            bootstrap=bootstrap,
        )
        self._work_claim_records = PostgresJsonOwnerStore(
            dsn=dsn,
            table=work_claims_table,
            owner_service="reconciliation-drift-svc",
            bootstrap=bootstrap,
        )
        self._worker_state_records = PostgresJsonOwnerStore(
            dsn=dsn,
            table=worker_states_table,
            owner_service="reconciliation-drift-svc",
            bootstrap=bootstrap,
        )
        try:
            self.sweep_stale_temps()
        except OSError:
            pass

    def sweep_stale_temps(
        self,
        *,
        min_age_seconds: float = ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
        now_ns: Optional[int] = None,
    ) -> List[Path]:
        """Reclaim >min_age legacy JSON temp files only when corrupt or content-verified in Postgres."""
        if not hasattr(self, "_worker_state_records"):
            return []
        return self._sweep_legacy_temps_verified_in_postgres(
            min_age_seconds=min_age_seconds,
            now_ns=now_ns,
        )

    def _sweep_legacy_temps_verified_in_postgres(
        self,
        *,
        min_age_seconds: float = ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
        now_ns: Optional[int] = None,
    ) -> List[Path]:
        """Reclaim >min_age legacy JSON temp files proven corrupt or 100% present in Postgres."""
        pairs = (
            (self.evaluations_path, self._evaluation_records),
            (self.alerts_path, self._alert_records),
            (self.reconciliation_records_path, self._reconciliation_records),
            (self.drift_reports_path, self._drift_reports),
            (self.work_claims_path, self._work_claim_records),
            (self.worker_states_path, self._worker_state_records),
        )
        try:
            entries = list(os.scandir(self.data_dir))
        except OSError:
            return []
        effective_now_ns = time.time_ns() if now_ns is None else int(now_ns)
        min_age_ns = int(float(min_age_seconds) * 1_000_000_000)
        removed: List[Path] = []
        open_flags = (
            os.O_CREAT
            | os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )

        for path, owner_store in pairs:
            candidates = []
            for entry in entries:
                if not _is_stale_temp_candidate(path.name, entry.name):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if (effective_now_ns - info.st_mtime_ns) <= min_age_ns:
                    continue
                candidates.append(Path(entry.path))
            if not candidates:
                continue

            lock_path = path.parent / f".{path.name}.lock"
            try:
                lock_fd = os.open(lock_path, open_flags, 0o600)
            except OSError:
                continue
            try:
                try:
                    if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                        continue
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue
                try:
                    for candidate in candidates:
                        try:
                            info = os.lstat(candidate)
                        except OSError:
                            continue
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        if (effective_now_ns - info.st_mtime_ns) <= min_age_ns:
                            continue
                        inspection = inspect_json_object_file(
                            candidate,
                            collect_top_level_keys=False,
                            require_object_values=True,
                            allow_concatenated_objects=True,
                        )
                        status = inspection["status"]
                        if status == "invalid":
                            reason = "corrupt"
                            verified_count = 0
                        elif status == "valid" and inspection["all_values_objects"]:
                            verify_status, verified_count = (
                                self._verify_legacy_temp_in_owner_store(
                                    candidate,
                                    info,
                                    owner_store,
                                    allow_concatenated_objects=(
                                        inspection["document_count"] > 1
                                    ),
                                )
                            )
                            if verify_status != "verified":
                                _LOG.warning(
                                    "kept legacy temp file %s (%d bytes): Postgres content verification %s (%d verified before stop)",
                                    candidate,
                                    info.st_size,
                                    verify_status,
                                    verified_count,
                                )
                                continue
                            reason = "verified_in_postgres"
                        else:
                            continue
                        try:
                            current = os.lstat(candidate)
                            if (
                                stat.S_ISREG(current.st_mode)
                                and current.st_dev == info.st_dev
                                and current.st_ino == info.st_ino
                                and current.st_mtime_ns == info.st_mtime_ns
                                and current.st_size == info.st_size
                            ):
                                os.unlink(candidate)
                                removed.append(candidate)
                                _LOG.warning(
                                    "removed legacy temp file (%s, %d verified keys) for %s: %s (%d bytes)",
                                    reason,
                                    verified_count,
                                    path,
                                    candidate,
                                    info.st_size,
                                )
                        except OSError:
                            continue
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        return removed

    @staticmethod
    def _verify_legacy_temp_in_owner_store(
        candidate: Path,
        info: os.stat_result,
        owner_store: Any,
        *,
        allow_concatenated_objects: bool = False,
    ) -> tuple[str, int]:
        """Verify every record in ``candidate`` is content-equal in ``owner_store``."""

        def _decode_row_payload(raw_payload: Any) -> Optional[Dict[str, Any]]:
            decoder = getattr(owner_store, "_decode_payload", None)
            if callable(decoder):
                decoded = decoder(raw_payload)
                return decoded if isinstance(decoded, dict) else None
            if isinstance(raw_payload, str):
                parsed = json.loads(raw_payload)
                return parsed if isinstance(parsed, dict) else None
            return raw_payload if isinstance(raw_payload, dict) else None

        def _verify_batch(batch: list[tuple[str, dict[str, Any]]]) -> bool:
            if not batch:
                return True
            if hasattr(owner_store, "_use_conn"):
                batch_keys = [key for key, _ in batch]
                found: Dict[str, Dict[str, Any]] = {}
                with owner_store._use_conn(None) as conn:
                    rows = conn.execute(
                        f"SELECT record_id, payload FROM {owner_store.table} WHERE record_id = ANY(%s)",
                        (batch_keys,),
                    ).fetchall()
                for row in rows:
                    if isinstance(row, tuple):
                        if len(row) < 2:
                            return False
                        record_id, raw_payload = row[0], row[1]
                    elif isinstance(row, dict):
                        record_id, raw_payload = row.get("record_id"), row.get("payload")
                    else:
                        return False
                    if record_id is None:
                        return False
                    decoded = _decode_row_payload(raw_payload)
                    if not isinstance(decoded, dict):
                        return False
                    found[str(record_id)] = decoded
                for key, expected_payload in batch:
                    actual_payload = found.get(key)
                    if actual_payload is None or not json_values_equal(
                        expected_payload, actual_payload
                    ):
                        return False
                return True
            if hasattr(owner_store, "get"):
                for key, expected_payload in batch:
                    actual_payload = owner_store.get(key)
                    if not isinstance(actual_payload, dict) or not json_values_equal(
                        expected_payload, actual_payload
                    ):
                        return False
                return True
            return False

        try:
            return verify_json_object_entries(
                candidate,
                _verify_batch,
                expected_stat=info,
                allow_concatenated_objects=allow_concatenated_objects,
            )
        except Exception as exc:
            _LOG.warning(
                "Postgres legacy temp content verification error for %s: %s: %s",
                candidate,
                type(exc).__name__,
                exc,
            )
            return ("error", 0)


    def _get_owner_record(
        self,
        owner_store: Any,
        record_id: str,
        tenant_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        storage_id = self._storage_record_id(
            record_id,
            {"tenant_id": tenant_id} if tenant_id else {},
        )
        record = self._record_matches_tenant(
            owner_store.get(storage_id),
            tenant_id,
        )
        if record is not None:
            return record
        if storage_id != record_id:
            return self._record_matches_tenant(
                owner_store.get(record_id),
                tenant_id,
            )
        return None

    def evaluation_exists(
        self, evaluation_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        return self.get_evaluation(evaluation_id, tenant_id) is not None

    def _query_evaluations(
        self,
        *,
        binding_id: Optional[str],
        since: Optional[str],
        until: Optional[str],
        governed_breached_only: bool,
    ) -> List[Dict[str, Any]]:
        owner = self._evaluation_records
        doc = (
            "(CASE WHEN jsonb_typeof(payload) = 'string' "
            "THEN (payload #>> '{}')::jsonb ELSE payload END)"
        )
        clauses: List[str] = []
        params: List[Any] = []
        if binding_id is not None:
            clauses.append(f"{doc} ->> 'binding_id' = %s")
            params.append(binding_id)
        if since:
            clauses.append(f"{doc} ->> 'evaluated_at' >= %s")
            params.append(since)
        if until:
            clauses.append(f"{doc} ->> 'evaluated_at' <= %s")
            params.append(until)
        if governed_breached_only:
            clauses.append(
                f"jsonb_path_exists({doc}, "
                "'$.drift_checks[*] ? (@.governed_threshold_breached == true)')"
            )
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT payload FROM {owner.table}{where} ORDER BY updated_at ASC"
        with owner._use_conn(None) as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        records: List[Dict[str, Any]] = []
        for row in rows:
            payload = row[0] if isinstance(row, tuple) else row.get("payload")
            decoded = owner._decode_payload(payload)
            if decoded is not None:
                records.append(decoded)
        return records

    def list_evaluations_for_binding(
        self,
        binding_id: str,
        *,
        since: Optional[str] = None,
        until: Optional[str] = None,
        governed_breached_only: bool = False,
    ) -> List[Dict[str, Any]]:
        return self._query_evaluations(
            binding_id=binding_id,
            since=since,
            until=until,
            governed_breached_only=governed_breached_only,
        )

    def drift_report_exists(
        self, report_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        return self.get_drift_report(report_id, tenant_id) is not None

    def reconciliation_record_exists(
        self, record_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        return self.get_reconciliation_record(record_id, tenant_id) is not None

    def list_evaluations(
        self,
        *,
        since: Optional[str] = None,
        until: Optional[str] = None,
        governed_breached_only: bool = False,
    ) -> List[Dict[str, Any]]:
        if since is None and until is None and not governed_breached_only:
            return self._evaluation_records.list_all()
        return self._query_evaluations(
            binding_id=None,
            since=since,
            until=until,
            governed_breached_only=governed_breached_only,
        )

    def count_evaluations(self) -> int:
        return self._evaluation_records.count()

    def get_evaluation(
        self, evaluation_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_owner_record(
            self._evaluation_records,
            evaluation_id,
            tenant_id,
        )

    def put_evaluation(self, evaluation: Dict[str, Any]) -> Dict[str, Any]:
        record = json.loads(json.dumps(evaluation))
        evaluation_id = str(record.get("evaluation_id") or record.get("id") or "").strip()
        if not evaluation_id:
            raise ValueError("evaluation_id is required")
        record["evaluation_id"] = evaluation_id
        record["id"] = evaluation_id
        self._evaluation_records.put(
            self._storage_record_id(evaluation_id, record),
            record,
        )
        return record

    def list_alert_handoffs(self) -> List[Dict[str, Any]]:
        return self._alert_records.list_all()

    def count_alert_handoffs(self) -> int:
        return self._alert_records.count()

    def get_alert_handoff(
        self, alert_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_owner_record(
            self._alert_records,
            alert_id,
            tenant_id,
        )

    def put_alert_handoff(self, alert: Dict[str, Any]) -> Dict[str, Any]:
        record = json.loads(json.dumps(alert))
        alert_id = str(record.get("alert_id") or record.get("id") or "").strip()
        if not alert_id:
            raise ValueError("alert_id is required")
        record["alert_id"] = alert_id
        record["id"] = alert_id
        self._alert_records.put(self._storage_record_id(alert_id, record), record)
        return record

    def list_reconciliation_records(self) -> List[Dict[str, Any]]:
        return self._reconciliation_records.list_all()

    def count_reconciliation_records(self) -> int:
        return self._reconciliation_records.count()

    def get_reconciliation_record(
        self, record_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_owner_record(
            self._reconciliation_records,
            record_id,
            tenant_id,
        )

    def put_reconciliation_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        record_id = str(record.get("record_id") or record.get("id") or "").strip()
        if not record_id:
            raise ValueError("record_id is required")
        record["record_id"] = record_id
        record["id"] = record_id
        self._reconciliation_records.put(
            self._storage_record_id(record_id, record),
            record,
        )
        return record

    def list_drift_reports(self) -> List[Dict[str, Any]]:
        return self._drift_reports.list_all()

    def count_drift_reports(self) -> int:
        return self._drift_reports.count()

    def get_drift_report(
        self, report_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_owner_record(
            self._drift_reports,
            report_id,
            tenant_id,
        )

    def put_drift_report(self, report: Dict[str, Any]) -> Dict[str, Any]:
        report_id = str(report.get("drift_report_id") or report.get("id") or "").strip()
        if not report_id:
            raise ValueError("drift_report_id is required")
        report["drift_report_id"] = report_id
        report["id"] = report_id
        self._drift_reports.put(
            self._storage_record_id(report_id, report),
            report,
        )
        return report

    def list_worker_states(self) -> List[Dict[str, Any]]:
        return self._worker_state_records.list_all()

    def count_worker_states(self) -> int:
        return self._worker_state_records.count()

    def get_worker_state(
        self, state_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return self._get_owner_record(
            self._worker_state_records,
            state_id,
            tenant_id,
        )

    def put_worker_state(self, state: Dict[str, Any]) -> Dict[str, Any]:
        state_id = str(state.get("state_id") or state.get("id") or "").strip()
        if not state_id:
            raise ValueError("state_id is required")
        state["state_id"] = state_id
        state["id"] = state_id
        self._worker_state_records.put(
            self._storage_record_id(state_id, state),
            state,
        )
        return state

    def _compare_and_set_work_claim(
        self,
        claim_id: str,
        expected: Optional[Dict[str, Any]],
        payload: Dict[str, Any],
    ) -> tuple[bool, Optional[Dict[str, Any]]]:
        return self._work_claim_records.compare_and_set(claim_id, expected, payload)

    def _get_work_claim(self, claim_id: str) -> Optional[Dict[str, Any]]:
        return self._work_claim_records.get(claim_id)

    def list_work_claims(self) -> List[Dict[str, Any]]:
        return self._work_claim_records.list_all()

    def count_work_claims(self) -> int:
        return self._work_claim_records.count()

    def _delete_claim_batch(self, snapshots: dict[str, dict]) -> set[str]:
        owner = self._work_claim_records
        if not hasattr(owner, "_use_conn"):
            return {k for k, v in snapshots.items() if owner.delete_if_matches(k, v)}
        # One transaction per batch, still fenced by the full payload snapshot.
        with owner._use_conn(None) as conn:
            rows = conn.execute(
                f"DELETE FROM {owner.table} AS t USING jsonb_each(%s::jsonb) AS old "
                "WHERE t.record_id = old.key AND t.payload = old.value RETURNING t.record_id",
                (json.dumps(snapshots),),
            ).fetchall()
        return {row[0] for row in rows}

    def _reclaim_claim_space(self, limit: int) -> dict:
        owner = self._work_claim_records
        if not hasattr(owner, "_connect"):
            return {}
        table = owner.table
        with owner._connect() as conn:
            conn.autocommit = True
            conn.execute("SET lock_timeout = '100ms'")
            conn.execute("SET statement_timeout = '5s'")

            def size() -> int:
                return conn.execute("SELECT pg_total_relation_size(%s::regclass)", (table,)).fetchone()[0]

            info = {"storage_bytes": size(), "compacted_count": 0}
            if info["storage_bytes"] < WORK_CLAIM_HIGH_WATER:
                return info
            # Session lock also covers VACUUM, which cannot run in a transaction.
            if not conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (table,)).fetchone()[0]:
                return info
            compacted = conn.execute(
                f"""WITH candidates AS (
                    SELECT record_id FROM {table}
                    WHERE payload->>'status' = 'completed'
                      AND payload->>'work_type' IN ('scheduled_reconcile','telemetry_consume')
                      AND payload->>'claim_id' = record_id
                      AND payload->>'completed_at' IS NOT NULL
                      AND jsonb_typeof(payload->'result') = 'object'
                      AND payload->>'lease_token' IS NULL AND payload->>'lease_expires_at' IS NULL
                      AND payload ?| %s::text[]
                    ORDER BY record_id LIMIT %s FOR UPDATE SKIP LOCKED
                )
                UPDATE {table} AS t SET payload = t.payload - %s::text[]
                FROM candidates WHERE t.record_id = candidates.record_id""",
                (list(_COMPLETED_OVERHEAD), limit, list(_COMPLETED_OVERHEAD)),
            ).rowcount
            info.update(compacted_count=compacted, storage_bytes=size())
            if compacted == limit or time.monotonic() < getattr(self, "_next_claim_rewrite", 0):
                return info
            # DELETE alone leaves allocated pages and indexes in the daily
            # measurement. Never discard valid receipts to force a green budget.
            live_bytes = conn.execute(
                f"SELECT coalesce(sum(pg_column_size(t)), 0) FROM {table} t"
            ).fetchone()[0]
            info["live_row_bytes"] = live_bytes
            if live_bytes < WORK_CLAIM_HIGH_WATER and info["storage_bytes"] > live_bytes * 1.25:
                self._next_claim_rewrite = time.monotonic() + 3600
                conn.execute(f"VACUUM (FULL, ANALYZE) {table}")
                info["storage_bytes"] = size()
            return info

    def _list_candidate_work_claims(
        self,
        *,
        scheduled_cutoff_iso: Optional[str],
        consume_cutoff_iso: Optional[str],
        protected_window_ids: set[str],
        limit: Optional[int],
    ) -> List[Dict[str, Any]]:
        owner = self._work_claim_records
        if not hasattr(owner, "_use_conn"):
            return owner.list_all()
        doc = (
            "(CASE WHEN jsonb_typeof(payload) = 'string' "
            "THEN (payload #>> '{}')::jsonb ELSE payload END)"
        )
        finished_expr = (
            f"CASE WHEN {doc} ->> 'status' = 'in_progress' THEN {doc} ->> 'lease_expires_at' "
            f"ELSE COALESCE({doc} ->> 'completed_at', {doc} ->> 'failed_at', "
            f"{doc} ->> 'updated_at', {doc} ->> 'created_at') END"
        )
        type_clauses: List[str] = []
        params: List[Any] = []
        if scheduled_cutoff_iso is not None:
            type_clauses.append(
                f"(({doc} ->> 'work_type') = 'scheduled_reconcile' "
                f"AND ({finished_expr})::timestamptz < %s::timestamptz)"
            )
            params.append(scheduled_cutoff_iso)
        if consume_cutoff_iso is not None:
            type_clauses.append(
                f"(({doc} ->> 'work_type') = 'telemetry_consume' "
                f"AND ({finished_expr})::timestamptz < %s::timestamptz)"
            )
            params.append(consume_cutoff_iso)
        if not type_clauses:
            return []
        clauses = [
            f"jsonb_typeof({doc}) = 'object'",
            f"((({doc} ->> 'status') IN ('completed', 'failed') AND COALESCE({doc} ->> 'lease_token', '') = '') "
            f"OR (({doc} ->> 'status') = 'in_progress' AND COALESCE({doc} ->> 'lease_token', '') <> ''))",
            f"({' OR '.join(type_clauses)})",
        ]
        if protected_window_ids:
            clauses.append(
                f"NOT (COALESCE({doc} ->> 'window_id', '') = ANY(%s::text[]))"
            )
            clauses.append(f"NOT (COALESCE({doc} #>> '{{result,event_id}}', '') = ANY(%s::text[]))")
            params.extend([sorted(protected_window_ids)] * 2)
        sql = (
            f"SELECT payload FROM {owner.table} "
            f"WHERE {' AND '.join(clauses)} "
            f"ORDER BY ({finished_expr})::timestamptz ASC NULLS LAST, updated_at ASC, record_id ASC"
        )
        if limit is not None and limit > 0:
            sql += " LIMIT %s"
            params.append(int(limit))
        with owner._use_conn(None) as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        records: List[Dict[str, Any]] = []
        for row in rows:
            payload = row[0] if isinstance(row, tuple) else row.get("payload")
            decoded = owner._decode_payload(payload)
            if decoded is not None:
                records.append(decoded)
        return records


def build_reconciliation_drift_store(data_dir: str | Path) -> ReconciliationDriftStore:
    backend = os.getenv("RECONCILIATION_DRIFT_STORE_BACKEND", "json").strip().lower()
    if backend in ("", "json"):
        return ReconciliationDriftStore(data_dir)
    if backend != "postgres":
        raise ValueError("RECONCILIATION_DRIFT_STORE_BACKEND must be json or postgres")
    dsn = os.getenv("RECONCILIATION_DRIFT_STORE_DSN") or os.getenv("DATABASE_URL")
    if not dsn:
        raise ValueError(
            "RECONCILIATION_DRIFT_STORE_DSN or DATABASE_URL is required for Postgres reconciliation store"
        )
    bootstrap = os.getenv("RECONCILIATION_DRIFT_STORE_BOOTSTRAP", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    return PostgresReconciliationDriftStore(
        data_dir,
        dsn=dsn,
        evaluations_table=os.getenv(
            "RECONCILIATION_DRIFT_EVALUATION_STORE_TABLE",
            "reconciliation_drift.drift_evaluations",
        ),
        alerts_table=os.getenv(
            "RECONCILIATION_DRIFT_ALERT_STORE_TABLE",
            "reconciliation_drift.alert_handoffs",
        ),
        reconciliation_records_table=os.getenv(
            "RECONCILIATION_DRIFT_RECORD_STORE_TABLE",
            "reconciliation_drift.reconciliation_records",
        ),
        drift_reports_table=os.getenv(
            "RECONCILIATION_DRIFT_REPORT_STORE_TABLE",
            "reconciliation_drift.drift_reports",
        ),
        work_claims_table=os.getenv(
            "RECONCILIATION_DRIFT_WORK_CLAIM_STORE_TABLE",
            "reconciliation_drift.work_claims",
        ),
        worker_states_table=os.getenv(
            "RECONCILIATION_DRIFT_WORKER_STATE_STORE_TABLE",
            "reconciliation_drift.worker_states",
        ),
        bootstrap=bootstrap,
    )
