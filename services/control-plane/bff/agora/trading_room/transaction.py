"""Request-scoped unit of work (SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §1.1 / §1.5).

One ``UnitOfWork`` owns exactly one PostgreSQL connection/transaction (or, for the memory test double, one
``RLock`` + rollback snapshot).  Repositories and the Workspace adapter reuse the ambient connection and never
commit or open a nested connection; the owner commits once on success and rolls everything back on any error.

The ambient transaction lives in a ``ContextVar`` so it is scoped to the current request/thread, never to a
shared store instance.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, Optional, Sequence

_AMBIENT: ContextVar[Optional["UnitOfWork"]] = ContextVar("agora_trading_room_uow", default=None)


def current_uow() -> Optional["UnitOfWork"]:
    return _AMBIENT.get()


def idempotency_lock_key(*parts: str) -> int:
    """Signed 64-bit advisory-lock key: first 8 bytes of SHA-256 over the canonical JSON array (§1.1 step 1)."""
    digest = hashlib.sha256(
        json.dumps(list(parts), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class UnitOfWork:
    """One connection, one transaction. Commit once, or roll everything back."""

    def __init__(self, connection: Any, *, owner: Any) -> None:
        self.connection = connection
        self.owner = owner
        self.depth = 0

    def lock_idempotency(self, tenant_id: str, user_id: str, operation_id: str, resource_scope_id: str,
                         idempotency_key: str) -> None:
        key = idempotency_lock_key(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)
        self.connection.execute("SELECT pg_advisory_xact_lock(%s)", (key,))


@contextmanager
def postgres_transaction(connect: Callable[[], Any]) -> Iterator[UnitOfWork]:
    """Open (or join) the ambient PostgreSQL transaction for the current context."""
    existing = _AMBIENT.get()
    if existing is not None:
        existing.depth += 1
        try:
            yield existing
        finally:
            existing.depth -= 1
        return
    conn = connect()
    try:
        uow = UnitOfWork(conn, owner=None)
        token = _AMBIENT.set(uow)
        try:
            yield uow
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()
        finally:
            _AMBIENT.reset(token)
    finally:
        conn.close()


@contextmanager
def bind_connection(conn: Any) -> Iterator[UnitOfWork]:
    """Bind an externally owned connection as the ambient UoW (tests / migration cutover)."""
    uow = UnitOfWork(conn, owner=None)
    token = _AMBIENT.set(uow)
    try:
        yield uow
    finally:
        _AMBIENT.reset(token)


def lock_keys(parts: Sequence[str]) -> int:
    return idempotency_lock_key(*parts)
