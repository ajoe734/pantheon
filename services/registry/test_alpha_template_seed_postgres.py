"""Startup alpha-template seeding against a real Postgres table holding the
production row shapes (REGISTRY-SEED-UNIQUE-SCAN-20261110).

Gated on TEST_DATABASE_URL.  The cost of seeding is proven structurally
(TEST-WALL-CLOCK-SWEEP-SOURCE-DATA-20261209): SQL statements issued and rows
fetched back to the client per ``register_if_absent``, never elapsed time.  The
original acceptance budgets (seeding < 10 s, p50 < 100 ms) are still recorded in
the evidence file as measurements, but nothing asserts on them.
"""
from __future__ import annotations

import json
import os
from uuid import uuid4

import pytest

from .alpha_template import (
    build_alpha_template_registry_payload,
    ensure_builtin_alpha_templates,
    load_library_templates,
)
from .models import (
    ArtifactState,
    ArtifactType,
    Lineage,
    RegistryEntry,
    RegistryEntryCreate,
    StorageBackend,
    StorageRef,
)
from .pg_store import PostgresRegistryStore
from .service import RegistryService
from .test_strategy_summary_page_bounded import _realistic_strategy_spec_payload

STRATEGY_SPEC_ROWS = 5096
EXECUTION_BUNDLE_ROWS = 323
EVIDENCE_ENV = "REGISTRY_SEED_EVIDENCE_OUT"


# A register_if_absent is (measured 8-10 statements, 0-1 rows): LOCK + receipt LOCK, SELECT by id, the unique-index probe
# (CREATE INDEX IF NOT EXISTS), the legacy-string probe, the unique lookup, INSERT,
# plus the receipt insert's own lock/select/insert.  Anything per-row (a scan of the
# 5k+ seeded rows per template) shows up as rows fetched, which must stay O(1).
MAX_STATEMENTS_PER_REGISTER = 10
MAX_ROWS_FETCHED_PER_REGISTER = 2


class _Meter:
    def __init__(self) -> None:
        self.statements = 0
        self.rows_fetched = 0

    def snapshot(self) -> tuple[int, int]:
        return self.statements, self.rows_fetched


@pytest.fixture
def meter(monkeypatch):
    """Count SQL statements and rows fetched on every psycopg connection opened by the store."""
    import psycopg

    counts = _Meter()

    class CountingCursor(psycopg.Cursor):
        def execute(self, *args, **kwargs):
            counts.statements += 1
            return super().execute(*args, **kwargs)

        def fetchone(self):
            row = super().fetchone()
            counts.rows_fetched += 0 if row is None else 1
            return row

        def fetchmany(self, *args, **kwargs):
            rows = super().fetchmany(*args, **kwargs)
            counts.rows_fetched += len(rows)
            return rows

        def fetchall(self):
            rows = super().fetchall()
            counts.rows_fetched += len(rows)
            return rows

    real_connect = psycopg.connect

    def counting_connect(*args, **kwargs):
        kwargs.setdefault("cursor_factory", CountingCursor)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", counting_connect)
    return counts


@pytest.fixture
def seeded_registry():
    dsn = os.getenv("TEST_DATABASE_URL", "").strip()
    if not dsn:
        pytest.skip("TEST_DATABASE_URL is required for real Postgres seeding proof")
    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql

    schema = f"registry_seed_{uuid4().hex}"
    store = PostgresRegistryStore(
        dsn=dsn,
        entries_table=f"{schema}.entries",
        receipts_table=f"{schema}.command_receipts",
    )
    rows = []
    for i in range(STRATEGY_SPEC_ROWS):
        sid = f"strat-seedscan-{i:05d}"
        spec = _realistic_strategy_spec_payload(sid, persona_ids=[f"persona-{i % 12}"])
        entry = RegistryEntry(
            registry_id=f"reg-{sid}-v1",
            artifact_type=ArtifactType.STRATEGY_SPEC,
            strategy_id=sid,
            version="1.0.0",
            artifact_state=ArtifactState.DRAFT,
            lineage=Lineage(source_run_ids=["run-seed"]),
            storage_ref=StorageRef(
                backend=StorageBackend.INLINE, path="$.entry.metadata.strategy_spec"
            ),
            checksum=f"sha256:{sid}",
            metadata={"strategy_spec": spec},
            created_at="2026-10-01T00:00:00Z",
            updated_at="2026-10-01T00:00:00Z",
            owner_tenant="tenant-a",
        )
        rows.append((entry.registry_id, json.dumps(entry.to_dict(), sort_keys=True)))
    for i in range(EXECUTION_BUNDLE_ROWS):
        sid = f"strat-bundle-{i:05d}"
        entry = RegistryEntry(
            registry_id=f"reg-{sid}-v1",
            artifact_type=ArtifactType.EXECUTION_BUNDLE,
            strategy_id=sid,
            version="1.0.0",
            artifact_state=ArtifactState.DRAFT,
            lineage=Lineage(source_run_ids=["run-seed"]),
            storage_ref=StorageRef(backend=StorageBackend.OBJECT_STORE, path=f"s3://b/{sid}"),
            checksum=f"sha256:{sid}",
            metadata={"bundle": {"orders": [{"symbol": f"{2300 + k}.TW"} for k in range(20)]}},
            created_at="2026-10-01T00:00:00Z",
            updated_at="2026-10-01T00:00:00Z",
            owner_tenant="tenant-a",
        )
        rows.append((entry.registry_id, json.dumps(entry.to_dict(), sort_keys=True)))
    try:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    f'INSERT INTO "{schema}"."entries" (record_id, payload) VALUES (%s, %s::jsonb)',
                    rows,
                )
            conn.execute(f'ANALYZE "{schema}"."entries"')
        yield dsn, schema, store
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _record(label: str, data: dict) -> None:
    out = os.getenv(EVIDENCE_ENV, "").strip()
    if not out:
        return
    try:
        existing = json.loads(open(out).read())
    except (OSError, ValueError):
        existing = {}
    existing[label] = data
    with open(out, "w") as fh:
        json.dump(existing, fh, indent=2, sort_keys=True)


