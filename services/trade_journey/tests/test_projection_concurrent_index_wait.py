"""PROJECTION-CONCURRENT-INDEX-WAIT-R2-20261201.

CREATE/DROP INDEX CONCURRENTLY wait on other transactions through lock waits
(table lockers, then every older snapshot in the database), so the 30 s
transactional lock_timeout failed the Root 39 bootstrap. The concurrent step now
runs under one absolute budget, repairs only INVALID indexes its own migration
statements name, and fails closed with a named index and phase.

These tests run on disposable PostgreSQL with the recorded projection schema and
158131 generated journey rows (the hosted row count).
"""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import pytest

from services.trade_journey.projection_store import (
    MIGRATIONS_DIR,
    ProjectionConcurrentIndexError,
    ProjectionStore,
    _concurrent_index_name,
)
from services.trade_journey.test_projection_store import (  # noqa: F401  (fixtures)
    _ephemeral_pg_cluster,
    postgres_dsn,
)

FIRST = "idx_journeys_tenant_env_last_occurred_journey"
STATUS = "idx_journeys_tenant_env_status_last_occurred_journey"
CREATED_FIRST = "idx_journeys_tenant_env_first_occurred_journey"
CREATED_STATUS = "idx_journeys_tenant_env_status_first_occurred_journey"
HOSTED_JOURNEY_ROWS = 158131


def _schema_state(dsn: str, schema: str) -> dict[str, tuple[bool, int]]:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT c.relname, i.indisvalid, c.oid::int FROM pg_index i "
            "JOIN pg_class c ON c.oid=i.indexrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s",
            (schema,),
        ).fetchall()
    return {name: (valid, oid) for name, valid, oid in rows}


def _assert_all_valid_no_ccnew(dsn: str, schema: str) -> dict[str, tuple[bool, int]]:
    state = _schema_state(dsn, schema)
    assert FIRST in state and STATUS in state
    assert CREATED_FIRST in state and CREATED_STATUS in state
    assert all(valid for valid, _ in state.values()), state
    assert not [name for name in state if "_cc" in name], state
    return state


@pytest.fixture
def prepared_schema(postgres_dsn: str, request):
    """Recorded schema + 158131 rows, with either the 004 or 005 indexes absent."""
    import psycopg

    schema = f"test_cidx_{uuid4().hex[:8]}"
    ProjectionStore(postgres_dsn, schema=schema, bootstrap=False).bootstrap_schema()
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute(
            f"""
            INSERT INTO {schema}.journeys
              (tenant_id, environment, journey_id, status, first_occurred_at,
               last_occurred_at, first_ingested_seq, last_ingested_seq,
               current_identity_summary, evidence_summary, diagnostic_summary)
            SELECT 'default', 'paper', 'cidx-' || n,
              CASE WHEN n % 2 = 0 THEN 'no_order' ELSE 'open' END,
              '2026-11-16T00:00:00Z'::timestamptz,
              '2026-11-18T00:00:00Z'::timestamptz + n * interval '1 second',
              n, n, '{{"identifiers": {{"journey_id": "cidx"}}}}'::jsonb,
              '{{}}'::jsonb, '{{}}'::jsonb
            FROM generate_series(1, {HOSTED_JOURNEY_ROWS}) n
            """
        )
        missing = ((CREATED_FIRST, CREATED_STATUS) if getattr(request, "param", None) == "005"
                   else (FIRST, STATUS))
        for name in missing:
            conn.execute(f"DROP INDEX {schema}.{name}")
    assert not set(missing) & _schema_state(postgres_dsn, schema).keys()
    try:
        yield schema
    finally:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


class _OldSnapshot:
    """Another session's open REPEATABLE READ transaction that has read journeys."""

    def __init__(self, dsn: str, schema: str) -> None:
        import psycopg

        self.conn = psycopg.connect(dsn)
        self.conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        self.conn.execute(f"SELECT count(*) FROM {schema}.journeys").fetchone()

    def release(self) -> None:
        self.conn.rollback()
        self.conn.close()


def _wait_until_waiting(dsn: str, *, timeout: float = 15.0) -> None:
    """Block until a CONCURRENTLY statement waits on a transaction (virtualxid)."""
    import psycopg

    deadline = time.monotonic() + timeout
    with psycopg.connect(dsn, autocommit=True) as mon:
        while time.monotonic() < deadline:
            row = mon.execute(
                "SELECT 1 FROM pg_stat_activity WHERE pid <> pg_backend_pid() "
                "AND wait_event_type='Lock' AND wait_event='virtualxid' "
                "AND query ILIKE '%INDEX CONCURRENTLY%'"
            ).fetchone()
            if row:
                return
            time.sleep(0.1)
    raise AssertionError("no CONCURRENTLY statement was waiting on another transaction")


