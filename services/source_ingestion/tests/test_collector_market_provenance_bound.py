"""Real partitions, controller, PostgreSQL and rollback reader acceptance."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import hashlib
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import tracemalloc
import types
import uuid

import pytest

from services.knowledge.evidence import EvidenceBundleBuilder, InMemoryEvidenceRepository
from services.source_ingestion.connectors.base import SourceRecord
from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter, CollectorDelivery
from services.source_ingestion.distillation_worker import DistillationJobQueue, make_distillation_worker
from services.source_ingestion.ingest_manager import IngestManager
from services.source_ingestion.market_data_storage import MarketDataStorageWriter
from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository
from services.source_ingestion.pipeline import persist_source_evidence_refs
from services.source_ingestion.scheduler import ScheduledIngestResult
from services.source_ingestion.tests.test_collector_bundle_connector import FakeTransport, _intake_bundle
from services.source_ingestion.tests.test_scheduled_connector import client, admission_stack, steady_stack  # noqa: F401

SPECS = [("collector-tw-twse-price-history", 1375, "tw_price_daily", "TWSE"),
         ("collector-tw-tpex-price-history", 6000, "tw_price_daily", "TPEX"),
         ("collector-tw-twse-t86", 1349, "tw_institutional_flow", "TWSE")]


def bundle(tmp_path, spec, *, count=None, day="2024-11-12", cap=None):
    source, size, dataset, exchange = spec
    count = size if count is None else count
    files, entry = _intake_bundle(source, count, dataset, exchange, day)
    files["bundles/index.json"] = json.dumps({"bundles": [entry]}).encode()
    return CollectorBundleAdapter(connector_id=source, source_id=source, source_type="market", dataset=dataset,
        max_records=cap or count, transport=FakeTransport(files), raw_root=str(tmp_path / "raw")), files, entry


def ingest(adapter, records, root, repo, queue, *, verified=True):
    manager = IngestManager()
    manager.register_connector(adapter.connector())
    run = manager.start_ingest_run(connector_id=adapter.connector_id, trace_id="bound-test", trigger_type="manual")
    records = tuple(replace(r, status="normalized") for r in records)
    result = ScheduledIngestResult(run=run, records=records, audit_actions=(), watermark=None,
                          collector_delivery=CollectorDelivery(records, lambda: None) if verified else None)
    refs = MarketDataStorageWriter(root).write_run(result=result, connector=adapter.connector()).to_dict()
    return persist_source_evidence_refs(manager, repo, EvidenceBundleBuilder(repo), queue, result, refs), refs


@pytest.mark.parametrize("spec", SPECS, ids=[s[0] for s in SPECS])
def test_real_size_day_has_constant_evidence_and_no_distillation(tmp_path, spec):
    measurements = []
    for size in (1, spec[1]):
        root = tmp_path / str(size)
        adapter, _, _ = bundle(root, spec, count=size)
        records = adapter.pull().records
        assert len(records) == size
        repo = InMemoryEvidenceRepository()
        queue = DistillationJobQueue(root / "queue.jsonl")
        refs, stored = ingest(adapter, records, root / "partitions", repo, queue)
        summary = repo.list_source_records()[0]
        assert summary.metadata["collector_market_bundle"]["row_count"] == size
        assert summary.metadata["pit"]["validated"]
        assert summary.metadata["trade_date"] == "2024-11-12"
        assert len(summary.metadata["normalized_partition_refs"]) == 1
        assert all(Path(r.metadata["raw_uri"]).is_relative_to(summary.metadata["raw_uri"]) for r in records)
        assert "normalized_row" not in summary.metadata and "symbol" not in summary.metadata
        assert sum(r["row_count"] for r in stored["normalized_refs"]) == size
        actual = sum(len(Path(r["uri"]).read_text().splitlines()) for r in stored["normalized_refs"])
        assert actual == size
        assert len(refs["source_ids"]) == len(refs["evidence_item_ids"]) == len(refs["knowledge_object_ids"]) == 1
        worker = make_distillation_worker(job_queue=queue, seed_store_path=root / "seeds.jsonl")
        caught = worker.catch_up(repo.list_source_records())
        assert caught.enqueued == 0 and queue.count() == 0
        # Explicit/manual admission is also safe: no second evidence/seed projection.
        worker.enqueue_from_source_record(summary)
        assert worker.run_pending().skipped == 1
        assert worker._seed_store.list_all() == []
        measurements.append((len(repo.list_source_records()), len(repo.list_evidence_items()),
                             len(repo.list_knowledge_objects())))
    assert measurements == [(1, 1, 1), (1, 1, 1)]


def test_capped_delivery_retry_and_tenant_bounds(tmp_path):
    adapter, _, _ = bundle(tmp_path, SPECS[0], count=7, cap=2)
    all_rows, cursor = [], None
    repo, queue = InMemoryEvidenceRepository(), DistillationJobQueue(tmp_path / "queue.jsonl")
    for expected in (2, 4, 6, 7):
        pulled = adapter.pull(cursor=cursor)
        all_rows.extend(pulled.records)
        ingest(adapter, pulled.records, tmp_path / "partitions", repo, queue)
        assert len(repo.list_source_records()) == len(repo.list_bundles()) == 1
        assert repo.list_source_records()[0].metadata["collector_market_bundle"]["row_count"] == expected
        adapter.save_resume_cursor(pulled)
        cursor = pulled.next_cursor
    ingest(adapter, all_rows, tmp_path / "partitions", repo, queue)
    assert len(repo.list_source_records()) == len(repo.list_knowledge_objects()) == 1
    assert repo.list_source_records()[0].metadata["collector_market_bundle"]["row_count"] == 7
    foreign = [replace(r, metadata={**r.metadata, "tenant_id": "foreign"}) for r in all_rows]
    ingest(adapter, foreign, tmp_path / "partitions", repo, queue)
    assert len(repo.list_source_records()) == 2
    assert len(repo.list_source_records(tenant_id="foreign")) == 1
    assert queue.count() == 0


def test_corrected_bundle_keeps_both_hashes_and_exact_rows(tmp_path):
    from services.source_ingestion.tests.test_collector_newest_session_progress import recorded_run
    repo, queue = InMemoryEvidenceRepository(), DistillationJobQueue(tmp_path / "queue.jsonl")
    for corrected in (False, True):
        files, entry = recorded_run(count=7, correction=corrected)
        files["bundles/index.json"] = json.dumps({"bundles": [entry]}).encode()
        adapter = CollectorBundleAdapter(connector_id=SPECS[0][0], source_id=SPECS[0][0], source_type="market",
            dataset="tw_price_daily", transport=FakeTransport(files), raw_root=str(tmp_path / str(corrected)), max_records=7)
        ingest(adapter, adapter.pull().records, tmp_path / "partitions", repo, queue)
    records = repo.list_source_records()
    assert len(records) == len(repo.list_knowledge_objects()) == len(repo.list_bundles()) == 2
    assert {r.metadata["collector_market_bundle"]["row_count"] for r in records} == {7}
    assert len({r.metadata["collector_market_bundle"]["rows_sha256"] for r in records}) == 2
    assert len({r.metadata["collector_market_bundle"]["bundle_sha256"] for r in records}) == 2


def test_completed_receipt_reuses_rows_without_per_row_evidence(admission_stack, monkeypatch):
    from services.source_ingestion import controller_worker as cw
    http, module, reads, wanted, files, transport, tick = admission_stack
    source = SPECS[0][0]
    files["status.json"] = json.dumps({"sources": {s: {"status": "ok", "offered": s == source,
        "last_run_at": "2026-11-10T02:05:00Z", "cadence_seconds": 86400} for s in wanted}}).encode()
    assert tick(cw.COLLECTOR_STEADY_PULL_MODE)["status"] == "ok"
    receipt = module.runtime.store.read_freshness_snapshot()["receipts"][-1]
    rows = [json.loads(line) for ref in receipt.storage_refs["normalized_refs"]
            for line in Path(ref["uri"]).read_text().splitlines()]
    records = tuple(SourceRecord.from_dict({**row, "title": "replay", "source_type": "market", "status": "normalized"})
                    for row in rows)
    assert all(module.runtime.evidence_repository.get_source_record(r.source_id, tenant_id=r.tenant_id) is None for r in records)
    assert len(receipt.evidence_refs["evidence_bundle_ids"]) == len({r.metadata["trade_date"] for r in records})
    assert all(module.runtime.evidence_repository.get_bundle(key, tenant_id=records[0].tenant_id) is not None
               for key in receipt.evidence_refs["evidence_bundle_ids"])
    from services.source_ingestion.tests.test_scheduled_connector import _read_headers
    headers = _read_headers(records[0].tenant_id)
    response = http.get("/api/source-ingest/source-records", headers=headers)
    assert response.status_code == 200
    summaries = response.json()["source_records"]
    assert len(summaries) == len({r.metadata["trade_date"] for r in records})
    assert sum(r["metadata"]["collector_market_bundle"]["row_count"] for r in summaries) == len(records)
    for record in records:
        projected = http.get(f"/api/source-ingest/source-records/{record.source_id}", headers=headers)
        assert projected.status_code == 200
        metadata = projected.json()["source_record"]["metadata"]
        assert metadata["normalized_row"] == record.metadata["normalized_row"]
        assert metadata["content_hash"] == record.metadata["content_hash"]
        assert metadata["source_record_projection"] == "normalized_partition"
    assert http.get(f"/api/source-ingest/source-records/{records[0].source_id}",
                    headers=_read_headers("foreign")).status_code == 404
    path = Path(receipt.storage_refs["normalized_refs"][0]["uri"])
    hidden = path.with_suffix(".unavailable")
    path.rename(hidden)
    try:
        assert http.get(f"/api/source-ingest/source-records/{records[0].source_id}", headers=headers).status_code == 503
        assert http.get(f"/api/source-ingest/source-records/{records[0].source_id}",
                        headers=_read_headers("foreign")).status_code == 404
    finally:
        hidden.rename(path)
    assert http.get("/api/source-ingest/management/sources", headers=headers).status_code == 200
    seeds = http.get("/api/source-ingest/management/strategy-seeds", headers=headers)
    assert seeds.status_code == 200 and seeds.json()["items"] == []
    # Force the completed native cursor boundary, observing the recorded bundle
    # while fresh. An empty replay must not create extra provenance or rows.
    from services.source_ingestion.connectors import collector_bundle as cb
    observed = cb.observed_from_collector_status
    with monkeypatch.context() as clock:
        clock.setattr(cb, "observed_from_collector_status", lambda *args, **kwargs: observed(
            *args, **{**kwargs, "now": datetime(2026, 11, 10, 2, 6, tzinfo=timezone.utc)}))
        empty = cw.run_schedule_tick(api_url="http://source-ingest.test:8097", max_concurrency=1,
            force_connector_ids=[source], exclusive_connector_ids=[source],
            controller_token=module.runtime.controller_token)
    assert empty["summary"]["total_failed"] == 0
    assert empty["ran"][0]["receipt"]["normalized_count"] == 0
    assert len(module.runtime.evidence_repository.list_source_records()) == len(summaries)
    run = module.runtime.manager.start_ingest_run(connector_id=source, trace_id="replay", trigger_type="manual")
    result = ScheduledIngestResult(run=run, records=records, watermark=None,
                                   collector_delivery=CollectorDelivery(records, lambda: None))
    reused = module.runtime.pipeline._persist_collector_market_storage(result)
    assert reused["summary"]["new_normalized_row_count"] == 0
    assert reused["summary"]["reused_record_count"] == len(records)
    # An unrelated tenant cannot reuse a partition merely because its item ids match.
    foreign = tuple(replace(r, metadata={**r.metadata, "tenant_id": "foreign"}) for r in records)
    result = replace(result, records=foreign, collector_delivery=CollectorDelivery(foreign, lambda: None))
    assert module.runtime.pipeline._persist_collector_market_storage(result)["summary"]["new_normalized_row_count"] == len(records)


def test_legacy_rows_and_bee_reader_accept_additive_bundle(tmp_path):
    adapter, _, _ = bundle(tmp_path, SPECS[0], count=3)
    rows = adapter.pull().records
    repo, queue = InMemoryEvidenceRepository(), DistillationJobQueue(tmp_path / "queue.jsonl")
    legacy = replace(rows[0], status="normalized")
    repo.add_source_record(legacy)
    ingest(adapter, rows, tmp_path / "partitions", repo, queue)
    assert repo.get_source_record(legacy.source_id).to_dict() == legacy.to_dict()
    old = subprocess.run(["git", "show", "bee62bc29:services/source_ingestion/connectors/base.py"],
                         check=True, capture_output=True).stdout
    name = "services.source_ingestion.connectors._bee_bundle_codec"
    module = types.ModuleType(name)
    sys.modules[name] = module
    try:
        exec(compile(old, name, "exec"), module.__dict__)
        for record in repo.list_source_records():
            assert module.SourceRecord.from_dict(record.to_dict()).to_dict() == record.to_dict()
    finally:
        sys.modules.pop(name, None)


def test_bundle_provenance_does_not_reach_embedding_engine(tmp_path):
    from services.search.index_pipeline import IncrementalIndexPipeline, JsonlIndexPipelineStore
    from unittest.mock import Mock
    adapter, _, _ = bundle(tmp_path, SPECS[0], count=4)
    repo, queue = InMemoryEvidenceRepository(), DistillationJobQueue(tmp_path / "queue.jsonl")
    ingest(adapter, adapter.pull().records, tmp_path / "partitions", repo, queue)
    backend = Mock()
    pipeline = IncrementalIndexPipeline(repo, JsonlIndexPipelineStore(tmp_path / "index.jsonl"), retrieval_backend=backend)
    assert pipeline.run(force_full=True).indexed_count == 0
    assert pipeline.run().incremental_count == 0
    backend.index_documents.assert_not_called()
    assert len(repo.list_knowledge_objects()) == 1


def test_same_second_runs_pair_latest_receipt_and_record(client, monkeypatch):
    from services.source_ingestion.connectors import base
    from services.source_ingestion.tests.test_scheduled_connector import _configure_with_records
    http, _, module = client
    connector = "same-second-market-readback"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(base, "_utc_now", lambda: now)
    # UUID ordering deliberately disagrees with durable run insertion order.
    identifiers = iter(("f" * 32, "a" * 32))
    monkeypatch.setattr(base, "uuid4", lambda: types.SimpleNamespace(hex=next(identifiers)))
    assert _configure_with_records(http, connector).status_code == 201
    assert http.put(f"/api/source-ingest/connectors/{connector}/schedule",
                    json={"interval_seconds": 1, "enabled": True}).status_code == 200
    runs = []
    for _ in range(2):
        response = http.post("/api/source-ingest/run-scheduled", json={"force_connector_ids": [connector]})
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["summary"]["total_failed"] == 0, payload
        runs.append(payload["ran"][0]["run"]["ingest_run_id"])
    assert runs == ["ingest-" + "f" * 12, "ingest-" + "a" * 12]
    # Prove persisted replay preserves the tie breaker as well as live reads.
    for reload in (False, True):
        if reload:
            module.runtime.store.reload()
        item = next(c for c in module.runtime._controller_connector_readbacks()
                    if c["connector_id"] == connector)
        assert item["freshness"]["latest_run"]["ingest_run_id"] == runs[-1]
        assert item["freshness"]["latest_receipt"]["ingest_run_id"] == runs[-1]
        assert item["source_health"]["metadata"]["last_ingest_run_id"] == runs[-1]
        assert item["latest_source_record"]["provenance"]["source_ingest_run_id"] == runs[-1]
        assert module.runtime._connector_freshness_summary(connector)["latest_run"]["ingest_run_id"] == runs[-1]


@pytest.fixture
def pg_repo():
    dsn = os.getenv("SOURCE_INGEST_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set SOURCE_INGEST_TEST_POSTGRES_DSN for real PostgreSQL scale proof")
    schema = "collector_bound_" + uuid.uuid4().hex[:10]
    repo = PostgresSourceEvidenceRepository(dsn, table=schema + ".source_evidence")
    try:
        yield repo
    finally:
        repo.close()
        import psycopg
        with psycopg.connect(dsn) as conn:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_pg_legacy_records_and_bee_reader(pg_repo, tmp_path):
    adapter, _, _ = bundle(tmp_path, SPECS[0], count=3)
    rows = tuple(replace(r, metadata={**r.metadata, "tenant_id": "legacy-tenant"}) for r in adapter.pull().records)
    queue = DistillationJobQueue(tmp_path / "queue.jsonl")
    ingest(adapter, rows[:1], tmp_path / "legacy", pg_repo, queue, verified=False)
    with pg_repo._get_connection() as conn:
        before = {(kind, key): payload for kind, key, payload in conn.execute(
            f"SELECT record_type,record_id,payload FROM {pg_repo.table}")}
    ingest(adapter, rows, tmp_path / "bounded", pg_repo, queue)
    with pg_repo._get_connection() as conn:
        after = {(kind, key): payload for kind, key, payload in conn.execute(
            f"SELECT record_type,record_id,payload FROM {pg_repo.table}")}
    assert len(before) == 4 and all(after[key] == payload for key, payload in before.items())
    assert len(after) == 8 and queue.count() == 1  # only the pre-existing row job
    raw = subprocess.run(["git", "show", "bee62bc29:services/source_ingestion/pg_store.py"],
                         check=True, capture_output=True).stdout
    name = "services.source_ingestion._bee_pg_reader"
    module = types.ModuleType(name)
    sys.modules[name] = module
    try:
        exec(compile(raw, name, "exec"), module.__dict__)
        reader = module.PostgresSourceEvidenceRepository(pg_repo.dsn, table=pg_repo.table.replace('"', ''), bootstrap=False)
        try:
            loaded = reader.list_source_records(tenant_id="legacy-tenant")
            assert len(loaded) == 2 and len(reader.list_knowledge_objects(tenant_id="legacy-tenant")) == 2
            summary = next(r for r in loaded if r.metadata.get("collector_market_bundle"))
            assert summary.metadata["collector_market_bundle"]["row_count"] == 3
        finally:
            reader.close()
    finally:
        sys.modules.pop(name, None)


def _count_reload_queries(pg_repo):
    """Wrap ``_get_connection`` so a reload's SQL statements can be counted (structural cost, not elapsed time)."""
    statements = []
    real_get_connection = pg_repo._get_connection

    class CountingConnection:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args, **kwargs):
            statements.append(str(sql))
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    @contextmanager
    def counting():
        with real_get_connection() as conn:
            yield CountingConnection(conn)

    return statements, counting


