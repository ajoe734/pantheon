"""Tests for autonomous and bounded ingestion scheduler, schedule admission, and operator stop preservation."""

from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient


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


def _failing_scheduler(tmp_path):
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
    return IngestionScheduler(manager=manager, store=store, dead_letter_queue=dlq, max_attempts=1)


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
    monkeypatch.setattr(module.runtime.store, 'failure_retry_at', lambda _: None)
    next_frontier = c.post('/api/source-ingest/run-scheduled').json()
    assert next_frontier['summary']['total_failed'] == 1, next_frontier
    assert next_frontier['failed'][0]['frontier']['frontier_id'] != frontier_id
    assert module.runtime.store.failure_repeat_state(cid)['backoff_seconds'] == 1200
    assert module.runtime.DLQ_STORE_PATH.read_bytes() == original_spill
    # Recover the original frontier: unchanged resolution mechanism handles the
    # original entry, then clears repeat state and consecutive health failures.
    fetch.update(fail_until_attempt=0, records=[{'source_id': 'recovered', 'title': 'recovered',
                                               'content_ref': 'memory://repeat/recovered'}])
    assert c.post('/api/source-ingest/connectors', json={
        'connector': {'connector_id': cid, 'source_type': 'internal_note', 'provider': 'test',
                      'license_scope': 'internal', 'metadata': {'tenant_id': 'tenant-dev'}},
        'fetch': fetch}).status_code == 201
    recovered = c.post(f'/api/source-ingest/frontier/{frontier_id}/replay').json()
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
