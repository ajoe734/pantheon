"""Tests for optional Postgres evidence store pilot (source-ingest).

Uses fakes by default so the tests run without psycopg, plus an optional real
Postgres regression when a test DSN is configured.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# Fake Postgres infrastructure
# ---------------------------------------------------------------------------

class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConnection:
    """Shared mutable state so tests can inspect DDL and data."""

    rows: list = []
    statements: list = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql, params=()):
        self.statements.append(sql)
        normalized = " ".join(sql.split()).upper()
        if normalized.startswith("CREATE"):
            return _FakeCursor([])
        if normalized.startswith("INSERT INTO"):
            record_id, record_type, payload_json = params[0], params[1], params[2]
            payload = json.loads(payload_json)
            for existing in self.rows:
                if existing[0] == record_id and existing[1] == record_type:
                    existing[2] = payload
                    return _FakeCursor([])
            self.rows.append([record_id, record_type, payload])
            return _FakeCursor([])
        if normalized.startswith("SELECT"):
            return _FakeCursor([(row[1], row[2]) for row in self.rows])
        return _FakeCursor([])


def _make_fake_psycopg():
    conn = _FakeConnection()
    return SimpleNamespace(connect=lambda dsn: conn), conn


def _write_stable_knowledge_object_across_bundles(repo):
    from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem
    from services.source_ingestion.connectors.base import SourceRecord

    source = SourceRecord(
        source_id="src-stable",
        connector_id="conn-stable",
        source_type="paper",
        title="Stable source",
        content_ref="ref://stable",
    )
    item = EvidenceItem(
        evidence_item_id="evi-stable",
        source_id=source.source_id,
        item_type="text_chunk",
        content_ref="ref://stable#chunk-1",
        citation_label="stable#chunk-1",
        body="Stable evidence receives a new run-scoped bundle.",
    )
    builder = EvidenceBundleBuilder(repo)
    first_bundle = builder.build_bundle(
        source_records=[source],
        evidence_items=[item],
        summary="First bundle",
        created_by="source-ingest",
        evidence_bundle_id="evbundle-first",
    )
    builder.build_knowledge_object(
        knowledge_object_id="ko-stable",
        source_record=source,
        evidence_item=item,
        evidence_bundle=first_bundle,
        title=source.title,
        text=item.body,
    )
    later_bundle = builder.build_bundle(
        source_records=[source],
        evidence_items=[item],
        summary="Later bundle",
        created_by="source-ingest",
        evidence_bundle_id="evbundle-later",
    )
    builder.build_knowledge_object(
        knowledge_object_id="ko-stable",
        source_record=source,
        evidence_item=item,
        evidence_bundle=later_bundle,
        title=source.title,
        text=item.body,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_read_source_records_for_tenant_uses_read_only_scoped_postgres_query(monkeypatch, tmp_path):
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.pg_store import read_source_records_for_tenant

    source = SourceRecord(
        source_id="src-tenant-bound", connector_id="conn", source_type="paper",
        title="Persisted normalized record", content_ref="https://example.test/source",
        metadata={"tenant_id": "tenant-a"},
    )
    statements = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=()):
            statements.append((" ".join(sql.split()), params))
            if sql.startswith("SELECT"):
                assert params == ("source_record", "tenant-a")
                return _FakeCursor([(source.to_dict(),)])
            return _FakeCursor([])

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=lambda _dsn, **kwargs: Connection()))
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_DSN", "postgresql://readonly/test")

    records = read_source_records_for_tenant(jsonl_path=tmp_path / "absent.jsonl", tenant_id="tenant-a")

    assert [record.to_dict() for record in records] == [source.to_dict()]
    assert statements[0][0] == "SET default_transaction_read_only = on"
    assert "payload->'metadata'->>'tenant_id' = %s" in statements[2][0]
    assert "tenant-a" not in statements[2][0]


def test_read_source_records_for_tenant_rejects_mis_scoped_owner_result(monkeypatch, tmp_path):
    from services.source_ingestion.pg_store import read_source_records_for_tenant

    foreign_payload = {
        "source_id": "src-foreign",
        "connector_id": "conn",
        "source_type": "paper",
        "title": "Foreign persisted source",
        "content_ref": "https://example.test/foreign",
        "status": "normalized",
        "metadata": {"tenant_id": "tenant-b"},
    }

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, _params=()):
            return _FakeCursor([(foreign_payload,)]) if sql.startswith("SELECT") else _FakeCursor([])

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=lambda _dsn, **kwargs: Connection()))
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_DSN", "postgresql://readonly/test")

    from services.knowledge.evidence.models import EvidenceValidationError
    with pytest.raises(EvidenceValidationError, match="outside the requested tenant"):
        read_source_records_for_tenant(jsonl_path=tmp_path / "absent.jsonl", tenant_id="tenant-a")


def test_read_source_records_for_tenant_rejects_unscoped_and_foreign(monkeypatch, tmp_path):
    from services.source_ingestion.pg_store import read_source_records_for_tenant

    with pytest.raises(ValueError, match="explicit non-wildcard tenant_id"):
        read_source_records_for_tenant(jsonl_path=tmp_path / "absent.jsonl", tenant_id="")
    with pytest.raises(ValueError, match="explicit non-wildcard tenant_id"):
        read_source_records_for_tenant(jsonl_path=tmp_path / "absent.jsonl", tenant_id="*")


def test_build_source_evidence_repository_jsonl_default():
    """JSONL remains default when env is empty."""
    from services.source_ingestion.pg_store import build_source_evidence_repository
    from services.knowledge.evidence import JsonlEvidenceRepository

    data_dir = tempfile.mkdtemp()
    path = Path(data_dir) / "source_evidence.jsonl"

    with mock.patch.dict("os.environ", {}, clear=True):
        repo = build_source_evidence_repository(path)

    assert isinstance(repo, JsonlEvidenceRepository)


def test_build_source_evidence_repository_postgres_env_gated():
    """Postgres path activates only when SOURCE_INGEST_EVIDENCE_BACKEND=postgres."""
    from services.source_ingestion.pg_store import (
        PostgresSourceEvidenceRepository,
        build_source_evidence_repository,
    )

    _FakeConnection.rows = []
    _FakeConnection.statements = []
    fake_psycopg, _conn = _make_fake_psycopg()

    path = Path(tempfile.mkdtemp()) / "source_evidence.jsonl"

    with (
        mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}),
        mock.patch.dict(
            "os.environ",
            {
                "SOURCE_INGEST_EVIDENCE_BACKEND": "postgres",
                "SOURCE_INGEST_EVIDENCE_DSN": "postgresql://source-ingest-writer@example/db",
            },
            clear=True,
        ),
    ):
        repo = build_source_evidence_repository(path)

    assert isinstance(repo, PostgresSourceEvidenceRepository)
    assert any("CREATE SCHEMA IF NOT EXISTS" in s for s in _FakeConnection.statements)
    assert any("CREATE TABLE IF NOT EXISTS" in s for s in _FakeConnection.statements)


def test_postgres_evidence_repository_write_and_reload():
    """Write operations upsert to Postgres; reload restores in-memory state."""
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository
    from services.source_ingestion.connectors.base import SourceRecord

    _FakeConnection.rows = []
    _FakeConnection.statements = []
    fake_psycopg, _conn = _make_fake_psycopg()

    with mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}):
        repo = PostgresSourceEvidenceRepository(
            dsn="postgresql://test@example/db", bootstrap=True
        )
        source = SourceRecord(
            source_id="src-1",
            connector_id="conn-test",
            source_type="paper",
            title="Test Paper",
            content_ref="ref://test",
        )
        repo.add_source_record(source)

    # In-memory state is current.
    assert repo.get_source_record("src-1") is not None

    # Postgres row was written.
    insert_stmts = [s for s in _FakeConnection.statements if "INSERT INTO" in s.upper()]
    assert insert_stmts, "expected at least one INSERT"

    # Reload re-populates from Postgres rows.
    _FakeConnection.statements = []
    with mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}):
        repo.reload()

    assert repo.get_source_record("src-1") is not None


def test_postgres_reload_uses_dependency_topology_after_stable_object_upsert():
    """A stable KO may point to a bundle appended after the KO's original row."""
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    _FakeConnection.rows = []
    _FakeConnection.statements = []
    fake_psycopg, _conn = _make_fake_psycopg()

    with mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}):
        repo = PostgresSourceEvidenceRepository(
            dsn="postgresql://test@example/db", bootstrap=True
        )
        _write_stable_knowledge_object_across_bundles(repo)

        record_order = [[row[1], row[0]] for row in _FakeConnection.rows]
        assert ["knowledge_object", "ko-stable"] in record_order
        assert ["evidence_bundle", "evbundle-later"] in record_order
        assert record_order.index(["knowledge_object", "ko-stable"]) < record_order.index(
            ["evidence_bundle", "evbundle-later"]
        )

        restarted = PostgresSourceEvidenceRepository(
            dsn="postgresql://test@example/db", bootstrap=False
        )

    assert restarted.get_knowledge_object("ko-stable").evidence_bundle_id == "evbundle-later"


