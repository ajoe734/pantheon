"""
Persona memory store for the Pantheon memory plane.

This module mirrors the institutional memory store shape for persona-scoped
entries:
- PersonaMemoryEntry immutable dataclass
- Semantic and JSON-schema validation helpers
- Thread-safe in-memory store with optional JSON persistence
- Retrieval scoped by persona_id with reuse-count writeback
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from services.foundation.postgres_json_store import PostgresJsonOwnerStore
from .usefulness import marked_payload, usefulness_score


def _parse_utc_timestamp(value: str) -> datetime:
    normalized = value.replace("Z", "+00:00") if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone information")
    offset = parsed.utcoffset()
    if offset is None or offset != timezone.utc.utcoffset(parsed):
        raise ValueError("timestamp must be expressed in UTC")
    return parsed.astimezone(timezone.utc)


def _entry_sort_key(entry: "PersonaMemoryEntry") -> tuple[float, datetime]:
    return (usefulness_score(entry), _parse_utc_timestamp(entry.written_at))


class PersonaMemoryError(ValueError):
    """Raised when persona memory validation or store operations fail."""


class PersonaMemoryType(str, Enum):
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PREFERENCE = "preference"
    STRATEGY_LESSON = "strategy_lesson"
    RISK_OBSERVATION = "risk_observation"
    CONSULTATION_OUTCOME = "consultation_outcome"


class PersonaSourceEventType(str, Enum):
    SESSION_END = "session_end"
    RUNTIME_TELEMETRY_OUTCOME = "runtime_telemetry_outcome"
    POSTMORTEM_PUBLISHED = "postmortem_published"
    EVOLUTION_DECISION_APPROVED = "evolution_decision_approved"
    CONSULTATION_CLOSED = "consultation_closed"
    POOL_OUTCOME = "pool_outcome"
    HARNESS_EXPERIENCE = "harness_experience"
    TRAINER_EPOCH_COMPLETE = "trainer_epoch_complete"
    OPERATOR_FEEDBACK = "operator_feedback"
    RESEARCH_TASK_COMPLETED = "research_task_completed"
    RESEARCH_FINDING_PUBLISHED = "research_finding_published"


class PersonaWriteAuthority(str, Enum):
    PERSONA_MEMORY_SVC = "persona-memory-svc"
    TELEMETRY_SVC = "telemetry-svc"
    INCIDENT_SVC = "incident-svc"
    EVOLUTION_SVC = "evolution-svc"
    TRAINER_SVC = "trainer-svc"
    CONSULTATION_SVC = "consultation-svc"
    RESEARCH_SVC = "research-svc"
    PERSONA_SVC = "persona-svc"


class PersonaRelevanceScope(str, Enum):
    PERSONA_PRIVATE = "persona_private"
    PERSONA_AND_COMMITTEE = "persona_and_committee"


_WRITEBACK_RULES: dict[str, set[tuple[str, str]]] = {
    PersonaWriteAuthority.PERSONA_SVC.value: {
        (PersonaSourceEventType.POOL_OUTCOME.value, PersonaMemoryType.STRATEGY_LESSON.value),
        (PersonaSourceEventType.HARNESS_EXPERIENCE.value, PersonaMemoryType.STRATEGY_LESSON.value),
    },
    PersonaWriteAuthority.TELEMETRY_SVC.value: {
        (
            PersonaSourceEventType.RUNTIME_TELEMETRY_OUTCOME.value,
            PersonaMemoryType.RISK_OBSERVATION.value,
        ),
    },
    PersonaWriteAuthority.INCIDENT_SVC.value: {
        (
            PersonaSourceEventType.POSTMORTEM_PUBLISHED.value,
            PersonaMemoryType.STRATEGY_LESSON.value,
        ),
    },
    PersonaWriteAuthority.EVOLUTION_SVC.value: {
        (
            PersonaSourceEventType.EVOLUTION_DECISION_APPROVED.value,
            PersonaMemoryType.STRATEGY_LESSON.value,
        ),
    },
    PersonaWriteAuthority.TRAINER_SVC.value: {
        (PersonaSourceEventType.TRAINER_EPOCH_COMPLETE.value, PersonaMemoryType.EPISODIC.value),
        (PersonaSourceEventType.TRAINER_EPOCH_COMPLETE.value, PersonaMemoryType.SEMANTIC.value),
    },
    PersonaWriteAuthority.CONSULTATION_SVC.value: {
        (
            PersonaSourceEventType.CONSULTATION_CLOSED.value,
            PersonaMemoryType.CONSULTATION_OUTCOME.value,
        ),
    },
    PersonaWriteAuthority.RESEARCH_SVC.value: {
        (
            PersonaSourceEventType.RESEARCH_TASK_COMPLETED.value,
            PersonaMemoryType.STRATEGY_LESSON.value,
        ),
        (
            PersonaSourceEventType.RESEARCH_FINDING_PUBLISHED.value,
            PersonaMemoryType.STRATEGY_LESSON.value,
        ),
    },
}


@dataclass(frozen=True)
class PersonaMemoryEntry:
    """Canonical persona-scoped memory object."""

    memory_id: str
    persona_id: str
    memory_type: str
    content: Dict[str, Any]
    source_event_type: str
    source_event_id: str
    written_at: str
    write_authority: str

    embedding_ref: Optional[str] = None
    superseded_by: Optional[str] = None
    relevance_scope: str = PersonaRelevanceScope.PERSONA_PRIVATE.value
    usefulness_marks: Dict[str, Any] = field(default_factory=dict)
    memory_review: Optional[Dict[str, Any]] = None
    reuse_count: int = 0
    tenant_id: Optional[str] = None
    expires_at: Optional[str] = None
    archived_at: Optional[str] = None
    archived_reason: Optional[str] = None

    def __post_init__(self) -> None:
        for enum_cls, val, label in (
            (PersonaMemoryType, self.memory_type, "memory_type"),
            (PersonaSourceEventType, self.source_event_type, "source_event_type"),
            (PersonaWriteAuthority, self.write_authority, "write_authority"),
            (PersonaRelevanceScope, self.relevance_scope, "relevance_scope"),
        ):
            try:
                enum_cls(val)
            except ValueError as exc:
                raise PersonaMemoryError(f"Invalid {label}: {val!r}. Must be one of {[e.value for e in enum_cls]}.") from exc
        if self.reuse_count < 0:
            raise PersonaMemoryError("reuse_count must be >= 0")
        if not isinstance(self.content, dict):
            raise PersonaMemoryError("content must be an object")
        summary = self.content.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise PersonaMemoryError("content.summary must be a non-empty string")

    @property
    def is_active(self) -> bool:
        return not bool(self.superseded_by or self.archived_at)

    def is_expired(self, *, now: Optional[datetime] = None) -> bool:
        return bool(self.expires_at and _parse_utc_timestamp(self.expires_at) <= (now or datetime.now(timezone.utc)))

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        return {k: v for k, v in payload.items() if v is not None}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PersonaMemoryEntry":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    @classmethod
    def from_json(cls, payload: str) -> "PersonaMemoryEntry":
        return cls.from_dict(json.loads(payload))


def validate_persona_memory(entry: PersonaMemoryEntry) -> List[str]:
    """Return semantic validation errors; empty list means valid."""
    errors: List[str] = []

    if not entry.memory_id:
        errors.append("memory_id must not be empty")
    if not entry.persona_id:
        errors.append("persona_id must not be empty")
    if not entry.source_event_id:
        errors.append("source_event_id must not be empty")
    try:
        _parse_utc_timestamp(entry.written_at)
    except ValueError:
        errors.append("written_at must be an ISO-8601 UTC timestamp")

    for field_name in ("expires_at", "archived_at"):
        if getattr(entry, field_name):
            try:
                _parse_utc_timestamp(getattr(entry, field_name))
            except ValueError:
                errors.append(f"{field_name} must be an ISO-8601 UTC timestamp")
    if entry.archived_at and not entry.archived_reason:
        errors.append("archived_reason is required when archived_at is set")

    if entry.write_authority != PersonaWriteAuthority.PERSONA_MEMORY_SVC.value:
        allowed = _WRITEBACK_RULES.get(entry.write_authority, set())
        writeback_pair = (entry.source_event_type, entry.memory_type)
        if writeback_pair not in allowed:
            errors.append(
                "write_authority is not allowed to write this "
                "source_event_type/memory_type pair"
            )

    return errors


def validate_persona_memory_json(data: Dict[str, Any]) -> List[str]:
    """Validate raw dict against the canonical PersonaMemory JSON schema."""
    try:
        import jsonschema  # type: ignore
    except ImportError as exc:
        raise RuntimeError("jsonschema is required for persona memory validation") from exc

    schema_path = Path(__file__).parent / "persona_memory.schema.json"
    if not schema_path.exists():
        return [f"Schema file not found: {schema_path}"]

    schema = json.loads(schema_path.read_text())
    validator = jsonschema.Draft7Validator(schema)
    errors = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.path)):
        errors.append(f"{list(err.path)}: {err.message}")
    return errors


@dataclass(frozen=True)
class PersonaRetrievalHit:
    """Retrieved persona memory plus ranking score."""

    entry: PersonaMemoryEntry
    relevance_score: float


class PersonaMemoryStore:
    """Thread-safe persona memory store with optional JSON persistence."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, PersonaMemoryEntry] = {}
        self._path = path
        if path and path.exists():
            self._load(path)

    def create(self, entry: PersonaMemoryEntry) -> PersonaMemoryEntry:
        errors = validate_persona_memory(entry)
        if errors:
            raise PersonaMemoryError(f"Invalid persona memory entry: {errors}")
        json_errors = validate_persona_memory_json(entry.to_dict())
        if json_errors:
            raise PersonaMemoryError(f"Schema validation failed: {json_errors}")
        with self._lock:
            if entry.memory_id in self._entries:
                raise PersonaMemoryError(f"Entry already exists: {entry.memory_id}")
            self._entries[entry.memory_id] = entry
            self._save()
        self._mirror(entry)
        return entry

    def get(self, memory_id: str) -> Optional[PersonaMemoryEntry]:
        with self._lock:
            return self._entries.get(memory_id)

    def _require_unlocked(self, memory_id: str) -> PersonaMemoryEntry:
        entry = self._entries.get(memory_id)
        if entry is None:
            raise PersonaMemoryError(f"Entry not found: {memory_id}")
        return entry

    def require(self, memory_id: str) -> PersonaMemoryEntry:
        with self._lock:
            return self._require_unlocked(memory_id)

    def list(
        self,
        *,
        persona_id: Optional[str] = None,
        memory_type: Optional[str] = None,
        relevance_scope: Optional[str] = None,
        active_only: bool = True,
        read_only: bool = False,
    ) -> List[PersonaMemoryEntry]:
        if active_only and not read_only:
            self.archive_expired()
        with self._lock:
            entries = list(self._entries.values())

        if persona_id:
            entries = [entry for entry in entries if entry.persona_id == persona_id]
        if memory_type:
            entries = [entry for entry in entries if entry.memory_type == memory_type]
        if relevance_scope:
            entries = [entry for entry in entries if entry.relevance_scope == relevance_scope]
        if active_only:
            if read_only:
                now_utc = datetime.now(timezone.utc)
                entries = [
                    entry for entry in entries
                    if entry.is_active and not entry.is_expired(now=now_utc)
                ]
            else:
                entries = [entry for entry in entries if entry.is_active]
        return sorted(entries, key=_entry_sort_key, reverse=True)

    def find_by_source_event(
        self,
        *,
        source_event_type: str,
        source_event_id: str,
        persona_id: Optional[str] = None,
        write_authority: Optional[str] = None,
        active_only: bool = False,
    ) -> List[PersonaMemoryEntry]:
        entries = self.list(persona_id=persona_id, active_only=active_only)
        matches = [
            entry
            for entry in entries
            if entry.source_event_type == source_event_type
            and entry.source_event_id == source_event_id
            and (write_authority is None or entry.write_authority == write_authority)
        ]
        return sorted(matches, key=lambda entry: (entry.persona_id, entry.memory_id))

    def mark_usefulness(self, memory_id: str, mark: dict) -> PersonaMemoryEntry:
        with self._lock:
            entry = self._require_unlocked(memory_id)
            updated = PersonaMemoryEntry(**marked_payload(entry, mark))
            self._entries[memory_id] = updated
            self._save()
            return updated

    def mark_reused(self, memory_id: str, count: int = 1) -> PersonaMemoryEntry:
        if count <= 0:
            raise PersonaMemoryError("count must be >= 1")
        with self._lock:
            entry = self._require_unlocked(memory_id)
            updated = PersonaMemoryEntry(
                **{**entry.to_dict(), "reuse_count": entry.reuse_count + count}
            )
            self._entries[memory_id] = updated
            self._save()
            return updated

    def supersede(self, memory_id: str, replacement_memory_id: str) -> PersonaMemoryEntry:
        with self._lock:
            entry = self._require_unlocked(memory_id)
            updated = PersonaMemoryEntry(
                **{**entry.to_dict(), "superseded_by": replacement_memory_id}
            )
            self._entries[memory_id] = updated
            self._save()
        self._mirror(updated)
        return updated

    def archive_expired(self, *, now: Optional[str] = None, reason: Optional[str] = None) -> List[PersonaMemoryEntry]:
        archive_time = _parse_utc_timestamp(now) if now else datetime.now(timezone.utc)
        archived = []
        with self._lock:
            for memory_id, entry in list(self._entries.items()):
                if not entry.is_active or not entry.is_expired(now=archive_time):
                    continue
                updated = PersonaMemoryEntry(**{**entry.to_dict(),
                    "archived_at": archive_time.isoformat().replace("+00:00", "Z"),
                    "archived_reason": reason or "retention_ttl_expired"})
                self._entries[memory_id] = updated
                archived.append(updated)
            if archived:
                self._save()
        for entry in archived:
            self._mirror(entry)
        return archived

    @staticmethod
    def _mirror(entry) -> None:
        """Mirror the persisted canonical state to the Hindsight index (queued; never blocks or raises)."""
        from .hindsight_index import schedule_mirror
        schedule_mirror(entry)

    def archive(self, memory_id: str, *, reason: str) -> PersonaMemoryEntry:
        if not reason.strip():
            raise ValueError("archive reason is required")
        with self._lock:
            entry = self._require_unlocked(memory_id)
            updated = PersonaMemoryEntry(**{**entry.to_dict(),
                "archived_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "archived_reason": reason})
            self._entries[memory_id] = updated
            self._save()
        self._mirror(updated)
        return updated

    def retrieve(
        self,
        *,
        persona_id: str,
        query: str = "",
        memory_type: Optional[str] = None,
        relevance_scope: Optional[str] = None,
        tags: Optional[Iterable[str]] = None,
        limit: int = 10,
        read_only: bool = False,
    ) -> List[PersonaRetrievalHit]:
        if limit <= 0:
            return []
        if not persona_id:
            raise PersonaMemoryError("persona_id is required for persona memory retrieval")
        normalized_tags = {tag.strip().lower() for tag in (tags or []) if str(tag).strip()}
        query_terms = {term.strip().lower() for term in query.split() if term.strip()}

        hits: List[PersonaRetrievalHit] = []
        for entry in self.list(
            persona_id=persona_id,
            memory_type=memory_type,
            relevance_scope=relevance_scope,
            active_only=True,
            read_only=read_only,
        ):
            haystack_parts = [
                entry.content.get("summary", ""),
                " ".join(entry.content.get("tags", []) or []),
                entry.source_event_type,
                entry.source_event_id,
            ]
            haystack = " ".join(haystack_parts).lower()
            matched_terms = sum(1 for term in query_terms if term in haystack)
            entry_tags = {tag.strip().lower() for tag in (entry.content.get("tags", []) or []) if str(tag).strip()}
            matched_tags = len(normalized_tags.intersection(entry_tags))
            if query_terms or normalized_tags:
                if matched_terms == 0 and matched_tags == 0:
                    continue
            score = float(matched_terms * 10 + matched_tags * 5 + usefulness_score(entry))
            hits.append(PersonaRetrievalHit(entry=entry, relevance_score=score))

        hits.sort(
            key=lambda hit: (
                hit.relevance_score,
                usefulness_score(hit.entry),
                _parse_utc_timestamp(hit.entry.written_at),
            ),
            reverse=True,
        )
        return hits[:limit]

    def _save(self) -> None:
        if not self._path:
            return
        records = [entry.to_dict() for entry in self._entries.values()]
        # Atomic replace: a concurrent reader (e.g. the background hindsight catch-up building
        # its own store from this path) must never observe a truncated or empty JSON file.
        tmp_path = self._path.with_name(f"{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp_path.write_text(json.dumps(records, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def _load(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise PersonaMemoryError(f"Expected JSON array in {path}")
        for record in data:
            json_errors = validate_persona_memory_json(record)
            if json_errors:
                memory_id = record.get("memory_id", "<unknown>") if isinstance(record, dict) else "<unknown>"
                raise PersonaMemoryError(
                    f"Schema validation failed for persisted entry {memory_id}: {json_errors}"
                )
            entry = PersonaMemoryEntry.from_dict(record)
            errors = validate_persona_memory(entry)
            if errors:
                raise PersonaMemoryError(f"Invalid persisted entry {entry.memory_id}: {errors}")
            self._entries[entry.memory_id] = entry


class PostgresPersonaMemoryStore(PersonaMemoryStore):
    """Postgres owner store for persona memory entries."""

    def __init__(
        self,
        *,
        dsn: str,
        table: str = "memory.persona_memory_entries",
        bootstrap: bool = True,
    ) -> None:
        self._records = PostgresJsonOwnerStore(
            dsn=dsn,
            table=table,
            owner_service="memory-svc",
            bootstrap=bootstrap,
        )
        super().__init__(path=None)
        self._refresh_from_postgres()

    def create(self, entry: PersonaMemoryEntry) -> PersonaMemoryEntry:
        self._refresh_from_postgres()
        return super().create(entry)

    def get(self, memory_id: str) -> Optional[PersonaMemoryEntry]:
        self._refresh_from_postgres()
        return super().get(memory_id)

    def require(self, memory_id: str) -> PersonaMemoryEntry:
        self._refresh_from_postgres()
        return super().require(memory_id)

    def list(
        self,
        *,
        persona_id: Optional[str] = None,
        memory_type: Optional[str] = None,
        relevance_scope: Optional[str] = None,
        active_only: bool = True,
        read_only: bool = False,
    ) -> List[PersonaMemoryEntry]:
        self._refresh_from_postgres()
        return super().list(
            persona_id=persona_id,
            memory_type=memory_type,
            relevance_scope=relevance_scope,
            active_only=active_only,
            read_only=read_only,
        )

    def mark_usefulness(self, memory_id: str, mark: dict) -> PersonaMemoryEntry:
        for _ in range(8):
            raw = self._records.get(memory_id)
            if raw is None:
                raise ValueError("usefulness_entry_unavailable")
            entry = PersonaMemoryEntry.from_dict(raw)
            updated = PersonaMemoryEntry(**marked_payload(entry, mark))
            committed, _ = self._records.compare_and_set(memory_id, raw, updated.to_dict())
            if committed:
                return updated
        raise ValueError("concurrent_usefulness_update")

    def mark_reused(self, memory_id: str, count: int = 1) -> PersonaMemoryEntry:
        # A retrieval counter must not overwrite a concurrent usefulness mark.
        if count <= 0:
            raise PersonaMemoryError("count must be >= 1")
        for _ in range(8):
            raw = self._records.get(memory_id)
            if raw is None:
                raise PersonaMemoryError("Entry not found")
            entry = PersonaMemoryEntry.from_dict(raw)
            updated = PersonaMemoryEntry(**{**entry.to_dict(), "reuse_count": entry.reuse_count + count})
            committed, _ = self._records.compare_and_set(memory_id, raw, updated.to_dict())
            if committed:
                return updated
        raise PersonaMemoryError("concurrent_reuse_update")

    def supersede(self, memory_id: str, replacement_memory_id: str) -> PersonaMemoryEntry:
        self._refresh_from_postgres()
        return super().supersede(memory_id, replacement_memory_id)

    def archive(self, memory_id: str, *, reason: str) -> PersonaMemoryEntry:
        self._refresh_from_postgres()
        return super().archive(memory_id, reason=reason)

    def archive_expired(self, *, now=None, reason=None):
        self._refresh_from_postgres()
        return super().archive_expired(now=now, reason=reason)

    def _save(self) -> None:
        for entry in self._entries.values():
            self._records.put(entry.memory_id, entry.to_dict())

    def _refresh_from_postgres(self) -> None:
        entries: Dict[str, PersonaMemoryEntry] = {}
        for record in self._records.list_all():
            json_errors = validate_persona_memory_json(record)
            if json_errors:
                memory_id = record.get("memory_id", "<unknown>")
                raise PersonaMemoryError(
                    f"Schema validation failed for persisted entry {memory_id}: {json_errors}"
                )
            entry = PersonaMemoryEntry.from_dict(record)
            errors = validate_persona_memory(entry)
            if errors:
                raise PersonaMemoryError(f"Invalid persisted entry {entry.memory_id}: {errors}")
            entries[entry.memory_id] = entry
        self._entries = entries


def build_persona_memory_store(path: Path) -> PersonaMemoryStore:
    backend = (
        os.getenv("PANTHEON_PERSONA_MEMORY_STORE_BACKEND")
        or os.getenv("PANTHEON_MEMORY_STORE_BACKEND")
        or "json"
    ).strip().lower()
    if backend in ("", "json"):
        return PersonaMemoryStore(path=path)
    if backend != "postgres":
        raise ValueError("PANTHEON_PERSONA_MEMORY_STORE_BACKEND must be json or postgres")
    dsn = (
        os.getenv("PANTHEON_PERSONA_MEMORY_STORE_DSN")
        or os.getenv("PANTHEON_MEMORY_STORE_DSN")
        or os.getenv("DATABASE_URL")
    )
    if not dsn:
        raise ValueError(
            "PANTHEON_PERSONA_MEMORY_STORE_DSN, PANTHEON_MEMORY_STORE_DSN, "
            "or DATABASE_URL is required for Postgres persona memory store"
        )
    bootstrap = os.getenv("PANTHEON_PERSONA_MEMORY_STORE_BOOTSTRAP", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    table = os.getenv("PANTHEON_PERSONA_MEMORY_STORE_TABLE", "memory.persona_memory_entries")
    return PostgresPersonaMemoryStore(dsn=dsn, table=table, bootstrap=bootstrap)


_default_store: Optional[PersonaMemoryStore] = None
_store_lock = threading.Lock()


def get_store() -> PersonaMemoryStore:
    global _default_store
    with _store_lock:
        if _default_store is None:
            _default_store = PersonaMemoryStore()
        return _default_store


def reset_store() -> None:
    global _default_store
    with _store_lock:
        _default_store = None
