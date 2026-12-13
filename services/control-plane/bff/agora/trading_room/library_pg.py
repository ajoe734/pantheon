"""Normalized PostgreSQL migrations, single-key SQL receipts, and one-time legacy backfill.

SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §1.6 / §2.2:

* :func:`run_migrations` applies ``migrations/*.sql`` idempotently (digest ledger, advisory lock).
* Single-key SQL receipt helpers (:func:`get_receipt`, :func:`save_receipt`, :func:`load_receipt_payload`,
  :func:`purge_expired_receipts`, :func:`count_user_receipts`) read/write only the targeted receipt row
  and optional immutable >4 KiB payload artifact inside the caller's unit-of-work connection.
* Per-table row mappers (:data:`TABLE_SPECS`, :func:`row_from_record`, :func:`upsert_row`) back
  :class:`PostgresLibraryRepository` with row-selective SQL (no whole-tenant ``_lib_*`` dict codec).
* :func:`backfill_legacy_jsonb` performs the one-time, restartable cutover from a retired ``library-v1``
  JSONB cell directly into the normalized SQL tables.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import library_budgets as B
from .library_models import (
    AtomicCommitResult,
    IdempotencyContext,
    IdempotencyPayloadMismatchError,
    LibraryError,
    quota_error,
)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
LEDGER_TABLE = "trading_room_schema_migrations"
INLINE_RECEIPT_BODY_BYTES = 3_500  # 4 KiB logical receipt budget minus envelope; larger bodies use one payload artifact
RECEIPT_SHAPE_ID = "inline.v1"
RECEIPT_SERIALIZER = "json.v1"
SEARCH_VECTOR_NGRAM_SENTINEL = "^ng1"
SEARCH_VECTOR_NGRAM_PREFIX = "~"
SEARCH_VECTOR_NGRAM_TRIGGER_FN = "agora_library_search_vector_ngrams_trigger"
SEARCH_VECTOR_NGRAM_TRIGGER_NAME = "trg_lib_search_vector_ngrams"
MAX_QUERY_GRAMS_PER_TOKEN = 8
MAX_QUERY_GRAMS_TOTAL = 32
# Exact 29-code-point Python str.isspace() Unicode whitespace set so SQL grams match Python str.split().
_SQL_UNICODE_WS_REGEX = (
    r"E'[\x09-\x0d\x1c-\x20\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+'"
)
_SCHEMA_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TS_FMT = 'YYYY-MM-DD"T"HH24:MI:SS"Z"'


class MigrationDigestMismatch(RuntimeError):
    pass


def validate_schema(schema: str) -> str:
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"Invalid Postgres schema name: {schema!r}")
    return schema


def qtable(schema: str, table: str) -> str:
    return f'"{schema}"."{table}"'


def canon_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def parse_ts(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def norm_ts(value: str) -> str:
    dt = parse_ts(value)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def migration_files() -> List[Path]:
    return sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))


def migration_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def search_vector_grams(search_text: str) -> List[str]:
    """Build disjoint sentinel + 3-char tail-gram lexemes for GIN substring prefiltering."""
    out = [SEARCH_VECTOR_NGRAM_SENTINEL]
    seen = {SEARCH_VECTOR_NGRAM_SENTINEL}
    for word in str(search_text or "").split():
        for i in range(len(word)):
            gram = SEARCH_VECTOR_NGRAM_PREFIX + word[i : i + 3]
            if "\x00" in gram or gram in seen:
                continue
            seen.add(gram)
            out.append(gram)
    return out


def _escape_tsquery_lexeme(lexeme: str) -> str:
    escaped = lexeme.replace("\\", "\\\\").replace("'", "''")
    return f"'{escaped}'"


def search_query_tsquery(
    tokens: Sequence[str],
    *,
    max_grams_per_token: int = MAX_QUERY_GRAMS_PER_TOKEN,
    max_total_grams: int = MAX_QUERY_GRAMS_TOTAL,
) -> Optional[str]:
    """Compile whitespace-free substring tokens into a sound GIN tsquery superset."""
    parts: List[str] = []
    seen: set[str] = set()
    for raw_tok in tokens:
        tok = str(raw_tok or "")
        if not tok or "\x00" in tok:
            continue
        if len(tok) >= 3:
            grams = list(dict.fromkeys(tok[i : i + 3] for i in range(len(tok) - 2)))[:max_grams_per_token]
            for gram in grams:
                expr = _escape_tsquery_lexeme(SEARCH_VECTOR_NGRAM_PREFIX + gram)
                if expr not in seen:
                    seen.add(expr)
                    parts.append(expr)
                    if len(parts) >= max_total_grams:
                        return " & ".join(parts)
        else:
            expr = f"{_escape_tsquery_lexeme(SEARCH_VECTOR_NGRAM_PREFIX + tok)}:*"
            if expr not in seen:
                seen.add(expr)
                parts.append(expr)
                if len(parts) >= max_total_grams:
                    return " & ".join(parts)
    return " & ".join(parts) if parts else None


def _search_vector_sql_expr(text_expr: str) -> str:
    return (
        f"to_tsvector('simple', {text_expr}) || array_to_tsvector("
        f"ARRAY['{SEARCH_VECTOR_NGRAM_SENTINEL}'] || COALESCE(("
        "SELECT array_agg(DISTINCT '~' || substr(w, i, 3)) "
        f"FROM unnest(regexp_split_to_array({text_expr}, {_SQL_UNICODE_WS_REGEX})) AS w "
        "CROSS JOIN LATERAL generate_series(1, char_length(w)) AS i "
        "WHERE char_length(w) > 0"
        "), ARRAY[]::text[]))"
    )


def ensure_search_vector_ngram_trigger(conn: Any, schema: str) -> None:
    """Install idempotent BEFORE INSERT OR UPDATE trigger keeping search_vector ^ng1 grams populated for all writers."""
    validate_schema(schema)
    sv_expr = _search_vector_sql_expr("stext")
    conn.execute(
        f'CREATE OR REPLACE FUNCTION "{schema}"."{SEARCH_VECTOR_NGRAM_TRIGGER_FN}"() '
        "RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$\n"
        "DECLARE\n"
        "    stext TEXT;\n"
        "BEGIN\n"
        "    IF NEW.search_vector IS NOT NULL\n"
        f"       AND (NEW.search_vector @@ '''{SEARCH_VECTOR_NGRAM_SENTINEL}'''::tsquery)\n"
        "       AND (\n"
        "           TG_OP = 'INSERT'\n"
        "           OR (NEW.extra->>'search_text') IS NOT DISTINCT FROM (OLD.extra->>'search_text')\n"
        "           OR NEW.search_vector IS DISTINCT FROM OLD.search_vector\n"
        "       ) THEN\n"
        "        RETURN NEW;\n"
        "    END IF;\n"
        "    stext := coalesce(NEW.extra->>'search_text', '');\n"
        f"    NEW.search_vector := {sv_expr};\n"
        "    RETURN NEW;\n"
        "END;\n"
        "$$"
    )
    exists = conn.execute(
        "SELECT 1 FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = 'library_search_index' "
        "AND t.tgname = %s AND NOT t.tgisinternal",
        (schema, SEARCH_VECTOR_NGRAM_TRIGGER_NAME),
    ).fetchone()
    if exists is None:
        conn.execute(
            f'CREATE TRIGGER "{SEARCH_VECTOR_NGRAM_TRIGGER_NAME}" '
            f'BEFORE INSERT OR UPDATE ON "{schema}"."library_search_index" '
            f'FOR EACH ROW EXECUTE FUNCTION "{schema}"."{SEARCH_VECTOR_NGRAM_TRIGGER_FN}"()'
        )


def backfill_search_vector_ngrams(conn: Any, schema: str) -> int:
    """Idempotently enrich legacy library_search_index rows missing the ^ng1 n-gram marker."""
    validate_schema(schema)
    tbl = qtable(schema, "library_search_index")
    sv_expr = _search_vector_sql_expr("coalesce(extra->>'search_text', '')")
    cur = conn.execute(
        f"UPDATE {tbl} SET search_vector = {sv_expr} "
        f"WHERE NOT (search_vector @@ '''{SEARCH_VECTOR_NGRAM_SENTINEL}'''::tsquery)"
    )
    return int(cur.rowcount or 0)


def run_migrations(conn: Any, schema: str) -> List[str]:
    """Apply pending migrations; return the versions applied by this call. Idempotent and concurrency-safe."""
    validate_schema(schema)
    applied: List[str] = []
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"agora.migrations:{schema}",))
    conn.execute(
        f'CREATE TABLE IF NOT EXISTS "{schema}"."{LEDGER_TABLE}" ('
        "version TEXT PRIMARY KEY, sha256 CHAR(64) NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    for path in migration_files():
        digest = migration_digest(path)
        row = conn.execute(
            f'SELECT sha256 FROM "{schema}"."{LEDGER_TABLE}" WHERE version = %s', (path.name,)
        ).fetchone()
        if row is not None:
            if row[0].strip() != digest:
                raise MigrationDigestMismatch(
                    f"{path.name} changed after being applied (ledger {row[0].strip()[:12]} != file {digest[:12]})"
                )
            continue
        sql = path.read_text(encoding="utf-8").replace("${AGORA_SCHEMA}", schema)
        conn.execute(sql)
        conn.execute(
            f'INSERT INTO "{schema}"."{LEDGER_TABLE}" (version, sha256) VALUES (%s, %s)',
            (path.name, digest),
        )
        applied.append(path.name)
    ensure_search_vector_ngram_trigger(conn, schema)
    backfill_search_vector_ngrams(conn, schema)
    return applied


# ---------------------------------------------------------------------------
# Row-level normalized table specs (used by PostgresLibraryRepository + backfill)
# ---------------------------------------------------------------------------

class TableSpec:
    def __init__(
        self,
        table: str,
        pk: Sequence[str],
        columns: Sequence[str],
        *,
        ts: Iterable[str] = (),
        arrays: Iterable[str] = (),
        jsonb: Iterable[str] = (),
        date: Iterable[str] = (),
        key_outside_row: bool = False,
    ) -> None:
        self.table = table
        self.pk = tuple(pk)
        self.columns = tuple(columns)
        self.ts = set(ts)
        self.arrays = set(arrays)
        self.jsonb = set(jsonb)
        self.date = set(date)
        self.key_outside_row = key_outside_row

    def select_list(self, alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        parts = []
        for col in self.columns:
            ref = f"{prefix}{col}"
            if col in self.ts:
                parts.append(f"to_char({ref} AT TIME ZONE 'UTC', '{_TS_FMT}') AS {col}")
            elif col in self.date:
                parts.append(f"to_char({ref}, 'YYYY-MM-DD') AS {col}")
            else:
                parts.append(ref)
        parts.append(f"{prefix}extra")
        return ", ".join(parts)


TABLE_SPECS: Dict[str, TableSpec] = {
    "library_assets": TableSpec(
        "library_assets", ("asset_id",),
        ("asset_id", "tenant_id", "owner_user_id", "asset_kind", "visibility", "status", "title", "description",
         "categories", "tags", "current_draft_revision_id", "latest_release_id", "latest_release_number",
         "sensitivity", "can_export", "origin_type", "origin_ref", "attribution_verified", "metadata_bytes",
         "etag", "created_at", "updated_at", "deleted_at"),
        ts=("created_at", "updated_at", "deleted_at"), arrays=("categories", "tags"),
    ),
    "library_asset_revisions": TableSpec(
        "library_asset_revisions", ("revision_id",),
        ("revision_id", "asset_id", "tenant_id", "owner_user_id", "revision_number", "revision_kind",
         "canonical_schema_id", "canonical_payload", "content_sha256", "dependency_lock", "parameter_slots",
         "required_sources", "sensitivity", "can_export", "payload_bytes", "created_at", "prunable_after"),
        ts=("created_at", "prunable_after"), arrays=("required_sources",),
        jsonb=("canonical_payload", "dependency_lock", "parameter_slots"),
    ),
    "library_releases": TableSpec(
        "library_releases", ("release_id",),
        ("release_id", "asset_id", "tenant_id", "publisher_user_id", "release_number", "release_version",
         "compatibility_class", "revision_id", "content_sha256", "dependency_lock", "publication_state",
         "visibility", "listing_title", "listing_summary", "categories", "tags", "thumbnail_ref",
         "replacement_release_id", "deprecation_reason", "revocation_reason", "revoked_at", "revoked_by",
         "unlisted_at", "listing_bytes", "published_at", "updated_at", "retired_prunable_after"),
        ts=("revoked_at", "unlisted_at", "published_at", "updated_at", "retired_prunable_after"),
        arrays=("categories", "tags"), jsonb=("dependency_lock",),
    ),
    "library_access_grants": TableSpec(
        "library_access_grants", ("grant_id",),
        ("grant_id", "asset_id", "tenant_id", "principal_type", "principal_id", "permission",
         "granted_by_user_id", "created_at", "revoked_at"),
        ts=("created_at", "revoked_at"),
    ),
    "library_collections": TableSpec(
        "library_collections", ("collection_entry_id",),
        ("collection_entry_id", "tenant_id", "user_id", "asset_id", "pinned_release_id", "folder_name",
         "personal_tags", "follow_updates", "record_bytes", "created_at", "updated_at"),
        ts=("created_at", "updated_at"), arrays=("personal_tags",),
    ),
    "library_installations": TableSpec(
        "library_installations", ("installation_id",),
        ("installation_id", "tenant_id", "recipient_user_id", "workspace_id", "workspace_version_id", "asset_id",
         "release_id", "installed_revision_id", "asset_kind", "pinned_release_number", "pinned_release_version",
         "dependency_lock", "recipient_bindings", "installed_view_ids", "installed_widget_ids", "status",
         "previous_installation_id", "source_proposal_id", "record_bytes", "installed_at", "updated_at",
         "uninstalled_at"),
        ts=("installed_at", "updated_at", "uninstalled_at"),
        arrays=("installed_view_ids", "installed_widget_ids"), jsonb=("dependency_lock", "recipient_bindings"),
    ),
    "library_search_index": TableSpec(
        "library_search_index", ("search_row_id",),
        ("search_row_id", "tenant_id", "entry_kind", "owner_scope_user_id", "asset_id", "release_id", "visibility",
         "asset_kind", "renderer_modes", "required_data_sources", "publisher_user_id", "categories", "tags",
         "compatibility_status", "projection_json", "updated_at"),
        ts=("updated_at",), arrays=("renderer_modes", "required_data_sources", "categories", "tags"),
        jsonb=("projection_json",),
    ),
    "library_quota_usage": TableSpec(
        "library_quota_usage", ("scope_key",),
        ("scope_key", "tenant_id", "user_id", "utc_day", "daily_mutations_count", "daily_payload_writes_count"),
        date=("utc_day",), key_outside_row=True,
    ),
}

AUDIT_COLUMNS = (
    "audit_id", "tenant_id", "actor_user_id", "correlation_id", "operation_id", "operation_type", "asset_id",
    "release_id", "revision_id", "installation_id", "workspace_id", "workspace_version_id", "outcome",
    "error_category", "metadata_bytes_delta", "payload_bytes_delta", "summary_json", "created_at", "expires_at",
)


def row_from_record(spec: TableSpec, rec: Tuple[Any, ...]) -> Dict[str, Any]:
    names = (*spec.columns, "extra")
    raw = dict(zip(names, rec))
    extra = raw.pop("extra") or {}
    if isinstance(extra, str):
        extra = json.loads(extra)
    row: Dict[str, Any] = {}
    for col in spec.columns:
        val = raw[col]
        if col in spec.arrays and val is not None:
            val = list(val)
        if col in spec.jsonb and isinstance(val, str):
            val = json.loads(val)
        row[col] = val
    row.update(extra)
    return row


def upsert_row(conn: Any, schema: str, spec: TableSpec, row: Dict[str, Any], *, pk_override: Optional[str] = None) -> None:
    from psycopg.types.json import Jsonb  # type: ignore[import]

    data = {**row, spec.pk[0]: pk_override} if pk_override is not None else row
    cols = list(spec.columns)
    vals: List[Any] = []
    for col in cols:
        val = data.get(col)
        if col in spec.ts:
            val = parse_ts(val)
        elif col in spec.date:
            val = str(val)[:10] if val else None
        elif col in spec.jsonb and val is not None:
            val = Jsonb(val)
        elif col in spec.arrays and val is None:
            val = []
        elif val is None and col.endswith("_count"):
            val = 0
        vals.append(val)
    extra = {k: v for k, v in data.items() if k not in spec.columns}
    ph = ["%s"] * len(cols)
    names = list(cols)
    if spec.table == "library_search_index":
        stext = str(data.get("search_text") or "")
        names.append("search_vector")
        ph.append("to_tsvector('simple', %s) || array_to_tsvector(%s::text[])")
        vals.append(stext)
        vals.append(search_vector_grams(stext))
        extra["search_text"] = stext
    names.append("extra")
    ph.append("%s")
    vals.append(Jsonb(extra))
    updates = ", ".join(f"{n} = EXCLUDED.{n}" for n in names if n not in spec.pk)
    conn.execute(
        f"INSERT INTO {qtable(schema, spec.table)} ({', '.join(names)}) VALUES ({', '.join(ph)}) "
        f"ON CONFLICT ({', '.join(spec.pk)}) DO UPDATE SET {updates}",
        vals,
    )


def insert_audit_row(conn: Any, schema: str, row: Dict[str, Any]) -> None:
    from psycopg.types.json import Jsonb  # type: ignore[import]

    vals = []
    for col in AUDIT_COLUMNS:
        val = row.get(col)
        if col in ("created_at", "expires_at"):
            val = parse_ts(val)
        elif col == "summary_json":
            val = Jsonb(val or {})
        vals.append(val)
    conn.execute(
        f"INSERT INTO {qtable(schema, 'library_audit_events')} ({', '.join(AUDIT_COLUMNS)}) "
        f"VALUES ({', '.join(['%s'] * len(AUDIT_COLUMNS))}) ON CONFLICT (audit_id) DO NOTHING",
        vals,
    )


# ---------------------------------------------------------------------------
# Single-key SQL idempotency receipts (shared Workspace + Library relation)
# ---------------------------------------------------------------------------

def _delete_unreferenced_payloads(conn: Any, schema: str) -> None:
    tbl = qtable(schema, "trading_room_idempotency")
    ptbl = qtable(schema, "trading_room_idempotency_payloads")
    conn.execute(
        f"DELETE FROM {ptbl} p WHERE NOT EXISTS (SELECT 1 FROM {tbl} r WHERE "
        "(r.tenant_id, r.user_id, r.replay_payload_sha256, r.replay_payload_shape_id, "
        "r.replay_payload_serializer_version) = "
        "(p.tenant_id, p.user_id, p.payload_sha256, p.response_shape_id, p.serializer_version))"
    )


def load_receipt_payload(
    conn: Any,
    schema: str,
    tenant_id: str,
    user_id: str,
    operation_id: str,
    resource_scope_id: str,
    idempotency_key: str,
) -> Dict[str, Any]:
    """Resolve one receipt's immutable exact response; integrity failure never triggers re-execution."""
    tbl = qtable(schema, "trading_room_idempotency")
    ptbl = qtable(schema, "trading_room_idempotency_payloads")
    row = conn.execute(
        f"SELECT p.payload, p.payload_sha256, p.payload_bytes "
        f"FROM {tbl} r JOIN {ptbl} p ON "
        "(p.tenant_id, p.user_id, p.payload_sha256, p.response_shape_id, p.serializer_version) = "
        "(r.tenant_id, r.user_id, r.replay_payload_sha256, r.replay_payload_shape_id, "
        "r.replay_payload_serializer_version) "
        "WHERE r.tenant_id=%s AND r.user_id=%s AND r.operation_id=%s AND r.resource_scope_id=%s "
        "AND r.idempotency_key=%s",
        (tenant_id, user_id, operation_id, resource_scope_id, idempotency_key),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"immutable replay payload missing for receipt {(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)!r}"
        )
    raw = bytes(row[0])
    if hashlib.sha256(raw).hexdigest() != str(row[1]).strip() or len(raw) != int(row[2]):
        raise RuntimeError(
            f"immutable replay payload integrity failure for receipt {(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)!r}"
        )
    return json.loads(raw.decode("utf-8"))