def test_real_postgres_reload_uses_dependency_topology_after_stable_object_upsert():
    dsn = os.getenv("SOURCE_INGEST_TEST_POSTGRES_DSN") or os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("SOURCE_INGEST_TEST_POSTGRES_DSN or TEST_DATABASE_URL is not configured")
    psycopg = pytest.importorskip("psycopg")
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    schema = f"source_ingest_reload_{uuid.uuid4().hex[:16]}"
    table = f"{schema}.source_evidence"
    try:
        repo = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True)
        _write_stable_knowledge_object_across_bundles(repo)
        with repo._connect() as conn:
            rows = conn.execute(
                f"SELECT record_type,record_id FROM {repo.table} ORDER BY append_id"
            ).fetchall()
        assert rows.index(("knowledge_object", "ko-stable")) < rows.index(
            ("evidence_bundle", "evbundle-later")
        )

        restarted = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=False)
        assert restarted.get_knowledge_object("ko-stable").evidence_bundle_id == "evbundle-later"
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_postgres_evidence_repository_reload_preserves_reference_validation():
    """Reload applies normal evidence invariants instead of trusting raw rows."""
    from services.knowledge.evidence.models import EvidenceValidationError
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    _FakeConnection.rows = [
        [
            "evi-orphan",
            "evidence_item",
            {
                "evidence_item_id": "evi-orphan",
                "source_id": "missing-source",
                "item_type": "text_chunk",
                "content_ref": "ref://orphan",
                "citation_label": "orphan",
                "body": "orphaned evidence",
            },
        ]
    ]
    _FakeConnection.statements = []
    fake_psycopg, _conn = _make_fake_psycopg()

    with (
        mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}),
        pytest.raises(EvidenceValidationError, match="unknown source_id"),
    ):
        PostgresSourceEvidenceRepository(dsn="postgresql://test@example/db", bootstrap=False)


def test_postgres_evidence_repository_enforces_write_ownership():
    """Schema DDL includes the write-ownership table for source_ingest."""
    _FakeConnection.rows = []
    _FakeConnection.statements = []
    fake_psycopg, _conn = _make_fake_psycopg()

    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    with mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}):
        PostgresSourceEvidenceRepository(
            dsn="postgresql://test@example/db",
            table="source_ingest.source_evidence",
            bootstrap=True,
        )

    ddl = " ".join(_FakeConnection.statements)
    assert "source_ingest" in ddl.lower()


def test_build_source_evidence_repository_invalid_backend():
    from services.source_ingestion.pg_store import build_source_evidence_repository

    path = Path(tempfile.mkdtemp()) / "source_evidence.jsonl"
    with mock.patch.dict("os.environ", {"SOURCE_INGEST_EVIDENCE_BACKEND": "redis"}, clear=True):
        with pytest.raises(ValueError, match="must be jsonl or postgres"):
            build_source_evidence_repository(path)


def test_scoped_record_id_collision_safe():
    from services.source_ingestion.pg_store import _scoped_record_id

    # Legacy records without @ prefix stay bare
    assert _scoped_record_id(None, "src-1") == "src-1"
    assert _scoped_record_id(None, "t1:a:x") == "t1:a:x"
    # Legacy records starting with @ are escaped
    assert _scoped_record_id(None, "@t1:a:x") == "@@t1:a:x"

    # Tenanted records have distinguished @t prefix
    assert _scoped_record_id("a", "x") == "@t1:a:x"
    assert _scoped_record_id("tenant-1", "src-1") == "@t8:tenant-1:src-1"

    # No collision between legacy t1:a:x and tenanted ('a', 'x')
    assert _scoped_record_id(None, "t1:a:x") != _scoped_record_id("a", "x")
    # No collision between escaped legacy @t1:a:x and tenanted ('a', 'x')
    assert _scoped_record_id(None, "@t1:a:x") != _scoped_record_id("a", "x")


def test_postgres_write_failure_rolls_back_in_memory_state():
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository
    from services.source_ingestion.connectors.base import SourceRecord

    _FakeConnection.rows = []
    _FakeConnection.statements = []
    fake_psycopg, _conn = _make_fake_psycopg()

    with mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}):
        repo = PostgresSourceEvidenceRepository(dsn="postgresql://test@example/db", bootstrap=True)
        source = SourceRecord(
            source_id="fail-src",
            connector_id="conn-test",
            source_type="paper",
            title="Fail Paper",
            content_ref="ref://fail",
            metadata={"tenant_id": "tenant-test", "source_dedupe_key": "dk-fail"},
        )
        with mock.patch.object(repo, "_upsert", side_effect=RuntimeError("disk write failed")):
            with pytest.raises(RuntimeError, match="disk write failed"):
                repo.add_source_record(source)

        assert repo.get_source_record("fail-src", tenant_id="tenant-test") is None
        assert repo.get_source_record_by_dedupe_key("dk-fail", tenant_id="tenant-test") is None


def test_real_postgres_legacy_and_tenanted_record_coexistence():
    dsn = os.getenv("SOURCE_INGEST_TEST_POSTGRES_DSN") or os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("SOURCE_INGEST_TEST_POSTGRES_DSN or TEST_DATABASE_URL is not configured")
    psycopg = pytest.importorskip("psycopg")
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository
    from services.source_ingestion.connectors.base import SourceRecord

    schema = f"coexist_{uuid.uuid4().hex[:16]}"
    table = f"{schema}.source_evidence"
    try:
        repo = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=True)
        # Add legacy record whose ID could have collided with tenanted key
        legacy = SourceRecord(
            source_id="t1:a:x",
            connector_id="conn-test",
            source_type="internal_note",
            title="Legacy Note",
            content_ref="ref://legacy",
        )
        repo.add_source_record(legacy)

        # Add tenanted record
        tenanted = SourceRecord(
            source_id="x",
            connector_id="conn-test",
            source_type="internal_note",
            title="Tenanted Note",
            content_ref="ref://tenanted",
            metadata={"tenant_id": "a"},
        )
        repo.add_source_record(tenanted)

        # Reload from database and verify both records survive without collision
        reloaded = PostgresSourceEvidenceRepository(dsn=dsn, table=table, bootstrap=False)
        assert reloaded.get_source_record("t1:a:x", tenant_id=None) is not None
        assert reloaded.get_source_record("x", tenant_id="a") is not None
        assert reloaded.get_source_record("t1:a:x", tenant_id=None).title == "Legacy Note"
        assert reloaded.get_source_record("x", tenant_id="a").title == "Tenanted Note"
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture
def bounded_distillation_pg(monkeypatch):
    dsn = os.getenv("SOURCE_INGEST_TEST_POSTGRES_DSN") or os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("SOURCE_INGEST_TEST_POSTGRES_DSN or TEST_DATABASE_URL is not configured")
    psycopg = pytest.importorskip("psycopg")
    schema = f"distillation_{uuid.uuid4().hex[:16]}"
    table = f'"{schema}"."source_evidence"'
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_DSN", dsn)
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_TABLE", f"{schema}.source_evidence")
    with psycopg.connect(dsn) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f"CREATE TABLE {table} (append_id bigserial PRIMARY KEY, record_type text, payload jsonb, change_xid xid8 DEFAULT pg_current_xact_id(), evidence_tenant_id text GENERATED ALWAYS AS (payload->'metadata'->>'tenant_id') STORED)")
    try:
        yield psycopg, dsn, table
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_bounded_distillation_real_pg_backlog_and_revisions(bounded_distillation_pg, tmp_path):
    """The incident's 27,803 rows must never become one Python payload list."""
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.distillation_worker import DistillationJobQueue, source_version_digest
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    psycopg, dsn, table = bounded_distillation_pg
    cache = SourceAdmissionCache()
    base = SourceRecord(source_id="eligible", connector_id="conn", source_type="paper",
                        title="Paper", content_ref="ref://paper", metadata={"tenant_id": "tenant-a"}).to_dict()
    with psycopg.connect(dsn) as conn:
        # Large market payloads precede the eligible rows, as on hosted.
        conn.execute(
            f"INSERT INTO {table} (record_type, payload) "
            "SELECT 'source_record', %s::jsonb || jsonb_build_object('source_id', 'market-' || n, "
            "'source_type', 'market', 'metadata', jsonb_build_object('tenant_id', 'tenant-a', "
            "'collector_market_bundle', true, 'body', repeat('m', 2048))) FROM generate_series(1, 27598) n",
            (json.dumps(base),),
        )
        conn.execute(
            f"INSERT INTO {table} (record_type, payload) "
            "SELECT 'source_record', %s::jsonb || jsonb_build_object('source_id', 'paper-' || n) "
            "FROM generate_series(1, 205) n", (json.dumps(base),),
        )
    queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
    summary = {}

    def read():
        return read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused.jsonl", tenant_id="tenant-a", limit=100,
            already_admitted=lambda source: queue.get(source.source_id, source_version_digest(source)) is not None,
            summary=summary, admission_cache=cache,
        )

    batches = []
    for expected_size in (100, 100, 5, 0):
        batch = read()
        assert len(batch) == expected_size
        assert summary["eligible_source_count"] == 205
        assert summary["source_summary_origin"] == "source-ingest.postgres.change_xid_memo"
        batches.extend(source.source_id for source in batch)
        for source in batch:
            job = queue.enqueue_source_record(source)
            if int(source.source_id.split("-")[1]) % 2:
                queue.mark_skipped(job.job_id, reason="completed", processed_at=1)
        cache.confirm_admitted()
        queue.prune(now=1000, terminal_retention_seconds=10)
    assert batches == [f"paper-{i}" for i in range(1, 206)]
    # A revision retains its old append_id, so an enduring high-water mark
    # would lose it. Each catch-up starts a new read-only snapshot instead.
    with psycopg.connect(dsn) as conn:
        revision_xid = conn.execute(f"UPDATE {table} SET change_xid = pg_current_xact_id(), payload = jsonb_set(payload, '{{title}}', '\"Revised paper\"') "
                     "WHERE payload->>'source_id' = 'paper-1' RETURNING change_xid::text").fetchone()[0]
    # Other tests/owners in a shared PG cluster may still hold an older xid.
    # Wait for the revision to enter the commit-safe range, rather than assume
    # that committing this connection alone advances the global snapshot xmin.
    import time
    deadline = time.monotonic() + 10
    with psycopg.connect(dsn, autocommit=True) as observer:
        while int(observer.execute("SELECT pg_snapshot_xmin(pg_current_snapshot())::text").fetchone()[0]) <= int(revision_xid):
            if time.monotonic() >= deadline:
                pytest.fail("unrelated transaction still pins xmin")
            time.sleep(0.02)
    revised = read()
    assert [s.source_id for s in revised] == ["paper-1"]
    assert revised[0].title == "Revised paper"
    assert queue.version_count("paper-1") == 1
    queue.enqueue_source_record(revised[0])
    assert queue.version_count("paper-1") == 2