def _assert_single_pass_reload(pg_repo, statements, total_rows):
    """A reload reads every stored row in one SELECT: no per-row or per-record-type query."""
    selects = [sql for sql in statements if "SELECT" in sql.upper() and "FROM " + pg_repo.table in " ".join(sql.split())
               and "pg_total_relation_size" not in sql and "reltuples" not in sql]
    row_selects = [sql for sql in selects if "payload" in sql]
    assert len(row_selects) == 1, statements
    assert len(statements) <= 3, statements
    assert pg_repo.startup_facts["rows_read"] == total_rows


def test_pg_two_year_reload_budget_with_existing_population(pg_repo, tmp_path):
    """Model >=22701 existing rows plus all 5856 new two-year provenance rows."""
    adapter, _, _ = bundle(tmp_path, SPECS[0], count=2)
    ingest(adapter, adapter.pull().records, tmp_path / "partitions", pg_repo,
           DistillationJobQueue(tmp_path / "queue.jsonl"))
    with pg_repo._get_connection() as conn:
        templates = dict(conn.execute(f"SELECT record_type,payload FROM {pg_repo.table}"))
        conn.execute(f"TRUNCATE {pg_repo.table}")
        # One atomic SQL batch per object type avoids test setup fsync costs.
        for kind, template in templates.items():
            values = []
            for index in range(5676 + 1464):
                key = f"existing-{index}" if index < 5676 else f"two-year-{index}"
                payload = json.loads(json.dumps(template))
                id_key = {"source_record": "source_id", "evidence_item": "evidence_item_id",
                          "evidence_bundle": "evidence_bundle_id", "knowledge_object": "knowledge_object_id"}[kind]
                payload[id_key] = key
                if kind in {"evidence_item", "knowledge_object"}:
                    payload["source_id"] = key
                if kind == "evidence_bundle":
                    payload.update(source_ids=[key], evidence_item_ids=[key])
                if kind == "knowledge_object":
                    payload.update(evidence_item_id=key, evidence_bundle_id=key)
                for field in ("source_dedupe_key", "evidence_dedupe_key", "evidence_owner_id", "source_owner_id"):
                    if field in payload.get("metadata", {}):
                        payload["metadata"][field] = key
                if index < 5676:
                    payload.get("metadata", {}).pop("collector_market_bundle", None)
                    # Incompressible deterministic padding makes this model
                    # larger than the observed 67-MB legacy table plus new rows.
                    payload["metadata"]["legacy_payload_padding"] = hashlib.shake_256(
                        f"{kind}:{index}".encode()).hexdigest(1536)
                values.append({"record_id": key, "record_type": kind, "payload": payload})
            conn.execute(f"INSERT INTO {pg_repo.table}(record_id,record_type,payload) "
                "SELECT record_id,record_type,payload FROM jsonb_to_recordset(%s::jsonb) "
                "AS records(record_id text, record_type text, payload jsonb)", (json.dumps(values),))
        size = conn.execute(f"SELECT pg_total_relation_size('{pg_repo.table}')").fetchone()[0]
    del values, templates
    statements, counting = _count_reload_queries(pg_repo)
    pg_repo._get_connection = counting
    tracemalloc.start()
    try:
        pg_repo.reload()
    finally:
        del pg_repo._get_connection
    _, peak = tracemalloc.get_traced_memory(); tracemalloc.stop()
    assert len(pg_repo.list_source_records()) == 7140
    assert len(pg_repo.list_knowledge_objects()) == 7140
    assert size >= 80 * 1024 * 1024
    _assert_single_pass_reload(pg_repo, statements, 28560)
    assert peak < 1024 * 1024 * 1024
    print("PROVENANCE_STARTUP " + json.dumps({"existing_rows": 22704, "two_year_new_rows": 5856,
        "total_rows": 28560, "postgres_bytes": size, "reload_queries": len(statements),
        "reload_peak_bytes": peak, "budget_seconds": 120}))


