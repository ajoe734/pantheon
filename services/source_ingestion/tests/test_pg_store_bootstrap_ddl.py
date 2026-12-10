"""Startup DDL must not take table locks when source_evidence is already current
(SOURCE-INGEST-EVIDENCE-STARTUP-DDL-NO-EXCLUSIVE-LOCK-20261201).

Real PostgreSQL: statements are captured through a connection proxy; a ROW EXCLUSIVE lock held by another
transaction (an open writer) blocks ALTER TABLE (ACCESS EXCLUSIVE) and non-concurrent CREATE INDEX (SHARE), so a
bootstrap that completes against it provably issued neither.
"""

from __future__ import annotations

import json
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
        text = " ".join(str(sql).split())
        if text.upper().startswith("SET LOCK_TIMEOUT"):
            self._state["current_lock_timeout_ms"] = int(text.split("'")[1].removesuffix("ms"))
        if self._state.get("fail_alter", 0) > 0 and str(sql).lstrip().upper().startswith("ALTER TABLE"):
            self._state["fail_alter"] -= 1
            clock = self._state.get("fake_clock")
            if clock is not None:  # a held lock: the attempt waits its whole lock_timeout, on the fake clock
                waited_ms = self._state["current_lock_timeout_ms"]
                self._state.setdefault("lock_timeouts_ms", []).append(waited_ms)
                clock[0] += waited_ms / 1000.0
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


def _fake_lock_clock(monkeypatch, state: dict[str, Any]) -> tuple[list[float], list[float]]:
    """Fake pg_store clock; a sleep advances it. An ALTER fails after waiting its lock_timeout on this clock."""
    clock = [1000.0]
    sleeps: list[float] = []

    class _Time:
        monotonic = staticmethod(lambda: clock[0])

        @staticmethod
        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        def __getattr__(self, name):
            import time as real_time

            return getattr(real_time, name)

    monkeypatch.setattr(pg_store, "time", _Time())
    state["fake_clock"] = clock
    state["fail_alter"] = 10**6
    return clock, sleeps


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
    # The current-schema check is a catalog read: no temp reference table or any other table DDL.
    assert not any(s.upper().startswith(("DROP TABLE", "CREATE TEMP", "CREATE TABLE IF NOT EXISTS PG_TEMP")) for s in log)
    assert not any("TEMP TABLE" in s.upper() for s in log)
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


def test_lock_held_past_budget_fails_with_typed_error(real_pg_tables, capture, monkeypatch):
    dsn, table = real_pg_tables
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN evidence_link_type")
    monkeypatch.setenv(pg_store.DDL_LOCK_TIMEOUT_ENV, "0.2")
    monkeypatch.setenv(pg_store.DDL_LOCK_BUDGET_ENV, "1.5")
    _, state = capture
    clock, sleeps = _fake_lock_clock(monkeypatch, state)  # the lock is held for the whole budget
    start = clock[0]
    with pytest.raises(EvidenceBootstrapLockTimeout) as excinfo:
        PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    err = excinfo.value
    assert err.attempts >= 2
    assert err.budget_s == 1.5
    # Stops inside the stated budget (never the old unbounded wait): every simulated lock wait and backoff together
    # stay within it, and every attempt's lock_timeout was clamped to the 0.2 s configured value.
    assert clock[0] - start <= 1.5 + 1e-9
    assert max(state["lock_timeouts_ms"]) <= 200
    assert len(state["lock_timeouts_ms"]) == err.attempts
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


def test_expression_drift_is_reported_from_the_catalog_without_ddl(real_pg_tables, capture):
    dsn, table = real_pg_tables
    log, _ = capture
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"DROP INDEX IF EXISTS {table.split('.')[0]}.source_evidence_summary_idx")
        conn.execute(
            f"ALTER TABLE {table} DROP COLUMN evidence_link_type, ADD COLUMN evidence_link_type TEXT "
            "GENERATED ALWAYS AS (COALESCE(payload->'metadata'->>'link_type', 'other')) STORED"
        )
        conn.execute(f"CREATE INDEX source_evidence_summary_idx ON {table} (evidence_tenant_id)")
    log.clear()
    repo = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    assert repo.startup_facts["ddl_skipped"] is True
    assert repo.startup_facts["ddl_expression_drift"] == ["evidence_link_type"]
    assert not any("TEMP TABLE" in s.upper() or s.upper().startswith(("DROP TABLE", "ALTER TABLE")) for s in log)