def test_bounded_distillation_real_pg_eligibility_and_scope(bounded_distillation_pg, tmp_path):
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.pg_store import read_source_records_for_tenant

    psycopg, dsn, table = bounded_distillation_pg
    markers = [None, False, 0, "", [], {}, True, "false", [1], {"bundle": "b"}]
    payloads = [SourceRecord(source_id=f"market-{i}", connector_id="conn", source_type="market",
                             title="Market", content_ref="ref://market",
                             metadata={"tenant_id": "tenant-a", "collector_market_bundle": marker}).to_dict()
                for i, marker in enumerate(markers)]
    payloads.extend([
        {**payloads[0], "source_id": "rejected", "status": "rejected"},
        {**payloads[0], "source_id": "foreign", "metadata": {"tenant_id": "tenant-b"}},
        {**payloads[0], "source_id": "unowned", "metadata": {}},
        {**payloads[0], "source_id": "paper", "source_type": "paper", "metadata": {"tenant_id": "tenant-a", "collector_market_bundle": True}},
    ])
    legacy = {**payloads[0], "source_id": "missing-status"}
    legacy.pop("status")
    payloads.append(legacy)
    with psycopg.connect(dsn) as conn:
        for payload in payloads:
            conn.execute(f"INSERT INTO {table} (record_type, payload) VALUES ('source_record', %s::jsonb)",
                         (json.dumps(payload),))
    summary = {}
    records = read_source_records_for_tenant(jsonl_path=tmp_path / "unused", tenant_id="tenant-a",
                                             limit=100, summary=summary)
    assert [s.source_id for s in records] == [*[f"market-{i}" for i in range(6)], "paper", "missing-status"]
    assert summary["eligible_source_count"] == 8


@pytest.fixture
def admission_pg_fake(monkeypatch):
    """Model rows and concurrent revisions; Python work must run disconnected."""
    import hashlib
    from services.source_ingestion.connectors.base import SourceRecord

    state = SimpleNamespace(rows={}, statements=[], connected=0, fail_payload=False,
                            before_payload=None, dict_rows=False)
    for i in range(1, 251):
        state.rows[i] = SourceRecord(
            source_id=f"s-{i}", connector_id="conn", source_type="paper", title="Paper",
            content_ref="ref://paper", metadata={"tenant_id": "tenant-a"},
        ).to_dict()

    def fingerprint(payload):
        return hashlib.md5(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    state.revisions = {}
    state.fingerprints = {}
    state.next_xid = 10
    state.fail_page_after = None
    state.fail_change_after = None

    class QueryCanceled(Exception):
        sqlstate = "57014"

    def sync():
        for i, payload in state.rows.items():
            fp = fingerprint(payload)
            if state.fingerprints.get(i) != fp:
                state.revisions[i] = str(state.next_xid)
                state.next_xid += 1
                state.fingerprints[i] = fp

    state.sync = sync

    class Connection:
        def __enter__(self):
            state.connected += 1
            return self

        def __exit__(self, *_):
            state.connected -= 1

        def execute(self, sql, params=()):
            state.statements.append((sql, params))
            if sql.startswith("SET"):
                return _FakeCursor([])
            if not sql.startswith("SELECT payload"):
                sync()
            assert "COUNT(" not in sql and "collector_market_bundle" not in sql
            if sql.startswith("SELECT pg_snapshot_xmin"):
                rows, names = [(str(state.next_xid),)], ("high_bound",)
            elif sql.startswith("SELECT payload"):
                assert "append_id = ANY(%s)" in sql
                assert len(params[1]) <= 100
                if state.fail_payload:
                    raise RuntimeError("payload read failed")
                if state.before_payload:
                    callback, state.before_payload = state.before_payload, None
                    callback()
                    sync()
                rows = [(payload, i, fingerprint(payload), state.revisions[i]) for i in params[1]
                        if (payload := state.rows.get(i)) is not None]
                names = ("payload", "append_id", "payload_fingerprint", "change_xid")
            elif sql.startswith("SELECT append_id FROM"):
                assert "payload" not in sql
                rows = [(i,) for i in params[1] if i in state.rows]
                names = ("append_id",)
            else:
                assert "payload" not in sql and "md5" not in sql and "->" not in sql
                assert "evidence_tenant_id = %s" in sql
                if sql.startswith("WITH batch"):
                    after, page_size, tenant = params
                    assert tenant == "tenant-a"
                    if after == state.fail_page_after:
                        state.fail_page_after = None
                        raise QueryCanceled("middle page")
                    ids = [i for i in sorted(state.rows) if i > after][:page_size]
                else:
                    if len(params) == 6 and params[4] == state.fail_change_after:
                        state.fail_change_after = None
                        raise QueryCanceled("middle delta page")
                    low, high = map(int, params[1:3])
                    after = (int(params[3]), params[4]) if len(params) == 6 else (-1, -1)
                    ids = [i for i in sorted(state.rows, key=lambda i: (int(state.revisions[i]), i))
                           if low <= int(state.revisions[i]) < high
                           and (int(state.revisions[i]), i) > after][:params[-1]]
                rows = [(i, state.revisions[i], True) for i in ids] if sql.startswith("WITH batch") else [(i, state.revisions[i]) for i in ids]
                names = ("append_id", "change_xid", "in_scope") if sql.startswith("WITH batch") else ("append_id", "change_xid")
            return _FakeCursor([dict(zip(names, row)) for row in rows] if state.dict_rows else rows)

    def connect(dsn, **kwargs):
        assert kwargs == {"autocommit": True, "application_name": "distillation-worker"}
        return Connection()

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_DSN", "postgresql://unused/test")
    original = SourceRecord.from_dict

    def decode(payload):
        assert state.connected == 0
        return original(payload)

    monkeypatch.setattr(SourceRecord, "from_dict", decode)
    return state


@pytest.mark.parametrize("dict_rows", [False, True])
def test_admission_fingerprints_skip_history_and_detect_old_revisions(admission_pg_fake, tmp_path, dict_rows):
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    pg = admission_pg_fake
    pg.dict_rows = dict_rows
    cache = SourceAdmissionCache()
    receipts = {f"s-{i}" for i in range(1, 151)}
    lookups = []

    def admitted(source):
        assert pg.connected == 0
        lookups.append(source.source_id)
        return source.source_id in receipts

    def read():
        summary = {}
        batch = read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100, summary=summary,
            already_admitted=admitted, admission_cache=cache,
        )
        return batch, summary

    batch, summary = read()
    assert [s.source_id for s in batch] == [f"s-{i}" for i in range(151, 251)]
    assert len(lookups) == summary["source_payloads_decoded"] == 250
    assert summary["eligible_source_count"] == 250
    receipts.update(s.source_id for s in batch)
    cache.confirm_admitted()
    pg.statements.clear()
    lookups.clear()
    assert read()[0] == []
    assert lookups == []
    assert not any("md5(payload::text)" in sql for sql, _ in pg.statements)
    assert not any(sql.startswith("SELECT payload") for sql, _ in pg.statements)

    pg.rows[1]["title"] = "old append id revised"
    receipts.remove("s-1")
    batch, summary = read()
    assert [s.source_id for s in batch] == ["s-1"]
    assert batch[0].title == "old append id revised"
    assert summary["source_payloads_decoded"] == 1
    # No confirmation on failure: the next tick must offer the same revision.
    assert [s.source_id for s in read()[0]] == ["s-1"]
    cache.confirm_admitted()
    assert read()[0] == []
    del pg.rows[2]
    read()
    assert 2 not in cache.checked