def test_real_pg_30_day_controller_backfill(admission_stack, monkeypatch, pg_repo, tmp_path):
    """90 real bundles, including one full-size day per source; no fake stores.

    AC2 covers row cardinality (1 versus 1375/6000/1349 rows). AC3 scales
    bundle cardinality (30 days per source). Crossing both dimensions on every
    day repeats unrelated snapshot work without increasing provenance coverage.
    Keep the full-size first day in PostgreSQL and use one row on the other 29
    days, while asserting every normalized row and exact per-bundle row counts.
    """
    from services.source_ingestion import controller_worker as cw
    from services.source_ingestion.tests.test_scheduled_connector import _read_headers
    http, module, reads, wanted, files, transport, tick = admission_stack
    monkeypatch.setattr(module.runtime, "evidence_repository", pg_repo)
    monkeypatch.setattr(module.runtime, "evidence_builder", EvidenceBundleBuilder(pg_repo))
    # Scale the provenance store with a valid two-close projection window. The
    # default 60-close, held-symbol and intraday readers run in separate suites;
    # normalized partitions below retain every row of all thirty sessions.
    monkeypatch.setattr(module.runtime.latest_market_snapshot_store, "max_closes", 2)
    # The controller still uses its real desired-state/reconcile/frontier/receipt path.
    enabled = {s[0] for s in SPECS}
    load_desired = cw.load_desired_state
    def market_desired(**kwargs):
        personas, metadata = load_desired(**kwargs)
        selected = []
        for persona in personas:
            requirements = [r for r in persona["required_data_sources"]
                            if any(c in enabled for c in r.get("connector_candidates", ()))]
            if requirements:
                selected.append({**persona, "required_data_sources": requirements})
        return tuple(selected), {**metadata, "sha256": module.runtime._desired_state_digest(selected),
                                 "requirement_count": sum(len(p["required_data_sources"]) for p in selected)}
    monkeypatch.setattr(cw, "load_desired_state", market_desired)
    from services.source_ingestion import persona_source_reconciler as reconciler
    definition_for = reconciler.collector_definition
    def scale_definition(source):
        definition = definition_for(source)
        if source not in enabled or definition is None:
            return definition
        return replace(definition, default_limits={**definition.default_limits, "max_records": 1000},
            metadata={**definition.metadata, "collector": {
                **definition.metadata["collector"], "cadence_seconds": 86400}})
    monkeypatch.setattr(reconciler, "collector_definition", scale_definition)
    files.clear()
    entries, expected_bundle_rows = [], {}
    for source, count, dataset, exchange in SPECS:
        for offset in range(30):
            day = (date(2024, 11, 12) + timedelta(days=offset)).isoformat()
            rows = count if offset == 0 else 1
            expected_bundle_rows[(source, day)] = rows
            added, entry = _intake_bundle(source, rows, dataset, exchange, day)
            files.update(added); entries.append(entry)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    files["status.json"] = json.dumps({"sources": {s: {"status": "ok", "offered": s in enabled,
        "last_run_at": "2026-11-11T12:00:00Z", "cadence_seconds": 86400} for s in wanted}}).encode()
    assert tick(cw.RECONCILE_ONLY_MODE)["status"] == "ok"
    expected_rows = sum(expected_bundle_rows.values())
    # Preserve the supported 1000-row cap and controller request concurrency;
    # small capped continuation is also tested independently above.
    started = time.perf_counter()
    for i in range(40):
        outcome = tick(cw.COLLECTOR_STEADY_PULL_MODE)
        assert outcome["status"] == "ok", outcome
        # Test-only lossless journal compaction: keep each complete, checksummed
        # latest envelope byte-for-byte (including its entire retained series).
        # This measures source_evidence growth rather than repeated replay of
        # obsolete snapshot envelopes. No production code or projection is mocked.
        journal = module.runtime.latest_market_snapshot_store.path
        if journal.exists():
            latest_lines = {}
            with journal.open() as handle:
                for line in handle:
                    state = json.loads(line)["state"]
                    latest_lines[(state["symbol"], state.get("dataset", "tw_price_daily"))] = line
            journal.write_text("".join(latest_lines.values()))
        records = pg_repo.list_source_records()
        if len(records) == 90 and sum(r.metadata["collector_market_bundle"]["row_count"] for r in records) == expected_rows:
            break
    else:
        pytest.fail("controller did not drain 30 days per source in 40 ticks")
    elapsed = time.perf_counter() - started
    with pg_repo._get_connection() as conn:
        counts = dict(conn.execute(f"SELECT record_type,count(*) FROM {pg_repo.table} GROUP BY record_type").fetchall())
        size = conn.execute(f"SELECT pg_total_relation_size('{pg_repo.table}')").fetchone()[0]
    assert counts == {"source_record": 90, "evidence_item": 90, "knowledge_object": 90, "evidence_bundle": 90}
    assert {(r.connector_id, r.metadata["trade_date"]): r.metadata["collector_market_bundle"]["row_count"]
            for r in records} == expected_bundle_rows
    assert module.runtime.distillation_job_queue.count() == 0
    stored_rows = sum(len(p.read_text().splitlines()) for p in module.runtime.market_data_storage_writer.root.glob("normalized/**/*.jsonl"))
    assert stored_rows == expected_rows
    # API readers, connector-level freshness, held symbols and normalized snapshots.
    api = http.get("/api/source-ingest/source-records", headers=_read_headers(records[0].tenant_id))
    assert api.status_code == 200 and len(api.json()["source_records"]) == 90
    assert set(enabled).issubset(module.runtime._latest_source_record_by_connector())
    snapshots = module.runtime.latest_market_snapshot_store.reload()
    assert len(snapshots) >= 6000
    source = pg_repo.list_source_records()[0]
    # Model all 488 days with the exact persisted objects, not serialized-byte arithmetic.
    templates = {}
    with pg_repo._get_connection() as conn:
        for kind, payload in conn.execute(f"SELECT DISTINCT ON (record_type) record_type,payload FROM {pg_repo.table}"):
            templates[kind] = payload
        for day in range(30, 488):
            for source_index in range(3):
                suffix = f"scale-{day}-{source_index}"
                for kind in ("source_record", "evidence_item", "evidence_bundle", "knowledge_object"):
                    payload = json.loads(json.dumps(templates[kind]))
                    id_key = {"source_record": "source_id", "evidence_item": "evidence_item_id",
                              "evidence_bundle": "evidence_bundle_id", "knowledge_object": "knowledge_object_id"}[kind]
                    payload[id_key] = suffix
                    if kind in {"evidence_item", "knowledge_object"}:
                        payload["source_id"] = suffix
                    if kind == "evidence_bundle":
                        payload.update(source_ids=[suffix], evidence_item_ids=[suffix])
                    if kind == "knowledge_object":
                        payload.update(evidence_item_id=suffix, evidence_bundle_id=suffix)
                    # Scope dedupe metadata to keep the model's rows independent.
                    for key in ("source_dedupe_key", "evidence_dedupe_key", "evidence_owner_id", "source_owner_id"):
                        if key in payload.get("metadata", {}):
                            payload["metadata"][key] = suffix
                    pg_repo._upsert(kind, suffix, payload, tenant_id=source.tenant_id)
    statements, counting = _count_reload_queries(pg_repo)
    pg_repo._get_connection = counting
    tracemalloc.start()
    try:
        pg_repo.reload()
    finally:
        del pg_repo._get_connection
    _, peak = tracemalloc.get_traced_memory(); tracemalloc.stop()
    assert len(pg_repo.list_source_records()) == 488 * 3
    _assert_single_pass_reload(pg_repo, statements, 488 * 3 * 4)
    assert peak < 256 * 1024 * 1024
    report = {"days_per_source": 30, "full_size_days_per_source": 1, "normalized_rows": stored_rows, "controller_ticks": i + 1,
        "wall_seconds": elapsed, "postgres_counts": counts, "postgres_bytes": size,
        "two_year_bundles": 488 * 3, "two_year_normalized_rows": 488 * 8724,
        "two_year_reload_queries": len(statements), "two_year_reload_peak_bytes": peak,
        "new_embedding_calls": 0, "distillation_jobs": 0,
        "snapshot_harness": "valid two-close projection window; lossless latest-envelope journal compaction between ticks; all normalized history retained"}
    print("PROVENANCE_SCALE " + json.dumps(report, sort_keys=True))


