"""Startup DDL must not take table locks when source_evidence is already current
(SOURCE-INGEST-EVIDENCE-STARTUP-DDL-NO-EXCLUSIVE-LOCK-20261201).

Real PostgreSQL: statements are captured through a connection proxy; a ROW EXCLUSIVE lock held by another
transaction (an open writer) blocks ALTER TABLE (ACCESS EXCLUSIVE) and non-concurrent CREATE INDEX (SHARE), so a
bootstrap that completes against it provably issued neither.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from services.source_ingestion import pg_store
from services.source_ingestion.pg_store import EvidenceBootstrapLockTimeout, PostgresSourceEvidenceRepository
from services.source_ingestion.test_pg_store import real_pg_tables  # noqa: F401


class _CapturingConn:
    """Forwards to a real connection, recording SQL; ``fail_first_alter`` injects one LockNotAvailable."""

    def __init__(self, conn: Any, log: list[str], state: dict[str, Any]) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_log", log)
        object.__setattr__(self, "_state", state)

    def execute(self, sql, *args, **kwargs):
        self._log.append(" ".join(str(sql).split()))
        if self._state.get("fail_alter", 0) > 0 and str(sql).lstrip().upper().startswith("ALTER TABLE"):
            self._state["fail_alter"] -= 1
            import psycopg.errors

            raise psycopg.errors.LockNotAvailable("injected lock timeout")
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        setattr(self._conn, name, value)


@pytest.fixture
def capture(monkeypatch):
    log: list[str] = []
    state: dict[str, Any] = {}
    original = PostgresSourceEvidenceRepository._connect

    def connect(self):
        return _CapturingConn(original(self), log, state)

    monkeypatch.setattr(PostgresSourceEvidenceRepository, "_connect", connect)
    return log, state


def _ddl(log: list[str]) -> list[str]:
    return [s for s in log if s.upper().startswith(("ALTER TABLE", "COMMENT ON", "CREATE INDEX IF NOT EXISTS"))]


def _hold_row_exclusive(dsn: str, table: str):
    import psycopg

    conn = psycopg.connect(dsn)
    conn.execute("BEGIN")
    conn.execute(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE")
    return conn


def test_current_schema_issues_no_alter_no_nonconcurrent_index_and_takes_no_lock(real_pg_tables, capture, monkeypatch):
    dsn, table = real_pg_tables
    log, _ = capture
    first = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    assert first.startup_facts["ddl_skipped"] is False
    log.clear()
    holder = _hold_row_exclusive(dsn, table)
    monkeypatch.setenv(pg_store.DDL_LOCK_TIMEOUT_ENV, "0.2")
    monkeypatch.setenv(pg_store.DDL_LOCK_BUDGET_ENV, "0.5")
    try:
        # An ALTER (ACCESS EXCLUSIVE) or CREATE INDEX (SHARE) would wait on the held lock and fail the budget.
        second = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    finally:
        holder.rollback()
        holder.close()
    assert _ddl(log) == []
    assert not any("CREATE INDEX IF NOT EXISTS" in s or "ALTER TABLE" in s for s in log)
    assert second.startup_facts["ddl_skipped"] is True
    assert second.startup_facts["ddl_attempts"] == 0
    assert second.startup_facts["ddl_statements"] == []
    assert "ddl_expression_drift" not in second.startup_facts


def test_missing_column_still_issues_alter(real_pg_tables, capture):
    dsn, table = real_pg_tables
    log, _ = capture
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"DROP INDEX IF EXISTS {table.split('.')[0]}.source_evidence_linked_types_idx")
        conn.execute(f"ALTER TABLE {table} DROP COLUMN evidence_link_type")
    log.clear()
    repo = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    alters = [s for s in log if s.startswith("ALTER TABLE")]
    assert len(alters) == 1 and "ADD COLUMN IF NOT EXISTS evidence_link_type" in alters[0]
    assert "DROP COLUMN" not in alters[0]
    assert any("CREATE INDEX IF NOT EXISTS source_evidence_summary_idx" in s for s in log) is True
    assert repo.startup_facts["ddl_skipped"] is False
    assert "alter_table" in repo.startup_facts["ddl_statements"]


def test_stale_marker_rewrites_verification_columns(real_pg_tables, capture):
    dsn, table = real_pg_tables
    log, _ = capture
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"COMMENT ON COLUMN {table}.evidence_verified IS 'old'")
    log.clear()
    repo = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    alters = [s for s in log if s.startswith("ALTER TABLE")]
    assert len(alters) == 1 and "DROP COLUMN evidence_verified, ADD COLUMN" in alters[0]
    assert "alter_table" in repo.startup_facts["ddl_statements"]
    again = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    assert again.startup_facts["ddl_skipped"] is True


def test_lock_not_available_on_first_attempt_is_retried(real_pg_tables, capture, monkeypatch):
    dsn, table = real_pg_tables
    log, state = capture
    sleeps: list[float] = []
    monkeypatch.setattr(pg_store.time, "sleep", lambda s: sleeps.append(s) if s >= 0.5 else None)
    state["fail_alter"] = 1
    repo = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    assert len([s for s in log if s.startswith("ALTER TABLE")]) == 2
    assert sleeps == [0.5]
    assert repo.startup_facts["ddl_attempts"] >= 2
    assert repo.startup_facts["ddl_skipped"] is False
    assert "ddl_lock_wait_s" in repo.startup_facts


def test_lock_held_past_budget_fails_with_typed_error(real_pg_tables, monkeypatch):
    dsn, table = real_pg_tables
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN evidence_link_type")
    monkeypatch.setenv(pg_store.DDL_LOCK_TIMEOUT_ENV, "0.2")
    monkeypatch.setenv(pg_store.DDL_LOCK_BUDGET_ENV, "1.5")
    holder = _hold_row_exclusive(dsn, table)
    started = time.monotonic()
    try:
        with pytest.raises(EvidenceBootstrapLockTimeout) as excinfo:
            PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    finally:
        holder.rollback()
        holder.close()
    elapsed = time.monotonic() - started
    err = excinfo.value
    assert err.attempts >= 2
    assert err.budget_s == 1.5
    assert 0.5 <= elapsed < 1.5 + 3  # stops inside the stated budget (plus one attempt), never the old unbounded wait
    assert "1.5s bootstrap budget" in str(err)


def test_retry_succeeds_when_lock_released_within_budget(real_pg_tables, monkeypatch):
    dsn, table = real_pg_tables
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN evidence_link_type")
    monkeypatch.setenv(pg_store.DDL_LOCK_TIMEOUT_ENV, "0.2")
    monkeypatch.setenv(pg_store.DDL_LOCK_BUDGET_ENV, "20")
    holder = _hold_row_exclusive(dsn, table)
    threading.Timer(1.0, lambda: (holder.rollback(), holder.close())).start()
    repo = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    assert repo.startup_facts["ddl_attempts"] >= 2
    assert repo.startup_facts["ddl_statements"][0] == "alter_table"