def test_admission_cache_retries_failure_and_handles_projection_race(admission_pg_fake, tmp_path):
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    pg = admission_pg_fake
    pg.rows = {1: pg.rows[1]}
    cache = SourceAdmissionCache()

    def read():
        return read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100,
            admission_cache=cache, already_admitted=lambda _: False,
        )

    pg.fail_payload = True
    with pytest.raises(RuntimeError, match="PostgreSQL evidence query failed"):
        read()
    assert not cache.checked
    pg.fail_payload = False
    pg.before_payload = lambda: pg.rows[1].update(title="changed after projection")
    assert read()[0].title == "changed after projection"
    cache.confirm_admitted()
    # The payload fetch's fingerprint, not the stale projection's, was saved.
    assert read() == []
    cache.scope = ("different database", "same-table", "tenant-a")
    assert len(read()) == 1


def test_admission_cache_cap_never_loses_rows(admission_pg_fake, tmp_path):
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    cache = SourceAdmissionCache(max_entries=1)
    with pytest.raises(RuntimeError, match="memo capacity exceeded"):
        read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100,
            admission_cache=cache, already_admitted=lambda _: True,
        )
    # Fail closed before advancing over an untracked id. No source is treated
    # as admitted and no unbounded fallback memo is allocated.
    assert len(cache.revisions) == 1 and cache.baseline_after == 1
    assert not cache.checked


def test_admission_hosted_shape_matches_legacy(bounded_distillation_pg, tmp_path, monkeypatch):
    """Opt-in legacy comparison: its repeated 73s scans exceed CI's 300s cap."""
    import time
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.distillation_worker import DistillationJobQueue, source_version_digest
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    if os.getenv("SOURCE_INGEST_ADMISSION_CAPACITY_BENCHMARK") != "1":
        pytest.skip("set SOURCE_INGEST_ADMISSION_CAPACITY_BENCHMARK=1 for the legacy comparison")
    psycopg, dsn, table = bounded_distillation_pg
    size = 58422
    base = SourceRecord(
        source_id="paper", connector_id="papers", source_type="paper", title="Momentum research",
        content_ref="https://example.test/research", metadata={"tenant_id": "tenant-a"},
    ).to_dict()
    with psycopg.connect(dsn) as conn:
        conn.execute(
            f"INSERT INTO {table} (record_type, payload) SELECT 'source_record', %s::jsonb || "
            "jsonb_build_object('source_id', 'paper-' || n, 'metadata', "
            "jsonb_build_object('tenant_id', 'tenant-a', 'body', repeat(md5(n::text), 64))) "
            "FROM generate_series(1, %s) n", (json.dumps(base), size),
        )
        for payload in [
            {**base, "source_id": "rejected", "status": "rejected"},
            {**base, "source_id": "market", "source_type": "market",
             "metadata": {"tenant_id": "tenant-a", "collector_market_bundle": True}},
            {**base, "source_id": "foreign", "metadata": {"tenant_id": "tenant-b"}},
        ]:
            conn.execute(f"INSERT INTO {table} (record_type, payload) VALUES ('source_record', %s::jsonb)",
                         (json.dumps(payload),))
        conn.execute(f"ANALYZE {table}")
        initial = conn.execute(f"SELECT payload FROM {table} WHERE append_id <= %s ORDER BY append_id",
                               (size - 205,)).fetchall()
    queue = DistillationJobQueue(tmp_path / "capacity.sqlite3")
    # Bulk-load the existing durable receipts, including pruned payloads, with
    # the production schema/indexes. Actual queue.get is used by both readers.
    receipts = [(s.source_id, source_version_digest(s))
                for row in initial for s in [SourceRecord.from_dict(row[0])]]
    del initial
    with queue._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "INSERT INTO distillation_source_versions VALUES (?, ?, 'source_record.normalized.v1', '{}', 1)",
            receipts,
        )
        conn.executemany(
            "INSERT INTO distillation_outbox (job_id,event_id,source_id,source_digest,event_version,"
            "idempotency_key,status,enqueued_at,processed_at,available_at,max_attempts,updated_at,pruned_at) "
            "VALUES (?, ?, ?, ?, 'source_record.normalized.v1', ?, 'done', 1, 1, 1, 3, 1, 1)",
            [(sid, sid, sid, digest, sid) for sid, digest in receipts],
        )
        conn.execute("COMMIT")
    del receipts
    cache = SourceAdmissionCache()
    decoded = 0
    lookups = 0
    original = SourceRecord.from_dict

    def decode(payload):
        nonlocal decoded
        decoded += 1
        return original(payload)

    monkeypatch.setattr(SourceRecord, "from_dict", decode)

    def admitted(source):
        nonlocal lookups
        lookups += 1
        return queue.get(source.source_id, source_version_digest(source)) is not None

    where = ("record_type = 'source_record' AND payload->'metadata'->>'tenant_id' = 'tenant-a' "
             "AND COALESCE(payload->>'status', 'normalized') = 'normalized' "
             "AND NOT (payload->>'source_type' = 'market' AND "
             "COALESCE(payload->'metadata'->'collector_market_bundle', 'null'::jsonb) "
             "NOT IN ('null'::jsonb, 'false'::jsonb, '0'::jsonb, '\"\"'::jsonb, '[]'::jsonb, '{}'::jsonb))")
    legacy_transaction_seconds = 0.0

    def legacy_read():
        # The previous count + REPEATABLE READ server-cursor path, including
        # Python decoding/digesting/production queue lookups inside the txn.
        nonlocal legacy_transaction_seconds
        selected = []
        started = time.perf_counter()
        with psycopg.connect(dsn) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0] >= size
            with conn.cursor(name="legacy_distillation") as cur:
                cur.execute(f"SELECT payload, append_id FROM {table} WHERE {where} ORDER BY append_id")
                while rows := cur.fetchmany(100):
                    for row in rows:
                        source = SourceRecord.from_dict(row[0])
                        if not admitted(source):
                            selected.append(source)
                            if len(selected) == 100:
                                break
                    if len(selected) == 100:
                        break
        legacy_transaction_seconds = time.perf_counter() - started
        return selected

    # Capture an upper bound on statement/transaction duration by timing each
    # entire read-only connection (SETs, SELECT, transfer and disconnect).
    real_connect = psycopg.connect
    new_transactions = []

    class TimedConnection:
        def __init__(self, *args, **kwargs):
            self.conn = real_connect(*args, **kwargs)

        def __enter__(self):
            self.started = time.perf_counter()
            self.conn.__enter__()
            return self.conn

        def __exit__(self, *args):
            try:
                return self.conn.__exit__(*args)
            finally:
                new_transactions.append(time.perf_counter() - self.started)

    measurements = []
    for tick in range(6):
        if tick == 1:
            # A process restart in the middle of the initial backlog.
            cache = SourceAdmissionCache()
        if tick == 4:
            # Old append-id revision, one new append, scope/status/market traps.
            with real_connect(dsn) as conn:
                conn.execute(f"UPDATE {table} SET change_xid = pg_current_xact_id(), payload = jsonb_set(payload, '{{title}}', '\"Revised old paper\"') "
                             "WHERE append_id = 1")
                conn.execute(f"INSERT INTO {table} (record_type, payload) VALUES ('source_record', %s::jsonb)",
                             (json.dumps({**base, "source_id": "new-paper"}),))
        results = []
        for name, reader in [
            ("legacy", legacy_read),
            ("projection", lambda: read_source_records_for_tenant(
                jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100,
                already_admitted=admitted, admission_cache=cache,
            )),
        ]:
            decoded = lookups = 0
            new_transactions.clear()
            wall, cpu = time.perf_counter(), time.process_time()
            if name == "projection":
                monkeypatch.setattr(psycopg, "connect", TimedConnection)
            try:
                batch = reader()
            finally:
                monkeypatch.setattr(psycopg, "connect", real_connect)
            measurements.append(dict(
                tick=tick, reader=name, rows=size, selected=len(batch), decoded=decoded, lookups=lookups,
                wall_seconds=time.perf_counter() - wall, cpu_seconds=time.process_time() - cpu,
                longest_transaction_upper_seconds=(max(new_transactions, default=0)
                                                   if name == "projection" else legacy_transaction_seconds),
            ))
            print("ADMISSION_TICK=" + json.dumps(measurements[-1], sort_keys=True), flush=True)
            results.append([s.to_dict() for s in batch])
        assert results[0] == results[1]
        assert len(batch) == [100, 100, 5, 0, 2, 0][tick]
        if tick in (3, 5):
            assert measurements[-1]["decoded"] == measurements[-1]["lookups"] == 0
        for source in batch:
            queue.enqueue_source_record(source)
        cache.confirm_admitted()
    wall, cpu = time.perf_counter(), time.process_time()
    queue.metrics()
    residual = {"read": "queue.metrics GROUP BY status over all outbox rows",
                "rows": size + 2, "wall_seconds": time.perf_counter() - wall,
                "cpu_seconds": time.process_time() - cpu}
    print("ADMISSION_CAPACITY=" + json.dumps({"ticks": measurements, "residual": residual}, sort_keys=True))


