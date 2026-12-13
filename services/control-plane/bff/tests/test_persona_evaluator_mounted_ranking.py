import importlib.util
from pathlib import Path

import pytest
import sys

@pytest.fixture(autouse=True)
def owner_sql(monkeypatch):
    from services.rankings.test_store import _FakeConnection, _fake_psycopg
    monkeypatch.setattr(_FakeConnection, "rows", {})
    monkeypatch.setattr(_FakeConnection, "statements", [])
    monkeypatch.setitem(sys.modules, "psycopg", _fake_psycopg())
from services.control_plane.bff import test_bff_promotion_review_governance as g


@pytest.mark.parametrize(('owner_state', 'action', 'target'), [('paper_owner', 'freeze_persona', 'frozen'), ('live_owner', 'retire_persona', 'retired')])
def test_mounted_ranking_drives_lifecycle_proposal(owner_state, action, target, tmp_path):
    spec = importlib.util.spec_from_file_location('review_evaluator', Path.cwd() / 'services/persona-evaluator-agent/persona_evaluator_agent.py')
    pea = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pea)
    with g._isolated_client() as (client, store, commands):
        pid = 'persona-us-equity'
        store._data['personas'][pid]['lifecycle_state'] = owner_state
        response = client.get('/bff/management/quarterly-ranking', headers=g.OPERATOR_HEADERS, params={'quarter': '2026-Q1', 'page_size': 200})
        assert response.status_code == 200, response.text
        payload = response.json()
        ranked = next(i for i in payload['data']['items'] if i['persona_id'] == pid)
        proposals = []
        def fetch(url, data=None, **kwargs):
            if 'quarterly-ranking' in url:
                return payload
            if '/structured' in url:
                inputs, _ = pea.collect_evidence('http://bff', '2026-Q1', {}, lambda *a, **k: payload)
                selected = next(i for i in inputs if i['persona_id'] == pid)
                return {'data': {'output': {'structured_data': {'recommendations': [{
                    'persona_id': pid, 'action_id': action, 'rationale': 'Provider requests freeze on cited risk evidence.',
                    'evidence_ref_ids': selected['evidence_ref_ids'],
                }]}}}}
            if '/api/governance/approvals' in url:
                proposals.append(data)
                return {**data, '_http_status': 201}
            raise AssertionError(url)
        outcome = pea.run_once(store=pea.Store(tmp_path / 'agent.json'), bff_url='http://bff', bff_headers={},
            adapter_url='http://adapter', adapter_token='test', governance_url='http://gov', governance_token='test',
            tenant=g._PM12_ELIGIBLE_TENANT_ID, actor='evaluator', fetch=fetch, now=lambda: 1770000000.0)
        assert outcome['created'] == 1, outcome
        subject = proposals[0]['subject']
        assert (subject['from_state'], subject['to_state']) == (owner_state, target)


def test_mounted_state_change_invalidates_snapshot_and_preserves_reuse_and_idempotency(tmp_path):
    spec = importlib.util.spec_from_file_location('review_evaluator', Path.cwd() / 'services/persona-evaluator-agent/persona_evaluator_agent.py')
    pea = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pea)
    with g._isolated_client() as (client, store, commands):
        pid = 'persona-us-equity'
        payloads, asks, proposals = [], [], []

        def fetch(url, data=None, **kwargs):
            if 'quarterly-ranking' in url:
                response = client.get('/bff/management/quarterly-ranking', headers=g.OPERATOR_HEADERS, params={'quarter': '2026-Q1', 'page_size': 200})
                assert response.status_code == 200, response.text
                payloads.append(response.json())
                return payloads[-1]
            if '/structured' in url:
                asks.append(data)
                inputs, _ = pea.collect_evidence('http://bff', '2026-Q1', {}, lambda *a, **k: payloads[-1])
                selected = next(i for i in inputs if i['persona_id'] == pid)
                return {'data': {'output': {'structured_data': {'recommendations': [{
                    'persona_id': pid, 'action_id': 'retire_persona', 'rationale': 'Provider requests retirement.',
                    'evidence_ref_ids': selected['evidence_ref_ids'],
                }]}}}}
            if '/api/governance/approvals' in url:
                proposals.append(data)
                return {**data, '_http_status': 201}
            raise AssertionError(url)

        agent_store_path = tmp_path / 'agent.json'
        args = dict(
            store=pea.Store(agent_store_path), bff_url='http://bff', bff_headers={},
            adapter_url='http://adapter', adapter_token='test', governance_url='http://gov',
            governance_token='test', tenant=g._PM12_ELIGIBLE_TENANT_ID, actor='evaluator',
            fetch=fetch, now=lambda: 1770000000.0,
        )

        # 1. First run in paper_owner: retire_persona is invalid for paper_owner -> 0 proposals
        store._data['personas'][pid]['lifecycle_state'] = 'paper_owner'
        first = pea.run_once(**args)
        assert first['reused'] is False
        assert first['created'] == 0
        assert len(asks) == 1
        assert len(proposals) == 0

        # 2. Unchanged input: same paper_owner state -> reuse without calling provider again
        repeat = pea.run_once(**args)
        assert repeat['reused'] is True
        assert repeat['ranking_snapshot_id'] == first['ranking_snapshot_id']
        assert len(asks) == 1

        # 3. State change to live_owner: snapshot changes, provider called again, retire_persona creates 1 proposal
        store._data['personas'][pid]['lifecycle_state'] = 'live_owner'
        second = pea.run_once(**args)
        assert second['ranking_snapshot_id'] != first['ranking_snapshot_id']
        assert second['reused'] is False
        assert len(asks) == 2
        assert second['created'] == 1
        assert len(proposals) == 1
        assert proposals[0]['subject'] == {'persona_id': pid, 'from_state': 'live_owner', 'to_state': 'retired'}

        # 4. Restart / pending-request idempotency: restart evaluator with new Store on same path
        restarted_args = dict(args, store=pea.Store(agent_store_path))
        third = pea.run_once(**restarted_args)
        assert third['reused'] is True
        assert third['created'] == 0
        assert len(proposals) == 1