def test_fresh_and_rerun_seeding_cost_is_constant_per_template(seeded_registry, meter):
    _dsn, _schema, store = seeded_registry
    service = RegistryService(store)
    templates = load_library_templates()
    assert len(templates) >= 100

    before = meter.snapshot()
    views = ensure_builtin_alpha_templates(service)
    statements, rows = (a - b for a, b in zip(meter.snapshot(), before))
    fresh_cost = {"statements": statements, "rows_fetched": rows}
    assert len(views) == len(templates)
    _record("seeding_fresh", fresh_cost)
    assert statements <= MAX_STATEMENTS_PER_REGISTER * len(templates), fresh_cost
    assert rows <= MAX_ROWS_FETCHED_PER_REGISTER * len(templates), fresh_cost

    # Rerun with 140 templates present and the rest removed (the 11/10 state).
    ids = [build_alpha_template_registry_payload(t)[0] for t in templates]
    keep = set(ids[:140])
    for rid in ids[140:]:
        with store._entries._connect() as conn:
            conn.execute(
                f"DELETE FROM {store._entries.table} WHERE record_id = %s", (rid,)
            )
    before = meter.snapshot()
    ensure_builtin_alpha_templates(service)
    statements, rows = (a - b for a, b in zip(meter.snapshot(), before))
    rerun_cost = {"statements": statements, "rows_fetched": rows}
    assert len(keep) == 140
    _record("seeding_rerun", rerun_cost)
    assert statements <= MAX_STATEMENTS_PER_REGISTER * len(templates), rerun_cost
    assert rows <= MAX_ROWS_FETCHED_PER_REGISTER * len(templates), rerun_cost
    _record(
        "seeding",
        {
            "templates": len(templates),
            "fresh": fresh_cost,
            "rerun_140_present": rerun_cost,
            "strategy_spec_rows": STRATEGY_SPEC_ROWS,
            "execution_bundle_rows": EXECUTION_BUNDLE_ROWS,
        },
    )


def test_single_register_if_absent_cost_is_constant(seeded_registry, meter):
    _dsn, _schema, store = seeded_registry
    service = RegistryService(store)
    costs = []
    for i in range(20):
        payload = RegistryEntryCreate(
            artifact_type=ArtifactType.STRATEGY_SPEC,
            strategy_id=f"strat-p50-{i}",
            version="1.0.0",
            artifact_state=ArtifactState.DRAFT,
            lineage=Lineage(),
            storage_ref=StorageRef(backend=StorageBackend.OBJECT_STORE, path="s3://b/p"),
            checksum=f"sha256:p50-{i}",
        )
        before = meter.snapshot()
        _view, created = service.register_if_absent(payload, f"reg-p50-{i}")
        costs.append(tuple(a - b for a, b in zip(meter.snapshot(), before)))
        assert created
    _record("single_register_if_absent", {"calls": 20, "costs_statements_rows": costs})
    for statements, rows in costs:
        assert statements <= MAX_STATEMENTS_PER_REGISTER, costs
        assert rows <= MAX_ROWS_FETCHED_PER_REGISTER, costs
    # The cost must not grow as the table does: the last call costs what the first did.
    assert costs[-1][1] <= costs[0][1]