def test_admission_projection_scaling_budget(bounded_distillation_pg, tmp_path):
    """Opt-in local 1x/2x/10x budget measurement, with no timing CI gate."""
    import sys
    import time
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    if os.getenv("SOURCE_INGEST_ADMISSION_SCALING_BENCHMARK") != "1":
        pytest.skip("set SOURCE_INGEST_ADMISSION_SCALING_BENCHMARK=1 for scaling measurements")
    psycopg, dsn, table = bounded_distillation_pg
    measurements = []
    base = SourceRecord(source_id="paper", connector_id="papers", source_type="paper", title="Paper",
                        content_ref="ref://paper", metadata={"tenant_id": "tenant-a"}).to_dict()
    for scale in (1, 2, 10):
        size = 58422 * scale
        with psycopg.connect(dsn) as conn:
            conn.execute(f"TRUNCATE {table} RESTART IDENTITY")
            conn.execute(
                f"INSERT INTO {table} (record_type, payload) SELECT 'source_record', %s::jsonb || "
                "jsonb_build_object('source_id', 'paper-' || n, 'metadata', "
                "jsonb_build_object('tenant_id', 'tenant-a', 'body', repeat(md5(n::text), 64))) "
                "FROM generate_series(1, %s) n", (json.dumps(base), size),
            )
            conn.execute(f"ANALYZE {table}")
        cache = SourceAdmissionCache()
        read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100,
            admission_cache=cache, already_admitted=lambda _: True,
        )
        memory = sys.getsizeof(cache.checked) + sum(sys.getsizeof(k) + sys.getsizeof(v)
                                                  for k, v in cache.checked.items())
        summary = {}
        wall, cpu = time.perf_counter(), time.process_time()
        failure = None
        try:
            batch = read_source_records_for_tenant(
                jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100, summary=summary,
                admission_cache=cache, already_admitted=lambda _: pytest.fail("warm history receipt lookup"),
            )
            assert batch == [] and summary["source_payloads_decoded"] == 0
        except RuntimeError as exc:
            # A statement timeout at future scale is a measured capacity limit,
            # not a successful tick. Retain it in the output for review.
            failure = str(exc)
        measurements.append(dict(scale=scale, rows=size, cache_bytes=memory,
                                 wall_seconds=time.perf_counter() - wall,
                                 cpu_seconds=time.process_time() - cpu,
                                 outcome="failed" if failure else "success", failure=failure,
                                 summary=summary))
    print("ADMISSION_SCALING=" + json.dumps(measurements, sort_keys=True))


def test_admission_projection_advances_past_ineligible_page(admission_pg_fake, tmp_path):
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    pg = admission_pg_fake
    payload = pg.rows[1]
    pg.rows = {i: {**payload, "status": "rejected"} for i in range(1, 10001)}
    pg.rows[10001] = {**payload, "source_id": "after-ineligible-page"}
    summary = {}
    cache = SourceAdmissionCache()
    batch = read_source_records_for_tenant(
        jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100, summary=summary,
        admission_cache=cache, already_admitted=lambda _: False,
    )
    assert [s.source_id for s in batch] == ["after-ineligible-page"]
    assert summary["eligible_source_count"] == 1
    assert summary["source_payloads_decoded"] == 10001
    assert list(cache.pending) == [10001]


@pytest.mark.parametrize("dict_rows", [False, True])
def test_change_reader_cancellation_keeps_middle_page_progress(admission_pg_fake, tmp_path, dict_rows):
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant
    pg = admission_pg_fake
    pg.dict_rows = dict_rows
    base = pg.rows[1]
    pg.rows = {i: {**base, "source_id": f"s-{i}"} for i in range(1, 20002)}
    pg.fail_page_after = 10000
    cache, summary = SourceAdmissionCache(), {}

    def read():
        return read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100,
            admission_cache=cache, summary=summary, already_admitted=lambda s: s.source_id != "s-1",
        )

    assert [s.source_id for s in read()] == ["s-1"]
    assert summary["source_read_partial"] and cache.baseline_after == 10000
    cache.confirm_admitted()
    pg.statements.clear()
    assert read() == []
    pages = [params for sql, params in pg.statements if sql.startswith("WITH batch")]
    assert pages[0][0] == 10000
    assert summary["source_eligibility_complete"] and len(cache.eligible) == 20001


def test_change_reader_noop_revision_fetches_once(admission_pg_fake, tmp_path):
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant
    pg, cache, summary = admission_pg_fake, SourceAdmissionCache(), {}
    def read():
        return read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100,
            admission_cache=cache, summary=summary, already_admitted=lambda _: True,
        )
    assert read() == []
    pg.revisions[1] = str(pg.next_xid)
    pg.next_xid += 1
    assert read() == [] and summary["source_payloads_decoded"] == 1
    assert read() == [] and summary["source_payloads_decoded"] == 0
    pg.rows[1]["status"] = "rejected"
    assert read() == [] and summary["eligible_source_count"] == 249
    assert summary["source_payloads_decoded"] == 1
    pg.rows[1]["status"] = "normalized"
    assert read() == [] and summary["eligible_source_count"] == 250


def test_change_reader_lower_xid_commits_after_higher_read(bounded_distillation_pg, tmp_path):
    """Both insert and old-id update races are covered with real snapshots."""
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant
    psycopg, dsn, table = bounded_distillation_pg
    cache, summary = SourceAdmissionCache(), {}
    base = SourceRecord(source_id="lower", connector_id="conn", source_type="paper", title="Paper",
                        content_ref="ref://paper", metadata={"tenant_id": "tenant-a"}).to_dict()
    def read():
        rows = read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100,
            admission_cache=cache, summary=summary,
        )
        cache.confirm_admitted()
        return [s.source_id for s in rows]
    assert read() == []
    for update in (False, True):
        with psycopg.connect(dsn) as a, psycopg.connect(dsn, autocommit=True) as b:
            low = int(a.execute("SELECT pg_current_xact_id()::text").fetchone()[0])
            if update:
                a.execute(f"UPDATE {table} SET change_xid=pg_current_xact_id(), "
                          "payload=jsonb_set(payload, '{title}', '\"Revised\"') WHERE append_id=1")
            else:
                a.execute(f"INSERT INTO {table} (record_type,payload) VALUES ('source_record',%s::jsonb)",
                          (json.dumps(base),))
            high = int(b.execute("SELECT pg_current_xact_id()::text").fetchone()[0])
            assert low < high
            b.execute(f"INSERT INTO {table} (record_type,payload) VALUES ('source_record',%s::jsonb)",
                      (json.dumps({**base, "source_id": f"higher-{update}"}),))
            # B's committed payload is visible to a direct read, but the safe
            # discovery watermark stays <= A while A has not committed.
            assert b.execute(f"SELECT count(*) FROM {table} WHERE payload->>'source_id'=%s",
                             (f"higher-{update}",)).fetchone()[0] == 1
            if not update:
                # A fresh reader may baseline B while A is still uncommitted.
                cache = SourceAdmissionCache()
                assert read() == [f"higher-{update}"]
            else:
                assert read() == []
            assert int(cache.low_bound) <= low
            a.commit()
        # Unrelated cluster transactions can also pin xmin. Wait for the
        # boundary to become eligible before asserting that A is discovered.
        import time
        deadline = time.monotonic() + 10
        with psycopg.connect(dsn, autocommit=True) as observer:
            while int(observer.execute("SELECT pg_snapshot_xmin(pg_current_snapshot())::text").fetchone()[0]) <= low:
                if time.monotonic() >= deadline:
                    pytest.fail("unrelated transaction still pins xmin")
                time.sleep(0.02)
        assert read() == (["lower"] if not update else ["lower", f"higher-{update}"])
        assert read() == []