@pytest.mark.parametrize("first_tick_repeats", [False, True])
def test_scheduled_taiex_overlapping_bundles(steady_stack, monkeypatch, first_tick_repeats):
    from services.source_ingestion import controller_worker as cw
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.tests.test_collector_index_row_event_time import SOURCE, make
    from services.source_ingestion.tests.test_scheduled_connector import _intake_config, _read_headers

    http, module, _ = steady_stack
    runtime = module.runtime
    dataset = "tw_index_daily"
    fetched = "2026-12-30T07:00:00Z"
    rows = [(f"index-{d}", f"2026-12-{d}", fetched) for d in (28, 29)]
    files = {"status.json": json.dumps({"sources": {SOURCE: {
        "status": "ok", "last_run_at": fetched, "cadence_seconds": 86400}}}).encode()}
    entries = []
    monkeypatch.setattr(cb.CollectorBundleAdapter, "_transport", lambda self: FakeTransport(files))
    assert http.post("/api/source-ingest/connectors", json=_intake_config(SOURCE)).status_code == 201
    assert http.put(f"/api/source-ingest/connectors/{SOURCE}/schedule",
                    json={"enabled": True, "interval_seconds": 86400}).status_code == 200

    def tick():
        return cw.run_schedule_tick(api_url="http://source-ingest.test:8097", max_concurrency=1,
                                    exclusive_connector_ids=[SOURCE], force_connector_ids=[SOURCE],
                                    controller_token=runtime.controller_token)

    def offer(batch, **kwargs):
        run = f"run-{len(entries) + 1}"
        added, entry = make(dataset, batch, run=run, **kwargs)
        files.update(added)
        entries.append(entry)
        files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
        return run

    def consume(run, new, reused, finished=fetched):
        outcome = tick()
        assert outcome["summary"]["total_failed"] == 0, outcome["failed"]
        receipt = outcome["ran"][0]["receipt"]
        summary = receipt["storage_refs"]["summary"]
        assert (summary["new_normalized_row_count"], summary["reused_record_count"]) == (new, reused)
        assert runtime.store.get_watermark(SOURCE).value == f"{finished}#{run}"
        saved = runtime.store.get_receipt(receipt["ingest_run_id"])
        print("TAIEX_RECEIPT", run, new, reused, len(json.dumps(saved.to_dict(), separators=(",", ":"))))
        return receipt

    if first_tick_repeats:
        offer(rows)
        for minute in range(1, 4):
            finished = f"2026-12-30T07:0{minute}:00Z"
            run = offer(rows[:1], finished=finished)
        receipt = consume(run, 3, 2, finished)
        assert len(receipt["evidence_refs"]["evidence_bundle_ids"]) == 3
        root = runtime.market_data_storage_writer.root

        def stored():
            return [json.loads(line) for path in (root / "normalized").rglob("*.jsonl")
                    for line in path.read_bytes().splitlines()]

        initial = stored()
        raw = [line for path in (root / "raw").rglob("*.jsonl") for line in path.read_bytes().splitlines()]
        assert len(raw) == len(initial) == 3
        assert len(runtime.evidence_repository.list_source_records()) == 3
        assert sorted(r["metadata"]["collector"]["run_id"] for r in initial) == ["run-1", "run-1", "run-2"]
        assert all(r.metadata["collector_market_bundle"]["row_count"] == 1
                   for r in runtime.evidence_repository.list_source_records())
        finished = "2026-12-30T07:04:00Z"
        consume(offer(rows[:1], finished=finished), 0, 1, finished)
        assert stored() == initial
        finished = "2026-12-30T07:05:00Z"
        consume(offer(rows[:1], finished=finished, close_by_item={"index-28": 42712.25}), 1, 0, finished)
        versions = stored()
        assert len(versions) == 4
        assert len({row["source_id"] for row in versions}) == 3
        for row in versions:
            read = http.get(f"/api/source-ingest/source-records/{row['source_id']}", headers=_read_headers("tenant-a"))
            assert read.status_code == 200
            assert read.json()["source_record"]["metadata"]["content_hash"] == row["metadata"]["content_hash"]
        return

    first = consume(offer(rows[:1]), 1, 0)
    same = consume(offer(rows[:1]), 0, 1)
    mixed = consume(offer(rows), 1, 1)
    assert first["evidence_refs"]["evidence_bundle_ids"] == same["evidence_refs"]["evidence_bundle_ids"]
    assert len(mixed["evidence_refs"]["evidence_bundle_ids"]) == 2
    root = runtime.market_data_storage_writer.root

    def partitions():
        return {p: p.read_bytes() for kind in ("raw", "normalized")
                for p in (root / kind).rglob("*.jsonl") if p.parent.name.startswith("date=")}

    before = partitions()
    for _ in range(3):
        assert consume(offer(rows), 0, 2)["evidence_refs"]["evidence_bundle_ids"] == mixed["evidence_refs"]["evidence_bundle_ids"]
        assert partitions() == before
    assert len(before) == 4
    print("TAIEX_PARTITIONS", sorted((p.parent.name, len(data.splitlines()), len(data))
                                     for p, data in before.items()))
    assert len(runtime.evidence_repository.list_source_records()) == 2
    summaries = {r.metadata["trade_date"]: r.metadata for r in runtime.evidence_repository.list_source_records()}
    assert len(summaries) == 2
    for path in (root / "normalized").rglob("*.jsonl"):
        row = json.loads(path.read_bytes())
        meta = row["metadata"]
        day = meta["trade_date"]
        assert meta["available_time"] == meta["event_time"] == day + "T06:30:00Z"
        assert meta["collector_capture_time"] == fetched
        assert meta["collector"]["run_id"] == ("run-1" if day == rows[0][1] else "run-3")
        summary = summaries[day]
        assert summary["collector"]["bundle_sha256"] == meta["collector"]["bundle_sha256"]
        assert summary["collector_market_bundle"]["row_count"] == 1
        assert summary["collector_market_bundle"]["rows_sha256"] == hashlib.sha256(
            f"{row['source_id']}:{meta['content_hash']}".encode()).hexdigest()
        read = http.get(f"/api/source-ingest/source-records/{row['source_id']}", headers=_read_headers("tenant-a"))
        assert read.status_code == 200
        assert read.json()["source_record"]["metadata"]["collector"] == meta["collector"]

    # Reject damage before writing the correction. A failed attempt cannot
    # acknowledge the bundle, advance the watermark or create a second copy.
    revision = {"index-29": 42712.25}
    run = offer(rows, close_by_item=revision)
    cursor = runtime.store.get_watermark(SOURCE)
    original = next(p for p in before if "normalized" in p.parts and p.parent.name == "date=2026-12-28")
    damaged = json.loads(before[original])
    digest = damaged["metadata"]["content_hash"]
    damaged["metadata"]["content_hash"] = digest[:-1] + ("1" if digest[-1] == "0" else "0")
    original.write_text(json.dumps(damaged))
    failure = tick()
    assert failure["summary"]["total_failed"] == 1
    assert "normalized partition is missing or invalid" in failure["failed"][0]["error"]
    assert runtime.store.get_watermark(SOURCE) == cursor
    assert runtime.store.list_receipts()[-1].status == "failed"
    original.write_bytes(before[original])
    assert partitions() == before
    from services.source_ingestion import pipeline, scheduler

    retry_at = datetime.fromisoformat(failure["failed"][0]["frontier"]["available_at"])

    class RetryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return retry_at.astimezone(tz) if tz is not None else retry_at.replace(tzinfo=None)

    monkeypatch.setattr(scheduler, "datetime", RetryClock)
    monkeypatch.setattr(pipeline, "datetime", RetryClock)
    corrected = consume(run, 1, 1)
    assert corrected["evidence_refs"]["evidence_bundle_ids"] != mixed["evidence_refs"]["evidence_bundle_ids"]
    after = partitions()
    assert len(after) == 6 and before.items() <= after.items()
    assert len(runtime.evidence_repository.list_source_records()) == 3
    versions = [json.loads(data) for p, data in after.items()
                if "normalized" in p.parts and p.parent.name == "date=2026-12-29"]
    assert {v["metadata"]["normalized_row"]["close"] for v in versions} == {42711.92, 42712.25}
    assert len({v["source_id"] for v in versions}) == 2
    for version in versions:
        read = http.get(f"/api/source-ingest/source-records/{version['source_id']}", headers=_read_headers("tenant-a"))
        assert read.json()["source_record"]["metadata"]["content_hash"] == version["metadata"]["content_hash"]
    runtime.store.reload()
    consume(offer(rows, close_by_item=revision), 0, 2)
    assert partitions() == after
    print("TAIEX_CORRECTION", sorted((len(data.splitlines()), len(data)) for p, data in after.items() if p not in before))


