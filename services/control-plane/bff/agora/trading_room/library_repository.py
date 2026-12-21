"""Library repositories with row-selective SQL CRUD, ACL, filtering, sorting, and keyset pagination.

SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §1.1 / §1.5 / §2.2:

* :class:`PostgresLibraryRepository` executes targeted SQL directly against the normalized
  ``agora.library_*`` and ``agora.trading_room_idempotency[_payloads]`` tables through the ambient
  :class:`UnitOfWork` connection.  It never hydrates whole-tenant ``_lib_*`` dicts and never commits
  the caller's transaction.
* :class:`MemoryLibraryRepository` is the in-memory test double with identical semantics and lock /
  rollback parity over a :class:`TradingRoomStore`.
"""
from __future__ import annotations

import base64
import copy
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Protocol, Sequence, Set, Tuple

from . import library_budgets as B
from .library_models import (
    AtomicCommitResult,
    IdempotencyContext,
    LibraryError,
    json_bytes,
    quota_error,
    validation,
)
from .library_pg import (
    AUDIT_COLUMNS,
    TABLE_SPECS,
    count_user_receipts,
    get_receipt,
    insert_audit_row,
    norm_ts,
    parse_ts,
    purge_expired_receipts,
    qtable,
    receipt_storage_plan,
    row_from_record,
    save_receipt,
    search_query_tsquery,
    tenant_receipt_bytes,
    upsert_row,
    user_receipt_bytes,
    validate_schema,
)
from .transaction import current_uow

SEARCH_SCOPES = ("mine", "collection", "shared", "tenant", "all")
MAX_PAGE_SIZE = 50
_TS_FMT = 'YYYY-MM-DD"T"HH24:MI:SS"Z"'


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


def projection_bytes(projection: Dict[str, Any]) -> int:
    """Match octet_length(projection_json::text) for our string/list/null JSONB fields."""
    return len(json.dumps(projection, ensure_ascii=False).encode("utf-8"))


@dataclass
class SearchChanges:
    """One per admitted operation, shared across all its writes inside the UoW."""

    rows: int = 0
    size: int = 0

    def charge(self, size: int, *, deleting: bool = False) -> None:
        # Old projections may exceed 2 KiB with JSONB spacing. Always allow
        # their removal within the aggregate budget, especially on revoke.
        if ((not deleting and size > B.LIBRARY_MAX_SEARCH_ROW_BYTES)
                or self.rows + 1 > B.LIBRARY_MAX_SEARCH_ROW_CHANGES_PER_MUTATION
                or self.size + size > B.LIBRARY_MAX_SEARCH_BYTES_PER_MUTATION):
            raise quota_error("library_quota_reached", "Library search projection budget exceeded")
        self.rows += 1
        self.size += size

    def admit_put(self, old: Optional[Dict[str, Any]], new: Dict[str, Any]) -> bool:
        # A timestamp-only refresh would churn the GIN and reorder keyset pages.
        if old is not None and {**old, "updated_at": new["updated_at"]} == new:
            return False
        self.charge(projection_bytes(new["projection_json"]))
        return True


