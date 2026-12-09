"""Library repositories with SQL-level ACL, filtering, sorting and keyset pagination.

SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §1.1/§2.2: ``PostgresLibraryRepository`` reads the normalized ``library_*``
tables through the request's unit-of-work connection.  Tenant/user access predicates run **inside the query**
before pagination, counting and projection, so no all-tenant row set is ever hydrated into Python.
``MemoryLibraryRepository`` is the test double with identical semantics over the in-memory state.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

from .library_models import validation
from .transaction import current_uow

SEARCH_SCOPES = ("mine", "collection", "shared", "tenant", "all")
MAX_PAGE_SIZE = 50
_SCHEMA_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")


@dataclass(frozen=True)
class AuthenticatedScope:
    tenant_id: str
    user_id: str
    roles: Tuple[str, ...] = ()
    groups: Tuple[str, ...] = ()


@dataclass(frozen=True)
class LibrarySearchQuery:
    scope: str = "all"
    q: str = ""
    kind: Optional[str] = None
    renderer: Optional[str] = None
    data_source: Optional[str] = None
    compatibility: Optional[str] = None
    publisher: Optional[str] = None
    category: Optional[str] = None
    tag: Optional[str] = None
    limit: int = 20
    cursor: Optional[str] = None


@dataclass
class LibrarySearchPage:
    items: List[Dict[str, Any]] = field(default_factory=list)
    total: int = 0
    next_cursor: Optional[str] = None


class LibraryRepository(Protocol):
    def search(self, scope: AuthenticatedScope, query: LibrarySearchQuery) -> LibrarySearchPage: ...


def _normalize(query: LibrarySearchQuery) -> LibrarySearchQuery:
    if query.scope not in SEARCH_SCOPES:
        raise validation("library_search_scope_invalid", "scope must be mine|collection|shared|tenant|all")
    limit = max(1, min(int(query.limit or 20), MAX_PAGE_SIZE))
    return LibrarySearchQuery(**{**query.__dict__, "limit": limit})


def encode_cursor(updated_at: str, row_id: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([updated_at, row_id]).encode()).decode()


def decode_cursor(cursor: Optional[str]) -> Optional[Tuple[str, str]]:
    if not cursor:
        return None
    try:
        ts, rid = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return str(ts), str(rid)
    except Exception:
        raise validation("library_cursor_invalid", "cursor is invalid")


def _tokens(q: str) -> List[str]:
    return str(q or "").lower().split()


class PostgresLibraryRepository:
    """Normalized, request-scoped Library reads. Never commits; joins the ambient unit of work."""

    def __init__(self, schema: str, connect: Any = None) -> None:
        if not schema or any(c not in _SCHEMA_CHARS for c in schema) or schema[0].isdigit():
            raise ValueError(f"Invalid Postgres schema name: {schema!r}")
        self.schema = schema
        self._connect = connect

    def _t(self, table: str) -> str:
        return f'"{self.schema}"."{table}"'

    def _grant_exists(self, asset_col: str) -> str:
        return (
            f"EXISTS (SELECT 1 FROM {self._t('library_access_grants')} g WHERE g.asset_id = {asset_col} "
            "AND g.tenant_id = %(tenant)s AND g.revoked_at IS NULL AND ("
            "(g.principal_type = 'user' AND g.principal_id = %(user)s) OR "
            "(g.principal_type = 'role' AND g.principal_id = ANY(%(roles)s)) OR "
            "(g.principal_type = 'group' AND g.principal_id = ANY(%(groups)s))))"
        )

    def _asset_readable(self, asset_col: str) -> str:
        return (
            f"EXISTS (SELECT 1 FROM {self._t('library_assets')} a WHERE a.asset_id = {asset_col} "
            "AND a.tenant_id = %(tenant)s AND a.status <> 'deleted_tombstone' AND ("
            "a.owner_user_id = %(user)s OR EXISTS (SELECT 1 FROM "
            f"{self._t('library_releases')} r WHERE r.asset_id = a.asset_id AND r.tenant_id = %(tenant)s AND ("
            "r.publisher_user_id = %(user)s OR (r.publication_state IN ('published', 'deprecated') AND ("
            f"r.visibility = 'tenant_published' OR {self._grant_exists('r.asset_id')}))))))"
        )

    def _where(self, scope: AuthenticatedScope, q: LibrarySearchQuery) -> Tuple[str, Dict[str, Any]]:
        params: Dict[str, Any] = {
            "tenant": scope.tenant_id, "user": scope.user_id,
            "roles": list(scope.roles), "groups": list(scope.groups),
        }
        acl = (
            "((s.owner_scope_user_id IS NOT NULL AND s.owner_scope_user_id = %(user)s AND "
            f"(s.entry_kind <> 'collection_entry' OR {self._asset_readable('s.asset_id')})) OR "
            "(s.owner_scope_user_id IS NULL AND (s.visibility = 'tenant_published' OR "
            f"s.publisher_user_id = %(user)s OR {self._grant_exists('s.asset_id')})))"
        )
        clauses = ["s.tenant_id = %(tenant)s", acl]
        if q.scope == "mine":
            clauses.append("(s.entry_kind = 'private_asset' OR s.publisher_user_id = %(user)s)")
        elif q.scope == "collection":
            clauses.append("s.entry_kind = 'collection_entry'")
        elif q.scope == "shared":
            clauses.append("(s.entry_kind = 'shared_release' AND s.visibility = 'shared')")
        elif q.scope == "tenant":
            clauses.append("(s.entry_kind = 'shared_release' AND s.visibility = 'tenant_published')")
        else:
            clauses.append("s.entry_kind <> 'collection_entry'")
        for col, val, key in (("asset_kind", q.kind, "kind"), ("compatibility_status", q.compatibility, "compat"),
                              ("publisher_user_id", q.publisher, "publisher")):
            if val:
                clauses.append(f"s.{col} = %({key})s")
                params[key] = val
        for col, val, key in (("renderer_modes", q.renderer, "renderer"),
                              ("required_data_sources", q.data_source, "dsrc"),
                              ("categories", q.category, "category"), ("tags", q.tag, "tag")):
            if val:
                clauses.append(f"%({key})s = ANY(s.{col})")
                params[key] = val
        for i, tok in enumerate(_tokens(q.q)):
            clauses.append(f"strpos(coalesce(s.extra->>'search_text', ''), %(tok{i})s) > 0")
            params[f"tok{i}"] = tok
        return " AND ".join(clauses), params

    def search(self, scope: AuthenticatedScope, query: LibrarySearchQuery) -> LibrarySearchPage:
        q = _normalize(query)
        cursor = decode_cursor(q.cursor)
        where, params = self._where(scope, q)
        tbl = self._t("library_search_index")
        total_sql = f"SELECT count(*) FROM {tbl} s WHERE {where}"
        page_where = where
        if cursor:
            page_where += " AND (s.updated_at, s.search_row_id) < (%(cur_ts)s::timestamptz, %(cur_id)s)"
            params = {**params, "cur_ts": cursor[0], "cur_id": cursor[1]}
        page_sql = (
            "SELECT s.projection_json, to_char(s.updated_at AT TIME ZONE 'UTC', "
            "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'), s.search_row_id "
            f"FROM {tbl} s WHERE {page_where} ORDER BY s.updated_at DESC, s.search_row_id DESC LIMIT %(lim)s"
        )
        uow = current_uow()
        if uow is not None:
            return self._run(uow.connection, total_sql, page_sql, params, q.limit)
        if self._connect is None:
            raise RuntimeError("PostgresLibraryRepository needs an ambient unit of work or a connect callable")
        with self._connect() as conn:
            return self._run(conn, total_sql, page_sql, params, q.limit)

    @staticmethod
    def _run(conn: Any, total_sql: str, page_sql: str, params: Dict[str, Any], limit: int) -> LibrarySearchPage:
        total_params = {k: v for k, v in params.items() if k not in ("cur_ts", "cur_id")}
        total = int(conn.execute(total_sql, total_params).fetchone()[0])  # counted AFTER the access predicate
        rows = conn.execute(page_sql, {**params, "lim": limit + 1}).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = []
        for projection, _ts, _rid in rows:
            items.append(json.loads(projection) if isinstance(projection, str) else projection)
        nxt = encode_cursor(rows[-1][1], rows[-1][2]) if has_more and rows else None
        return LibrarySearchPage(items=items, total=total, next_cursor=nxt)


class MemoryLibraryRepository:
    """Test double over a memory store's ``_lib_*`` dicts; same predicate/order/cursor semantics as Postgres."""

    def __init__(self, state: Any) -> None:
        self.state = state

    @staticmethod
    def _iso(value: str) -> str:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def _grant(self, asset_id: str, sc: AuthenticatedScope) -> bool:
        principals = {("user", sc.user_id)} | {("role", r) for r in sc.roles} | {("group", g) for g in sc.groups}
        return any(
            g["asset_id"] == asset_id and g["tenant_id"] == sc.tenant_id and not g.get("revoked_at")
            and (g["principal_type"], g["principal_id"]) in principals
            for g in self.state._lib_grants.values()
        )

    def _asset_readable(self, asset_id: str, sc: AuthenticatedScope) -> bool:
        a = self.state._lib_assets.get(asset_id)
        if not a or a["tenant_id"] != sc.tenant_id or a["status"] == "deleted_tombstone":
            return False
        if a["owner_user_id"] == sc.user_id:
            return True
        for r in self.state._lib_releases.values():
            if r["asset_id"] != asset_id or r["tenant_id"] != sc.tenant_id:
                continue
            if r["publisher_user_id"] == sc.user_id:
                return True
            if r["publication_state"] in ("published", "deprecated") and (
                r["visibility"] == "tenant_published" or self._grant(r["asset_id"], sc)
            ):
                return True
        return False

    def _visible(self, row: Dict[str, Any], sc: AuthenticatedScope) -> bool:
        if row["tenant_id"] != sc.tenant_id:
            return False
        if row.get("owner_scope_user_id") is not None:
            if row["owner_scope_user_id"] != sc.user_id:
                return False
            return row["entry_kind"] != "collection_entry" or self._asset_readable(row["asset_id"], sc)
        return (row["visibility"] == "tenant_published" or row["publisher_user_id"] == sc.user_id
                or self._grant(row["asset_id"], sc))

    def search(self, scope: AuthenticatedScope, query: LibrarySearchQuery) -> LibrarySearchPage:
        q = _normalize(query)
        cursor = decode_cursor(q.cursor)
        toks = _tokens(q.q)
        rows: List[Tuple[str, str, Dict[str, Any]]] = []
        for row in self.state._lib_search.values():
            if not self._visible(row, scope):
                continue
            kind = row["entry_kind"]
            if q.scope == "mine" and not (kind == "private_asset" or row["publisher_user_id"] == scope.user_id):
                continue
            if q.scope == "collection" and kind != "collection_entry":
                continue
            if q.scope == "shared" and not (kind == "shared_release" and row["visibility"] == "shared"):
                continue
            if q.scope == "tenant" and not (kind == "shared_release" and row["visibility"] == "tenant_published"):
                continue
            if q.scope == "all" and kind == "collection_entry":
                continue
            if q.kind and row["asset_kind"] != q.kind:
                continue
            if q.compatibility and row["compatibility_status"] != q.compatibility:
                continue
            if q.publisher and row["publisher_user_id"] != q.publisher:
                continue
            if q.renderer and q.renderer not in row["renderer_modes"]:
                continue
            if q.data_source and q.data_source not in row["required_data_sources"]:
                continue
            if q.category and q.category not in row["categories"]:
                continue
            if q.tag and q.tag not in row["tags"]:
                continue
            text = str(row.get("search_text") or "")
            if any(t not in text for t in toks):
                continue
            rows.append((self._iso(row["updated_at"]), row["search_row_id"], row))
        rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
        total = len(rows)
        if cursor:
            cur = (self._iso(cursor[0]), cursor[1])
            rows = [r for r in rows if (r[0], r[1]) < cur]
        page = rows[: q.limit]
        nxt = encode_cursor(page[-1][0], page[-1][1]) if len(rows) > q.limit and page else None
        return LibrarySearchPage(items=[r[2]["projection_json"] for r in page], total=total, next_cursor=nxt)
