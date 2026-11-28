"""Deterministic idle-cost budgets; no wall-clock performance assertions."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
import sys
from uuid import uuid4

import pytest

from services.trade_journey import projection_store as ps
from services.trade_journey.lifecycle_projector import RelationalLifecycleProjector, StaleOpenSweeper
from services.trade_journey.projection_migration import sql_reclassify_batch_runner
from services.trade_journey.test_lifecycle_projector import _RecordingRelationalStore, lifecycle_rows
from services.trade_journey.test_projection_store import _ephemeral_pg_cluster, postgres_dsn  # noqa: F401


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.conn.statements.append((sql, params))
        if self.conn.fail:
            self.conn.fail = False
            raise OSError("connection lost")
        if "DELETE FROM" in sql:
            after, ceiling, types, limit = params
            rows = [r for r in self.conn.receipts if after < r[0] <= ceiling
                    and r[1] == "ignored" and r[2] not in types
                    and r[3] == r[4] == "" and r[0] not in self.conn.locked][:limit]
            self.rows = [(r[0],) for r in rows]
            self.conn.receipts[:] = [r for r in self.conn.receipts if r not in rows]
        else:
            self.rows = []

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, receipts=()):
        self.receipts = list(receipts)
        self.statements = []
        self.locked = set()
        self.closed = False
        self.fail = False
        self.commits = 0

    def cursor(self):
        return Cursor(self)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


# Recorded regression set: seq, disposition, source type, journey, loop.
# Includes excluded lifecycle/retry/quarantine/link rows and a sequence gap.
RECEIPTS = (
    (1, "applied", "trade_decision", "j", "l"),
    (2, "ignored", "heartbeat", "", ""),
    (3, "ignored", "order_filled", "", ""),
    (4, "quarantined", "heartbeat", "", ""),
    (5, "ignored", "infrastructure_health", "", ""),
    (6, "ignored", "heartbeat", "linked", ""),
    (7, "ignored", "heartbeat", "", "linked"),
    (9, "ignored", "heartbeat", "", ""),
    (10, "ignored", "heartbeat", "", ""),
    (12, "ignored", "heartbeat", "", ""),
)


def store_with_connections(connections):
    calls = []

    def connect(dsn, **kwargs):
        calls.append(kwargs)
        return connections[len(calls) - 1]

    return ps.ProjectionStore("postgresql://fake", connect=connect, reuse_connections=True), calls


def mock_ceiling(monkeypatch, value):
    def ceiling(*args, **kwargs):
        assert kwargs["require_controller_checkpoint"] is True
        return {"safe_ingested_seq": value[0], "consumer_checkpoints": {"slow": value[0]}}

    monkeypatch.setattr(ps, "_resolve_safe_ceiling_sync", lambda *a, **k: {
        "safe_ingested_seq": value[0], "consumer_checkpoints": {"slow": value[0]}})

    async def async_ceiling(*args, **kwargs):
        return ceiling(*args, **kwargs)

    monkeypatch.setattr("services.telemetry.heartbeat_retention.resolve_safe_ingested_seq_ceiling", async_ceiling)


def receipt_statements(conn):
    return [(sql, params) for sql, params in conn.statements if ".event_receipts" in sql]


def test_idle_ticks_count_writes_connections_and_receipt_statements(monkeypatch):
    clock = Clock()
    conn = Connection([(1, "applied", "trade_decision", "j", "l")])
    store, connects = store_with_connections([conn])
    mock_ceiling(monkeypatch, [100])
    recording = _RecordingRelationalStore()
    original = recording.execute_batch_transaction

    def transaction(*args):
        with store._connect_db() as leased:
            leased.cursor().execute("UPDATE controller")
            return original(*args)

    recording.execute_batch_transaction = transaction
    projector = RelationalLifecycleProjector(recording, monotonic_clock=clock)
    pruner = ps.NonLifecycleReceiptPruneJob(store, clock=clock)
    sweeper = StaleOpenSweeper(sql_reclassify_batch_runner(store._connect_db), clock=clock)

    async def ticks():
        for second in range(61):
            clock.now = second
            projector.record_poll(source_high_watermark=100, source_frontier_seq=100, backlog=0, mode="live")
            await pruner.maybe_prune()
            await sweeper.maybe_sweep()

    asyncio.run(ticks())
    assert len(recording.mutations) == 3  # t=0,30,60
    assert len(connects) == 1
    assert len(receipt_statements(conn)) == 1  # startup scan only
    assert len([q for q, _ in conn.statements if "WITH candidates AS" in q and "journeys" in q]) == 7
    assert connects[0]["options"] == "-c statement_timeout=10000 -c lock_timeout=10000"
    assert any("SET statement_timeout = 15000" in q for q, _ in conn.statements)
    assert any("SET statement_timeout = 10000" in q for q, _ in conn.statements)
    store.close()
    assert conn.closed


@pytest.mark.parametrize("change", ["checkpoint", "backlog", "mode", "high", "error"])
def test_controller_changes_write_immediately(change):
    clock = Clock()
    recording = _RecordingRelationalStore()
    projector = RelationalLifecycleProjector(recording, monotonic_clock=clock)
    poll = dict(source_high_watermark=5, source_frontier_seq=5, backlog=0, mode="live")
    projector.record_poll(**poll)
    clock.now = 1
    if change == "checkpoint":
        projector._controller_state = replace(projector._controller(), checkpoint_seq=4)
    elif change == "backlog":
        poll["backlog"] = 1
    elif change == "mode":
        poll["mode"] = "recovery"
    elif change == "high":
        poll["source_high_watermark"] = 6
    else:
        projector.record_source_failure("connection lost")
        assert len(recording.mutations) == 2
    projector.record_poll(**poll)
    assert len(recording.mutations) == (3 if change == "error" else 2)
    assert recording.mutations[-1].error_message == ""


def test_successful_projection_resets_heartbeat_without_suppressing_later_poll():
    clock = Clock()
    recording = _RecordingRelationalStore()
    projector = RelationalLifecycleProjector(recording, monotonic_clock=clock)
    projector.project_records(lifecycle_rows()[:1], mode="live", source_high_watermark=1)
    clock.now = 29
    projector.record_poll(source_high_watermark=1, backlog=0, mode="live", source_frontier_seq=1)
    assert len(recording.mutations) == 1
    clock.now = 30
    projector.record_poll(source_high_watermark=1, backlog=0, mode="live", source_frontier_seq=1)
    assert len(recording.mutations) == 2


def test_incremental_prune_daily_retry_locks_and_slow_ceiling(monkeypatch):
    clock = Clock()
    ceiling = [9]
    mock_ceiling(monkeypatch, ceiling)
    conn = Connection(RECEIPTS)
    conn.locked.add(2)
    store, connects = store_with_connections([conn])
    job = ps.NonLifecycleReceiptPruneJob(store, clock=clock, batch_size=1, max_batches_per_run=1)

    async def run():
        assert (await job.run_once()).examined_ingested_seq == 5
        clock.now = 10
        assert (await job.run_once()).examined_ingested_seq == 9
        clock.now = 20
        assert (await job.run_once()).rows_deleted == 0
        assert [p[0] for _, p in receipt_statements(conn)] == [0, 5]
        conn.locked.clear()
        ceiling[0] = 12
        clock.now = 30
        assert (await job.run_once()).examined_ingested_seq == 10
        clock.now = 40
        assert (await job.run_once()).examined_ingested_seq == 12
        clock.now = 86399
        assert (await job.run_once()).rows_deleted == 0
        assert 2 in [r[0] for r in conn.receipts]
        clock.now = 86400
        assert (await job.run_once()).rows_deleted == 1
        assert receipt_statements(conn)[-1][1][0] == 0
        clock.now = 86410
        await job.run_once()  # finish the daily scan
        before = len(receipt_statements(conn))
        clock.now = 86420
        await job.run_once()
        assert len(receipt_statements(conn)) == before
        # Restart deliberately forgets process-local cursor.
        restarted = ps.NonLifecycleReceiptPruneJob(store, clock=clock)
        await restarted.run_once()
        assert receipt_statements(conn)[-1][1][0] == 0

    asyncio.run(run())
    assert {r[0] for r in RECEIPTS} - {r[0] for r in conn.receipts} == {2, 5, 9, 10, 12}
    assert len(connects) == 1
    store.close()


def test_connection_error_reopens_on_next_tick_without_replaying_write(monkeypatch):
    first, second = Connection(), Connection()
    store, connects = store_with_connections([first, second])
    with store._connect_db():
        pass
    first.fail = True
    with pytest.raises(OSError, match="connection lost"):
        with store._connect_db() as conn:
            conn.cursor().execute("UPDATE controller")
    assert first.closed and len(connects) == 1
    with store._connect_db() as conn:
        assert conn is second
    second.closed = True
    store.close()
    assert len(connects) == 2


class AsyncConnection:
    def __init__(self, conn):
        self.conn = conn

    def is_closed(self):
        return self.conn.closed

    def transaction(self):
        return nullcontext()

    async def execute(self, query, *args, **kwargs):
        self.conn.cursor().execute(query, args)

    async def fetch(self, query, *args, **kwargs):
        cursor = self.conn.cursor()
        cursor.execute(query, args)
        return [{"ingested_seq": r[0]} for r in cursor.fetchall()]

    async def close(self):
        self.conn.close()


def test_async_job_idle_cursor_connection_retry_and_shutdown(monkeypatch):
    clock = Clock()
    first, second = Connection(RECEIPTS), Connection()
    connects = []

    async def connect(dsn):
        conn = [first, second][len(connects)]
        connects.append(conn)
        return AsyncConnection(conn)

    monkeypatch.setitem(sys.modules, "asyncpg", SimpleNamespace(connect=connect))
    mock_ceiling(monkeypatch, [12])
    job = ps.NonLifecycleReceiptPruneJob("postgresql://fake", clock=clock)

    async def run():
        assert (await job.run_once()).rows_deleted == 5
        for tick in range(10, 70, 10):
            clock.now = tick
            assert await job.maybe_prune()
        assert len(connects) == 1 and len(receipt_statements(first)) == 1
        first.fail = True
        clock.now = 86400
        assert not await job.maybe_prune()
        assert first.closed
        clock.now += 10
        assert await job.maybe_prune()
        assert len(connects) == 2
        assert receipt_statements(second)[0][1][0] == 0
        await job.stop()
        assert second.closed

    asyncio.run(run())


# Frozen pre-change candidate/delete statement, returning IDs for parity.
LEGACY_PRUNE_SQL = """
WITH candidates AS (
    SELECT event_id, ingested_seq FROM {schema}.event_receipts
    WHERE ingested_seq > %s AND ingested_seq <= %s
      AND disposition = 'ignored'
      AND NOT (source_event_type = ANY(%s::text[]))
      AND journey_id = '' AND loop_run_id = ''
    ORDER BY ingested_seq ASC LIMIT %s FOR UPDATE SKIP LOCKED
)
DELETE FROM {schema}.event_receipts r USING candidates
WHERE r.event_id = candidates.event_id RETURNING r.event_id, r.ingested_seq
"""


@pytest.mark.parametrize("async_job", [False, True])
def test_postgres_legacy_deletion_parity_and_daily_skip_locked_retry(postgres_dsn, async_job):
    import psycopg

    schema = "idle_cost_" + uuid4().hex[:10]
    store = ps.ProjectionStore(postgres_dsn, schema=schema, bootstrap=True, reuse_connections=True)
    clock = Clock()
    locked = psycopg.connect(postgres_dsn)
    job = ps.NonLifecycleReceiptPruneJob(
        postgres_dsn if async_job else store, projection_schema=schema,
        clock=clock, batch_size=2, max_batches_per_run=1,
    )
    try:
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f"INSERT INTO {schema}.controller (controller_id, tenant_scope, environment_scope, "
                         "checkpoint_seq) VALUES ('slow', '*', '*', 12)")
            for seq, disposition, event_type, journey, loop in RECEIPTS:
                conn.execute(f"INSERT INTO {schema}.event_receipts (event_id, ingested_seq, fingerprint, "
                             "tenant_id, environment, journey_id, loop_run_id, source_event_type, "
                             "created_at, disposition) VALUES (%s,%s,'fp','tenant','paper',%s,%s,%s,now(),%s)",
                             (f"e{seq}", seq, journey, loop, event_type, disposition))
        # Run today's full-pass algorithm and roll it back, preserving the same
        # exact recorded input for the incremental replay.
        with psycopg.connect(postgres_dsn) as conn:
            legacy_deleted = set()
            after = 0
            while True:
                rows = conn.execute(LEGACY_PRUNE_SQL.format(schema=schema),
                                    (after, 12, list(ps.CANONICAL_LIFECYCLE_EVENT_TYPES), 2)).fetchall()
                legacy_deleted.update(r[0] for r in rows)
                if len(rows) < 2:
                    break
                after = max(r[1] for r in rows)
            conn.rollback()
        locked.execute(f"SELECT * FROM {schema}.event_receipts WHERE event_id='e2' FOR UPDATE")

        async def replay():
            for tick in range(4):
                clock.now = tick * 10
                await job.run_once()
            with psycopg.connect(postgres_dsn) as conn:
                remaining = {r[0] for r in conn.execute(f"SELECT event_id FROM {schema}.event_receipts")}
            assert "e2" in remaining
            assert {f"e{r[0]}" for r in RECEIPTS} - remaining == legacy_deleted - {"e2"}
            locked.rollback()
            clock.now = 86399
            assert (await job.run_once()).rows_deleted == 0
            clock.now = 86400
            assert (await job.run_once()).rows_deleted == 1
            with psycopg.connect(postgres_dsn) as conn:
                remaining = {r[0] for r in conn.execute(f"SELECT event_id FROM {schema}.event_receipts")}
            assert {f"e{r[0]}" for r in RECEIPTS} - remaining == legacy_deleted == {"e2", "e5", "e9", "e10", "e12"}
            await job.stop()

        asyncio.run(replay())
    finally:
        locked.close()
        store.close()
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


def test_postgres_reused_session_timeouts_transactions_and_reconnect(postgres_dsn):
    import psycopg

    connects = []

    def connect(dsn, **kwargs):
        conn = psycopg.connect(dsn, **kwargs)
        connects.append(conn)
        return conn

    store = ps.ProjectionStore(postgres_dsn, connect=connect, reuse_connections=True,
                               statement_timeout_seconds=2, lock_timeout_seconds=1)
    try:
        with store._connect_db() as conn:
            pid = conn.info.backend_pid
            assert conn.execute("SHOW statement_timeout").fetchone() == ("2s",)
            assert conn.execute("SHOW lock_timeout").fetchone() == ("1s",)
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        with store._connect_db(statement_timeout_seconds=15) as conn:
            assert conn.info.backend_pid == pid
            assert conn.execute("SHOW statement_timeout").fetchone() == ("15s",)
            assert conn.execute("SHOW lock_timeout").fetchone() == ("1s",)
            conn.execute("SELECT set_config('statement_timeout', '100ms', true)")
        with store._connect_db() as conn:
            assert conn.execute("SHOW statement_timeout").fetchone() == ("2s",)
            conn.execute("CREATE TEMP TABLE rollback_probe (id int)")
        with pytest.raises(ValueError):
            with store._connect_db() as conn:
                conn.execute("INSERT INTO rollback_probe VALUES (1)")
                raise ValueError("abort transaction")
        assert connects[0].closed
        with store._connect_db() as conn:
            assert conn.info.backend_pid != pid
        assert len(connects) == 2
        with psycopg.connect(postgres_dsn) as killer:
            killer.execute("SELECT pg_terminate_backend(%s)", (conn.info.backend_pid,))
        with pytest.raises(psycopg.OperationalError):
            with store._connect_db() as conn:
                conn.execute("SELECT 1")
        with store._connect_db() as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)
        assert len(connects) == 3
    finally:
        store.close()


def test_worker_reuses_source_sessions_for_all_idle_ticks(monkeypatch):
    from services.trade_journey import lifecycle_projector as lp

    clock = Clock()
    connects = []

    class SourceConnection:
        closed = False
        fail = False

        async def fetchrow(self, query):
            return None

        async def fetchval(self, query, *args):
            if self.fail:
                raise OSError("source connection lost")
            return 0

        async def fetch(self, query, *args):
            return []

        async def add_listener(self, *args):
            pass

        def is_closed(self):
            return self.closed

        async def close(self):
            self.closed = True

    async def connect(dsn):
        conn = SourceConnection()
        connects.append(conn)
        return conn

    monkeypatch.setitem(sys.modules, "asyncpg", SimpleNamespace(connect=connect))
    source = lp.PostgresLifecycleSource("postgresql://fake", reuse_connections=True)
    recording = _RecordingRelationalStore()
    projector = lp.RelationalLifecycleProjector(recording, monotonic_clock=clock)

    async def wait(timeout):
        clock.now += 1

    source.wait = wait
    monkeypatch.setattr(lp, "PostgresLifecycleSource", lambda *a, **k: source)
    monkeypatch.setattr(lp, "_configured_relational_projector", lambda: projector)
    monkeypatch.setattr(lp, "_configured_sweeper", lambda *a: None)
    monkeypatch.setattr(lp, "_configured_receipt_pruner", lambda *a: None)
    monkeypatch.setenv("TELEMETRY_DB_DSN", "postgresql://fake")
    monkeypatch.setenv("LIFECYCLE_PROJECTOR_MAX_TICKS", "61")
    assert asyncio.run(lp.run_worker()) == 0
    assert len(connects) == 2  # one read session and one LISTEN session
    assert len(recording.mutations) == 3
    assert all(c.closed for c in connects)

    async def retry():
        await source.high_watermark()
        connects[-1].fail = True
        with pytest.raises(OSError, match="source connection lost"):
            await source.high_watermark()
        assert connects[-1].closed
        await source.fetch_after(0, limit=10)
        assert len(connects) == 4
        await source.close()
        assert connects[-1].closed

    asyncio.run(retry())


def test_retained_source_window_below_checkpoint_still_has_only_heartbeat_writes():
    clock = Clock()
    recording = _RecordingRelationalStore()
    projector = RelationalLifecycleProjector(recording, monotonic_clock=clock)
    projector.record_poll(source_high_watermark=100, backlog=0, mode="live", source_frontier_seq=100)
    for tick in range(1, 61):
        clock.now = tick
        projector.record_poll(source_high_watermark=0, backlog=0, mode="live")
    assert len(recording.mutations) == 3
    assert projector.checkpoint == 100


@pytest.mark.parametrize("high,frontier", [(100, -1), (50, 80)])
def test_heartbeat_does_not_hide_invalid_source_frontier(high, frontier):
    recording = _RecordingRelationalStore()
    projector = RelationalLifecycleProjector(recording, monotonic_clock=Clock())
    projector.record_poll(source_high_watermark=100, backlog=0, mode="live", source_frontier_seq=100)

    def reject(*args):
        raise ValueError("invalid source frontier reached the transaction validator")

    recording.execute_batch_transaction = reject
    with pytest.raises(ValueError, match="source frontier"):
        projector.record_poll(source_high_watermark=high, backlog=0, mode="live", source_frontier_seq=frontier)
