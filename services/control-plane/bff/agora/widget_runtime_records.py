"""Canonical persistence for Agora Widget Plugin proposals, reviews, releases, and revocations.

SD_FREEZE_PLUGIN_RUNTIME.md v2.3 §2.1 and §5.1 (D1 BE governance):
  * Canonical ``PluginArtifactManifestV1`` validation and deterministic digesting.
  * Normalized PostgreSQL persistence backed by ``migrations/002_agora_plugin_runtime_records.sql``
    (applied via ``trading_room.library_pg.run_migrations``) with an exact in-memory test double.
  * Immutable identity per ``(plugin_id, plugin_version)``, CAS via ``state_revision``,
    terminal idempotent revocation, bounded ordinary daily mutation quota (100/day),
    and a reserved emergency revocation envelope that ordinary quota exhaustion never blocks.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

from .trading_room.library_pg import run_migrations
from .trading_room.store import BACKEND_ENV, DEFAULT_SCHEMA, DSN_ENV, SCHEMA_ENV

_logger = logging.getLogger(__name__)

# ── Runtime budget & governance caps (SD_FREEZE_PLUGIN_RUNTIME §4 / §5.1) ───

CURRENT_PLUGIN_HOST_API_VERSION = "1.0.0"

PLUGIN_MAX_RELEASE_STATE_RECORDS = 10_000
PLUGIN_MAX_PROPOSAL_RECORDS = 10_000
PLUGIN_MAX_RELEASE_RECORD_BYTES = 16_384       # 16 KiB metadata per record
PLUGIN_MAX_MANIFEST_BYTES = 131_072            # 128 KiB serialized manifest
PLUGIN_MAX_MANIFEST_FILES = 256
PLUGIN_MAX_MANIFEST_TOTAL_BYTES = 8 * 1024 * 1024  # 8 MiB uncompressed reachable graph
PLUGIN_MAX_EVIDENCE_REFS = 8
PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY = 100
PLUGIN_MAX_AUDIT_RECORD_BYTES = 2_048          # 2 KiB per audit record
PLUGIN_ORDINARY_AUDIT_RETENTION_DAYS = 90
PLUGIN_TERMINAL_PROPOSAL_RETENTION_DAYS = 90
PLUGIN_QUOTA_RETENTION_DAYS = 90

_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")
_SHA256_PREFIXED_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_RAW_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_COMMIT_SHA_RE = re.compile(r"^[a-f0-9]{40}$")
_REGISTRY_VERSION_RE = re.compile(r"^widget_registry\.v[1-9][0-9]*$")
_MANIFEST_PATH_RE = re.compile(
    r"^(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+)*$"
)
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_VALID_SENSITIVITIES = frozenset({"public_market", "user_private", "broker_sensitive", "restricted"})
_VALID_PROPOSAL_STATUSES = frozenset({"submitted", "in_review", "approved", "rejected", "superseded"})
_VALID_RELEASE_STATES = frozenset({"reviewed", "active", "deprecated", "revoked"})
_VALID_FILE_KINDS = frozenset({"js", "css", "asset"})
_ORDINARY_RELEASE_TRANSITIONS = {
    "reviewed": frozenset({"active", "deprecated"}),
    "active": frozenset({"deprecated"}),
    "deprecated": frozenset({"active"}),
}
_SAFE_MAX_INT = 9_007_199_254_740_991

_SPECS_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "specs", "agora"))
_PLUGIN_SCHEMA_PATH = os.path.join(_SPECS_DIR, "v3_1", "plugin_v1.schema.json")
_PLUGIN_SCHEMA_CACHE: Optional[Dict[str, Any]] = None
_MANIFEST_VALIDATOR_CACHE: Optional[Any] = None


# ── Typed errors ────────────────────────────────────────────────────────────

class PluginRecordError(ValueError):
    """Base error for canonical plugin runtime record validation/state failures."""

    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class PluginRecordValidationError(PluginRecordError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=422)


class PluginRecordNotFoundError(PluginRecordError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=404)


class PluginRecordConflictError(PluginRecordError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=409)


class PluginRecordQuotaError(PluginRecordError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=429)


# ── Canonical JSON & PluginArtifactManifestV1 helpers ───────────────────────

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json_bytes(value: Any) -> bytes:
    """UTF-8 canonical JSON: sorted keys, ',' and ':', no trailing newline, no NaN/Inf."""
    try:
        rendered = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise PluginRecordValidationError("plugin_manifest_invalid", f"Non-canonical JSON value: {exc}") from exc
    return rendered.encode("utf-8")


def _load_plugin_schema() -> Dict[str, Any]:
    global _PLUGIN_SCHEMA_CACHE
    if _PLUGIN_SCHEMA_CACHE is None:
        with open(_PLUGIN_SCHEMA_PATH, encoding="utf-8") as fh:
            _PLUGIN_SCHEMA_CACHE = json.load(fh)
    return _PLUGIN_SCHEMA_CACHE


def _manifest_validator():
    global _MANIFEST_VALIDATOR_CACHE
    if _MANIFEST_VALIDATOR_CACHE is None:
        import jsonschema

        root = _load_plugin_schema()
        schema = {
            "$schema": root["$schema"],
            "definitions": root["definitions"],
            "$ref": "#/definitions/PluginArtifactManifestV1",
        }
        _MANIFEST_VALIDATOR_CACHE = jsonschema.Draft7Validator(schema)
    return _MANIFEST_VALIDATOR_CACHE


def validate_artifact_manifest(manifest: Any) -> Dict[str, Any]:
    """Validate ``PluginArtifactManifestV1`` against the frozen schema and §2.1/§4 limits.

    Returns a normalized deep copy when valid; raises ``PluginRecordValidationError`` otherwise.
    """
    if not isinstance(manifest, dict):
        raise PluginRecordValidationError("plugin_manifest_invalid", "artifact_manifest must be an object")

    raw_bytes = _canonical_json_bytes(manifest)
    if len(raw_bytes) > PLUGIN_MAX_MANIFEST_BYTES:
        raise PluginRecordValidationError(
            "plugin_manifest_too_large",
            f"artifact_manifest exceeds {PLUGIN_MAX_MANIFEST_BYTES} bytes",
        )

    errors = sorted(_manifest_validator().iter_errors(manifest), key=lambda e: list(map(str, e.absolute_path)))
    if errors:
        first = errors[0]
        path = ".".join(str(p) for p in first.absolute_path) or "artifact_manifest"
        raise PluginRecordValidationError("plugin_manifest_invalid", f"{path}: {first.message[:240]}")

    files = manifest["files"]
    if len(files) > PLUGIN_MAX_MANIFEST_FILES:
        raise PluginRecordValidationError(
            "plugin_manifest_file_limit",
            f"artifact_manifest has {len(files)} files (max {PLUGIN_MAX_MANIFEST_FILES})",
        )

    paths: List[str] = []
    seen_paths: set[str] = set()
    total_bytes = 0
    entry_kind: Optional[str] = None
    entry = manifest["entry"]

    for idx, item in enumerate(files):
        path = item["path"]
        if "\\" in path or len(path.encode("utf-8")) > 256 or not _MANIFEST_PATH_RE.fullmatch(path):
            raise PluginRecordValidationError("plugin_manifest_invalid", f"files[{idx}].path is invalid: {path!r}")
        if path in seen_paths:
            raise PluginRecordValidationError("plugin_manifest_duplicate_path", f"Duplicate file path: {path!r}")
        seen_paths.add(path)
        paths.append(path)

        file_bytes = item["bytes"]
        if isinstance(file_bytes, bool) or not isinstance(file_bytes, int) or not (0 <= file_bytes <= _SAFE_MAX_INT):
            raise PluginRecordValidationError("plugin_manifest_invalid", f"files[{idx}].bytes must be a safe integer")
        total_bytes += file_bytes
        if total_bytes > PLUGIN_MAX_MANIFEST_TOTAL_BYTES:
            raise PluginRecordValidationError(
                "plugin_manifest_total_bytes_exceeded",
                f"artifact_manifest total bytes exceeds {PLUGIN_MAX_MANIFEST_TOTAL_BYTES}",
            )

        if item["kind"] not in _VALID_FILE_KINDS or not _RAW_SHA256_RE.fullmatch(item["sha256"]):
            raise PluginRecordValidationError("plugin_manifest_invalid", f"files[{idx}] has invalid kind or sha256")
        if path == entry:
            entry_kind = item["kind"]

    if paths != sorted(paths):
        raise PluginRecordValidationError(
            "plugin_manifest_unsorted_files",
            "artifact_manifest.files must be sorted lexicographically by path",
        )
    if entry_kind != "js":
        raise PluginRecordValidationError(
            "plugin_manifest_entry_invalid",
            f"artifact_manifest.entry {entry!r} must reference a listed 'js' file",
        )

    return copy.deepcopy(manifest)


def canonicalize_artifact_manifest(manifest: Dict[str, Any]) -> bytes:
    """Return canonical UTF-8 bytes of a validated ``PluginArtifactManifestV1``."""
    validated = validate_artifact_manifest(manifest)
    return _canonical_json_bytes(validated)


def compute_artifact_digest(manifest: Dict[str, Any]) -> str:
    """Return ``sha256:<hex>`` of canonical ``PluginArtifactManifestV1`` bytes."""
    canonical = canonicalize_artifact_manifest(manifest)
    digest = "sha256:" + hashlib.sha256(canonical).hexdigest()
    if manifest.get("source_digest") == digest:
        raise PluginRecordValidationError(
            "plugin_manifest_digest_self_reference",
            "source_digest cannot equal computed artifact_digest",
        )
    return digest


def _validate_evidence_refs(refs: Sequence[str], *, field_name: str = "evidence_refs") -> List[str]:
    if not isinstance(refs, (list, tuple)):
        raise PluginRecordValidationError("plugin_record_invalid", f"{field_name} must be a list of strings")
    cleaned: List[str] = []
    seen: set[str] = set()
    for ref in refs:
        if not isinstance(ref, str) or not ref.strip() or len(ref.strip()) > 256:
            raise PluginRecordValidationError("plugin_record_invalid", f"Invalid entry in {field_name}")
        item = ref.strip()
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    if len(cleaned) > PLUGIN_MAX_EVIDENCE_REFS:
        raise PluginRecordValidationError(
            "plugin_evidence_refs_exceeded",
            f"{field_name} exceeds maximum of {PLUGIN_MAX_EVIDENCE_REFS}",
        )
    return cleaned


def _validate_nonempty_str(value: Any, name: str, *, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_len:
        raise PluginRecordValidationError("plugin_record_invalid", f"{name} must be a 1..{max_len} char string")
    return value.strip()


def _validate_optional_str(value: Any, name: str, *, max_len: int) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_len:
        raise PluginRecordValidationError("plugin_record_invalid", f"{name} must be a 1..{max_len} char string")
    return value.strip()


def _metadata_bytes(record: Dict[str, Any]) -> int:
    trimmed = {k: v for k, v in record.items() if k != "artifact_manifest"}
    return len(_canonical_json_bytes(trimmed))


def _build_audit_record(
    *,
    plugin_id: str,
    plugin_version: str,
    action: str,
    from_state: Optional[str],
    to_state: str,
    state_revision: int,
    actor_id: str,
    reason_code: Optional[str],
    evidence_refs: List[str],
    summary: Dict[str, Any],
    created_at: str,
    audit_id: Optional[str] = None,
) -> Dict[str, Any]:
    created_dt = _parse_utc(created_at)
    expires_at = (
        None
        if action == "release_revoked"
        else _format_utc(created_dt + timedelta(days=PLUGIN_ORDINARY_AUDIT_RETENTION_DAYS))
    )
    summary_bytes = len(_canonical_json_bytes(summary))
    if summary_bytes > PLUGIN_MAX_AUDIT_RECORD_BYTES:
        raise PluginRecordValidationError(
            "plugin_audit_too_large",
            f"audit summary exceeds {PLUGIN_MAX_AUDIT_RECORD_BYTES} bytes",
        )
    aid = audit_id or f"wpa-{uuid.uuid4().hex[:20]}"
    row = {
        "audit_id": aid,
        "plugin_id": plugin_id,
        "plugin_version": plugin_version,
        "action": action,
        "from_state": from_state,
        "to_state": to_state,
        "state_revision": int(state_revision),
        "actor_id": actor_id,
        "reason_code": reason_code,
        "evidence_refs": list(evidence_refs),
        "summary_json": copy.deepcopy(summary),
        "created_at": _format_utc(created_dt),
        "expires_at": expires_at,
    }
    rec_bytes = len(_canonical_json_bytes(row))
    if rec_bytes > PLUGIN_MAX_AUDIT_RECORD_BYTES:
        raise PluginRecordValidationError(
            "plugin_audit_too_large",
            f"audit record exceeds {PLUGIN_MAX_AUDIT_RECORD_BYTES} bytes",
        )
    row["record_bytes"] = rec_bytes
    return row


# ── Store protocol ──────────────────────────────────────────────────────────

class PluginRuntimeRecordStore(Protocol):
    def create_proposal(
        self,
        *,
        proposal_id: str,
        widget_type: str,
        source_repo: str,
        source_pr_ref: str,
        source_commit_sha: str,
        artifact_manifest: Dict[str, Any],
        required_data_sources: Sequence[str],
        allowed_interactions: Sequence[str],
        sensitivity: str,
        proposer_id: str,
        ci_evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def review_proposal(
        self,
        proposal_id: str,
        *,
        decision: str,
        reviewer_id: str,
        review_decision_ref: str,
        ci_evidence_refs: Optional[Sequence[str]] = None,
        review_notes: str = "",
        now: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def get_proposal(self, proposal_id: str) -> Optional[Dict[str, Any]]: ...

    def register_release_state(
        self,
        *,
        proposal_id: str,
        registry_version: str,
        registry_checksum: str,
        actor_id: str,
        evidence_refs: Sequence[str] = (),
        initial_state: str = "reviewed",
        now: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def transition_release_state(
        self,
        plugin_id: str,
        plugin_version: str,
        *,
        target_state: str,
        actor_id: str,
        expected_state_revision: Optional[int] = None,
        reason_code: Optional[str] = None,
        evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def revoke_release(
        self,
        plugin_id: str,
        plugin_version: str,
        *,
        actor_id: str,
        reason_code: str = "PLUGIN_RELEASE_REVOKED",
        revocation_reason: str = "",
        expected_state_revision: Optional[int] = None,
        evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], bool]: ...

    def get_release_state(self, plugin_id: str, plugin_version: str) -> Optional[Dict[str, Any]]: ...

    def get_release_states(
        self, keys: Sequence[Tuple[str, str]]
    ) -> Dict[Tuple[str, str], Dict[str, Any]]: ...

    def list_audit_events(
        self, *, plugin_id: Optional[str] = None, plugin_version: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]: ...

    def get_daily_quota_usage(self, utc_day: Optional[str] = None) -> Dict[str, Any]: ...

    def prune_expired(self, *, now: Optional[str] = None) -> Dict[str, int]: ...


# ── Shared record builders / validators ─────────────────────────────────────

def _prepare_proposal(
    *,
    proposal_id: str,
    widget_type: str,
    source_repo: str,
    source_pr_ref: str,
    source_commit_sha: str,
    artifact_manifest: Dict[str, Any],
    required_data_sources: Sequence[str],
    allowed_interactions: Sequence[str],
    sensitivity: str,
    proposer_id: str,
    ci_evidence_refs: Sequence[str],
    now: str,
) -> Dict[str, Any]:
    pid = _validate_nonempty_str(proposal_id, "proposal_id", max_len=128)
    wtype = _validate_nonempty_str(widget_type, "widget_type", max_len=128)
    srepo = _validate_nonempty_str(source_repo, "source_repo", max_len=256)
    spr = _validate_nonempty_str(source_pr_ref, "source_pr_ref", max_len=256)
    commit_sha = str(source_commit_sha or "").strip().lower()
    if not _COMMIT_SHA_RE.fullmatch(commit_sha):
        raise PluginRecordValidationError("plugin_record_invalid", "source_commit_sha must be 40 lowercase hex chars")
    if sensitivity not in _VALID_SENSITIVITIES:
        raise PluginRecordValidationError("plugin_record_invalid", f"Invalid sensitivity: {sensitivity!r}")
    proposer = _validate_nonempty_str(proposer_id, "proposer_id", max_len=128)
    manifest = validate_artifact_manifest(artifact_manifest)
    artifact_digest = compute_artifact_digest(manifest)
    refs = _validate_evidence_refs(ci_evidence_refs, field_name="ci_evidence_refs")
    sources = sorted({_validate_nonempty_str(s, "required_data_sources[]", max_len=128) for s in required_data_sources})
    interactions = sorted(
        {_validate_nonempty_str(i, "allowed_interactions[]", max_len=128) for i in allowed_interactions}
    )
    ts = _format_utc(_parse_utc(now))

    row = {
        "proposal_id": pid,
        "plugin_id": manifest["plugin_id"],
        "plugin_version": manifest["plugin_version"],
        "widget_type": wtype,
        "host_api_version": manifest["host_api_version"],
        "source_repo": srepo,
        "source_pr_ref": spr,
        "source_commit_sha": commit_sha,
        "source_digest": manifest["source_digest"],
        "build_recipe_digest": manifest["build_recipe_digest"],
        "artifact_digest": artifact_digest,
        "artifact_manifest": manifest,
        "required_data_sources": sources,
        "allowed_interactions": interactions,
        "sensitivity": sensitivity,
        "proposer_id": proposer,
        "review_status": "submitted",
        "reviewer_id": None,
        "review_decision_ref": None,
        "ci_evidence_refs": refs,
        "review_notes": "",
        "created_at": ts,
        "updated_at": ts,
        "reviewed_at": None,
        "prunable_after": None,
    }
    mbytes = _metadata_bytes(row)
    if mbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
        raise PluginRecordValidationError(
            "plugin_record_too_large",
            f"proposal metadata exceeds {PLUGIN_MAX_RELEASE_RECORD_BYTES} bytes",
        )
    row["metadata_bytes"] = mbytes
    return row


def _validate_registry_pin_format(registry_version: str, registry_checksum: str) -> Tuple[str, str]:
    rv = str(registry_version or "").strip()
    rc = str(registry_checksum or "").strip()
    if not _REGISTRY_VERSION_RE.fullmatch(rv):
        raise PluginRecordValidationError("plugin_record_invalid", f"Invalid registry_version: {rv!r}")
    if not _SHA256_PREFIXED_RE.fullmatch(rc):
        raise PluginRecordValidationError("plugin_record_invalid", f"Invalid registry_checksum: {rc!r}")
    return rv, rc


# ── In-memory canonical store (exact semantics double for tests) ────────────

class MemoryPluginRuntimeRecordStore:
    """Thread-safe in-memory double with exact PostgresPluginRuntimeRecordStore semantics."""

    def __init__(self, *, clock: Optional[Callable[[], str]] = None) -> None:
        self._lock = threading.RLock()
        self._clock = clock or _utc_now
        self._proposals: Dict[str, Dict[str, Any]] = {}
        self._releases: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._audit: List[Dict[str, Any]] = []
        self._quota: Dict[str, Dict[str, Any]] = {}

    def _now(self, override: Optional[str]) -> str:
        return _format_utc(_parse_utc(override or self._clock()))

    def _consume_ordinary_quota_locked(self, ts: str) -> None:
        day = ts[:10]
        entry = self._quota.setdefault(
            day,
            {"utc_day": day, "ordinary_mutations_count": 0, "revocation_transitions_count": 0, "updated_at": ts},
        )
        if entry["ordinary_mutations_count"] >= PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY:
            raise PluginRecordQuotaError(
                "plugin_ordinary_mutation_quota_exceeded",
                f"Ordinary plugin release mutations capped at {PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY}/UTC day",
            )
        entry["ordinary_mutations_count"] += 1
        entry["updated_at"] = ts

    def _record_revocation_counter_locked(self, ts: str) -> None:
        day = ts[:10]
        entry = self._quota.setdefault(
            day,
            {"utc_day": day, "ordinary_mutations_count": 0, "revocation_transitions_count": 0, "updated_at": ts},
        )
        entry["revocation_transitions_count"] += 1
        entry["updated_at"] = ts

    def create_proposal(
        self,
        *,
        proposal_id: str,
        widget_type: str,
        source_repo: str,
        source_pr_ref: str,
        source_commit_sha: str,
        artifact_manifest: Dict[str, Any],
        required_data_sources: Sequence[str],
        allowed_interactions: Sequence[str],
        sensitivity: str,
        proposer_id: str,
        ci_evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Dict[str, Any]:
        ts = self._now(now)
        row = _prepare_proposal(
            proposal_id=proposal_id,
            widget_type=widget_type,
            source_repo=source_repo,
            source_pr_ref=source_pr_ref,
            source_commit_sha=source_commit_sha,
            artifact_manifest=artifact_manifest,
            required_data_sources=required_data_sources,
            allowed_interactions=allowed_interactions,
            sensitivity=sensitivity,
            proposer_id=proposer_id,
            ci_evidence_refs=ci_evidence_refs,
            now=ts,
        )
        with self._lock:
            if row["proposal_id"] in self._proposals:
                raise PluginRecordConflictError(
                    "plugin_proposal_exists", f"Proposal {row['proposal_id']!r} already exists"
                )
            for existing in self._proposals.values():
                if (
                    existing["plugin_id"] == row["plugin_id"]
                    and existing["plugin_version"] == row["plugin_version"]
                    and existing["artifact_digest"] == row["artifact_digest"]
                ):
                    raise PluginRecordConflictError(
                        "plugin_proposal_duplicate_artifact",
                        "A proposal for this (plugin_id, plugin_version, artifact_digest) already exists",
                    )
            if len(self._proposals) >= PLUGIN_MAX_PROPOSAL_RECORDS:
                self._prune_locked(ts)
            if len(self._proposals) >= PLUGIN_MAX_PROPOSAL_RECORDS:
                raise PluginRecordQuotaError(
                    "plugin_proposal_cap_reached",
                    f"Retained plugin proposals reached cap {PLUGIN_MAX_PROPOSAL_RECORDS}",
                )
            self._proposals[row["proposal_id"]] = copy.deepcopy(row)
            self._audit.append(
                _build_audit_record(
                    plugin_id=row["plugin_id"],
                    plugin_version=row["plugin_version"],
                    action="proposal_submitted",
                    from_state=None,
                    to_state="submitted",
                    state_revision=0,
                    actor_id=row["proposer_id"],
                    reason_code=None,
                    evidence_refs=row["ci_evidence_refs"],
                    summary={"proposal_id": row["proposal_id"], "artifact_digest": row["artifact_digest"]},
                    created_at=ts,
                )
            )
            return copy.deepcopy(row)

    def review_proposal(
        self,
        proposal_id: str,
        *,
        decision: str,
        reviewer_id: str,
        review_decision_ref: str,
        ci_evidence_refs: Optional[Sequence[str]] = None,
        review_notes: str = "",
        now: Optional[str] = None,
    ) -> Dict[str, Any]:
        if decision not in ("approved", "rejected"):
            raise PluginRecordValidationError("plugin_review_invalid", "decision must be 'approved' or 'rejected'")
        reviewer = _validate_nonempty_str(reviewer_id, "reviewer_id", max_len=128)
        ref = _validate_nonempty_str(review_decision_ref, "review_decision_ref", max_len=256)
        if not isinstance(review_notes, str) or len(review_notes) > 2000:
            raise PluginRecordValidationError("plugin_review_invalid", "review_notes exceeds 2000 chars")
        ts = self._now(now)
        with self._lock:
            row = self._proposals.get(proposal_id)
            if row is None:
                raise PluginRecordNotFoundError("plugin_proposal_not_found", f"Proposal {proposal_id!r} not found")
            if row["proposer_id"] == reviewer:
                raise PluginRecordValidationError(
                    "plugin_review_not_independent", "reviewer_id must differ from proposer_id"
                )
            if row["review_status"] not in ("submitted", "in_review"):
                raise PluginRecordConflictError(
                    "plugin_proposal_already_decided",
                    f"Proposal {proposal_id!r} is already {row['review_status']!r}",
                )
            merged_refs = (
                _validate_evidence_refs(list(row["ci_evidence_refs"]) + list(ci_evidence_refs), field_name="ci_evidence_refs")
                if ci_evidence_refs is not None
                else list(row["ci_evidence_refs"])
            )
            prev_status = row["review_status"]
            row["review_status"] = decision
            row["reviewer_id"] = reviewer
            row["review_decision_ref"] = ref
            row["ci_evidence_refs"] = merged_refs
            row["review_notes"] = review_notes
            row["updated_at"] = ts
            row["reviewed_at"] = ts
            if decision == "rejected":
                row["prunable_after"] = _format_utc(
                    _parse_utc(ts) + timedelta(days=PLUGIN_TERMINAL_PROPOSAL_RETENTION_DAYS)
                )
            mbytes = _metadata_bytes(row)
            if mbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
                raise PluginRecordValidationError("plugin_record_too_large", "proposal metadata exceeds 16 KiB")
            row["metadata_bytes"] = mbytes
            self._audit.append(
                _build_audit_record(
                    plugin_id=row["plugin_id"],
                    plugin_version=row["plugin_version"],
                    action="proposal_reviewed",
                    from_state=prev_status,
                    to_state=decision,
                    state_revision=0,
                    actor_id=reviewer,
                    reason_code=None,
                    evidence_refs=merged_refs,
                    summary={"proposal_id": proposal_id, "review_decision_ref": ref, "decision": decision},
                    created_at=ts,
                )
            )
            return copy.deepcopy(row)

    def get_proposal(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._proposals.get(proposal_id)
            return copy.deepcopy(row) if row is not None else None

    def register_release_state(
        self,
        *,
        proposal_id: str,
        registry_version: str,
        registry_checksum: str,
        actor_id: str,
        evidence_refs: Sequence[str] = (),
        initial_state: str = "reviewed",
        now: Optional[str] = None,
    ) -> Dict[str, Any]:
        if initial_state not in ("reviewed", "active"):
            raise PluginRecordValidationError("plugin_release_invalid", "initial_state must be 'reviewed' or 'active'")
        rv, rc = _validate_registry_pin_format(registry_version, registry_checksum)
        actor = _validate_nonempty_str(actor_id, "actor_id", max_len=128)
        ts = self._now(now)

        with self._lock:
            prop = self._proposals.get(proposal_id)
            if prop is None:
                raise PluginRecordNotFoundError("plugin_proposal_not_found", f"Proposal {proposal_id!r} not found")
            if prop["review_status"] != "approved":
                raise PluginRecordConflictError(
                    "plugin_proposal_not_approved",
                    f"Proposal {proposal_id!r} must be approved before release registration",
                )
            key = (prop["plugin_id"], prop["plugin_version"])
            if key in self._releases:
                raise PluginRecordConflictError(
                    "plugin_release_exists",
                    f"Release state for {key[0]}@{key[1]} already exists; plugin version identity is immutable",
                )
            if len(self._releases) >= PLUGIN_MAX_RELEASE_STATE_RECORDS:
                raise PluginRecordQuotaError(
                    "plugin_release_cap_reached",
                    f"Retained plugin release-state records reached cap {PLUGIN_MAX_RELEASE_STATE_RECORDS}",
                )
            all_refs = _validate_evidence_refs(
                list(prop["ci_evidence_refs"]) + [prop["review_decision_ref"]] + list(evidence_refs),
                field_name="evidence_refs",
            )
            self._consume_ordinary_quota_locked(ts)
            row = {
                "plugin_id": prop["plugin_id"],
                "plugin_version": prop["plugin_version"],
                "widget_type": prop["widget_type"],
                "artifact_digest": prop["artifact_digest"],
                "source_digest": prop["source_digest"],
                "build_recipe_digest": prop["build_recipe_digest"],
                "host_api_version": prop["host_api_version"],
                "registry_version": rv,
                "registry_checksum": rc,
                "artifact_manifest": copy.deepcopy(prop["artifact_manifest"]),
                "proposal_id": proposal_id,
                "evidence_refs": all_refs,
                "state": initial_state,
                "state_revision": 1,
                "reason_code": None,
                "revocation_reason": None,
                "revoked_at": None,
                "revoked_by": None,
                "updated_by": actor,
                "created_at": ts,
                "updated_at": ts,
            }
            rbytes = _metadata_bytes(row)
            if rbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
                raise PluginRecordValidationError(
                    "plugin_record_too_large",
                    f"release record metadata exceeds {PLUGIN_MAX_RELEASE_RECORD_BYTES} bytes",
                )
            row["record_bytes"] = rbytes
            self._releases[key] = copy.deepcopy(row)
            self._audit.append(
                _build_audit_record(
                    plugin_id=row["plugin_id"],
                    plugin_version=row["plugin_version"],
                    action="release_activated" if initial_state == "active" else "release_created",
                    from_state=None,
                    to_state=initial_state,
                    state_revision=1,
                    actor_id=actor,
                    reason_code=None,
                    evidence_refs=all_refs,
                    summary={
                        "proposal_id": proposal_id,
                        "artifact_digest": row["artifact_digest"],
                        "registry_version": rv,
                        "registry_checksum": rc,
                    },
                    created_at=ts,
                )
            )
            return copy.deepcopy(row)

    def transition_release_state(
        self,
        plugin_id: str,
        plugin_version: str,
        *,
        target_state: str,
        actor_id: str,
        expected_state_revision: Optional[int] = None,
        reason_code: Optional[str] = None,
        evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Dict[str, Any]:
        if target_state == "revoked":
            rec, _changed = self.revoke_release(
                plugin_id,
                plugin_version,
                actor_id=actor_id,
                reason_code=reason_code or "PLUGIN_RELEASE_REVOKED",
                expected_state_revision=expected_state_revision,
                evidence_refs=evidence_refs,
                now=now,
            )
            return rec
        if target_state not in ("active", "deprecated"):
            raise PluginRecordValidationError(
                "plugin_release_state_invalid",
                f"Invalid ordinary target_state {target_state!r}; expected 'active' or 'deprecated'",
            )
        actor = _validate_nonempty_str(actor_id, "actor_id", max_len=128)
        rc_val = _validate_optional_str(reason_code, "reason_code", max_len=64)
        extra_refs = _validate_evidence_refs(evidence_refs, field_name="evidence_refs")
        ts = self._now(now)

        with self._lock:
            key = (plugin_id, plugin_version)
            row = self._releases.get(key)
            if row is None:
                raise PluginRecordNotFoundError(
                    "plugin_release_not_found", f"Release {plugin_id}@{plugin_version} not found"
                )
            if row["state"] == "revoked":
                raise PluginRecordConflictError(
                    "plugin_release_revoked_terminal",
                    f"Release {plugin_id}@{plugin_version} is revoked (terminal); publish a new version instead",
                )
            if expected_state_revision is not None and row["state_revision"] != int(expected_state_revision):
                raise PluginRecordConflictError(
                    "plugin_release_revision_conflict",
                    f"Expected state_revision={expected_state_revision}, current={row['state_revision']}",
                )
            if target_state not in _ORDINARY_RELEASE_TRANSITIONS.get(row["state"], frozenset()):
                raise PluginRecordConflictError(
                    "plugin_release_transition_invalid",
                    f"Cannot transition {plugin_id}@{plugin_version} from {row['state']!r} to {target_state!r}",
                )
            merged_refs = _validate_evidence_refs(list(row["evidence_refs"]) + extra_refs, field_name="evidence_refs")
            self._consume_ordinary_quota_locked(ts)
            prev = row["state"]
            row["state"] = target_state
            row["state_revision"] += 1
            row["reason_code"] = rc_val or ("DEPRECATED_RELEASE" if target_state == "deprecated" else None)
            row["evidence_refs"] = merged_refs
            row["updated_by"] = actor
            row["updated_at"] = ts
            rbytes = _metadata_bytes(row)
            if rbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
                raise PluginRecordValidationError("plugin_record_too_large", "release record exceeds 16 KiB")
            row["record_bytes"] = rbytes
            self._audit.append(
                _build_audit_record(
                    plugin_id=plugin_id,
                    plugin_version=plugin_version,
                    action="release_deprecated" if target_state == "deprecated" else "release_activated",
                    from_state=prev,
                    to_state=target_state,
                    state_revision=row["state_revision"],
                    actor_id=actor,
                    reason_code=row["reason_code"],
                    evidence_refs=extra_refs,
                    summary={"from_state": prev, "to_state": target_state},
                    created_at=ts,
                )
            )
            return copy.deepcopy(row)

    def revoke_release(
        self,
        plugin_id: str,
        plugin_version: str,
        *,
        actor_id: str,
        reason_code: str = "PLUGIN_RELEASE_REVOKED",
        revocation_reason: str = "",
        expected_state_revision: Optional[int] = None,
        evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        """Terminal, idempotent security revocation. Never blocked by ordinary daily quota."""
        actor = _validate_nonempty_str(actor_id, "actor_id", max_len=128)
        rc_val = _validate_nonempty_str(reason_code, "reason_code", max_len=64)
        if not isinstance(revocation_reason, str) or len(revocation_reason) > 512:
            raise PluginRecordValidationError("plugin_record_invalid", "revocation_reason exceeds 512 chars")
        extra_refs = _validate_evidence_refs(evidence_refs, field_name="evidence_refs")
        ts = self._now(now)

        with self._lock:
            key = (plugin_id, plugin_version)
            row = self._releases.get(key)
            if row is None:
                raise PluginRecordNotFoundError(
                    "plugin_release_not_found", f"Release {plugin_id}@{plugin_version} not found"
                )
            if row["state"] == "revoked":
                # Idempotent replay: no state_revision bump, no new audit row, no quota effect.
                return copy.deepcopy(row), False
            if expected_state_revision is not None and row["state_revision"] != int(expected_state_revision):
                raise PluginRecordConflictError(
                    "plugin_release_revision_conflict",
                    f"Expected state_revision={expected_state_revision}, current={row['state_revision']}",
                )
            merged_refs = _validate_evidence_refs(list(row["evidence_refs"]) + extra_refs, field_name="evidence_refs")
            prev = row["state"]
            row["state"] = "revoked"
            row["state_revision"] += 1
            row["reason_code"] = rc_val
            row["revocation_reason"] = revocation_reason or rc_val
            row["revoked_at"] = ts
            row["revoked_by"] = actor
            row["evidence_refs"] = merged_refs
            row["updated_by"] = actor
            row["updated_at"] = ts
            rbytes = _metadata_bytes(row)
            if rbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
                raise PluginRecordValidationError("plugin_record_too_large", "release record exceeds 16 KiB")
            row["record_bytes"] = rbytes
            self._record_revocation_counter_locked(ts)
            self._audit.append(
                _build_audit_record(
                    plugin_id=plugin_id,
                    plugin_version=plugin_version,
                    action="release_revoked",
                    from_state=prev,
                    to_state="revoked",
                    state_revision=row["state_revision"],
                    actor_id=actor,
                    reason_code=rc_val,
                    evidence_refs=extra_refs,
                    summary={"from_state": prev, "revocation_reason": row["revocation_reason"]},
                    created_at=ts,
                )
            )
            return copy.deepcopy(row), True

    def get_release_state(self, plugin_id: str, plugin_version: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._releases.get((plugin_id, plugin_version))
            return copy.deepcopy(row) if row is not None else None

    def get_release_states(
        self, keys: Sequence[Tuple[str, str]]
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        with self._lock:
            out: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for key in keys:
                row = self._releases.get(key)
                if row is not None:
                    out[key] = copy.deepcopy(row)
            return out

    def list_audit_events(
        self, *, plugin_id: Optional[str] = None, plugin_version: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        with self._lock:
            items = [
                copy.deepcopy(a)
                for a in self._audit
                if (plugin_id is None or a["plugin_id"] == plugin_id)
                and (plugin_version is None or a["plugin_version"] == plugin_version)
            ]
            items.sort(key=lambda a: (a["created_at"], a["audit_id"]), reverse=True)
            return items[: max(1, min(int(limit), 500))]

    def get_daily_quota_usage(self, utc_day: Optional[str] = None) -> Dict[str, Any]:
        day = utc_day or self._now(None)[:10]
        with self._lock:
            row = self._quota.get(day)
            if row is None:
                return {
                    "utc_day": day,
                    "ordinary_mutations_count": 0,
                    "ordinary_mutations_cap": PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY,
                    "revocation_transitions_count": 0,
                }
            return {
                **copy.deepcopy(row),
                "ordinary_mutations_cap": PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY,
            }

    def _prune_locked(self, ts: str) -> Dict[str, int]:
        now_dt = _parse_utc(ts)
        referenced_proposals = {r["proposal_id"] for r in self._releases.values() if r.get("proposal_id")}
        pruned_proposals = 0
        for pid in list(self._proposals.keys()):
            row = self._proposals[pid]
            if pid in referenced_proposals:
                continue
            pa = row.get("prunable_after")
            if pa and _parse_utc(pa) <= now_dt:
                del self._proposals[pid]
                pruned_proposals += 1

        before_audit = len(self._audit)
        self._audit = [
            a for a in self._audit if a.get("expires_at") is None or _parse_utc(a["expires_at"]) > now_dt
        ]
        pruned_audit = before_audit - len(self._audit)

        cutoff_day = (now_dt - timedelta(days=PLUGIN_QUOTA_RETENTION_DAYS)).date()
        pruned_quota = 0
        for day_str in list(self._quota.keys()):
            if date.fromisoformat(day_str) < cutoff_day:
                del self._quota[day_str]
                pruned_quota += 1
        return {
            "pruned_proposals": pruned_proposals,
            "pruned_audit": pruned_audit,
            "pruned_quota": pruned_quota,
        }

    def prune_expired(self, *, now: Optional[str] = None) -> Dict[str, int]:
        ts = self._now(now)
        with self._lock:
            return self._prune_locked(ts)


# ── PostgreSQL canonical store ──────────────────────────────────────────────

class PostgresPluginRuntimeRecordStore:
    """Durable PostgreSQL store for canonical plugin governance records.

    Applies ``migrations/002_agora_plugin_runtime_records.sql`` via the shared
    ``library_pg.run_migrations`` ledger and enforces all caps, CAS checks,
    immutability, and idempotent revocation inside PostgreSQL transactions.
    """

    def __init__(
        self,
        *,
        dsn: str,
        schema: str = DEFAULT_SCHEMA,
        clock: Optional[Callable[[], str]] = None,
    ) -> None:
        if not dsn:
            raise ValueError("Postgres DSN is required for PostgresPluginRuntimeRecordStore")
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"Invalid Postgres schema name: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        self._clock = clock or _utc_now
        self._bootstrap()

    def _t(self, rel: str) -> str:
        return f'"{self.schema}"."{rel}"'

    def _connect(self) -> Any:
        try:
            import psycopg  # type: ignore[import]
        except ImportError as exc:
            raise RuntimeError("psycopg is required for PostgresPluginRuntimeRecordStore") from exc
        return psycopg.connect(self.dsn)

    def _bootstrap(self) -> None:
        with self._connect() as conn:
            try:
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            except Exception as exc:
                if getattr(exc, "sqlstate", "") != "42501":
                    raise
                conn.rollback()
                row = conn.execute(
                    "SELECT 1 FROM information_schema.schemata WHERE schema_name = %s",
                    (self.schema,),
                ).fetchone()
                if not row:
                    raise
            run_migrations(conn, self.schema)

    def _now(self, override: Optional[str]) -> str:
        return _format_utc(_parse_utc(override or self._clock()))

    @staticmethod
    def _json_val(value: Any) -> Any:
        if isinstance(value, str):
            return json.loads(value)
        return value

    @staticmethod
    def _ts_str(value: Any) -> Optional[str]:
        if value is None:
            return None
        return _format_utc(_parse_utc(value))

    def _row_to_proposal(self, r: Sequence[Any]) -> Dict[str, Any]:
        return {
            "proposal_id": r[0],
            "plugin_id": r[1],
            "plugin_version": r[2],
            "widget_type": r[3],
            "host_api_version": r[4],
            "source_repo": r[5],
            "source_pr_ref": r[6],
            "source_commit_sha": r[7].strip(),
            "source_digest": r[8],
            "build_recipe_digest": r[9],
            "artifact_digest": r[10],
            "artifact_manifest": self._json_val(r[11]),
            "required_data_sources": list(r[12] or []),
            "allowed_interactions": list(r[13] or []),
            "sensitivity": r[14],
            "proposer_id": r[15],
            "review_status": r[16],
            "reviewer_id": r[17],
            "review_decision_ref": r[18],
            "ci_evidence_refs": list(r[19] or []),
            "review_notes": r[20],
            "metadata_bytes": int(r[21]),
            "created_at": self._ts_str(r[22]),
            "updated_at": self._ts_str(r[23]),
            "reviewed_at": self._ts_str(r[24]),
            "prunable_after": self._ts_str(r[25]),
        }

    def _row_to_release(self, r: Sequence[Any]) -> Dict[str, Any]:
        return {
            "plugin_id": r[0],
            "plugin_version": r[1],
            "widget_type": r[2],
            "artifact_digest": r[3],
            "source_digest": r[4],
            "build_recipe_digest": r[5],
            "host_api_version": r[6],
            "registry_version": r[7],
            "registry_checksum": r[8],
            "artifact_manifest": self._json_val(r[9]),
            "proposal_id": r[10],
            "evidence_refs": list(r[11] or []),
            "state": r[12],
            "state_revision": int(r[13]),
            "reason_code": r[14],
            "revocation_reason": r[15],
            "revoked_at": self._ts_str(r[16]),
            "revoked_by": r[17],
            "updated_by": r[18],
            "record_bytes": int(r[19]),
            "created_at": self._ts_str(r[20]),
            "updated_at": self._ts_str(r[21]),
        }

    _PROPOSAL_COLS = (
        "proposal_id, plugin_id, plugin_version, widget_type, host_api_version, source_repo, "
        "source_pr_ref, source_commit_sha, source_digest, build_recipe_digest, artifact_digest, "
        "artifact_manifest, required_data_sources, allowed_interactions, sensitivity, proposer_id, "
        "review_status, reviewer_id, review_decision_ref, ci_evidence_refs, review_notes, "
        "metadata_bytes, created_at, updated_at, reviewed_at, prunable_after"
    )
    _RELEASE_COLS = (
        "plugin_id, plugin_version, widget_type, artifact_digest, source_digest, build_recipe_digest, "
        "host_api_version, registry_version, registry_checksum, artifact_manifest, proposal_id, "
        "evidence_refs, state, state_revision, reason_code, revocation_reason, revoked_at, revoked_by, "
        "updated_by, record_bytes, created_at, updated_at"
    )

    def _insert_audit(self, conn: Any, audit: Dict[str, Any]) -> None:
        from psycopg.types.json import Jsonb  # type: ignore[import]

        conn.execute(
            f"INSERT INTO {self._t('widget_plugin_release_audit')} ("
            "audit_id, plugin_id, plugin_version, action, from_state, to_state, state_revision, "
            "actor_id, reason_code, evidence_refs, summary_json, record_bytes, created_at, expires_at"
            ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                audit["audit_id"],
                audit["plugin_id"],
                audit["plugin_version"],
                audit["action"],
                audit["from_state"],
                audit["to_state"],
                audit["state_revision"],
                audit["actor_id"],
                audit["reason_code"],
                audit["evidence_refs"],
                Jsonb(audit["summary_json"]),
                audit["record_bytes"],
                _parse_utc(audit["created_at"]),
                _parse_utc(audit["expires_at"]) if audit["expires_at"] else None,
            ),
        )

    def _consume_ordinary_quota(self, conn: Any, ts: str) -> None:
        utc_day = date.fromisoformat(ts[:10])
        ts_dt = _parse_utc(ts)
        conn.execute(
            f"INSERT INTO {self._t('widget_plugin_mutation_quota')} (utc_day, ordinary_mutations_count, updated_at) "
            "VALUES (%s, 0, %s) ON CONFLICT (utc_day) DO NOTHING",
            (utc_day, ts_dt),
        )
        cur = conn.execute(
            f"SELECT ordinary_mutations_count FROM {self._t('widget_plugin_mutation_quota')} "
            "WHERE utc_day = %s FOR UPDATE",
            (utc_day,),
        ).fetchone()
        count = int(cur[0]) if cur else 0
        if count >= PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY:
            raise PluginRecordQuotaError(
                "plugin_ordinary_mutation_quota_exceeded",
                f"Ordinary plugin release mutations capped at {PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY}/UTC day",
            )
        conn.execute(
            f"UPDATE {self._t('widget_plugin_mutation_quota')} "
            "SET ordinary_mutations_count = ordinary_mutations_count + 1, updated_at = %s WHERE utc_day = %s",
            (ts_dt, utc_day),
        )

    def _record_revocation_counter(self, conn: Any, ts: str) -> None:
        utc_day = date.fromisoformat(ts[:10])
        ts_dt = _parse_utc(ts)
        conn.execute(
            f"INSERT INTO {self._t('widget_plugin_mutation_quota')} "
            "(utc_day, ordinary_mutations_count, revocation_transitions_count, updated_at) "
            "VALUES (%s, 0, 1, %s) ON CONFLICT (utc_day) DO UPDATE "
            "SET revocation_transitions_count = "
            f"{self._t('widget_plugin_mutation_quota')}.revocation_transitions_count + 1, updated_at = %s",
            (utc_day, ts_dt, ts_dt),
        )

    def _prune_in_tx(self, conn: Any, ts: str) -> Dict[str, int]:
        now_dt = _parse_utc(ts)
        cur_p = conn.execute(
            f"DELETE FROM {self._t('widget_plugin_proposals')} p "
            "WHERE p.prunable_after IS NOT NULL AND p.prunable_after <= %s "
            f"AND NOT EXISTS (SELECT 1 FROM {self._t('widget_plugin_release_state')} r "
            "WHERE r.proposal_id = p.proposal_id)",
            (now_dt,),
        )
        cur_a = conn.execute(
            f"DELETE FROM {self._t('widget_plugin_release_audit')} "
            "WHERE expires_at IS NOT NULL AND expires_at <= %s",
            (now_dt,),
        )
        cutoff_day = (now_dt - timedelta(days=PLUGIN_QUOTA_RETENTION_DAYS)).date()
        cur_q = conn.execute(
            f"DELETE FROM {self._t('widget_plugin_mutation_quota')} WHERE utc_day < %s",
            (cutoff_day,),
        )
        return {
            "pruned_proposals": int(cur_p.rowcount or 0),
            "pruned_audit": int(cur_a.rowcount or 0),
            "pruned_quota": int(cur_q.rowcount or 0),
        }

    def create_proposal(
        self,
        *,
        proposal_id: str,
        widget_type: str,
        source_repo: str,
        source_pr_ref: str,
        source_commit_sha: str,
        artifact_manifest: Dict[str, Any],
        required_data_sources: Sequence[str],
        allowed_interactions: Sequence[str],
        sensitivity: str,
        proposer_id: str,
        ci_evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Dict[str, Any]:
        from psycopg.types.json import Jsonb  # type: ignore[import]

        ts = self._now(now)
        row = _prepare_proposal(
            proposal_id=proposal_id,
            widget_type=widget_type,
            source_repo=source_repo,
            source_pr_ref=source_pr_ref,
            source_commit_sha=source_commit_sha,
            artifact_manifest=artifact_manifest,
            required_data_sources=required_data_sources,
            allowed_interactions=allowed_interactions,
            sensitivity=sensitivity,
            proposer_id=proposer_id,
            ci_evidence_refs=ci_evidence_refs,
            now=ts,
        )
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"agora.plugin.proposals:{self.schema}",))
            dup = conn.execute(
                f"SELECT proposal_id FROM {self._t('widget_plugin_proposals')} "
                "WHERE proposal_id = %s OR (plugin_id = %s AND plugin_version = %s AND artifact_digest = %s) LIMIT 1",
                (row["proposal_id"], row["plugin_id"], row["plugin_version"], row["artifact_digest"]),
            ).fetchone()
            if dup is not None:
                code = "plugin_proposal_exists" if dup[0] == row["proposal_id"] else "plugin_proposal_duplicate_artifact"
                raise PluginRecordConflictError(code, f"Duplicate plugin proposal conflict ({dup[0]})")

            cnt = int(conn.execute(f"SELECT count(*) FROM {self._t('widget_plugin_proposals')}").fetchone()[0])
            if cnt >= PLUGIN_MAX_PROPOSAL_RECORDS:
                self._prune_in_tx(conn, ts)
                cnt = int(conn.execute(f"SELECT count(*) FROM {self._t('widget_plugin_proposals')}").fetchone()[0])
            if cnt >= PLUGIN_MAX_PROPOSAL_RECORDS:
                raise PluginRecordQuotaError(
                    "plugin_proposal_cap_reached",
                    f"Retained plugin proposals reached cap {PLUGIN_MAX_PROPOSAL_RECORDS}",
                )

            conn.execute(
                f"INSERT INTO {self._t('widget_plugin_proposals')} ({self._PROPOSAL_COLS}) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    row["proposal_id"], row["plugin_id"], row["plugin_version"], row["widget_type"],
                    row["host_api_version"], row["source_repo"], row["source_pr_ref"], row["source_commit_sha"],
                    row["source_digest"], row["build_recipe_digest"], row["artifact_digest"],
                    Jsonb(row["artifact_manifest"]), row["required_data_sources"], row["allowed_interactions"],
                    row["sensitivity"], row["proposer_id"], row["review_status"], row["reviewer_id"],
                    row["review_decision_ref"], row["ci_evidence_refs"], row["review_notes"],
                    row["metadata_bytes"], _parse_utc(row["created_at"]), _parse_utc(row["updated_at"]),
                    None, None,
                ),
            )
            self._insert_audit(
                conn,
                _build_audit_record(
                    plugin_id=row["plugin_id"],
                    plugin_version=row["plugin_version"],
                    action="proposal_submitted",
                    from_state=None,
                    to_state="submitted",
                    state_revision=0,
                    actor_id=row["proposer_id"],
                    reason_code=None,
                    evidence_refs=row["ci_evidence_refs"],
                    summary={"proposal_id": row["proposal_id"], "artifact_digest": row["artifact_digest"]},
                    created_at=ts,
                ),
            )
            return copy.deepcopy(row)

    def review_proposal(
        self,
        proposal_id: str,
        *,
        decision: str,
        reviewer_id: str,
        review_decision_ref: str,
        ci_evidence_refs: Optional[Sequence[str]] = None,
        review_notes: str = "",
        now: Optional[str] = None,
    ) -> Dict[str, Any]:
        if decision not in ("approved", "rejected"):
            raise PluginRecordValidationError("plugin_review_invalid", "decision must be 'approved' or 'rejected'")
        reviewer = _validate_nonempty_str(reviewer_id, "reviewer_id", max_len=128)
        ref = _validate_nonempty_str(review_decision_ref, "review_decision_ref", max_len=256)
        if not isinstance(review_notes, str) or len(review_notes) > 2000:
            raise PluginRecordValidationError("plugin_review_invalid", "review_notes exceeds 2000 chars")
        ts = self._now(now)

        with self._connect() as conn:
            rec = conn.execute(
                f"SELECT {self._PROPOSAL_COLS} FROM {self._t('widget_plugin_proposals')} "
                "WHERE proposal_id = %s FOR UPDATE",
                (proposal_id,),
            ).fetchone()
            if rec is None:
                raise PluginRecordNotFoundError("plugin_proposal_not_found", f"Proposal {proposal_id!r} not found")
            row = self._row_to_proposal(rec)
            if row["proposer_id"] == reviewer:
                raise PluginRecordValidationError(
                    "plugin_review_not_independent", "reviewer_id must differ from proposer_id"
                )
            if row["review_status"] not in ("submitted", "in_review"):
                raise PluginRecordConflictError(
                    "plugin_proposal_already_decided",
                    f"Proposal {proposal_id!r} is already {row['review_status']!r}",
                )
            merged_refs = (
                _validate_evidence_refs(list(row["ci_evidence_refs"]) + list(ci_evidence_refs), field_name="ci_evidence_refs")
                if ci_evidence_refs is not None
                else list(row["ci_evidence_refs"])
            )
            prev_status = row["review_status"]
            prunable = (
                _format_utc(_parse_utc(ts) + timedelta(days=PLUGIN_TERMINAL_PROPOSAL_RETENTION_DAYS))
                if decision == "rejected"
                else None
            )
            row.update(
                review_status=decision,
                reviewer_id=reviewer,
                review_decision_ref=ref,
                ci_evidence_refs=merged_refs,
                review_notes=review_notes,
                updated_at=ts,
                reviewed_at=ts,
                prunable_after=prunable,
            )
            mbytes = _metadata_bytes(row)
            if mbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
                raise PluginRecordValidationError("plugin_record_too_large", "proposal metadata exceeds 16 KiB")
            row["metadata_bytes"] = mbytes
            conn.execute(
                f"UPDATE {self._t('widget_plugin_proposals')} "
                "SET review_status = %s, reviewer_id = %s, review_decision_ref = %s, "
                "ci_evidence_refs = %s, review_notes = %s, metadata_bytes = %s, "
                "updated_at = %s, reviewed_at = %s, prunable_after = %s "
                "WHERE proposal_id = %s",
                (
                    decision, reviewer, ref, merged_refs, review_notes, mbytes,
                    _parse_utc(ts), _parse_utc(ts), _parse_utc(prunable) if prunable else None,
                    proposal_id,
                ),
            )
            self._insert_audit(
                conn,
                _build_audit_record(
                    plugin_id=row["plugin_id"],
                    plugin_version=row["plugin_version"],
                    action="proposal_reviewed",
                    from_state=prev_status,
                    to_state=decision,
                    state_revision=0,
                    actor_id=reviewer,
                    reason_code=None,
                    evidence_refs=merged_refs,
                    summary={"proposal_id": proposal_id, "review_decision_ref": ref, "decision": decision},
                    created_at=ts,
                ),
            )
            return row

    def get_proposal(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            rec = conn.execute(
                f"SELECT {self._PROPOSAL_COLS} FROM {self._t('widget_plugin_proposals')} WHERE proposal_id = %s",
                (proposal_id,),
            ).fetchone()
            return self._row_to_proposal(rec) if rec is not None else None

    def register_release_state(
        self,
        *,
        proposal_id: str,
        registry_version: str,
        registry_checksum: str,
        actor_id: str,
        evidence_refs: Sequence[str] = (),
        initial_state: str = "reviewed",
        now: Optional[str] = None,
    ) -> Dict[str, Any]:
        from psycopg.types.json import Jsonb  # type: ignore[import]

        if initial_state not in ("reviewed", "active"):
            raise PluginRecordValidationError("plugin_release_invalid", "initial_state must be 'reviewed' or 'active'")
        rv, rc = _validate_registry_pin_format(registry_version, registry_checksum)
        actor = _validate_nonempty_str(actor_id, "actor_id", max_len=128)
        ts = self._now(now)

        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"agora.plugin.releases:{self.schema}",))
            prec = conn.execute(
                f"SELECT {self._PROPOSAL_COLS} FROM {self._t('widget_plugin_proposals')} "
                "WHERE proposal_id = %s FOR SHARE",
                (proposal_id,),
            ).fetchone()
            if prec is None:
                raise PluginRecordNotFoundError("plugin_proposal_not_found", f"Proposal {proposal_id!r} not found")
            prop = self._row_to_proposal(prec)
            if prop["review_status"] != "approved":
                raise PluginRecordConflictError(
                    "plugin_proposal_not_approved",
                    f"Proposal {proposal_id!r} must be approved before release registration",
                )
            exists = conn.execute(
                f"SELECT 1 FROM {self._t('widget_plugin_release_state')} "
                "WHERE plugin_id = %s AND plugin_version = %s",
                (prop["plugin_id"], prop["plugin_version"]),
            ).fetchone()
            if exists is not None:
                raise PluginRecordConflictError(
                    "plugin_release_exists",
                    f"Release state for {prop['plugin_id']}@{prop['plugin_version']} already exists",
                )
            cnt = int(conn.execute(f"SELECT count(*) FROM {self._t('widget_plugin_release_state')}").fetchone()[0])
            if cnt >= PLUGIN_MAX_RELEASE_STATE_RECORDS:
                raise PluginRecordQuotaError(
                    "plugin_release_cap_reached",
                    f"Retained plugin release-state records reached cap {PLUGIN_MAX_RELEASE_STATE_RECORDS}",
                )
            all_refs = _validate_evidence_refs(
                list(prop["ci_evidence_refs"]) + [prop["review_decision_ref"]] + list(evidence_refs),
                field_name="evidence_refs",
            )
            self._consume_ordinary_quota(conn, ts)
            row = {
                "plugin_id": prop["plugin_id"],
                "plugin_version": prop["plugin_version"],
                "widget_type": prop["widget_type"],
                "artifact_digest": prop["artifact_digest"],
                "source_digest": prop["source_digest"],
                "build_recipe_digest": prop["build_recipe_digest"],
                "host_api_version": prop["host_api_version"],
                "registry_version": rv,
                "registry_checksum": rc,
                "artifact_manifest": copy.deepcopy(prop["artifact_manifest"]),
                "proposal_id": proposal_id,
                "evidence_refs": all_refs,
                "state": initial_state,
                "state_revision": 1,
                "reason_code": None,
                "revocation_reason": None,
                "revoked_at": None,
                "revoked_by": None,
                "updated_by": actor,
                "created_at": ts,
                "updated_at": ts,
            }
            rbytes = _metadata_bytes(row)
            if rbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
                raise PluginRecordValidationError("plugin_record_too_large", "release record exceeds 16 KiB")
            row["record_bytes"] = rbytes
            ts_dt = _parse_utc(ts)
            conn.execute(
                f"INSERT INTO {self._t('widget_plugin_release_state')} ({self._RELEASE_COLS}) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    row["plugin_id"], row["plugin_version"], row["widget_type"], row["artifact_digest"],
                    row["source_digest"], row["build_recipe_digest"], row["host_api_version"],
                    row["registry_version"], row["registry_checksum"], Jsonb(row["artifact_manifest"]),
                    row["proposal_id"], row["evidence_refs"], row["state"], row["state_revision"],
                    None, None, None, None, row["updated_by"], row["record_bytes"], ts_dt, ts_dt,
                ),
            )
            self._insert_audit(
                conn,
                _build_audit_record(
                    plugin_id=row["plugin_id"],
                    plugin_version=row["plugin_version"],
                    action="release_activated" if initial_state == "active" else "release_created",
                    from_state=None,
                    to_state=initial_state,
                    state_revision=1,
                    actor_id=actor,
                    reason_code=None,
                    evidence_refs=all_refs,
                    summary={
                        "proposal_id": proposal_id,
                        "artifact_digest": row["artifact_digest"],
                        "registry_version": rv,
                        "registry_checksum": rc,
                    },
                    created_at=ts,
                ),
            )
            return row

    def transition_release_state(
        self,
        plugin_id: str,
        plugin_version: str,
        *,
        target_state: str,
        actor_id: str,
        expected_state_revision: Optional[int] = None,
        reason_code: Optional[str] = None,
        evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Dict[str, Any]:
        if target_state == "revoked":
            rec, _changed = self.revoke_release(
                plugin_id,
                plugin_version,
                actor_id=actor_id,
                reason_code=reason_code or "PLUGIN_RELEASE_REVOKED",
                expected_state_revision=expected_state_revision,
                evidence_refs=evidence_refs,
                now=now,
            )
            return rec
        if target_state not in ("active", "deprecated"):
            raise PluginRecordValidationError(
                "plugin_release_state_invalid",
                f"Invalid ordinary target_state {target_state!r}; expected 'active' or 'deprecated'",
            )
        actor = _validate_nonempty_str(actor_id, "actor_id", max_len=128)
        rc_val = _validate_optional_str(reason_code, "reason_code", max_len=64)
        extra_refs = _validate_evidence_refs(evidence_refs, field_name="evidence_refs")
        ts = self._now(now)

        with self._connect() as conn:
            rec = conn.execute(
                f"SELECT {self._RELEASE_COLS} FROM {self._t('widget_plugin_release_state')} "
                "WHERE plugin_id = %s AND plugin_version = %s FOR UPDATE",
                (plugin_id, plugin_version),
            ).fetchone()
            if rec is None:
                raise PluginRecordNotFoundError(
                    "plugin_release_not_found", f"Release {plugin_id}@{plugin_version} not found"
                )
            row = self._row_to_release(rec)
            if row["state"] == "revoked":
                raise PluginRecordConflictError(
                    "plugin_release_revoked_terminal",
                    f"Release {plugin_id}@{plugin_version} is revoked (terminal); publish a new version instead",
                )
            if expected_state_revision is not None and row["state_revision"] != int(expected_state_revision):
                raise PluginRecordConflictError(
                    "plugin_release_revision_conflict",
                    f"Expected state_revision={expected_state_revision}, current={row['state_revision']}",
                )
            if target_state not in _ORDINARY_RELEASE_TRANSITIONS.get(row["state"], frozenset()):
                raise PluginRecordConflictError(
                    "plugin_release_transition_invalid",
                    f"Cannot transition {plugin_id}@{plugin_version} from {row['state']!r} to {target_state!r}",
                )
            merged_refs = _validate_evidence_refs(list(row["evidence_refs"]) + extra_refs, field_name="evidence_refs")
            self._consume_ordinary_quota(conn, ts)
            prev = row["state"]
            new_rev = row["state_revision"] + 1
            new_reason = rc_val or ("DEPRECATED_RELEASE" if target_state == "deprecated" else None)
            row.update(
                state=target_state,
                state_revision=new_rev,
                reason_code=new_reason,
                evidence_refs=merged_refs,
                updated_by=actor,
                updated_at=ts,
            )
            rbytes = _metadata_bytes(row)
            if rbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
                raise PluginRecordValidationError("plugin_record_too_large", "release record exceeds 16 KiB")
            row["record_bytes"] = rbytes
            conn.execute(
                f"UPDATE {self._t('widget_plugin_release_state')} "
                "SET state = %s, state_revision = %s, reason_code = %s, evidence_refs = %s, "
                "updated_by = %s, record_bytes = %s, updated_at = %s "
                "WHERE plugin_id = %s AND plugin_version = %s",
                (
                    target_state, new_rev, new_reason, merged_refs, actor, rbytes,
                    _parse_utc(ts), plugin_id, plugin_version,
                ),
            )
            self._insert_audit(
                conn,
                _build_audit_record(
                    plugin_id=plugin_id,
                    plugin_version=plugin_version,
                    action="release_deprecated" if target_state == "deprecated" else "release_activated",
                    from_state=prev,
                    to_state=target_state,
                    state_revision=new_rev,
                    actor_id=actor,
                    reason_code=new_reason,
                    evidence_refs=extra_refs,
                    summary={"from_state": prev, "to_state": target_state},
                    created_at=ts,
                ),
            )
            return row

    def revoke_release(
        self,
        plugin_id: str,
        plugin_version: str,
        *,
        actor_id: str,
        reason_code: str = "PLUGIN_RELEASE_REVOKED",
        revocation_reason: str = "",
        expected_state_revision: Optional[int] = None,
        evidence_refs: Sequence[str] = (),
        now: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        """Terminal, idempotent security revocation in PostgreSQL. Never blocked by ordinary quota."""
        actor = _validate_nonempty_str(actor_id, "actor_id", max_len=128)
        rc_val = _validate_nonempty_str(reason_code, "reason_code", max_len=64)
        if not isinstance(revocation_reason, str) or len(revocation_reason) > 512:
            raise PluginRecordValidationError("plugin_record_invalid", "revocation_reason exceeds 512 chars")
        extra_refs = _validate_evidence_refs(evidence_refs, field_name="evidence_refs")
        ts = self._now(now)

        with self._connect() as conn:
            rec = conn.execute(
                f"SELECT {self._RELEASE_COLS} FROM {self._t('widget_plugin_release_state')} "
                "WHERE plugin_id = %s AND plugin_version = %s FOR UPDATE",
                (plugin_id, plugin_version),
            ).fetchone()
            if rec is None:
                raise PluginRecordNotFoundError(
                    "plugin_release_not_found", f"Release {plugin_id}@{plugin_version} not found"
                )
            row = self._row_to_release(rec)
            if row["state"] == "revoked":
                return row, False
            if expected_state_revision is not None and row["state_revision"] != int(expected_state_revision):
                raise PluginRecordConflictError(
                    "plugin_release_revision_conflict",
                    f"Expected state_revision={expected_state_revision}, current={row['state_revision']}",
                )
            merged_refs = _validate_evidence_refs(list(row["evidence_refs"]) + extra_refs, field_name="evidence_refs")
            prev = row["state"]
            new_rev = row["state_revision"] + 1
            reason_text = revocation_reason or rc_val
            row.update(
                state="revoked",
                state_revision=new_rev,
                reason_code=rc_val,
                revocation_reason=reason_text,
                revoked_at=ts,
                revoked_by=actor,
                evidence_refs=merged_refs,
                updated_by=actor,
                updated_at=ts,
            )
            rbytes = _metadata_bytes(row)
            if rbytes > PLUGIN_MAX_RELEASE_RECORD_BYTES:
                raise PluginRecordValidationError("plugin_record_too_large", "release record exceeds 16 KiB")
            row["record_bytes"] = rbytes
            ts_dt = _parse_utc(ts)
            conn.execute(
                f"UPDATE {self._t('widget_plugin_release_state')} "
                "SET state = 'revoked', state_revision = %s, reason_code = %s, revocation_reason = %s, "
                "revoked_at = %s, revoked_by = %s, evidence_refs = %s, updated_by = %s, "
                "record_bytes = %s, updated_at = %s "
                "WHERE plugin_id = %s AND plugin_version = %s",
                (
                    new_rev, rc_val, reason_text, ts_dt, actor, merged_refs, actor,
                    rbytes, ts_dt, plugin_id, plugin_version,
                ),
            )
            self._record_revocation_counter(conn, ts)
            self._insert_audit(
                conn,
                _build_audit_record(
                    plugin_id=plugin_id,
                    plugin_version=plugin_version,
                    action="release_revoked",
                    from_state=prev,
                    to_state="revoked",
                    state_revision=new_rev,
                    actor_id=actor,
                    reason_code=rc_val,
                    evidence_refs=extra_refs,
                    summary={"from_state": prev, "revocation_reason": reason_text},
                    created_at=ts,
                ),
            )
            return row, True

    def get_release_state(self, plugin_id: str, plugin_version: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            rec = conn.execute(
                f"SELECT {self._RELEASE_COLS} FROM {self._t('widget_plugin_release_state')} "
                "WHERE plugin_id = %s AND plugin_version = %s",
                (plugin_id, plugin_version),
            ).fetchone()
            return self._row_to_release(rec) if rec is not None else None

    def get_release_states(
        self, keys: Sequence[Tuple[str, str]]
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        if not keys:
            return {}
        unique_keys = sorted(set((str(pid), str(pver)) for pid, pver in keys))
        import psycopg  # type: ignore[import]

        with self._connect() as conn:
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            placeholders = ", ".join(["(%s, %s)"] * len(unique_keys))
            params: List[Any] = []
            for pid, pver in unique_keys:
                params.extend((pid, pver))
            rows = conn.execute(
                f"SELECT {self._RELEASE_COLS} FROM {self._t('widget_plugin_release_state')} "
                f"WHERE (plugin_id, plugin_version) IN ({placeholders})",
                params,
            ).fetchall()
            out: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for rec in rows:
                parsed = self._row_to_release(rec)
                out[(parsed["plugin_id"], parsed["plugin_version"])] = parsed
            return out

    def list_audit_events(
        self, *, plugin_id: Optional[str] = None, plugin_version: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if plugin_id is not None:
            clauses.append("plugin_id = %s")
            params.append(plugin_id)
        if plugin_version is not None:
            clauses.append("plugin_version = %s")
            params.append(plugin_version)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(int(limit), 500))
        params.append(lim)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT audit_id, plugin_id, plugin_version, action, from_state, to_state, state_revision, "
                "actor_id, reason_code, evidence_refs, summary_json, record_bytes, created_at, expires_at "
                f"FROM {self._t('widget_plugin_release_audit')} {where} "
                "ORDER BY created_at DESC, audit_id DESC LIMIT %s",
                params,
            ).fetchall()
            return [
                {
                    "audit_id": r[0],
                    "plugin_id": r[1],
                    "plugin_version": r[2],
                    "action": r[3],
                    "from_state": r[4],
                    "to_state": r[5],
                    "state_revision": int(r[6]),
                    "actor_id": r[7],
                    "reason_code": r[8],
                    "evidence_refs": list(r[9] or []),
                    "summary_json": self._json_val(r[10]),
                    "record_bytes": int(r[11]),
                    "created_at": self._ts_str(r[12]),
                    "expires_at": self._ts_str(r[13]),
                }
                for r in rows
            ]

    def get_daily_quota_usage(self, utc_day: Optional[str] = None) -> Dict[str, Any]:
        day = utc_day or self._now(None)[:10]
        with self._connect() as conn:
            rec = conn.execute(
                f"SELECT utc_day, ordinary_mutations_count, revocation_transitions_count, updated_at "
                f"FROM {self._t('widget_plugin_mutation_quota')} WHERE utc_day = %s",
                (date.fromisoformat(day),),
            ).fetchone()
            if rec is None:
                return {
                    "utc_day": day,
                    "ordinary_mutations_count": 0,
                    "ordinary_mutations_cap": PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY,
                    "revocation_transitions_count": 0,
                }
            return {
                "utc_day": rec[0].isoformat(),
                "ordinary_mutations_count": int(rec[1]),
                "ordinary_mutations_cap": PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY,
                "revocation_transitions_count": int(rec[2]),
                "updated_at": self._ts_str(rec[3]),
            }

    def prune_expired(self, *, now: Optional[str] = None) -> Dict[str, int]:
        ts = self._now(now)
        with self._connect() as conn:
            return self._prune_in_tx(conn, ts)


def make_plugin_runtime_record_store(
    backend: Optional[str] = None,
    dsn: Optional[str] = None,
    schema: Optional[str] = None,
) -> PluginRuntimeRecordStore:
    """Construct the configured canonical plugin record store (shares trading-room PG config)."""
    resolved = (backend or os.environ.get(BACKEND_ENV, "off")).strip().lower()
    if resolved in {"off", "false", "disabled", "none", ":memory:", ""}:
        store = MemoryPluginRuntimeRecordStore()
        _logger.info("Agora plugin runtime record store initialized backend=memory")
        return store
    if resolved == "postgres":
        resolved_dsn = dsn or os.environ.get(DSN_ENV, "")
        if not resolved_dsn:
            raise RuntimeError(f"{DSN_ENV} must be set when {BACKEND_ENV}=postgres")
        resolved_schema = schema or os.environ.get(SCHEMA_ENV, DEFAULT_SCHEMA)
        store = PostgresPluginRuntimeRecordStore(dsn=resolved_dsn, schema=resolved_schema)
        _logger.info("Agora plugin runtime record store initialized backend=postgres schema=%s", resolved_schema)
        return store
    raise RuntimeError(f"Unknown {BACKEND_ENV}={resolved!r}; expected 'off' or 'postgres'")