def replay_descriptor(body_sha: str, body_bytes: int) -> Dict[str, Any]:
    return {
        "descriptor_version": "agora.idempotency-replay.v1",
        "response_shape_id": RECEIPT_SHAPE_ID,
        "serializer_version": RECEIPT_SERIALIZER,
        "body_sha256": body_sha,
        "body_bytes": body_bytes,
        "refs": [{"kind": "receipt_payload", "sha256": body_sha, "payload_bytes": body_bytes}],
    }


def receipt_storage_plan(
    conn: Any,
    schema: str,
    tenant_id: str,
    user_id: str,
    body: Dict[str, Any],
    *,
    now: str,
) -> Tuple[int, bool]:
    """Return ``(added_bytes, writes_new_replay_payload)`` for persisting ``body`` as a receipt."""
    raw = canon_json(body).encode("utf-8")
    if len(raw) > B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES:
        raise LibraryError(
            413, "REQUEST_TOO_LARGE", "idempotency_response_too_large",
            f"Response exceeds the {B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES}-byte immutable replay payload cap",
        )
    if len(raw) <= INLINE_RECEIPT_BODY_BYTES:
        return min(4096, len(raw) + 256), False
    body_sha = hashlib.sha256(raw).hexdigest()
    descriptor = replay_descriptor(body_sha, len(raw))
    receipt_bytes = min(4096, len(canon_json(descriptor).encode("utf-8")) + 256)
    tbl = qtable(schema, "trading_room_idempotency")
    ptbl = qtable(schema, "trading_room_idempotency_payloads")
    exists = conn.execute(
        f"SELECT 1 FROM {ptbl} p WHERE p.tenant_id=%s AND p.user_id=%s AND p.payload_sha256=%s "
        "AND p.response_shape_id=%s AND p.serializer_version=%s AND EXISTS ("
        f"SELECT 1 FROM {tbl} r WHERE r.tenant_id=p.tenant_id AND r.user_id=p.user_id "
        "AND r.replay_payload_sha256=p.payload_sha256 AND r.replay_payload_shape_id=p.response_shape_id "
        "AND r.replay_payload_serializer_version=p.serializer_version AND r.expires_at > %s)",
        (tenant_id, user_id, body_sha, RECEIPT_SHAPE_ID, RECEIPT_SERIALIZER, parse_ts(norm_ts(now))),
    ).fetchone()
    if exists is not None:
        return receipt_bytes, False
    return receipt_bytes + len(raw), True