def test_change_marker_all_owner_writes_and_warm_bootstrap(monkeypatch):
    import ast
    import inspect
    from services.source_ingestion import pg_store
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository
    dsn = os.getenv("SOURCE_INGEST_TEST_POSTGRES_DSN") or os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("test postgres not configured")
    psycopg = pytest.importorskip("psycopg")
    schema = "change_writer_" + uuid.uuid4().hex[:16]
    table = f"{schema}.source_evidence"
    statements = []
    original = PostgresSourceEvidenceRepository._connect
    class Conn:
        def __init__(self, conn):
            object.__setattr__(self, "conn", conn)
        def __getattr__(self, name):
            return getattr(self.conn, name)
        def __setattr__(self, name, value):
            setattr(self.conn, name, value)
        def execute(self, sql, *args):
            statements.append(sql)
            return self.conn.execute(sql, *args)
    monkeypatch.setattr(PostgresSourceEvidenceRepository, "_connect", lambda self: Conn(original(self)))
    repo = None
    try:
        repo = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=False)
        with psycopg.connect(dsn) as conn:
            # No default/backfill; xid8 stays stable across freeze.
            assert conn.execute("SELECT column_default, data_type FROM information_schema.columns "
                                "WHERE table_schema=%s AND column_name='change_xid'", (schema,)).fetchone() == (None, "xid8")
        for kind in ("source_record", "evidence_item", "evidence_bundle", "knowledge_object"):
            previous = None
            for _ in range(2):
                repo._upsert(kind, kind, {"metadata": {"tenant_id": "tenant-a"}}, "tenant-a")
                with psycopg.connect(dsn) as conn:
                    current = conn.execute(f"SELECT change_xid::text FROM {table} WHERE record_type=%s", (kind,)).fetchone()[0]
                assert current is not None and current != previous
                previous = current
        # Pin the single SQL writer assumption: every INSERT/UPDATE emission in
        # this owner remains in _upsert. A new writer must join this regression.
        tree = ast.parse(inspect.getsource(pg_store))
        writers = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for child in ast.walk(node):
                    if isinstance(child, ast.Constant) and isinstance(child.value, str):
                        text = child.value.lstrip().upper()
                        if text.startswith(("INSERT INTO", "UPDATE ", "DELETE FROM")):
                            writers.append(node.name)
        assert set(writers) == {"_upsert"}
        with psycopg.connect(dsn, autocommit=True) as conn:
            before = conn.execute(f"SELECT change_xid::text FROM {table} ORDER BY append_id").fetchall()
            conn.execute(f"VACUUM (FREEZE, PARALLEL 0) {table}")
            assert conn.execute(f"SELECT change_xid::text FROM {table} ORDER BY append_id").fetchall() == before
        repo.close()
        statements.clear()
        repo = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=False)
        assert repo.startup_facts["ddl_skipped"] and repo.startup_facts["ddl_attempts"] == 0
        assert not any(sql.startswith(("ALTER TABLE", "CREATE INDEX", "DROP INDEX")) for sql in statements)
        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT indisvalid AND indisready FROM pg_index "
                                "WHERE indexrelid=%s::regclass", (schema + ".source_evidence_change_xid_idx",)).fetchone()[0]
    finally:
        if repo:
            repo.close()
        with psycopg.connect(dsn) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_change_reader_hosted_mix_and_jsonl_parity(bounded_distillation_pg, tmp_path, monkeypatch, capsys):
    """The same 58k sources, old-id rewrites and admissions in both backends.

    Opt-in because this compares whole-history SQL hashing and JSONL replay
    repeatedly; CI's normal focused suite exercises the individual races.
    """
    if os.getenv("SOURCE_INGEST_CHANGE_SHAPE_BENCHMARK") != "1":
        pytest.skip("set SOURCE_INGEST_CHANGE_SHAPE_BENCHMARK=1 for the hosted-mix comparison")
    import time
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.distillation_worker import source_version_digest
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant
    psycopg, dsn, table = bounded_distillation_pg
    path = tmp_path / "parity.jsonl"
    base = SourceRecord(source_id="paper", connector_id="papers", source_type="paper", title="Paper",
                        content_ref="ref://paper", metadata={"tenant_id": "tenant-a"}).to_dict()
    with psycopg.connect(dsn) as conn:
        conn.execute(f"INSERT INTO {table} (record_type,payload) SELECT "
                     "CASE WHEN n<=58422 THEN 'source_record' ELSE 'evidence_item' END, "
                     "%s::jsonb||jsonb_build_object('source_id','s-'||n,'metadata', "
                     "jsonb_build_object('tenant_id','tenant-a','body', "
                     "CASE WHEN n<=58422 THEN (SELECT string_agg(md5(n::text||'-'||k::text),'') "
                     "FROM generate_series(1,64) k) ELSE repeat('e',640) END)) "
                     "FROM generate_series(1,201858) n", (json.dumps(base),))
        payloads = [row[0] for row in conn.execute(f"SELECT payload FROM {table} WHERE record_type='source_record' ORDER BY append_id")]
    with path.open('w') as out:
        for payload in payloads:
            out.write(json.dumps({'record_type':'source_record','payload':payload})+'\n')
    admitted = {(p['source_id'], source_version_digest(SourceRecord.from_dict(p))) for p in payloads[:-205]}
    del payloads
    cache = SourceAdmissionCache()
    legacy_checked = {}
    measurements = []
    scope = "record_type='source_record' AND evidence_tenant_id='tenant-a'"
    def is_admitted(source):
        return (source.source_id, source_version_digest(source)) in admitted
    for tick in range(6):
        if tick == 1:
            cache = SourceAdmissionCache()
        if tick == 4:
            with psycopg.connect(dsn) as conn:
                conn.execute(f"UPDATE {table} SET change_xid=pg_current_xact_id(), payload=jsonb_set(payload,'{{title}}','\"revised\"') WHERE append_id=1")
                conn.execute(f"UPDATE {table} SET change_xid=pg_current_xact_id(),payload=payload WHERE append_id=2")
                payload = conn.execute(f"SELECT payload FROM {table} WHERE append_id=1").fetchone()[0]
                extra = [dict(base,source_id='new'),dict(base,source_id='rejected',status='rejected'),
                         dict(base,source_id='market',source_type='market',metadata={'tenant_id':'tenant-a','collector_market_bundle':True}),
                         dict(base,source_id='foreign',metadata={'tenant_id':'tenant-b'}),dict(base,source_id='unowned',metadata={})]
                for p in extra:
                    conn.execute(f"INSERT INTO {table}(record_type,payload) VALUES('source_record',%s::jsonb)",(json.dumps(p),))
            with path.open('a') as out:
                for p in [payload,*extra]:
                    out.write(json.dumps({'record_type':'source_record','payload':p})+'\n')
        # Old #8208 algorithm: SQL hashes every eligible payload each tick,
        # compares its admitted fingerprint, then fetches the changed ids.
        begin = time.monotonic()
        with psycopg.connect(dsn) as conn:
            projection = conn.execute(f"SELECT append_id,md5(payload::text) FROM {table} WHERE {scope} "
                "AND coalesce(payload->>'status','normalized')='normalized' "
                "AND NOT (payload->>'source_type'='market' AND coalesce(payload->'metadata'->'collector_market_bundle','null'::jsonb) "
                "NOT IN ('null'::jsonb,'false'::jsonb,'0'::jsonb,'\"\"'::jsonb,'[]'::jsonb,'{}'::jsonb)) ORDER BY append_id").fetchall()
            ids = [i for i,fp in projection if legacy_checked.get(i)!=fp]
            old = []
            if ids:
                for p,i,fp in conn.execute(f"SELECT payload,append_id,md5(payload::text) FROM {table} WHERE append_id=ANY(%s) ORDER BY append_id",(ids,)):
                    source = SourceRecord.from_dict(p)
                    if is_admitted(source):
                        legacy_checked[i]=fp
                    elif len(old)<100:
                        old.append(source)
        legacy_seconds = time.monotonic()-begin
        summary={}
        begin=time.monotonic()
        actual=read_source_records_for_tenant(jsonl_path=path,tenant_id='tenant-a',limit=100,
                                            already_admitted=is_admitted,admission_cache=cache,summary=summary)
        new_seconds=time.monotonic()-begin
        monkeypatch.setenv('SOURCE_INGEST_EVIDENCE_BACKEND','jsonl')
        jsonl=read_source_records_for_tenant(jsonl_path=path,tenant_id='tenant-a',limit=100,already_admitted=is_admitted)
        monkeypatch.setenv('SOURCE_INGEST_EVIDENCE_BACKEND','postgres')
        assert [s.to_dict() for s in actual] == [s.to_dict() for s in old] == [s.to_dict() for s in jsonl]
        assert len(actual)==[100,100,5,0,2,0][tick]
        admitted.update((s.source_id,source_version_digest(s)) for s in actual)
        cache.confirm_admitted()
        measurements.append(dict(tick=tick,old_seconds=legacy_seconds,new_seconds=new_seconds,selected=len(actual),summary=summary))
    print('CHANGE_SHAPE='+json.dumps(measurements),flush=True)



