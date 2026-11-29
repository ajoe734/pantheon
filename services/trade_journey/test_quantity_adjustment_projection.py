"""Recorded hosted resize evidence survives projection without changing accounting."""
from copy import deepcopy
import json
from pathlib import Path

from services.trade_journey.lifecycle_projector import RelationalLifecycleProjector
from services.trade_journey.test_lifecycle_projector import _RecordingRelationalStore

FIXTURE_PATH = Path(__file__).resolve().parents[1] / 'control-plane/bff/tests/fixtures/trade_journey_quantity_adjustment_tj_e6eb7d82.json'
FIXTURE = json.loads(FIXTURE_PATH.read_text())
FIELDS = ('resized_at_submission', 'resize_reason', 'original_quantity', 'resized_quantity')


def test_recorded_hosted_source_projects_all_resize_fields_in_persisted_stages():
    store = _RecordingRelationalStore()
    result = RelationalLifecycleProjector(store, clock=lambda: '2026-11-28T23:30:00Z').project_records(
        FIXTURE['source_and_stages']['telemetry_events'], mode='live',
    )
    assert result.quarantined == 0
    stages = store.mutations[-1].stages
    sources = {e['event_id']: e for e in FIXTURE['source_and_stages']['telemetry_events']}
    resized = []
    for stage in stages:
        metadata = sources[stage.source_event_id]['payload']['metadata']
        if metadata.get('resized_at_submission') is True:
            assert {k: stage.contract_fields[k] for k in FIELDS} == {k: metadata[k] for k in FIELDS}
            resized.append(stage.stage_name)
        else:
            assert not set(FIELDS).intersection(stage.contract_fields)
    assert set(resized) == {'risk_evaluation', 'order_submission', 'broker_acknowledgement', 'fill_management', 'ledger_booking', 'reconciliation'}
    assert len(stages) == len(FIXTURE['source_and_stages']['journey_stages']) == 9


def test_sources_without_resize_metadata_keep_identical_stage_contracts():
    rows = deepcopy(FIXTURE['source_and_stages']['telemetry_events'])
    for row in rows:
        for key in FIELDS:
            row['payload']['metadata'].pop(key, None)
    store = _RecordingRelationalStore()
    RelationalLifecycleProjector(store, clock=lambda: '2026-11-28T23:30:00Z').project_records(rows, mode='live')
    baseline = _RecordingRelationalStore()
    RelationalLifecycleProjector(baseline, clock=lambda: '2026-11-28T23:30:00Z').project_records(FIXTURE['source_and_stages']['telemetry_events'], mode='live')
    for before, after in zip(baseline.mutations[-1].stages, store.mutations[-1].stages):
        assert {k: v for k, v in before.contract_fields.items() if k not in FIELDS} == after.contract_fields
