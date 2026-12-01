"""Construction stages that still grew with stored data after #8123 stay bounded (SOURCE-INGEST-COLD-START-CONSTRUCTION-STAGES-20261201).

Root 35 (backend d1a21275a): ``evidence_repository`` 50.2 s with RSS 290 MB -> 3297 MB (the Postgres owner table
replayed into process memory) and ``listing_storage_writer_distillation_queue`` 38.4 s (``PRAGMA quick_check``
reads every page of the 532 MB distillation queue at open).  Counters only, no wall-clock bound:

* the evidence repository holds and fetches nothing at construction, at N and at 2N stored rows; writes still
  dedupe against the stored rows and every read answers as before;
* the ingest queue's constructing thread does the same SQLite work for a queue file twice the size; the whole-file
  check still runs (after construction) and a failure is logged and fences the queue;
* the combined stage is one stage line each, and readiness rises only after the warm-up.

The real-PostgreSQL tests need ``SOURCE_INGEST_TEST_POSTGRES_DSN`` (or ``TEST_DATABASE_URL``) and are skipped
without one; the rest run everywhere.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import uuid
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from services.source_ingestion import pipeline
from services.source_ingestion import runtime as rt
from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository, build_source_evidence_repository
from services.source_ingestion.pipeline import IngestDistillationJobQueue

# ----------------------------------------------------------------------------------------------------------------
# Evidence repository: construction does not read or hold the stored rows.
# ----------------------------------------------------------------------------------------------------------------


def _source_payload(i: int, *, tenant: str = "pantheon-dev", dedupe: str | None = None) -> dict:
    return {"source_id": f"src-{i:06d}", "connector_id": f"collector-c{i % 7}", "source_type": "market",
            "title": f"t{i}", "content_ref": f"collector://x/{i}", "status": "normalized",
            "metadata": {"tenant_id": tenant, "source_dedupe_key": dedupe or f"dk-{i}",
                         "normalized_row": {"close": 100, "symbol": f"{1000 + i}.TW"}},
            "created_at": "2026-11-27T08:00:00Z"}


def _item_payload(i: int, *, tenant: str = "pantheon-dev") -> dict:
    return {"evidence_item_id": f"ev-{i:06d}", "source_id": f"src-{i:06d}", "item_type": "market_observation",
            "content_ref": f"collector://x/{i}", "citation_label": f"c{i}", "body": "x" * 64,
            "metadata": {"tenant_id": tenant, "evidence_dedupe_key": f"ek-{i}"}}


class _CountingFakePg:
    """A psycopg stand-in that serves ``rows`` stored rows and counts every row a statement returns."""

    def __init__(self, stored: int) -> None:
        self.rows = []
        for i in range(stored):
            self.rows.append(("source_record", _source_payload(i)))
            self.rows.append(("evidence_item", _item_payload(i)))
        self.rows_returned = 0

    def module(self):
        fake = self

        class Cursor:
            def __init__(self, rows):
                self._rows = rows
                fake.rows_returned += len(rows)

            def fetchall(self):
                return self._rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class Conn:
            closed = False
            autocommit = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def close(self):
                self.closed = True

            def execute(self, sql, params=()):
                text = " ".join(sql.split())
                if "FROM pg_class" in text:
                    return Cursor([(len(fake.rows), 1000 * len(fake.rows))])
                if text.startswith("SELECT record_type, payload FROM") and "ORDER BY append_id ASC" in text:
                    return Cursor([(t, json.dumps(p)) for t, p in fake.rows])
                return Cursor([])

        return mock.MagicMock(connect=lambda dsn, **kw: Conn())


def _construct_on_fake(monkeypatch, stored: int) -> tuple[PostgresSourceEvidenceRepository, _CountingFakePg]:
    monkeypatch.delenv("SOURCE_INGEST_EVIDENCE_STARTUP_REPLAY", raising=False)
    fake = _CountingFakePg(stored)
    monkeypatch.setitem(sys.modules, "psycopg", fake.module())
    repo = PostgresSourceEvidenceRepository(dsn="postgresql://fake@example/db", bootstrap=False, startup_replay=False)
    return repo, fake


def _held(repo) -> int:
    return sum(len(getattr(repo, name)) for name in ("_source_records", "_evidence_items", "_bundles",
                                                      "_knowledge_objects", "_source_dedupe_index",
                                                      "_evidence_dedupe_index"))


def test_doubling_stored_evidence_rows_does_not_double_construction_reads_or_held_rows(monkeypatch):
    small, fake_small = _construct_on_fake(monkeypatch, 200)
    large, fake_large = _construct_on_fake(monkeypatch, 400)
    # Before the repair construction fetched and held every stored row (400 and 800 here).
    assert fake_small.rows_returned == fake_large.rows_returned <= 1
    assert _held(small) == _held(large) == 0
    facts = large.startup_facts
    assert facts["mode"] == "lazy" and facts["rows_read"] == 0 and facts["bytes_read"] == 0
    assert facts["stored_rows_estimate"] == 800


def test_factory_builds_the_lazy_repository_unless_the_operator_asks_for_the_replay(monkeypatch):
    monkeypatch.delenv("SOURCE_INGEST_EVIDENCE_STARTUP_REPLAY", raising=False)
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_DSN", "postgresql://fake@example/db")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BOOTSTRAP", "0")
    fake = _CountingFakePg(50)
    monkeypatch.setitem(sys.modules, "psycopg", fake.module())
    repo = build_source_evidence_repository(Path("unused.jsonl"))
    assert repo.startup_facts["mode"] == "lazy" and fake.rows_returned <= 1


def test_operator_replay_fallback_reads_everything_and_says_so(monkeypatch):
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_STARTUP_REPLAY", "1")
    fake = _CountingFakePg(50)
    monkeypatch.setitem(sys.modules, "psycopg", fake.module())
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_DSN", "postgresql://fake@example/db")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BOOTSTRAP", "0")
    repo = build_source_evidence_repository(Path("unused.jsonl"))
    assert repo.startup_facts["mode"] == "replay"
    assert repo.startup_facts["rows_read"] == 100 and repo.startup_facts["bytes_read"] > 0
    assert len(repo._source_records) == 50 and len(repo._evidence_items) == 50


def _pg_dsn() -> str | None:
    return os.getenv("SOURCE_INGEST_TEST_POSTGRES_DSN") or os.getenv("TEST_DATABASE_URL")


@pytest.fixture
def pg_table():
    dsn = _pg_dsn()
    if not dsn:
        pytest.skip("SOURCE_INGEST_TEST_POSTGRES_DSN not set")
    psycopg = pytest.importorskip("psycopg")
    schema = f"sicons_{uuid.uuid4().hex[:10]}"
    try:
        yield dsn, f"{schema}.source_evidence"
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _answers(repo, tenant: str) -> dict:
    return {
        "sources": sorted(s.source_id for s in repo.list_source_records(tenant_id=tenant)),
        "items": sorted(i.evidence_item_id for i in repo.list_evidence_items(tenant_id=tenant)),
        "by_dedupe": repo.get_source_record_by_dedupe_key("dk-shared", tenant_id=tenant).source_id,
        "item": repo.get_evidence_item("ev-000001", tenant_id=tenant).source_id,
        "summary": repo.summarize_evidence_items(tenant_id=tenant)["total"],
        "page": [s.source_id for s in repo.list_source_records_page(tenant, connector_id="collector-c1", limit=5)[0]],
    }


def test_restarted_lazy_repository_dedupes_and_reads_like_the_replay(pg_table):
    from services.knowledge.evidence.models import EvidenceItem, EvidenceValidationError
    from services.source_ingestion.connectors.base import SourceRecord

    dsn, table = pg_table
    first = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=False)
    tenant = "pantheon-dev"
    first.add_source_record(SourceRecord.from_dict(_source_payload(1, dedupe="dk-shared")))
    first.add_evidence_item(EvidenceItem.from_dict(_item_payload(1)))
    for i in range(2, 6):
        first.add_source_record(SourceRecord.from_dict(_source_payload(i)))

    lazy = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=False)
    replay = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=True)
    assert lazy.startup_facts["rows_read"] == 0 and replay.startup_facts["rows_read"] == 6
    assert _answers(lazy, tenant) == _answers(replay, tenant)

    # A new source id carrying a stored dedupe key resolves to the stored record (no second row), as the replay did.
    duplicate = SourceRecord.from_dict(_source_payload(99, dedupe="dk-shared"))
    assert lazy.add_source_record(duplicate).source_id == "src-000001"
    assert replay.add_source_record(duplicate).source_id == "src-000001"
    dup_item = EvidenceItem.from_dict({**_item_payload(1), "evidence_item_id": "ev-other"})
    assert lazy.add_evidence_item(dup_item).evidence_item_id == "ev-000001"
    with pytest.raises(EvidenceValidationError, match="unknown source_id"):
        lazy.add_evidence_item(EvidenceItem.from_dict({**_item_payload(7), "source_id": "src-missing"}))
    assert _answers(lazy, tenant) == _answers(
        PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=True), tenant
    )
    # Only the source-record map the runtime's latest-record readback keeps; no item, bundle or dedupe index.
    assert _held(lazy) == len(lazy._source_records)


@pytest.mark.parametrize("startup_replay", [True, False])
def test_padded_stored_dedupe_keys_dedupe_like_the_replay_across_restart_and_tenants(pg_table, startup_replay):
    """The inherited replay stripped stored dedupe keys; lazy write dedupe must match a padded stored key too."""
    from services.knowledge.evidence.models import EvidenceItem
    from services.source_ingestion.connectors.base import SourceRecord

    dsn, table = pg_table
    padded = "  shared  "
    writer = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=startup_replay)
    writer.add_source_record(SourceRecord.from_dict(_source_payload(1, dedupe=padded)))
    writer.add_evidence_item(EvidenceItem.from_dict(
        {**_item_payload(1), "metadata": {"tenant_id": "pantheon-dev", "evidence_dedupe_key": "\t" + padded}}))

    # Same process: an unpadded key resolves to the padded stored owner.
    assert writer.add_source_record(SourceRecord.from_dict(_source_payload(2, dedupe="shared"))).source_id == "src-000001"

    # After a restart (no replay in lazy mode): source and evidence both dedupe against the padded stored key.
    restarted = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=startup_replay)
    assert restarted.add_source_record(SourceRecord.from_dict(_source_payload(3, dedupe=" shared"))).source_id == "src-000001"
    second = EvidenceItem.from_dict(
        {**_item_payload(1), "evidence_item_id": "ev-second", "metadata": {"tenant_id": "pantheon-dev", "evidence_dedupe_key": "shared"}})
    assert restarted.add_evidence_item(second).evidence_item_id == "ev-000001"

    # Another tenant with the same key owns its own record.
    other = restarted.add_source_record(SourceRecord.from_dict(_source_payload(4, tenant="tenant-b", dedupe="shared")))
    assert other.source_id == "src-000004"
    other_item = EvidenceItem.from_dict(
        {**_item_payload(4, tenant="tenant-b"), "metadata": {"tenant_id": "tenant-b", "evidence_dedupe_key": padded}})
    assert restarted.add_evidence_item(other_item).evidence_item_id == "ev-000004"
    # And a later padded write in that tenant dedupes to it, not to the first tenant's owner.
    assert restarted.add_source_record(
        SourceRecord.from_dict(_source_payload(5, tenant="tenant-b", dedupe="shared\n"))).source_id == "src-000004"

    final = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=False)
    assert sorted(s.source_id for s in final.list_source_records(tenant_id="pantheon-dev")) == ["src-000001"]
    assert sorted(i.evidence_item_id for i in final.list_evidence_items(tenant_id="pantheon-dev")) == ["ev-000001"]
    assert sorted(s.source_id for s in final.list_source_records(tenant_id="tenant-b")) == ["src-000004"]
    assert sorted(i.evidence_item_id for i in final.list_evidence_items(tenant_id="tenant-b")) == ["ev-000004"]


def test_lazy_write_dedupe_reads_the_normalized_key_index(pg_table):
    psycopg = pytest.importorskip("psycopg")
    from services.source_ingestion import pg_store

    dsn, table = pg_table
    PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=False)
    sql = (
        f"SELECT payload FROM {table} WHERE record_type = %s AND {pg_store._NORMALIZED_DEDUPE_KEY_EXPR} = %s "
        f"AND {pg_store._NORMALIZED_TENANT_SCOPE_EXPR} = %s ORDER BY append_id ASC LIMIT %s"
    )
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET enable_seqscan = off")
        plan = json.dumps(conn.execute(f"EXPLAIN (FORMAT JSON) {sql}", ("source_record", "shared", "pantheon-dev", 1)).fetchone()[0])
    assert "source_evidence_dedupe_pystr_tenant_lookup_idx" in plan
    nontext_sql = f"SELECT payload FROM {table} WHERE record_type = %s AND {pg_store._NONTEXT_DEDUPE_PREDICATE} ORDER BY append_id ASC"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET enable_seqscan = off")
        plan = json.dumps(conn.execute(f"EXPLAIN (FORMAT JSON) {nontext_sql}", ("source_record",)).fetchone()[0])
    assert "source_evidence_dedupe_nontext_lookup_idx" in plan


def _write_pair(repo, field: str, first, second, *, first_id: int = 1, second_id: int = 2) -> str:
    """Store a record whose ``metadata[field]`` is ``first``, then add another with ``second``; return the winner id."""
    from services.knowledge.evidence.models import EvidenceItem
    from services.source_ingestion.connectors.base import SourceRecord

    if field == "evidence_dedupe_key":
        if repo.get_source_record("src-000001", tenant_id="pantheon-dev") is None:
            repo.add_source_record(SourceRecord.from_dict(_source_payload(1)))
        a = _item_payload(1)
        a["evidence_item_id"] = f"ev-{first_id:06d}"
        a["metadata"][field] = first
        if first is not None:
            repo.add_evidence_item(EvidenceItem.from_dict(a))
        b = {**a, "evidence_item_id": f"ev-{second_id:06d}", "metadata": {**a["metadata"], field: second}}
        return repo.add_evidence_item(EvidenceItem.from_dict(b)).evidence_item_id
    a = _source_payload(first_id, dedupe="same-key")
    a["metadata"][field] = first
    if first is not None:
        repo.add_source_record(SourceRecord.from_dict(a))
    b = _source_payload(second_id, dedupe="same-key")
    b["metadata"][field] = second
    return repo.add_source_record(SourceRecord.from_dict(b)).source_id


_SCALAR_FIELDS = ["source_dedupe_key", "evidence_dedupe_key", "tenant_id"]
# (stored value, later value): Python ``str(value).strip()`` equal, so the replay deduped them.
_SCALAR_EQUAL_PAIRS = [(False, False), (True, True), (False, "False"), ("True", True), (" False ", False),
                       (7, "7"), (7, 7), (1.5, "1.5"), (2.0, 2.0), ({"k": 1}, "{'k': 1}"), (["a"], ["a"])]
# Different ``str()`` forms: the replay kept two owners (jsonb's ``false`` is not Python's ``False``).
_SCALAR_DISTINCT_PAIRS = [(False, "false"), (True, False), (True, "true"), (1, True), (1.0, "1"), ({"k": 1}, '{"k": 1}')]


def _winner(field: str, second_id: int) -> str:
    return f"ev-{second_id:06d}" if field == "evidence_dedupe_key" else f"src-{second_id:06d}"


@pytest.mark.parametrize("startup_replay", [True, False], ids=["replay", "lazy"])
@pytest.mark.parametrize("field", _SCALAR_FIELDS)
def test_non_string_stored_dedupe_values_dedupe_like_the_replay(pg_table, field, startup_replay):
    """Review REJECT P2 at cec903534: jsonb ``->>`` prints ``false`` where Python's ``str`` prints ``False``.

    Stored boolean/number/object keys and tenants must dedupe a later equal-``str`` write in the same process and
    after a restart, exactly as the replay did, and keep distinct owners where ``str`` differs.
    """
    dsn, table = pg_table
    PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=startup_replay)
    next_id = 10
    for first, second in _SCALAR_EQUAL_PAIRS:
        # Each pair starts from an empty owner table and a fresh process.
        _clear(dsn, table)
        repo = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=startup_replay)
        first_id, second_id = next_id, next_id + 1
        next_id += 2
        got = _write_pair(repo, field, first, second, first_id=first_id, second_id=second_id)
        assert got == _winner(field, first_id), (first, second, "same process")
        restarted = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=startup_replay)
        # After a restart the stored owner still wins for a later write of either form.
        for later in (first, second):
            assert _write_pair(restarted, field, None, later, second_id=next_id) == _winner(field, first_id), (
                first, later, "restart")
            next_id += 1


def _clear(dsn: str, table: str) -> None:
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"DELETE FROM {table}")


@pytest.mark.parametrize("startup_replay", [True, False], ids=["replay", "lazy"])
@pytest.mark.parametrize("field", _SCALAR_FIELDS)
def test_distinct_str_forms_keep_distinct_owners_like_the_replay(pg_table, field, startup_replay):
    dsn, table = pg_table
    PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=startup_replay)
    next_id = 10
    for first, second in _SCALAR_DISTINCT_PAIRS:
        _clear(dsn, table)
        repo = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=startup_replay)
        first_id, second_id = next_id, next_id + 1
        next_id += 2
        assert _write_pair(repo, field, first, second, first_id=first_id, second_id=second_id) == _winner(field, second_id), (
            first, second)


# Values whose ``str()`` changes through ``json.dumps(sort_keys=True)`` and jsonb: object keys reorder, ``1e+20``
# loads back as the integer 100000000000000000000.  (value as written, value as stored and loaded back)
_ROUND_TRIP_LOSSY = [({"zz": 1, "a": 2}, {"a": 2, "zz": 1}), (1e20, 100000000000000000000)]


@pytest.mark.parametrize("startup_replay", [True, False], ids=["replay", "lazy"])
@pytest.mark.parametrize("field", _SCALAR_FIELDS)
@pytest.mark.parametrize("written,stored", _ROUND_TRIP_LOSSY, ids=["dict_order", "float_exp"])
def test_round_trip_lossy_values_dedupe_like_the_replay(pg_table, field, startup_replay, written, stored):
    """Review REJECT P2 at 2aaf9aa65: lazy dedupe compared the in-process key with its lossy stored form.

    The replay keyed this process's writes by ``str()`` of the value as written and stored rows by ``str()`` of the
    value as loaded back.  Same process: equal metadata dedupes, the stored form is a distinct owner.  After a
    restart: the stored form dedupes to the oldest stored owner, the written form is distinct.
    """
    dsn, table = pg_table
    repo = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=startup_replay)
    assert _write_pair(repo, field, written, written, first_id=1, second_id=2) == _winner(field, 1)
    # The written form still owns its key on a third write; the stored form is a different str, its own owner.
    assert _write_pair(repo, field, None, written, second_id=3) == _winner(field, 1)
    assert _write_pair(repo, field, None, stored, second_id=4) == _winner(field, 4)
    assert _write_pair(repo, field, None, stored, second_id=5) == _winner(field, 4)

    restarted = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=startup_replay)
    # Rows 1 and 4 now both print as the stored form; the replay indexed in append order, so row 1 owns it.
    assert _write_pair(restarted, field, None, stored, second_id=6) == _winner(field, 1)
    assert _write_pair(restarted, field, None, written, second_id=7) == _winner(field, 7)
    assert _write_pair(restarted, field, None, written, second_id=8) == _winner(field, 7)

    # Every restart: the written form never matches a stored row (all print as the stored form), so it is new again.
    again = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=startup_replay)
    assert _write_pair(again, field, None, written, second_id=9) == _winner(field, 9)
    assert _write_pair(again, field, None, stored, second_id=10) == _winner(field, 1)

    psycopg = pytest.importorskip("psycopg")
    record_type, id_key = (("evidence_item", "evidence_item_id") if field == "evidence_dedupe_key"
                           else ("source_record", "source_id"))
    with psycopg.connect(dsn, autocommit=True) as conn:
        ids = sorted(r[0] for r in conn.execute(
            f"SELECT payload->>'{id_key}' FROM {table} WHERE record_type = %s", (record_type,)).fetchall())
    assert ids == [_winner(field, i) for i in (1, 4, 7, 9)]


@pytest.mark.parametrize("startup_replay", [True, False])
def test_padded_stored_tenant_ids_scope_dedupe_like_the_replay(pg_table, startup_replay):
    """Models strip ``metadata.tenant_id``; the replay keyed dedupe by that stripped tenant, so must the lazy path.

    Review REJECT P2 at 8a329894e: a stored ``' pantheon-dev '`` tenant was compared raw, so lazy mode persisted a
    duplicate (src-000002) where the replay returned src-000001.
    """
    from services.knowledge.evidence.models import EvidenceItem
    from services.source_ingestion.connectors.base import SourceRecord

    dsn, table = pg_table
    padded = " pantheon-dev "
    writer = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=startup_replay)
    writer.add_source_record(SourceRecord.from_dict(_source_payload(1, tenant=padded, dedupe="shared-key")))
    # Same process: the reviewer's reproduction, and an unpadded tenant writing the same key.
    assert writer.add_source_record(
        SourceRecord.from_dict(_source_payload(2, tenant=padded, dedupe="shared-key"))).source_id == "src-000001"
    assert writer.add_source_record(
        SourceRecord.from_dict(_source_payload(3, tenant="pantheon-dev", dedupe="shared-key"))).source_id == "src-000001"
    # The evidence path finds the padded-tenant source and dedupes its key.
    writer.add_evidence_item(EvidenceItem.from_dict(
        {**_item_payload(1), "metadata": {"tenant_id": padded, "evidence_dedupe_key": "shared-ev"}}))
    assert writer.get_source_record("src-000001", tenant_id="pantheon-dev").source_id == "src-000001"

    # After a restart: source and evidence dedupe resolve to the padded-tenant owners.
    restarted = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=startup_replay)
    assert restarted.add_source_record(
        SourceRecord.from_dict(_source_payload(4, tenant="\tpantheon-dev", dedupe="shared-key"))).source_id == "src-000001"
    again = EvidenceItem.from_dict({**_item_payload(1), "evidence_item_id": "ev-again",
                                    "metadata": {"tenant_id": "pantheon-dev", "evidence_dedupe_key": "shared-ev"}})
    assert restarted.add_evidence_item(again).evidence_item_id == "ev-000001"

    # A distinct tenant (also padded) owns its own record for the same key, and dedupes within itself only.
    other = restarted.add_source_record(SourceRecord.from_dict(_source_payload(5, tenant=" tenant-b", dedupe="shared-key")))
    assert other.source_id == "src-000005"
    assert restarted.add_source_record(
        SourceRecord.from_dict(_source_payload(6, tenant="tenant-b", dedupe="shared-key"))).source_id == "src-000005"
    assert restarted.get_source_record("src-000005", tenant_id="pantheon-dev") is None
    assert restarted.get_source_record("src-000001", tenant_id="tenant-b") is None
    other_item = EvidenceItem.from_dict({**_item_payload(5), "evidence_item_id": "ev-b",
                                         "metadata": {"tenant_id": "tenant-b", "evidence_dedupe_key": "shared-ev"}})
    assert restarted.add_evidence_item(other_item).evidence_item_id == "ev-b"

    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(dsn, autocommit=True) as conn:
        stored = sorted(r[0] for r in conn.execute(
            f"SELECT payload->>'source_id' FROM {table} WHERE record_type = 'source_record'").fetchall())
        items = sorted(r[0] for r in conn.execute(
            f"SELECT payload->>'evidence_item_id' FROM {table} WHERE record_type = 'evidence_item'").fetchall())
    assert stored == ["src-000001", "src-000005"]
    assert items == ["ev-000001", "ev-b"]


_RESTART = object()


def _scripted_write(repo, kind: str, i: int, tenant, key, close: int = 100):
    """Write record ``i`` with ``metadata.tenant_id = tenant``, its dedupe key = ``key`` and ``normalized_row.close =
    close``; return what the add returned as (id, tenant, dedupe text, returned close)."""
    from services.knowledge.evidence.models import EvidenceItem
    from services.source_ingestion.connectors.base import SourceRecord

    if kind == "source":
        payload = _source_payload(i)
        payload["metadata"].update({"tenant_id": tenant, "source_dedupe_key": key,
                                    "normalized_row": {"close": close, "symbol": f"{1000 + i}.TW"}})
        got = repo.add_source_record(SourceRecord.from_dict(payload))
        return (got.source_id, got.tenant_id, str(got.metadata.get("source_dedupe_key")),
                got.metadata["normalized_row"]["close"])
    parent = _source_payload(900000)
    parent["metadata"].update({"tenant_id": tenant, "source_dedupe_key": f"parent-{tenant!r}"})
    if repo.get_source_record("src-900000", tenant_id=SourceRecord.from_dict(parent).tenant_id) is None:
        repo.add_source_record(SourceRecord.from_dict(parent))
    payload = _item_payload(i)
    payload["source_id"] = "src-900000"
    payload["metadata"].update({"tenant_id": tenant, "evidence_dedupe_key": key, "normalized_row": {"close": close}})
    got = repo.add_evidence_item(EvidenceItem.from_dict(payload))
    return (got.evidence_item_id, got.tenant_id, str(got.metadata.get("evidence_dedupe_key")),
            got.metadata["normalized_row"]["close"])


def _run_script(dsn: str, table: str, startup_replay: bool, kind: str, script: list) -> list:
    repo = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=startup_replay)
    answers = []
    for step in script:
        if step is _RESTART:
            repo.close()
            repo = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=startup_replay)
            answers.append("restart")
            continue
        answers.append(_scripted_write(repo, kind, *step))
    repo.close()
    psycopg = pytest.importorskip("psycopg")
    record_type = "source_record" if kind == "source" else "evidence_item"
    with psycopg.connect(dsn, autocommit=True) as conn:
        stored = sorted(r[0] for r in conn.execute(
            f"SELECT record_id FROM {table} WHERE record_type = %s", (record_type,)).fetchall())
    return answers + [("stored", stored)]


# Review REJECT P1 at 7851b3864: same id and key under two tenants, with scalar/non-text mixtures and a restart.
_CROSS_TENANT_SCRIPTS = {
    "float_same_id": [(1, "tenant-a", 1.5), (1, "tenant-b", 1.5), (2, "tenant-a", 1.5), (2, "tenant-b", 1.5),
                      _RESTART, (3, "tenant-a", 1.5), (3, "tenant-b", "1.5")],
    "scalar_rewrite_other_tenant": [(1, "tenant-a", 1.5), (1, "tenant-b", 1.5), (1, "tenant-b", "plain"),
                                    (2, "tenant-a", 1.5), (2, "tenant-b", 1.5), _RESTART, (3, "tenant-a", "1.5")],
    "dict_key_and_tenant": [(1, "tenant-a", {"zz": 1, "a": 2}), (1, {"zz": 1, "a": 2}, {"zz": 1, "a": 2}),
                            (2, "tenant-a", {"zz": 1, "a": 2}), (2, {"zz": 1, "a": 2}, {"zz": 1, "a": 2}),
                            (3, {"a": 2, "zz": 1}, {"a": 2, "zz": 1}), _RESTART,
                            (4, {"zz": 1, "a": 2}, {"a": 2, "zz": 1}), (5, "tenant-a", {"a": 2, "zz": 1})],
}

# Review REJECT P2 at 7851b3864: same-id rewrites keep the replay's owner entry for the key they moved off.
_REWRITE_KEYS = {"str": ("old-key", "new-key"), "int": (7, 8), "float": (1.5, 2.5), "dict": ({"zz": 1}, {"zz": 2})}


def _rewrite_script(old, new) -> list:
    return [(1, "tenant-a", old), (1, "tenant-a", new), (2, "tenant-a", old), (3, "tenant-a", new),
            (2, "tenant-b", old), (1, "tenant-a", old), (4, "tenant-a", new), (1, "tenant-a", "third"),
            (5, "tenant-a", old), (6, "tenant-a", new), _RESTART,
            (7, "tenant-a", old), (7, "tenant-a", "moved"), (8, "tenant-a", old), (1, "tenant-a", old),
            (9, "tenant-a", "third"), (10, "tenant-a", old)]


@pytest.mark.parametrize("kind", ["source", "evidence"])
@pytest.mark.parametrize("script", list(_CROSS_TENANT_SCRIPTS), ids=list(_CROSS_TENANT_SCRIPTS))
def test_same_id_cross_tenant_writes_dedupe_like_the_replay(pg_table, kind, script):
    if kind == "evidence" and script == "dict_key_and_tenant":
        # Reads re-check the stored tenant, so an item under an object tenant cannot find its parent source once the
        # tenant round-trips to another str() -- in both modes; the source variant covers the object tenant.
        pytest.skip("object tenants cannot parent evidence items in either mode")
    dsn, table = pg_table
    steps = _CROSS_TENANT_SCRIPTS[script]
    replay = _run_script(dsn, f"{table}_replay", True, kind, steps)
    lazy = _run_script(dsn, f"{table}_lazy", False, kind, steps)
    assert lazy == replay


@pytest.mark.parametrize("kind", ["source", "evidence"])
@pytest.mark.parametrize("key_type", list(_REWRITE_KEYS), ids=list(_REWRITE_KEYS))
def test_same_id_key_rewrites_dedupe_like_the_replay(pg_table, kind, key_type):
    dsn, table = pg_table
    steps = _rewrite_script(*_REWRITE_KEYS[key_type])
    replay = _run_script(dsn, f"{table}_replay", True, kind, steps)
    lazy = _run_script(dsn, f"{table}_lazy", False, kind, steps)
    assert lazy == replay
    # The replay itself: the rewritten owner still answers for the key it moved off within the process.
    assert replay[2][0] == ("src-000001" if kind == "source" else "ev-000001")


# Review REJECT P2 at 005a775fa: an earlier non-text owner (an object key whose stored str() is its sorted form) wins
# over a later scalar owner whose literal string equals that stored form -- the replay indexed both in append order.
_MIXED_OWNER_SCRIPTS = {
    "nontext_then_scalar": [(1, "tenant-a", {"zz": 1, "a": 2}), (2, "tenant-a", "{'a': 2, 'zz': 1}"), _RESTART,
                            (3, "tenant-a", "{'a': 2, 'zz': 1}"), (4, "tenant-a", {"a": 2, "zz": 1})],
    "scalar_then_nontext": [(1, "tenant-a", "{'a': 2, 'zz': 1}"), (2, "tenant-a", {"zz": 1, "a": 2}), _RESTART,
                            (3, "tenant-a", "{'a': 2, 'zz': 1}"), (4, "tenant-a", {"a": 2, "zz": 1})],
    "float_then_scalar": [(1, "tenant-a", 1e20), (2, "tenant-a", "100000000000000000000"), _RESTART,
                          (3, "tenant-a", "100000000000000000000"), (4, "tenant-b", "100000000000000000000")],
    "masked_nontext_then_scalar": [(1, "tenant-a", {"zz": 1, "a": 2}), (2, "tenant-a", "{'a': 2, 'zz': 1}"),
                                   (3, "tenant-a", "{'a': 2, 'zz': 1}"), (4, "tenant-a", {"zz": 1, "a": 2}),
                                   _RESTART, (5, "tenant-a", "{'a': 2, 'zz': 1}")],
}


@pytest.mark.parametrize("kind", ["source", "evidence"])
@pytest.mark.parametrize("script", list(_MIXED_OWNER_SCRIPTS), ids=list(_MIXED_OWNER_SCRIPTS))
def test_oldest_owner_across_scalar_and_nontext_rows_dedupes_like_the_replay(pg_table, kind, script):
    dsn, table = pg_table
    steps = _MIXED_OWNER_SCRIPTS[script]
    replay = _run_script(dsn, f"{table}_replay", True, kind, steps)
    lazy = _run_script(dsn, f"{table}_lazy", False, kind, steps)
    assert lazy == replay


# Review REJECT P2 at 7c4902017: a row masked for its non-round-trip tenant must not hide a distinct physical row whose
# literal tenant equals the masked row's loaded-back tenant (same logical id, distinct scoped record_id).
_TENANT_ALIAS_SCRIPTS = {
    "alias_after_mask": [(1, {"zz": 1, "a": 2}, "old-key"), (1, "{'a': 2, 'zz': 1}", "new-key"),
                         (2, "{'a': 2, 'zz': 1}", "new-key"), _RESTART, (3, "{'a': 2, 'zz': 1}", "new-key"),
                         (4, {"zz": 1, "a": 2}, "old-key")],
    "alias_before_mask": [(1, "{'a': 2, 'zz': 1}", "new-key"), (1, {"zz": 1, "a": 2}, "old-key"),
                          (2, "{'a': 2, 'zz': 1}", "new-key"), (3, {"zz": 1, "a": 2}, "old-key"), _RESTART,
                          (4, "{'a': 2, 'zz': 1}", "new-key")],
}

# Review REJECT P2 at 50f6d2b54: after a restart two physical rows alias one loaded-back (tenant, id); the replay answers
# a dedupe hit with the object its map holds for that pair -- the later-appended row, or this process's later write --
# so the returned payload (normalized_row.close), not only the id, must match.
_TENANT_ALIAS_PAYLOAD_SCRIPTS = {
    "later_alias_row_answers": [(1, "{'a': 2, 'zz': 1}", "new-key", 100), (1, {"zz": 1, "a": 2}, "old-key", 200),
                                _RESTART, (2, "{'a': 2, 'zz': 1}", "new-key", 300),
                                (3, "{'a': 2, 'zz': 1}", "old-key", 400)],
    "inprocess_rewrite_of_older_row_answers": [
        (1, "{'a': 2, 'zz': 1}", "new-key", 100), (1, {"zz": 1, "a": 2}, "old-key", 200), _RESTART,
        (1, "{'a': 2, 'zz': 1}", "new-key", 500), (2, "{'a': 2, 'zz': 1}", "new-key", 300),
        (3, "{'a': 2, 'zz': 1}", "old-key", 400), _RESTART, (4, "{'a': 2, 'zz': 1}", "new-key", 600)],
    "inprocess_object_tenant_answers": [
        (1, "{'a': 2, 'zz': 1}", "new-key", 100), _RESTART, (1, {"a": 2, "zz": 1}, "obj-key", 700),
        (2, "{'a': 2, 'zz': 1}", "new-key", 300), (3, {"a": 2, "zz": 1}, "obj-key", 800)],
}


@pytest.mark.parametrize("script", list(_TENANT_ALIAS_SCRIPTS), ids=list(_TENANT_ALIAS_SCRIPTS))
def test_masked_tenant_alias_does_not_hide_a_distinct_scoped_row(pg_table, script):
    dsn, table = pg_table
    steps = _TENANT_ALIAS_SCRIPTS[script]
    replay = _run_script(dsn, f"{table}_replay", True, "source", steps)
    lazy = _run_script(dsn, f"{table}_lazy", False, "source", steps)
    # The full answer: which id each write resolves to, the returned record's tenant/key/payload, and the stored rows.
    assert lazy == replay


# Source records only: an evidence item under an object tenant cannot find its parent source once the tenant round-trips
# to another str() (in both modes), so the aliased pair cannot be built for items.
@pytest.mark.parametrize("script", list(_TENANT_ALIAS_PAYLOAD_SCRIPTS), ids=list(_TENANT_ALIAS_PAYLOAD_SCRIPTS))
def test_aliased_tenant_dedupe_returns_the_replays_payload(pg_table, script):
    dsn, table = pg_table
    steps = _TENANT_ALIAS_PAYLOAD_SCRIPTS[script]
    replay = _run_script(dsn, f"{table}_replay", True, "source", steps)
    lazy = _run_script(dsn, f"{table}_lazy", False, "source", steps)
    assert lazy == replay
    # The replay itself answers with a later write's payload, not the oldest owner row's.
    hits = [a for a in replay if isinstance(a, tuple) and a[0] == "src-000001" and a[3] != 100]
    assert hits, replay


# Review REJECT P2 at 571ee9bdd: the newest alias row of (tenant, id) was rejected by the replay (its key already
# belonged to another id), so it never replaced the map's object; the dedupe hit returns the admitted payload.
def test_alias_row_rejected_by_the_replay_does_not_replace_the_returned_payload(pg_table):
    dsn, table = pg_table
    literal = "{'a': 2, 'zz': 1}"
    steps = [(1, literal, "key-a", 100), (2, literal, "key-b", 200), (1, {"zz": 1, "a": 2}, "key-b", 300),
             _RESTART, (3, literal, "key-a", 400)]
    replay = _run_script(dsn, f"{table}_replay", True, "source", steps)
    lazy = _run_script(dsn, f"{table}_lazy", False, "source", steps)
    assert replay[-2] == ("src-000001", literal, "key-a", 100), replay
    assert lazy == replay


# ----------------------------------------------------------------------------------------------------------------
# Distillation queue: the constructing thread's SQLite work does not grow with the queue file.
# ----------------------------------------------------------------------------------------------------------------


def _fill_queue(path: Path, rows: int) -> None:
    IngestDistillationJobQueue(path).wait_integrity_check(30) if hasattr(
        IngestDistillationJobQueue, "wait_integrity_check") else IngestDistillationJobQueue(path)
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "INSERT INTO distillation_source_versions (source_id, source_digest, event_version, payload_json,"
            " committed_at) VALUES (?, ?, 'v1', ?, 0)",
            ((f"s{i}", f"d{i}", "p" * 2000) for i in range(rows)),
        )


def _construct_counting_ops(monkeypatch, path: Path) -> tuple[IngestDistillationJobQueue, int]:
    """Construct the queue and count SQLite VM steps on connections opened by the constructing thread."""
    original = sqlite3.connect
    owner = threading.get_ident()
    ops = [0]

    def connect(*args, **kwargs):
        conn = original(*args, **kwargs)
        if threading.get_ident() == owner:
            def tick():
                ops[0] += 1
                return 0
            conn.set_progress_handler(tick, 100)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    try:
        queue = IngestDistillationJobQueue(path)
    finally:
        monkeypatch.setattr(sqlite3, "connect", original)
    return queue, ops[0]


def test_doubling_the_queue_file_does_not_double_open_work(tmp_path, monkeypatch):
    monkeypatch.delenv("SOURCE_INGEST_DISTILLATION_QUEUE_OPEN_CHECK", raising=False)
    small, large = tmp_path / "small.sqlite3", tmp_path / "large.sqlite3"
    _fill_queue(small, 1500)
    _fill_queue(large, 3000)
    assert large.stat().st_size > 1.8 * small.stat().st_size
    q_small, ops_small = _construct_counting_ops(monkeypatch, small)
    q_large, ops_large = _construct_counting_ops(monkeypatch, large)
    # Before the repair the open ran PRAGMA quick_check over every page: about twice the steps for twice the file.
    assert ops_large <= ops_small * 1.2 + 5, (ops_small, ops_large)
    # The whole-file check still runs, after construction and only when started.
    assert q_small._integrity_thread is None and q_small.integrity_state == "pending"
    assert q_small.wait_integrity_check(30) == "ok" and q_large.wait_integrity_check(30) == "ok"


def test_failed_background_check_is_logged_and_fences_the_queue(tmp_path, monkeypatch, capsys):
    from services.source_ingestion.connectors.base import SourceRecord

    monkeypatch.delenv("SOURCE_INGEST_DISTILLATION_QUEUE_OPEN_CHECK", raising=False)
    original = sqlite3.connect

    class Corrupt(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == "PRAGMA quick_check":
                return super().execute("SELECT 'invalid page number 7'")
            return super().execute(sql, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: original(*a, **k, factory=Corrupt))
    queue = IngestDistillationJobQueue(tmp_path / "queue.sqlite3")  # before the repair: raised here
    assert queue.wait_integrity_check(30) == "failed"
    assert "offline recovery required" in queue.integrity_error
    with pytest.raises(sqlite3.DatabaseError, match="offline recovery required"):
        queue.count()
    record = SourceRecord.from_dict(_source_payload(1))
    admissions = pipeline.admit_normalized_records_to_distillation(queue, [record])
    assert admissions[record.source_id]["status"] == "admission_failed"
    lines = [json.loads(x) for x in capsys.readouterr().err.splitlines() if x.startswith("{")]
    logged = [e for e in lines if e.get("event") == "source_ingest_distillation_queue_integrity"]
    assert logged and logged[-1]["state"] == "failed" and "offline recovery required" in logged[-1]["error"]


def test_unreadable_queue_file_still_fails_construction(tmp_path):
    path = tmp_path / "queue.sqlite3"
    path.write_bytes(b"not a sqlite database at all" * 200)
    with pytest.raises(sqlite3.DatabaseError):
        IngestDistillationJobQueue(path)


def test_full_open_check_fallback_runs_quick_check_before_return(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_INGEST_DISTILLATION_QUEUE_OPEN_CHECK", "full")
    path = tmp_path / "queue.sqlite3"
    _fill_queue(path, 10)
    queue, _ = _construct_counting_ops(monkeypatch, path)
    assert queue.open_check == "full" and queue.integrity_state == "ok" and queue._integrity_thread is None


# ----------------------------------------------------------------------------------------------------------------
# Runtime: one stage line each, RSS before and after, readiness only after the warm-up.
# ----------------------------------------------------------------------------------------------------------------


def test_split_stage_lines_and_readiness_after_warm_up(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data))
    monkeypatch.delenv("SOURCE_INGEST_INSTRUMENT_AUTHORITY_SUMMARY_PATH", raising=False)
    seen: dict = {}

    class Watching(rt.SourceIngestionRuntime):
        def _dlq_readback_summary(self):
            seen["ready_during"] = self.controller_readback_ready
            return super()._dlq_readback_summary()

    capsys.readouterr()
    runtime = Watching(data_dir=data)
    try:
        assert seen == {"ready_during": False} and runtime.controller_readback_ready is True
        lines = [json.loads(x) for x in capsys.readouterr().err.splitlines() if x.startswith("{")]
        stages = {e["stage"]: e for e in lines if e.get("event") == "source_ingest_startup_stage"}
        assert "listing_storage_writer_distillation_queue" not in stages
        for name in ("hosted_listing", "market_data_storage_writer", "distillation_job_queue", "evidence_repository"):
            assert "rss_before_mb" in stages[name] and "rss_mb" in stages[name]
        order = [e["stage"] for e in lines if e.get("event") == "source_ingest_startup_stage"]
        assert order.index("hosted_listing") < order.index("market_data_storage_writer") < order.index(
            "distillation_job_queue") < order.index("warm_controller_readback")
        assert stages["distillation_job_queue"]["open_check"] == "deferred"
        # The whole-file check starts after the warm-up and finishes on its own thread.
        assert runtime.distillation_job_queue._integrity_thread is not None
        assert runtime.distillation_job_queue.wait_integrity_check(30) == "ok"
        from services.source_ingestion.main import create_app  # module import builds the default runtime

        assert TestClient(create_app(runtime)).get("/livez").status_code == 200
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


# ---------------------------------------------------------------------------------------------------------------
# Manual measurements (not tests; pytest collects only test_* functions).  Numbers are in the evidence file.
# Run each mode in its own process so peak RSS is that mode's alone.
#
#   python -m services.source_ingestion.tests.test_cold_start_construction_stages bench-queue-fill PATH MB
#     Writes a distillation queue SQLite file of about MB megabytes (hosted on 2026-11-30: 532 MB).
#   python -m services.source_ingestion.tests.test_cold_start_construction_stages bench-queue-open PATH full|deferred [cold]
#     "cold" evicts the file from the page cache first (posix_fadvise DONTNEED); default reads it into cache first.
#     Times IngestDistillationJobQueue construction (and, for deferred, the background whole-file check).
#   python -m services.source_ingestion.tests.test_cold_start_construction_stages bench-evidence-fill DSN SCHEMA SCALE
#     Fills SCHEMA.source_evidence in a throwaway PostgreSQL (never the hosted one) with the 2026-11-30 hosted row
#     count times SCALE in the hosted type mix (test_cold_start_stage_bounds._bench_evidence_fill).
#   python -m services.source_ingestion.tests.test_cold_start_construction_stages bench-evidence-open DSN SCHEMA replay|lazy|sync
#     Times PostgresSourceEvidenceRepository construction; "sync" also times the source-record load the
#     runtime's warm_latest_record stage makes from a lazy repository (SourceIngestionRuntime._sync_and_list_source_records).
# ---------------------------------------------------------------------------------------------------------------


def _peak_rss_mb() -> float:
    import resource

    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def bench_queue_fill(argv: list[str]) -> dict:
    path, mb = Path(argv[0]), float(argv[1])
    queue = IngestDistillationJobQueue(path, open_check="full")
    del queue
    payload = json.dumps({"metadata": {"tenant_id": "pantheon-dev", "normalized_row": {"x": "y" * 3000}},
                          "source_type": "market"})
    i = 0
    with sqlite3.connect(path) as conn:
        while path.stat().st_size < mb * 1024 * 1024:
            conn.executemany(
                "INSERT INTO distillation_source_versions (source_id, source_digest, event_version, payload_json,"
                " committed_at) VALUES (?, ?, 'v1', ?, 0)",
                ((f"s{i + k}", f"d{i + k}", payload) for k in range(5000)),
            )
            conn.commit()
            i += 5000
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    out = {"path": str(path), "bytes": path.stat().st_size, "rows": i}
    print(json.dumps(out))
    return out


def bench_queue_open(argv: list[str]) -> dict:
    import time

    path, mode = Path(argv[0]), argv[1]
    for suffix in ("", "-wal", "-shm"):
        try:
            fd = os.open(f"{path}{suffix}", os.O_RDONLY)
        except OSError:
            continue
        try:
            if len(argv) > 2 and argv[2] == "cold":  # evict the file's pages: a start after the cache was reclaimed
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            else:  # warm: measure SQLite work, not the first disk read
                while os.read(fd, 1 << 22):
                    pass
        finally:
            os.close(fd)
    rss0 = _peak_rss_mb()
    t0 = time.perf_counter()
    queue = IngestDistillationJobQueue(path, open_check=mode)
    out = {"mode": mode, "bytes": path.stat().st_size, "construct_s": round(time.perf_counter() - t0, 3),
           "peak_rss_before_mb": rss0, "peak_rss_after_construct_mb": _peak_rss_mb()}
    if mode == "deferred":
        out["background_state"] = queue.wait_integrity_check(600)
        out["background_check_s"] = queue.integrity_check_s
        out["peak_rss_after_background_mb"] = _peak_rss_mb()
    print(json.dumps(out))
    return out


def bench_evidence_fill(argv: list[str]) -> dict:
    import psycopg

    from services.source_ingestion.tests.test_cold_start_stage_bounds import _bench_evidence_fill

    dsn, schema, scale = argv[0], argv[1], float(argv[2])
    table = f"{schema}.source_evidence"
    PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=False)  # bootstrap the empty table
    counts = _bench_evidence_fill(dsn, table, scale)
    with psycopg.connect(dsn) as conn:
        size = conn.execute("SELECT pg_total_relation_size(%s::regclass)", (table,)).fetchone()[0]
    out = {"scale": scale, "rows": sum(counts.values()), "rows_by_type": counts, "table_bytes": size}
    print(json.dumps(out))
    return out


def bench_evidence_open(argv: list[str]) -> dict:
    import time

    from services.source_ingestion.connectors.base import SourceRecord

    dsn, schema, mode = argv[0], argv[1], argv[2]
    table = f"{schema}.source_evidence"
    rss0 = _peak_rss_mb()
    t0 = time.perf_counter()
    repo = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False, startup_replay=(mode == "replay"))
    out = {"mode": mode, "construct_s": round(time.perf_counter() - t0, 3), "peak_rss_before_mb": rss0,
           "peak_rss_after_construct_mb": _peak_rss_mb(), "startup_facts": repo.startup_facts}
    if mode == "sync":
        t1 = time.perf_counter()
        with repo._get_connection() as conn:
            rows = conn.execute(
                f"SELECT append_id, payload FROM {table} WHERE record_type = %s ORDER BY append_id ASC",
                ("source_record",),
            ).fetchall()
        for row in rows:
            rec = SourceRecord.from_dict(row[1] if isinstance(row[1], dict) else json.loads(row[1]))
            repo._source_records[rec.source_id] = rec
        out.update({"source_record_load_s": round(time.perf_counter() - t1, 3), "source_records": len(rows),
                    "peak_rss_after_source_records_mb": _peak_rss_mb()})
    print(json.dumps(out, default=str))
    return out


def bench_writer_open(argv: list[str]) -> dict:
    """Times MarketDataStorageWriter construction over WORKDIR with PARTITIONS keyed tw_broker_top partitions
    (hosted retention: about 500 sessions of 2.15 to 2.62 MB gzip; every partition holds both sides)."""
    import gzip
    import time

    from services.source_ingestion.daily_bars_store import KEYED_DATASETS, keyed_dataset_dir
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    work, partitions = Path(argv[0]), int(argv[1])
    root = work / "market_data_store"
    (root / "normalized" / "tw_broker_top").mkdir(parents=True, exist_ok=True)
    base = keyed_dataset_dir(root, "tw_broker_top")
    (base / "_manifest").mkdir(parents=True, exist_ok=True)
    key_fields = list(KEYED_DATASETS["tw_broker_top"].key_fields)
    size = 0
    for d in range(partitions):
        day = f"d{d:05d}"
        rel = f"date={day}/part-0.jsonl.gz"
        (base / f"date={day}").mkdir(parents=True, exist_ok=True)
        with gzip.open(base / rel, "wt", encoding="utf-8") as handle:
            for sym in range(2000):
                for side in ("buy", "sell"):
                    for rank in range(1, 21):
                        handle.write(json.dumps({"symbol": f"{1000 + sym}", "side": side, "rank": rank,
                                                 "trade_date": day, "broker_id": f"b{rank}",
                                                 "volume": 1234 + rank}) + "\n")
        size += (base / rel).stat().st_size
        (base / "_manifest" / f"date={day}.json").write_text(
            json.dumps({"key_fields": key_fields, "files": [{"path": rel}]}))
    t0 = time.perf_counter()
    MarketDataStorageWriter(root)
    out = {"partitions": partitions, "partition_bytes": size, "construct_s": round(time.perf_counter() - t0, 3)}
    print(json.dumps(out))
    return out


if __name__ == "__main__":
    _commands = {"bench-queue-fill": bench_queue_fill, "bench-queue-open": bench_queue_open,
                 "bench-writer-open": bench_writer_open,
                 "bench-evidence-fill": bench_evidence_fill, "bench-evidence-open": bench_evidence_open}
    _commands[sys.argv[1]](sys.argv[2:])


# Review REJECT P2 at 6d0b16d36: after a restart, a write under a non-round-trip tenant upserts the physical row the
# replay loaded under its stored (reordered) tenant; that loaded tenant keeps its owner entry and returned object.
@pytest.mark.parametrize("rewritten_key", ["key-a", "key-c"])
def test_postrestart_nonroundtrip_tenant_write_keeps_loaded_tenant_owner(pg_table, rewritten_key):
    dsn, table = pg_table
    original_tenant = {"zz": 1, "a": 2}
    loaded_tenant = "{'a': 2, 'zz': 1}"
    steps = [(1, original_tenant, "key-a", 100), _RESTART,
             (1, original_tenant, rewritten_key, 200),
             (2, loaded_tenant, "key-a", 300)]
    replay = _run_script(dsn, f"{table}_replay", True, "source", steps)
    lazy = _run_script(dsn, f"{table}_lazy", False, "source", steps)
    assert replay[-2] == ("src-000001", loaded_tenant, "key-a", 100)
    assert lazy == replay


# Review REJECT P2 at 65fb5bb10: the replay rejected an alias row whose key another id owned at startup; a later
# rewrite of that owner's key must not make the rejected alias look admitted (startup forms decide admission).
# Source records only: object tenants cannot parent evidence items in either mode (see the cross-tenant skip).
def test_rejected_alias_stays_rejected_after_its_key_owner_rewrites(pg_table):
    dsn, table = pg_table
    tenant = "{'a': 2, 'zz': 1}"
    steps = [(1, tenant, "key-a", 100), (2, tenant, "key-b", 200),
             (1, {"zz": 1, "a": 2}, "key-b", 300), _RESTART,
             (2, tenant, "key-c", 400), (3, tenant, "key-a", 500)]
    replay = _run_script(dsn, f"{table}_replay", True, "source", steps)
    lazy = _run_script(dsn, f"{table}_lazy", False, "source", steps)
    assert replay[-2] == ("src-000001", tenant, "key-a", 100)
    assert lazy == replay, (lazy, replay)