def test_change_reader_canceled_delta_resumes_and_preserves_admission_order(admission_pg_fake, tmp_path):
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant
    pg, cache, summary = admission_pg_fake, SourceAdmissionCache(), {}
    pg.rows = {i: {**pg.rows[1], "source_id": f"s-{i}"} for i in range(1, 20002)}
    def read():
        return read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100,
            admission_cache=cache, summary=summary, already_admitted=lambda s: s.title == "Paper",
        )
    assert read() == []
    for payload in pg.rows.values():
        payload["title"] = "revised"
    pg.fail_change_after = 10000
    assert [s.source_id for s in read()] == [f"s-{i}" for i in range(1,101)]
    assert summary["source_read_partial"] and cache.change_after[1] == 10000
    low = cache.low_bound
    cache.confirm_admitted()
    pg.statements.clear()
    assert [s.source_id for s in read()] == [f"s-{i}" for i in range(101,201)]
    cursors = [params for sql,params in pg.statements if "(change_xid, append_id) >" in sql]
    assert cursors[0][4] == 10000
    assert int(cache.low_bound) > int(low) and not summary["source_read_partial"]


def test_change_reader_baseline_page_deadline_interruption_and_resume(admission_pg_fake, tmp_path):
    """DISTILLATION-COLD-TICK-BOUND-20261204: hitting the shared source-read deadline
    mid-baseline preserves baseline_after and dirty ids, then resumes cleanly."""
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    pg, cache = admission_pg_fake, SourceAdmissionCache()
    base = pg.rows[1]
    pg.rows = {i: {**base, "source_id": f"s-{i}"} for i in range(1, 25002)}
    clock_state = {"now": 1000.0}

    def clock() -> float:
        return clock_state["now"]

    # Advance clock across the 60s deadline right after page 1 finishes (page 1 -> 10000 rows).
    orig_connect = sys.modules["psycopg"].connect
    page_calls = 0

    def timed_connect(dsn, **kwargs):
        conn = orig_connect(dsn, **kwargs)
        orig_execute = conn.execute

        def execute(sql, params=()):
            nonlocal page_calls
            res = orig_execute(sql, params)
            if sql.startswith("WITH batch"):
                page_calls += 1
                clock_state["now"] += 35.0 if page_calls == 1 else 2.0
            elif sql.startswith("SELECT payload"):
                clock_state["now"] += 0.05
            return res

        conn.execute = execute
        return conn

    sys.modules["psycopg"].connect = timed_connect

    summary1: dict[str, object] = {}
    batch1 = read_source_records_for_tenant(
        jsonl_path=tmp_path / "unused",
        tenant_id="tenant-a",
        limit=100,
        admission_cache=cache,
        summary=summary1,
        already_admitted=lambda s: s.source_id != "s-1",
        deadline=clock_state["now"] + 30.0,
        monotonic=clock,
    )
    # Page 1 took 35s > 30s deadline: baseline pauses at append_id=10000 with partial progress intact.
    assert batch1 == []
    assert summary1["source_read_partial"] is True
    assert summary1["source_read_deadline_reached"] is True
    assert summary1["source_scan_complete"] is False
    assert summary1["source_eligibility_complete"] is False
    assert cache.baseline_complete is False
    assert cache.baseline_after == 10000
    assert len(cache.dirty) == 10000

    # Next tick resumes from append_id > 10000 and finishes all 25,001 rows with a fresh budget.
    pg.statements.clear()
    summary2: dict[str, object] = {}
    batch2 = read_source_records_for_tenant(
        jsonl_path=tmp_path / "unused",
        tenant_id="tenant-a",
        limit=100,
        admission_cache=cache,
        summary=summary2,
        already_admitted=lambda s: s.source_id != "s-1",
        deadline=clock_state["now"] + 60.0,
        monotonic=clock,
    )
    assert [s.source_id for s in batch2] == ["s-1"]
    pages = [params for sql, params in pg.statements if sql.startswith("WITH batch")]
    assert pages[0][0] == 10000
    assert summary2["source_read_partial"] is False
    assert summary2["source_read_deadline_reached"] is False
    assert summary2["source_scan_complete"] is True
    assert summary2["source_eligibility_complete"] is True
    assert summary2["eligible_source_count"] == 25001


def test_change_reader_cold_deadline_resumes_near_hosted_volume_with_updates_and_deletes(
    monkeypatch, tmp_path
):
    """DISTILLATION-COLD-TICK-BOUND-20261204: 66,452-row near-hosted cold read (221.5272 s
    unbounded) splits across bounded 60 s slices, carries forward ready records in append
    order, detects mid-resume updates/deletes, and settles into a sub-second warm tick."""
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    total_rows = 66_452
    unadmitted_ids = set(range(1, 151))  # 150 un-admitted so Tick 1 takes 100 and Tick 2 carries 50
    deleted_ids: set[int] = set()
    revisions: dict[int, int] = {}
    revised_titles: dict[int, str] = {}
    next_xid = 100
    clock_state = {"now": 5000.0}
    # 665 payload batches * (221.5272 / 665) == 221.5272 s unbounded cold read.
    per_batch_seconds = 221.5272 / 665.0

    def clock() -> float:
        return clock_state["now"]

    def make_payload(append_id: int) -> dict[str, object]:
        return {
            "source_id": f"s-{append_id}",
            "connector_id": "conn",
            "source_type": "paper",
            "title": revised_titles.get(append_id, "Paper"),
            "content_ref": f"ref://paper-{append_id}",
            "status": "normalized",
            "metadata": {"tenant_id": "tenant-a"},
        }

    class FastHostedConn:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=()):
            if sql.startswith("SET"):
                return _FakeCursor([])
            if sql.startswith("SELECT pg_snapshot_xmin"):
                clock_state["now"] += 0.001
                return _FakeCursor([(str(next_xid),)])
            if sql.startswith("WITH batch"):
                after, page_size, tenant = params
                assert tenant == "tenant-a"
                clock_state["now"] += 0.02
                start = max(1, int(after) + 1)
                end = min(total_rows, start + int(page_size) - 1)
                rows = [
                    (i, str(revisions.get(i, 1)), True)
                    for i in range(start, end + 1)
                    if i not in deleted_ids
                ]
                return _FakeCursor(rows)
            if sql.startswith("SELECT append_id, change_xid::text"):
                low, high = int(params[1]), int(params[2])
                after = (int(params[3]), int(params[4])) if len(params) == 6 else (-1, -1)
                clock_state["now"] += 0.002
                changed = [
                    (i, str(xid))
                    for i, xid in sorted(revisions.items(), key=lambda kv: (kv[1], kv[0]))
                    if i not in deleted_ids and low <= xid < high and (xid, i) > after
                ][: int(params[-1])]
                return _FakeCursor(changed)
            if sql.startswith("SELECT append_id FROM"):
                clock_state["now"] += 0.002
                live = [(i,) for i in params[1] if 1 <= i <= total_rows and i not in deleted_ids]
                return _FakeCursor(live)
            if sql.startswith("SELECT payload"):
                ids = list(params[1])
                assert len(ids) <= 100
                clock_state["now"] += per_batch_seconds * (len(ids) / 100.0)
                rows = [
                    (
                        make_payload(i),
                        i,
                        f"fp-{i}-{revised_titles.get(i, 'Paper')}",
                        str(revisions.get(i, 1)),
                    )
                    for i in ids
                    if 1 <= i <= total_rows and i not in deleted_ids
                ]
                return _FakeCursor(rows)
            raise AssertionError(f"Unexpected SQL: {sql}")

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=lambda *_a, **_kw: FastHostedConn()))
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_DSN", "postgresql://unused/test")

    cache = SourceAdmissionCache()
    admitted: set[tuple[str, str]] = {
        (f"s-{i}", "Paper") for i in range(1, total_rows + 1) if i not in unadmitted_ids
    }

    def already_admitted(source) -> bool:
        return (source.source_id, source.title) in admitted

    ticks = []
    # Run bounded 60s cold slices until baseline + dirty backlog completes.
    for tick_idx in range(10):
        # Between Tick 1 and Tick 2, rewrite an old row (append_id=5) and delete append_id=10.
        if tick_idx == 1:
            revised_titles[5] = "Revised-Paper"
            revisions[5] = next_xid
            next_xid += 1
            deleted_ids.add(10)
        summary: dict[str, object] = {}
        batch = read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused",
            tenant_id="tenant-a",
            limit=100,
            already_admitted=already_admitted,
            summary=summary,
            admission_cache=cache,
            deadline=clock() + 60.0,
            monotonic=clock,
        )
        for src in batch:
            admitted.add((src.source_id, src.title))
        cache.confirm_admitted()
        ticks.append((batch, summary))
        if summary["source_eligibility_complete"]:
            break

    # Tick 1 bounded near 60s (far below 221.5272s), admitted first 100 in strict append order.
    assert len(ticks) >= 4
    assert ticks[0][1]["source_read_partial"] is True
    assert ticks[0][1]["source_read_deadline_reached"] is True
    assert ticks[0][1]["source_read_seconds"] < 62.0
    assert [s.source_id for s in ticks[0][0]] == [f"s-{i}" for i in range(1, 101)]
    assert ticks[0][1]["source_pending_reads"] > 40_000

    # Tick 2 detected the old-id revision (s-5) AND carried forward s-101..s-150 in append order.
    tick2_ids = [s.source_id for s in ticks[1][0]]
    assert tick2_ids[0] == "s-5"
    assert ticks[1][0][0].title == "Revised-Paper"
    assert tick2_ids[1:] == [f"s-{i}" for i in range(101, 151)]

    # Final cold tick completed eligibility and pruned deleted append_id=10.
    final_summary = ticks[-1][1]
    assert final_summary["source_eligibility_complete"] is True
    assert final_summary["source_pending_reads"] == 0
    assert final_summary["source_read_partial"] is False
    assert final_summary["source_read_deadline_reached"] is False
    assert 10 not in cache.revisions
    assert final_summary["eligible_source_count"] == total_rows - 1

    # Warm tick after cold catch-up decodes 0 payloads and finishes in milliseconds.
    warm_summary: dict[str, object] = {}
    warm_batch = read_source_records_for_tenant(
        jsonl_path=tmp_path / "unused",
        tenant_id="tenant-a",
        limit=100,
        already_admitted=already_admitted,
        summary=warm_summary,
        admission_cache=cache,
        deadline=clock() + 60.0,
        monotonic=clock,
    )
    assert warm_batch == []
    assert warm_summary["source_payloads_decoded"] == 0
    assert warm_summary["source_read_partial"] is False
    assert warm_summary["source_read_deadline_reached"] is False
    assert warm_summary["source_read_seconds"] < 0.5
    assert warm_summary["eligible_source_count"] == total_rows - 1


