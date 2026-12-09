"""Normalized PostgreSQL persistence for Library state + shared idempotency receipts.

SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §2.2.  Replaces the single ``library-v1`` JSONB cell:

* :func:`run_migrations` applies ``migrations/*.sql`` idempotently (digest ledger, advisory lock).
* :class:`LibraryRelationalCodec` hydrates the mixin's ``_lib_*`` dicts from the normalized tables
  (scoped to one tenant when the caller names it) and, after the mutator returns, writes back only
  the rows that changed (row-level diff), inside the caller's transaction.

Every JSONB column holds one bounded record; no all-tenant document exists anywhere.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .library_models import json_bytes

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
LEDGER_TABLE = "trading_room_schema_migrations"
INLINE_RECEIPT_BODY_BYTES = 3_500  # 4 KiB logical receipt budget minus envelope; larger bodies use one payload artifact
RECEIPT_SHAPE_ID = "inline.v1"
RECEIPT_SERIALIZER = "json.v1"
_PK = "(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)"
_RECEIPT_UPSERT = ""  # key rewrites delete-then-insert so the response_mode CHECK always holds
_RECEIPT_UPSERT_REFS = ""
_SCHEMA_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TS_FMT = 'YYYY-MM-DD"T"HH24:MI:SS"Z"'


class MigrationDigestMismatch(RuntimeError):
    pass


def migration_files() -> List[Path]:
    return sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))


def migration_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_migrations(conn: Any, schema: str) -> List[str]:
    """Apply pending migrations; return the versions applied by this call. Idempotent and concurrency-safe."""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"Invalid Postgres schema name: {schema!r}")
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
    return applied


# ---------------------------------------------------------------------------
# table specs
# ---------------------------------------------------------------------------

class TableSpec:
    def __init__(
        self,
        attr: str,
        table: str,
        pk: Sequence[str],
        columns: Sequence[str],
        *,
        ts: Iterable[str] = (),
        arrays: Iterable[str] = (),
        jsonb: Iterable[str] = (),
        date: Iterable[str] = (),
        tenant_col: str = "tenant_id",
        key_outside_row: bool = False,
    ) -> None:
        self.key_outside_row = key_outside_row  # PK is the dict key; records do not carry it
        self.attr, self.table, self.pk, self.columns = attr, table, tuple(pk), tuple(columns)
        self.ts, self.arrays, self.jsonb, self.date = set(ts), set(arrays), set(jsonb), set(date)
        self.tenant_col = tenant_col


LIBRARY_TABLES: Tuple[TableSpec, ...] = (
    TableSpec(
        "_lib_assets", "library_assets", ("asset_id",),
        ("asset_id", "tenant_id", "owner_user_id", "asset_kind", "visibility", "status", "title", "description",
         "categories", "tags", "current_draft_revision_id", "latest_release_id", "latest_release_number",
         "sensitivity", "can_export", "origin_type", "origin_ref", "attribution_verified", "metadata_bytes",
         "etag", "created_at", "updated_at", "deleted_at"),
        ts=("created_at", "updated_at", "deleted_at"), arrays=("categories", "tags"),
    ),
    TableSpec(
        "_lib_revisions", "library_asset_revisions", ("revision_id",),
        ("revision_id", "asset_id", "tenant_id", "owner_user_id", "revision_number", "revision_kind",
         "canonical_schema_id", "canonical_payload", "content_sha256", "dependency_lock", "parameter_slots",
         "required_sources", "sensitivity", "can_export", "payload_bytes", "created_at", "prunable_after"),
        ts=("created_at", "prunable_after"), arrays=("required_sources",),
        jsonb=("canonical_payload", "dependency_lock", "parameter_slots"),
    ),
    TableSpec(
        "_lib_releases", "library_releases", ("release_id",),
        ("release_id", "asset_id", "tenant_id", "publisher_user_id", "release_number", "release_version",
         "compatibility_class", "revision_id", "content_sha256", "dependency_lock", "publication_state",
         "visibility", "listing_title", "listing_summary", "categories", "tags", "thumbnail_ref",
         "replacement_release_id", "deprecation_reason", "revocation_reason", "revoked_at", "revoked_by",
         "unlisted_at", "listing_bytes", "published_at", "updated_at", "retired_prunable_after"),
        ts=("revoked_at", "unlisted_at", "published_at", "updated_at", "retired_prunable_after"),
        arrays=("categories", "tags"), jsonb=("dependency_lock",),
    ),
    TableSpec(
        "_lib_grants", "library_access_grants", ("grant_id",),
        ("grant_id", "asset_id", "tenant_id", "principal_type", "principal_id", "permission",
         "granted_by_user_id", "created_at", "revoked_at"),
        ts=("created_at", "revoked_at"),
    ),
    TableSpec(
        "_lib_collections", "library_collections", ("collection_entry_id",),
        ("collection_entry_id", "tenant_id", "user_id", "asset_id", "pinned_release_id", "folder_name",
         "personal_tags", "follow_updates", "record_bytes", "created_at", "updated_at"),
        ts=("created_at", "updated_at"), arrays=("personal_tags",),
    ),
    TableSpec(
        "_lib_installations", "library_installations", ("installation_id",),
        ("installation_id", "tenant_id", "recipient_user_id", "workspace_id", "workspace_version_id", "asset_id",
         "release_id", "installed_revision_id", "asset_kind", "pinned_release_number", "pinned_release_version",
         "dependency_lock", "recipient_bindings", "installed_view_ids", "installed_widget_ids", "status",
         "previous_installation_id", "source_proposal_id", "record_bytes", "installed_at", "updated_at",
         "uninstalled_at"),
        ts=("installed_at", "updated_at", "uninstalled_at"),
        arrays=("installed_view_ids", "installed_widget_ids"), jsonb=("dependency_lock", "recipient_bindings"),
    ),
    TableSpec(
        "_lib_search", "library_search_index", ("search_row_id",),
        ("search_row_id", "tenant_id", "entry_kind", "owner_scope_user_id", "asset_id", "release_id", "visibility",
         "asset_kind", "renderer_modes", "required_data_sources", "publisher_user_id", "categories", "tags",
         "compatibility_status", "projection_json", "updated_at"),
        ts=("updated_at",), arrays=("renderer_modes", "required_data_sources", "categories", "tags"),
        jsonb=("projection_json",),
    ),
    TableSpec(
        "_lib_quota", "library_quota_usage", ("scope_key",),
        ("scope_key", "tenant_id", "user_id", "utc_day", "daily_mutations_count", "daily_payload_writes_count"),
        date=("utc_day",), key_outside_row=True,
    ),
)
_SPEC_BY_ATTR = {s.attr: s for s in LIBRARY_TABLES}

AUDIT_COLUMNS = (
    "audit_id", "tenant_id", "actor_user_id", "correlation_id", "operation_id", "operation_type", "asset_id",
    "release_id", "revision_id", "installation_id", "workspace_id", "workspace_version_id", "outcome",
    "error_category", "metadata_bytes_delta", "payload_bytes_delta", "summary_json", "created_at", "expires_at",
)

# Child -> parent delete order (children first); inserts/updates run parents first.
_DELETE_ORDER = ("_lib_search", "_lib_installations", "_lib_collections", "_lib_grants", "_lib_releases",
                 "_lib_revisions", "_lib_assets", "_lib_quota")
_WRITE_ORDER = ("_lib_assets", "_lib_revisions", "_lib_releases", "_lib_grants", "_lib_collections",
                "_lib_installations", "_lib_search", "_lib_quota")


def _q(schema: str, table: str) -> str:
    return f'"{schema}"."{table}"'


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _parse_ts(value: Any) -> Any:
    if value is None or value == "":
        return None
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _search_text(row: Dict[str, Any]) -> str:
    return str(row.get("search_text") or "")


class LibraryRelationalCodec:
    """Hydrate/persist the mixin's ``_lib_*`` state from the normalized tables, row-diff on write."""

    def __init__(self, schema: str) -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"Invalid Postgres schema name: {schema!r}")
        self.schema = schema
        self._loaded: Dict[str, Dict[Tuple, str]] = {}
        self._loaded_audit: set = set()
        self._loaded_receipts: Dict[str, str] = {}

    # ---- locking --------------------------------------------------------

    def lock_tenant(self, conn: Any, tenant_id: Optional[str]) -> None:
        """Serialize Library writers of one tenant (global when tenant is unknown, e.g. cleanup)."""
        if tenant_id is None:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("agora.library:*",))
            return
        conn.execute("SELECT pg_advisory_xact_lock_shared(hashtext(%s))", ("agora.library:*",))
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"agora.library:t:{tenant_id}",))

    # ---- load -----------------------------------------------------------

    def load(self, conn: Any, store: Any, tenant_id: Optional[str], *, receipts_user: Optional[str] = None,
             with_library: bool = True, with_receipts: bool = False) -> None:
        self._loaded = {}
        self._loaded_audit = set()
        self._loaded_receipts = {}
        if with_library:
            for spec in LIBRARY_TABLES:
                rows = self._select(conn, spec, tenant_id)
                data: Dict[str, Dict[str, Any]] = {}
                snap: Dict[Tuple, str] = {}
                for row in rows:
                    key = row[spec.pk[0]]
                    if spec.key_outside_row:
                        del row[spec.pk[0]]
                    data[key] = row
                    snap[(key,)] = _canon(row)
                setattr(store, spec.attr, data)
                self._loaded[spec.attr] = snap
            audit = self._select_audit(conn, tenant_id)
            store._lib_audit = audit
            self._loaded_audit = {a["audit_id"] for a in audit}
        if with_receipts:
            self._load_receipts(conn, store, tenant_id)

    def _where(self, spec_tenant_col: str, tenant_id: Optional[str], extra_or: str = "") -> Tuple[str, List[Any]]:
        if tenant_id is None:
            return "", []
        return f" WHERE {spec_tenant_col} = %s{extra_or}", [tenant_id]

    def _select(self, conn: Any, spec: TableSpec, tenant_id: Optional[str]) -> List[Dict[str, Any]]:
        sel = []
        for c in spec.columns:
            if c in spec.ts:
                sel.append(f"to_char({c} AT TIME ZONE 'UTC', '{_TS_FMT}') AS {c}")
            elif c in spec.date:
                sel.append(f"to_char({c}, 'YYYY-MM-DD') AS {c}")
            else:
                sel.append(c)
        sel.append("extra")
        where, params = self._where(spec.tenant_col, tenant_id)
        cur = conn.execute(f"SELECT {', '.join(sel)} FROM {_q(self.schema, spec.table)}{where}", params)
        names = [d.name for d in cur.description]
        out: List[Dict[str, Any]] = []
        for rec in cur.fetchall():
            raw = dict(zip(names, rec))
            extra = raw.pop("extra") or {}
            if isinstance(extra, str):
                extra = json.loads(extra)
            row: Dict[str, Any] = {}
            for c in spec.columns:
                v = raw[c]
                if c in spec.arrays and v is not None:
                    v = list(v)
                if c in spec.jsonb and isinstance(v, str):
                    v = json.loads(v)
                row[c] = v
            row.update(extra)
            out.append(row)
        return out

    def _select_audit(self, conn: Any, tenant_id: Optional[str]) -> List[Dict[str, Any]]:
        sel = []
        for c in AUDIT_COLUMNS:
            sel.append(f"to_char({c} AT TIME ZONE 'UTC', '{_TS_FMT}') AS {c}" if c in ("created_at", "expires_at") else c)
        where, params = self._where("tenant_id", tenant_id)
        cur = conn.execute(
            f"SELECT {', '.join(sel)} FROM {_q(self.schema, 'library_audit_events')}{where} ORDER BY created_at, audit_id",
            params,
        )
        names = [d.name for d in cur.description]
        out = []
        for rec in cur.fetchall():
            row = dict(zip(names, rec))
            if isinstance(row.get("summary_json"), str):
                row["summary_json"] = json.loads(row["summary_json"])
            out.append(row)
        return out

    # ---- receipts (shared Workspace + Library idempotency table) --------

    def _load_receipts(self, conn: Any, store: Any, tenant_id: Optional[str]) -> None:
        where, params = self._where("tenant_id", tenant_id)
        cur = conn.execute(
            "SELECT tenant_id, user_id, operation_id, resource_scope_id, idempotency_key, request_sha256, "
            "response_status, response_etag, response_body, response_mode, response_bytes, "
            f"to_char(created_at AT TIME ZONE 'UTC', '{_TS_FMT}'), to_char(expires_at AT TIME ZONE 'UTC', '{_TS_FMT}') "
            f"FROM {_q(self.schema, 'trading_room_idempotency')}{where}",
            params,
        )
        receipts: Dict[str, Dict[str, Any]] = {}
        for (t, u, op, scope, key, sha, status, etag, body, mode, nbytes, created, expires) in cur.fetchall():
            if isinstance(body, str):
                body = json.loads(body)
            if mode == "immutable_refs":
                # Exact immutable payload is resolved lazily on replay; hydration never pulls up to 256 KiB per receipt.
                body = {"__lazy_receipt_payload__": True, "payload_bytes": int(nbytes)}
            receipts["|".join((t, u, op, scope, key))] = {
                "request_sha256": sha.strip(), "state": "completed", "response_status": status,
                "response_etag": etag, "response_body": body, "created_at": created, "expires_at": expires,
            }
        store._idempotency_receipts = receipts
        store._lib_receipts = copy.deepcopy(receipts)
        self._loaded_receipts = {k: _canon(v) for k, v in receipts.items()}

    def load_receipt_payload(self, conn: Any, receipt_key: str) -> Dict[str, Any]:
        """Resolve one receipt's immutable exact response; integrity failure is never a reason to re-execute."""
        t, u, op, scope, idem = receipt_key.split("|", 4)
        row = conn.execute(
            "SELECT p.payload, p.payload_sha256, p.payload_bytes "
            f"FROM {_q(self.schema, 'trading_room_idempotency')} r JOIN "
            f"{_q(self.schema, 'trading_room_idempotency_payloads')} p ON "
            "(p.tenant_id, p.user_id, p.payload_sha256, p.response_shape_id, p.serializer_version) = "
            "(r.tenant_id, r.user_id, r.replay_payload_sha256, r.replay_payload_shape_id, "
            "r.replay_payload_serializer_version) "
            "WHERE r.tenant_id=%s AND r.user_id=%s AND r.operation_id=%s AND r.resource_scope_id=%s "
            "AND r.idempotency_key=%s", (t, u, op, scope, idem)).fetchone()
        if row is None:
            raise RuntimeError(f"immutable replay payload missing for receipt {receipt_key!r}")
        raw = bytes(row[0])
        if hashlib.sha256(raw).hexdigest() != str(row[1]).strip() or len(raw) != int(row[2]):
            raise RuntimeError(f"immutable replay payload integrity failure for receipt {receipt_key!r}")
        return json.loads(raw.decode("utf-8"))

    def _save_receipts(self, conn: Any, store: Any) -> None:
        from psycopg.types.json import Jsonb  # type: ignore[import]

        after: Dict[str, Dict[str, Any]] = {}
        for key in set(store._lib_receipts) | set(store._idempotency_receipts):
            a = store._lib_receipts.get(key)
            b = store._idempotency_receipts.get(key)
            base = self._loaded_receipts.get(key)
            # The two tables mirror each other; whichever differs from the loaded snapshot is the fresh write.
            if a is not None and (b is None or _canon(a) != base):
                after[key] = a
            else:
                after[key] = b
        new_keys = {k for k in after if self._loaded_receipts.get(k) != _canon(after[k])}
        gone = set(self._loaded_receipts) - set(after)
        tbl = _q(self.schema, "trading_room_idempotency")
        ptbl = _q(self.schema, "trading_room_idempotency_payloads")
        for key in gone:
            t, u, op, scope, idem = key.split("|", 4)
            conn.execute(
                f"DELETE FROM {tbl} WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
                "AND resource_scope_id=%s AND idempotency_key=%s", (t, u, op, scope, idem))
        if gone:
            # unreferenced immutable payloads go after their last receipt (bounded cleanup, never orphaned)
            conn.execute(
                f"DELETE FROM {ptbl} p WHERE NOT EXISTS (SELECT 1 FROM {tbl} r WHERE "
                "(r.tenant_id, r.user_id, r.replay_payload_sha256, r.replay_payload_shape_id, "
                "r.replay_payload_serializer_version) = "
                "(p.tenant_id, p.user_id, p.payload_sha256, p.response_shape_id, p.serializer_version))")
        for key in sorted(new_keys):
            t, u, op, scope, idem = key.split("|", 4)
            r = after[key]
            body = r["response_body"]
            if isinstance(body, dict) and body.get("__lazy_receipt_payload__"):
                continue  # untouched immutable receipt re-saved verbatim is never rewritten
            raw = _canon(body).encode("utf-8")
            body_sha = hashlib.sha256(raw).hexdigest()
            inline = len(raw) <= INLINE_RECEIPT_BODY_BYTES
            common = (t, u, op, scope, idem, r["request_sha256"], r["response_status"], r.get("response_etag"))
            conn.execute(
                f"DELETE FROM {tbl} WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
                "AND resource_scope_id=%s AND idempotency_key=%s", (t, u, op, scope, idem))
            if inline:
                conn.execute(
                    f"INSERT INTO {tbl} (tenant_id, user_id, operation_id, resource_scope_id, idempotency_key, "
                    "request_sha256, state, response_status, response_etag, response_mode, response_body, "
                    "response_sha256, response_bytes, response_shape_id, serializer_version, receipt_bytes, "
                    "created_at, expires_at) VALUES (%s,%s,%s,%s,%s,%s,'completed',%s,%s,'inline',%s,%s,%s,"
                    "'inline.v1','json.v1',%s,%s,%s) " + _RECEIPT_UPSERT,
                    (*common, Jsonb(body), body_sha, len(raw), min(4096, len(raw) + 256),
                     _parse_ts(r["created_at"]), _parse_ts(r["expires_at"])))
            else:
                # Exact immutable payload artifact (<= 256 KiB, same UoW). No truncation stub.
                conn.execute(
                    f"INSERT INTO {ptbl} (tenant_id, user_id, payload_sha256, response_shape_id, "
                    "serializer_version, payload, payload_bytes) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT DO NOTHING", (t, u, body_sha, RECEIPT_SHAPE_ID, RECEIPT_SERIALIZER, raw, len(raw)))
                descriptor = {
                    "descriptor_version": "agora.idempotency-replay.v1", "response_shape_id": "inline.v1",
                    "serializer_version": "json.v1", "body_sha256": body_sha, "body_bytes": len(raw),
                    "refs": [{"kind": "receipt_payload", "sha256": body_sha, "payload_bytes": len(raw)}],
                }
                conn.execute(
                    f"INSERT INTO {tbl} (tenant_id, user_id, operation_id, resource_scope_id, idempotency_key, "
                    "request_sha256, state, response_status, response_etag, response_mode, replay_descriptor, "
                    "response_sha256, response_bytes, response_shape_id, serializer_version, "
                    "replay_payload_sha256, replay_payload_shape_id, replay_payload_serializer_version, "
                    "receipt_bytes, created_at, expires_at) VALUES (%s,%s,%s,%s,%s,%s,'completed',%s,%s,"
                    "'immutable_refs',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    + _RECEIPT_UPSERT_REFS,
                    (*common, Jsonb(descriptor), body_sha, len(raw), RECEIPT_SHAPE_ID, RECEIPT_SERIALIZER, body_sha,
                     RECEIPT_SHAPE_ID, RECEIPT_SERIALIZER,
                     min(4096, len(_canon(descriptor)) + 256), _parse_ts(r["created_at"]),
                     _parse_ts(r["expires_at"])))

    # ---- save -----------------------------------------------------------

    def _params(self, spec: TableSpec, row: Dict[str, Any], key: str) -> Tuple[List[Any], Dict[str, Any]]:
        from psycopg.types.json import Jsonb  # type: ignore[import]

        if spec.key_outside_row:
            row = {**row, spec.pk[0]: key}
        vals: List[Any] = []
        for c in spec.columns:
            v = row.get(c)
            if c in spec.ts:
                v = _parse_ts(v)
            elif c in spec.date:
                v = str(v)[:10] if v else None
            elif c in spec.jsonb and v is not None:
                v = Jsonb(v)
            elif c in spec.arrays and v is None:
                v = []
            elif v is None and c.endswith("_count"):
                v = 0
            vals.append(v)
        extra = {k: v for k, v in row.items() if k not in spec.columns}
        return vals, extra

    def save(self, conn: Any, store: Any, *, with_library: bool = True, with_receipts: bool = False) -> None:
        from psycopg.types.json import Jsonb  # type: ignore[import]

        if with_library:
            order_del = [_SPEC_BY_ATTR[a] for a in _DELETE_ORDER]
            order_wr = [_SPEC_BY_ATTR[a] for a in _WRITE_ORDER]
            current: Dict[str, Dict[str, Dict[str, Any]]] = {s.attr: getattr(store, s.attr) for s in LIBRARY_TABLES}
            for spec in order_del:
                snap = self._loaded.get(spec.attr, {})
                gone = [k for (k,) in snap if k not in current[spec.attr]]
                for key in gone:
                    where = " AND ".join(f"{c} = %s" for c in spec.pk)
                    conn.execute(f"DELETE FROM {_q(self.schema, spec.table)} WHERE {where}", (key,))
            for spec in order_wr:
                snap = self._loaded.get(spec.attr, {})
                cols = list(spec.columns)
                for key, row in current[spec.attr].items():
                    if snap.get((key,)) == _canon(row):
                        continue
                    vals, extra = self._params(spec, row, key)
                    ph = ["%s"] * len(cols)
                    names = list(cols)
                    if spec.attr == "_lib_search":
                        names.append("search_vector")
                        ph.append("to_tsvector('simple', %s)")
                        vals.append(_search_text(row))
                        extra["search_text"] = _search_text(row)
                    names.append("extra")
                    ph.append("%s")
                    vals.append(Jsonb(extra))
                    updates = ", ".join(f"{n} = EXCLUDED.{n}" for n in names if n not in spec.pk)
                    conn.execute(
                        f"INSERT INTO {_q(self.schema, spec.table)} ({', '.join(names)}) VALUES ({', '.join(ph)}) "
                        f"ON CONFLICT ({', '.join(spec.pk)}) DO UPDATE SET {updates}", vals)
            self._save_audit(conn, store)
        if with_receipts:
            self._save_receipts(conn, store)

    def _save_audit(self, conn: Any, store: Any) -> None:
        from psycopg.types.json import Jsonb  # type: ignore[import]

        tbl = _q(self.schema, "library_audit_events")
        current = {a["audit_id"]: a for a in store._lib_audit}
        for gone in self._loaded_audit - set(current):
            conn.execute(f"DELETE FROM {tbl} WHERE audit_id = %s", (gone,))
        for aid, row in current.items():
            if aid in self._loaded_audit:
                continue
            vals = []
            for c in AUDIT_COLUMNS:
                v = row.get(c)
                if c in ("created_at", "expires_at"):
                    v = _parse_ts(v)
                elif c == "summary_json":
                    v = Jsonb(v or {})
                vals.append(v)
            conn.execute(
                f"INSERT INTO {tbl} ({', '.join(AUDIT_COLUMNS)}) VALUES ({', '.join(['%s'] * len(AUDIT_COLUMNS))})",
                vals)