def test_budget_shorter_than_one_lock_timeout_bounds_the_wait(real_pg_tables, capture, monkeypatch):
    """Review repro: lock_timeout 0.8 s with a 0.2 s budget used to wait the full 0.8 s."""
    dsn, table = real_pg_tables
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN evidence_link_type")
    monkeypatch.setenv(pg_store.DDL_LOCK_TIMEOUT_ENV, "0.8")
    monkeypatch.setenv(pg_store.DDL_LOCK_BUDGET_ENV, "0.2")
    _, state = capture
    clock, sleeps = _fake_lock_clock(monkeypatch, state)
    start = clock[0]
    with pytest.raises(EvidenceBootstrapLockTimeout) as excinfo:
        PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    assert excinfo.value.attempts == 1
    assert excinfo.value.waited_s == pytest.approx(0.2)
    # The one attempt's lock_timeout was clamped to the 0.2 s budget, never the 0.8 s lock_timeout, and no backoff slept.
    assert state["lock_timeouts_ms"] == [200]
    assert sleeps == []
    assert clock[0] - start == pytest.approx(0.2)


def test_late_attempt_is_clamped_to_the_remaining_budget(real_pg_tables, monkeypatch):
    """lock_timeout 0.5 s, budget 1.2 s: attempt 0.5 s, backoff 0.35 s, then only ~0.35 s is left for attempt two."""
    dsn, table = real_pg_tables
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN evidence_link_type")
    monkeypatch.setenv(pg_store.DDL_LOCK_TIMEOUT_ENV, "0.5")
    monkeypatch.setenv(pg_store.DDL_LOCK_BUDGET_ENV, "1.2")
    holder = _hold_row_exclusive(dsn, table)
    try:
        with pytest.raises(EvidenceBootstrapLockTimeout) as excinfo:
            PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    finally:
        holder.rollback()
        holder.close()
    err = excinfo.value
    assert err.attempts == 2
    assert 1.0 <= err.waited_s < 1.2 + 0.15


def test_budget_unit_clamps_timeout_and_backoff(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(pg_store.time, "monotonic", lambda: clock[0])
    budget = pg_store._DdlLockBudget(timeout_s=5.0, budget_s=3.0)
    assert budget.attempt_timeout() == 3.0
    clock[0] += 2.8  # first attempt waited 2.8 s
    assert budget.next_backoff() == pytest.approx(0.1)  # half of the 0.2 s left, not the 0.5 s backoff
    clock[0] += 0.1
    assert budget.attempt_timeout() == pytest.approx(0.1)  # late attempt clamped to the remainder, not 5 s
    clock[0] += 0.1
    assert budget.attempt_timeout() is None
    assert budget.next_backoff() is None


def test_failed_bootstrap_stage_line_records_attempts_wait_and_budget(real_pg_tables, monkeypatch):
    from services.source_ingestion.runtime import StartupClock

    dsn, table = real_pg_tables
    PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN evidence_link_type")
    monkeypatch.setenv(pg_store.DDL_LOCK_TIMEOUT_ENV, "0.2")
    monkeypatch.setenv(pg_store.DDL_LOCK_BUDGET_ENV, "0.5")
    lines: list[dict[str, Any]] = []
    clock = StartupClock(emit=True)
    monkeypatch.setattr(clock, "_write", lambda payload: lines.append(json.loads(json.dumps(payload, default=str))))
    holder = _hold_row_exclusive(dsn, table)
    try:
        with pytest.raises(EvidenceBootstrapLockTimeout):
            with clock.stage("evidence_repository"):
                PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True, startup_replay=False)
    finally:
        holder.rollback()
        holder.close()
    (line,) = [entry for entry in lines if entry.get("stage") == "evidence_repository"]
    assert line["event"] == "source_ingest_startup_stage"
    assert line["error"] == "EvidenceBootstrapLockTimeout"
    assert line["ddl_skipped"] is False
    assert line["ddl_failed_statement"] == "alter_table"
    assert line["ddl_attempts"] >= 2
    assert 0 < line["ddl_lock_wait_s"] < 0.5 + 0.15
    assert line["ddl_lock_timeout_s"] == 0.2
    assert line["ddl_lock_budget_s"] == 0.5
    assert line["ddl_statements"] == []