def _cancelled_create(dsn: str, schema: str, name: str, columns: str) -> None:
    """Leave `name` INVALID exactly as a cancelled CREATE INDEX CONCURRENTLY does."""
    import psycopg

    blocker = _OldSnapshot(dsn, schema)
    try:
        with psycopg.connect(
            dsn, autocommit=True, options="-c statement_timeout=1000 -c lock_timeout=0"
        ) as conn:
            with pytest.raises(psycopg.errors.QueryCanceled):
                conn.execute(f"CREATE INDEX CONCURRENTLY {name} ON {schema}.journeys ({columns})")
    finally:
        blocker.release()
    assert _schema_state(dsn, schema)[name][0] is False


def _run_bootstrap(store: ProjectionStore, errors: list[BaseException]) -> None:
    try:
        store.bootstrap_schema()
    except BaseException as exc:  # noqa: BLE001
        errors.append(exc)


def _bootstrap_past_lock_timeout(dsn: str, schema: str) -> None:
    """Bootstrap while another transaction stays open 2.5 s against a 1 s lock_timeout."""
    store = ProjectionStore(
        dsn,
        schema=schema,
        bootstrap=False,
        migration_statement_timeout_seconds=30,
        migration_lock_timeout_seconds=1,
    )
    blocker = _OldSnapshot(dsn, schema)
    errors: list[BaseException] = []
    worker = threading.Thread(target=_run_bootstrap, args=(store, errors))
    worker.start()
    try:
        _wait_until_waiting(dsn)
        time.sleep(2.5)
        assert worker.is_alive(), errors
    finally:
        blocker.release()
        worker.join(timeout=30)
    assert not errors, errors


def test_migration_statements_name_their_indexes() -> None:
    names = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        for stmt in path.read_text(encoding="utf-8").split(";"):
            if (name := _concurrent_index_name(stmt)) is not None:
                names.append(name)
    assert FIRST in names and STATUS in names
    assert CREATED_FIRST in names and CREATED_STATUS in names
    assert _concurrent_index_name("SELECT 1") is None
    assert _concurrent_index_name("CREATE INDEX idx ON t (a)") is None


@pytest.mark.parametrize("prepared_schema", ["005"], indirect=True)
@pytest.mark.parametrize("cancelled", [False, True], ids=["absent", "invalid"])
def test_005_build_and_repair_wait_out_old_transaction(
    postgres_dsn: str, prepared_schema: str, cancelled: bool
) -> None:
    schema = prepared_schema
    if cancelled:
        _cancelled_create(postgres_dsn, schema, CREATED_FIRST,
                          "tenant_id, environment, first_occurred_at DESC, journey_id DESC")
    before = _schema_state(postgres_dsn, schema)
    _bootstrap_past_lock_timeout(postgres_dsn, schema)
    after = _assert_all_valid_no_ccnew(postgres_dsn, schema)
    for name, identity in before.items():
        if name == CREATED_FIRST:
            assert cancelled and after[name][1] != identity[1]
        else:
            assert after[name] == identity


def test_bootstrap_waits_out_transaction_longer_than_lock_timeout(
    postgres_dsn: str, prepared_schema: str
) -> None:
    schema = prepared_schema
    before = _schema_state(postgres_dsn, schema)
    _bootstrap_past_lock_timeout(postgres_dsn, schema)
    after = _assert_all_valid_no_ccnew(postgres_dsn, schema)
    for name, identity in before.items():  # existing indexes were not rebuilt
        assert after[name] == identity


def test_failed_concurrent_create_is_repaired_by_next_bootstrap(
    postgres_dsn: str, prepared_schema: str
) -> None:
    """Exact Root 39 state: first 004 index INVALID, status index absent."""
    schema = prepared_schema
    _cancelled_create(
        postgres_dsn, schema, FIRST, "tenant_id, environment, last_occurred_at DESC, journey_id DESC"
    )
    root39 = _schema_state(postgres_dsn, schema)
    assert root39[FIRST][0] is False and STATUS not in root39

    # The repair itself also waits on a transaction that outlives lock_timeout.
    _bootstrap_past_lock_timeout(postgres_dsn, schema)
    after = _assert_all_valid_no_ccnew(postgres_dsn, schema)
    assert after[FIRST][1] != root39[FIRST][1]  # dropped and rebuilt, not REINDEXed
    for name, identity in root39.items():
        if name != FIRST:
            assert after[name] == identity