def get_receipt(
    conn: Any,
    schema: str,
    tenant_id: str,
    user_id: str,
    ctx: Optional[IdempotencyContext],
    now: str,
) -> Optional[AtomicCommitResult]:
    """Single-key SQL lookup in trading_room_idempotency; resolves >4 KiB immutable payload lazily."""
    if ctx is None:
        return None
    now_iso = norm_ts(now)
    tbl = qtable(schema, "trading_room_idempotency")
    row = conn.execute(
        "SELECT request_sha256, state, response_status, response_etag, response_mode, response_body, "
        f"to_char(created_at AT TIME ZONE 'UTC', '{_TS_FMT}'), "
        f"to_char(expires_at AT TIME ZONE 'UTC', '{_TS_FMT}') "
        f"FROM {tbl} WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
        "AND resource_scope_id=%s AND idempotency_key=%s",
        (tenant_id, user_id, ctx.operation_id, ctx.resource_scope_id, ctx.idempotency_key),
    ).fetchone()
    if row is None:
        return None
    req_sha, state, status, etag, mode, body, created_at, expires_at = row
    if state == "completed" and str(expires_at or "") <= now_iso:
        conn.execute(
            f"DELETE FROM {tbl} WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
            "AND resource_scope_id=%s AND idempotency_key=%s",
            (tenant_id, user_id, ctx.operation_id, ctx.resource_scope_id, ctx.idempotency_key),
        )
        _delete_unreferenced_payloads(conn, schema)
        return None
    if str(req_sha).strip() != ctx.request_sha256:
        raise IdempotencyPayloadMismatchError(
            operation_id=ctx.operation_id, idempotency_key=ctx.idempotency_key
        )
    if mode == "immutable_refs":
        body = load_receipt_payload(
            conn, schema, tenant_id, user_id, ctx.operation_id, ctx.resource_scope_id, ctx.idempotency_key
        )
    elif isinstance(body, str):
        body = json.loads(body)
    return AtomicCommitResult(
        replayed=True,
        status_code=int(status),
        etag=etag,
        response_body=body,
        created_at=str(created_at) if created_at else None,
    )