class LibraryRepository(Protocol):
    # ---- idempotency / locks ----
    def lock_idempotency(
        self, tenant_id: str, user_id: str, operation_id: str, resource_scope_id: str, idempotency_key: str
    ) -> None: ...

    def idempotency_replay(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], now: str
    ) -> Optional[AtomicCommitResult]: ...

    def record_receipt(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], *, status: int,
        etag: Optional[str], body: Dict[str, Any], ref: Dict[str, Any], now: str,
    ) -> None: ...

    # ---- quota / cleanup ----
    def lock_quota_rows(
        self, tenant_id: str, user_id: str, *, now: str
    ) -> None: ...

    def admit_mutation(
        self, tenant_id: str, user_id: str, *, now: str, payload_write: bool, metadata_bytes: int
    ) -> None: ...

    def admit_payload_write(
        self, tenant_id: str, user_id: str, *, now: str
    ) -> None: ...

    def admit_payload_bytes(
        self, tenant_id: str, user_id: str, add_bytes: int, *, now: str, replacing_bytes: int = 0
    ) -> None: ...

    def receipt_storage_plan(
        self, tenant_id: str, user_id: str, body: Dict[str, Any], *, now: str
    ) -> Tuple[int, bool]: ...

    def quota_snapshot(self, tenant_id: str, user_id: str, now: str) -> Dict[str, Any]: ...

    def prune(
        self, now: str, *, tenant_id: Optional[str] = None, user_id: Optional[str] = None,
        active_preview_installation_ids: Iterable[str] = (),
    ) -> Dict[str, int]: ...

    # ---- assets ----
    def get_asset(self, asset_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]: ...
    def put_asset(self, asset: Dict[str, Any]) -> None: ...
    def delete_asset(self, asset_id: str) -> None: ...
    def count_user_assets(self, tenant_id: str, user_id: str) -> int: ...

    # ---- revisions ----
    def get_revision(self, revision_id: str) -> Optional[Dict[str, Any]]: ...
    def list_revisions_for_asset(self, asset_id: str) -> List[Dict[str, Any]]: ...
    def put_revision(self, rev: Dict[str, Any]) -> None: ...
    def delete_revision(self, revision_id: str) -> None: ...
    def referenced_revision_ids(self, *, asset_id: Optional[str] = None) -> Set[str]: ...

    # ---- releases ----
    def get_release(self, release_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]: ...
    def list_releases_for_asset(self, asset_id: str) -> List[Dict[str, Any]]: ...
    def put_release(self, rel: Dict[str, Any]) -> None: ...
    def count_tenant_releases(self, tenant_id: str) -> int: ...

    # ---- grants ----
    def get_grant(self, grant_id: str) -> Optional[Dict[str, Any]]: ...
    def list_grants_for_asset(self, asset_id: str) -> List[Dict[str, Any]]: ...
    def put_grant(self, grant: Dict[str, Any]) -> None: ...
    def delete_grants_for_asset(self, asset_id: str) -> None: ...

    # ---- collections ----
    def get_collection(self, entry_id: str) -> Optional[Dict[str, Any]]: ...
    def list_collections_for_user(self, tenant_id: str, user_id: str) -> List[Dict[str, Any]]: ...
    def put_collection(self, col: Dict[str, Any]) -> None: ...
    def delete_collection(self, entry_id: str) -> None: ...
    def delete_collections_for_asset(self, asset_id: str) -> None: ...

    # ---- installations ----
    def get_installation(self, installation_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]: ...
    def list_installations_for_user(self, tenant_id: str, user_id: str) -> List[Dict[str, Any]]: ...
    def has_installations_for_asset(self, asset_id: str) -> bool: ...
    def count_active_installations_for_user(self, tenant_id: str, user_id: str) -> int: ...
    def put_installation(self, ins: Dict[str, Any]) -> None: ...

    # ---- search ----
    def search(self, scope: AuthenticatedScope, query: LibrarySearchQuery) -> LibrarySearchPage: ...
    def put_search_row(self, row: Dict[str, Any], changes: SearchChanges) -> None: ...
    def delete_search_row(self, search_row_id: str, changes: SearchChanges) -> None: ...
    def delete_search_rows_for_asset(self, asset_id: str, changes: SearchChanges) -> None: ...

    # ---- audit ----
    def append_audit(self, row: Dict[str, Any]) -> None: ...
    def list_audit(self, tenant_id: str, *, asset_id: Optional[str] = None) -> List[Dict[str, Any]]: ...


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
    """Normalized, request-scoped Library repository. Never commits an ambient unit of work."""

    def __init__(self, schema: str, connect: Any = None) -> None:
        self.schema = validate_schema(schema)
        self._connect = connect

    def _t(self, table: str) -> str:
        return qtable(self.schema, table)

    @contextmanager
    def _conn(self, *, write: bool = False) -> Iterator[Any]:
        uow = current_uow()
        if uow is not None:
            yield uow.connection
            return
        if self._connect is None:
            raise RuntimeError("PostgresLibraryRepository needs an ambient unit of work or a connect callable")
        with self._connect() as conn:
            yield conn

    # ---- idempotency / locks ----

    def lock_idempotency(
        self, tenant_id: str, user_id: str, operation_id: str, resource_scope_id: str, idempotency_key: str
    ) -> None:
        uow = current_uow()
        if uow is not None:
            uow.lock_idempotency(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)

    def idempotency_replay(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], now: str
    ) -> Optional[AtomicCommitResult]:
        if ctx is None:
            return None
        with self._conn() as conn:
            return get_receipt(conn, self.schema, tenant_id, user_id, ctx, now)

    def record_receipt(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], *, status: int,
        etag: Optional[str], body: Dict[str, Any], ref: Dict[str, Any], now: str,
    ) -> None:
        if ctx is None:
            return
        with self._conn(write=True) as conn:
            save_receipt(conn, self.schema, tenant_id, user_id, ctx, status=status, etag=etag, body=body, now=now)

    def receipt_storage_plan(
        self, tenant_id: str, user_id: str, body: Dict[str, Any], *, now: str
    ) -> Tuple[int, bool]:
        with self._conn() as conn:
            return receipt_storage_plan(conn, self.schema, tenant_id, user_id, body, now=now)

    # ---- quota / cleanup ----

    def _lock_quota_row(
        self, conn: Any, scope_key: str, tenant_id: str, user_id: Optional[str], day: str
    ) -> Tuple[str, int, int]:
        tbl = self._t("library_quota_usage")
        conn.execute(
            f"INSERT INTO {tbl} (scope_key, tenant_id, user_id, utc_day, daily_mutations_count, "
            "daily_payload_writes_count) VALUES (%s, %s, %s, %s, 0, 0) ON CONFLICT (scope_key) DO NOTHING",
            (scope_key, tenant_id, user_id, day),
        )
        row = conn.execute(
            f"SELECT to_char(utc_day, 'YYYY-MM-DD'), daily_mutations_count, daily_payload_writes_count "
            f"FROM {tbl} WHERE scope_key = %s FOR UPDATE",
            (scope_key,),
        ).fetchone()
        return str(row[0]), int(row[1]), int(row[2])

    def lock_quota_rows(self, tenant_id: str, user_id: str, *, now: str) -> None:
        """Lock tenant then user quota rows in SD §1.1 step 2 order before Workspace FOR UPDATE."""
        day = norm_ts(now)[:10]
        with self._conn(write=True) as conn:
            self._lock_quota_row(conn, f"tenant:{tenant_id}", tenant_id, None, day)
            self._lock_quota_row(conn, f"user:{tenant_id}:{user_id}", tenant_id, user_id, day)

    def admit_mutation(
        self, tenant_id: str, user_id: str, *, now: str, payload_write: bool, metadata_bytes: int
    ) -> None:
        if metadata_bytes > B.LIBRARY_MAX_METADATA_BYTES_PER_OP:
            raise LibraryError(
                413, "REQUEST_TOO_LARGE", "library_metadata_too_large",
                f"Library metadata exceeds {B.LIBRARY_MAX_METADATA_BYTES_PER_OP} bytes per operation",
            )
        now_iso = norm_ts(now)
        day = now_iso[:10]
        tbl = self._t("library_quota_usage")
        with self._conn(write=True) as conn:
            # SD §1.1 step 2: deterministic lock order tenant:<tenant_id> then user:<tenant_id>:<user_id>.
            t_day, _, _ = self._lock_quota_row(conn, f"tenant:{tenant_id}", tenant_id, None, day)
            if t_day != day:
                conn.execute(
                    f"UPDATE {tbl} SET utc_day = %s, daily_mutations_count = 0, daily_payload_writes_count = 0, "
                    "updated_at = now() WHERE scope_key = %s",
                    (day, f"tenant:{tenant_id}"),
                )
            u_day, muts, pwrites = self._lock_quota_row(conn, f"user:{tenant_id}:{user_id}", tenant_id, user_id, day)
            if u_day != day:
                muts, pwrites = 0, 0
            # Daily cleanup marker (one pass per UTC day per tenant; never locks trading-room-v1).
            marker_key = f"cleanup:daily:{tenant_id}"
            marker_row = conn.execute(
                f"SELECT to_char(utc_day, 'YYYY-MM-DD') FROM {tbl} WHERE scope_key = %s FOR UPDATE",
                (marker_key,),
            ).fetchone()
            if marker_row is None or str(marker_row[0]) != day:
                self._prune_conn(conn, now_iso, tenant_id=tenant_id)
                conn.execute(
                    f"INSERT INTO {tbl} (scope_key, tenant_id, user_id, utc_day, daily_mutations_count, "
                    "daily_payload_writes_count) VALUES (%s, %s, NULL, %s, 0, 0) "
                    "ON CONFLICT (scope_key) DO UPDATE SET utc_day = EXCLUDED.utc_day, updated_at = now()",
                    (marker_key, tenant_id, day),
                )
            if muts >= B.LIBRARY_DAILY_MUTATIONS_PER_USER:
                raise quota_error("library_daily_quota_exceeded", "Daily Library mutation quota reached")
            if payload_write and pwrites >= B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER:
                raise quota_error("library_daily_quota_exceeded", "Daily Library payload-write quota reached")
            conn.execute(
                f"UPDATE {tbl} SET utc_day = %s, daily_mutations_count = %s, daily_payload_writes_count = %s, "
                "updated_at = now() WHERE scope_key = %s",
                (day, muts + 1, pwrites + (1 if payload_write else 0), f"user:{tenant_id}:{user_id}"),
            )

    def user_retained_payload_bytes(self, tenant_id: str, user_id: str) -> int:
        with self._conn() as conn:
            return self._user_retained_payload_bytes_conn(conn, tenant_id, user_id)

    def _user_retained_payload_bytes_conn(self, conn: Any, tenant_id: str, user_id: str) -> int:
        revs = int(
            conn.execute(
                f"SELECT COALESCE(SUM(payload_bytes), 0) FROM {self._t('library_asset_revisions')} "
                "WHERE tenant_id = %s AND owner_user_id = %s",
                (tenant_id, user_id),
            ).fetchone()[0]
        )
        return revs + user_receipt_bytes(conn, self.schema, tenant_id, user_id)

    def tenant_retained_bytes(self, tenant_id: str) -> int:
        with self._conn() as conn:
            return self._tenant_retained_bytes_conn(conn, tenant_id)

    def _tenant_retained_bytes_conn(self, conn: Any, tenant_id: str) -> int:
        total = int(
            conn.execute(
                f"SELECT "
                f"COALESCE((SELECT SUM(payload_bytes) FROM {self._t('library_asset_revisions')} WHERE tenant_id=%(t)s), 0) + "
                f"COALESCE((SELECT SUM(listing_bytes) FROM {self._t('library_releases')} WHERE tenant_id=%(t)s), 0) + "
                f"COALESCE((SELECT SUM(metadata_bytes) FROM {self._t('library_assets')} WHERE tenant_id=%(t)s), 0) + "
                f"COALESCE((SELECT SUM(record_bytes) FROM {self._t('library_collections')} WHERE tenant_id=%(t)s), 0) + "
                f"COALESCE((SELECT SUM(record_bytes) FROM {self._t('library_installations')} WHERE tenant_id=%(t)s), 0) + "
                f"COALESCE((SELECT SUM(octet_length(projection_json::text)) FROM {self._t('library_search_index')} WHERE tenant_id=%(t)s), 0) + "
                f"COALESCE((SELECT SUM(octet_length(summary_json::text) + 256) FROM {self._t('library_audit_events')} WHERE tenant_id=%(t)s), 0) + "
                f"COALESCE((SELECT count(*) * 256 FROM {self._t('library_access_grants')} WHERE tenant_id=%(t)s), 0)",
                {"t": tenant_id},
            ).fetchone()[0]
        )
        return total + tenant_receipt_bytes(conn, self.schema, tenant_id)

    def admit_payload_write(self, tenant_id: str, user_id: str, *, now: str) -> None:
        """Consume one daily payload-write slot inside the already-locked UoW quota row."""
        now_iso = norm_ts(now)
        day = now_iso[:10]
        tbl = self._t("library_quota_usage")
        with self._conn(write=True) as conn:
            u_day, _muts, pwrites = self._lock_quota_row(conn, f"user:{tenant_id}:{user_id}", tenant_id, user_id, day)
            if u_day != day:
                pwrites = 0
            if pwrites >= B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER:
                raise quota_error("library_daily_quota_exceeded", "Daily Library payload-write quota reached")
            conn.execute(
                f"UPDATE {tbl} SET utc_day = %s, daily_payload_writes_count = %s, "
                "updated_at = now() WHERE scope_key = %s",
                (day, pwrites + 1, f"user:{tenant_id}:{user_id}"),
            )

    def admit_payload_bytes(
        self, tenant_id: str, user_id: str, add_bytes: int, *, now: str, replacing_bytes: int = 0
    ) -> None:
        if add_bytes <= 0:
            return
        now_iso = norm_ts(now)
        with self._conn(write=True) as conn:
            user_over = (
                self._user_retained_payload_bytes_conn(conn, tenant_id, user_id) - replacing_bytes + add_bytes
                > B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER
            )
            if user_over:
                self._prune_conn(conn, now_iso, tenant_id=tenant_id, user_id=user_id)
                if (
                    self._user_retained_payload_bytes_conn(conn, tenant_id, user_id) - replacing_bytes + add_bytes
                    > B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER
                ):
                    raise quota_error("library_quota_reached", "Library payload quota (32 MiB per user) reached")
            if self._tenant_retained_bytes_conn(conn, tenant_id) + add_bytes > B.LIBRARY_TENANT_AGGREGATE_CAP_BYTES:
                self._prune_conn(conn, now_iso, tenant_id=tenant_id)
                if self._tenant_retained_bytes_conn(conn, tenant_id) + add_bytes > B.LIBRARY_TENANT_AGGREGATE_CAP_BYTES:
                    raise quota_error("library_quota_reached", "Library tenant aggregate storage cap reached")

    def quota_snapshot(self, tenant_id: str, user_id: str, now: str) -> Dict[str, Any]:
        day = norm_ts(now)[:10]
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT to_char(utc_day, 'YYYY-MM-DD'), daily_mutations_count, daily_payload_writes_count "
                f"FROM {self._t('library_quota_usage')} WHERE scope_key = %s",
                (f"user:{tenant_id}:{user_id}",),
            ).fetchone()
            same_day = bool(row and str(row[0]) == day)
            rel_count = int(
                conn.execute(
                    f"SELECT count(*) FROM {self._t('library_releases')} WHERE tenant_id = %s",
                    (tenant_id,),
                ).fetchone()[0]
            )
            return {
                "dailyMutations": int(row[1]) if same_day and row else 0,
                "dailyMutationLimit": B.LIBRARY_DAILY_MUTATIONS_PER_USER,
                "dailyPayloadWrites": int(row[2]) if same_day and row else 0,
                "dailyPayloadWriteLimit": B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER,
                "retainedPayloadBytes": self._user_retained_payload_bytes_conn(conn, tenant_id, user_id),
                "retainedPayloadLimitBytes": B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER,
                "tenantRetainedBytes": self._tenant_retained_bytes_conn(conn, tenant_id),
                "tenantCapBytes": B.LIBRARY_TENANT_AGGREGATE_CAP_BYTES,
                "tenantReleaseCount": rel_count,
                "tenantReleaseLimit": B.LIBRARY_MAX_TENANT_RELEASES,
            }

    def prune(
        self, now: str, *, tenant_id: Optional[str] = None, user_id: Optional[str] = None,
        active_preview_installation_ids: Iterable[str] = (),
    ) -> Dict[str, int]:
        with self._conn(write=True) as conn:
            return self._prune_conn(
                conn, norm_ts(now), tenant_id=tenant_id, user_id=user_id,
                active_preview_installation_ids=active_preview_installation_ids,
            )

    def _prune_conn(
        self, conn: Any, now_iso: str, *, tenant_id: Optional[str] = None, user_id: Optional[str] = None,
        active_preview_installation_ids: Iterable[str] = (),
    ) -> Dict[str, int]:
        now_dt = parse_ts(now_iso)
        removed = {"revisions": 0, "releases": 0, "audit": 0, "receipts": 0, "previews": 0, "grants": 0, "installations": 0}
        # 1. Unreferenced expired revisions
        rev_clauses = [
            "prunable_after IS NOT NULL",
            "prunable_after <= %s",
            f"revision_id NOT IN (SELECT revision_id FROM {self._t('library_releases')})",
            f"revision_id NOT IN (SELECT installed_revision_id FROM {self._t('library_installations')})",
            f"revision_id NOT IN (SELECT current_draft_revision_id FROM {self._t('library_assets')} WHERE current_draft_revision_id IS NOT NULL)",
        ]
        rev_params: List[Any] = [now_dt]
        if tenant_id:
            rev_clauses.append("tenant_id = %s")
            rev_params.append(tenant_id)
        if user_id:
            rev_clauses.append("owner_user_id = %s")
            rev_params.append(user_id)
        removed["revisions"] = int(
            conn.execute(
                f"DELETE FROM {self._t('library_asset_revisions')} WHERE {' AND '.join(rev_clauses)}",
                rev_params,
            ).rowcount or 0
        )
        # 2. Retired unreferenced non-revoked releases (revoked tombstones are permanent)
        rel_clauses = [
            "publication_state <> 'revoked'",
            "retired_prunable_after IS NOT NULL",
            "retired_prunable_after <= %s",
            f"release_id NOT IN (SELECT release_id FROM {self._t('library_installations')})",
            f"release_id NOT IN (SELECT pinned_release_id FROM {self._t('library_collections')} WHERE pinned_release_id IS NOT NULL)",
        ]
        rel_params: List[Any] = [now_dt]
        if tenant_id:
            rel_clauses.append("tenant_id = %s")
            rel_params.append(tenant_id)
        removed["releases"] = int(
            conn.execute(
                f"DELETE FROM {self._t('library_releases')} WHERE {' AND '.join(rel_clauses)}",
                rel_params,
            ).rowcount or 0
        )
        # 3. Revoked grants past retention
        grant_cut = now_dt - timedelta(seconds=B.REVOKED_GRANT_PRUNE_SECONDS)
        grant_clauses = ["revoked_at IS NOT NULL", "revoked_at <= %s"]
        grant_params: List[Any] = [grant_cut]
        if tenant_id:
            grant_clauses.append("tenant_id = %s")
            grant_params.append(tenant_id)
        removed["grants"] = int(
            conn.execute(
                f"DELETE FROM {self._t('library_access_grants')} WHERE {' AND '.join(grant_clauses)}",
                grant_params,
            ).rowcount or 0
        )
        # 4. Retired installations past retention (never rollback targets or pending preview targets)
        ins_cut = now_dt - timedelta(seconds=B.INSTALLATION_RETIRED_PRUNE_SECONDS)
        pending_ids = list(active_preview_installation_ids)
        ins_clauses = [
            "status IN ('uninstalled', 'upgraded', 'rolled_back', 'retired')",
            "COALESCE(uninstalled_at, updated_at) <= %s",
            f"installation_id NOT IN (SELECT previous_installation_id FROM {self._t('library_installations')} "
            "WHERE status IN ('active', 'revoked_blocked') AND previous_installation_id IS NOT NULL)",
        ]
        ins_params: List[Any] = [ins_cut]
        if pending_ids:
            ins_clauses.append("NOT (installation_id = ANY(%s))")
            ins_params.append(pending_ids)
        if tenant_id:
            ins_clauses.append("tenant_id = %s")
            ins_params.append(tenant_id)
        removed["installations"] = int(
            conn.execute(
                f"DELETE FROM {self._t('library_installations')} WHERE {' AND '.join(ins_clauses)}",
                ins_params,
            ).rowcount or 0
        )
        # 5. Expired audit rows
        aud_clauses = ["expires_at <= %s"]
        aud_params: List[Any] = [now_dt]
        if tenant_id:
            aud_clauses.append("tenant_id = %s")
            aud_params.append(tenant_id)
        removed["audit"] = int(
            conn.execute(
                f"DELETE FROM {self._t('library_audit_events')} WHERE {' AND '.join(aud_clauses)}",
                aud_params,
            ).rowcount or 0
        )
        # 6. Expired idempotency receipts + unreferenced replay payloads
        removed["receipts"] = purge_expired_receipts(
            conn, self.schema, now_iso, tenant_id=tenant_id, user_id=user_id
        )
        return removed

    # ---- assets ----

    def get_asset(self, asset_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]:
        spec = TABLE_SPECS["library_assets"]
        suffix = " FOR UPDATE" if for_update else ""
        with self._conn() as conn:
            rec = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} WHERE asset_id = %s{suffix}",
                (asset_id,),
            ).fetchone()
            return row_from_record(spec, rec) if rec is not None else None

    def put_asset(self, asset: Dict[str, Any]) -> None:
        with self._conn(write=True) as conn:
            upsert_row(conn, self.schema, TABLE_SPECS["library_assets"], asset)

    def delete_asset(self, asset_id: str) -> None:
        with self._conn(write=True) as conn:
            conn.execute(f"DELETE FROM {self._t('library_assets')} WHERE asset_id = %s", (asset_id,))

    def count_user_assets(self, tenant_id: str, user_id: str) -> int:
        with self._conn() as conn:
            return int(
                conn.execute(
                    f"SELECT count(*) FROM {self._t('library_assets')} "
                    "WHERE tenant_id = %s AND owner_user_id = %s AND status <> 'deleted_tombstone'",
                    (tenant_id, user_id),
                ).fetchone()[0]
            )

    # ---- revisions ----

    def get_revision(self, revision_id: str) -> Optional[Dict[str, Any]]:
        spec = TABLE_SPECS["library_asset_revisions"]
        with self._conn() as conn:
            rec = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} WHERE revision_id = %s",
                (revision_id,),
            ).fetchone()
            return row_from_record(spec, rec) if rec is not None else None

    def list_revisions_for_asset(self, asset_id: str) -> List[Dict[str, Any]]:
        spec = TABLE_SPECS["library_asset_revisions"]
        with self._conn() as conn:
            recs = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} "
                "WHERE asset_id = %s ORDER BY revision_number ASC",
                (asset_id,),
            ).fetchall()
            return [row_from_record(spec, rec) for rec in recs]

    def put_revision(self, rev: Dict[str, Any]) -> None:
        with self._conn(write=True) as conn:
            upsert_row(conn, self.schema, TABLE_SPECS["library_asset_revisions"], rev)

    def delete_revision(self, revision_id: str) -> None:
        with self._conn(write=True) as conn:
            conn.execute(f"DELETE FROM {self._t('library_asset_revisions')} WHERE revision_id = %s", (revision_id,))

    def referenced_revision_ids(self, *, asset_id: Optional[str] = None) -> Set[str]:
        with self._conn() as conn:
            if asset_id is not None:
                rows = conn.execute(
                    f"SELECT revision_id FROM {self._t('library_releases')} WHERE asset_id = %(a)s "
                    f"UNION SELECT installed_revision_id FROM {self._t('library_installations')} WHERE asset_id = %(a)s "
                    f"UNION SELECT current_draft_revision_id FROM {self._t('library_assets')} "
                    "WHERE asset_id = %(a)s AND current_draft_revision_id IS NOT NULL",
                    {"a": asset_id},
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT revision_id FROM {self._t('library_releases')} "
                    f"UNION SELECT installed_revision_id FROM {self._t('library_installations')} "
                    f"UNION SELECT current_draft_revision_id FROM {self._t('library_assets')} "
                    "WHERE current_draft_revision_id IS NOT NULL"
                ).fetchall()
            return {str(r[0]) for r in rows if r[0]}

    # ---- releases ----

    def get_release(self, release_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]:
        spec = TABLE_SPECS["library_releases"]
        suffix = " FOR UPDATE" if for_update else ""
        with self._conn() as conn:
            rec = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} WHERE release_id = %s{suffix}",
                (release_id,),
            ).fetchone()
            return row_from_record(spec, rec) if rec is not None else None

    def list_releases_for_asset(self, asset_id: str) -> List[Dict[str, Any]]:
        spec = TABLE_SPECS["library_releases"]
        with self._conn() as conn:
            recs = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} "
                "WHERE asset_id = %s ORDER BY release_number ASC",
                (asset_id,),
            ).fetchall()
            return [row_from_record(spec, rec) for rec in recs]

    def put_release(self, rel: Dict[str, Any]) -> None:
        with self._conn(write=True) as conn:
            upsert_row(conn, self.schema, TABLE_SPECS["library_releases"], rel)

    def count_tenant_releases(self, tenant_id: str) -> int:
        with self._conn() as conn:
            return int(
                conn.execute(
                    f"SELECT count(*) FROM {self._t('library_releases')} WHERE tenant_id = %s",
                    (tenant_id,),
                ).fetchone()[0]
            )

    # ---- grants ----

    def get_grant(self, grant_id: str) -> Optional[Dict[str, Any]]:
        spec = TABLE_SPECS["library_access_grants"]
        with self._conn() as conn:
            rec = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} WHERE grant_id = %s",
                (grant_id,),
            ).fetchone()
            return row_from_record(spec, rec) if rec is not None else None

    def list_grants_for_asset(self, asset_id: str) -> List[Dict[str, Any]]:
        spec = TABLE_SPECS["library_access_grants"]
        with self._conn() as conn:
            recs = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} WHERE asset_id = %s",
                (asset_id,),
            ).fetchall()
            return [row_from_record(spec, rec) for rec in recs]

    def put_grant(self, grant: Dict[str, Any]) -> None:
        with self._conn(write=True) as conn:
            upsert_row(conn, self.schema, TABLE_SPECS["library_access_grants"], grant)

    def delete_grants_for_asset(self, asset_id: str) -> None:
        with self._conn(write=True) as conn:
            conn.execute(f"DELETE FROM {self._t('library_access_grants')} WHERE asset_id = %s", (asset_id,))

    # ---- collections ----

    def get_collection(self, entry_id: str) -> Optional[Dict[str, Any]]:
        spec = TABLE_SPECS["library_collections"]
        with self._conn() as conn:
            rec = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} WHERE collection_entry_id = %s",
                (entry_id,),
            ).fetchone()
            return row_from_record(spec, rec) if rec is not None else None

    def list_collections_for_user(self, tenant_id: str, user_id: str) -> List[Dict[str, Any]]:
        spec = TABLE_SPECS["library_collections"]
        with self._conn() as conn:
            recs = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} "
                "WHERE tenant_id = %s AND user_id = %s ORDER BY updated_at DESC",
                (tenant_id, user_id),
            ).fetchall()
            return [row_from_record(spec, rec) for rec in recs]

    def put_collection(self, col: Dict[str, Any]) -> None:
        with self._conn(write=True) as conn:
            upsert_row(conn, self.schema, TABLE_SPECS["library_collections"], col)

    def delete_collection(self, entry_id: str) -> None:
        with self._conn(write=True) as conn:
            conn.execute(f"DELETE FROM {self._t('library_collections')} WHERE collection_entry_id = %s", (entry_id,))

    def delete_collections_for_asset(self, asset_id: str) -> None:
        with self._conn(write=True) as conn:
            conn.execute(f"DELETE FROM {self._t('library_collections')} WHERE asset_id = %s", (asset_id,))

    # ---- installations ----

    def get_installation(self, installation_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]:
        spec = TABLE_SPECS["library_installations"]
        suffix = " FOR UPDATE" if for_update else ""
        with self._conn() as conn:
            rec = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} WHERE installation_id = %s{suffix}",
                (installation_id,),
            ).fetchone()
            return row_from_record(spec, rec) if rec is not None else None

    def list_installations_for_user(self, tenant_id: str, user_id: str) -> List[Dict[str, Any]]:
        spec = TABLE_SPECS["library_installations"]
        with self._conn() as conn:
            recs = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} "
                "WHERE tenant_id = %s AND recipient_user_id = %s ORDER BY updated_at DESC",
                (tenant_id, user_id),
            ).fetchall()
            return [row_from_record(spec, rec) for rec in recs]

    def has_installations_for_asset(self, asset_id: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT 1 FROM {self._t('library_installations')} WHERE asset_id = %s LIMIT 1",
                (asset_id,),
            ).fetchone()
            return row is not None

    def count_active_installations_for_user(self, tenant_id: str, user_id: str) -> int:
        with self._conn() as conn:
            return int(
                conn.execute(
                    f"SELECT count(*) FROM {self._t('library_installations')} "
                    "WHERE tenant_id = %s AND recipient_user_id = %s AND status IN ('active', 'revoked_blocked')",
                    (tenant_id, user_id),
                ).fetchone()[0]
            )

    def put_installation(self, ins: Dict[str, Any]) -> None:
        with self._conn(write=True) as conn:
            upsert_row(conn, self.schema, TABLE_SPECS["library_installations"], ins)

    # ---- search ----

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
        if q.scope in ("mine", "collection"):
            # Another public version of this asset cannot authorize a pinned listing.
            bookmark = (
                f"({self._asset_readable('s.asset_id')} AND (s.release_id IS NULL OR EXISTS ("
                f"SELECT 1 FROM {self._t('library_releases')} pin WHERE pin.release_id = s.release_id "
                "AND pin.asset_id = s.asset_id AND pin.tenant_id = %(tenant)s "
                "AND pin.publication_state IN ('published', 'deprecated') AND ("
                "pin.visibility = 'tenant_published' OR pin.publisher_user_id = %(user)s OR "
                f"{self._grant_exists('pin.asset_id')}))))"
            )
        if q.scope == "mine":
            acl = (
                "((s.owner_scope_user_id IS NOT NULL AND s.owner_scope_user_id = %(user)s AND "
                f"(s.entry_kind <> 'collection_entry' OR {bookmark})) OR "
                "(s.owner_scope_user_id IS NULL AND s.publisher_user_id = %(user)s))"
            )
            scope_clause = "(s.entry_kind = 'private_asset' OR s.publisher_user_id = %(user)s)"
        elif q.scope == "collection":
            acl = f"(s.owner_scope_user_id = %(user)s AND {bookmark})"
            scope_clause = "s.entry_kind = 'collection_entry'"
        elif q.scope == "shared":
            acl = (
                "(s.owner_scope_user_id IS NULL AND "
                f"(s.publisher_user_id = %(user)s OR {self._grant_exists('s.asset_id')}))"
            )
            scope_clause = "(s.entry_kind = 'shared_release' AND s.visibility = 'shared')"
        elif q.scope == "tenant":
            acl = "s.owner_scope_user_id IS NULL"
            scope_clause = "(s.entry_kind = 'shared_release' AND s.visibility = 'tenant_published')"
        else:
            acl = (
                "((s.owner_scope_user_id IS NOT NULL AND s.owner_scope_user_id = %(user)s) OR "
                "(s.owner_scope_user_id IS NULL AND (s.visibility = 'tenant_published' OR "
                f"s.publisher_user_id = %(user)s OR {self._grant_exists('s.asset_id')})))"
            )
            scope_clause = "s.entry_kind <> 'collection_entry'"
        clauses = ["s.tenant_id = %(tenant)s", scope_clause, acl]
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
        toks = _tokens(q.q)
        if toks:
            tsq = search_query_tsquery(toks)
            if tsq:
                clauses.append("s.search_vector @@ (%(tsq)s)::tsquery")
                params["tsq"] = tsq
            for i, tok in enumerate(toks):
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
        with self._conn() as conn:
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

    def put_search_row(self, row: Dict[str, Any], changes: SearchChanges) -> None:
        spec = TABLE_SPECS["library_search_index"]
        with self._conn(write=True) as conn:
            # admit_mutation already holds the tenant quota lock, including for new keys.
            rec = conn.execute(
                f"SELECT {spec.select_list()} FROM {self._t(spec.table)} WHERE search_row_id = %s FOR UPDATE",
                (row["search_row_id"],),
            ).fetchone()
            if changes.admit_put(row_from_record(spec, rec) if rec else None, row):
                upsert_row(conn, self.schema, spec, row)

    def delete_search_row(self, search_row_id: str, changes: SearchChanges) -> None:
        with self._conn(write=True) as conn:
            deleted = conn.execute(
                f"DELETE FROM {self._t('library_search_index')} WHERE search_row_id = %s "
                "RETURNING octet_length(projection_json::text)", (search_row_id,),
            ).fetchone()
            if deleted:
                changes.charge(deleted[0], deleting=True)

    def delete_search_rows_for_asset(self, asset_id: str, changes: SearchChanges) -> None:
        with self._conn(write=True) as conn:
            # Fetch one past the limit so an oversized cascade rolls back without
            # an unbounded DELETE. The tenant lock prevents concurrent insertions.
            table = self._t("library_search_index")
            rows = conn.execute(
                f"SELECT search_row_id, octet_length(projection_json::text) FROM {table} "
                "WHERE asset_id = %s LIMIT %s FOR UPDATE",
                (asset_id, B.LIBRARY_MAX_SEARCH_ROW_CHANGES_PER_MUTATION + 1),
            ).fetchall()
            for _, size in rows:
                changes.charge(size, deleting=True)
            if rows:
                conn.execute(f"DELETE FROM {table} WHERE search_row_id = ANY(%s)", ([key for key, _ in rows],))

    # ---- audit ----

    def append_audit(self, row: Dict[str, Any]) -> None:
        with self._conn(write=True) as conn:
            insert_audit_row(conn, self.schema, row)

    def list_audit(self, tenant_id: str, *, asset_id: Optional[str] = None) -> List[Dict[str, Any]]:
        sel = [
            f"to_char({c} AT TIME ZONE 'UTC', '{_TS_FMT}') AS {c}" if c in ("created_at", "expires_at") else c
            for c in AUDIT_COLUMNS
        ]
        where = "WHERE tenant_id = %s"
        params: List[Any] = [tenant_id]
        if asset_id is not None:
            where += " AND asset_id = %s"
            params.append(asset_id)
        with self._conn() as conn:
            cur = conn.execute(
                f"SELECT {', '.join(sel)} FROM {self._t('library_audit_events')} {where} ORDER BY created_at, audit_id",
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


class MemoryLibraryRepository:
    """Test double over an in-memory ``TradingRoomStore``; exact behavioral parity with Postgres."""

    def __init__(self, state: Any) -> None:
        self.state = state

    # ---- idempotency / locks ----

    def lock_idempotency(
        self, tenant_id: str, user_id: str, operation_id: str, resource_scope_id: str, idempotency_key: str
    ) -> None:
        self.state.lock_idempotency(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)

    def idempotency_replay(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], now: str
    ) -> Optional[AtomicCommitResult]:
        return self.state.idempotency_replay(tenant_id, user_id, ctx, now)

    def record_receipt(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], *, status: int,
        etag: Optional[str], body: Dict[str, Any], ref: Dict[str, Any], now: str,
    ) -> None:
        self.state._record_receipt(
            tenant_id, user_id, ctx, status=status, etag=etag, body=body, ref=ref, now=norm_ts(now)
        )

    def receipt_storage_plan(
        self, tenant_id: str, user_id: str, body: Dict[str, Any], *, now: str
    ) -> Tuple[int, bool]:
        return self.state.receipt_storage_plan(tenant_id, user_id, body, now=norm_ts(now))

    # ---- quota / cleanup ----

    def lock_quota_rows(self, tenant_id: str, user_id: str, *, now: str) -> None:
        self.state.lock_receipt_quota(tenant_id, user_id, now=norm_ts(now))

    def admit_mutation(
        self, tenant_id: str, user_id: str, *, now: str, payload_write: bool, metadata_bytes: int
    ) -> None:
        self.state._admit_mutation(
            tenant_id, user_id, now=norm_ts(now), payload_write=payload_write, metadata_bytes=metadata_bytes
        )

    def admit_payload_write(self, tenant_id: str, user_id: str, *, now: str) -> None:
        self.state._admit_payload_write(tenant_id, user_id, now=norm_ts(now))

    def admit_payload_bytes(
        self, tenant_id: str, user_id: str, add_bytes: int, *, now: str, replacing_bytes: int = 0
    ) -> None:
        self.state.admit_payload_bytes(
            tenant_id, user_id, add_bytes, now=norm_ts(now), replacing_bytes=replacing_bytes
        )

    def quota_snapshot(self, tenant_id: str, user_id: str, now: str) -> Dict[str, Any]:
        return self.state.library_quota_snapshot(tenant_id, user_id, norm_ts(now))

    def prune(
        self, now: str, *, tenant_id: Optional[str] = None, user_id: Optional[str] = None,
        active_preview_installation_ids: Iterable[str] = (),
    ) -> Dict[str, int]:
        return self.state._prune(norm_ts(now), tenant_id=tenant_id, user_id=user_id)

    # ---- assets ----

    def get_asset(self, asset_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]:
        row = self.state._lib_assets.get(asset_id)
        return copy.deepcopy(row) if row is not None else None

    def put_asset(self, asset: Dict[str, Any]) -> None:
        self.state._lib_assets[asset["asset_id"]] = copy.deepcopy(asset)

    def delete_asset(self, asset_id: str) -> None:
        self.state._lib_assets.pop(asset_id, None)

    def count_user_assets(self, tenant_id: str, user_id: str) -> int:
        return sum(
            1 for a in self.state._lib_assets.values()
            if a["tenant_id"] == tenant_id and a["owner_user_id"] == user_id and a["status"] != "deleted_tombstone"
        )

    # ---- revisions ----

    def get_revision(self, revision_id: str) -> Optional[Dict[str, Any]]:
        row = self.state._lib_revisions.get(revision_id)
        return copy.deepcopy(row) if row is not None else None

    def list_revisions_for_asset(self, asset_id: str) -> List[Dict[str, Any]]:
        rows = [copy.deepcopy(r) for r in self.state._lib_revisions.values() if r["asset_id"] == asset_id]
        rows.sort(key=lambda r: r["revision_number"])
        return rows

    def put_revision(self, rev: Dict[str, Any]) -> None:
        self.state._lib_revisions[rev["revision_id"]] = copy.deepcopy(rev)

    def delete_revision(self, revision_id: str) -> None:
        self.state._lib_revisions.pop(revision_id, None)

    def referenced_revision_ids(self, *, asset_id: Optional[str] = None) -> Set[str]:
        if asset_id is None:
            return set(self.state._referenced_revision_ids())
        ref = {r["revision_id"] for r in self.state._lib_releases.values() if r["asset_id"] == asset_id}
        ref |= {i["installed_revision_id"] for i in self.state._lib_installations.values() if i["asset_id"] == asset_id}
        asset = self.state._lib_assets.get(asset_id)
        if asset and asset.get("current_draft_revision_id"):
            ref.add(asset["current_draft_revision_id"])
        return ref

    # ---- releases ----

    def get_release(self, release_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]:
        row = self.state._lib_releases.get(release_id)
        return copy.deepcopy(row) if row is not None else None

    def list_releases_for_asset(self, asset_id: str) -> List[Dict[str, Any]]:
        rows = [copy.deepcopy(r) for r in self.state._lib_releases.values() if r["asset_id"] == asset_id]
        rows.sort(key=lambda r: r["release_number"])
        return rows

    def put_release(self, rel: Dict[str, Any]) -> None:
        self.state._lib_releases[rel["release_id"]] = copy.deepcopy(rel)

    def count_tenant_releases(self, tenant_id: str) -> int:
        return sum(1 for r in self.state._lib_releases.values() if r["tenant_id"] == tenant_id)

    # ---- grants ----

    def get_grant(self, grant_id: str) -> Optional[Dict[str, Any]]:
        row = self.state._lib_grants.get(grant_id)
        return copy.deepcopy(row) if row is not None else None

    def list_grants_for_asset(self, asset_id: str) -> List[Dict[str, Any]]:
        return [copy.deepcopy(g) for g in self.state._lib_grants.values() if g["asset_id"] == asset_id]

    def put_grant(self, grant: Dict[str, Any]) -> None:
        self.state._lib_grants[grant["grant_id"]] = copy.deepcopy(grant)

    def delete_grants_for_asset(self, asset_id: str) -> None:
        for gid in [g for g, v in self.state._lib_grants.items() if v["asset_id"] == asset_id]:
            del self.state._lib_grants[gid]

    # ---- collections ----

    def get_collection(self, entry_id: str) -> Optional[Dict[str, Any]]:
        row = self.state._lib_collections.get(entry_id)
        return copy.deepcopy(row) if row is not None else None

    def list_collections_for_user(self, tenant_id: str, user_id: str) -> List[Dict[str, Any]]:
        rows = [
            copy.deepcopy(c) for c in self.state._lib_collections.values()
            if c["tenant_id"] == tenant_id and c["user_id"] == user_id
        ]
        rows.sort(key=lambda c: c["updated_at"], reverse=True)
        return rows

    def put_collection(self, col: Dict[str, Any]) -> None:
        self.state._lib_collections[col["collection_entry_id"]] = copy.deepcopy(col)

    def delete_collection(self, entry_id: str) -> None:
        self.state._lib_collections.pop(entry_id, None)

    def delete_collections_for_asset(self, asset_id: str) -> None:
        for cid in [c for c, v in self.state._lib_collections.items() if v["asset_id"] == asset_id]:
            del self.state._lib_collections[cid]

    # ---- installations ----

    def get_installation(self, installation_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]:
        row = self.state._lib_installations.get(installation_id)
        return copy.deepcopy(row) if row is not None else None

    def list_installations_for_user(self, tenant_id: str, user_id: str) -> List[Dict[str, Any]]:
        rows = [
            copy.deepcopy(i) for i in self.state._lib_installations.values()
            if i["tenant_id"] == tenant_id and i["recipient_user_id"] == user_id
        ]
        rows.sort(key=lambda i: i["updated_at"], reverse=True)
        return rows

    def has_installations_for_asset(self, asset_id: str) -> bool:
        return any(i["asset_id"] == asset_id for i in self.state._lib_installations.values())

    def count_active_installations_for_user(self, tenant_id: str, user_id: str) -> int:
        return sum(
            1 for i in self.state._lib_installations.values()
            if i["tenant_id"] == tenant_id and i["recipient_user_id"] == user_id
            and i["status"] in ("active", "revoked_blocked")
        )

    def put_installation(self, ins: Dict[str, Any]) -> None:
        self.state._lib_installations[ins["installation_id"]] = copy.deepcopy(ins)

    # ---- search ----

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
            if row["entry_kind"] != "collection_entry":
                return True
            if not self._asset_readable(row["asset_id"], sc):
                return False
            if row.get("release_id") is None:
                return True
            pin = self.state._lib_releases.get(row["release_id"])
            return bool(pin and pin["asset_id"] == row["asset_id"] and pin["tenant_id"] == sc.tenant_id
                        and pin["publication_state"] in ("published", "deprecated")
                        and (pin["visibility"] == "tenant_published" or pin["publisher_user_id"] == sc.user_id
                             or self._grant(row["asset_id"], sc)))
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

    def put_search_row(self, row: Dict[str, Any], changes: SearchChanges) -> None:
        key = row["search_row_id"]
        if changes.admit_put(self.state._lib_search.get(key), row):
            self.state._lib_search[key] = copy.deepcopy(row)

    def delete_search_row(self, search_row_id: str, changes: SearchChanges) -> None:
        old = self.state._lib_search.pop(search_row_id, None)
        if old is not None:
            changes.charge(projection_bytes(old["projection_json"]), deleting=True)

    def delete_search_rows_for_asset(self, asset_id: str, changes: SearchChanges) -> None:
        for key in [k for k, v in self.state._lib_search.items() if v["asset_id"] == asset_id]:
            self.delete_search_row(key, changes)

    # ---- audit ----

    def append_audit(self, row: Dict[str, Any]) -> None:
        self.state._append_audit_row(row)

    def list_audit(self, tenant_id: str, *, asset_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.state.list_library_audit(tenant_id, asset_id=asset_id)
