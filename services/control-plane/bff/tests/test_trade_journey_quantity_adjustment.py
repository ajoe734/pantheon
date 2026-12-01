"""List/detail and release probe checks against verbatim hosted source and BFF bodies."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import runpy
from urllib.parse import parse_qs, urlsplit

import pytest

from services.control_plane.bff import trade_journeys as tj
from services.control_plane.bff.trade_journey_projection_store import TradeJourneyProjectionStore
from services.control_plane.bff.tests.test_trade_journey_readable import Reader, client, LIST, HEADERS

FIXTURE = json.loads((Path(__file__).parent / 'fixtures/trade_journey_quantity_adjustment_tj_e6eb7d82.json').read_text())
SOURCE = FIXTURE['source_and_stages']
BODIES = FIXTURE['bff_bodies']
NOW = datetime(2026, 11, 28, 23, 30, tzinfo=timezone.utc)
FIELDS = ('resized_at_submission', 'resize_reason', 'original_quantity', 'resized_quantity')
ADJUSTMENT = {'requested_quantity': 46.0, 'adjusted_quantity': 45.0, 'reason_code': 'max_single_name_weight'}


def projection(resize=True):
    detail = BODIES['detail']['data']
    events = {e['event_id']: e for e in SOURCE['telemetry_events']}
    stages = deepcopy(SOURCE['journey_stages'])
    for stage in stages:
        if resize:
            metadata = events[stage['source_event_id']]['payload']['metadata']
            stage['contract_fields'].update({k: metadata[k] for k in FIELDS if k in metadata})
        stage['recorded_at'] = stage['occurred_at']
    # Exercise the actual relational read path used by both paged list and detail.
    return TradeJourneyProjectionStore._projection_from_journey(
        object.__new__(TradeJourneyProjectionStore),
        {'journey_id': detail['journey_id'], 'tenant_id': detail['tenant_id'], 'environment': detail['environment'],
         'status': detail['status'], 'first_occurred_at': detail['created_at'], 'last_occurred_at': detail['updated_at'],
         'current_identity_summary': detail['identifiers'], 'projection_revision': detail['revision']},
        stages=stages,
    )


def test_recorded_hosted_shortfall_has_normal_outcome_and_explicit_adjustment_on_list_and_detail():
    p = projection()
    for body in (tj._list_row(p, now=NOW), tj._detail(p, now=NOW)):
        assert body['quantity_adjustment'] == ADJUSTMENT
        assert (body['quantity'], body['filled_quantity']) == (46, 45)
        assert body['outcome'] == BODIES['list_row']['outcome'] == BODIES['detail']['data']['outcome']
    original = tj._detail(projection(False), now=NOW)
    repaired = tj._detail(p, now=NOW)
    assert original['stages'] == repaired['stages']
    assert original['outcome'] == repaired['outcome']


def test_recorded_bff_bodies_reproduce_unexplained_shortfall_before_repair():
    assert BODIES['list_row']['quantity'] == 46 and BODIES['list_row']['filled_quantity'] == 45
    assert 'quantity_adjustment' not in BODIES['list_row']
    assert BODIES['timeline']['data']['items']
    for body in (tj._list_row(projection(False), now=NOW), tj._detail(projection(False), now=NOW)):
        assert body['quantity_adjustment'] == {**ADJUSTMENT, 'reason_code': 'reason_not_recorded'}
        assert body['outcome']['kind'] == 'normal'


@pytest.mark.parametrize('status,filled,expected', [('completed',46,None), ('open',45,None), ('completed_with_variance',45,'reason_not_recorded')])
def test_unresized_order_and_incomplete_fill(status, filled, expected):
    p = projection(False)
    p.snapshot['status'] = status
    for event in p.timeline:
        if event['stage'] == 'fill_management':
            event['fill_quantity'] = filled
    body = tj._list_row(p, now=NOW)
    adjustment = body['quantity_adjustment']
    assert (adjustment or {}).get('reason_code') == expected
    if expected is None:
        assert adjustment is None


def test_routes_return_adjustment_without_per_row_reads():
    reader = Reader([projection()])
    with client(reader) as http:
        listing = http.get(LIST, headers=HEADERS)
        detail = http.get(LIST.split('?')[0] + '/' + SOURCE['journey_id'] + '?tenant_id=tenant-dev&environment=paper', headers=HEADERS)
    assert listing.status_code == detail.status_code == 200
    assert listing.json()['data']['items'][0]['quantity_adjustment'] == ADJUSTMENT
    assert detail.json()['data']['quantity_adjustment'] == ADJUSTMENT
    assert len(reader.calls) == 1


PROBE = runpy.run_path(str(Path(__file__).resolve().parents[4] / 'acceptance/probes/trade-journey-quantity-adjustment'))


def probe_fetch(rows, *, detail=None, next_token=None):
    def fetch(path):
        if '?' in path and path.split('?')[0] == PROBE['BASE']:
            status = parse_qs(urlsplit(path).query)['status'][0]
            return {'data': {'items': [r for r in rows if r.get('status') == status]}, 'page_info': {'next_page_token': next_token}}
        return {'data': detail or rows[0]}
    return fetch


def test_release_probe_fails_for_unexplained_shortfall_and_checks_detail():
    old = BODIES['list_row']
    assert PROBE['check'](probe_fetch([old]))['exit_code'] == 1
    new = {**old, 'quantity_adjustment': ADJUSTMENT}
    assert PROBE['check'](probe_fetch([new]))['exit_code'] == 0
    assert PROBE['check'](probe_fetch([new], detail=old))['exit_code'] == 1


@pytest.mark.parametrize('row', [None, {**BODIES['list_row'], 'filled_quantity':46}, {**BODIES['list_row'], 'persona_is_probe':True}, {**BODIES['list_row'], 'status':'open'}])
def test_release_probe_skips_without_nonprobe_completed_shortfall(row):
    assert PROBE['check'](probe_fetch([row] if row else []))['exit_code'] == 77


def test_release_probe_bounded_pagination_and_auth_errors(capsys, monkeypatch):
    with pytest.raises(ValueError, match='repeated page token'):
        PROBE['check'](probe_fetch([], next_token='again'))
    for key in PROBE['REQUIRED']:
        monkeypatch.setenv(key, 'not-to-be-logged')
    monkeypatch.setitem(PROBE['main'].__globals__, 'request', lambda req: (_ for _ in ()).throw(RuntimeError('http_401')))
    assert PROBE['main']() == 1
    assert 'not-to-be-logged' not in capsys.readouterr().out


@pytest.mark.parametrize('overflow_status', ['completed', 'completed_with_variance'])
def test_release_probe_fails_when_page_bound_is_exceeded(overflow_status):
    calls = []
    def fetch(path):
        calls.append(path)
        status = parse_qs(urlsplit(path).query)['status'][0]
        return {'data': {'items': []}, 'page_info': {'next_page_token': str(len(calls)) if status == overflow_status else None}}
    with pytest.raises(ValueError, match='list page bound exceeded'):
        PROBE['check'](fetch)
    assert len(calls) == (20 if overflow_status == 'completed' else 21)


@pytest.mark.parametrize('explained,expected', [(True, 0), (False, 1)])
def test_release_probe_filters_old_corpus_before_paging(explained, expected):
    cutoff = NOW - timedelta(days=14)
    old = {**BODIES['list_row'], 'created_at': (cutoff - timedelta(days=30)).isoformat(),
           'updated_at': (cutoff - timedelta(seconds=1)).isoformat()}
    rows = [{**old, 'journey_id': f'old-{i}'} for i in range(5001)]
    # Recorded hosted shape: 27 recent rows, four completed and two with variance.
    recent = []
    for status, count in [('completed', 4), ('completed_with_variance', 2), ('open', 21)]:
        for i in range(count):
            recent.append({**old, 'journey_id': f'{status}-{i}', 'status': status,
                           'updated_at': cutoff.isoformat(), 'filled_quantity': 46})
    shortfall = recent[4]  # Variance status must still be checked after an empty first status.
    shortfall['filled_quantity'] = 45
    if explained:
        shortfall['quantity_adjustment'] = ADJUSTMENT
    rows.extend(recent)
    calls = []

    def fetch(path):
        parsed = urlsplit(path)
        query = parse_qs(parsed.query)
        calls.append(path)
        if parsed.path != PROBE['BASE']:
            assert parsed.path.endswith('/' + shortfall['journey_id'])
            return {'data': shortfall}
        assert query['tenant_id'] == ['tenant-dev'] and query['environment'] == ['paper']
        assert query['include_probe'] == ['false'] and query['page_size'] == ['200']
        assert query['from'] == [cutoff.isoformat()]
        assert 'page_token' not in query
        filtered = [r for r in rows if r['updated_at'] >= query['from'][0] and r['status'] == query['status'][0]]
        assert len(filtered) <= 4
        return {'data': {'items': filtered}, 'page_info': {'total': len(filtered), 'next_page_token': None}}

    result = PROBE['check'](fetch, now=NOW)
    assert result['exit_code'] == expected
    assert result['checked'] == [shortfall['journey_id']]
    assert len(calls) == 3  # Two list pages plus a single shortfall detail GET.
    assert [parse_qs(urlsplit(p).query)['status'][0] for p in calls if urlsplit(p).path == PROBE['BASE']] == ['completed', 'completed_with_variance']


def test_release_probe_pagination_resets_per_status_and_accepts_twentieth_page():
    counts = {'completed': 0, 'completed_with_variance': 0}
    cutoff = (NOW - timedelta(days=14)).isoformat()

    def fetch(path):
        query = parse_qs(urlsplit(path).query)
        status = query['status'][0]
        count = counts[status]
        assert query.get('page_token') == ([str(count)] if count else None)
        assert query['from'] == [cutoff]
        counts[status] += 1
        return {'data': {'items': []}, 'page_info': {'next_page_token': str(count + 1) if count < 19 else None}}

    assert PROBE['check'](fetch, now=NOW)['exit_code'] == 77
    assert counts == {'completed': 20, 'completed_with_variance': 20}


@pytest.mark.parametrize('message', ['list page bound exceeded', 'repeated page token'])
def test_release_probe_main_prints_exception_message(message, capsys, monkeypatch):
    for key, value in zip(PROBE['REQUIRED'], ['https://bff.invalid', 'viewer-id', 'viewer-secret']):
        monkeypatch.setenv(key, value)
    monkeypatch.setitem(PROBE['main'].__globals__, 'request', lambda req: {'access_token': 'issued-token'})

    def fail(fetch):
        raise ValueError(message + ' viewer-id viewer-secret Authorization: Bearer issued-token')

    monkeypatch.setitem(PROBE['main'].__globals__, 'check', fail)
    assert PROBE['main']() == 1
    output = capsys.readouterr().out
    assert 'ValueError: ' + message in output
    assert all(value not in output for value in ['viewer-id', 'viewer-secret', 'issued-token'])


def test_release_probe_missing_configuration_skips(capsys, monkeypatch):
    for key in PROBE['REQUIRED']:
        monkeypatch.delenv(key, raising=False)
    assert PROBE['main']() == 77
    assert 'missing required probe configuration' in capsys.readouterr().out
