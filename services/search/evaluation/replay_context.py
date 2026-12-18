"""Signed, JSON-safe Search replay conditions. No storage, configuration or ranking I/O."""
from __future__ import annotations

from datetime import datetime
import hashlib
import hmac
import json
import os
from typing import Any, Mapping, Sequence
import uuid

from services.search.filters import SearchAccessContext, SearchFilters, SearchRequest

_IDENTITY_FIELDS = ("query_log_id", "request_id", "tenant_id", "persona_id", "workspace_id")
_LIST_FIELDS = (
    "role_refs", "access_scopes", "license_scopes", "sensitivity_scopes",
    "capital_pool_scopes", "entitlements",
)
# An empty list would be replaced by SearchAccessContext's own default, so it is refused.
_NON_EMPTY_FIELDS = ("role_refs", "access_scopes", "license_scopes", "sensitivity_scopes")
_CONTEXT_FIELDS = frozenset({
    *_IDENTITY_FIELDS, "environment", "purpose",
    "require_citations", "as_of", "filters", "keyword_terms", "signature", *_LIST_FIELDS,
})
SIGNING_KEY_ENV = "PANTHEON_REPLAY_CONTEXT_KEY"
MAX_REPLAY_CONTEXT_BYTES = 8192
_TIME_FILTERS = ("event_time_gte", "event_time_lte", "available_time_lte")

# Only contract field names and fixed diagnostics may enter comparison evidence.
PUBLIC_CONTEXT_DETAILS = frozenset({
    *_CONTEXT_FIELDS, *(f"filters.{key}" for key in SearchFilters().to_dict()),
    "invalid UTF-8", "missing or unexpected fields", "require_citations/filters", "unknown filter",
    "duplicate query_log_id key in replay contexts", "duplicate JSON key in replay context entry",
    "no signing key configured", "signature does not match the request",
    "entry must be a mapping", "invalid recorded context or request",
    f"exceeds {MAX_REPLAY_CONTEXT_BYTES} bytes",
})


def configured_signing_key(env: Mapping[str, str] | None = None) -> bytes | None:
    """Return the configured replay signing key bytes, or None when unset/blank."""
    source = os.environ if env is None else env
    raw = source.get(SIGNING_KEY_ENV)
    if raw is None or not raw.strip():
        return None
    return raw.encode("utf-8")


def serialized_replay_context_bytes(entry: Mapping[str, Any]) -> int:
    """Return UTF-8 byte length using PostgreSQL jsonb::text spacing as an upper bound."""
    try:
        raw = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(", ", ": "))
        return len(raw.encode("utf-8"))
    except UnicodeEncodeError:
        raise ReplayContextError("access_context_invalid", "invalid UTF-8") from None