@pytest.mark.parametrize("field", [
    "missing", "source_id", "connector_id", "tenant_id", "dataset", "trade_date", "content_hash",
    "event_time", "available_time", "collector.source_id", "collector.bundle_sha256",
])
def test_partition_sibling_cannot_supply_missing_or_mismatched_proof(tmp_path, field):
    from services.source_ingestion.pipeline import SourceEvidenceError, collector_market_bundle_records

    adapter, _, _ = bundle(tmp_path, SPECS[0], count=1)
    records = adapter.pull().records
    manager = IngestManager()
    manager.register_connector(adapter.connector())
    run = manager.start_ingest_run(connector_id=adapter.connector_id, trace_id="tamper", trigger_type="manual")
    result = ScheduledIngestResult(run=run, records=records, watermark=None,
                                   collector_delivery=CollectorDelivery(records, lambda: None))
    refs = MarketDataStorageWriter(tmp_path).write_run(result=result, connector=adapter.connector()).to_dict()
    path = Path(refs["normalized_refs"][0]["uri"])
    path.with_name("unreceipted.jsonl").write_bytes(path.read_bytes())
    row = json.loads(path.read_bytes())
    if field == "missing":
        path.write_bytes(b"")
    else:
        target = row if field in ("source_id", "connector_id") else row["metadata"]
        if field.startswith("collector."):
            target = target["collector"]
            field = field.split(".")[1]
        value = target.get(field) or ""
        target[field] = value[:-1] + ("0" if value.endswith("1") else "1")
        path.write_text(json.dumps(row))
    with pytest.raises(SourceEvidenceError, match="missing normalized rows|normalized partition is missing or invalid"):
        collector_market_bundle_records(result, refs)