def test_change_reader_deadline_preserves_lower_dirty_append_order_over_carried_ready(
    admission_pg_fake, tmp_path
):
    """DEC04_8416_SOURCE_DEADLINE_ADMISSION_ORDER: under deadline or cancellation,
    a lower unresolved dirty append_id is never bypassed by a higher carried-ready id."""
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    # Case 1: exact reproducer (append_ids 1-3, prior receipt for old s-1,
    # tick 1 admits s-2 and retains s-3 ready, then s-1 gets a new eligible revision).
    def run_case(mode: str) -> tuple[list[str], list[str], dict[str, object], list[int]]:
        pg = admission_pg_fake
        pg.rows = {
            1: {"source_id": "s-1", "connector_id": "c", "source_type": "paper", "title": "Paper",
                "content_ref": "ref://1", "status": "normalized", "metadata": {"tenant_id": "tenant-a"}},
            2: {"source_id": "s-2", "connector_id": "c", "source_type": "paper", "title": "Paper",
                "content_ref": "ref://2", "status": "normalized", "metadata": {"tenant_id": "tenant-a"}},
            3: {"source_id": "s-3", "connector_id": "c", "source_type": "paper", "title": "Paper",
                "content_ref": "ref://3", "status": "normalized", "metadata": {"tenant_id": "tenant-a"}},
        }
        pg.before_payload = None
        pg.fail_payload = False
        cache = SourceAdmissionCache()
        clock = {"t": 0.0}
        summary: dict[str, object] = {}

        def read(deadline: float | None = None) -> list[str]:
            return [
                x.source_id
                for x in read_source_records_for_tenant(
                    jsonl_path=tmp_path / "unused",
                    tenant_id="tenant-a",
                    limit=1,
                    admission_cache=cache,
                    summary=summary,
                    already_admitted=lambda r: r.source_id == "s-1" and r.title == "Paper",
                    deadline=deadline,
                    monotonic=lambda: clock["t"],
                )
            ]

        assert read() == ["s-2"]
        cache.confirm_admitted()
        assert sorted(cache.ready) == [3]

        # Lower append_id 1 receives a new eligible revision.
        pg.rows[1]["title"] = "New revision of earlier eligible source"
        deadline: float | None = None
        if mode == "expire_on_first_payload":
            pg.before_payload = lambda: clock.update(t=61.0)
            deadline = 60.0
        elif mode == "expired_before_payload":
            # Incremental scan discovers dirty id 1, then deadline expires before any payload read.
            orig_before = pg.before_payload
            assert orig_before is None
            deadline = 60.0
            orig_connect = sys.modules["psycopg"].connect

            def expire_after_change_scan(dsn, **kwargs):
                conn = orig_connect(dsn, **kwargs)
                orig_execute = conn.execute

                def execute(sql, params=()):
                    res = orig_execute(sql, params)
                    if sql.startswith("SELECT append_id, change_xid::text"):
                        clock["t"] = 61.0
                    return res

                conn.execute = execute
                return conn

            sys.modules["psycopg"].connect = expire_after_change_scan
            try:
                during = read(deadline=deadline)
            finally:
                sys.modules["psycopg"].connect = orig_connect
            dirty_after = sorted(cache.dirty)
            boundary_summary = dict(summary)
            cache.confirm_admitted()
            clock["t"] = 0.0
            resumed1 = read()
            cache.confirm_admitted()
            resumed2 = read()
            return during, resumed1 + resumed2, boundary_summary, dirty_after
        elif mode == "cancel_dirty_payload":
            class QueryCanceled(Exception):
                sqlstate = "57014"

            def raise_cancel():
                raise QueryCanceled("canceling statement due to statement timeout")

            pg.before_payload = raise_cancel

        during = read(deadline=deadline)
        dirty_after = sorted(cache.dirty)
        boundary_summary = dict(summary)
        cache.confirm_admitted()
        pg.before_payload = None
        pg.fail_payload = False
        clock["t"] = 0.0
        resumed = read()
        cache.confirm_admitted()
        if not during:
            resumed += read()
            cache.confirm_admitted()
        return during, resumed, boundary_summary, dirty_after

    normal_during, normal_resumed, _, normal_dirty = run_case("normal")
    assert normal_during == ["s-1"] and normal_resumed == ["s-3"] and normal_dirty == []

    # Crossing 60s on the first payload query fetches lower dirty s-1 (not s-3), matching normal order.
    exp_during, exp_resumed, _, exp_dirty = run_case("expire_on_first_payload")
    assert exp_during == ["s-1"] and exp_resumed == ["s-3"] and exp_dirty == []

    # Expiring before payload fetch leaves dirty id 1 unresolved and refuses to skip ahead to s-3.
    pre_during, pre_resumed, pre_summary, pre_dirty = run_case("expired_before_payload")
    assert pre_during == []
    assert pre_dirty == [1]
    assert pre_summary["source_read_partial"] is True
    assert pre_summary["source_read_deadline_reached"] is True
    assert pre_resumed == ["s-1", "s-3"]

    # Query cancellation on dirty id 1 also refuses to skip ahead to s-3.
    can_during, can_resumed, can_summary, can_dirty = run_case("cancel_dirty_payload")
    assert can_during == []
    assert can_dirty == [1]
    assert can_summary["source_read_partial"] is True
    assert can_resumed == ["s-1", "s-3"]

    # Case 2: interleaved carried-ready {2, 4} and dirty {3} with limit=2.
    # Crossing 60s during carried-ready fetch for id 2 (< 3) returns strict prefix [s-2],
    # holds id 4 behind unresolved dirty id 3, and resumes [s-3, s-4] on the next tick.
    pg = admission_pg_fake
    pg.rows = {
        i: {"source_id": f"s-{i}", "connector_id": "c", "source_type": "paper", "title": "Paper",
            "content_ref": f"ref://{i}", "status": "normalized", "metadata": {"tenant_id": "tenant-a"}}
        for i in range(1, 5)
    }
    pg.before_payload = None
    pg.fail_payload = False
    cache2 = SourceAdmissionCache()
    clock2 = {"t": 0.0}
    summary2: dict[str, object] = {}

    def read2(deadline: float | None = None) -> list[str]:
        return [
            x.source_id
            for x in read_source_records_for_tenant(
                jsonl_path=tmp_path / "unused",
                tenant_id="tenant-a",
                limit=2,
                admission_cache=cache2,
                summary=summary2,
                already_admitted=lambda r: r.source_id == "s-3" and r.title == "Paper",
                deadline=deadline,
                monotonic=lambda: clock2["t"],
            )
        ]

    # Baseline admits s-1 (limit=1) while s-3 is already admitted, leaving {2, 4} carried-ready.
    first = [
        x.source_id
        for x in read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused",
            tenant_id="tenant-a",
            limit=1,
            admission_cache=cache2,
            summary=summary2,
            already_admitted=lambda r: r.source_id == "s-3" and r.title == "Paper",
            monotonic=lambda: clock2["t"],
        )
    ]
    assert first == ["s-1"]
    cache2.confirm_admitted()
    assert sorted(cache2.ready) == [2, 4]

    # Now s-3 gets a new eligible revision (dirty={3}, carried-ready={2, 4}).
    pg.rows[3]["title"] = "Revised s-3"
    pg.before_payload = lambda: clock2.update(t=61.0)
    partial_batch = read2(deadline=60.0)
    assert partial_batch == ["s-2"]
    assert sorted(cache2.dirty) == [3]
    assert summary2["source_read_partial"] is True
    assert summary2["source_read_deadline_reached"] is True
    cache2.confirm_admitted()

    pg.before_payload = None
    clock2["t"] = 0.0
    assert read2() == ["s-3", "s-4"]