def save_receipt(
    conn: Any,
    schema: str,
    tenant_id: str,
    user_id: str,
    ctx: Optional[IdempotencyContext],
    *,
    status: int,
    etag: Optional[str],
    body: Dict[str, Any],
    now: str,
    created_at: Optional[str] = None,
    expires_at: Optional[str] = None,
    check_quota: bool = True,
) -> None:
    """Persist one completed receipt row (and optional <=256 KiB immutable payload) inside the caller's TX."""
    if ctx is None:
        return
    from psycopg.types.json import Jsonb  # type: ignore[import]

    now_iso = norm_ts(now)
    tbl = qtable(schema, "trading_room_idempotency")
    ptbl = qtable(schema, "trading_room_idempotency_payloads")
    if check_quota:
        purge_expired_receipts(conn, schema, now_iso, tenant_id=tenant_id, user_id=user_id)
        retained = count_user_receipts(conn, schema, tenant_id, user_id)
        if retained >= B.IDEMPOTENCY_MAX_RETAINED_PER_USER:
            raise quota_error("library_quota_reached", "Idempotency receipt quota reached")
    raw = canon_json(body).encode("utf-8")
    if len(raw) > B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES:
        raise LibraryError(
            413, "REQUEST_TOO_LARGE", "idempotency_response_too_large",
            f"Response exceeds the {B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES}-byte immutable replay payload cap",
        )
    body_sha = hashlib.sha256(raw).hexdigest()
    inline = len(raw) <= INLINE_RECEIPT_BODY_BYTES
    c_at = parse_ts(created_at or now_iso)
    e_at = parse_ts(expires_at) if expires_at else (parse_ts(now_iso) + timedelta(seconds=B.IDEMPOTENCY_TTL_SECONDS))
    common = (
        tenant_id, user_id, ctx.operation_id, ctx.resource_scope_id, ctx.idempotency_key,
        ctx.request_sha256, int(status), etag,
    )
    conn.execute(
        f"DELETE FROM {tbl} WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
        "AND resource_scope_id=%s AND idempotency_key=%s",
        (tenant_id, user_id, ctx.operation_id, ctx.resource_scope_id, ctx.idempotency_key),
    )
    if inline:
        conn.execute(
            f"INSERT INTO {tbl} (tenant_id, user_id, operation_id, resource_scope_id, idempotency_key, "
            "request_sha256, state, response_status, response_etag, response_mode, response_body, "
            "response_sha256, response_bytes, response_shape_id, serializer_version, receipt_bytes, "
            "created_at, expires_at) VALUES (%s,%s,%s,%s,%s,%s,'completed',%s,%s,'inline',%s,%s,%s,"
            "'inline.v1','json.v1',%s,%s,%s)",
            (*common, Jsonb(body), body_sha, len(raw), min(4096, len(raw) + 256), c_at, e_at),
        )
    else:
        conn.execute(
            f"INSERT INTO {ptbl} (tenant_id, user_id, payload_sha256, response_shape_id, "
            "serializer_version, payload, payload_bytes) VALUES (%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT DO NOTHING",
            (tenant_id, user_id, body_sha, RECEIPT_SHAPE_ID, RECEIPT_SERIALIZER, raw, len(raw)),
        )
        descriptor = replay_descriptor(body_sha, len(raw))
        conn.execute(
            f"INSERT INTO {tbl} (tenant_id, user_id, operation_id, resource_scope_id, idempotency_key, "
            "request_sha256, state, response_status, response_etag, response_mode, replay_descriptor, "
            "response_sha256, response_bytes, response_shape_id, serializer_version, "
            "replay_payload_sha256, replay_payload_shape_id, replay_payload_serializer_version, "
            "receipt_bytes, created_at, expires_at) VALUES (%s,%s,%s,%s,%s,%s,'completed',%s,%s,"
            "'immutable_refs',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (*common, Jsonb(descriptor), body_sha, len(raw), RECEIPT_SHAPE_ID, RECEIPT_SERIALIZER, body_sha,
             RECEIPT_SHAPE_ID, RECEIPT_SERIALIZER,
             min(4096, len(canon_json(descriptor).encode("utf-8")) + 256), c_at, e_at),
        )


