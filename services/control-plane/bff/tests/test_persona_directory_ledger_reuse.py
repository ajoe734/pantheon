"""Stamp reuse at the SQL seam and in local Postgres, with the hosted row shape.

Optional real-DB checks: PANTHEON_TEST_PROVISIONING_DSN=<local DSN> pytest <file>.
The integration fixtures seed and drop only a unique local schema.
Reproducible timing/RSS facts (no thresholds): run this module with
--benchmark --mode before|after --surface strategy_lookup|persona_list,
supplying the same local DSN. Each invocation is an isolated BFF router process.
"""
from __future__ import annotations

import json
import os
import random
import uuid
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services.control_plane.bff.persona_provisioning import (
    PostgresPersonaProvisioningStore, ProvisioningRecord,
)
from services.control_plane.bff.personas import PersonaService, create_personas_router
from services.control_plane.bff.personas import service as ps
from services.control_plane.bff.ports import create_read_surface_ports
from services.control_plane.bff.command_queue import CommandStore
from services.control_plane.bff.tests import test_strategy_operational_status as strategy_tests

TENANT = "tenant-dev"
NOW = "2026-11-27T23:00:00Z"
# Recorded aggregate key bytes (task-author hosted read, 2026-11-28).
RECEIPT_KEY_BYTES = {
    "authoritative_readback": (1_362_000, 132),
    "strategy_artifact_approved": (1_091_000, 169),
    "deployment_dispatch": (1_086_000, 169),
    "baseline_strategy_artifact_approved": (1_040_000, 169),
    "baseline_strategy_spec_approved": (974_000, 169),
    "deployment_plan": (967_000, 169),
    "strategy_spec_approved": (960_000, 169),
    "strategy_artifact_candidate": (792_000, 169),
}
RECEIPT_KEYS = tuple(RECEIPT_KEY_BYTES)