def test_blocker_beyond_whole_bound_fails_closed_then_repairs(
    postgres_dsn: str, prepared_schema: str
) -> None:
    schema = prepared_schema
    before = _schema_state(postgres_dsn, schema)
    store = ProjectionStore(
        postgres_dsn,
        schema=schema,
        bootstrap=False,
        migration_statement_timeout_seconds=5,
        migration_lock_timeout_seconds=1,
    )
    blocker = _OldSnapshot(postgres_dsn, schema)
    try:
        # The blocker stays open for the whole call, so a bootstrap that raised did so because
        # its own total budget ran out, not because the blocker went away. The join timeout is
        # a hang guard only: it is not asserted, an unbounded wait fails through pytest.fail.
        errors: list[BaseException] = []
        worker = threading.Thread(target=_run_bootstrap, args=(store, errors))
        worker.start()
        worker.join(timeout=60)
        if worker.is_alive():
            blocker.release()
            worker.join(timeout=30)
            pytest.fail("bootstrap was not bounded while a blocker stayed open")
        assert len(errors) == 1 and isinstance(errors[0], ProjectionConcurrentIndexError), errors
        err = errors[0]
        assert err.index == FIRST and err.phase == "create"
        assert err.cleanup == "not_completed" and err.residue == (FIRST,)
        assert FIRST in str(err) and "phase=create" in str(err)

        state = _schema_state(postgres_dsn, schema)
        # Only residue: this attempt's own named INVALID index. No _ccnew, no status index.
        assert set(state) - set(before) == {FIRST}
        assert state[FIRST][0] is False
        assert STATUS not in state
    finally:
        blocker.release()

    ProjectionStore(postgres_dsn, schema=schema, bootstrap=False).bootstrap_schema()
    _assert_all_valid_no_ccnew(postgres_dsn, schema)


def _bootstrap_release_after_old_cutoff(dsn: str, schema: str) -> None:
    """Budget 50 s, lock_timeout 25 s: blocker ends past the old 25 s SQL cutoff.

    The old cutoff was budget - min(lock_timeout, budget / 2), so never before half the
    budget. Holding 25.5 s from the first observed wait is past it, and leaves about 24 s
    (less the time taken to reach that wait) to finish every index on a loaded host.
    """
    store = ProjectionStore(
        dsn,
        schema=schema,
        bootstrap=False,
        migration_statement_timeout_seconds=50,
        migration_lock_timeout_seconds=25,
    )
    blocker = _OldSnapshot(dsn, schema)
    errors: list[BaseException] = []
    worker = threading.Thread(target=_run_bootstrap, args=(store, errors))
    worker.start()
    try:
        _wait_until_waiting(dsn)
        time.sleep(25.5)
        assert worker.is_alive(), errors
    finally:
        blocker.release()
        worker.join(timeout=30)
    assert not errors, errors


def test_blocker_released_after_sql_cutoff_but_inside_total_bound_succeeds(
    postgres_dsn: str, prepared_schema: str
) -> None:
    _bootstrap_release_after_old_cutoff(postgres_dsn, prepared_schema)
    _assert_all_valid_no_ccnew(postgres_dsn, prepared_schema)


def test_repair_blocker_released_after_sql_cutoff_but_inside_total_bound_succeeds(
    postgres_dsn: str, prepared_schema: str
) -> None:
    schema = prepared_schema
    _cancelled_create(
        postgres_dsn, schema, FIRST, "tenant_id, environment, last_occurred_at DESC, journey_id DESC"
    )
    _bootstrap_release_after_old_cutoff(postgres_dsn, schema)
    _assert_all_valid_no_ccnew(postgres_dsn, schema)


def test_unexpected_invalid_index_fails_closed_without_changes(
    postgres_dsn: str, prepared_schema: str
) -> None:
    schema = prepared_schema
    stray = "idx_journeys_stray_ccnew"
    _cancelled_create(postgres_dsn, schema, stray, "tenant_id, last_occurred_at")
    before = _schema_state(postgres_dsn, schema)

    store = ProjectionStore(postgres_dsn, schema=schema, bootstrap=False)
    with pytest.raises(ProjectionConcurrentIndexError) as raised:
        store.bootstrap_schema()
    assert raised.value.phase == "preflight" and raised.value.index == stray
    assert _schema_state(postgres_dsn, schema) == before  # nothing dropped or built


