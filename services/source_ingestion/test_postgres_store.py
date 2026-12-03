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
        conn.execute(f"CREATE TABLE {table} (append_id bigserial PRIMARY KEY, record_type text, payload jsonb)")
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
        assert summary["source_summary_origin"] == "source-ingest.postgres.eligible_fingerprints"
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
        conn.execute(f"UPDATE {table} SET payload = jsonb_set(payload, '{{title}}', '\"Revised paper\"') "
                     "WHERE payload->>'source_id' = 'paper-1'")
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
            assert "COUNT(" not in sql
            assert params[:2] == ("source_record", "tenant-a")
            assert "collector_market_bundle" in sql and "'normalized'" in sql
            if sql.startswith("SELECT payload"):
                assert "append_id = ANY(%s)" in sql
                assert len(params[2]) <= 100
                if state.fail_payload:
                    raise RuntimeError("payload read failed")
                if state.before_payload:
                    callback, state.before_payload = state.before_payload, None
                    callback()
                rows = [(payload, i, fingerprint(payload)) for i in params[2]
                        if (payload := state.rows.get(i)) is not None]
                names = ("payload", "append_id", "payload_fingerprint")
            else:
                assert "md5(payload::text)" in sql
                assert "WITH batch AS MATERIALIZED" in sql
                after, page_size = params[-2:]
                assert page_size == 10_000
                assert "WHERE append_id > %s ORDER BY append_id ASC LIMIT %s" in sql
                rows = [(i, None if payload.get("status") == "rejected" else fingerprint(payload))
                        for i, payload in sorted(state.rows.items()) if i > after][:page_size]
                names = ("append_id", "payload_fingerprint")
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
    assert len([sql for sql, _ in pg.statements if "md5(payload::text)" in sql]) == 1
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
    summary = {}
    for _ in range(2):
        batch = read_source_records_for_tenant(
            jsonl_path=tmp_path / "unused", tenant_id="tenant-a", limit=100, summary=summary,
            admission_cache=cache, already_admitted=lambda _: True,
        )
        assert batch == []
        assert len(cache.checked) == 1
    assert summary["source_payloads_decoded"] == 249


def test_admission_hosted_shape_matches_legacy(bounded_distillation_pg, tmp_path, monkeypatch):
    """Opt-in legacy comparison: its repeated 73s scans exceed CI's 300s cap."""
    import time
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.distillation_worker import DistillationJobQueue, source_version_digest
    from services.source_ingestion.pg_store import SourceAdmissionCache, read_source_records_for_tenant

    if os.getenv("SOURCE_INGEST_ADMISSION_CAPACITY_BENCHMARK") != "1":
        pytest.skip("set SOURCE_INGEST_ADMISSION_CAPACITY_BENCHMARK=1 for the legacy comparison")
    psycopg, dsn, table = bounded_distillation_pg
    size = 53597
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
                conn.execute(f"UPDATE {table} SET payload = jsonb_set(payload, '{{title}}', '\"Revised old paper\"') "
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
        size = 53597 * scale
        with psycopg.connect(dsn) as conn:
            conn.execute(f"TRUNCATE {table} RESTART IDENTITY")
            conn.execute(
                f"INSERT INTO {table} (record_type, payload) SELECT 'source_record', %s::jsonb || "
                "jsonb_build_object('source_id', 'paper-' || n, 'metadata', "
                "jsonb_build_object('tenant_id', 'tenant-a', 'body', repeat(md5(n::text), 64))) "
                "FROM generate_series(1, %s) n", (json.dumps(base), size),
            )
            conn.execute(f"ANALYZE {table}")
            fingerprints = conn.execute(f"SELECT append_id, md5(payload::text) FROM {table}").fetchall()
        # Warm memo emulates confirmed previous admissions, not a cold start.
        cache = SourceAdmissionCache(checked=dict(fingerprints))
        del fingerprints
        # scope is normally established by the cold read; set it explicitly
        # here because this benchmark isolates the unchanged-history path.
        cache.scope = (dsn, table, "tenant-a")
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
    assert summary["eligible_source_count"] == summary["source_payloads_decoded"] == 1
    assert list(cache.pending) == [10001]