def hosted_rows():
    rng = random.Random(20261127)
    rows = []
    for i in range(170):
        pid = f"persona-{i:020d}"
        if i == 164:
            pid = "persona-c6ef44745087d11cc138"
        if i == 169:
            pid = "agora-servant-799a3ce8c021b91cbb54"
        name = f"Trader {i}" if i != 169 else f"{pid} trader paper book"
        # Weight receipt text by the recorded per-key bytes/count, retaining
        # the measured 17.6 MB wire shape. Nested receipts reproduce Python's
        # >32 MiB decoded graph too (the previous large-string fixture did not).
        refs = {}
        for key, (key_bytes, count) in RECEIPT_KEY_BYTES.items():
            present = (i < 128 or 165 <= i < 169) if count == 132 else i != 164
            if not present:
                continue
            receipt = {
                "owner": key, "status": "approved", "persona_id": pid,
                "parts": [{"sequence": j, "digest": "".join(rng.choices("abcdef0123456789", k=20))}
                          for j in range(75)],
                "metadata": {"receipt": ""},
            }
            target = round(key_bytes * 2.12 / count)
            padding = target - len(json.dumps(receipt).encode())
            random_bytes = min(3600, padding)
            receipt["metadata"]["receipt"] = (
                "".join(rng.choices("abcdef0123456789", k=random_bytes))
                + ("owner-receipt:" * ((padding - random_bytes + 13) // 14))[:padding - random_bytes]
            )
            refs[key] = receipt
        refs.update({"runtime_id": f"runtime-{i}", "runtime_binding_id": f"rb-{i}"})
        # Hosted rows currently have none of these keys. Enrich one row to
        # prove field parity for future risk context as required by AC4.
        if i == 165:
            refs.update({
                "requested_risk_profile_provenance": {
                    "source": "verified_persona_owner", "persona_id": pid,
                    "tenant_id": TENANT, "requested_profile": "medium",
                },
                "capital_pool_risk_policy_resolution": {"resolved": False, "status": "unresolved_profile_mapping"},
                "risk_policy_owner_decision_request": {
                    "absence_source": "profile_mapping_missing", "reason_code": "review_required",
                    "recommended_governance_action": "review_mapping",
                },
            })
        if i in (166, 167, 168):
            key = ("requested_risk_profile_provenance", "capital_pool_risk_policy_resolution",
                   "risk_policy_owner_decision_request")[i - 166]
            refs[key] = deepcopy(rows[165].references[key])
            if key == "requested_risk_profile_provenance":
                refs[key]["persona_id"] = pid
        if i == 169:
            refs["provisioning_readback_started_at"] = "2026-11-27T17:45:00Z"
            refs["first_evaluation_schedule_cleanup"] = {"registered": False, "reason": "pending"}
        rows.append(ProvisioningRecord(
            tenant_id=TENANT, idempotency_key=f"create-{i}", request_hash=f"hash-{i}",
            normalized_name=name.lower(), persona_id=pid,
            request_payload={
                "name": name, "tenant_id": TENANT, "requested_by": "operator", "budget": 10000000,
                # The hosted slim graph is ~1.25 MB too: retain realistic
                # request text, rather than benchmarking only tiny scalars.
                "description": f"Persona {i}: " + "".join(rng.choices("abcdef0123456789", k=4400)),
                "mandate": f"Mandate {i}: " + "".join(rng.choices("abcdef0123456789", k=600)),
            },
            state="retired" if i < 165 else "succeeded" if i < 169 else "provisioning",
            current_step="authoritative_readback", references=refs,
            result={"paper_running": True, "status": "paper_running", "unused_receipt": {"source": "owner"}},
            error={"reason": "retired", "owner_decision_request": {"reason_code": "needs_review"}} if i == 164 else None,
            compensation={"pool": "released"} if i == 1 else None,
            created_at="2026-11-10T00:00:00Z", updated_at="2026-11-16T00:00:00Z",
        ))
    return rows


class _SQLDouble:
    """SQL boundary double only; real MVCC/trigger claims use Postgres tests."""
    def __init__(self, rows):
        self.rows = rows
        self.revision = 1
        self.calls = []
        self.fail = False

    def connect(self, _dsn):
        db = self

        class Cursor:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def execute(self, sql, params=()):
                if db.fail:
                    raise RuntimeError("database unreachable")
                db.calls.append(sql)
                self.sql, self.params = sql, params
            def fetchone(self):
                if self.sql.startswith("SELECT revision"):
                    return (db.revision,)
                rows = self.fetchall()
                if "idempotency_key=%s" in self.sql:
                    rows = [r for r in rows if r[1] == self.params[1]]
                if "persona_id=%s" in self.sql:
                    rows = [r for r in rows if r[4] == self.params[1]]
                return rows[0] if rows else None
            def fetchall(self):
                rows = [r for r in db.rows if not self.params or r.tenant_id == self.params[0]]
                directory = 'AS "references"' in self.sql
                fields = (PostgresPersonaProvisioningStore._DIRECTORY_RECORD_FIELDS if directory
                          else PostgresPersonaProvisioningStore._RECORD_FIELDS)
                result = []
                for r in rows:
                    values = {k: deepcopy(getattr(r, k)) for k in fields}
                    if directory:
                        values["references"] = {
                            k: ({} if isinstance(v, dict) else None) if k == "authoritative_readback" else v
                            for k, v in values["references"].items()
                            if k in PostgresPersonaProvisioningStore._DIRECTORY_REFERENCE_KEYS
                        }
                        if isinstance(values["result"], dict):
                            values["result"] = {k: v for k, v in values["result"].items()
                                                if k in PostgresPersonaProvisioningStore._FLEET_RESULT_KEYS}
                    result.append(tuple(json.dumps(values[k]) if k in {"references", "result", "request_payload", "error", "compensation"}
                                        and values[k] is not None else values[k] for k in fields))
                return result

        class Conn:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def cursor(self): return Cursor()
        return Conn()


@pytest.fixture
def ledger():
    db = _SQLDouble(hosted_rows())
    store = PostgresPersonaProvisioningStore("sql-double", connect=db.connect)
    db.calls.clear()
    return store, db


def _full_selects(calls):
    return [sql for sql in calls if sql.startswith("SELECT tenant_id,")]


def _wire(monkeypatch, store, rows, tmp_path):
    class Owner:
        def __init__(self):
            # Hosted residual: one retired ledger row has no Persona owner.
            self.personas = {
                r.persona_id: {
                    "id": r.persona_id, "persona_id": r.persona_id,
                    "name": r.request_payload["name"] if i != 169 else "Agora Servant",
                    "tenant_id": TENANT, "metadata": {"tenant_id": TENANT},
                    "lifecycle_state": "retired" if i < 165 else "draft",
                    "created_at": r.created_at,
                } for i, r in enumerate(rows) if i != 164
            }
        def list_personas(self, **_): return deepcopy(list(self.personas.values()))
        def get_persona(self, pid): return deepcopy(self.personas.get(pid))
    owner = Owner()
    ports = create_read_surface_ports(persona_registry_store=owner)
    # Unrelated Registry count owner is fixed; directory/projection code is real.
    ports.count_strategy_persona_bindings = lambda: {r.persona_id: 1 for r in rows}
    service = PersonaService(
        read_store=ports, provisioning_store=store,
        write_owner=SimpleNamespace(), ranking_write_owner=SimpleNamespace(),
        command_store=CommandStore(str(tmp_path / "commands.jsonl")),
    )
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "1")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    monkeypatch.setattr(ps, "_get_active_read_store", lambda explicit=None: explicit or ports)
    monkeypatch.setattr(ps, "_get_active_write_owner", lambda: SimpleNamespace())
    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(ps, "_composed_persona_service", service)
    monkeypatch.setattr(ps, "utc_now", lambda: NOW)
    app = FastAPI()
    app.include_router(create_personas_router(service=service, utc_now_fn=lambda: NOW))
    client = TestClient(app)
    world = strategy_tests._World()
    world.entries = [strategy_tests._spec_entry(
        strategy_id=f"strategy-{i}", title=f"Strategy {i}", persona_ids=[r.persona_id],
        updated_at=NOW,
    ) for i, r in enumerate(rows)]
    world.persona_directory = ps._get_persona_directory_snapshot
    strategy_app, _ = strategy_tests._build_app(monkeypatch, world)
    return client, TestClient(strategy_app), owner


def _payloads(clients):
    personas, strategies, _ = clients
    a = personas.get("/bff/personas?page_size=200", headers=strategy_tests.HEADERS)
    b = strategies.get(
        "/bff/strategies?exclude_state=draft&hide_retired_personas=true&page_size=200",
        headers=strategy_tests.HEADERS,
    )
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    return a.json(), b.json()


def test_hosted_shape_payload_parity_and_conflicting_owner_skip(ledger, monkeypatch, tmp_path, caplog):
    store, db = ledger
    clients = _wire(monkeypatch, store, db.rows, tmp_path)
    # Legacy full reads are the oracle, including the missing/conflicting owner.
    with monkeypatch.context() as patch:
        patch.setattr(store, "list_for_directory", lambda tenant=None: store.list_by_tenant(tenant) if tenant else store.list_all())
        before_directory = ps._get_persona_directory_snapshot(TENANT, snapshot_at=NOW)
        before_payloads = _payloads(clients)
    db.calls.clear()
    after_directory = ps._get_persona_directory_snapshot(TENANT, snapshot_at=NOW)
    assert after_directory == before_directory
    # The directory total is an independent, tenant-scoped count of owner records.
    assert after_directory.total == len(after_directory.records_by_id)
    assert all(ps._persona_record_tenant_id(r) == TENANT for r in after_directory.records_by_id.values())
    assert _payloads(clients) == before_payloads
    assert _payloads(clients) == before_payloads
    assert len(_full_selects(db.calls)) == 1
    stamps = [sql for sql in db.calls if sql.startswith("SELECT revision")]
    assert len(stamps) == 5  # snapshot + two routes in each of two calls
    assert len(after_directory.records_by_id) == 170
    conflict = after_directory.records_by_id[db.rows[-1].persona_id]
    assert conflict["name"] == "Agora Servant"
    assert "provisioning_idempotency_key" not in conflict["metadata"]
    assert "conflicting owner scope" in caplog.text
    assert len([r for r in db.rows if r.state == "retired"]) == 165
    for key, (key_bytes, count) in RECEIPT_KEY_BYTES.items():
        values = [r.references[key] for r in db.rows if key in r.references]
        assert len(values) == count
        assert sum(len(json.dumps(v).encode()) for v in values) == pytest.approx(key_bytes * 2.12, abs=count)
    assert 17_000_000 < sum(len(json.dumps(r.references).encode()) for r in db.rows) < 19_000_000
    # Guard against the too-small #7999 fixture: measure decoded full rows,
    # exactly as the production cache does, not just wire string length.
    full_bytes = store._directory_size((TENANT, (db.revision, store.list_all())))
    assert 39_000_000 < full_bytes < 42_000_000
    assert full_bytes > store._DIRECTORY_MAX_ENTRY_BYTES
    assert 1_200_000 < store._directory_cache_bytes < 1_500_000
    assert store._directory_cache_bytes < store._DIRECTORY_MAX_ENTRY_BYTES
    assert store._directory_cache[TENANT][1] is not None


def test_stamp_checked_each_call_all_tenant_isolation_and_detached_copies(ledger):
    store, db = ledger
    first = store.list_for_directory(TENANT)
    first[0].references["runtime_id"] = "changed response"
    assert store.list_for_directory(TENANT)[0] != first[0]
    assert store.list_for_directory("other") == []
    assert len(store.list_for_directory()) == 170
    db.rows[0].references["runtime_id"] = "external-sql-visible"
    db.revision += 1  # timestamp deliberately unchanged
    assert store.list_for_directory(TENANT)[0].references["runtime_id"] == "external-sql-visible"
    assert store.list_for_directory()[0].references["runtime_id"] == "external-sql-visible"
    assert len([sql for sql in db.calls if sql.startswith("SELECT revision")]) == 6


def test_hosted_entry_sized_once_per_revision_and_sql_selects_only_projection(ledger, monkeypatch):
    store, db = ledger
    sizes = []
    size = store._directory_size
    def counted(value):
        sizes.append(size(value))
        return sizes[-1]
    monkeypatch.setattr(store, "_directory_size", counted)
    store.list_for_directory(TENANT)
    sql = _full_selects(db.calls)[0]
    assert all(f"'{key}'" in sql for key in store._DIRECTORY_REFERENCE_KEYS)
    assert "'paper_running','status'" in sql
    assert all(f"'{key}'" not in sql for key in RECEIPT_KEYS[1:])
    assert all(column not in sql for column in ("updated_at", "lease_owner", "lease_expires_at", "attempt_count"))
    db.calls.clear()
    store.list_for_directory(TENANT)
    assert db.calls == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SELECT revision FROM bff.persona_provisioning_revision WHERE singleton",
    ]
    assert len(sizes) == 1
    db.revision += 1
    store.list_for_directory(TENANT)
    store.list_for_directory(TENANT)
    assert len(sizes) == 2
    assert len(_full_selects(db.calls)) == 1