def _receipt_stack(tmp_path, first):
    from services.source_ingestion.pipeline import (
        IngestPipelineService, persist_ingest_receipt,
    )
    from services.foundation import DeadLetterQueue
    from services.source_ingestion.scheduler import IngestBatch, IngestionScheduler, JsonlIngestScheduleStore

    manager = IngestManager()
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    scheduler = IngestionScheduler(manager=manager, store=store, dead_letter_queue=DeadLetterQueue(tmp_path / "dlq"))
    repo = InMemoryEvidenceRepository()
    queue = DistillationJobQueue(tmp_path / "queue.jsonl")
    pipeline = IngestPipelineService(types.SimpleNamespace(
        manager=manager, store=store, market_data_storage_writer=MarketDataStorageWriter(tmp_path / "store")))
    manager.register_connector(first.connector())

    def save(records):
        result = scheduler.run_once(connector_id=first.connector_id, trace_id="pages", defer_commit=True,
                                    fetch_batch=lambda _: IngestBatch(
                                        records=records, collector_delivery=CollectorDelivery(records, lambda: None)))
        assert result.run.status.value == "completed"
        storage = pipeline._persist_collector_market_storage(result)
        evidence = persist_source_evidence_refs(manager, repo, EvidenceBundleBuilder(repo), queue, result, storage)
        return persist_ingest_receipt(store, result, {**evidence, "storage_refs": storage})

    return save, store, repo, queue