def test_valid_ccnew_residue_fails_closed_unchanged(
    postgres_dsn: str, prepared_schema: str
) -> None:
    import psycopg

    schema = prepared_schema
    stray = "idx_journeys_tenant_env_last_occurred_journey_ccnew"
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute(
            f"CREATE INDEX {stray} ON {schema}.journeys "
            "(tenant_id, environment, last_occurred_at DESC, journey_id DESC)"
        )
    before = _schema_state(postgres_dsn, schema)

    store = ProjectionStore(postgres_dsn, schema=schema, bootstrap=False)
    with pytest.raises(ProjectionConcurrentIndexError) as raised:
        store.bootstrap_schema()
    assert raised.value.phase == "preflight" and raised.value.index == stray
    assert _schema_state(postgres_dsn, schema) == before  # oid/definition/validity unchanged


def _other_table_index(dsn: str, schema: str, *, valid: bool) -> int:
    """Create a same-named migration index on loop_runs; return its oid."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"DROP INDEX IF EXISTS {schema}.{FIRST}")
        if valid:
            conn.execute(f"CREATE INDEX {FIRST} ON {schema}.loop_runs (tenant_id)")
        else:
            for run_id in ("one", "two"):
                conn.execute(
                    f"INSERT INTO {schema}.loop_runs (tenant_id, environment, loop_run_id) "
                    f"VALUES ('t', 'paper', %s)",
                    (run_id,),
                )
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(
                    f"CREATE UNIQUE INDEX CONCURRENTLY {FIRST} ON {schema}.loop_runs (tenant_id)"
                )
        row = conn.execute(
            "SELECT c.oid::int, i.indisvalid, t.relname FROM pg_class c "
            "JOIN pg_index i ON i.indexrelid = c.oid JOIN pg_class t ON t.oid = i.indrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relname = %s",
            (schema, FIRST),
        ).fetchone()
    assert row[1] is valid and row[2] == "loop_runs"
    return row[0]


@pytest.mark.parametrize("valid", [False, True], ids=["invalid", "valid"])
def test_same_name_index_on_other_table_fails_closed_unchanged(
    postgres_dsn: str, prepared_schema: str, valid: bool
) -> None:
    import psycopg

    schema = prepared_schema
    oid = _other_table_index(postgres_dsn, schema, valid=valid)
    before = _schema_state(postgres_dsn, schema)

    store = ProjectionStore(postgres_dsn, schema=schema, bootstrap=False)
    with pytest.raises(ProjectionConcurrentIndexError) as raised:
        store.bootstrap_schema()
    assert raised.value.phase == "preflight" and raised.value.index == FIRST
    assert _schema_state(postgres_dsn, schema) == before
    with psycopg.connect(postgres_dsn) as conn:
        row = conn.execute(
            "SELECT c.oid::int, t.relname FROM pg_class c JOIN pg_index i ON i.indexrelid=c.oid "
            "JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=%s AND c.relname=%s",
            (schema, FIRST),
        ).fetchone()
    assert row == (oid, "loop_runs")


def _same_table_wrong_definition(dsn: str, schema: str) -> int:
    """Replace FIRST with btree(status x4) on journeys (same table/shape/key count)."""
    import psycopg

    wrong = "status, status, status, status"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"DROP INDEX IF EXISTS {schema}.{FIRST}")
        conn.execute(f"CREATE INDEX {FIRST} ON {schema}.journeys ({wrong})")
        row = conn.execute(
            "SELECT c.oid::int FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=%s AND c.relname=%s",
            (schema, FIRST),
        ).fetchone()
    return row[0]


@pytest.mark.parametrize("valid", [True, False], ids=["valid", "invalid"])
def test_same_table_wrong_definition_fails_closed_unchanged(
    postgres_dsn: str, prepared_schema: str, valid: bool
) -> None:
    schema = prepared_schema
    if valid:
        oid = _same_table_wrong_definition(postgres_dsn, schema)
    else:
        # A real cancelled CIC under an older snapshot leaves an INVALID index.
        _cancelled_create(postgres_dsn, schema, FIRST, "status, status, status, status")
        oid = _schema_state(postgres_dsn, schema)[FIRST][1]
        assert _schema_state(postgres_dsn, schema)[FIRST][0] is False
    before = _schema_state(postgres_dsn, schema)

    store = ProjectionStore(postgres_dsn, schema=schema, bootstrap=False)
    with pytest.raises(ProjectionConcurrentIndexError) as raised:
        store.bootstrap_schema()
    assert raised.value.phase == "preflight" and raised.value.index == FIRST
    after = _schema_state(postgres_dsn, schema)
    assert after == before and after[FIRST][1] == oid


_IDENTITY_CASES = [
    ("nulls-order", "tenant_id, environment, last_occurred_at DESC NULLS LAST, journey_id DESC"),
    ("collation", 'tenant_id COLLATE "C", environment, last_occurred_at DESC, journey_id DESC'),
    ("include", "tenant_id, environment, last_occurred_at DESC, journey_id DESC) INCLUDE (status"),
]


@pytest.mark.parametrize("valid", [True, False], ids=["valid", "invalid"])
@pytest.mark.parametrize("case,definition", _IDENTITY_CASES, ids=[c[0] for c in _IDENTITY_CASES])
def test_ordering_collation_include_mismatch_fails_closed_unchanged(
    postgres_dsn: str, prepared_schema: str, valid: bool, case: str, definition: str
) -> None:
    import psycopg

    schema = prepared_schema
    if valid:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute(f"CREATE INDEX {FIRST} ON {schema}.journeys ({definition})")
    else:
        _cancelled_create(postgres_dsn, schema, FIRST, definition)
    state = _schema_state(postgres_dsn, schema)
    assert state[FIRST][0] is valid
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        defn = conn.execute("SELECT pg_get_indexdef(%s::int::oid)", (state[FIRST][1],)).fetchone()[0]

    store = ProjectionStore(postgres_dsn, schema=schema, bootstrap=False)
    with pytest.raises(ProjectionConcurrentIndexError) as raised:
        store.bootstrap_schema()
    assert raised.value.phase == "preflight" and raised.value.index == FIRST
    assert _schema_state(postgres_dsn, schema) == state
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        assert conn.execute(
            "SELECT pg_get_indexdef(%s::int::oid)", (state[FIRST][1],)
        ).fetchone()[0] == defn


_LITERAL_CASES = [
    ("idx_journeys_open_last_occurred",
     "(last_occurred_at, tenant_id, environment, journey_id) WHERE status = 'OPEN'"),
    ("idx_journeys_summary_gin",
     "USING gin ((COALESCE(current_identity_summary -> 'IDENTIFIERS', "
     "current_identity_summary)))"),
]


@pytest.mark.parametrize("valid", [True, False], ids=["valid", "invalid"])
@pytest.mark.parametrize(
    "name,definition", _LITERAL_CASES, ids=["predicate-literal", "expression-literal"]
)
def test_literal_case_difference_fails_closed_unchanged(
    postgres_dsn: str, prepared_schema: str, valid: bool, name: str, definition: str
) -> None:
    """Literal contents are case-sensitive: a wrong literal is a wrong definition."""
    import psycopg

    schema = prepared_schema
    blocker = None
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute(f"DROP INDEX {schema}.{name}")
        sql = f"CREATE INDEX CONCURRENTLY {name} ON {schema}.journeys {definition}"
        if valid:
            conn.execute(sql)
        else:
            blocker = psycopg.connect(postgres_dsn)
            try:
                blocker.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                blocker.execute(f"SELECT * FROM {schema}.journeys").fetchall()
                conn.execute("SET statement_timeout=800")
                with pytest.raises(psycopg.errors.QueryCanceled):
                    conn.execute(sql)
            finally:
                blocker.close()
            conn.execute("RESET statement_timeout")
    before = _schema_state(postgres_dsn, schema)
    assert before[name][0] is valid

    store = ProjectionStore(postgres_dsn, schema=schema, bootstrap=False)
    with pytest.raises(ProjectionConcurrentIndexError) as raised:
        store.bootstrap_schema()
    assert raised.value.phase == "preflight" and raised.value.index == name
    assert _schema_state(postgres_dsn, schema) == before


@pytest.mark.parametrize("valid", [True, False], ids=["valid", "invalid"])
def test_semantically_different_cast_fails_closed_unchanged(
    postgres_dsn: str, prepared_schema: str, valid: bool,
) -> None:
    import psycopg

    schema = prepared_schema
    keys = "(tenant_id::name), environment, last_occurred_at DESC, journey_id DESC"
    if valid:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute(f"CREATE INDEX {FIRST} ON {schema}.journeys ({keys})")
    else:
        _cancelled_create(postgres_dsn, schema, FIRST, keys)
    before = _schema_state(postgres_dsn, schema)
    store = ProjectionStore(postgres_dsn, schema=schema, bootstrap=False)
    with pytest.raises(ProjectionConcurrentIndexError) as raised:
        store.bootstrap_schema()
    assert raised.value.phase == "preflight"
    assert _schema_state(postgres_dsn, schema) == before