def sign_context(key: bytes, query_text: str, entry: Mapping[str, Any]) -> str:
    """HMAC-SHA256 over the query text and every other context field.

    The signer is whoever held the request at serving time; replay cannot recreate a context
    value it was not given, so a value that is edited, moved to another query or unsigned is refused.
    """
    body = {k: v for k, v in entry.items() if k != "signature"}
    raw = json.dumps([query_text, body], sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    try:
        return hmac.new(key, raw.encode("utf-8"), hashlib.sha256).hexdigest()
    except UnicodeEncodeError:
        raise ReplayContextError("access_context_invalid", "invalid UTF-8") from None


class ReplayContextError(ValueError):
    def __init__(self, reason: str, detail: str = "", *, query_log_ids: Sequence[str] = ()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail
        self.query_log_ids = tuple(query_log_ids)


def timestamp(value: Any) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp without a timezone")
    return parsed


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)


def _validate_fields(entry: Mapping[str, Any]) -> None:
    """Validate both sides before domain defaults or coercions can change the scope."""
    if set(entry) != _CONTEXT_FIELDS:
        raise ReplayContextError("access_context_invalid", "missing or unexpected fields")
    for key in (*_IDENTITY_FIELDS, "environment", "purpose"):
        if not isinstance(entry[key], str) or not entry[key].strip():
            raise ReplayContextError("access_context_invalid", key)
    for key in ("query_log_id", "tenant_id"):
        if entry[key] != entry[key].strip():
            raise ReplayContextError("access_context_invalid", key)
    for key in (*_LIST_FIELDS, "keyword_terms"):
        value = entry[key]
        if not _string_list(value):
            raise ReplayContextError("access_context_invalid", key)
        if key in _NON_EMPTY_FIELDS and not value:
            raise ReplayContextError("access_context_invalid", key)
    filters = entry["filters"]
    if not isinstance(entry["require_citations"], bool) or not isinstance(filters, Mapping):
        raise ReplayContextError("access_context_invalid", "require_citations/filters")
    defaults = SearchFilters().to_dict()
    for key, value in filters.items():
        if key not in defaults:
            raise ReplayContextError("access_context_invalid", "unknown filter")
        if isinstance(defaults[key], list):
            valid = _string_list(value)
        elif isinstance(defaults[key], bool):
            valid = isinstance(value, bool)
        else:
            valid = value is None or (isinstance(value, str) and bool(value.strip()))
        if not valid:
            raise ReplayContextError("access_context_invalid", f"filters.{key}")
    bounds = {"as_of": entry["as_of"], **{f"filters.{k}": filters.get(k) for k in _TIME_FILTERS}}
    for key, value in bounds.items():
        if value is not None:
            try:
                timestamp(value)
            except (TypeError, ValueError):
                raise ReplayContextError("access_context_invalid", key) from None


def row_query_log_id(row: Mapping[str, Any]) -> str:
    """Return the canonical stripped string query_log_id of a query-log row."""
    raw = row.get("query_log_id")
    if isinstance(raw, uuid.UUID):
        return str(raw)
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise ReplayContextError("access_context_invalid", "query_log_id")
    return raw


def parse_replay_contexts(raw_text: str) -> dict[str, Any]:
    """Parse a --replay-contexts JSON object, refusing duplicate keys at any level."""
    nested_duplicates: list[str] = []
    last_obj: dict[str, Any] | None = None
    last_duplicates: list[str] = []

    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal last_obj, last_duplicates
        obj: dict[str, Any] = {}
        dups: list[str] = []
        for key, value in pairs:
            if key in obj:
                dups.append(key)
            obj[key] = value
        if dups:
            nested_duplicates.extend(dups)
        last_obj = obj
        last_duplicates = dups
        return obj

    parsed = json.loads(raw_text, object_pairs_hook=_pairs_hook)
    if not isinstance(parsed, dict):
        raise ValueError("--replay-contexts must be a JSON object keyed by query_log_id")
    if parsed is last_obj and last_duplicates:
        dup_ids = list(dict.fromkeys(last_duplicates))
        raise ReplayContextError(
            "access_context_duplicate",
            "duplicate query_log_id key in replay contexts",
            query_log_ids=dup_ids,
        )
    if nested_duplicates:
        raise ReplayContextError(
            "access_context_invalid",
            "duplicate JSON key in replay context entry",
        )
    return parsed


def build_replay_context(
    request: SearchRequest,
    context: SearchAccessContext,
    *,
    query_log_id: str,
    signing_key: bytes,
    query_text: str | None = None,
) -> dict[str, Any]:
    """Sign the effective request while its resolved access context is available.

    Pass the exact query_text destined for record_query if it retains outer whitespace,
    and the query_log_id returned by record_query for this row.
    SearchRequest already folded source_types and time_window into its filters.
    """
    if not isinstance(signing_key, bytes) or not signing_key:
        raise ReplayContextError("access_context_untraceable", "no signing key configured")
    if request.retrieval_mode == "structured_alpha" or request.structured_alpha is not None:
        raise ReplayContextError("access_context_invalid", "structured_alpha")
    for key in ("actor_ref", "persona_id", "workspace_id", "role_refs", "environment"):
        if getattr(request, key) != getattr(context, key):
            raise ReplayContextError("access_context_mismatch", key)
    if query_text is None:
        query_text = request.query
    if not isinstance(query_text, str) or query_text.strip() != request.query:
        raise ReplayContextError("access_context_mismatch", "query_text")
    entry = {
        "query_log_id": query_log_id,
        "request_id": request.request_id, "tenant_id": context.tenant_id,
        "persona_id": context.persona_id, "workspace_id": context.workspace_id,
        "environment": context.environment, "as_of": context.as_of,
        **{key: list(getattr(context, key)) for key in _LIST_FIELDS},
        "purpose": request.purpose, "require_citations": request.require_citations,
        "filters": request.filters.to_dict(), "keyword_terms": list(request.keyword_terms),
        "signature": "",
    }
    _validate_fields(entry)
    entry["signature"] = sign_context(signing_key, query_text, entry)
    if serialized_replay_context_bytes(entry) > MAX_REPLAY_CONTEXT_BYTES:
        raise ReplayContextError("access_context_oversized", f"exceeds {MAX_REPLAY_CONTEXT_BYTES} bytes")
    return entry


def recorded_context(
    row: Mapping[str, Any],
    entry: Any,
    signing_key: bytes | None,
    *,
    top_k: int,
    expected_query_log_id: str | None = None,
) -> tuple[SearchAccessContext, SearchRequest]:
    """Verify a signed context against the logged row before reconstructing the query."""
    if entry is None:
        raise ReplayContextError("access_context_unavailable")
    if not isinstance(entry, Mapping):
        raise ReplayContextError("access_context_invalid", "entry must be a mapping")
    _validate_fields(entry)
    if serialized_replay_context_bytes(entry) > MAX_REPLAY_CONTEXT_BYTES:
        raise ReplayContextError("access_context_oversized", f"exceeds {MAX_REPLAY_CONTEXT_BYTES} bytes")
    row_log_id = row_query_log_id(row)
    if entry["query_log_id"] != row_log_id:
        raise ReplayContextError("access_context_mismatch", "query_log_id")
    if expected_query_log_id is not None and (
        not isinstance(expected_query_log_id, str) or entry["query_log_id"] != expected_query_log_id
    ):
        raise ReplayContextError("access_context_mismatch", "query_log_id")
    for key in ("request_id", "tenant_id", "persona_id", "workspace_id"):
        if entry[key] != row.get(key):
            raise ReplayContextError("access_context_mismatch", key)
    if not isinstance(signing_key, bytes) or not signing_key:
        raise ReplayContextError("access_context_untraceable", "no signing key configured")
    query = row.get("query_text")
    signature = entry["signature"]
    if (not isinstance(query, str) or not isinstance(signature, str) or not signature.isascii()
            or not hmac.compare_digest(signature, sign_context(signing_key, query, entry))):
        raise ReplayContextError("access_context_untraceable", "signature does not match the request")
    try:
        as_of = timestamp(row.get("recorded_at"))
        if entry["as_of"] is not None:
            as_of = min(as_of, timestamp(entry["as_of"]))
        context = SearchAccessContext(
            persona_id=entry["persona_id"], workspace_id=entry["workspace_id"],
            tenant_id=entry["tenant_id"], environment=entry["environment"], as_of=as_of,
            **{key: tuple(entry[key]) for key in _LIST_FIELDS},
        )
        request = SearchRequest(
            query=query, request_id=entry["request_id"], persona_id=context.persona_id,
            workspace_id=context.workspace_id, role_refs=context.role_refs, environment=context.environment,
            purpose=entry["purpose"], filters=entry["filters"], require_citations=entry["require_citations"],
            keyword_terms=entry["keyword_terms"], top_k=top_k,
        )
    except (TypeError, ValueError, OverflowError):
        raise ReplayContextError("access_context_invalid", "invalid recorded context or request") from None
    return context, request
