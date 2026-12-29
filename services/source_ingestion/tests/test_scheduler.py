"""Tests for autonomous and bounded ingestion scheduler, schedule admission, and operator stop preservation."""

from __future__ import annotations

import fcntl
import gc
import importlib
import json
import os
import sys
import tempfile
import weakref
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.source_ingestion.tests.test_ingest_run import ReleasableDelivery


def _read_headers(tenant: str = "tenant-dev") -> dict[str, str]:
    from services.runtime_auth_inbound import encode_jwt_hs256

    token = encode_jwt_hs256(
        {"sub": "test-scheduler", "roles": ["operator"], "tenant_id": tenant, "exp": int(__import__("time").time()) + 600},
        secret=os.environ["PANTHEON_RUNTIME_JWT_SECRET"],
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def client():
    tempdir = tempfile.mkdtemp(prefix="source_ingest_sched_test_")
    env_backup = {
        "SOURCE_INGEST_DATA_DIR": os.environ.get("SOURCE_INGEST_DATA_DIR"),
        "SOURCE_INGEST_MAX_RECORDS": os.environ.get("SOURCE_INGEST_MAX_RECORDS"),
        "SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY": os.environ.get("SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY"),
        "SOURCE_INGEST_FRONTIER_MAX_ATTEMPTS": os.environ.get("SOURCE_INGEST_FRONTIER_MAX_ATTEMPTS"),
        "SOURCE_INGEST_FRONTIER_BACKOFF_SECONDS": os.environ.get("SOURCE_INGEST_FRONTIER_BACKOFF_SECONDS"),
        "PANTHEON_RUNTIME_JWT_SECRET": os.environ.get("PANTHEON_RUNTIME_JWT_SECRET"),
    }
    os.environ["SOURCE_INGEST_DATA_DIR"] = tempdir
    os.environ["SOURCE_INGEST_MAX_RECORDS"] = "20"
    os.environ["SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY"] = "1"
    os.environ["SOURCE_INGEST_FRONTIER_MAX_ATTEMPTS"] = "2"
    os.environ["SOURCE_INGEST_FRONTIER_BACKOFF_SECONDS"] = "300"
    os.environ["PANTHEON_RUNTIME_JWT_SECRET"] = "source-test-secret"

    sys.modules.pop("services.source_ingestion.main", None)
    module = importlib.import_module("services.source_ingestion.main")
    module = importlib.reload(module)

    from services.source_ingestion.controller_state import ControllerState, ControllerStateStore

    state = ControllerState(
        controller_id="ctrl-test-scheduler",
        controller_name="test-controller",
        environment="test",
        tenant_id="tenant-dev",
        deployment={},
    )
    ControllerStateStore(module.runtime.CONTROLLER_STATE_PATH).save(state)

    try:
        yield TestClient(module.app, headers=_read_headers()), Path(tempdir), module
    finally:
        for key, value in env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_run_scheduled_exclusive_fails_closed_when_schedule_disabled(client) -> None:
    test_client, _, module = client
    conn_id = "conn-exclusive-disabled"
    headers = {"Authorization": f"Bearer {module.runtime.controller_token}"}

    # Configure connector
    configured = test_client.post(
        "/api/source-ingest/connectors",
        headers=headers,
        json={
            "connector": {
                "connector_id": conn_id,
                "source_type": "market",
                "provider": "Test provider",
                "license_scope": "internal",
                "metadata": {
                    "persona_source_reconciliation": {
                        "managed_by": "persona_source_provisioning_reconciler",
                    },
                },
            },
            "fetch": {"mode": "static_records", "records": []},
        },
    )
    assert configured.status_code == 201, configured.text

    # Set schedule to disabled
    sched_resp = test_client.put(
        f"/api/source-ingest/connectors/{conn_id}/schedule",
        headers=headers,
        json={"interval_seconds": 86400, "enabled": False},
    )
    assert sched_resp.status_code == 200, sched_resp.text
    assert sched_resp.json()["schedule"]["enabled"] is False

    # Exclusive trigger must fail closed reporting that the schedule is disabled
    run_resp = test_client.post(
        "/api/source-ingest/run-scheduled",
        headers=headers,
        json={"force_connector_ids": [conn_id], "exclusive_connector_ids": [conn_id]},
    )
    assert run_resp.status_code == 200, run_resp.text
    body = run_resp.json()
    assert body["summary"]["total_ran"] == 0
    assert body["summary"]["total_failed"] == 1
    assert len(body["failed"]) == 1
    assert body["failed"][0]["connector_id"] == conn_id
    assert "exclusively selected connector schedule is disabled" in body["failed"][0]["error"]


def test_operator_stop_preservation_blocks_schedule_enable(client) -> None:
    """Acceptance 1: explicit operator stops are preserved and cannot be overridden by schedule enable."""
    test_client, _, _ = client
    conn_id = "conn-operator-stopped"

    configured = test_client.post(
        "/api/source-ingest/connectors",
        json={
            "connector": {
                "connector_id": conn_id,
                "source_type": "market",
                "provider": "Test provider",
                "license_scope": "internal",
            },
            "fetch": {"mode": "static_records", "records": []},
        },
    )
    assert configured.status_code == 201

    # Initially configure schedule as enabled
    init_sched = test_client.put(
        f"/api/source-ingest/connectors/{conn_id}/schedule",
        json={"interval_seconds": 60, "enabled": True},
    )
    assert init_sched.status_code == 200

    # Operator sets status to disabled via lifecycle
    lifecycle_resp = test_client.put(
        f"/api/source-ingest/connectors/{conn_id}/lifecycle",
        json={
            "status": "disabled",
            "reason": "operator emergency stop for risk review",
            "actor_id": "operator-gate",
        },
    )
    assert lifecycle_resp.status_code == 200
    assert lifecycle_resp.json()["connector"]["status"] == "disabled"

    # Attempting to enable schedule on operator-stopped connector fails closed with 400
    sched_put = test_client.put(
        f"/api/source-ingest/connectors/{conn_id}/schedule",
        json={"interval_seconds": 60, "enabled": True},
    )
    assert sched_put.status_code == 400
    assert "explicit operator stop is active" in sched_put.json()["detail"]

    # Triggering run-scheduled reports disabled by explicit operator stop
    run_resp = test_client.post(
        "/api/source-ingest/run-scheduled",
        json={"exclusive_connector_ids": [conn_id]},
    )
    assert run_resp.status_code == 200
    failed = run_resp.json()["failed"]
    assert len(failed) == 1
    assert "disabled by explicit operator stop" in failed[0]["error"]


def _failing_scheduler(tmp_path, max_attempts=1):
    from services.foundation import DeadLetterQueue
    from services.source_ingestion.connectors.base import SourceConnector
    from services.source_ingestion.ingest_manager import IngestManager
    from services.source_ingestion.scheduler import IngestionScheduler, JsonlIngestScheduleStore
    manager = IngestManager()
    manager.register_connector(SourceConnector(connector_id='repeat-poller', source_type='macro',
                                               provider='test', license_scope='internal'))
    store = JsonlIngestScheduleStore(tmp_path / 'ingest_schedule.jsonl')
    dlq = DeadLetterQueue(tmp_path / 'source_ingest_dlq.jsonl')
    dlq.load_from_spill()
    return IngestionScheduler(manager=manager, store=store, dead_letter_queue=dlq, max_attempts=max_attempts)


@pytest.fixture
def delivery_lock(tmp_path):
    """The delivery owns a real exclusive lock until acknowledged or dropped."""
    path = tmp_path / "delivery.lock"

    def acquire():
        handle = path.open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise RuntimeError("store_busy") from None
        return handle

    enabled = gc.isenabled()
    gc.disable()
    try:
        yield acquire
    finally:
        if enabled:
            gc.enable()


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("failure", ["validate", "process", "acknowledge"])
@pytest.mark.parametrize("recover", [True, False])
def test_collector_delivery_retry(tmp_path, delivery_lock, failure, recover, explicit):
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.connectors.collector_bundle import CollectorDelivery
    from services.source_ingestion.scheduler import IngestBatch, SourceWatermark

    scheduler = _failing_scheduler(tmp_path, max_attempts=3)
    initial = SourceWatermark("repeat-poller", "macro", "start", "2026-12-22T00:00:00Z")
    scheduler.store.update_watermark(initial)
    attempts, acknowledgements = [], []
    releases, retained, errors = [], [], []

    class TracedDelivery(ReleasableDelivery):
        def validate(self, records):
            try:
                super().validate(records)
            except Exception as exc:
                errors.append((exc, exc.__traceback__))
                raise

    records = (SourceRecord("row", "repeat-poller", "macro", "title", "ref"),)

    def fetch(cursor):
        lock = delivery_lock()
        attempts.append(cursor)
        attempt = len(attempts)
        fail = not recover or attempt == 1

        def acknowledge():
            if fail and failure == "acknowledge":
                raise OSError("acknowledgement failed")
            acknowledgements.append(attempt)
            lock.close()

        rows = () if fail and failure == "process" else records
        expected = () if fail and failure == "validate" else rows
        if explicit:
            def release():
                releases.append(attempt)
                lock.close()

            delivery = TracedDelivery(expected, acknowledge, release)
            retained.append(delivery)
        else:
            delivery = CollectorDelivery(expected, acknowledge)
            weakref.finalize(delivery, lock.close)
        return IngestBatch(records=rows, next_watermark="next", collector_delivery=delivery)

    result = scheduler.run_once(connector_id="repeat-poller", trace_id="retry", fetch_batch=fetch)
    assert attempts == ["start"] * (2 if recover else 3), result.run.events[-1].message
    delivery_lock().close()
    if explicit:
        assert releases == ([1] if recover else [1, 2, 3])
        assert len(retained) == len(attempts)
        if failure == "validate":
            assert len(errors) == len(releases)
            for exc, tb in errors:
                assert "coverage mismatch" in str(exc)
                assert tb.tb_frame.f_locals["self"] in retained
    if recover:
        assert result.run.status.value == "completed"
        assert acknowledgements == [2]
        assert scheduler.store.get_watermark("repeat-poller").value == "next"
        assert not result.dlq_entries and result.typed_failure is None
    else:
        assert result.run.status.value == "failed"
        assert not acknowledgements and result.collector_delivery is None
        assert result.watermark == scheduler.store.get_watermark("repeat-poller") == initial
        entry, = result.dlq_entries
        assert entry.event.payload["attempts"] == 3
        assert entry.reason == result.run.events[-1].message == {
            "validate": "collector delivery record coverage mismatch",
            "process": "scheduled ingest returned zero rows without explicit no-new-data marker",
            "acknowledge": "acknowledgement failed",
        }[failure]
        assert result.typed_failure["code"] == (
            "network_transport_failure" if failure == "acknowledge" else "source_evidence_rejected"
        )


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("mode", ["immediate", "deferred", "derived", "rejected", "watermark_error"])
def test_collector_delivery_ownership(tmp_path, delivery_lock, monkeypatch, mode, explicit):
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.connectors.collector_bundle import CollectorDelivery
    from services.source_ingestion.scheduler import IngestBatch

    scheduler = _failing_scheduler(tmp_path, max_attempts=2)
    acknowledgements, releases, retained = [], [], []

    def fetch(cursor):
        lock = delivery_lock()

        def acknowledge():
            acknowledgements.append(cursor)
            lock.close()

        records = (SourceRecord("row", "repeat-poller", "macro", "title", "ref",
                                status="rejected" if mode == "rejected" else "normalized"),)
        derived = ()
        if mode == "derived":
            derived = (SourceRecord("derived", "repeat-poller", "market", "series", "ref",
                                    metadata={"dataset": "tw_macro_series"}),)
        if explicit:
            def release():
                releases.append(cursor)
                lock.close()

            delivery = ReleasableDelivery(derived + records, acknowledge, release)
            retained.append(delivery)
        else:
            delivery = CollectorDelivery(derived + records, acknowledge)
            weakref.finalize(delivery, lock.close)
        return IngestBatch(records=records, derived_records=derived, next_watermark="next",
                           collector_delivery=delivery)

    def run():
        return scheduler.run_once(connector_id="repeat-poller", trace_id="ownership",
                                  fetch_batch=fetch, defer_commit=mode == "deferred")

    if mode == "watermark_error":
        def fail_write(_):
            raise OSError("watermark unavailable")

        monkeypatch.setattr(scheduler.store, "update_watermark", fail_write)
        with pytest.raises(OSError, match="watermark unavailable"):
            run()
        assert acknowledgements == [None]
        assert scheduler.store.get_watermark("repeat-poller") is None
    else:
        result = run()
        watermark = scheduler.store.get_watermark("repeat-poller")
        if mode == "rejected":
            assert result.run.status.value == "rejected"
            assert result.typed_failure["code"] == "all_records_rejected"
            assert not acknowledgements and result.collector_delivery is None and watermark is None
        else:
            assert result.run.status.value == "completed"
            if mode == "immediate":
                assert watermark.value == "next"
            else:
                assert not acknowledgements and watermark is None
                with pytest.raises(RuntimeError, match="store_busy"):
                    delivery_lock()
                result.collector_delivery.acknowledge()
            assert acknowledgements == [None]
    delivery_lock().close()
    assert releases == ([None] if explicit and mode == "rejected" else [])


@pytest.mark.parametrize("failure", ["connector", "derived", "persist", "result"])
def test_deferred_delivery_released_before_result_transfer(tmp_path, monkeypatch, failure):
    from services.source_ingestion import scheduler as module
    from services.source_ingestion.connectors.base import SourceRecord

    scheduler = _failing_scheduler(tmp_path)
    events = []
    connector_id = "other" if failure == "connector" else "repeat-poller"
    records = (SourceRecord("row", connector_id, "macro", "title", "ref"),)
    derived = ()
    if failure == "derived":
        derived = (SourceRecord("derived", connector_id, "market", "series", "ref",
                                metadata={"dataset": "wrong"}),)
    delivery = ReleasableDelivery(derived + records, lambda: events.append("ack"), lambda: events.append("release"))
    batch = module.IngestBatch(records=records, derived_records=derived, collector_delivery=delivery,
                               next_watermark="next")

    def run():
        return scheduler.run_once(connector_id="repeat-poller", trace_id="deferred",
                                  fetch_batch=lambda cursor: batch, defer_commit=True)

    if failure in {"connector", "derived"}:
        result = run()
        assert result.run.status.value == "failed" and result.collector_delivery is None
        assert result.dlq_entries and result.watermark is None
    else:
        upsert = scheduler.store.upsert_run

        def persist(run):
            if run.status.value == "completed":
                raise OSError("persist")
            return upsert(run)

        def fail_result(**kwargs):
            raise OSError("result")

        if failure == "persist":
            monkeypatch.setattr(scheduler.store, "upsert_run", persist)
        else:
            monkeypatch.setattr(module, "ScheduledIngestResult", fail_result)
        with pytest.raises(OSError, match=failure):
            run()
    assert events == ["release"]
    assert scheduler.store.get_watermark("repeat-poller") is None


def _fail_repeat(scheduler, error='parse blocked', frontier='frontier-one'):
    def fail(_):
        raise ValueError(error)
    return scheduler.run_once(connector_id='repeat-poller', fetch_batch=fail, trace_id='repeat-test',
                              frontier_id=frontier, failure_cadence_seconds=86400, failure_backoff_seconds=60)


def test_same_failure_deduplicates_across_frontiers_restart_and_preserves_spill(tmp_path):
    scheduler = _failing_scheduler(tmp_path)
    first = _fail_repeat(scheduler)
    path = tmp_path / 'source_ingest_dlq.jsonl'
    original_bytes = path.read_bytes()
    for i in range(12):
        scheduler = _failing_scheduler(tmp_path)  # real stores/queue reload each time
        result = _fail_repeat(scheduler, frontier=f'frontier-{i}')
        assert result.dlq_entries[0].entry_id == first.dlq_entries[0].entry_id
        assert not result.audit_actions
        state = scheduler.store.failure_repeat_state('repeat-poller')
        assert state['count'] == i + 2
        assert state['backoff_seconds'] == min(86400, 60 * 2 ** (i + 1))
        assert state['last_seen_at'] and state['next_retry_at']
    assert path.read_bytes() == original_bytes
    assert len(path.read_text().splitlines()) == 1
    assert scheduler.store.failure_repeat_path.stat().st_size < 512


def test_changed_error_watermark_and_resolved_entry_write_new_dead_letters(tmp_path):
    from dataclasses import replace
    from services.foundation import DeadLetterStatus
    from services.source_ingestion.scheduler import SourceWatermark
    scheduler = _failing_scheduler(tmp_path)
    _fail_repeat(scheduler)
    _fail_repeat(scheduler, error='different error')
    # Returning to an older unresolved error must still deduplicate it.
    _fail_repeat(scheduler)
    assert len(scheduler.dead_letter_queue.entries()) == 2
    scheduler.store.update_watermark(SourceWatermark('repeat-poller', 'macro', 'moved', '2026-12-05T00:00:00Z'))
    assert scheduler.store.failure_retry_at('repeat-poller') is None
    _fail_repeat(scheduler)
    assert len(scheduler.dead_letter_queue.entries()) == 3
    entry = scheduler.dead_letter_queue.entries()[-1]
    scheduler.dead_letter_queue.replace_entry(replace(entry, status=DeadLetterStatus.REPLAYED))
    _fail_repeat(scheduler)
    assert len(scheduler.dead_letter_queue.entries()) == 4


def test_failure_repeat_state_is_count_byte_and_age_bounded_and_clears_on_success(tmp_path, monkeypatch):
    from services.source_ingestion import scheduler as sched
    store = _failing_scheduler(tmp_path).store
    monkeypatch.setattr(store, 'FAILURE_REPEAT_MAX_CONNECTORS', 3)
    monkeypatch.setattr(sched, '_utc_now', lambda: '2026-12-05T00:00:00Z')
    for i in range(5):
        state = store.note_failure_repeat(str(i), None, 'x' * 100000, cadence_seconds=30, backoff_seconds=60)
        assert state['backoff_seconds'] == 30
    assert len(json.loads(store.failure_repeat_path.read_text())) == 3
    monkeypatch.setattr(sched, '_utc_now', lambda: '2027-01-05T00:00:00Z')
    store.note_failure_repeat('new', None, 'new', cadence_seconds=30, backoff_seconds=60)
    assert len(json.loads(store.failure_repeat_path.read_text())) == 1
    store.clear_failure_repeat('new')
    assert json.loads(store.failure_repeat_path.read_text()) == {}


def test_scheduler_success_clears_repeat_state(tmp_path):
    from services.source_ingestion.scheduler import IngestBatch
    scheduler = _failing_scheduler(tmp_path)
    _fail_repeat(scheduler)
    result = scheduler.run_once(connector_id='repeat-poller', trace_id='success',
                                fetch_batch=lambda _: IngestBatch(empty_ok=True, empty_reason='verified_no_data'))
    assert result.run.status.value == 'completed'
    assert scheduler.store.failure_repeat_state('repeat-poller') == {}


def test_scheduled_repeat_cooldown_survives_terminal_frontier_and_health_recovers(client, monkeypatch):
    from services.source_ingestion.scheduler import JsonlIngestScheduleStore
    c, root, module = client
    cid = 'repeat-cadence-source'
    fetch = {'mode': 'static_records', 'fail_until_attempt': 100,
             'failure_reason': 'same blocked poll', 'records': []}
    configured = c.post('/api/source-ingest/connectors', json={
        'connector': {'connector_id': cid, 'source_type': 'internal_note', 'provider': 'test',
                      'license_scope': 'internal', 'metadata': {'tenant_id': 'tenant-dev'}},
        'fetch': fetch})
    assert configured.status_code == 201, configured.text
    assert c.put(f'/api/source-ingest/connectors/{cid}/schedule',
                 json={'interval_seconds': 86400, 'enabled': True}).status_code == 200
    first = c.post('/api/source-ingest/run-scheduled').json()
    assert first['summary']['total_failed'] == 1, first
    frontier_id = first['failed'][0]['frontier']['frontier_id']
    original_spill = module.runtime.DLQ_STORE_PATH.read_bytes()
    state = module.runtime.store.failure_repeat_state(cid)
    assert state['backoff_seconds'] == 300
    assert module.runtime._connector_freshness_summary(cid)['is_due'] is False
    assert JsonlIngestScheduleStore(module.runtime.SCHEDULE_STORE_PATH).failure_repeat_state(cid) == state
    # Even a forced/exclusive controller sweep cannot bypass the durable cooldown.
    immediate = c.post('/api/source-ingest/run-scheduled', json={'exclusive_connector_ids': [cid]}).json()
    assert immediate['summary']['total_failed'] == immediate['summary']['total_ran'] == 0, immediate
    assert module.runtime.DLQ_STORE_PATH.read_bytes() == original_spill
    # An explicit frontier replay still works; repeating it exhausts the first
    # frontier, but a new scheduled frontier shares the same repeat state/DLQ.
    failed_again = c.post(f'/api/source-ingest/frontier/{frontier_id}/replay').json()
    assert failed_again['run']['status'] == 'failed', failed_again
    assert module.runtime.store.failure_repeat_state(cid)['backoff_seconds'] == 600
    assert module.runtime.store.get_frontier(frontier_id).status == 'failed'
    monkeypatch.setattr(module.runtime.store, 'failure_retry_at_from_snapshot', lambda *_: None)
    next_frontier = c.post('/api/source-ingest/run-scheduled').json()
    assert next_frontier['summary']['total_failed'] == 1, next_frontier
    assert next_frontier['failed'][0]['frontier']['frontier_id'] != frontier_id
    assert module.runtime.store.failure_repeat_state(cid)['backoff_seconds'] == 1200
    assert module.runtime.DLQ_STORE_PATH.read_bytes() == original_spill
    # Recover the successor frontier: its successful retry settles the original
    # entry, then clears repeat state and consecutive health failures.
    fetch.update(fail_until_attempt=0, records=[{'source_id': 'recovered', 'title': 'recovered',
                                               'content_ref': 'memory://repeat/recovered'}])
    assert c.post('/api/source-ingest/connectors', json={
        'connector': {'connector_id': cid, 'source_type': 'internal_note', 'provider': 'test',
                      'license_scope': 'internal', 'metadata': {'tenant_id': 'tenant-dev'}},
        'fetch': fetch}).status_code == 201
    successor_id = next_frontier['failed'][0]['frontier']['frontier_id']
    recovered = c.post(f'/api/source-ingest/frontier/{successor_id}/replay').json()
    assert recovered['run']['status'] == 'completed', recovered
    assert module.runtime.store.failure_repeat_state(cid) == {}
    assert module.runtime.source_health_store.get(cid).metadata['failure_count'] == 0
    assert not module.runtime.dead_letter_queue.pending_entries()


def test_readonly_hosted_probe_checks_catchup_24h_and_duplicate_growth(tmp_path):
    import hashlib
    import subprocess
    from datetime import datetime, timedelta, timezone
    evidence = Path(__file__).resolve().parents[3] / 'docs/deployment/evidence/COLLECTOR-NONMARKET-EMPTY-PARTIAL-RECOVERY-CONTRACT-20261204/evidence.json'
    program = json.loads(evidence.read_text())['hosted_probe']['python']
    now = datetime.now(timezone.utc).replace(microsecond=0)
    switch = now - timedelta(days=1, minutes=5)
    iso = lambda d: d.isoformat().replace('+00:00', 'Z')
    switch_at = iso(switch)
    newest = iso(switch + timedelta(seconds=10)) + '#newest-complete'
    cid = 'dbnomics-fixture'
    def write(name, rows):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    write('connector_config.jsonl', [{'record_type': 'connector_config', 'payload': {
        'connector': {'connector_id': cid, 'metadata': {'definition_id': 'collector-macro-dbnomics'}}, 'fetch': {}}}])
    write('ingest_schedule.jsonl', [
        {'record_type': 'source_watermark', 'payload': {'connector_id': cid, 'value': newest}},
        {'record_type': 'ingest_receipt', 'payload': {'connector_id': cid, 'ingest_run_id': 'recovered',
          'status': 'completed', 'watermark': newest, 'finished_at': iso(switch + timedelta(seconds=100))}},
    ])
    write('source_health.jsonl', [{'source_id': cid, 'metadata': {'failure_count': 0}}])
    write('source_ingest_dlq.jsonl', [])
    write(f'market_data_store/normalized/collector_macro_series/date={switch_at[:10]}/ingest-recovered.jsonl',
          [{'connector_id': cid, 'metadata': {'available_time': iso(switch + timedelta(seconds=10))}}])
    env = {**os.environ, 'SOURCE_INGEST_DATA_DIR': str(tmp_path)}
    for var in ('SOURCE_INGEST_CONNECTOR_STORE_PATH', 'SOURCE_INGEST_STORE_PATH', 'SOURCE_INGEST_HEALTH_STORE_PATH',
                'SOURCE_INGEST_DLQ_PATH', 'SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT'):
        env.pop(var, None)
    def call(phase, *args):
        return subprocess.run([sys.executable, '-c', program, '--phase', phase, '--switch-at', switch_at, *args],
                              env=env, text=True, capture_output=True, timeout=10)
    def contents():
        return {str(p.relative_to(tmp_path)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in tmp_path.rglob('*') if p.is_file()}
    before = contents()
    baseline = call('baseline', '--expected-newest', newest)
    assert baseline.returncode == 0, baseline.stderr
    for phase in ('catchup', '24h'):
        checked = call(phase, '--baseline-json', baseline.stdout)
        assert checked.returncode == 0, checked.stderr
        assert json.loads(checked.stdout)['catchup_seconds_from_switch'] == 100
    assert contents() == before  # probe creates/rewrites no product file
    duplicates = [{'entry_id': str(i), 'rejected_at': iso(switch + timedelta(seconds=5)), 'status': 'pending',
                   'reason': 'same error', 'event': {'event_type': 'source_ingestion.scheduled_run_failed',
                                                  'payload': {'connector_id': 'another-source', 'watermark': None}}}
                  for i in range(2)]
    write('source_ingest_dlq.jsonl', duplicates)
    assert call('24h', '--baseline-json', baseline.stdout).returncode != 0


@pytest.mark.parametrize("rollover", [False, True, "clean-successor"], ids=["same-frontier", "frontier-rollover", "clean-successor"])
@pytest.mark.parametrize("sweep_after_reload", [False, True], ids=["normal-closeout", "crash-sweep"])
def test_actual_frontier_failure_closeout(tmp_path, rollover, sweep_after_reload):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from services.foundation import DeadLetterQueue
    from services.source_ingestion import IngestManager
    from services.source_ingestion.connectors import SourceEvidenceError, SourceRecord
    from services.source_ingestion.pipeline import IngestPipelineService
    from services.source_ingestion.scheduler import IngestBatch, IngestionScheduler, JsonlIngestScheduleStore
    from services.source_ingestion.tests.test_bounded_ingestion import _connector

    connector_id = "fixture-frontier"
    manager = IngestManager()
    manager.register_connector(_connector(connector_id))
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    scheduler = IngestionScheduler(manager=manager, store=store, dead_letter_queue=queue, max_attempts=1)
    audit = []
    pipeline = IngestPipelineService(SimpleNamespace(
        store=store, dead_letter_queue=queue, scheduler=scheduler, _append_audit_actions=audit.extend,
    ))

    def fail(_watermark):
        raise SourceEvidenceError("same fixture data error")

    def succeed(_watermark):
        return IngestBatch(records=[SourceRecord(
            source_id="src-fixture-recovered-1", connector_id=connector_id,
            source_type="internal_note", title="Recovered fixture",
            content_ref="memory://fixture/source/1",
        )], next_watermark="2026-07-14T10:00:00Z")

    def attempt(frontier, fetch):
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        claimed = store.claim_frontier(frontier.frontier_id, now=future)
        result = scheduler.run_once(
            connector_id=connector_id, frontier_id=claimed.frontier_id,
            trace_id=f"trace-{claimed.frontier_id}", fetch_batch=fetch,
        )
        if result.run.status.value == "failed":
            updated = store.fail_frontier(
                claimed.frontier_id, error="same fixture data error", backoff_seconds=60,
                ingest_run_id=result.run.ingest_run_id,
            )
        else:
            updated = store.complete_frontier(claimed.frontier_id, ingest_run_id=result.run.ingest_run_id)
            if not sweep_after_reload:
                pipeline.resolve_pending_dlq_for_recovery(
                    frontier_id=claimed.frontier_id, connector_id=connector_id,
                    recovery_ingest_run_id=result.run.ingest_run_id,
                )
        return result, updated

    origin = store.enqueue_frontier(connector_id=connector_id)
    failed_run, retry = attempt(origin, fail)
    assert failed_run.run.status.value == "failed"
    original_entry = failed_run.dlq_entries[0].entry_id
    recovery_frontier = retry
    if rollover:
        second_failure, terminal_frontier = attempt(retry, fail)
        assert terminal_frontier.status == "failed"
        assert second_failure.dlq_entries[0].entry_id == original_entry
        replacement = store.enqueue_frontier(connector_id=connector_id)
        assert replacement.frontier_id != origin.frontier_id
        recovery_frontier = replacement
        if rollover is True:
            third_failure, recovery_frontier = attempt(replacement, fail)
            assert third_failure.dlq_entries[0].entry_id == original_entry

    original_spill = (tmp_path / "dlq.jsonl").read_bytes()
    recovered, completed = attempt(recovery_frontier, succeed)
    assert recovered.run.status.value == "completed"
    assert completed.status == "done"
    if sweep_after_reload:
        assert queue.pending_entries()
        # Real journal/queue replay: the successful watermark has advanced and
        # repeat state has been cleared; neither can serve as recovery evidence.
        store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
        queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
        queue.load_from_spill()
        pipeline = IngestPipelineService(SimpleNamespace(
            store=store, dead_letter_queue=queue, scheduler=scheduler, _append_audit_actions=audit.extend,
        ))
    sweep_resolutions = pipeline.resolve_pending_dlq_for_completed_frontiers()
    assert len(sweep_resolutions) == int(sweep_after_reload), {
        "frontiers": [f.to_dict() for f in store.list_frontier()],
        "runs": [r.to_dict() for r in store.list_runs()],
        "dlq": [e.to_dict() for e in queue.entries()],
    }
    pending = [(entry.entry_id, entry.event.payload["frontier_id"])
               for entry in queue.pending_entries(tag_filter="retry_exhausted")]
    assert not pending
    assert not pipeline.resolve_pending_dlq_for_completed_frontiers()
    assert (tmp_path / "dlq.jsonl").read_bytes().startswith(original_spill)
    assert len(audit) == 1
    assert audit[0].metadata["failed_frontier_id"] == origin.frontier_id
    assert audit[0].metadata["frontier_id"] == completed.frontier_id
    durable = DeadLetterQueue(tmp_path / "dlq.jsonl")
    durable.load_from_spill()
    assert len(durable.entries()) == 1
    assert not durable.pending_entries()


@pytest.mark.parametrize("isolation", ["connector", "watermark", "null-versus-empty", "older-success", "legacy-claim", "legacy-failure"])
def test_successor_dlq_resolution_keeps_unrelated_failures_pending(tmp_path, isolation):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from dataclasses import replace
    from services.source_ingestion.connectors.base import SourceConnector
    from services.source_ingestion.pipeline import IngestPipelineService
    from services.source_ingestion.scheduler import CrawlFrontierItem, IngestBatch, SourceWatermark

    scheduler = _failing_scheduler(tmp_path)
    store, queue = scheduler.store, scheduler.dead_letter_queue
    cid = 'repeat-poller'
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    original = store.enqueue_frontier(connector_id=cid, max_attempts=1)
    store.claim_frontier(original.frontier_id, now=future)
    failed = _fail_repeat(scheduler, frontier=original.frontier_id)
    store.fail_frontier(original.frontier_id, error='parse blocked', backoff_seconds=60,
                        ingest_run_id=failed.run.ingest_run_id)
    if isolation == 'legacy-failure':
        # Pre-upgrade rows have no failure-side correlation, even if a later
        # claim captures exactly the same watermark. Keep their bytes intact.
        event = replace(failed.dlq_entries[0].event, payload={
            key: value for key, value in failed.dlq_entries[0].event.payload.items()
            if key != 'starting_watermark_hash'})
        queue.replace_entry(replace(failed.dlq_entries[0], event=event))
    original_spill = (tmp_path / 'source_ingest_dlq.jsonl').read_bytes()
    if isolation == 'connector':
        cid = 'different-poller'
        scheduler.manager.register_connector(SourceConnector(
            connector_id=cid, source_type='macro', provider='test', license_scope='internal'))
    elif isolation in {'watermark', 'null-versus-empty'}:
        store.update_watermark(SourceWatermark(cid, 'macro', 'moved' if isolation == 'watermark' else '', future))
    successor = store.enqueue_frontier(connector_id=cid)
    store.claim_frontier(successor.frontier_id, now=future)
    recovered = scheduler.run_once(connector_id=cid, trace_id='successor', frontier_id=successor.frontier_id,
                                   fetch_batch=lambda _: IngestBatch(empty_ok=True, empty_reason='verified_no_data'))
    completed = store.complete_frontier(successor.frontier_id, ingest_run_id=recovered.run.ingest_run_id)
    if isolation == 'older-success':
        # A completed poll at the same watermark, but before this failure,
        # must not make the compensation sweep erase the newer incident.
        older = datetime.now(timezone.utc) - timedelta(days=2)
        store.upsert_run(replace(recovered.run, started_at=older, finished_at=older))
    elif isolation == 'legacy-claim':
        # Missing pre-upgrade claim context must never mean a null watermark.
        legacy = completed.to_dict()
        del legacy['starting_watermark_hash']
        completed = CrawlFrontierItem.from_dict(legacy)
        store._append('crawl_frontier_item', completed.frontier_id, completed.to_dict())
        store._frontier[completed.frontier_id] = completed
    audits = []
    pipeline = IngestPipelineService(SimpleNamespace(
        store=store, dead_letter_queue=queue, scheduler=scheduler, _append_audit_actions=audits.extend))
    assert not pipeline.resolve_pending_dlq_for_recovery(
        frontier_id=completed.frontier_id, connector_id=cid, recovery_ingest_run_id=recovered.run.ingest_run_id)
    assert not pipeline.resolve_pending_dlq_for_completed_frontiers()
    assert [e.entry_id for e in queue.pending_entries()] == [failed.dlq_entries[0].entry_id]
    assert (tmp_path / 'source_ingest_dlq.jsonl').read_bytes() == original_spill
    assert not audits


def test_earlier_success_in_same_second_does_not_resolve_later_failure(tmp_path):
    from dataclasses import replace
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from services.source_ingestion.pipeline import IngestPipelineService
    from services.source_ingestion.scheduler import IngestBatch, JsonlIngestScheduleStore

    scheduler = _failing_scheduler(tmp_path)
    store, queue = scheduler.store, scheduler.dead_letter_queue
    cid = 'repeat-poller'
    earlier = store.enqueue_frontier(connector_id=cid)
    store.claim_frontier(earlier.frontier_id)
    result = scheduler.run_once(connector_id=cid, trace_id='earlier-success', frontier_id=earlier.frontier_id,
                                fetch_batch=lambda _: IngestBatch(empty_ok=True, empty_reason='verified_no_data'))
    store.complete_frontier(earlier.frontier_id, ingest_run_id=result.run.ingest_run_id)
    later = store.enqueue_frontier(connector_id=cid)
    store.claim_frontier(later.frontier_id)
    failed = _fail_repeat(scheduler, frontier=later.frontier_id)
    store.fail_frontier(later.frontier_id, error='parse blocked', backoff_seconds=60,
                        ingest_run_id=failed.run.ingest_run_id)
    # Persist equal timestamps without changing the journal's run-admission
    # order: wall-clock second granularity alone cannot establish recovery.
    stamp = datetime(2026, 12, 5, tzinfo=timezone.utc)
    for run in (result.run, failed.run):
        store.upsert_run(replace(run, started_at=stamp, finished_at=stamp))
    store = JsonlIngestScheduleStore(tmp_path / 'ingest_schedule.jsonl')
    pipeline = IngestPipelineService(SimpleNamespace(store=store, dead_letter_queue=queue, scheduler=scheduler))
    assert not pipeline.resolve_pending_dlq_for_completed_frontiers()
    assert [e.entry_id for e in queue.pending_entries()] == [failed.dlq_entries[0].entry_id]


@pytest.mark.parametrize("with_legacy_store", [False, True])
def test_snapshot_freshness_accepts_explicit_retry_without_store_io(with_legacy_store):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from services.source_ingestion.runtime import SourceIngestionRuntime

    runtime = SourceIngestionRuntime.__new__(SourceIngestionRuntime)
    runtime.DEFAULT_STALE_THRESHOLD_SECONDS = 86400
    runtime.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS = 300
    if with_legacy_store:
        runtime.store = SimpleNamespace()  # existing store contract has no repeat reader
    assert runtime._connector_failure_retry_at('repeat-poller') is None
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    inputs = dict(connector_metadata={}, schedule=SimpleNamespace(enabled=True, interval_seconds=86400),
                  watermark=None, runs=(), receipts=(), now=now)
    ordinary = runtime._connector_freshness_summary_from_snapshot('repeat-poller', **inputs)
    assert ordinary['is_due'] is True
    cooling = runtime._connector_freshness_summary_from_snapshot(
        'repeat-poller', **inputs, failure_retry_at='2026-12-05T00:10:00Z')
    assert cooling['is_due'] is False
    assert cooling['next_due_at'] == '2026-12-05T00:10:00Z'
    assert cooling['seconds_until_due'] == 600
    assert cooling['status'] == ordinary['status']


def test_failure_retry_snapshot_matches_per_connector_read_without_extra_locks(tmp_path, monkeypatch):
    store = _failing_scheduler(tmp_path).store
    state = store.note_failure_repeat('c1', None, 'boom', cadence_seconds=3600, backoff_seconds=60)
    snapshot = store.failure_repeat_snapshot()
    assert store.failure_retry_at_from_snapshot(snapshot, 'c1', None) == state['next_retry_at']
    assert store.failure_retry_at_from_snapshot(snapshot, 'c1', None) == store.failure_retry_at('c1')
    # A moved watermark or unknown connector is not cooling down.
    assert store.failure_retry_at_from_snapshot(snapshot, 'c1', 'moved') is None
    assert store.failure_retry_at_from_snapshot(snapshot, 'other', None) is None
    # The snapshot path never re-enters the store (no lock / watermark read).
    monkeypatch.setattr(store, 'get_watermark', lambda _id: (_ for _ in ()).throw(AssertionError('per-connector read')))
    monkeypatch.setattr(store, 'failure_repeat_state', lambda _id: (_ for _ in ()).throw(AssertionError('per-connector lock')))
    assert store.failure_retry_at_from_snapshot(snapshot, 'c1', None) == state['next_retry_at']