def test_same_session_overlap_keeps_completed_pages_and_rejects_wrong_receipt(tmp_path):
    from services.source_ingestion.pipeline import SourceEvidenceError

    first, _, _ = bundle(tmp_path / "first", SPECS[0], count=2)
    second, _, _ = bundle(tmp_path / "second", SPECS[0], count=4)
    save, store, repo, queue = _receipt_stack(tmp_path, first)
    initial_rows = first.pull().records
    original = save(initial_rows)
    next_rows = second.pull().records
    overlap = save(next_rows[1:3])
    assert overlap.storage_refs["summary"]["reused_record_count"] == 1
    assert overlap.storage_refs["summary"]["new_normalized_row_count"] == 1
    save(next_rows[3:])
    store.reload()
    replay = save(next_rows)
    assert replay.storage_refs["summary"]["reused_record_count"] == 4
    assert replay.storage_refs["summary"]["new_normalized_row_count"] == 0
    summaries = repo.list_source_records()
    assert len(summaries) == 2
    assert [r.metadata["collector_market_bundle"]["row_count"] for r in summaries] == [2, 2]
    assert len(replay.evidence_refs["evidence_bundle_ids"]) == 2
    assert len(replay.storage_refs["normalized_refs"]) == 3
    assert queue.count() == 0
    store.upsert_receipt(replace(original, evidence_refs={"evidence_bundle_ids": ["wrong-bundle"]}))
    with pytest.raises(SourceEvidenceError, match="completed bundle receipt"):
        save(next_rows)
    # Restoring the receipt cannot authorize an absent normalized partition.
    store.upsert_receipt(original)
    Path(original.storage_refs["normalized_refs"][0]["uri"]).unlink()
    store.reload()
    with pytest.raises(SourceEvidenceError, match="missing the normalized partition|missing or invalid"):
        save(initial_rows)


@pytest.mark.parametrize("days", [200, 450])
def test_taiex_digest_receipt_replay(tmp_path, days):
    from services.source_ingestion.pipeline import SourceEvidenceError
    from services.source_ingestion.scheduler import RECEIPT_LINE_BUDGET_BYTES
    from services.source_ingestion.tests.test_collector_index_row_event_time import adapter, make

    dataset = "tw_index_daily"
    rows = [(f"index-{i}", (date(2026, 12, 29) - timedelta(days=i)).isoformat(), "2026-12-30T07:00:00Z")
            for i in range(days)]
    source = replace(adapter(tmp_path / "raw", dataset, [make(dataset, rows)]), max_records=500)
    save, store, repo, _ = _receipt_stack(tmp_path, source)
    records = source.pull().records
    assert len(records) == days
    original = save(records)
    if days == 450:
        # Pre-change journal rows used delivery order, here descending.
        from services.source_ingestion.pipeline import _collector_evidence_id, _collector_market_group
        ids = [_collector_evidence_id(_collector_market_group(r)) for r in records]
        assert set(ids) == {bundle.evidence_bundle_id for bundle in repo.list_bundles()}
        original = store.upsert_receipt(replace(original, evidence_refs={
            "evidence_bundle_ids": ids, "evidence_bundle_id": ids[-1]}))
    store.reload()
    receipt = store.get_receipt(original.ingest_run_id)
    proof = receipt.evidence_refs
    assert "evidence_bundle_ids" not in proof and proof["evidence_bundle_id_count"] == days
    assert len(proof["evidence_bundle_ids_sha256"]) == 64
    before = {p: p.stat().st_size for p in (tmp_path / "store").rglob("*.jsonl")}
    for batch in (records, records[7:9]):
        summary = save(batch).storage_refs["summary"]
        assert (summary["new_normalized_row_count"], summary["reused_record_count"]) == (0, len(batch))
        store.reload()
    assert len(repo.list_source_records()) == days
    assert before == {p: p.stat().st_size for p in (tmp_path / "store").rglob("*.jsonl")}
    if days == 200:
        # One extra date. The scheduler can omit all reused file refs as
        # well as the list of IDs. The new date must remain verifiable.
        extended = rows + [("index-new", "2026-12-30", "2026-12-30T07:00:00Z")]
        mixed = replace(adapter(tmp_path / "mixed", dataset, [make(dataset, extended)]), max_records=500)
        batch = mixed.pull().records
        added = save(batch)
        assert added.storage_refs["summary"]["new_normalized_row_count"] == 1
        assert added.storage_refs["unlisted_ref_count"] > 0
        assert added.evidence_refs["evidence_bundle_id_count"] == days + 1
        store.reload()
        for page in (batch, batch[-1:]):
            summary = save(page).storage_refs["summary"]
            assert (summary["new_normalized_row_count"], summary["reused_record_count"]) == (0, len(page))
        assert len(repo.list_source_records()) == days + 1
        for key in ("evidence_bundle_ids_sha256", "collector_written_ids_sha256"):
            store.upsert_receipt(replace(added, evidence_refs={**added.evidence_refs, key: "0" * 64}))
            with pytest.raises(SourceEvidenceError, match="completed bundle receipt"):
                save(batch[-1:])
        store.upsert_receipt(added)
    largest = max(len(line) for line in store.path.read_bytes().splitlines(keepends=True)
                  if json.loads(line)["record_type"] == "ingest_receipt")
    assert largest <= RECEIPT_LINE_BUDGET_BYTES
    assert len(before) == 2 * days
    print("TAIEX_DIGEST", days, len(before), sum(before.values()), largest)
    for bad in ({"evidence_bundle_id_count": days - 1}, {"evidence_bundle_ids_sha256": "0" * 64},
                {"evidence_bundle_id": "wrong-bundle"}):
        store.upsert_receipt(replace(receipt, evidence_refs={**proof, **bad}))
        store.reload()
        with pytest.raises(SourceEvidenceError, match="completed bundle receipt"):
            save(records[7:9])