def count_user_receipts(conn: Any, schema: str, tenant_id: str, user_id: str) -> int:
    tbl = qtable(schema, "trading_room_idempotency")
    row = conn.execute(
        f"SELECT count(*) FROM {tbl} WHERE tenant_id=%s AND user_id=%s",
        (tenant_id, user_id),
    ).fetchone()
    return int(row[0] if row else 0)


def purge_expired_receipts(
    conn: Any,
    schema: str,
    now: str,
    *,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> int:
    tbl = qtable(schema, "trading_room_idempotency")
    clauses = ["state = 'completed'", "expires_at <= %s"]
    params: List[Any] = [parse_ts(now)]
    if tenant_id is not None:
        clauses.append("tenant_id = %s")
        params.append(tenant_id)
    if user_id is not None:
        clauses.append("user_id = %s")
        params.append(user_id)
    cur = conn.execute(f"DELETE FROM {tbl} WHERE {' AND '.join(clauses)}", params)
    removed = int(cur.rowcount or 0)
    if removed > 0:
        _delete_unreferenced_payloads(conn, schema)
    return removed


def user_receipt_bytes(conn: Any, schema: str, tenant_id: str, user_id: str) -> int:
    tbl = qtable(schema, "trading_room_idempotency")
    ptbl = qtable(schema, "trading_room_idempotency_payloads")
    r_bytes = int(
        conn.execute(
            f"SELECT COALESCE(SUM(receipt_bytes), 0) FROM {tbl} WHERE tenant_id=%s AND user_id=%s",
            (tenant_id, user_id),
        ).fetchone()[0]
    )
    p_bytes = int(
        conn.execute(
            f"SELECT COALESCE(SUM(payload_bytes), 0) FROM {ptbl} WHERE tenant_id=%s AND user_id=%s",
            (tenant_id, user_id),
        ).fetchone()[0]
    )
    return r_bytes + p_bytes


def tenant_receipt_bytes(conn: Any, schema: str, tenant_id: str) -> int:
    tbl = qtable(schema, "trading_room_idempotency")
    ptbl = qtable(schema, "trading_room_idempotency_payloads")
    r_bytes = int(
        conn.execute(
            f"SELECT COALESCE(SUM(receipt_bytes), 0) FROM {tbl} WHERE tenant_id=%s",
            (tenant_id,),
        ).fetchone()[0]
    )
    p_bytes = int(
        conn.execute(
            f"SELECT COALESCE(SUM(payload_bytes), 0) FROM {ptbl} WHERE tenant_id=%s",
            (tenant_id,),
        ).fetchone()[0]
    )
    return r_bytes + p_bytes


# ---------------------------------------------------------------------------
# One-time restartable legacy backfill (library-v1 JSONB -> normalized SQL)
# ---------------------------------------------------------------------------

_BACKFILL_TABLE_MAP: Tuple[Tuple[str, str], ...] = (
    ("_lib_assets", "library_assets"),
    ("_lib_revisions", "library_asset_revisions"),
    ("_lib_releases", "library_releases"),
    ("_lib_grants", "library_access_grants"),
    ("_lib_collections", "library_collections"),
    ("_lib_installations", "library_installations"),
    ("_lib_search", "library_search_index"),
    ("_lib_quota", "library_quota_usage"),
)


def backfill_legacy_jsonb(
    conn: Any,
    schema: str,
    ws_payload: Dict[str, Any],
    lib_payload: Dict[str, Any],
    *,
    build_preview_record: Any,
) -> Dict[str, Any]:
    """Direct SQL cutover of retired ``library-v1`` + legacy receipts without hydrating ``_lib_*`` dicts."""
    validate_schema(schema)
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("agora.library:*",))
    for attr, table_name in _BACKFILL_TABLE_MAP:
        legacy_rows = lib_payload.get(attr) or {}
        if not legacy_rows:
            continue
        spec = TABLE_SPECS[table_name]
        for key, row in legacy_rows.items():
            upsert_row(conn, schema, spec, row, pk_override=key if spec.key_outside_row else None)
    for audit_row in lib_payload.get("_lib_audit") or []:
        insert_audit_row(conn, schema, audit_row)

    # Backfill both legacy receipt sets into shared trading_room_idempotency; fail closed on conflict.
    tbl = qtable(schema, "trading_room_idempotency")
    seen_incoming: Dict[str, Dict[str, Any]] = {}
    for incoming in (lib_payload.get("_lib_receipts") or {}, ws_payload.get("_idempotency_receipts") or {}):
        for rkey, rval in incoming.items():
            prev = seen_incoming.get(rkey)
            if prev is not None and canon_json(prev) != canon_json(rval):
                raise RuntimeError(f"legacy receipt backfill conflict for {rkey!r}; refusing to overwrite")
            seen_incoming[rkey] = rval

    for rkey, rval in seen_incoming.items():
        t, u, op, scope, idem = rkey.split("|", 4)
        existing = conn.execute(
            "SELECT request_sha256, response_status, response_etag, response_mode, response_body, "
            f"to_char(created_at AT TIME ZONE 'UTC', '{_TS_FMT}'), "
            f"to_char(expires_at AT TIME ZONE 'UTC', '{_TS_FMT}') "
            f"FROM {tbl} WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
            "AND resource_scope_id=%s AND idempotency_key=%s",
            (t, u, op, scope, idem),
        ).fetchone()
        if existing is not None:
            ex_sha, ex_status, ex_etag, ex_mode, ex_body, ex_created, ex_expires = existing
            if ex_mode == "immutable_refs":
                ex_body = load_receipt_payload(conn, schema, t, u, op, scope, idem)
            elif isinstance(ex_body, str):
                ex_body = json.loads(ex_body)
            ex_dict = {
                "request_sha256": str(ex_sha).strip(),
                "state": "completed",
                "response_status": int(ex_status),
                "response_etag": ex_etag,
                "response_body": ex_body,
                "created_at": ex_created,
                "expires_at": ex_expires,
            }
            if canon_json(ex_dict) != canon_json(rval):
                raise RuntimeError(f"legacy receipt backfill conflict for {rkey!r}; refusing to overwrite")
            continue
        ctx = IdempotencyContext(op, scope, idem, str(rval["request_sha256"]))
        save_receipt(
            conn, schema, t, u, ctx,
            status=int(rval["response_status"]),
            etag=rval.get("response_etag"),
            body=rval["response_body"],
            now=str(rval.get("created_at") or "2026-01-01T00:00:00Z"),
            created_at=rval.get("created_at"),
            expires_at=rval.get("expires_at"),
            check_quota=False,
        )

    # Convert legacy _lib_previews into canonical Workspace proposals in ws_payload["_workspace_proposals"].
    proposals = dict(ws_payload.get("_workspace_proposals") or {})
    workspaces = ws_payload.get("_workspaces") or {}
    for row in (lib_payload.get("_lib_previews") or {}).values():
        pid = row["preview_id"]
        ws_rec = workspaces.get(row.get("workspace_id") or "")
        ws = (ws_rec or {}).get("workspace") if isinstance(ws_rec, dict) else None
        proposals[pid] = build_preview_record(pid, row, workspace=ws)
    out = dict(ws_payload)
    out["_workspace_proposals"] = proposals
    out.pop("_idempotency_receipts", None)
    return out