def test_hosted_shape_three_trading_personas_persist_and_project(monkeypatch, tmp_path):
    """EVALUATOR-LEDGER-RANKING-ADMISSION-20261201 AC1/AC4: the real quarterly-ranking rows the BFF emits for the
    three hosted trading personas (ledger-ranked, runtime monitoring missing) flow through one run_once and the
    existing recommendations projection returns exactly what was persisted."""
    from services.control_plane.bff.tests import test_cockpit_trading_overview as hosted
    from services.control_plane.bff.pm12 import evaluator_results
    spec = importlib.util.spec_from_file_location('hosted_evaluator', Path.cwd() / 'services/persona-evaluator-agent/persona_evaluator_agent.py')
    pea = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pea)
    client = hosted._build_client(monkeypatch, hosted._build_hosted_dev_store(include_post_close_mark_failure=True, include_fill_rate_obs=True))
    quarter = '2026-Q4'
    ranking = client.get('/bff/management/quarterly-ranking', headers=hosted.OPERATOR_HEADERS, params={'quarter': quarter, 'page_size': 200})
    assert ranking.status_code == 200, ranking.text
    payload = ranking.json()
    rows = payload['data']['items']
    expected_ids = {hosted.HENGYUE['persona_id'], hosted.CHENGCHUAN['persona_id'], hosted.QINGHE['persona_id']}
    assert {r['persona_id'] for r in rows} == expected_ids and [r['rank'] for r in rows] == [1, 2, 3]
    assert all(r['eligible'] is True and r['evidence_refs'] for r in rows)
    # The cockpit fixture store does not wire the evidence_refs/knowledge_evidence read ports, so the route reports
    # those two surfaces unavailable; the evaluator's global surface rule is unchanged and tested separately, so
    # only those two fixture-wiring gaps are marked available here. Rows, refs and snapshot id stay as emitted.
    for name in ('evidence_refs', 'knowledge_evidence'):
        payload['meta']['surfaces'][name] = {**payload['meta']['surfaces'][name], 'status': 'ok'}
    state = pea.Store(tmp_path / 'agent.json')
    def fetch(url, data=None, **kwargs):
        if 'quarterly-ranking' in url:
            return payload
        if '/structured' in url:
            raise OSError('rationale writer offline; fixed mapping must still persist')
        if '/api/governance/approvals' in url:
            return {**data, '_http_status': 201}
        raise AssertionError(url)
    now = 1796000000.0  # 2026-11-30 UTC, quarter 2026-Q4
    assert pea.quarter_of(pea.datetime.fromtimestamp(now, pea.timezone.utc)) == quarter
    outcome = pea.run_once(store=state, bff_url='http://bff', bff_headers={}, adapter_url='http://adapter',
        adapter_token='t', governance_url='http://gov', governance_token='t', tenant=hosted.TENANT_ID,
        actor='evaluator', fetch=fetch, now=lambda: now)
    assert outcome['status'] == 'ok' and outcome['skipped_rows'] == [], outcome
    saved = state.load()['results'][f"{quarter}|{outcome['ranking_snapshot_id']}"]
    assert saved['items'], 'three ledger-ranked personas must produce persisted advice'
    assert {r['persona_id'] for r in saved['items']} <= expected_ids
    assert set(saved['paper_persona_ids']) == expected_ids
    monkeypatch.setattr(evaluator_results, 'saved_evaluator_result', lambda *a, **k: saved)
    projected = client.get('/bff/management/quarterly-ranking/recommendations', headers=hosted.OPERATOR_HEADERS,
                           params={'quarter': quarter, 'page_size': 50})
    assert projected.status_code == 200, projected.text
    data = projected.json()['data']
    assert data['summary']['recommendation_count'] == len(saved['items']) == len(data['items'])
    assert {(i['persona_id'], i['action_id'], i['ranking_snapshot_id']) for i in data['items']} == {
        (r['persona_id'], r['action_id'], r['ranking_snapshot_id']) for r in saved['items']}