def test_unvalidated_cache_never_masks_failure(ledger, monkeypatch, tmp_path):
    store, db = ledger
    _wire(monkeypatch, store, db.rows, tmp_path)
    store.list_for_directory(TENANT)
    db.fail = True
    with pytest.raises(HTTPException) as exc:
        ps._get_persona_directory_snapshot(TENANT)
    assert exc.value.status_code == 503


def test_lru_entry_count_byte_cap_and_oversized_bypass(ledger, monkeypatch, caplog):
    store, db = ledger
    for i in range(12):
        store.list_for_directory(f"empty-{i}")
    assert len(store._directory_cache) == 8
    assert "empty-0" not in store._directory_cache
    store.list_for_directory("empty-4")
    store.list_for_directory("another")
    assert "empty-4" in store._directory_cache and "empty-5" not in store._directory_cache
    monkeypatch.setattr(store, "_DIRECTORY_MAX_BYTES", 2500)
    for i in range(12):
        store.list_for_directory(f"bounded-{i}")
    assert store._directory_cache_bytes <= 2500
    sizes = []
    original_size = store._directory_size
    def measured_size(value):
        sizes.append(True)
        return original_size(value)
    monkeypatch.setattr(store, "_directory_size", measured_size)
    before = len(_full_selects(db.calls))
    assert len(store.list_for_directory(TENANT)) == 170
    assert len(store.list_for_directory(TENANT)) == 170
    assert len(_full_selects(db.calls)) == before + 2
    assert store._directory_cache[TENANT][1] is None
    assert len(sizes) == 1
    warnings = [r.message for r in caplog.records if "cache bypass" in r.message]
    assert len(warnings) == 1
    assert "size_bytes=" in warnings[0] and "cap_bytes=2500" in warnings[0]
    db.revision += 1
    store.list_for_directory(TENANT)
    assert len(sizes) == 2
    assert len([r for r in caplog.records if "cache bypass" in r.message]) == 2