@pytest.mark.parametrize("both_survive", [False, True])
def test_partial_replay_after_producing_receipt_expires(tmp_path, both_survive):
    from services.source_ingestion.pipeline import SourceEvidenceError

    first, _, _ = bundle(tmp_path / "first", SPECS[0], count=1)
    second, _, _ = bundle(tmp_path / "second", SPECS[0], count=2)
    save, store, _, _ = _receipt_stack(tmp_path, first)
    a, b = first.pull().records, second.pull().records[1:]
    original = save(a + b)
    assert len(original.storage_refs["normalized_refs"]) == 1
    replay = save(a)
    assert len(replay.evidence_refs["evidence_bundle_ids"]) == 1
    if both_survive:
        save(b)
    # Make only the original older than the retention window and unpin it.
    old = datetime.now(timezone.utc) - timedelta(days=32)
    store.upsert_run(replace(store.get_run(original.ingest_run_id), started_at=old))
    store.upsert_receipt(replace(original, created_at=old.isoformat()))
    assert store.enforce_retention()["expired_rows"] > 0
    store.reload()
    assert store.get_receipt(original.ingest_run_id) is None
    assert save(a).storage_refs["summary"]["reused_record_count"] == 1
    if both_survive:
        assert save(a + b).storage_refs["summary"]["reused_record_count"] == 2
    else:
        with pytest.raises(SourceEvidenceError, match="completed bundle receipt"):
            save(b)


def test_breadth_scheduled_proof_and_mixed_receipt_replay(tmp_path):
    from services.source_ingestion.tests.test_collector_bundle_connector import _mi_adapter, _MiReplay, _BREADTH
    from services.source_ingestion.scheduler import RECEIPT_LINE_BUDGET_BYTES

    daily = "2026-12-30"
    history = [(datetime(2012, 1, 2) + timedelta(days=i)).date().isoformat() for i in range(200)]
    adapter = _mi_adapter(tmp_path / "store", _MiReplay([*history, daily], daily=[daily]))
    save, journal, repo, queue = _receipt_stack(tmp_path, adapter)
    records = adapter.pull().records
    assert len(records) == 257
    receipt = save(records)
    assert receipt.status == "completed" and receipt.normalized_count == 257
    assert receipt.storage_refs["summary"]["skipped_index_rows"] == 200 * 56
    assert len(repo.list_source_records()) == 202 and queue.count() == 0
    for summary in repo.list_source_records():
        meta = summary.metadata
        if meta["trade_date"] != daily:
            assert meta["dataset"] == _BREADTH and "raw_uri" not in meta
            assert meta["source_uri"] == next(r.content_ref for r in records if r.metadata["trade_date"] == meta["trade_date"])
            assert meta["available_time"] == meta["trade_date"] + "T06:30:00Z"
            assert Path(meta["normalized_partition_refs"][0]["uri"]).parent.name == _BREADTH
    journal.reload()
    saved = journal.get_receipt(receipt.ingest_run_id)
    assert saved.storage_refs["summary"]["skipped_index_rows"] == 11200
    assert max(map(len, (tmp_path / "schedule.jsonl").read_bytes().splitlines())) <= RECEIPT_LINE_BUDGET_BYTES
    again = save(tuple(r for r in records if r.metadata["trade_date"] == daily))
    assert again.storage_refs["summary"]["reused_record_count"] == 57
    replay = save(records[:1])
    assert replay.storage_refs["keyed_receipts"][0]["status"] == "unchanged"
    assert replay.storage_refs["summary"]["skipped_index_rows"] == 56
    assert len(repo.list_source_records()) == 202


def test_scheduled_breadth_ack_uses_committed_keyed_boundary(steady_stack, monkeypatch):
    from services.source_ingestion import controller_worker as cw
    from services.source_ingestion.daily_bars_store import keyed_dataset_store
    from services.source_ingestion.tests.test_collector_bundle_connector import _MiReplay, _BREADTH, _MI
    from services.source_ingestion.tests.test_scheduled_connector import _intake_config

    http, module, _ = steady_stack
    runtime = module.runtime
    root = runtime.market_data_storage_writer.root
    day = "2012-01-02"
    # steady_stack fixes the status clock at 2026-11-10 03:00 UTC.
    transport = _MiReplay([day], start=datetime(2026, 11, 10, 2, tzinfo=timezone.utc))
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: transport)
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(root))
    assert http.post("/api/source-ingest/connectors", json=_intake_config(_MI)).status_code == 201
    assert http.put(f"/api/source-ingest/connectors/{_MI}/schedule",
                    json={"enabled": True, "interval_seconds": 86400}).status_code == 200

    def tick():
        result = cw.run_schedule_tick(api_url="http://source-ingest.test:8097", max_concurrency=1,
                                      exclusive_connector_ids=[_MI], force_connector_ids=[_MI],
                                      controller_token=runtime.controller_token)
        assert result["summary"]["total_failed"] == 0, result["failed"]
        return result["ran"][0]["receipt"]

    receipt = tick()
    assert receipt["normalized_count"] == 1
    assert receipt["storage_refs"]["summary"]["skipped_index_rows"] == 56
    assert runtime.store.get_watermark(_MI).value.endswith("#backfill-" + day)
    store = keyed_dataset_store(root, _BREADTH)
    assert store.verify_partition(day)["verified"]
    assert tick()["normalized_count"] == 0
    assert len(runtime.evidence_repository.list_source_records()) == 1
    assert not any((root / folder).exists() for folder in ("raw", "normalized", "features"))