def _local_dsn():
    dsn = os.environ.get("PANTHEON_TEST_PROVISIONING_DSN")
    if not dsn:
        pytest.skip("PANTHEON_TEST_PROVISIONING_DSN not supplied for local Postgres integration")
    if urlparse(dsn).hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("ledger tests only seed local Postgres")
    return dsn


@contextmanager
def _postgres():
    import psycopg
    dsn = _local_dsn()
    schema = f"ledger_reuse_{uuid.uuid4().hex}"
    store = PostgresPersonaProvisioningStore(dsn, schema=schema)
    rows = hosted_rows()
    json_keys = {"request_payload", "references", "result", "error", "compensation"}
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        placeholders = ",".join("%s::jsonb" if k in json_keys else "%s" for k in store._RECORD_FIELDS)
        cur.executemany(
            f"INSERT INTO {store.table} ({store._COLUMNS}) VALUES ({placeholders})",
            [tuple(json.dumps(getattr(r, k)) if k in json_keys else getattr(r, k) for k in store._RECORD_FIELDS) for r in rows],
        )
    try:
        yield store, rows
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
def pg_ledger():
    with _postgres() as item:
        yield item


def test_postgres_hosted_payloads_identical(pg_ledger, monkeypatch, tmp_path):
    store, rows = pg_ledger
    clients = _wire(monkeypatch, store, rows, tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(store, "list_for_directory", lambda tenant=None: store.list_by_tenant(tenant) if tenant else store.list_all())
        baseline = ps._get_persona_directory_snapshot(TENANT, snapshot_at=NOW), _payloads(clients)
    for _ in range(2):
        assert (ps._get_persona_directory_snapshot(TENANT, snapshot_at=NOW), _payloads(clients)) == baseline


def test_postgres_first_start_upgrades_existing_ledger_before_directory_reads(
    pg_ledger, monkeypatch, tmp_path,
):
    import psycopg
    store, rows = pg_ledger
    clients = _wire(monkeypatch, store, rows, tmp_path)
    baseline = ps._get_persona_directory_snapshot(TENANT, snapshot_at=NOW), _payloads(clients)
    # Recreate the pre-deploy database shape: populated ledger, no stamp objects.
    with psycopg.connect(store.dsn) as conn:
        conn.execute(f"DROP TRIGGER persona_provisioning_revision ON {store.table}")
        conn.execute(f"DROP FUNCTION {store.table}_advance_revision()")
        conn.execute(f"DROP TABLE {store.table}_revision")
        assert conn.execute("SELECT to_regclass(%s)", (f"{store.table}_revision",)).fetchone() == (None,)
    # Production constructs this store synchronously before exposing it to reads.
    upgraded = PostgresPersonaProvisioningStore(store.dsn, schema=store.schema)
    clients = _wire(monkeypatch, upgraded, rows, tmp_path)
    for _ in range(2):
        assert (ps._get_persona_directory_snapshot(TENANT, snapshot_at=NOW), _payloads(clients)) == baseline
    with psycopg.connect(store.dsn) as conn:
        assert conn.execute(f"SELECT revision FROM {store.table}_revision WHERE singleton").fetchone() == (0,)
        conn.execute(f"UPDATE {store.table} SET current_step='first_post_upgrade_write'")
    assert all(r.current_step == "first_post_upgrade_write" for r in upgraded.list_for_directory(TENANT))


def test_postgres_each_write_visible_next_read_and_timestamp_unchanged_sql(pg_ledger):
    import psycopg
    store, _ = pg_ledger
    replica = PostgresPersonaProvisioningStore(store.dsn, schema=store.schema)
    assert len(store.list_for_directory(TENANT)) == 170
    record, created = replica.reserve(
        tenant_id=TENANT, idempotency_key="new", request_hash="new", normalized_name="new trader",
        persona_id="persona-new", request_payload={"name": "New trader", "requested_by": "operator"},
    )
    assert created
    def current():
        return next(r for r in store.list_for_directory(TENANT) if r.persona_id == record.persona_id)
    assert current().state == "reserved"
    record = replica.acquire(TENANT, "new", lease_owner="worker", lease_seconds=60)
    assert replica.get(TENANT, "new").attempt_count == 1
    assert current().state == "provisioning"
    record.references["runtime_id"] = "runtime-checkpointed"
    record.references["deployment_dispatch"] = {"accepted": True}
    record = replica.checkpoint(record, lease_owner="worker")
    assert current().references["runtime_id"] == "runtime-checkpointed"
    assert replica.get(TENANT, "new").references["deployment_dispatch"] == {"accepted": True}
    record.state = "retired"
    record = replica.checkpoint(record, lease_owner="worker")
    assert current().state == "retired"
    record.state = "compensated"
    record.compensation = {"pool": "released"}
    record = replica.release(record, lease_owner="worker")
    assert current().compensation == {"pool": "released"}
    assert replica.get(TENANT, "new").lease_owner is None
    previous_time = replica.get(TENANT, "new").updated_at
    with psycopg.connect(store.dsn) as conn:
        conn.execute(f"UPDATE {store.table} SET current_step='direct_sql' WHERE persona_id='persona-new'")
    assert current().current_step == "direct_sql"
    assert replica.get(TENANT, "new").updated_at == previous_time
    with psycopg.connect(store.dsn) as conn:
        conn.execute(f"DELETE FROM {store.table} WHERE persona_id='persona-new'")
    assert len(store.list_for_directory(TENANT)) == 170
    with psycopg.connect(store.dsn) as conn:
        conn.execute(f"TRUNCATE {store.table}")
    assert store.list_for_directory(TENANT) == []


def test_postgres_rollback_inflight_commit_and_point_reads(pg_ledger, monkeypatch):
    import psycopg
    store, rows = pg_ledger
    first = store.list_for_directory(TENANT)
    # Rolled-back writes are invisible both in generation and ledger data.
    with psycopg.connect(store.dsn) as conn:
        conn.execute(f"UPDATE {store.table} SET current_step='rolled_back'")
        conn.rollback()
    assert store.list_for_directory(TENANT) == first
    # A committed write arriving between stamp and row load must not poison
    # the cache with rows from a newer snapshot labelled with the old stamp.
    store._directory_cache.clear()
    store._directory_cache_bytes = 0
    original_connect = store._connect
    fired = []
    class CursorProxy:
        def __init__(self, cursor): self.cursor = cursor
        def __enter__(self): self.cursor.__enter__(); return self
        def __exit__(self, *args): return self.cursor.__exit__(*args)
        def __getattr__(self, name): return getattr(self.cursor, name)
        def execute(self, sql, *args):
            result = self.cursor.execute(sql, *args)
            if sql.startswith("SELECT revision") and not fired:
                fired.append(True)
                with original_connect(store.dsn) as writer:
                    writer.execute(f"UPDATE {store.table} SET current_step='concurrent'")
            return result
    class ConnProxy:
        def __init__(self, conn): self.conn = conn
        def __enter__(self): self.conn.__enter__(); return self
        def __exit__(self, *args): return self.conn.__exit__(*args)
        def cursor(self): return CursorProxy(self.conn.cursor())
    monkeypatch.setattr(store, "_connect", lambda dsn: ConnProxy(original_connect(dsn)))
    assert store.list_for_directory(TENANT) == first
    assert all(r.current_step == "concurrent" for r in store.list_for_directory(TENANT))
    # Ordinary coordinator get/list reads must bypass retained directory data.
    monkeypatch.setattr(store, "list_for_directory", lambda *_: pytest.fail("point/list read used directory cache"))
    assert store.get(TENANT, rows[0].idempotency_key).current_step == "concurrent"
    assert store.get_by_persona(TENANT, rows[0].persona_id).current_step == "concurrent"
    assert len(store.list_by_tenant(TENANT)) == len(store.list_all()) == 170


def test_fleet_uses_directory_inputs_and_documents_old_projection_differences(ledger, monkeypatch, tmp_path):
    store, db = ledger
    _wire(monkeypatch, store, db.rows, tmp_path)
    monkeypatch.setattr(store, "list_by_tenant_for_fleet", lambda *_: pytest.fail("old fleet-only projection used"))
    assert ps._persona_provisioning_records_shared(store, TENANT) == store.list_for_directory(TENANT)
    assert store.get(TENANT, db.rows[165].idempotency_key).references == db.rows[165].references
    directory = ps._get_persona_directory_snapshot(TENANT, snapshot_at=NOW)
    fleet = ps._get_persona_directory_snapshot(TENANT, snapshot_at=NOW, reuse_request_read=True)
    assert fleet == directory
    record = db.rows[165]
    metadata = fleet.records_by_id[record.persona_id]["metadata"]
    assert metadata["risk_profile"]["risk_level"] == "medium"
    assert metadata["risk_policy_owner_decision_request"] == record.references["risk_policy_owner_decision_request"]
    slim = deepcopy(record)
    slim.references = {k: ({} if k == "authoritative_readback" else v) for k, v in record.references.items() if k in store._FLEET_REFERENCE_KEYS}
    slim.result = {k: v for k, v in record.result.items() if k in store._FLEET_RESULT_KEYS}
    monkeypatch.setattr(ps, "_get_active_read_store", lambda: SimpleNamespace(get_persona=lambda _: None))
    monkeypatch.setattr(ps, "_get_active_write_owner", lambda: SimpleNamespace())
    full_persona, full = ps._persona_record_for_provisioning(record, payload=record.request_payload, owner="operator")
    _, old = ps._persona_record_for_provisioning(slim, payload=slim.request_payload, owner="operator")
    changed = sorted(k for k in full if full.get(k) != old.get(k))
    assert changed == sorted([
        "risk_level", "risk_profile", "risk_policy_resolution", "risk_policy_owner_decision_request",
        "provisioning_waiting_reason", "recommended_governance_action",
    ])
    assert full_persona["risk_level"] == "medium"
    # Create/readback response also consumes the keys that slim SQL discarded.
    assert "deployment_dispatch" in record.references and "deployment_dispatch" not in slim.references
    assert sorted(record.references) != sorted(slim.references)


def _benchmark():
    """Local, opt-in acceptance facts; never a deterministic CI timing gate."""
    import argparse
    import gc
    import platform
    import resource
    import statistics
    import tempfile
    import time
    from pathlib import Path
    from services.control_plane.bff.strategies.routes.common import read_persona_state_lookup

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", action="store_true", required=True)
    parser.add_argument("--mode", choices=("before", "after"), required=True)
    parser.add_argument("--surface", choices=("directory", "strategy_lookup", "persona_list"), required=True)
    parser.add_argument("--samples", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.samples <= 20:
        parser.error("samples must be between 1 and 20")

    def rss_kib():
        return int(next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines() if line.startswith("VmRSS:")))

    with _postgres() as (store, rows), pytest.MonkeyPatch.context() as patch, tempfile.TemporaryDirectory(prefix="ledger-benchmark-") as scratch:
        clients = _wire(patch, store, rows, Path(scratch))
        if args.mode == "before":
            patch.setattr(store, "list_for_directory", lambda tenant=None: store.list_by_tenant(tenant) if tenant else store.list_all())

        size_ms = []
        original_size = store._directory_size
        def measured_size(value):
            started = time.perf_counter()
            result = original_size(value)
            size_ms.append((time.perf_counter() - started) * 1000)
            return result
        patch.setattr(store, "_directory_size", measured_size)

        def call():
            if args.surface == "directory":
                assert len(store.list_for_directory(TENANT)) == 170
            elif args.surface == "strategy_lookup":
                result = read_persona_state_lookup(
                    directory_snapshot=ps._get_persona_directory_snapshot,
                    projected_state=ps._persona_record_projected_state,
                    operational_states={"paper_running", "live_running"},
                    tenant_id=TENANT, snapshot_at=NOW,
                )
                assert result.available and len(result.states_by_id) == 170
            else:
                response = clients[0].get("/bff/personas?page_size=200", headers=strategy_tests.HEADERS)
                assert response.status_code == 200, response.text

        gc.collect()
        rss_idle = rss_kib()
        started = time.perf_counter()
        call()
        cold_ms = (time.perf_counter() - started) * 1000
        rss_cold = rss_kib()
        warm_ms = []
        for _ in range(args.samples):
            started = time.perf_counter()
            call()
            warm_ms.append((time.perf_counter() - started) * 1000)
        gc.collect()
        import psycopg
        with psycopg.connect(store.dsn) as conn:
            shape = conn.execute(
                f'SELECT count(*), sum(pg_column_size("references")), sum(octet_length("references"::text)) FROM {store.table}'
            ).fetchone()
        rss_final = rss_kib()
        rss_peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        full_rows = store.list_all()
        started = time.perf_counter()
        full_entry_bytes = original_size((TENANT, (1, full_rows)))
        full_size_ms = (time.perf_counter() - started) * 1000
        print(json.dumps({
            "size_computation_ms": [round(ms, 3) for ms in size_ms],
            "full_entry_bytes": full_entry_bytes, "full_size_ms": round(full_size_ms, 3),
            "mode": args.mode, "surface": args.surface, "cold_ms": round(cold_ms, 3),
            "warm_ms": [round(ms, 3) for ms in warm_ms], "warm_median_ms": round(statistics.median(warm_ms), 3),
            "rss_kib": {"idle": rss_idle, "after_cold": rss_cold, "after_warm_gc": rss_final, "peak": rss_peak},
            "cache_retained_bytes": store._directory_cache_bytes, "cache_entries": len(store._directory_cache),
            "postgres_shape": {"rows": shape[0], "references_column_bytes": shape[1], "references_text_bytes": shape[2]},
            "python": platform.python_version(),
        }, sort_keys=True))
        for client in clients[:2]:
            client.close()


if __name__ == "__main__":
    _benchmark()


def test_explicit_read_store_projects_ledger_rows_without_a_composed_service(monkeypatch):
    """A read-only caller outside the BFF app supplies its read store and never reaches a write owner."""
    rows = [ProvisioningRecord(
        tenant_id=tenant, idempotency_key=pid, request_hash=pid, normalized_name=pid, persona_id=pid,
        request_payload={"name": pid, "tenant_id": tenant, "requested_by": "operator"}, state="succeeded",
        current_step="authoritative_readback", references={}, created_at=NOW, updated_at=NOW,
    ) for pid, tenant in (("owned", TENANT), ("ledger-only", TENANT), ("foreign", "other"))]
    store = PostgresPersonaProvisioningStore("sql-double", connect=_SQLDouble(rows).connect)
    monkeypatch.setattr(ps, "_PERSONA_PROVISIONING_STORE", store)
    monkeypatch.setattr(ps, "_composed_persona_service", None)
    owned = {"id": "owned", "persona_id": "owned", "name": "owned", "metadata": {"tenant_id": TENANT}}
    reads = SimpleNamespace(list_personas=lambda **_: [owned], get_persona=lambda pid: None)
    snapshot = ps._get_persona_directory_snapshot(TENANT, read_store=reads)
    assert set(snapshot.records_by_id) == {"owned", "ledger-only"} and snapshot.total == 2
    # Without an explicit store the uncomposed service still fails closed.
    with pytest.raises(RuntimeError, match="read_store requested outside"):
        ps._get_persona_directory_snapshot(TENANT)
