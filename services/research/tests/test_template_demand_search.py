"""Demand -> registered template -> real §10 gate on recorded official TWSE OHLCV."""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import io
import math
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from services.registry.alpha_template import (
    build_alpha_template_registry_payload, evaluate_alpha_template, load_library_templates,
)
from services.registry.factor_rule import evaluate_factor_expression
from services.registry.strategy_artifact import validate_strategy_artifact
from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
from services.research.research_demand import ResearchDemandStore
from services.research.template_demand_search import (
    EVALUATION_MEMORY_INCREMENT_BYTES, RUN_BUDGET, RUN_TIME_BUDGET_SECONDS, SEARCH_COLD_BYTES, TemplateDemandSearch,
    compile_template,
    inputs_available, usable_symbols, market_from_dataset,
)
from services.research.tests.test_research_orchestrator_http_service import _load_service_module
from services.source_ingestion.tests.test_survivorship_attestation import window_store

FIXTURE = Path(__file__).with_name('fixtures') / 'template_demand_tw_bars.json'
BODY = dict(persona_id='persona-template', mandate='TW equity', missing_datasets=[], tried_families=[],
            short_measure='effective_bets', pool_version=0)


pytestmark = pytest.mark.usefixtures("isolated_search_memory")


@pytest.fixture
def fixed_survivorship_day(monkeypatch):
    """Keep the source's daily evidence digest stable across reads of the same window."""
    from services.source_ingestion import survivorship_attestation as source

    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 12)

    monkeypatch.setattr(source, 'date', FixedDate)


@pytest.fixture
def configured_owners(monkeypatch, template_search_memory):
    # Local transport fixtures only; never sent to hosted services.
    for name in ('RESEARCH_PERSONA_SERVICE_TOKEN', 'RESEARCH_REGISTRY_SERVICE_TOKEN'):
        monkeypatch.delenv(name + '_FILE', raising=False)
        monkeypatch.setenv(name, 'local-owner-recording-token')


# The persona owner's recorded hosted shape: no marketScope symbols, one instrument in traits.
HOSTED_PERSONA = {'tenant_id': 'tenant-a', 'persona_id': BODY['persona_id'], 'marketScope': {},
                  'traits': {'instruments': ['0050.TWSE']}}


def _use_recorded_market(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from services.research import governed_market_dataset as gmd
    from services.research.tests.test_governed_market_dataset import store_from_records
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT',
                       str(store_from_records(tmp_path / 'market_data_store', recorded()['records'])))
    monkeypatch.setattr(gmd, '_as_of', lambda now: datetime(2026, 11, 2, tzinfo=timezone.utc))


def recorded():
    return json.loads(FIXTURE.read_text())['dataset']


def governed_view():
    """The recorded bars as the governed dataset presents them: traded_value (close * volume) and the stored
    available_time (08:00Z of the day) are the fixture-store conventions of test_governed_market_dataset."""
    ds = copy.deepcopy(recorded())
    for r in ds['records']:
        r['traded_value'] = r['close'] * r['volume']
        r['available_time'] = r['date'] + 'T08:00:00Z'
    return ds


def attested_view(*, history_days=None):
    """Test-only owner attestation to exercise checks after dataset preflight."""
    ds = governed_view()
    if history_days is not None:
        # Lifecycle tests exercise real gate refusal/receipts with observed short history.
        # The full recording remains in compiler, input parity and numerical integration tests.
        days = sorted({r['date'] for r in ds['records']})[-history_days:]
        ds['records'] = [r for r in ds['records'] if r['date'] in days]
    ds['candidate_pool_market'] = market_from_dataset(ds)
    ds['candidate_pool_market'].update(includes_delisted=True, includes_suspended=True)
    return ds


def _owner_window(sessions, *, flag=True, digest='evidence-one'):
    block = {'attested': flag, 'reasons': [] if flag else ['historical status not collected'],
             'gaps': [] if flag else [{'session': sessions[0], 'reason': 'pre-intake no-close rows missing'}]}
    return {'schema_version': 'survivorship_attestation.v1', 'store': 'daily_bars',
            'includes_delisted': flag, 'includes_suspended': flag, 'evidence_digest': digest,
            'window': {'first': sessions[0], 'last': sessions[-1], 'sessions': len(sessions)},
            'delisted': copy.deepcopy(block), 'suspended': copy.deepcopy(block)}


@pytest.mark.parametrize('flag', [True, False, 1, 'true'])
def test_source_owner_attests_exact_screened_sessions(tmp_path, monkeypatch, flag):
    import services.research.template_demand_search as module
    dataset = governed_view()
    days = sorted({r['date'] for r in dataset['records']})[:3]
    dataset['records'] = [r for r in dataset['records'] if r['date'] in days]
    # A row excluded from the screen cannot enlarge its attestation window.
    dataset['records'].append({**dataset['records'][0], 'date': '2099-01-01', 'available_time': None})
    calls = []
    owner = _owner_window(days, flag=flag)
    def attest(root, sessions, *, symbols=None):
        calls.append((root, sessions))
        assert symbols == sorted({r["instrument"] for r in dataset["records"] if r["available_time"]})
        return owner
    monkeypatch.setattr(module, 'attest_daily_bars_window', attest)
    market = market_from_dataset(dataset, root=tmp_path, project_non_traded=True)
    assert calls == [(tmp_path, days)]
    assert market['trading_sessions'] == days
    assert market['includes_delisted'] is (flag is True)
    assert market['includes_suspended'] is (flag is True)
    assert market['survivorship_attestation']['delisted'] == owner['delisted']
    assert market['survivorship_read']['elapsed_seconds'] >= 0


@pytest.mark.parametrize('changed', ['first', 'last', 'sessions'])
def test_source_owner_true_for_different_window_fails_closed(monkeypatch, changed):
    import services.research.template_demand_search as module
    def attest(root, sessions, *, symbols=None):
        result = _owner_window(sessions)
        result['window'][changed] = 0 if changed == 'sessions' else '2000-01-01'
        return result
    monkeypatch.setattr(module, 'attest_daily_bars_window', attest)
    market = market_from_dataset(governed_view())
    assert market['includes_delisted'] is market['includes_suspended'] is False
    assert 'survivorship_window_mismatch' in market['survivorship_attestation']['delisted']['reasons']


def test_survivorship_memo_binds_every_session_and_current_evidence_digest():
    from services.research.template_demand_search import _validated_survivorship
    days = ['2026-11-23', '2026-11-24', '2026-11-26']
    other = ['2026-11-23', '2026-11-25', '2026-11-26']  # identical endpoints and count
    memo = {}
    attested = _owner_window(days)
    first = _validated_survivorship(attested, days, memo)
    first['includes_delisted'] = False  # caller cannot poison the memo
    assert _validated_survivorship(attested, days, memo)['includes_delisted'] is True
    assert list(memo) == [(tuple(days), 'evidence-one')]
    assert _validated_survivorship(_owner_window(other, flag=False), other, memo)['includes_delisted'] is False
    assert list(memo) == [(tuple(other), 'evidence-one')]
    assert _validated_survivorship(_owner_window(days, flag=False, digest='evidence-two'), days, memo)[
        'includes_delisted'] is False
    assert list(memo) == [(tuple(days), 'evidence-two')]
    # Even a false response with an unchanged digest cannot reuse an old true.
    _validated_survivorship(attested, days, memo)
    assert _validated_survivorship(_owner_window(days, flag=False), days, memo)['includes_delisted'] is False


def test_owner_gaps_reach_one_bounded_search_refusal_before_any_trial(tmp_path, monkeypatch):
    import services.research.template_demand_search as module
    search, _, demand, _ = setup_search(tmp_path, templates=entries('qlib_alpha158:KMID', 'qlib_alpha158:KLEN'))
    dataset = governed_view()
    search.context_loader = lambda d: {'dataset': dataset, 'universe': ['2330.TW', '0050.TW'],
                                       'templates': entries()}
    calls = []
    def attest(root, sessions, *, symbols=None):
        calls.append(list(sessions))
        result = _owner_window(sessions, flag=False)
        # Ensure refusal bounds survive full-window gap arrays.
        result['delisted']['gaps'] *= 800
        return result
    monkeypatch.setattr(module, 'attest_daily_bars_window', attest)
    result = search.run(demand)['discovery']['template_search']
    assert len(calls) == 1
    assert result['templates_attempted'] == 0 and result['attempts'] == {}
    assert not (tmp_path / 'trials.json').exists()
    assert 'historical status not collected' in result['reason']
    assert 'pre-intake no-close rows missing' in result['reason']
    assert len(result['reason']) <= module.SURVIVORSHIP_REFUSAL_MAX_CHARS == 2048
    assert result['survivorship']['window'] == _owner_window(calls[0])['window']
    assert result['survivorship']['includes_delisted'] is False


def test_attested_owner_read_is_shared_by_multiple_template_gate_attempts(tmp_path, monkeypatch):
    import services.research.template_demand_search as module
    from services.research.alpha_replication import admission
    search, _, demand, context = setup_search(tmp_path, templates=entries('qlib_alpha158:KMID', 'qlib_alpha158:KLEN'))
    assert len(context['templates']) == 2
    context['dataset'].pop('candidate_pool_market')
    calls, gates = [], []
    def attest(root, sessions, *, symbols=None):
        calls.append(list(sessions))
        return _owner_window(sessions)
    def evaluate(**kwargs):
        gates.append(kwargs['dataset']['candidate_pool_market'])
        return SimpleNamespace(passed=False, admission_status=SimpleNamespace(value='rejected'),
                               to_dict=lambda: {'reason': 'test_numeric_gate'})
    monkeypatch.setattr(module, 'attest_daily_bars_window', attest)
    monkeypatch.setattr(module, 'process_rss_bytes', lambda *args: 1)
    monkeypatch.setattr(module, 'container_memory_limit_bytes', lambda *args: 2 * 1024**3)
    monkeypatch.setattr(admission, 'evaluate_template_candidate', evaluate)
    result = search.run(demand)['discovery']['template_search']
    assert len(calls) == 1 and result['templates_attempted'] == len(gates) == 2
    assert all(gate is gates[0] for gate in gates)
    assert gates[0]['includes_delisted'] is gates[0]['includes_suspended'] is True
    assert result['survivorship']['evidence_digest'] == 'evidence-one'


@pytest.mark.usefixtures('fixed_survivorship_day')
def test_second_demand_reuses_source_memo_with_one_owner_call_per_search(tmp_path, window_store, monkeypatch):
    import pyarrow.parquet as pq
    import services.research.template_demand_search as module
    search, store, first, context = setup_search(tmp_path)
    days = ['2026-10-12', '2026-10-13', '2026-10-14']
    dataset = governed_view()
    dataset.pop('candidate_pool_market', None)
    dataset['records'] = [{**dataset['records'][0], 'date': day,
                           'available_time': day + 'T08:00:00Z'} for day in days]
    context['dataset'] = dataset
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(window_store))
    owner, calls = module.attest_daily_bars_window, []
    def read(root, sessions, **kwargs):
        calls.append((root, list(sessions)))
        return owner(root, sessions, **kwargs)
    monkeypatch.setattr(module, 'attest_daily_bars_window', read)
    cold = search.run(first)['discovery']['template_search']
    def refuse_parquet(*args, **kwargs):
        raise AssertionError('second demand must use the source evidence memo')
    monkeypatch.setattr(pq, 'ParquetFile', refuse_parquet)
    monkeypatch.setattr(pq, 'read_table', refuse_parquet)
    second = store.open('tenant-a', {**BODY, 'persona_id': 'persona-second'})
    warm = search.run(second)['discovery']['template_search']
    assert calls == [(window_store, days), (window_store, days)]
    for receipt in (cold, warm):
        assert receipt['survivorship']['includes_delisted'] is True
        assert receipt['survivorship']['includes_suspended'] is True
    assert cold['survivorship']['evidence_digest'] == warm['survivorship']['evidence_digest']


def test_owner_exception_and_missing_digest_preserve_fail_closed_diagnostics(monkeypatch):
    import services.research.template_demand_search as module
    def broken(*args, **kwargs):
        raise OSError('unavailable')
    monkeypatch.setattr(module, 'attest_daily_bars_window', broken)
    market = market_from_dataset(governed_view())
    assert market['includes_delisted'] is market['includes_suspended'] is False
    assert market['survivorship_attestation']['delisted']['reasons'] == ['survivorship_read_error:OSError']
    monkeypatch.setattr(module, 'attest_daily_bars_window',
                        lambda root, sessions, **kwargs: _owner_window(sessions, flag=False, digest=None))
    market = market_from_dataset(governed_view())
    assert market['includes_delisted'] is market['includes_suspended'] is False
    block = market['survivorship_attestation']['delisted']
    assert 'historical status not collected' in block['reasons'] and block['gaps']


def test_owner_timeout_discards_late_true_and_bounds_outstanding_reads(monkeypatch):
    import services.research.template_demand_search as module
    entered, release = threading.Event(), threading.Event()
    calls = []
    def slow(root, sessions, **kwargs):
        calls.append(list(sessions))
        entered.set()
        assert release.wait(5)
        return _owner_window(sessions)
    monkeypatch.setattr(module, 'attest_daily_bars_window', slow)
    try:
        market = market_from_dataset(governed_view(), timeout_seconds=0.01)
        assert entered.is_set()
        again = market_from_dataset(governed_view(), timeout_seconds=0.01)
        assert len(calls) == 1
        for value in (market, again):
            assert value['includes_delisted'] is value['includes_suspended'] is False
            assert value['survivorship_attestation']['delisted']['reasons'] == (
                ['survivorship_read_timeout'] if value is market else ['survivorship_read_busy'])
            assert value['survivorship_read']['slot_busy'] is (value is again)
    finally:
        release.set()
        for worker in threading.enumerate():
            if worker.name == 'discovery-survivorship-read':
                worker.join(5)
                assert not worker.is_alive()
    assert market['includes_delisted'] is False  # no late publication
    fresh = market_from_dataset(governed_view(), timeout_seconds=1)
    assert fresh['includes_delisted'] is True and len(calls) == 2


def test_busy_slot_is_typed_and_fast_and_normal_read_is_attested(monkeypatch):
    import services.research.template_demand_search as module
    monkeypatch.setattr(module, 'attest_daily_bars_window', lambda root, sessions, **kw: _owner_window(sessions))
    assert module._SURVIVORSHIP_READ_SLOT.acquire(blocking=False)
    try:
        busy = market_from_dataset(governed_view(), timeout_seconds=30)
    finally:
        module._SURVIVORSHIP_READ_SLOT.release()
    assert busy['survivorship_attestation']['delisted']['reasons'] == ['survivorship_read_busy']
    assert busy['survivorship_read']['slot_busy'] is True
    assert busy['survivorship_read']['elapsed_seconds'] < 5
    assert 'survivorship_read_busy' in module._survivorship_refusal(busy)
    assert module._survivorship_refusal(busy).startswith('template_search_unavailable:survivorship_unattested:')
    ok = market_from_dataset(governed_view(), timeout_seconds=30)
    assert ok['survivorship_read']['slot_busy'] is False
    assert ok['includes_delisted'] is True


def test_consumer_imports_only_the_public_survivorship_reader():
    import ast
    paths = [Path(__file__).parents[1] / 'template_demand_search.py',
             Path(__file__).parents[1] / 'alpha_replication/card_production_wiring.py']
    imports = []
    for path in paths:
        source = path.read_text()
        assert '/api/source-ingest/candidate-pool-market' not in source
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and (node.module or '').startswith('services.source_ingestion'):
                imports.extend(alias.name for alias in node.names)
    assert imports.count('attest_daily_bars_window') == 1
    assert not {'_capture', '_suspension_captures', '_read_closed_days'} & set(imports)


def entries(*ids):
    result = []
    for t in load_library_templates():
        if ids and t['template_id'] not in ids:
            continue
        rid, payload = build_alpha_template_registry_payload(t)
        result.append({'entry': {'registry_id': rid, 'artifact_type': 'alpha_template', 'owner_tenant': '__builtin__',
                                 'checksum': payload.checksum, 'metadata': payload.metadata}})
    return result


def setup_search(tmp_path, *, templates=None, family_budget=500, run_budget=RUN_BUDGET, gate=None,
                 memory_limit_bytes=2 * 1024**3, now=None):
    store = ResearchDemandStore(tmp_path / 'demands.json', now=now)
    demand = store.open('tenant-a', BODY)
    gate = gate or SharedReplicationGate(trial_counter_path=tmp_path / 'trials.json',
                                         backtest_run_store=SharedBacktestRunStore(tmp_path / 'runs.json'))
    context = {'dataset': attested_view(history_days=120), 'universe': ['2330.TW', '0050.TW'],
               'templates': templates if templates is not None else entries('qlib_alpha158:KMID')}
    search = TemplateDemandSearch(store=store, gate=gate, context_loader=lambda d: context,
                                  lock_path=tmp_path / 'search.lock', family_budget=family_budget,
                                  run_budget=run_budget, memory_limit_bytes=memory_limit_bytes,
                                  cgroup_memory_max_path=tmp_path / 'no-cgroup-memory.max')
    return search, store, demand, context


def test_fixture_is_exactly_derived_from_recorded_ohlcv_without_synthetic_bars():
    fx = json.loads(FIXTURE.read_text())
    source = Path(fx['provenance']['source_fixture'])
    assert hashlib.sha256(source.read_bytes()).hexdigest() == fx['provenance']['source_fixture_sha256']
    expected = []
    for recording in json.loads(source.read_text())['provenance']['recordings']:
        if 'STOCK_DAY' not in recording['url']:
            continue
        symbol = recording['url'].split('stockNo=')[1]
        if symbol not in ('2330', '0050'):
            continue
        assert recording['url'].startswith('https://www.twse.com.tw/')
        for row in recording['rows']:
            if any(row[i] in ('', '--') for i in (1, 3, 4, 5, 6)):
                continue
            year, month, day = map(int, row[0].split('/'))
            date = f'{year+1911:04}-{month:02}-{day:02}'
            o, h, l, c, v = [float(row[i].replace(',', '')) for i in (3, 4, 5, 6, 1)]
            if symbol == '0050' and date < '2025-06-18':
                o, h, l, c, v = o/4, h/4, l/4, c/4, v*4
            expected.append(dict(instrument=symbol+'.TW', date=date, open=o, high=h, low=l, close=c, volume=v))
    assert recorded()['records'] == sorted(expected, key=lambda r: (r['instrument'], r['date']))
    assert len(expected) == 1361


def test_compiler_preserves_every_registered_time_series_signal_on_recorded_inputs():
    dataset = recorded()
    rows = [r for r in dataset['records'] if r['instrument'] == '2330.TW']
    env = {k: [r[k] for r in rows] for k in ('open', 'high', 'low', 'close', 'volume')}
    compiled = 0
    for view in entries():
        template = view['entry']['metadata']['alpha_template']
        if template['scope'] != 'time_series' or not inputs_available(template, ['2330'], dataset):
            continue
        original = copy.deepcopy(template)
        artifact = compile_template(template, universe=['2330'], demand={'tenant_id': 't', 'demand_id': 'rd-1'},
                                    source_ref='registry:'+view['entry']['registry_id'], dataset=dataset)
        validate_strategy_artifact(artifact)
        assert template == original
        resolved = {i['name']: env[i['field']] for i in template['inputs']}
        expected = evaluate_alpha_template(template, resolved)
        actual = evaluate_factor_expression(artifact['strategy_logic']['signal'], resolved, artifact['parameters'])
        assert actual == pytest.approx(expected, rel=1e-12, abs=1e-12), template['template_id']
        compiled += 1
    assert compiled > 100


def test_missing_universe_fields_and_vwap_are_excluded_without_imputation(tmp_path):
    search, store, demand, context = setup_search(tmp_path)
    t = context['templates'][0]['entry']['metadata']['alpha_template']
    assert not inputs_available(t, ['9999'], context['dataset'])
    missing = copy.deepcopy(context['dataset'])
    del next(r for r in missing['records'] if r['instrument'] == '2330.TW')['open']
    assert not inputs_available(t, ['2330'], missing)
    t = copy.deepcopy(t)
    t['inputs'][0]['field'] = 'vwap'
    assert not inputs_available(t, ['2330'], context['dataset'])
    context['universe'] = ['2330']  # the boundary under test is 2330 alone: its missing field excludes the template
    context['dataset'] = missing
    result = search.run(demand)['discovery']['template_search']
    assert result['attempts'] == {} and result['excluded'][0]['reason'] == 'template_inputs_missing'
    assert not (tmp_path / 'trials.json').exists()


def test_exhausted_family_is_tried_on_demand_and_persists_across_restart(tmp_path):
    search, store, demand, context = setup_search(tmp_path, family_budget=1)
    family = 'template:qlib_alpha158:kbar'
    # Resolve the exact registered library name, never an unrelated family.
    template = context['templates'][0]['entry']['metadata']['alpha_template']
    family = f"template:{template['origin']['library']}:{template['family']}"
    search.gate.record_family_trial(family)
    result = search.run(demand)
    assert family in result['tried_families']
    assert not result['discovery']['template_search']['attempts']
    fresh = SharedReplicationGate(trial_counter_path=tmp_path / 'trials.json')
    assert fresh.get_family_total_trial_count(family) == 1
    assert result['status'] == 'open'


def test_template_receipts_survive_external_discovery_updates_and_are_tenant_scoped(tmp_path):
    search, store, demand, _ = setup_search(tmp_path)
    store.record_template_search('tenant-a', demand['demand_id'], {'attempts': {'a': {'status': 'admitted'}}},
                                 tried_families=['template:kbar'])
    store.record_discovery('tenant-a', demand['demand_id'], {'run_at': '2026-11-13T00:00:00Z', 'actions': []})
    row = store.list('tenant-a')[0]
    assert row['discovery']['template_search']['attempts']['a']['status'] == 'admitted'
    assert row['tried_families'] == ['template:kbar']
    with pytest.raises(ValueError, match='not found'):
        store.record_template_search('other-tenant', demand['demand_id'], {})


def test_unconfigured_authority_fails_closed_without_gate_or_market_fallback(tmp_path):
    search, store, demand, context = setup_search(tmp_path)
    context['dataset'] = {}
    result = search.run(demand)
    assert 'governed_market_data_missing' in result['discovery']['template_search']['reason']
    assert not result['discovery']['template_search']['attempts']
    assert not (tmp_path / 'runs.json').exists()


@pytest.mark.parametrize('field,value,reason', [('owner_tenant', 'tenant-other', 'template_tenant_mismatch'),
                                              ('checksum', 'sha256:' + '0'*64, 'template_checksum_mismatch')])
def test_registry_binding_mismatch_cannot_consume_a_trial(tmp_path, field, value, reason):
    search, store, demand, context = setup_search(tmp_path)
    context['templates'][0]['entry'][field] = value
    row = search.run(demand)
    result = row['discovery']['template_search']
    assert not result['attempts'] and result['excluded'][0]['reason'] == reason
    assert result['reason'] == 'template_search_unavailable:template_integrity_mismatch:1'
    assert result['excluded_by_reason'] == {reason: 1}
    assert not (tmp_path / 'trials.json').exists()


@pytest.mark.parametrize('run_budget', [1, RUN_BUDGET])
def test_passing_candidates_are_durable_linked_untested_and_each_family_is_counted(tmp_path, run_budget):
    """A gate double isolates receipt handling; real numerical admission is tested below."""
    class Gate:
        def __init__(self):
            self.counts = {}
        def get_family_total_trial_count(self, family):
            return self.counts.get(family, 0)
        def record_family_trial(self, family):
            self.counts[family] = self.counts.get(family, 0) + 1
        def evaluate_candidate(self, request):
            family = request.research_handoff['family_id']
            self.record_family_trial(family)
            return SimpleNamespace(passed=True, admission_status=SimpleNamespace(value='admitted'),
                                   to_dict=lambda: {'candidate_id': request.candidate_id})
    gate = Gate()
    search, store, demand, context = setup_search(tmp_path, gate=gate, family_budget=1, run_budget=run_budget,
                                                 templates=entries('qlib_alpha158:KMID', 'qlib_alpha158:ROC5'))
    row = search.run(demand)
    assert len(row['discovery']['template_search']['attempts']) == min(run_budget, 2)
    row = search.run(demand)
    receipts = row['discovery']['template_search']['attempts']
    assert len(receipts) == 2 and len(gate.counts) == 2
    for aid, receipt in receipts.items():
        assert receipt['family_trial_count'] == 1
        assert receipt['demand_ref'] == demand['demand_id']
        assert receipt['mechanism_status'] == 'mechanism_untested' and receipt['mechanism_support'] is None
        assert receipt['artifact']['artifact_id'] == aid and receipt['paper_only']
        assert receipt['family_id'] in row['tried_families']
    search.run(demand)
    assert all(v == 1 for v in gate.counts.values())
    assert ResearchDemandStore(store.path).list('tenant-a')[0]['discovery']['template_search']['attempts'] == receipts


def test_real_persona_reconcile_entry_refuses_unattested_market_without_a_trial(tmp_path, monkeypatch, configured_owners):
    """Real cycle HTTP port, research route, worker and governed loader refuse before gate I/O.

    Only the owner reads and HTTP transport are replaced by recorded responses.
    No gate decisions, metrics, approvals, members or market bars are fabricated.
    """
    from services.persona.pool_autonomy_cycle import HttpPoolCyclePorts
    from services.persona import pool_autonomy_cycle as cycle
    from services.research.tests.test_persona_demand_routes_auth import (
        SECRET, ISSUER, AUDIENCE, TENANT, _cycle_headers,
    )
    from services.research.vectorbt.adapter import vectorbt_adapter as adapter
    for key, value in {'AUTH_MODE': 'strict', 'JWT_SECRET': SECRET,
                       'JWT_ISSUER': ISSUER, 'JWT_AUDIENCE': AUDIENCE,
                       'MFA_REQUIRED': 'false'}.items():
        monkeypatch.setenv('PANTHEON_RESEARCH_' + key, value)
    _use_recorded_market(monkeypatch, tmp_path)
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    # The run's clock at the recorded market's as-of time: the settled end day (2026-11-01) keeps the stored
    # 2026-10-30 session inside the window and inside the stale limit.
    monkeypatch.setattr(module, 'utc_now', lambda: '2026-11-02T00:00:00Z')
    monkeypatch.setattr(module, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))
    owner_calls = []
    entered, release = threading.Event(), threading.Event()
    guard_expired = []

    def owners(**kw):
        owner_calls.append(kw)
        assert kw['tenant_id'] == TENANT
        if kw['service'] == 'persona':
            entered.set()
            if not release.wait(90):
                guard_expired.append(True)
                raise AssertionError('test did not release the slow owner')
            return {**HOSTED_PERSONA, 'tenant_id': TENANT}
        return entries('qlib_alpha158:KMID')

    monkeypatch.setattr(module, '_retrain_call', owners)
    def forbidden(*a, **kw):
        raise AssertionError('synthetic market data / fallback artifact used')
    monkeypatch.setattr(adapter, 'build_governed_tw_replication_dataset', forbidden)
    monkeypatch.setattr(adapter, 'build_canonical_tw_strategy_artifact', forbidden)
    client = TestClient(module.app)
    persona = {'tenant_id': TENANT, 'persona_id': BODY['persona_id']}
    token = _cycle_headers()['Authorization'].removeprefix('Bearer ')
    timeouts = []

    def transport(request, timeout):
        timeouts.append(timeout)
        response = client.request(request.method, request.full_url, headers=dict(request.header_items()),
                                  content=request.data)
        assert response.status_code in (200, 201), response.text
        return io.BytesIO(response.content)

    monkeypatch.setattr(cycle, 'urlopen', transport)
    ports = HttpPoolCyclePorts(env={'PERSONA_RESEARCH_SERVICE_TOKEN': token,
                                    'RESEARCH_API_URL': 'http://testserver'})
    demand = ports.open_demand(persona, BODY)
    try:
        # The call must return while the persona owner is still held: the worker is blocked
        # in `owners` (entered set, release unset). A caller that waited for the worker could
        # only return after release, and would fail the owner's own 90 s guard instead.
        response_row = ports.reconcile_demands(persona, [])[0]
        assert not release.is_set() and not guard_expired
        assert entered.wait(5), 'existing Research worker did not start'
        assert 'template_search' not in (response_row.get('discovery') or {})
        assert not (tmp_path / 'alpha' / 'backtest_runs.json').exists()
        # Even with a blocked owner, the authenticated normal caller returns
        # and a concurrent cycle reuses the one durable active run.
        ports.reconcile_demands(persona, [])
        assert len(module.store.list_runs()) == 1
        run_id = module.store.list_runs()[0]['run_id']
        worker = next(t for t in threading.enumerate() if t.name == 'retrain-executor-' + run_id)
    finally:
        release.set()
    worker.join(100)
    assert not worker.is_alive(), 'real gate worker failed to terminate'
    run = module.store.get_run(run_id)
    assert run['status'] == 'failed', run
    assert run['adapter'] == 'template_demand_gate'
    assert module.store.get_task(run['task_id'])['status'] == 'failed'
    row = module.research_demand_store.list(TENANT)[0]
    attempts = row['discovery']['template_search']['attempts']
    reason = 'template_search_unavailable:survivorship_unattested:includes_delisted,includes_suspended'
    assert attempts == {} and row['discovery']['template_search']['templates_attempted'] == 0
    assert row['discovery']['template_search']['reason'] == run['rejection']['detail']
    assert run['rejection']['detail'].startswith(reason + ';delisted.reasons=')
    assert not (tmp_path / 'trials.json').exists()
    assert not (tmp_path / 'alpha' / 'backtest_runs.json').exists()
    # A repeat cycle may record the outcome again, but cannot re-evaluate this candidate.
    ports.reconcile_demands(persona, [])
    for t in threading.enumerate():
        if t.name.startswith('retrain-executor-'):
            t.join(30)
            assert not t.is_alive()
    again = module.research_demand_store.list(TENANT)[0]
    assert again['discovery']['template_search']['attempts'] == attempts
    assert row['status'] == 'open'  # only a later admitted pool member satisfies a demand
    assert {c['service'] for c in owner_calls} == {'persona', 'registry'}
    assert timeouts and set(timeouts) == {15}
    assert len(module.store.list_runs()) == 2
    assert all(r['status'] == 'failed' for r in module.store.list_runs())


def test_weekend_search_receipts_and_latest_run(tmp_path, monkeypatch, configured_owners):
    """Replay the weekday caller through Research and both BFF readers on recorded bars."""
    from unittest.mock import Mock

    from acceptance.discovery_pipeline_day import stage_template_search
    from services.control_plane.bff.console_gap import alpha_factory
    from services.control_plane.bff.research.routes import tasks
    from services.control_plane.cron.workflows import PERSONA_DAILY_CYCLE_WORKFLOW
    from services.research.alpha_replication import admission

    assert PERSONA_DAILY_CYCLE_WORKFLOW.schedule == '0 10 * * 1-5'
    friday = datetime(2026, 12, 18, 10, 16, 44, tzinfo=timezone.utc)
    now = friday - timedelta(days=1)
    monkeypatch.setenv('ALPHA_REPLICATION_DATA_DIR', str(tmp_path / 'alpha'))
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))
    service = _load_service_module(data_dir=str(tmp_path / 'research'))
    store = service.research_demand_store
    monkeypatch.setattr(store, '_now', lambda: now)
    monkeypatch.setattr(service, 'utc_now', lambda: now.strftime('%Y-%m-%dT%H:%M:%SZ'))
    store.open('tenant-a', BODY)
    # More templates than one run's budget, so the real caller's budget is what stops each run.
    context = {'dataset': attested_view(history_days=120), 'universe': ['2330.TW', '0050.TW'],
               'templates': entries()}
    loader = Mock(side_effect=[context, ValueError('market_boundary_empty'), context])
    monkeypatch.setattr(service, '_template_search_context', loader)
    evaluate = Mock(wraps=admission.evaluate_template_candidate)
    monkeypatch.setattr(admission, 'evaluate_template_candidate', evaluate)

    def board(runs):
        row, = store.list('tenant-a')
        return {'data': {'discovered': [alpha_factory._demand_item(row, {})],
                         'scaffolded': alpha_factory._search_items([row], runs, {})},
                'meta': {'surfaces': {k: {'status': 'ok'} for k in ('alpha_factory_demands', 'alpha_factory_runs')}}}

    def reconcile():
        service.reconcile_persona_research_demands({'persona_id': BODY['persona_id']}, tenant_id='tenant-a')
        runs = service.store.list_runs()
        latest = max(runs, key=lambda r: r['created_at'])
        for worker in threading.enumerate():
            if worker.name == 'retrain-executor-' + latest['run_id']:
                worker.join(30)
                assert not worker.is_alive()
        run = service.store.get_run(latest['run_id'])
        row, = store.list('tenant-a')
        result = row['discovery']['template_search']
        # The run record holds only its own receipts; the demand row keeps them all.
        own = {aid: result['attempts'][aid] for aid in result.get('run_attempt_ids', [])}
        assert len(own) == result['templates_attempted']
        assert run['template_search'] == {'demand_ref': row['demand_id'], **result, 'attempts': own,
                                          'demand_receipt_count': len(result['attempts'])}
        assert tasks._project_demand(row, None)['last_template_search_reason'] == result['reason']
        item, = board(service.store.list_runs())['data']['scaffolded']
        assert item['latest_run_id'] == run['run_id']
        assert item['latest_at'] == run['completed_at'] == service.utc_now()
        assert item['templates_attempted'] == result['templates_attempted']
        assert item['attempt_count'] == len(runs) == loader.call_count
        return item, result['attempts']

    assert stage_template_search(board([]), friday - timedelta(seconds=1))['status'] == 'not_due'
    assert stage_template_search(board([]), friday)['reason'] == 'open_demands_never_searched'
    now = friday
    first, original = reconcile()
    assert first['reason_code'] == 'run_budget_exhausted'
    assert first['templates_attempted'] == evaluate.call_count == len(original) == RUN_BUDGET
    assert {r['attempt_day'] for r in original.values()} == {'2026-12-18'}
    friday_runs = service.store.list_runs()

    # No weekend reconcile. Reading at or across 48h cannot advance the owner's timestamp.
    for age in (timedelta(days=1), timedelta(hours=48), timedelta(hours=48, seconds=1)):
        now = friday + age
        assert board(service.store.list_runs())['data']['scaffolded'] == [first]
        assert loader.call_count == 1 and evaluate.call_count == RUN_BUDGET

    now = friday + timedelta(days=3)
    failed, retained = reconcile()
    assert failed['outcome'] == 'failed' and failed['templates_attempted'] == 0
    assert retained == original and evaluate.call_count == RUN_BUDGET
    now += timedelta(minutes=1)
    latest, receipts = reconcile()
    assert latest['outcome'] == 'completed' and latest['templates_attempted'] == RUN_BUDGET
    assert latest['attempt_count'] == 3 and len(receipts) == evaluate.call_count == 2 * RUN_BUDGET
    assert {aid: receipts[aid] for aid in original} == original
    assert {r['attempt_day'] for r in receipts.values()} == {'2026-12-18', '2026-12-21'}
    assert len({r['template_id'] for r in receipts.values()}) == 2 * RUN_BUDGET
    assert all('reused_from' not in r for r in receipts.values())
    assert {call.kwargs['artifact']['artifact_id'] for call in evaluate.call_args_list} == set(receipts)
    # A stale run page still shows Friday even alongside a demand with Monday's receipt.
    assert board(friday_runs)['data']['scaffolded'] == [first]
    # Use Monday to Wednesday for the probe boundary, independent of weekend policy.
    current = board(service.store.list_runs())
    limit = now + timedelta(hours=48)
    assert stage_template_search(current, limit)['status'] == 'passed'
    assert stage_template_search(current, limit + timedelta(seconds=1))['reason'] == 'last_search_stale'


def test_template_runs_use_existing_resume_retry_capacity_and_cancel(tmp_path, monkeypatch, configured_owners):
    module = _load_service_module(data_dir=str(tmp_path))
    row = module.research_demand_store.open('tenant-a', BODY)
    launches = []
    monkeypatch.setattr(module, '_trigger_retrain_execution', lambda *args: launches.append(args))
    module._search_demand_templates([row])
    run = module.store.list_runs()[0]
    module._search_demand_templates([row])
    assert len(module.store.list_runs()) == 1
    module.resume_retrain_runs()
    assert {args[0] for args in launches} == {run['run_id']}
    assert module.store.get_run(run['run_id'])['status'] == 'queued'
    # The existing terminal and retry paths retain the demand identity.
    module._finish_run(run['run_id'], 'failed', 'recorded owner unavailable', 'research-orchestrator')
    verified_actor = module._authenticated_run_retry_actor("Bearer operator-1:operator", "tenant-a")
    retry = module.retry_run(
        run['run_id'],
        module.RetryRunBody(reason="Retry after recorded owner recovery"),
        verified_actor=verified_actor,
    )
    assert retry['parent_run_id'] == run['run_id']
    assert retry['parameters'] == run['parameters']
    assert launches[-1][0] == retry['run_id']
    module.cancel_run(retry['run_id'])
    count = len(launches)
    module.resume_retrain_runs()
    module._search_demand_templates([row])
    assert len(launches) == count
    assert len(module.store.list_runs()) == 2
    # A full existing Research run budget defers to the next normal cycle.
    row2 = module.research_demand_store.open('tenant-b', BODY)
    monkeypatch.setattr(module, 'MAX_ACTIVE_RUNS', 0)
    module._search_demand_templates([row2])
    assert len(module.store.list_runs()) == 2


def test_stub_parameters_cannot_invoke_template_search(tmp_path, monkeypatch):
    module = _load_service_module(data_dir=str(tmp_path))
    launches = []
    monkeypatch.setattr(module, '_trigger_retrain_execution', lambda *args: launches.append(args))
    task = module.create_task(module.CreateTaskBody(title='untrusted', objective='untrusted'))
    params = {'action_type': 'template_search', 'tenant_id': 'tenant-a',
              'persona_id': BODY['persona_id'], 'demand_id': 'forged'}
    stub = module.dispatch_run(task['task_id'], module.DispatchRunBody(parameters=params))
    assert stub['status'] == 'queued'
    rejected = module.dispatch_run(task['task_id'], module.DispatchRunBody(
        adapter='template_demand_gate', parameters=params))
    assert rejected['status'] == 'rejected'
    module.resume_retrain_runs()
    assert not launches


@pytest.mark.parametrize('cancel', [False, True])
def test_real_worker_records_owner_failure_and_respects_cancel(tmp_path, monkeypatch, configured_owners, cancel):
    module = _load_service_module(data_dir=str(tmp_path))
    monkeypatch.setattr(module, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))
    entered, release = threading.Event(), threading.Event()

    def unavailable(demand):
        entered.set()
        assert release.wait(5)
        raise ValueError('governed_market_data_missing')

    monkeypatch.setattr(module, '_template_search_context', unavailable)
    demand = module.research_demand_store.open('tenant-a', BODY)
    try:
        module._search_demand_templates([demand])
        assert entered.wait(5)
        run = module.store.list_runs()[0]
        worker = next(t for t in threading.enumerate() if t.name == 'retrain-executor-' + run['run_id'])
        if cancel:
            module.cancel_run(run['run_id'])
    finally:
        release.set()
    worker.join(5)
    assert not worker.is_alive()
    run = module.store.get_run(run['run_id'])
    assert run['status'] == ('canceled' if cancel else 'failed')
    assert module.store.get_task(run['task_id'])['status'] == run['status']
    if not cancel:
        assert run['failed_step'] == 'template_search'
        assert 'governed_market_data_missing' in run['rejection']['detail']


def test_unconfigured_search_keeps_collector_tasks_independent(tmp_path, monkeypatch):
    module = _load_service_module(data_dir=str(tmp_path))
    for name in ('RESEARCH_PERSONA_SERVICE_TOKEN', 'RESEARCH_REGISTRY_SERVICE_TOKEN'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name + '_FILE', raising=False)
    row = module.research_demand_store.open('tenant-a', BODY)
    module._search_demand_templates([row])
    assert module.store.list_tasks() == module.store.list_runs() == []
    result = module.research_demand_store.list('tenant-a')[0]['discovery']['template_search']
    assert result['reason'].startswith('template_search_unavailable:owner_credential_unconfigured:')
    assert result['attempts'] == {}


def _recorded_store(root):
    pytest.importorskip("pyarrow")
    from services.research.tests.test_governed_market_dataset import store_from_records

    return store_from_records(root, recorded()['records'])


@pytest.mark.parametrize('case,expected_reason', [('missing', 'daily_bars_store_missing'),
                                                   ('stale', 'daily_bars_store_stale')])
def test_missing_or_stale_store_fails_closed_with_reason_recorded_on_demand(
    tmp_path, monkeypatch, configured_owners, case, expected_reason
):
    from services.research.vectorbt.adapter import vectorbt_adapter as adapter

    monkeypatch.setenv('ALPHA_REPLICATION_DATA_DIR', str(tmp_path / 'alpha'))
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))
    store_root = tmp_path / 'market_data_store'
    if case == 'stale':
        _recorded_store(store_root)  # newest recorded day is 2026-10-30; today is later than the limit
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(store_root))

    module = _load_service_module(data_dir=str(tmp_path / 'research'))

    def forbidden(*a, **kw):
        raise AssertionError('synthetic market data / fallback artifact used')

    monkeypatch.setattr(adapter, 'build_governed_tw_replication_dataset', forbidden)
    monkeypatch.setattr(adapter, 'build_canonical_tw_strategy_artifact', forbidden)
    monkeypatch.setattr(
        module,
        '_retrain_call',
        lambda **kw: (
            {
                'tenant_id': 'tenant-a',
                'persona_id': BODY['persona_id'],
                'metadata': {'market_scope': {'symbols': ['2330']}},
            }
            if kw['service'] == 'persona'
            else entries('qlib_alpha158:KMID')
        ),
    )

    demand = module.research_demand_store.open('tenant-a', BODY)
    module._search_demand_templates([demand])
    run_id = module.store.list_runs()[0]['run_id']
    for t in threading.enumerate():
        if t.name == 'retrain-executor-' + run_id:
            t.join(15)
            assert not t.is_alive()

    run = module.store.get_run(run_id)
    assert run['status'] == 'failed'
    updated_demand = module.research_demand_store.list('tenant-a')[0]
    ts = updated_demand['discovery']['template_search']
    assert expected_reason in ts['reason'], ts
    assert ts['attempts'] == {}
    assert not (tmp_path / 'trials.json').exists()


def test_search_loads_the_governed_market_from_an_empty_authority_directory(tmp_path, monkeypatch, configured_owners):
    """No persona candidate evaluation output exists: the dataset comes from the stored daily bars alone."""
    from datetime import datetime, timezone
    from services.research import governed_market_dataset as gmd

    authority = tmp_path / 'persona-pool-dataset-authority'
    authority.mkdir()
    for key in ('RESEARCH_RETRAIN_CANONICAL_DATASET_PATH', 'TRAINING_SESSION_CANONICAL_DATASET_PATH',
                'PERSONA_POOL_CANONICAL_DATASET_PATH', 'RESEARCH_RETRAIN_THRESHOLD_POLICY_PATH',
                'TRAINING_SESSION_THRESHOLD_POLICY_PATH', 'PERSONA_POOL_THRESHOLD_POLICY_PATH'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(_recorded_store(tmp_path / 'market_data_store')))
    monkeypatch.setattr(gmd, '_as_of', lambda now: datetime(2026, 11, 2, tzinfo=timezone.utc))
    monkeypatch.setenv('ALPHA_REPLICATION_DATA_DIR', str(tmp_path / 'alpha'))
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    monkeypatch.setattr(module, 'utc_now', lambda: '2026-11-02T00:00:00Z')
    monkeypatch.setattr(module, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
    monkeypatch.setattr(module, '_retrain_call', lambda **kw: (
        {'tenant_id': 'tenant-a', 'persona_id': BODY['persona_id'], 'metadata': {'market_scope': {'symbols': ['2330']}}}
        if kw['service'] == 'persona' else entries('qlib_alpha158:KMID')))
    demand = module.research_demand_store.open('tenant-a', BODY)
    module._search_demand_templates([demand])
    run_id = module.store.list_runs()[0]['run_id']
    for t in threading.enumerate():
        if t.name == 'retrain-executor-' + run_id:
            t.join(150)
            assert not t.is_alive()
    run = module.store.get_run(run_id)
    assert run['status'] == 'failed'
    ts = module.research_demand_store.list('tenant-a')[0]['discovery']['template_search']
    assert ts['attempts'] == {} and ts['templates_attempted'] == 0
    assert ts['reason'] == run['rejection']['detail']
    assert ts['reason'].startswith(
        'template_search_unavailable:survivorship_unattested:includes_delisted,includes_suspended;')
    assert list(authority.iterdir()) == []



def test_partial_boundary_evaluates_on_complete_symbols_and_names_the_rest_without_imputation(tmp_path):
    search, store, demand, context = setup_search(tmp_path)
    template = context['templates'][0]['entry']['metadata']['alpha_template']
    partial = copy.deepcopy(context['dataset'])
    del next(r for r in partial['records'] if r['instrument'] == '2330.TW')['open']
    usable, dropped = usable_symbols(template, ['2330.TW', '0050.TW'], partial)
    assert usable == ['0050.TW'] and dropped == {'2330.TW': 'field_incomplete:open'}
    assert inputs_available(template, ['2330.TW', '0050.TW'], partial)
    assert usable_symbols(template, ['2330.TW', '9999.TW'], partial)[0] == []
    assert usable_symbols(template, ['2330.TW', '9999.TW'], partial)[1]['9999.TW'] == 'no_bars'
    # a template whose input dataset is not served is excluded with the same reason as before
    other = copy.deepcopy(template)
    other['inputs'][0]['dataset'] = 'tw_fundamentals'
    assert not inputs_available(other, ['2330.TW'], context['dataset'])
    context['dataset'] = partial
    result = search.run(demand)['discovery']['template_search']
    receipt = next(iter(result['attempts'].values()))
    assert receipt['boundary_symbols'] == 1 and receipt['symbols_without_inputs'] == 1
    assert next(iter(result['attempts']))  # evaluated, not rejected as missing inputs
    assert not [e for e in result['excluded'] if e.get('reason') == 'template_inputs_missing']


def test_compiled_artifact_carries_the_shared_default_screen_and_the_unchanged_signal():
    from services.source_ingestion.hypothesis_compiler import attach_default_market_screen
    dataset = governed_view()
    view = entries('qlib_alpha158:KMID')[0]['entry']
    template = view['metadata']['alpha_template']
    artifact = compile_template(template, universe=['2330.TW', '0050.TW'], demand={'tenant_id': 't', 'demand_id': 'rd-1'},
                                source_ref='registry:' + view['registry_id'], dataset=dataset)
    validate_strategy_artifact(artifact)
    reference_logic, reference_params, reference_controls = {'inputs': []}, {}, []
    attach_default_market_screen(reference_logic, reference_params, reference_controls)
    assert artifact['strategy_logic']['screen'] == reference_logic['screen']
    for key, value in reference_params.items():
        if key != 'market':
            assert artifact['parameters'][key] == value
    assert artifact['parameters']['symbols'] == ['0050.TW', '2330.TW']
    assert {c['parameter_key'] for c in reference_controls} <= {c['parameter_key'] for c in artifact['mutation_surface']['controls']}


def test_a_new_daily_snapshot_never_reevaluates_a_template_and_the_trial_count_rises_once(tmp_path):
    search, store, demand, context = setup_search(tmp_path, templates=entries('qlib_alpha158:KMID', 'qlib_alpha158:KLEN'))
    first = search.run(demand)['discovery']['template_search']
    assert len(first['attempts']) == 2
    counts = {fam: search.gate.get_family_total_trial_count(fam) for fam in {a['family_id'] for a in first['attempts'].values()}}
    assert sum(counts.values()) == 2  # one compiled-template trial per short-history refusal
    for receipt in first['attempts'].values():
        check = next(r for r in receipt['gate']['results'] if r['criterion_id'] == 'real_backtest_validation')
        assert check['details']['status'] == 'insufficient_history'
        assert receipt['family_trial_count'] in (1, 2)
    # the next trading day: another snapshot id (so another artifact id) over the same boundary
    context['dataset'] = {**context['dataset'], 'dataset_id': 'gmd-2026-10-31-' + '0' * 40,
                          'source_dataset_refs': ['daily_bars:gmd-2026-10-31-' + '0' * 40]}
    second = search.run(demand)['discovery']['template_search']
    assert second['attempts'] == first['attempts']
    assert {fam: search.gate.get_family_total_trial_count(fam) for fam in counts} == counts


def test_failed_or_partial_runs_record_a_reason_and_never_satisfy_the_demand(tmp_path):
    search, store, demand, context = setup_search(tmp_path, templates=entries('qlib_alpha158:KMID', 'qlib_alpha158:KLEN'),
                                                   run_budget=1)
    row = search.run(demand)
    assert row['discovery']['template_search']['reason'] == 'run_budget_exhausted' and row['status'] == 'open'
    def broken(d):
        raise ValueError('market_boundary_empty: no symbol passes the boundary of 1950 stored symbols')
    search.context_loader = broken
    row = search.run(demand)
    assert row['discovery']['template_search']['reason'].startswith('template_search_unavailable:ValueError:market_boundary_empty')
    assert row['status'] == 'open' and row.get('satisfied_by') is None
    assert len(row['discovery']['template_search']['attempts']) == 1  # the earlier receipt is kept


def test_closed_demand_attempts_are_compacted_after_the_retention_and_keep_their_receipts(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    search, store, demand, context = setup_search(tmp_path)
    # A passing gate double makes retention exercise the real compiled artifact body as well.
    monkeypatch.setattr(search.gate, 'evaluate_candidate', lambda request: SimpleNamespace(
        passed=True, admission_status=SimpleNamespace(value='admitted'),
        to_dict=lambda: {'candidate_id': request.candidate_id}))
    receipts = search.run(demand)['discovery']['template_search']['attempts']
    aid = next(iter(receipts))
    full = len(json.dumps(store.list('tenant-a')))
    before = store.list('tenant-a')[0]['discovery']['template_search']['attempts'][aid]
    assert 'gate' in before and 'artifact' in before
    validate_strategy_artifact(before['artifact'])
    later = ResearchDemandStore(store.path, now=lambda: datetime.now(timezone.utc) + timedelta(days=30 + 61))
    row = later.list('tenant-a')[0]
    attempt = row['discovery']['template_search']['attempts'][aid]
    assert row['status'] == 'expired' and attempt['compacted'] and 'gate' not in attempt and 'artifact' not in attempt
    assert attempt['status'] == receipts[aid]['status'] and attempt['family_trial_count'] == receipts[aid]['family_trial_count']
    assert len(json.dumps(later.list('tenant-a'))) < full / 4


def test_evaluation_over_the_cost_limit_is_refused_before_any_trial_and_never_truncated(tmp_path):
    from services.research.template_demand_search import MAX_EVALUATION_SYMBOL_DAYS, evaluation_cost
    search, store, demand, context = setup_search(tmp_path)
    symbols, days = evaluation_cost(['2330.TW', '0050.TW'], context['dataset'])
    assert symbols == 2 and days > 0
    search.max_symbol_days = symbols * days - 1
    row = search.run(demand)
    reason = f'template_search_unavailable:market_evaluation_over_limit:{symbols}x{days}:{symbols * days - 1}'
    assert row['discovery']['template_search']['reason'] == reason
    assert row['discovery']['template_search']['attempts'] == {}  # no evaluation, no family trial spent
    assert search.gate.get_family_total_trial_count('template:qlib_alpha158:' + 'KMID') == 0
    assert row['status'] == 'open' and row.get('satisfied_by') is None
    with pytest.raises(ValueError, match='invalid_template_search_evaluation_limit'):
        TemplateDemandSearch(store=store, gate=search.gate, context_loader=lambda d: context,
                             lock_path=tmp_path / 'l', max_symbol_days=MAX_EVALUATION_SYMBOL_DAYS + 1)


@pytest.fixture
def live_process_rss():
    from services.research.template_demand_search import process_rss_bytes
    return process_rss_bytes


def test_evaluation_memory_guard_tests_both_sides_cgroup_fallback_and_unreadable_limit(
    tmp_path, live_process_rss,
):
    import os
    from services.research.template_demand_search import (
        EVALUATION_MEMORY_INCREMENT_BYTES, MAX_EVALUATION_SYMBOL_DAYS,
    )
    search, store, demand, context = setup_search(tmp_path)
    page_size = int(os.sysconf('SC_PAGE_SIZE'))
    statm = tmp_path / 'statm'
    cgroup = tmp_path / 'memory.max'
    search.statm_path = statm
    search.cgroup_memory_max_path = cgroup

    # 1. In research-orchestrator-svc (384 MiB cgroup memory.max), the service baseline after loading the governed
    #    dataset (192 MiB) plus the 640 MiB cold search increment (832 MiB total) exceeds 90% of 384 MiB (345.6 MiB).
    rss_192 = (192 * 1024 * 1024 // page_size) * page_size
    statm.write_text(f'{rss_192 // page_size} {rss_192 // page_size} 0 0 0 0 0\n', encoding='utf-8')
    old_hosted_limit = 384 * 1024**2
    cgroup.write_text(f'{old_hosted_limit}\n', encoding='utf-8')
    row = search.run(demand)
    expected = f'template_search_unavailable:market_evaluation_over_memory:{rss_192}+{SEARCH_COLD_BYTES}:{old_hosted_limit}'
    assert row['discovery']['template_search']['reason'] == expected
    assert row['discovery']['template_search']['attempts'] == {}
    assert search.gate.get_family_total_trial_count('template:qlib_alpha158:kbar') == 0
    assert row['status'] == 'open' and row.get('satisfied_by') is None

    # 2. Exact 90% boundary via cgroup memory.max: one byte below required limit refuses; at the 90% limit it passes.
    exact_allow_limit = ((rss_192 + SEARCH_COLD_BYTES) * 10 + 8) // 9
    refuse_limit = (rss_192 + SEARCH_COLD_BYTES) * 10 // 9
    if (rss_192 + SEARCH_COLD_BYTES) * 10 == refuse_limit * 9:
        refuse_limit -= 1
    cgroup.write_text(f'{refuse_limit}\n', encoding='utf-8')
    row = search.run(demand)
    assert row['discovery']['template_search']['reason'] == (
        f'template_search_unavailable:market_evaluation_over_memory:{rss_192}+{SEARCH_COLD_BYTES}:{refuse_limit}'
    )
    assert row['discovery']['template_search']['attempts'] == {}

    # 3. Unreadable limits (corrupt cgroup file, non-positive cgroup value, unbounded cgroup with missing/invalid
    #    fallback configured limit, or unreadable RSS) all fail closed before spending any trial.
    for bad_cgroup, bad_fallback, expected_tail in [
        ('corrupt\n', exact_allow_limit, f'{rss_192}+{SEARCH_COLD_BYTES}:unreadable'),
        ('0\n', exact_allow_limit, f'{rss_192}+{SEARCH_COLD_BYTES}:unreadable'),
        ('-1\n', exact_allow_limit, f'{rss_192}+{SEARCH_COLD_BYTES}:unreadable'),
        ('max\n', None, f'{rss_192}+{SEARCH_COLD_BYTES}:unreadable'),
        ('max\n', 'not-a-number', f'{rss_192}+{SEARCH_COLD_BYTES}:unreadable'),
        ('max\n', 0, f'{rss_192}+{SEARCH_COLD_BYTES}:unreadable'),
    ]:
        cgroup.write_text(bad_cgroup, encoding='utf-8')
        search.memory_limit_bytes = bad_fallback
        row = search.run(demand)
        assert row['discovery']['template_search']['reason'] == 'template_search_unavailable:market_evaluation_over_memory:' + expected_tail
        assert row['discovery']['template_search']['attempts'] == {}
        assert row['status'] == 'open'

    # Missing cgroup file falls back to configured limit (both sides: refuse when over 90%, allow when within 90%).
    cgroup.unlink()
    search.memory_limit_bytes = refuse_limit
    row = search.run(demand)
    assert row['discovery']['template_search']['reason'] == (
        f'template_search_unavailable:market_evaluation_over_memory:{rss_192}+{SEARCH_COLD_BYTES}:{refuse_limit}'
    )
    assert row['discovery']['template_search']['attempts'] == {}

    # Unreadable RSS (missing statm) also refuses.
    statm.unlink()
    search.memory_limit_bytes = exact_allow_limit
    row = search.run(demand)
    assert row['discovery']['template_search']['reason'] == (
        f'template_search_unavailable:market_evaluation_over_memory:unreadable+{SEARCH_COLD_BYTES}:{exact_allow_limit}'
    )
    assert row['discovery']['template_search']['attempts'] == {}

    # 4. Within 90% of the limit (first via cgroup memory.max, and also with the real live process RSS), the memory
    #    guard passes and the symbol-day guard remains enforced as a second bound, then the real evaluation runs.
    live_rss = live_process_rss()
    assert live_rss is not None and live_rss > 0
    search.statm_path = Path('/proc/self/statm')
    allow_live_limit = ((live_rss + SEARCH_COLD_BYTES) * 10) // 9 + 64 * 1024 * 1024
    cgroup.write_text(f'{allow_live_limit}\n', encoding='utf-8')
    search.max_symbol_days = 1
    row = search.run(demand)
    assert row['discovery']['template_search']['reason'].startswith('template_search_unavailable:market_evaluation_over_limit:')
    assert row['discovery']['template_search']['attempts'] == {}

    search.max_symbol_days = MAX_EVALUATION_SYMBOL_DAYS
    row = search.run(demand)
    assert row['discovery']['template_search']['reason'] == 'search_completed'
    assert len(row['discovery']['template_search']['attempts']) == 1
    assert row['status'] == 'open'

    with pytest.raises(ValueError, match='invalid_template_search_memory_increment'):
        TemplateDemandSearch(store=store, gate=search.gate, context_loader=lambda d: context,
                             lock_path=tmp_path / 'l',
                             memory_increment_bytes=EVALUATION_MEMORY_INCREMENT_BYTES - 1)


def _hosted_evaluated_entries():
    rows = entries()
    for view in rows:
        template = view['entry']['metadata']['alpha_template']
        if template['scope'] == 'time_series':
            template.update(status='evaluated',
                            evaluation_ref='rrun-alpha-eval-2026-11-27-ac389bee8277-b000',
                            duplicate_of=None)
    return rows


def test_hosted_evaluated_template_reaches_real_gate_and_digest_survives_reevaluation(tmp_path):
    from services.registry.alpha_template import alpha_template_definition_checksum
    rows = _hosted_evaluated_entries()
    assert len(rows) == 182
    assert sum(v['entry']['metadata']['alpha_template']['status'] == 'evaluated' for v in rows) == 171
    assert all(alpha_template_definition_checksum(v['entry']['metadata']['alpha_template'])
               == v['entry']['checksum'] for v in rows)
    kmid = next(v for v in rows if v['entry']['metadata']['alpha_template']['template_id'] == 'qlib_alpha158:KMID')
    checksums = []
    for index in range(2):
        kmid['entry']['metadata']['alpha_template']['evaluation_ref'] = f'rrun-reevaluation-{index}'
        kmid['entry']['metadata']['alpha_template']['duplicate_of'] = None if index == 0 else 'qlib_alpha158:KMID2'
        search, store, demand, _ = setup_search(tmp_path / str(index), templates=[kmid])
        result = search.run(demand)['discovery']['template_search']
        assert result['templates_attempted'] == 1
        assert result['reason'] == 'search_completed'
        receipt, = result['attempts'].values()
        assert 'gate' in receipt
        backtest = next(r for r in receipt['gate']['results'] if r['criterion_id'] == 'real_backtest_validation')
        assert backtest['details']['status'] == 'insufficient_history'
        assert receipt['family_trial_count'] == 1
        checksums.append(receipt['template_checksum'])
        # Historical receipts must not make this subsequent zero-attempt run look productive.
        again = search.run(demand)['discovery']['template_search']
        assert again['attempts'] == result['attempts']
        assert again['templates_attempted'] == 0
    assert checksums == [kmid['entry']['checksum']] * 2


@pytest.mark.parametrize('field', ['expression', 'parameters', 'inputs', 'attribution', 'origin', 'licence'])
def test_altered_definition_is_still_excluded_without_spending_trial(tmp_path, field):
    kmid = next(v for v in _hosted_evaluated_entries()
                if v['entry']['metadata']['alpha_template']['template_id'] == 'qlib_alpha158:KMID')
    template = kmid['entry']['metadata']['alpha_template']
    if field == 'expression':
        template[field]['op'] = 'mul'
    elif field == 'parameters':
        # Parameters unused by KMID are invalid; use a real windowed seed instead.
        kmid = next(v for v in _hosted_evaluated_entries()
                    if v['entry']['metadata']['alpha_template']['template_id'] == 'qlib_alpha158:MA5')
        template = kmid['entry']['metadata']['alpha_template']
        key = next(iter(template['parameters']))
        template['parameters'][key] += 1
    elif field == 'inputs':
        template[field][0]['availability_lag_days'] += 1
    elif field == 'origin':
        template[field]['ref'] += '-changed'
    else:
        template[field] += ' changed'
    search, _, demand, _ = setup_search(tmp_path, templates=[kmid])
    result = search.run(demand)['discovery']['template_search']
    assert result['reason'] == 'template_search_unavailable:template_integrity_mismatch:1'
    assert result['excluded_by_reason'] == {'template_checksum_mismatch': 1}
    assert result['templates_attempted'] == 0 and result['attempts'] == {}
    assert not (tmp_path / 'trials.json').exists()


def test_hosted_all_integrity_exclusions_are_failed_and_counted(tmp_path):
    rows = [v for v in _hosted_evaluated_entries()
            if v['entry']['metadata']['alpha_template']['scope'] == 'time_series']
    for view in rows:
        view['entry']['metadata']['alpha_template']['attribution'] += ' corrupted'
    search, _, demand, _ = setup_search(tmp_path, templates=rows)
    result = search.run(demand)['discovery']['template_search']
    assert result['reason'] == 'template_search_unavailable:template_integrity_mismatch:171'
    assert result['excluded_by_reason'] == {'template_checksum_mismatch': 171}
    assert len(result['excluded']) == 171 and result['templates_attempted'] == 0
    assert not (tmp_path / 'trials.json').exists()


def test_real_worker_marks_hosted_integrity_failure_on_run_and_task(tmp_path, monkeypatch, configured_owners):
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    monkeypatch.setattr(module, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))
    rows = [v for v in _hosted_evaluated_entries()
            if v['entry']['metadata']['alpha_template']['scope'] == 'time_series']
    for view in rows:
        view['entry']['metadata']['alpha_template']['attribution'] += ' altered'
    entered, release = threading.Event(), threading.Event()

    def context(demand):
        entered.set()
        assert release.wait(5)
        return {'templates': rows, 'dataset': attested_view(), 'universe': ['2330.TW', '0050.TW']}

    monkeypatch.setattr(module, '_template_search_context', context)
    demand = module.research_demand_store.open('tenant-a', BODY)
    try:
        module._search_demand_templates([demand])
        assert entered.wait(5)
        run_id = module.store.list_runs()[0]['run_id']
        worker = next(t for t in threading.enumerate() if t.name == 'retrain-executor-' + run_id)
    finally:
        release.set()
    worker.join(10)
    assert not worker.is_alive()
    run = module.store.get_run(run_id)
    assert run['status'] == module.store.get_task(run['task_id'])['status'] == 'failed'
    assert run['failed_step'] == 'template_search'
    assert run['rejection']['detail'] == 'template_search_unavailable:template_integrity_mismatch:171'
    assert run['template_search']['templates_attempted'] == 0
    assert run['template_search']['excluded_by_reason'] == {'template_checksum_mismatch': 171}


HOSTED_DEMANDS = [
    ('rd-796e24e24bf2055d3c42', 'persona-6507750312870d03a241'),
    ('rd-975bb89106f1c696a680', 'persona-ee7112a829d38b9135ac'),
]


@pytest.fixture
def hosted_shape_context():
    # Recorded OHLCV, replicated only to reproduce the hosted 60 x 485 allocation/cost shape.
    # This asserts refusal before evaluation; these copies never claim market coverage or gate success.
    source = [r for r in governed_view()['records'] if r['instrument'] == '2330.TW'][-485:]
    assert len(source) == 485
    ds = {**governed_view(), 'records': [{**r, 'instrument': f'{1000+i}.TW'}
                                       for i in range(60) for r in source]}
    return {'dataset': ds, 'universe': sorted({r['instrument'] for r in ds['records']}),
            'templates': _hosted_evaluated_entries()}


@pytest.mark.parametrize('delisted,suspended,missing', [
    (False, False, 'includes_delisted,includes_suspended'),
    (True, False, 'includes_suspended'), (False, True, 'includes_delisted'),
    (1, 'true', 'includes_delisted,includes_suspended'),
])
def test_dataset_refusal_precedes_every_template_guard_and_trial(
    tmp_path, monkeypatch, hosted_shape_context, delisted, suspended, missing,
):
    import services.research.template_demand_search as search_module
    search, store, demand, _ = setup_search(tmp_path)
    context = hosted_shape_context
    market = market_from_dataset(context['dataset'])
    market.update(includes_delisted=delisted, includes_suspended=suspended)
    context['dataset']['candidate_pool_market'] = market
    original_market = copy.deepcopy(market)
    search.context_loader = lambda d: context
    def forbidden(*a, **kw):
        raise AssertionError('dataset-level refusal must precede guards, compile and trial access')
    for name in ('process_rss_bytes', 'container_memory_limit_bytes', 'evaluation_cost', 'compile_template'):
        monkeypatch.setattr(search_module, name, forbidden)
    monkeypatch.setattr(search.gate, 'get_family_total_trial_count', forbidden)
    monkeypatch.setattr(search.gate, 'record_family_trial', forbidden)
    result = search.run(demand)['discovery']['template_search']
    assert result['reason'].startswith('template_search_unavailable:survivorship_unattested:' + missing + ';')
    assert result['templates_attempted'] == 0 and result['attempts'] == {}
    assert result['excluded'] == [] and result['excluded_by_reason'] == {}
    assert context['dataset']['candidate_pool_market'] == original_market
    assert not (tmp_path / 'trials.json').exists()
    # Existing historical receipts cannot turn a zero-attempt search into a productive run.
    store.record_template_search('tenant-a', demand['demand_id'],
                                 {'attempts': {'prior': {'template_id': 'old', 'status': 'rejected'}}})
    again = search.run(demand)['discovery']['template_search']
    assert again['templates_attempted'] == 0 and set(again['attempts']) == {'prior'}
    assert again['reason'] == result['reason']


@pytest.mark.parametrize('demand_id,persona_id', HOSTED_DEMANDS)
@pytest.mark.parametrize('rss,limit,attested,reason', [
    (339406848, 402653184, True, f'market_evaluation_over_memory:339406848+{SEARCH_COLD_BYTES}:402653184'),
    (346726400, 402653184, True, f'market_evaluation_over_memory:346726400+{SEARCH_COLD_BYTES}:402653184'),
    # The cold search must fit in memory to reach the symbol-day guard.
    (346726400, 1536 * 1024**2, True, 'market_evaluation_over_limit:61x520:48000'),
    (339406848, 402653184, False, 'survivorship_unattested:includes_delisted,includes_suspended'),
])
def test_hosted_zero_attempt_refusals_fail_the_real_research_worker(
    tmp_path, monkeypatch, configured_owners, hosted_shape_context,
    demand_id, persona_id, rss, limit, attested, reason,
):
    import services.research.template_demand_search as search_module
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    monkeypatch.setattr(module, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))
    monkeypatch.setattr(search_module, 'process_rss_bytes', lambda *a: rss)
    monkeypatch.setattr(search_module, 'container_memory_limit_bytes', lambda *a: limit)
    if 'over_limit' in reason:  # A shorter history cannot buy a 61st symbol.
        monkeypatch.setattr(search_module, 'evaluation_cost', lambda *a: (61, 520))
    context = hosted_shape_context
    if attested:
        market = market_from_dataset(context['dataset'])
        market.update(includes_delisted=True, includes_suspended=True)  # test-only to reach guards
        context['dataset']['candidate_pool_market'] = market
    monkeypatch.setattr(module, '_template_search_context', lambda d: context)
    store = module.research_demand_store
    demand = store.open('tenant-dev', {**BODY, 'persona_id': persona_id})
    # Persist the two recorded identities in the local test store, using its normal row schema.
    demand['demand_id'] = demand_id
    demand.pop('created', None)
    store._save([demand])
    module._search_demand_templates([demand])
    run_id = module.store.list_runs()[0]['run_id']
    for worker in threading.enumerate():
        if worker.name == 'retrain-executor-' + run_id:
            worker.join(15)
            assert not worker.is_alive(), 'hosted-shape refusal did not terminate'
    run = module.store.get_run(run_id)
    assert run['status'] == module.store.get_task(run['task_id'])['status'] == 'failed', run
    if attested:
        assert run['rejection']['detail'] == 'template_search_unavailable:' + reason
    else:
        assert run['rejection']['detail'].startswith('template_search_unavailable:' + reason + ';')
    assert run['failed_step'] == 'template_search'
    assert run['template_search']['templates_attempted'] == 0
    assert run['template_search']['demand_ref'] == demand_id
    assert run['template_search']['attempts'] == {} and run['template_search']['excluded_by_reason'] == {}
    row, = store.list('tenant-dev', persona_id)
    assert row['status'] == 'open' and row['satisfied_by'] is None
    assert row['discovery']['template_search']['reason'] == run['rejection']['detail']
    assert not (tmp_path / 'trials.json').exists()


@pytest.mark.parametrize('guard', ['memory', 'cost'])
def test_guard_after_an_attempt_keeps_the_existing_partial_run_reason(tmp_path, monkeypatch, configured_owners, guard):
    import services.research.template_demand_search as search_module
    class Gate:
        def __init__(self):
            self.counts = {}
        def get_family_total_trial_count(self, family):
            return self.counts.get(family, 0)
        def record_family_trial(self, family):
            self.counts[family] = self.counts.get(family, 0) + 1
        def evaluate_candidate(self, request):
            return SimpleNamespace(passed=False, admission_status=SimpleNamespace(value='rejected'),
                                   to_dict=lambda: {'candidate_id': request.candidate_id})
    search, _, demand, _ = setup_search(tmp_path, gate=Gate(),
                                      templates=entries('qlib_alpha158:KMID', 'qlib_alpha158:ROC5'))
    readings = iter([1, 2**40] if guard == 'memory' else [1, 1])
    monkeypatch.setattr(search_module, 'process_rss_bytes', lambda *a: next(readings))
    monkeypatch.setattr(search_module, 'container_memory_limit_bytes', lambda *a: 2**30)
    costs = iter([(2, 680), (61, 520)])
    monkeypatch.setattr(search_module, 'evaluation_cost', lambda *a: next(costs))
    result = search.run(demand)['discovery']['template_search']
    assert result['templates_attempted'] == len(result['attempts']) == 1
    expected = (f'market_evaluation_over_memory:1099511627776+{EVALUATION_MEMORY_INCREMENT_BYTES}:1073741824'
                if guard == 'memory'
                else 'market_evaluation_over_limit:61x520:48000')
    assert result['reason'] == expected
    assert sum(search.gate.counts.values()) == 1
    # The Research executor keeps partial searches completed with their existing bare reason.
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    monkeypatch.setattr(module, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
    monkeypatch.setattr(search_module.TemplateDemandSearch, 'run',
                        lambda self, demand, *, checkpoint: self.store.record_template_search(
                            demand['tenant_id'], demand['demand_id'], result))
    demand = module.research_demand_store.open('tenant-a', BODY)
    module._search_demand_templates([demand])
    run_id = module.store.list_runs()[0]['run_id']
    for worker in threading.enumerate():
        if worker.name == 'retrain-executor-' + run_id:
            worker.join(10)
            assert not worker.is_alive()
    run = module.store.get_run(run_id)
    assert run['status'] == module.store.get_task(run['task_id'])['status'] == 'completed'
    assert run['outcome_reason'] == expected
    assert run['template_search']['templates_attempted'] == 1


@pytest.mark.parametrize('sessions', [521, 800])
def test_search_evaluates_the_full_hosted_window(tmp_path, monkeypatch, sessions):
    from services.research.alpha_replication import admission
    from services.research.template_demand_search import evaluation_cost

    search, _, demand, context = setup_search(tmp_path)
    # Replay the recorded OHLCV on a test calendar long enough to exercise the reader ceiling.
    ds = governed_view()
    rows = [r for r in ds['records'] if r['instrument'] == '2330.TW']
    days = [(date(2023, 1, 2) + timedelta(days=i * 3 // 2)).isoformat() for i in range(sessions)]
    symbols = [f'{7000 + i}.TW' for i in range(60)]
    ds['records'] = [
        dict(rows[(i + offset) % len(rows)], instrument=symbol, date=day, available_time=day + 'T08:00:00Z')
        for i, day in enumerate(days) for offset, symbol in enumerate(symbols)
    ]
    ds['candidate_pool_market'] = market_from_dataset(ds, root=tmp_path, classify_filers=False)
    ds['candidate_pool_market'].update(includes_delisted=True, includes_suspended=True)
    context.update(universe=symbols, dataset=ds)
    evaluated = []

    def capture(*, dataset, **kwargs):
        evaluated.append((dataset['dataset_id'], evaluation_cost(symbols, dataset), len(dataset['records'])))
        assert dataset['candidate_pool_market']['trading_sessions'] == days
        return SimpleNamespace(passed=False, admission_status=SimpleNamespace(value='rejected'),
                               to_dict=lambda: {'reason': 'stub_after_guards'})

    monkeypatch.setattr(admission, 'evaluate_template_candidate', capture)
    result = search.run(demand)['discovery']['template_search']
    assert result['templates_attempted'] == 1 and result['reason'] == 'search_completed'
    assert evaluated == [(ds['dataset_id'], (60, sessions), 60 * sessions)]
    receipt, = result['attempts'].values()
    assert receipt['boundary_symbols'] == 60 and receipt['family_trial_count'] == 1


def test_hosted_sixty_by_five_hundred_one_boundary_is_admitted_and_above_cap_fails_closed(tmp_path, monkeypatch):
    import services.research.template_demand_search as search_module
    from services.research.alpha_replication import admission
    from services.research.template_demand_search import (
        DEFAULT_MEMORY_LIMIT_BYTES, EVALUATION_MEMORY_INCREMENT_BYTES, MAX_EVALUATION_SYMBOL_DAYS,
    )
    assert 60 * 501 <= MAX_EVALUATION_SYMBOL_DAYS  # observed hosted 60x501 = 30,060 is admitted
    from services.research import governed_market_dataset as gmd
    assert MAX_EVALUATION_SYMBOL_DAYS == gmd.MAX_DATASET_SYMBOLS * gmd.settled_market_policy().window_days
    assert EVALUATION_MEMORY_INCREMENT_BYTES == 448 * 1024 * 1024
    assert EVALUATION_MEMORY_INCREMENT_BYTES >= 441_864_192  # exceeds observed cold-service 58x487 Eval 1 increment
    assert SEARCH_COLD_BYTES == 640 * 1024**2
    assert DEFAULT_MEMORY_LIMIT_BYTES == 1024 * 1024 * 1024  # conservative non-Dev fallback when cgroup is unreadable

    # Exact hosted 60x501 cost with Dev 1536 MiB cgroup cap passes both guards at idle (330.66 MiB) and post-eval-1 resting.
    search, store, demand, _ = setup_search(tmp_path / 'admit', templates=entries('qlib_alpha158:KMID'))
    compiled, evaluated = [], []
    real_compile = search_module.compile_template
    def spy_compile(*a, **kw):
        compiled.append(a[0]['template_id'])
        return real_compile(*a, **kw)
    def fake_evaluate(**kwargs):
        evaluated.append(kwargs['family_id'])
        return SimpleNamespace(passed=False, admission_status=SimpleNamespace(value='rejected'),
                               to_dict=lambda: {'reason': 'stub_after_guards'})
    monkeypatch.setattr(search_module, 'process_rss_bytes', lambda *a: 346_726_400)
    monkeypatch.setattr(search_module, 'container_memory_limit_bytes', lambda *a: 1536 * 1024 * 1024)
    monkeypatch.setattr(search_module, 'evaluation_cost', lambda *a: (60, 501))
    monkeypatch.setattr(search_module, 'compile_template', spy_compile)
    monkeypatch.setattr(admission, 'evaluate_template_candidate', fake_evaluate)
    admitted = search.run(demand)['discovery']['template_search']
    assert admitted['reason'] == 'search_completed'
    assert admitted['templates_attempted'] == 1
    assert compiled == ['qlib_alpha158:KMID'] and len(evaluated) == 1

    # Conservative 1024 MiB fallback outside Dev refuses a 2nd eval at 536 MiB resting before compile or trial.
    search_mem, _, demand_mem, _ = setup_search(tmp_path / 'refuse_mem', templates=entries('qlib_alpha158:KMID'))
    compiled.clear()
    evaluated.clear()
    resting_536 = 536 * 1024 * 1024
    monkeypatch.setattr(search_module, 'process_rss_bytes', lambda *a: resting_536)
    monkeypatch.setattr(search_module, 'container_memory_limit_bytes', lambda *a: DEFAULT_MEMORY_LIMIT_BYTES)
    refused_mem = search_mem.run(demand_mem)['discovery']['template_search']
    assert refused_mem['reason'] == (
        f'template_search_unavailable:market_evaluation_over_memory:{resting_536}+{SEARCH_COLD_BYTES}:{DEFAULT_MEMORY_LIMIT_BYTES}'
    )
    assert refused_mem['templates_attempted'] == 0 and refused_mem['attempts'] == {}
    assert compiled == [] and evaluated == []
    assert not (tmp_path / 'refuse_mem' / 'trials.json').exists()

    # Above-cap symbol-day boundary (60x801) fails closed before compile or trial without truncation.
    search_over, _, demand_over, _ = setup_search(tmp_path / 'refuse', templates=entries('qlib_alpha158:KMID'))
    compiled.clear()
    evaluated.clear()
    monkeypatch.setattr(search_module, 'process_rss_bytes', lambda *a: 346_726_400)
    monkeypatch.setattr(search_module, 'container_memory_limit_bytes', lambda *a: 1536 * 1024 * 1024)
    monkeypatch.setattr(search_module, 'evaluation_cost', lambda *a: (60, 801))
    refused = search_over.run(demand_over)['discovery']['template_search']
    assert refused['reason'] == f'template_search_unavailable:market_evaluation_over_limit:60x801:{MAX_EVALUATION_SYMBOL_DAYS}'
    assert refused['templates_attempted'] == 0 and refused['attempts'] == {}
    assert compiled == [] and evaluated == []
    assert not (tmp_path / 'refuse' / 'trials.json').exists()


# --- SCREEN-BACKTEST-NON-TRADED-NO-FILL-20261202: execution-only status carried into candidate_pool_market.v1 ---

def _market_with_owner(monkeypatch, tmp_path, non_traded, *, reader=None):
    import services.research.template_demand_search as module
    dataset = governed_view()
    days = sorted({r['date'] for r in dataset['records']})
    owner = _owner_window(days)
    if non_traded is not None:
        owner['suspended']['non_traded'] = non_traded
    monkeypatch.setattr(module, 'attest_daily_bars_window', lambda root, sessions, **kwargs: owner)
    if reader is not None:
        import services.source_ingestion.corporate_action_reader as source
        monkeypatch.setattr(source, 'read_corporate_actions', reader)
    return market_from_dataset(dataset, root=tmp_path), days


def test_market_carries_the_per_session_non_traded_map_and_the_reader_halt_windows(monkeypatch, tmp_path):
    seen = []

    def reader(root, symbols, first, last, **kwargs):
        seen.append((symbols, first, last))
        return {"actions": [{"action_id": "TWSE:2317:split:2026-09-10", "revision_id": 3}],
                "halt_windows": [{"action_id": "TWSE:2317:split:2026-09-10", "symbol": "2317", "venue": "TWSE",
                                  "halt_start": "2026-09-03", "resume_date": "2026-09-10"}]}

    days = sorted({r['date'] for r in governed_view()['records']})
    owner = {"sessions": {days[1]: {"TWSE": {"ref": "page+twtawu", "no_close_row": ["2317.TWSE"],
                                             "suspension_record": ["2317.TWSE", "2330.TWSE"]}}},
             "status_unknown": {"TPEx": days[:2]}}
    market, days = _market_with_owner(monkeypatch, tmp_path, owner, reader=reader)
    assert market["non_traded_sessions"] == {
        "schema_version": "non_traded_sessions.v1", "status": "known",
        "sessions": {days[1]: {"2317.TW": {"inputs": ["no_close_row", "suspension_record"], "ref": "page+twtawu"},
                               "2330.TW": {"inputs": ["suspension_record"], "ref": "page+twtawu"}}},
        "status_unknown": {"TWO": days[:2]}}
    assert market["corporate_action_halts"] == {
        "schema_version": "corporate_action_halts.v1", "status": "known",
        "windows": [{"symbol": "2317.TW", "halt_start": "2026-09-03", "resume_date": "2026-09-10",
                     "action_id": "TWSE:2317:split:2026-09-10", "ref": "tw_corporate_action/TWSE:2317:split:2026-09-10#rev3"}]}
    # one read per <=800-day span, inclusive and contiguous over the window; venue-qualified codes only
    assert seen[0][1] == days[0] and seen[-1][2] == days[-1] and len(seen) == 2
    assert all(b[1] == (date.fromisoformat(a[2]) + timedelta(days=1)).isoformat() for a, b in zip(seen, seen[1:]))
    assert all(s.endswith(".TWSE") for call in seen for s in call[0])


def test_missing_or_unreadable_status_is_unknown_never_traded(monkeypatch, tmp_path):
    def broken(*args, **kwargs):
        from services.source_ingestion.corporate_action_reader import CorporateActionUnavailable
        raise CorporateActionUnavailable("official corporate-action store has not been ingested")

    market, _ = _market_with_owner(monkeypatch, tmp_path, None, reader=broken)
    assert market["non_traded_sessions"]["status"] == "unknown" and market["non_traded_sessions"]["sessions"] == {}
    assert market["corporate_action_halts"] == {
        "schema_version": "corporate_action_halts.v1", "status": "unknown", "windows": [],
        "reason": "corporate_action_read_error:CorporateActionUnavailable"}


def test_corporate_action_reader_timeout_fails_closed(monkeypatch, tmp_path):
    import threading
    import services.research.template_demand_search as module

    release = threading.Event()
    monkeypatch.setattr(module, 'CORPORATE_ACTION_READ_TIMEOUT_SECONDS', 0.05)
    monkeypatch.setattr(module._corporate_action_halts, '__defaults__', (0.05,))
    market, _ = _market_with_owner(monkeypatch, tmp_path, None,
                                   reader=lambda *a, **k: release.wait(5) or {"actions": [], "halt_windows": []})
    release.set()
    assert market["corporate_action_halts"]["status"] == "unknown"
    assert market["corporate_action_halts"]["reason"] == "corporate_action_read_timeout"


# --- TEMPLATE-SEARCH-WINDOW-ENDS-PREVIOUS-DAY-20261203: the search window ends at the settled end day ---

def _settled_market(root, last: str, *, count: int = 530, holidays: tuple = (), null_day: str | None = None) -> list[str]:
    """A fixture daily_bars store of ``count`` weekday sessions ending at ``last`` (minus ``holidays``); each
    session's bars are available at 08:00Z of that day, so the newest session is stored and readable by 10:00Z.
    Default count=530 spans >=740 calendar days so settled-day tests satisfy the 480-bar/730-day PIT floor."""
    from services.research.tests.test_governed_market_dataset import row
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    store, days, day = DailyBarsStore(root), [], date.fromisoformat(last)
    while len(days) < count:
        if day.weekday() < 5 and day.isoformat() not in holidays:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    days.sort()
    for i, d in enumerate(days):
        rows = [row(s, d, 100.0 + i, available=datetime.fromisoformat(d + 'T08:00:00+00:00'))
                for s in ('2330.TW', '2317.TW')]
        if d == null_day:
            rows[0]['available_time'] = None  # a stored data defect: no available_time
        store.write_day(d, rows, ingest_run_id='r-' + d)
    persist_verified_actions(root, [])
    return days


def _load_at(monkeypatch, tmp_path, as_of: datetime):
    pytest.importorskip('pyarrow')
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(tmp_path / 'store'))
    monkeypatch.setattr(module, 'utc_now',
                        lambda: as_of.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z'))
    return module._load_template_search_governed_dataset({'demand_id': 'demand-window'})


@pytest.mark.parametrize('as_of, stored_through, holidays, end_day, window_end', [
    # 10:00Z on Wednesday D with D's bars stored: the window ends at D-1 (D's suspension coverage lands D+1 01:00Z).
    (datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc), '2026-12-02', (), '2026-12-01', '2026-12-01'),
    # 00:30Z on D+1: the window ends at D.
    (datetime(2026, 12, 3, 0, 30, tzinfo=timezone.utc), '2026-12-02', (), '2026-12-02', '2026-12-02'),
    # Monday 10:00Z with Monday's bars stored: the previous Friday's session.
    (datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc), '2026-11-30', (), '2026-11-29', '2026-11-27'),
    # The day after a holiday (Thursday 2026-11-26 closed): the last trading session before it.
    (datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc), '2026-11-27', ('2026-11-26',), '2026-11-26', '2026-11-25'),
])
def test_template_search_window_ends_at_the_settled_end_day(tmp_path, monkeypatch, as_of, stored_through,
                                                              holidays, end_day, window_end):
    days = _settled_market(tmp_path / 'store', stored_through, holidays=holidays)
    dataset = _load_at(monkeypatch, tmp_path, as_of)
    boundary = dataset['market_boundary']
    assert boundary['end_day'] == end_day
    assert boundary['window_end'] == window_end and boundary['as_of'] == as_of.isoformat()
    assert dataset['dataset_id'].startswith('gmd-' + window_end + '-')
    assert max(r['date'] for r in dataset['records']) == window_end
    assert [d for d in days if d <= end_day] == sorted({r['date'] for r in dataset['records']})


def test_template_search_refuses_a_stale_store_against_the_end_day(tmp_path, monkeypatch):
    _settled_market(tmp_path / 'store', '2026-11-20')
    # End day 2026-12-01 is 11 days after the newest stored session (limit 7): refused, never widened.
    with pytest.raises(ValueError, match=r'^daily_bars_store_stale: newest stored day 2026-11-20 is 11 days '
                                         r'before 2026-12-01 \(limit 7\)'):
        _load_at(monkeypatch, tmp_path, datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc))
    # Within the limit (7 days before 2026-11-27) it still binds.
    assert _load_at(monkeypatch, tmp_path, datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc))[
        'market_boundary']['window_end'] == '2026-11-20'


def test_template_search_attests_exactly_the_trimmed_window(tmp_path, monkeypatch):
    import services.research.template_demand_search as module
    days = _settled_market(tmp_path / 'store', '2026-12-02')
    dataset = _load_at(monkeypatch, tmp_path, datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc))
    calls = []

    def attest(root, sessions, *, symbols=None):
        calls.append((root, list(sessions)))
        return _owner_window(sessions)

    monkeypatch.setattr(module, 'attest_daily_bars_window', attest)
    market = market_from_dataset(dataset, root=tmp_path / 'store')
    trimmed = [d for d in days if d <= '2026-12-01']
    assert calls == [(tmp_path / 'store', trimmed)] and '2026-12-02' not in calls[0][1]
    assert market['survivorship_attestation']['window'] == {
        'first': trimmed[0], 'last': '2026-12-01', 'sessions': len(trimmed)}
    assert market['includes_delisted'] is market['includes_suspended'] is True


def test_template_search_records_the_end_day_next_to_the_survivorship_window(tmp_path, monkeypatch, configured_owners):
    import services.research.template_demand_search as search_mod
    pytest.importorskip('pyarrow')
    days = _settled_market(tmp_path / 'store', '2026-12-02')
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(tmp_path / 'store'))
    monkeypatch.setenv('ALPHA_REPLICATION_DATA_DIR', str(tmp_path / 'alpha'))
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    monkeypatch.setattr(module, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
    monkeypatch.setattr(module, 'utc_now', lambda: '2026-12-02T10:00:00Z')
    monkeypatch.setattr(module, '_retrain_call', lambda **kw: (
        {'tenant_id': 'tenant-a', 'persona_id': BODY['persona_id'], 'metadata': {}}
        if kw['service'] == 'persona' else []))
    attested_sessions = []

    def attest(root, sessions, *, symbols=None):
        attested_sessions.append(list(sessions))
        return _owner_window(sessions)

    monkeypatch.setattr(search_mod, 'attest_daily_bars_window', attest)
    demand = module.research_demand_store.open('tenant-a', BODY)
    module._search_demand_templates([demand])
    run_id = module.store.list_runs()[0]['run_id']
    for t in threading.enumerate():
        if t.name == 'retrain-executor-' + run_id:
            t.join(30)
            assert not t.is_alive()
    trimmed = [d for d in days if d <= '2026-12-01']
    assert attested_sessions == [trimmed] and '2026-12-02' not in attested_sessions[0]
    demand_surv = module.research_demand_store.list('tenant-a')[0]['discovery']['template_search']['survivorship']
    run_surv = module.store.get_run(run_id)['template_search']['survivorship']
    for surv in (demand_surv, run_surv):
        assert surv['end_day'] == '2026-12-01'
        assert surv['window'] == {'first': trimmed[0], 'last': '2026-12-01', 'sessions': len(trimmed)}
        assert surv['includes_delisted'] is surv['includes_suspended'] is True


def test_template_search_retrain_dataset_loader_override_is_unchanged(tmp_path, monkeypatch):
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    sentinel = {'dataset_id': 'custom-fixture', 'records': []}
    seen = []
    monkeypatch.setattr(module, '_RETRAIN_DATASET_LOADER', lambda parent, params: seen.append((parent, params)) or sentinel)
    assert module._load_template_search_governed_dataset({'demand_id': 'demand-custom'}) is sentinel
    assert seen == [({'strategy_id': 'demand-custom'}, {})]


def test_template_search_same_run_restart_across_utc_midnight_preserves_run_as_of(
    tmp_path, monkeypatch, configured_owners
):
    """Exact startup-selection and loader regression for DEC03_8334_CFC_REOPEN_EXACT_RESTART_REPRO_AND_SCOPE:
    restarting the same running rrun-* across UTC midnight preserves its persisted created_at as-of time
    (choosing end_day 2026-12-02 both before and after midnight), while a newly created retry run after
    midnight uses its own new created_at (2026-12-03)."""
    import services.research.template_demand_search as search_mod
    pytest.importorskip('pyarrow')

    days = _settled_market(tmp_path / 'store', '2026-12-03')
    trimmed_1202 = [d for d in days if d <= '2026-12-02']
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(tmp_path / 'store'))
    monkeypatch.setenv('ALPHA_REPLICATION_DATA_DIR', str(tmp_path / 'alpha'))
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))

    research_dir = str(tmp_path / 'research')
    run_id = 'rrun-local-same-id'
    created_at = '2026-12-03T23:59:45Z'
    expected_as_of = '2026-12-03T23:59:45+00:00'

    def _seed_running_run(mod, demand_row):
        task = mod.store.get_task('rtask-local-same-id') or {
            'id': 'rtask-local-same-id', 'task_id': 'rtask-local-same-id',
            'title': 'Search registered templates for ' + demand_row['demand_id'],
            'objective': 'Compile mandate-compatible templates through the replication gate',
            'actor_id': 'persona-pool-cycle', 'status': 'running',
            'constraints': {'tenant_id': 'tenant-a', 'persona_id': BODY['persona_id']},
            'created_at': created_at, 'updated_at': created_at,
        }
        mod.store.put_task(task)
        run = {
            'id': run_id, 'run_id': run_id, 'task_id': task['task_id'],
            'adapter': 'template_demand_gate', 'requested_mode': 'replication_gate',
            'dispatch_mode': 'replication_gate', 'production_activation': 'disabled',
            'status': 'running', 'tenant_id': 'tenant-a', 'created_by': 'persona-pool-cycle',
            'paper_only': True, 'attempt_number': 1, 'parent_run_id': None, 'root_run_id': run_id,
            'parameters': {'action_type': 'template_search', 'tenant_id': 'tenant-a',
                           'persona_id': BODY['persona_id'], 'demand_id': demand_row['demand_id']},
            'created_at': created_at, 'updated_at': created_at, 'events': [],
            'artifact_refs': [], 'proposal_refs': [], 'registry_writebacks': [],
        }
        mod.store.put_run(run)
        return run

    def _run_startup_pass(wall_clock_iso: str):
        mod = _load_service_module(data_dir=research_dir)
        monkeypatch.setattr(mod, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
        monkeypatch.setattr(mod, 'utc_now', lambda: wall_clock_iso)
        monkeypatch.setattr(mod, "_persona_startup_readiness", lambda *_: None)
        monkeypatch.setattr(mod, '_retrain_call', lambda **kw: (
            {'tenant_id': 'tenant-a', 'persona_id': BODY['persona_id'], 'metadata': {}}
            if kw['service'] == 'persona' else []))
        existing_demands = mod.research_demand_store.list('tenant-a', BODY['persona_id'])
        demand_row = existing_demands[0] if existing_demands else mod.research_demand_store.open('tenant-a', BODY)
        _seed_running_run(mod, demand_row)

        observed = {}
        orig_loader = mod._load_template_search_governed_dataset

        def _spy_loader(target_demand, *args, **kwargs):
            ds = orig_loader(target_demand, *args, **kwargs)
            observed['dataset_id'] = ds['dataset_id']
            observed['as_of'] = ds['market_boundary']['as_of']
            observed['end_day'] = ds['market_boundary']['end_day']
            observed['window_end'] = ds['market_boundary']['window_end']
            return ds

        monkeypatch.setattr(mod, '_load_template_search_governed_dataset', _spy_loader)
        attested_sessions = []
        monkeypatch.setattr(search_mod, 'attest_daily_bars_window',
                            lambda root, sessions, **kwargs: attested_sessions.append(list(sessions)) or _owner_window(sessions))

        mod.resume_retrain_runs()
        for t in threading.enumerate():
            if t.name == 'retrain-executor-' + run_id:
                t.join(30)
                assert not t.is_alive()
        run_record = mod.store.get_run(run_id)
        observed['attested_sessions'] = attested_sessions
        observed['run_survivorship'] = run_record['template_search']['survivorship']
        observed['demand_survivorship'] = mod.research_demand_store.list('tenant-a')[0]['discovery']['template_search']['survivorship']
        observed['created_at'] = run_record['created_at']
        return mod, demand_row, observed

    # Pass 1: startup resume before UTC midnight (2026-12-03T23:59:59Z) -> end_day 2026-12-02.
    _, _, before_midnight = _run_startup_pass('2026-12-03T23:59:59Z')
    assert before_midnight['created_at'] == created_at
    assert before_midnight['as_of'] == expected_as_of
    assert before_midnight['end_day'] == '2026-12-02'
    assert before_midnight['window_end'] == '2026-12-02'
    assert before_midnight['attested_sessions'] == [trimmed_1202]
    assert '2026-12-03' not in before_midnight['attested_sessions'][0]
    assert before_midnight['run_survivorship']['end_day'] == '2026-12-02'
    assert before_midnight['demand_survivorship']['end_day'] == '2026-12-02'

    # Pass 2: process restart after UTC midnight (2026-12-04T00:00:01Z) with identical run_id & created_at.
    restarted_mod, demand_row, after_midnight = _run_startup_pass('2026-12-04T00:00:01Z')
    assert after_midnight['created_at'] == created_at
    assert after_midnight['as_of'] == expected_as_of
    assert after_midnight['end_day'] == '2026-12-02'
    assert after_midnight['window_end'] == '2026-12-02'
    assert after_midnight['dataset_id'] == before_midnight['dataset_id']
    assert after_midnight['attested_sessions'] == [trimmed_1202]
    assert '2026-12-03' not in after_midnight['attested_sessions'][0]
    assert after_midnight['run_survivorship']['end_day'] == '2026-12-02'
    assert after_midnight['demand_survivorship']['end_day'] == '2026-12-02'

    # Direct loader call while the same running run exists in Research run state also preserves its created_at.
    _seed_running_run(restarted_mod, demand_row)
    direct_ds = restarted_mod._load_template_search_governed_dataset(demand_row)
    assert direct_ds['market_boundary']['as_of'] == expected_as_of
    assert direct_ds['market_boundary']['end_day'] == '2026-12-02'
    assert direct_ds['market_boundary']['window_end'] == '2026-12-02'
    assert direct_ds['dataset_id'] == before_midnight['dataset_id']

    # A brand-new retry run created after UTC midnight uses its own new created_at -> end_day 2026-12-03.
    restarted_mod._finish_run(run_id, 'failed', 'simulated crash', 'research-orchestrator')
    retry_attested = []
    monkeypatch.setattr(search_mod, 'attest_daily_bars_window',
                        lambda root, sessions, **kwargs: retry_attested.append(list(sessions)) or _owner_window(sessions))
    verified_actor = restarted_mod._authenticated_run_retry_actor("Bearer operator-1:operator", "tenant-a")
    retry_run = restarted_mod.retry_run(
        run_id,
        restarted_mod.RetryRunBody(reason="Retry template search after UTC midnight"),
        verified_actor=verified_actor,
    )
    assert retry_run['created_at'] == '2026-12-04T00:00:01Z'
    for t in threading.enumerate():
        if t.name == 'retrain-executor-' + retry_run['run_id']:
            t.join(30)
            assert not t.is_alive()
    assert retry_attested == [days]
    assert restarted_mod.store.get_run(retry_run['run_id'])['template_search']['survivorship']['end_day'] == '2026-12-03'


def _established_tw_sessions(first: str = '2024-11-11', last: str = '2026-12-02', target_count: int = 501) -> list[str]:
    """Deterministic Taiwan-like trading calendar (~244 sessions/year, 501 sessions over 751 calendar days)."""
    weekdays = []
    d = date.fromisoformat(first)
    end = date.fromisoformat(last)
    while d <= end:
        if d.weekday() < 5:
            weekdays.append(d.isoformat())
        d += timedelta(days=1)
    assert len(weekdays) >= target_count
    drop = len(weekdays) - target_count
    if drop == 0:
        return weekdays
    # Remove evenly spaced interior holidays while keeping first and last fixed (exact 751 calendar-day span).
    interior = len(weekdays) - 2
    skip_indices = {1 + (k * interior) // drop for k in range(drop)}
    sessions = [day for idx, day in enumerate(weekdays) if idx not in skip_indices]
    assert sessions[0] == first and sessions[-1] == last and len(sessions) == target_count
    return sessions


def test_template_search_keeps_default_symbol_read_cap_without_pit_rescan(tmp_path, monkeypatch):
    """Template search applies the replication-gate 480-bar / 730-day policy before liquidity ranking and
    keeps full bar reads strictly capped at 60 symbols ([20, 20, 20]) with zero replacement reads."""
    pytest.importorskip('pyarrow')
    from services.research import governed_market_dataset as gmd
    from services.research.replication.gate_config import GateConfig
    from services.research.tests.test_governed_market_dataset import row
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    as_of = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
    store = DailyBarsStore(tmp_path / 'store')
    days = _established_tw_sessions('2024-11-11', '2026-12-02', target_count=501)
    symbols = [f'S{i:03d}.TW' for i in range(65)]
    for i, day in enumerate(days):
        avail = datetime.fromisoformat(day + 'T08:00:00+00:00')
        store.write_day(
            day,
            [row(sym, day, 100.0 + i * 0.1, traded_value=500_000_000.0 - idx * 1_000_000.0, available=avail)
             for idx, sym in enumerate(symbols)],
            ingest_run_id='r-' + day,
        )
    persist_verified_actions(tmp_path / 'store', [])

    dataset_read_batch_sizes = []
    orig_reader = gmd._reader

    class _CountingReader:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def read_range(self, syms, start, end, **kwargs):
            cols = kwargs.get('columns') or ()
            if 'open' in cols:
                dataset_read_batch_sizes.append(len(list(syms)))
            return self._inner.read_range(syms, start, end, **kwargs)

    monkeypatch.setattr(gmd, '_reader', lambda root: _CountingReader(orig_reader(root)))
    dataset = _load_at(monkeypatch, tmp_path, as_of)
    assert dataset['market_boundary']['end_day'] == '2026-12-02'
    expected_policy = gmd.MarketPolicy(
        min_history_days=GateConfig.DEFAULT_MIN_PIT_HISTORY_BARS,
        min_history_calendar_days=GateConfig.DEFAULT_MIN_PIT_HISTORY_DAYS,
    )
    assert expected_policy.min_history_days == 480
    assert expected_policy.min_history_calendar_days == 730
    assert dataset['market_boundary']['policy'] == expected_policy.as_dict()
    assert sum(dataset_read_batch_sizes) == gmd.MAX_DATASET_SYMBOLS == 60
    assert dataset_read_batch_sizes == [20, 20, 20]


def test_template_search_excludes_three_short_high_liquidity_names_and_reads_at_most_60(tmp_path, monkeypatch):
    """Acceptance 5 (1): mirrors hosted Dev 2024-11-11..2026-12-02 where three newly listed high-liquidity
    securities (00406A 117b/174d, 7769 245b/370d, 00981A 372b/554d) outrank established names by traded value.
    Template search excludes them on _list_stats before liquidity ranking, promotes the next three eligible
    names into the top 60 in unchanged liquidity order, reads at most 60 symbols of full bars, and preserves
    other consumers' default governed boundary and raw gmd- snapshot verification."""
    pytest.importorskip('pyarrow')
    from services.research import governed_market_dataset as gmd
    from services.research.tests.test_governed_market_dataset import row
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    as_of = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
    store_root = tmp_path / 'store'
    store = DailyBarsStore(store_root)
    days = _established_tw_sessions('2024-11-11', '2026-12-02', target_count=501)

    short_specs = {
        '00406A.TWSE': (117, 9_900_000_000.0),  # rank #1 liquidity, 117 bars (~174 calendar days)
        '7769.TWSE': (245, 9_800_000_000.0),    # rank #2 liquidity, 245 bars (~370 calendar days)
        '00981A.TWSE': (372, 9_700_000_000.0),  # rank #3 liquidity, 372 bars (~554 calendar days)
    }
    established = [f'{2000 + i}.TWSE' for i in range(63)]
    for i, day in enumerate(days):
        avail = datetime.fromisoformat(day + 'T08:00:00+00:00')
        day_rows = [
            row(sym, day, 100.0 + i * 0.05, traded_value=5_000_000_000.0 - idx * 50_000_000.0, available=avail)
            for idx, sym in enumerate(established)
        ]
        for sym, (bar_count, tv) in short_specs.items():
            if i >= len(days) - bar_count:
                day_rows.append(row(sym, day, 50.0 + i * 0.05, traded_value=tv, available=avail))
        store.write_day(day, day_rows, ingest_run_id='r-' + day)
    persist_verified_actions(store_root, [])

    full_read_symbols = []
    liquidity_read_symbols = []
    orig_reader = gmd._reader

    class _SpyReader:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def read_range(self, syms, start, end, **kwargs):
            cols = kwargs.get('columns') or ()
            if 'open' in cols:
                full_read_symbols.extend(list(syms))
            elif 'traded_value' in cols:
                liquidity_read_symbols.extend(list(syms))
            return self._inner.read_range(syms, start, end, **kwargs)

    monkeypatch.setattr(gmd, '_reader', lambda root: _SpyReader(orig_reader(root)))
    dataset = _load_at(monkeypatch, tmp_path, as_of)

    # All three short high-liquidity securities are excluded before liquidity reads.
    for short_sym in short_specs:
        assert dataset['boundary_exclusions'][short_sym].startswith('too_short_history:')
        assert short_sym not in liquidity_read_symbols
        assert short_sym not in full_read_symbols

    # The next three eligible names (indices 57, 58, 59 -> 2057..2059.TWSE) are selected in liquidity order
    # within the 60-symbol full-bar read cap; 2060..2062.TWSE stay outside the top 60.
    expected_top_60 = established[:60]
    assert full_read_symbols == expected_top_60
    assert len(full_read_symbols) == 60
    assert {r['instrument'] for r in dataset['records']} == set(expected_top_60)
    assert all(s in full_read_symbols for s in established[57:60])
    assert all(s not in full_read_symbols for s in established[60:])

    # Other consumers' default governed boundary is untouched (still includes the 3 short names >= 60 bars)
    # and its raw gmd- snapshot id still verifies under default MarketPolicy().
    monkeypatch.setattr(gmd, '_reader', orig_reader)
    default_boundary = gmd.build_market_boundary(store_root, end_date='2026-12-02', now=as_of)
    for short_sym in short_specs:
        assert short_sym in default_boundary.symbols
    assert gmd.select_market_symbols(default_boundary)[:3] == ['00406A.TWSE', '7769.TWSE', '00981A.TWSE']
    assert gmd.verify_snapshot(default_boundary.snapshot_id, store_root)
    assert default_boundary.snapshot_id != dataset['dataset_id']


def test_template_search_refuses_late_available_time_without_extra_reads_or_trial(
    tmp_path, monkeypatch, configured_owners
):
    """Acceptance 5 (2): when a top-60 selected symbol passes _list_stats (stored count & span) but loses
    enough bars to the normal available_time filter to drop below 480 PIT bars or 730 calendar days,
    template search fails closed with insufficient_pit_history without reading any replacement symbol
    beyond the 60 read cap and without spending a family trial."""
    pytest.importorskip('pyarrow')
    from services.research import governed_market_dataset as gmd
    from services.research.tests.test_governed_market_dataset import row
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    as_of = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
    late = as_of + timedelta(hours=4)
    days = _established_tw_sessions('2024-11-11', '2026-12-02', target_count=501)
    symbols = [f'{3000 + i}.TWSE' for i in range(65)]

    # Case A: top-ranked symbol 3000.TWSE has 25 early bars with available_time > as_of -> 476 PIT bars (< 480).
    store_root = tmp_path / 'store_late_bars'
    store = DailyBarsStore(store_root)
    for i, day in enumerate(days):
        avail = datetime.fromisoformat(day + 'T08:00:00+00:00')
        store.write_day(
            day,
            [row(sym, day, 100.0 + i * 0.05, traded_value=5_000_000_000.0 - idx * 50_000_000.0,
                 available=late if (sym == '3000.TWSE' and i < 25) else avail)
             for idx, sym in enumerate(symbols)],
            ingest_run_id='r-' + day,
        )
    persist_verified_actions(store_root, [])

    full_read_batches = []
    full_read_symbols = []
    orig_reader = gmd._reader

    class _CountingReader:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def read_range(self, syms, start, end, **kwargs):
            cols = kwargs.get('columns') or ()
            if 'open' in cols:
                batch = list(syms)
                full_read_batches.append(len(batch))
                full_read_symbols.extend(batch)
            return self._inner.read_range(syms, start, end, **kwargs)

    monkeypatch.setattr(gmd, '_reader', lambda root: _CountingReader(orig_reader(root)))
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(store_root))
    monkeypatch.setenv('ALPHA_REPLICATION_DATA_DIR', str(tmp_path / 'alpha'))
    monkeypatch.setenv('RESEARCH_REPLICATION_TRIAL_COUNTER_PATH', str(tmp_path / 'trials.json'))

    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    monkeypatch.setattr(module, 'ALPHA_REPLICATION_DATA_DIR', tmp_path / 'alpha')
    monkeypatch.setattr(module, 'utc_now', lambda: '2026-12-03T10:00:00Z')
    monkeypatch.setattr(module, '_retrain_call', lambda **kw: (
        {'tenant_id': 'tenant-a', 'persona_id': BODY['persona_id'], 'metadata': {}}
        if kw['service'] == 'persona' else entries('qlib_alpha158:KMID')))

    demand = module.research_demand_store.open('tenant-a', BODY)
    module._search_demand_templates([demand])
    run_id = module.store.list_runs()[0]['run_id']
    for t in threading.enumerate():
        if t.name == 'retrain-executor-' + run_id:
            t.join(30)
            assert not t.is_alive()

    run = module.store.get_run(run_id)
    assert run['status'] == 'failed'
    ts = module.research_demand_store.list('tenant-a')[0]['discovery']['template_search']
    assert ts['templates_attempted'] == 0 and ts['attempts'] == {}
    assert not (tmp_path / 'trials.json').exists()
    assert 'insufficient_pit_history' in ts['reason']
    assert '3000.TWSE (476b/' in ts['reason']
    assert ts['reason'] == run['rejection']['detail']
    # Strictly at most 60 symbols read; zero replacement reads of symbols 3060..3064.
    assert full_read_batches == [20, 20, 20]
    assert len(full_read_symbols) == 60
    assert all(s not in full_read_symbols for s in symbols[60:])

    # Case B: top-ranked symbol keeps >= 480 PIT bars (483 bars) after late-availability filter on earliest
    # 18 sessions, but its earliest visible PIT date shifts forward so calendar span drops below 730 days.
    store_span_root = tmp_path / 'store_late_span'
    store_span = DailyBarsStore(store_span_root)
    for i, day in enumerate(days):
        avail = datetime.fromisoformat(day + 'T08:00:00+00:00')
        store_span.write_day(
            day,
            [row(sym, day, 100.0 + i * 0.05, traded_value=5_000_000_000.0 - idx * 50_000_000.0,
                 available=late if (sym == '3000.TWSE' and i < 18) else avail)
             for idx, sym in enumerate(symbols[:5])],
            ingest_run_id='r-' + day,
        )
    persist_verified_actions(store_span_root, [])
    full_read_batches.clear()
    full_read_symbols.clear()
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(store_span_root))
    with pytest.raises(ValueError, match=r'^insufficient_pit_history: 1/5 selected symbols fail PIT history.*3000\.TWSE \(483b/'):
        module._load_template_search_governed_dataset({'demand_id': 'demand-late-span'}, as_of=as_of)
    assert full_read_batches == [5]


def test_template_search_real_established_calendar_behavior_and_adjusted_prices(tmp_path, monkeypatch):
    """Acceptance 5 (3) & Acceptance 4: verifies real established Taiwan calendar behavior (including
    occasional non-traded days like 0050=495b/751d and 2327=494b/751d, exact 480b/730d boundary, <480b
    rejection, and dense >=480b/<730d calendar-span rejection) plus recorded TWSE bars with #8334 settled
    end-day and #8337 split-adjusted prices intact."""
    pytest.importorskip('pyarrow')
    import math
    from services.research import governed_market_dataset as gmd
    from services.research.tests.test_governed_market_dataset import row, store_from_records
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    # Part 1: 751-calendar-day Taiwan-like schedule (2024-11-11..2026-12-02, 501 sessions).
    as_of = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
    store_root = tmp_path / 'calendar_store'
    store = DailyBarsStore(store_root)
    days = _established_tw_sessions('2024-11-11', '2026-12-02', target_count=501)
    # Find the earliest index whose span to 2026-12-02 is < 730 days (first date > 2024-12-03).
    short_span_start_idx = next(
        idx for idx, d in enumerate(days) if (date.fromisoformat('2026-12-02') - date.fromisoformat(d)).days < 730
    )
    # Ensure short-span symbol STILL has >= 480 bars so only the 730-calendar-day threshold catches it.
    assert len(days) - short_span_start_idx >= 480

    # Exact-boundary symbol: starts at the last session giving >= 730 calendar days, skips interior sessions to land on 480 bars.
    exact_start_idx = short_span_start_idx - 1
    exact_span_days = (date.fromisoformat('2026-12-02') - date.fromisoformat(days[exact_start_idx])).days
    assert exact_span_days >= 730
    exact_available = len(days) - exact_start_idx
    exact_drop = set(range(exact_start_idx + 1, exact_start_idx + 1 + (exact_available - 480)))
    short_bars_drop = set(range(1, 1 + (len(days) - 479)))  # 479 bars over full 751 calendar days
    halted_0050_drop = {10, 11, 12, 13, 14, 15}  # 495 bars over 751 calendar days (matches real hosted 0050)

    for i, day in enumerate(days):
        avail = datetime.fromisoformat(day + 'T08:00:00+00:00')
        day_rows = [row('2330.TWSE', day, 1000.0 + i, traded_value=50_000_000_000.0, available=avail)]
        if i not in halted_0050_drop:
            day_rows.append(row('0050.TWSE', day, 190.0 + i * 0.1, traded_value=10_000_000_000.0, available=avail))
        if i >= exact_start_idx and i not in exact_drop:
            day_rows.append(row('EXACT480.TWSE', day, 80.0 + i * 0.1, traded_value=8_000_000_000.0, available=avail))
        if i not in short_bars_drop:
            day_rows.append(row('SHORT479.TWSE', day, 70.0 + i * 0.1, traded_value=9_000_000_000.0, available=avail))
        if i >= short_span_start_idx:
            day_rows.append(row('SHORTSPAN.TWSE', day, 60.0 + i * 0.1, traded_value=9_500_000_000.0, available=avail))
        store.write_day(day, day_rows, ingest_run_id='r-' + day)
    persist_verified_actions(store_root, [])

    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(store_root))
    module = _load_service_module(data_dir=str(tmp_path / 'research_cal'))
    ds = module._load_template_search_governed_dataset({'demand_id': 'demand-cal'}, as_of=as_of)
    included = {r['instrument'] for r in ds['records']}
    assert included == {'2330.TWSE', '0050.TWSE', 'EXACT480.TWSE'}
    assert ds['boundary_exclusions']['SHORT479.TWSE'] == 'too_short_history: 479 bars, need 480'
    assert ds['boundary_exclusions']['SHORTSPAN.TWSE'].startswith('too_short_history: ')
    assert 'calendar days' in ds['boundary_exclusions']['SHORTSPAN.TWSE']
    assert 'need 730' in ds['boundary_exclusions']['SHORTSPAN.TWSE']

    # Part 2: Real recorded TWSE fixture (2024-01-02..2026-10-30, 0050.TW 678b/1032d and 2330.TW 683b/1032d)
    # with official 0050 split corporate action (#8337) and #8334 settled end-day rule intact.
    rec_root = tmp_path / 'recorded_twse'
    raw_recorded = recorded()['records']
    store_from_records(rec_root, raw_recorded, seed_corporate_actions=True)
    fixture = json.loads(
        (Path(__file__).parent / 'fixtures' / 'price_adjustment' / 'recorded_tw_events.json').read_text(encoding='utf-8')
    )
    split_0050 = [
        {**a, 'available_time': '2025-06-18T00:00:00Z'}
        for a in fixture['actions'] if a['action_id'] == 'TWSE:0050:split:2025-06-18'
    ]
    persist_verified_actions(rec_root, split_0050)
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(rec_root))
    # Run at 2026-10-30T10:00:00Z -> settled end day is 2026-10-29 (excludes same-day 2026-10-30).
    rec_ds = module._load_template_search_governed_dataset(
        {'demand_id': 'demand-recorded'},
        as_of=datetime(2026, 10, 30, 10, 0, tzinfo=timezone.utc),
    )
    assert rec_ds['market_boundary']['end_day'] == '2026-10-29'
    assert rec_ds['market_boundary']['window_end'] == '2026-10-29'
    assert {r['instrument'] for r in rec_ds['records']} == {'0050.TW', '2330.TW'}
    assert [a['action_id'] for a in rec_ds['price_adjustment']['applied_actions']] == ['TWSE:0050:split:2025-06-18']
    assert gmd.verify_snapshot(rec_ds['dataset_id'], rec_root, policy=module._template_search_market_policy())
    bars_0050 = {r['date']: r for r in rec_ds['records'] if r['instrument'] == '0050.TW'}
    raw_0050 = {r['date']: r for r in raw_recorded if r['instrument'] == '0050.TW'}
    assert '2026-10-30' not in bars_0050
    factor = split_0050[0]['price_factor']
    assert math.isclose(bars_0050['2025-06-10']['close'], raw_0050['2025-06-10']['close'] * factor, rel_tol=1e-9)
    assert math.isclose(bars_0050['2025-06-18']['close'], raw_0050['2025-06-18']['close'], rel_tol=1e-12)
    bars_2330 = {r['date']: r for r in rec_ds['records'] if r['instrument'] == '2330.TW'}
    raw_2330 = {r['date']: r for r in raw_recorded if r['instrument'] == '2330.TW'}
    assert math.isclose(bars_2330['2025-06-10']['close'], raw_2330['2025-06-10']['close'], rel_tol=1e-12)


def test_market_from_dataset_carries_split_adjusted_records_and_adjustment_block(tmp_path):
    """Acceptance 2: governed dataset feeds split-adjusted records into market_from_dataset without
    extra adjustment passes, preserving continuity and the price_adjustment block."""
    pytest.importorskip("pyarrow")
    import math
    from datetime import datetime, timezone
    from services.research import governed_market_dataset as gmd
    from services.research.tests.test_governed_market_dataset import store_from_records
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "price_adjustment" / "recorded_tw_events.json").read_text(encoding="utf-8")
    )
    store_from_records(tmp_path, fixture["bars"], seed_corporate_actions=True)
    persist_verified_actions(tmp_path, fixture["actions"])
    policy = gmd.MarketPolicy(
        window_days=800, min_history_days=1, liquidity_days=5, min_liquidity_observations=1,
        min_median_traded_value=0.0, max_stale_calendar_days=400,
    )
    boundary = gmd.build_market_boundary(tmp_path, policy=policy, now=datetime(2026, 12, 3, tzinfo=timezone.utc))
    dataset = gmd.dataset_for(boundary, ["0050.TW", "2330.TW"], root=tmp_path)
    market = market_from_dataset(dataset, root=tmp_path)
    bars_0050 = {b["event_time"][:10]: b for b in market["symbols"]["0050.TW"]["bars"]}
    assert math.isclose(bars_0050["2025-06-10"]["close"], 47.16, rel_tol=1e-9)
    assert math.isclose(bars_0050["2025-06-18"]["close"], 47.57, rel_tol=1e-9)
    assert market["price_adjustment"] == dataset["price_adjustment"]


@pytest.mark.usefixtures('fixed_survivorship_day')
def test_real_source_projection_matches_full_status_on_the_exact_market(window_store, monkeypatch):
    from services.source_ingestion import survivorship_attestation as source
    from services.source_ingestion.tests.test_candidate_pool_market_feed import _status_observation
    import services.research.template_demand_search as module

    days = ['2026-10-12', '2026-10-13', '2026-10-14']
    for day in days:
        for venue in ('TWSE', 'TPEx'):
            _status_observation(window_store, day, venue, non_traded=['2317', '00631L', '9999'])
    full = source.attest_daily_bars_window(window_store, days)
    dataset = governed_view()
    dataset['records'] = [{**dataset['records'][0], 'instrument': symbol, 'date': day,
                            'available_time': day + 'T08:00:00Z'}
                          for day in days for symbol in ['2317.TW', '00631L.TWO']]
    dataset.pop('candidate_pool_market', None)
    monkeypatch.setattr(module, '_corporate_action_halts', lambda *args: {
        'schema_version': 'corporate_action_halts.v1', 'status': 'known', 'windows': []})
    market = module.market_from_dataset(dataset, root=window_store, project_non_traded=True)
    assert market['includes_delisted'] and market['includes_suspended']
    reference = module._non_traded_sessions(full)
    reference['sessions'] = {d: {s: v for s, v in items.items() if s in market['symbols']}
                             for d, items in reference['sessions'].items()}
    assert market['non_traded_sessions'] == reference
    projected = market['survivorship_attestation']
    assert projected['symbol_projection'] == ['00631L.TPEx', '2317.TWSE']
    assert projected['delisted'] == full['delisted']
    template = next(t for t in load_library_templates() if t['template_id'] == 'qlib_alpha158:KMID')
    def compiled():
        return compile_template(template, universe=sorted(market['symbols']), demand={
            'tenant_id': 't', 'demand_id': 'd'}, source_ref='registry:recorded', dataset=dataset)
    artifact = compiled()
    market_full = module.market_from_dataset(dataset, root=window_store)
    assert market_full['survivorship_attestation'] == full
    assert market_full['symbols'] == market['symbols']
    assert compiled() == artifact


def test_null_available_time_in_window_refuses_before_any_template_or_trial(tmp_path, monkeypatch):
    """GOVERNED-DATASET-NULL-AVAILABLE-TIME-NAMED-REFUSAL-20261205: the dataset load names the day and count, and
    the run record carries the reason with templates_attempted 0 and no trial. No new writer, file, table, job,
    cadence or cache: the check reuses the rows the reader already returned."""
    days = _settled_market(tmp_path / 'store', '2026-12-02', null_day='2026-11-20')
    as_of = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match='bars_available_time_missing') as info:
        _load_at(monkeypatch, tmp_path, as_of)
    assert '2026-11-20' in str(info.value) and days
    search, store, demand, context = setup_search(tmp_path)

    def refuse(_demand):
        raise ValueError(str(info.value))

    search.context_loader = refuse
    result = search.run(demand)['discovery']['template_search']
    assert result['reason'].startswith('template_search_unavailable:ValueError:bars_available_time_missing')
    assert result['templates_attempted'] == 0 and not result['attempts']
    assert not (tmp_path / 'trials.json').exists()


# SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210: the path discovery reads, on a history captured in one day.
def test_history_captured_on_one_day_is_point_in_time_visible_after_restamp(tmp_path):
    from scripts import restamp_daily_bars_available_time as rs
    from scripts.test_restamp_daily_bars_available_time import (
        collector_line, legacy_store, stored, utc, write_run_file)
    from services.registry.candidate_pool import _BarIndex, _visible_bars
    from services.research import governed_market_dataset as gmd
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    def weekdays(first: str, count: int) -> list[str]:
        out, day = [], date.fromisoformat(first)
        while len(out) < count:
            if day.weekday() < 5:
                out.append(day.isoformat())
            day += timedelta(days=1)
        return out

    old_days, recent_days = weekdays('2025-01-02', 15), weekdays('2026-10-21', 15)
    days = old_days + recent_days  # recent_days ends 2026-11-10; all of it was fetched on 2026-11-11
    assert recent_days[-1] == '2026-11-10'
    lines = [collector_line(symbol, day, close + i)
             for i, day in enumerate(days) for symbol, close in (('2330', 9000.0), ('2317', 8000.0))]
    store = legacy_store(tmp_path, lines)
    write_run_file(tmp_path, lines)
    persist_verified_actions(tmp_path, [])
    policy = gmd.MarketPolicy(window_days=30, min_history_days=10, liquidity_days=5, min_liquidity_observations=3,
                              min_median_traded_value=1_000_000.0)

    def bars():
        boundary = gmd.build_market_boundary(tmp_path, policy=policy, now=datetime(2026, 11, 12, 6, tzinfo=timezone.utc))
        market = market_from_dataset(gmd.dataset_for(boundary, root=tmp_path), root=tmp_path)
        assert len(market['symbols']) == 2, sorted(market['symbols'])
        return market['symbols'][next(s for s in sorted(market['symbols']) if s.startswith('2330'))]

    def seen(payload, cutoff: str) -> list[str]:
        at = datetime.fromisoformat(cutoff)
        listed = [b['event_time'][:10] for b in _visible_bars(payload, at)]
        assert [b['event_time'][:10] for b in _BarIndex(payload).visible(at)] == listed
        return listed

    def values():
        fields = ('open', 'high', 'low', 'close', 'volume', 'traded_value', 'trading_status')
        return {(day, symbol): tuple(row[f] for f in fields)
                for day in days for symbol, row in stored(store, day).items()}

    decision = '2025-02-03T00:00:00+08:00'
    values_before = values()
    assert seen(bars(), decision) == []

    report = rs.restamp(tmp_path, date_from=days[0], date_to=days[-1], apply=True)
    assert report['rows_changed'] == len(lines)
    after = bars()
    assert values() == values_before
    assert seen(after, decision) == old_days
    day = old_days[3]
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    assert seen(after, f'{next_day}T00:00:00+08:00')[-1] == day  # from the start of the next Taipei day
    assert seen(after, f'{day}T00:00:00+08:00')[-1] == old_days[2]  # not on its own decision day
    assert seen(after, f'{day}T14:29:59+08:00')[-1] == old_days[2]  # not before its 14:30 publication
    assert seen(after, f'{day}T14:30:00+08:00')[-1] == day
    assert stored(store, day)['2330.TWSE']['available_time'] == utc(f'{day}T06:30:00Z')


def _versioned(context, version):
    context['dataset'] = {**context['dataset'], 'store_version_id': version}


def test_new_and_reused_receipts_carry_this_runs_store_version_not_the_old_receipts(tmp_path):
    """RESEARCH-STORE-PINNED-READ-CACHE-20261217-DEV: identity names the store read now; a reused receipt that
    carries an older version (or none) never overrides it."""
    search, store, first_demand, context = setup_search(tmp_path)
    _versioned(context, 'v-old')
    first = search.run(first_demand)['discovery']['template_search']['attempts']
    assert first and {a['store_version_id'] for a in first.values()} == {'v-old'}
    second_demand = store.open('tenant-a', {**BODY, 'persona_id': 'persona-template-2'})
    _versioned(context, 'v-new')
    second = search.run(second_demand)['discovery']['template_search']['attempts']
    reused = [a for a in second.values() if 'reused_from' in a]
    assert reused and {a['store_version_id'] for a in reused} == {'v-new'}
    assert {a['dataset_id'] for a in reused} == {a['dataset_id'] for a in first.values()}
    # an old receipt that itself carries a version cannot win the merge
    import services.research.template_demand_search as mod
    real = mod._reusable_attempts
    third_demand = store.open('tenant-a', {**BODY, 'persona_id': 'persona-template-3'})
    mod._reusable_attempts = lambda *a, **k: {key: {**v, 'store_version_id': 'v-stale'} for key, v in real(*a, **k).items()}
    try:
        _versioned(context, 'v-third')
        third = search.run(third_demand)['discovery']['template_search']['attempts']
    finally:
        mod._reusable_attempts = real
    assert third and all('reused_from' in a for a in third.values())
    assert {a['store_version_id'] for a in third.values()} == {'v-third'}


def _write_fund_row(root, dataset, day, rows):
    import gzip
    path = root / "normalized" / dataset / f"date={day}" / "run.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps({"source_id": "filing", "metadata": {"normalized_row": row}}) + "\n")


@pytest.mark.parametrize("case, revisions, expected_attested, expected_basis, expected_limitation", [
    (
        "provider_latest",
        ["provider_latest_revision_not_first_release"],
        False,
        "statutory_or_stored_availability_not_first_release",
        "provider_latest_revision_not_first_release:restated_values_may_introduce_look_ahead_bias",
    ),
    (
        "missing_revision",
        [None],
        False,
        "statutory_or_stored_availability_not_first_release",
        "missing_value_revision:first_release_not_attested",
    ),
    (
        "mixed_first_release_and_missing",
        ["first_release", None],
        False,
        "statutory_or_stored_availability_not_first_release",
        "missing_value_revision:first_release_not_attested",
    ),
    (
        "first_release_only",
        ["first_release"],
        True,
        "first_release_timestamp",
        None,
    ),
    (
        "unattested_custom_revision",
        ["custom_vendor_snapshot"],
        False,
        "statutory_or_stored_availability_not_first_release",
        "unattested_value_revision:first_release_not_attested",
    ),
    (
        "empty",
        [],
        False,
        "no_observations",
        "no_fundamental_observations",
    ),
])
def test_attach_market_fundamentals_revision_limitation_disclosure(
    tmp_path, case, revisions, expected_attested, expected_basis, expected_limitation
):
    from services.research import template_demand_search as tds

    symbols = {
        "2330.TW": {"dataset": "tw_price_daily", "bars": []},
        "2317.TW": {"dataset": "tw_price_daily", "bars": []},
    }
    sessions = ["2026-06-01", "2026-06-02"]
    if revisions:
        rows = []
        for sym, rev in zip(("2330.TWSE", "2317.TWSE"), revisions + [revisions[0]] * (2 - len(revisions))):
            row = {
                "dataset": "tw_monthly_revenue",
                "symbol_canonical": sym,
                "event_time": "2026-04-30",
                "available_time": "2026-05-10T10:00:00Z",
                "ingest_time": "2026-05-15T08:00:00Z",
                "yoy": 10.0,
            }
            if rev is not None:
                row["value_revision"] = rev
            rows.append(row)
        _write_fund_row(tmp_path, "tw_monthly_revenue", "2026-05-15", rows)

    meta, _ = tds._attach_market_fundamentals(symbols, sessions, tmp_path, sorted(symbols))
    rev_meta = meta["tw_monthly_revenue"]
    assert rev_meta["first_release_attested"] is expected_attested
    assert rev_meta["availability_basis"] == expected_basis
    assert rev_meta["revision_limitation"] == expected_limitation


def test_attach_market_fundamentals_read_error_and_restatement_preservation(tmp_path, monkeypatch):
    from datetime import date
    from services.registry import candidate_pool as cp
    from services.registry import factor_rule as fr
    from services.research import template_demand_search as tds
    from services.source_ingestion import candidate_pool_market_feed as feed

    symbols = {"2330.TW": {"dataset": "tw_price_daily", "bars": []}}
    sessions = ["2026-06-01", "2026-06-16"]

    # Read error case fails closed with explicit limitation (mock scoped strictly to this block).
    with monkeypatch.context() as mp:
        mp.setattr(feed, "_partitions", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
        meta_err, _ = tds._attach_market_fundamentals(symbols, sessions, tmp_path, ["2330.TW"])
    assert meta_err["tw_monthly_revenue"]["first_release_attested"] is False
    assert meta_err["tw_monthly_revenue"]["availability_basis"] == "unavailable_read_error"
    assert meta_err["tw_monthly_revenue"]["revision_limitation"] == "read_error"

    # Unmocked two-partition normalized gzip regression:
    # - 05-10 partition has initial 10.0 (11Z ingest) plus earlier-ingest duplicate (99.0, +08:00 same UTC instant, 2330.TW alias)
    # - 06-15 partition has restatement 25.0 (11Z ingest)
    rev = "provider_latest_revision_not_first_release"
    _write_fund_row(tmp_path, "tw_monthly_revenue", "2026-05-10", [
        {
            "dataset": "tw_monthly_revenue",
            "symbol_canonical": "2330.TW",
            "event_time": "2026-04-30",
            "available_time": "2026-05-10T18:00:00+08:00",
            "ingest_time": "2026-05-10T10:30:00Z",
            "yoy": 99.0,
            "value_revision": rev,
        },
        {
            "dataset": "tw_monthly_revenue",
            "symbol_canonical": "2330.TWSE",
            "event_time": "2026-04-30",
            "available_time": "2026-05-10T10:00:00Z",
            "ingest_time": "2026-05-10T11:00:00Z",
            "yoy": 10.0,
            "value_revision": rev,
        },
    ])
    _write_fund_row(tmp_path, "tw_monthly_revenue", "2026-06-15", [
        {
            "dataset": "tw_monthly_revenue",
            "symbol_canonical": "2330.TWSE",
            "event_time": "2026-04-30",
            "available_time": "2026-06-15T10:00:00Z",
            "ingest_time": "2026-06-15T11:00:00Z",
            "yoy": 25.0,
            "value_revision": rev,
        },
    ])

    symbols2 = {"2330.TW": {"dataset": "tw_price_daily", "bars": []}}
    meta_ok, _ = tds._attach_market_fundamentals(symbols2, sessions, tmp_path, ["2330.TW"])
    features = symbols2["2330.TW"]["features"]
    series = features["tw_monthly_revenue.yoy"]
    assert [(o["available_time"], o["value"]) for o in series] == [
        ("2026-05-10T10:00:00Z", 10.0),
        ("2026-06-15T10:00:00Z", 25.0),
    ]
    assert meta_ok["tw_monthly_revenue"]["fields"]["yoy"]["coverage"] == "1/1"
    assert meta_ok["tw_monthly_revenue"]["fields"]["yoy"]["covered_symbols"] == 1
    assert meta_ok["tw_monthly_revenue"]["fields"]["yoy"]["first_available_time"] == "2026-05-10T10:00:00Z"
    assert meta_ok["tw_monthly_revenue"]["first_release_attested"] is False

    # Verify PIT resolution across both factor_rule and candidate_pool paths (fast _FeatureIndex + _dated_input_features).
    rev_inputs = [{"name": "rev_yoy", "dataset": "tw_monthly_revenue", "field": "yoy", "availability_lag_days": 10}]
    env_0601 = fr.resolve_point_in_time_inputs({"inputs": rev_inputs}, None, features=features, decision_time="2026-06-01")
    env_0616 = fr.resolve_point_in_time_inputs({"inputs": rev_inputs}, None, features=features, decision_time="2026-06-16")
    assert env_0601["rev_yoy"] == (10.0,)
    assert env_0616["rev_yoy"] == (25.0,)

    cutoff_0601 = cp._cutoff(date(2026, 6, 1))
    cutoff_0616 = cp._cutoff(date(2026, 6, 16))
    dated_0601 = cp._dated_input_features(rev_inputs, features, cutoff_0601)
    dated_0616 = cp._dated_input_features(rev_inputs, features, cutoff_0616)
    assert [r["value"] for r in dated_0601["rev_yoy"]] == [10.0]
    assert [r["value"] for r in dated_0616["rev_yoy"]] == [25.0]

    idx = cp._FeatureIndex(series, 10, "days")
    assert not idx.fallback
    pref_0601 = idx.at(cutoff_0601)
    assert tuple(pref_0601.values[: pref_0601.size]) == (10.0,)
    pref_0616 = idx.at(cutoff_0616)
    assert tuple(pref_0616.values[: pref_0616.size]) == (25.0,)


# --- POOL-REFILL-MATCH-REGISTRATION-20261222: persona match requests reach the unchanged gate and registrar ---

class _PassGate:
    def __init__(self, passed=True):
        self.counts, self.passed, self.families = {}, passed, []
    def get_family_total_trial_count(self, family):
        return self.counts.get(family, 0)
    def record_family_trial(self, family):
        self.counts[family] = self.counts.get(family, 0) + 1
    def evaluate_candidate(self, request):
        family = request.research_handoff['family_id']
        self.families.append(family)
        self.record_family_trial(family)
        return SimpleNamespace(passed=self.passed,
                               admission_status=SimpleNamespace(value='admitted' if self.passed else 'rejected'),
                               to_dict=lambda: {'candidate_id': request.candidate_id})


class _Registrar:
    def __init__(self):
        self.calls = []
    def register_passed_attempt(self, *, demand, template, artifact, receipt, backtest_evaluation=None):
        self.calls.append(artifact['artifact_id'])
        return {'status': 'approved', 'registry_id': artifact['artifact_id'], 'approval_decision_id': 'apv-1'}


def _request_match(store, demand, families, match_id='psm-5680a0e3ec85675f'):
    store.record_discovery('tenant-a', demand['demand_id'], {
        'run_at': '2026-12-22T00:00:00Z', 'actions': [],
        'match_requests': [{'match_id': match_id, 'matched_object_type': 'strategy_spec',
                            'matched_object_id': 'reg-1', 'score': 55, 'families': families}]})


def test_mid_score_match_is_evaluated_family_first_and_registered_with_a_receipt(tmp_path):
    gate, registrar = _PassGate(), _Registrar()
    search, store, demand, _ = setup_search(tmp_path, gate=gate, run_budget=1,
                                            templates=entries('qlib_alpha158:KMID', 'qlib_alpha158:ROC5'))
    search.registrar = registrar
    _request_match(store, demand, ['momentum'])
    row = search.run(demand)
    result = row['discovery']['template_search']
    assert gate.families == ['template:qlib_alpha158:momentum']  # the matched family ran first, not registry order
    (aid, receipt), = result['attempts'].items()
    assert receipt['registration']['status'] == 'approved' and registrar.calls == [aid]
    evaluation = result['match_evaluations']['psm-5680a0e3ec85675f']
    assert evaluation['status'] == 'registered' and evaluation['registered'] == [aid]
    row = search.run(demand)  # a decided match is neither re-evaluated nor re-prioritised
    assert row['discovery']['template_search']['match_evaluations']['psm-5680a0e3ec85675f']['status'] == 'registered'
    assert registrar.calls == [aid, registrar.calls[1]] and len(set(registrar.calls)) == 2


def test_match_that_fails_the_gate_gets_a_terminal_reason_and_is_not_retried(tmp_path):
    gate, registrar = _PassGate(passed=False), _Registrar()
    search, store, demand, _ = setup_search(tmp_path, gate=gate, run_budget=5, family_budget=500,
                                            templates=entries('qlib_alpha158:ROC5'))
    search.registrar = registrar
    _request_match(store, demand, ['momentum'])
    row = search.run(demand)
    evaluation = row['discovery']['template_search']['match_evaluations']['psm-5680a0e3ec85675f']
    assert evaluation['status'] == 'gate_rejected' and evaluation['reason'] == 'gate_not_passed:1_attempts'
    assert not registrar.calls
    search.run(demand)
    assert len(gate.families) == 1  # same template never re-spent a trial


def test_match_without_a_registered_template_family_is_closed_with_an_explicit_reason(tmp_path):
    search, store, demand, _ = setup_search(tmp_path, gate=_PassGate(), run_budget=1,
                                            templates=entries('qlib_alpha158:KMID'))
    _request_match(store, demand, ['carry'])
    row = search.run(demand)
    evaluation = row['discovery']['template_search']['match_evaluations']['psm-5680a0e3ec85675f']
    assert evaluation['status'] == 'no_eligible_template'
    assert evaluation['reason'] == 'no_registered_template_for_families:carry'


# --- TEMPLATE-SEARCH-RUN-BUDGET-20261224: several templates per search, bounded by count and by time ---

def _attempted(row):
    return [r['template_id'] for r in row['discovery']['template_search']['attempts'].values()]


def _signal_context(history_days=130):
    # Two recorded symbols alone never meet the screen minimum. A third test
    # name exercises actual orders without claiming another source instrument.
    ds = governed_view()
    days = sorted(set.intersection(*[
        {r['date'] for r in ds['records'] if r['instrument'] == symbol}
        for symbol in ('0050.TW', '2330.TW')]))[:history_days]
    ds['records'] = [r for r in ds['records'] if r['date'] in days]
    ds['records'] += [dict(r, instrument='9999.TW') for r in ds['records'] if r['instrument'] == '2330.TW']
    ds['candidate_pool_market'] = market_from_dataset(ds)
    ds['candidate_pool_market'].update(includes_delisted=True, includes_suspended=True)
    names = ['VMA10', 'VSUMP20', 'WVMA5', 'CNTN10', 'KMID', 'VSUMD10']
    return {'dataset': ds, 'universe': ['0050.TW', '2330.TW', '9999.TW'],
            'templates': entries(*('qlib_alpha158:' + n for n in names))}


def _legacy_signs(template, sample):
    from services.research.template_demand_search import evaluate_alpha_template_series

    history, symbols = sample
    signs = bytearray()
    for bars in symbols:
        env = {i['name']: [bar[i['field']] for bar in bars] for i in template['inputs']}
        values = evaluate_alpha_template_series(template, env)[history:]
        signs.extend(2 if not math.isfinite(v) else int(v > 0) for v in values)
    return bytes(signs)


def test_training_patterns_distinguish_ranks_despite_equal_positive_orders():
    from services.research.template_demand_search import _training_sample, _signal_pattern
    from services.research.vectorbt.adapter.vectorbt_adapter import GovernedVectorbtInputAdapter, _artifact_order_sizes

    context = _signal_context()
    ds = context['dataset']
    market = ds['candidate_pool_market']
    sample = _training_sample(market, ds, 0.7)
    # Replay only the same first 90 sessions, entirely before the split at 91.
    last = market['trading_sessions'][89]
    prefix = {**ds, 'records': [r for r in ds['records'] if r['date'] <= last]}
    assert len(prefix['records']) == 270
    prepared = GovernedVectorbtInputAdapter().prepare(
        {**prefix, 'strategy_id': 'offline', 'candidate_pool_market': market_from_dataset(prefix)})
    orders, patterns, signs = {}, {}, {}
    for view in context['templates']:
        entry = view['entry']
        tpl = entry['metadata']['alpha_template']
        name = tpl['origin']['ref']
        patterns[name] = _signal_pattern(tpl, sample)
        signs[name] = _legacy_signs(tpl, sample)
        # Keep the original positive-rule fills as a control.
        artifact = compile_template(tpl, universe=context['universe'], demand={'tenant_id': 't', 'demand_id': 'rd'},
                                    source_ref='registry:' + entry['registry_id'], dataset=prefix,
                                    choice={'convention_id': 'positive_signal_long_v1'})
        sizes = _artifact_order_sizes(prepared, artifact)
        orders[name] = [(symbol, day, size) for symbol in sorted(sizes)
                        for day, size in zip(prepared.dates_by_instrument[symbol], sizes[symbol])
                        if math.isfinite(size)]
    assert len(orders['VMA10']) == 87 and {size for _, _, size in orders['VMA10']} == {10}
    positive = ('VMA10', 'VSUMP20', 'WVMA5', 'CNTN10')
    for name in positive:
        assert signs[name] == bytes([1] * 90)
        assert orders[name] == orders['VMA10']
    assert len({patterns[n] for n in positive}) == 4
    assert len(orders['KMID']) == 66
    assert len({patterns[n] for n in ('KMID', 'VSUMD10', 'CNTN10')}) == 3


def _rank_context(size=12, sessions=130):
    """Align overlapping, unmodified TWSE OHLCV windows on one calendar for a portable replay.

    Symbols are test aliases. Using only the two original names cannot exercise a ten-name cut.
    """
    ds = governed_view()
    rows = [row for row in ds['records'] if row['instrument'] == '2330.TW']
    universe = [f'{7000 + n}.TW' for n in range(size)]
    ds['records'] = [
        dict(row, date=day['date'], available_time=day['available_time'], instrument=symbol)
        for offset, symbol in enumerate(universe)
        for day, row in zip(rows[:sessions], rows[offset:offset + sessions])
    ]
    ds['dataset_id'] = f'recorded-2330-windows-{size}-{sessions}'
    ds['candidate_pool_market'] = market_from_dataset(ds)
    ds['candidate_pool_market'].update(includes_delisted=True, includes_suspended=True)
    return dict(dataset=ds, universe=universe)


def _rank_compile(context, template, **kwargs):
    return compile_template(template, **context, demand={'tenant_id': 't', 'demand_id': 'rd'},
                            source_ref='registry:' + template['template_id'], **kwargs)


def test_training_order_catalogue_rank_coverage_and_prefix_isolation(monkeypatch):
    from services.research import template_demand_search as module

    ds = _rank_context(size=60, sessions=487)['dataset']
    market = ds['candidate_pool_market']
    sample = module._training_sample(market, ds, 0.7)
    assert len(ds['records']) == 60 * 487
    assert sample[0] == 60 and [len(bars) for bars in sample[1]] == [90] * 3
    views = [v for v in entries() if v['entry']['metadata']['alpha_template']['scope'] == 'time_series']
    templates = {t['template_id']: t for t in (v['entry']['metadata']['alpha_template'] for v in views)}
    signs = {k: _legacy_signs(t, sample) for k, t in templates.items()
             if all(i['field'] in sample[1][0][0] for i in t['inputs'])}
    assert len(signs) == 169
    ranked = {k for k, p in signs.items() if not 0.05 <= p.count(1) / (len(p) - p.count(2)) <= 0.95}
    for k in signs.keys() - ranked:
        assert module._signal_pattern(templates[k], sample) == signs[k]

    def ordered(priority=()):
        seen = set()
        prefix = module._training_sample(market, ds, 0.7)
        result = []
        for view in module._ordered_template_views(views, priority, 'tenant-a', seen, sample=prefix):
            tid = view['entry']['metadata']['alpha_template']['template_id']
            if tid in signs:
                result.append(tid)
                seen.add(tid)  # as for a terminal attempt, before resuming the iterator
        assert sorted(result) == sorted(signs)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(module, '_signal_pattern', lambda t, s: signs.get(t['template_id']))
        base = ordered()
    current = ordered()
    assert len(ranked.intersection(base[:40])) < 15
    assert len(ranked.intersection(current[:40])) >= 15
    assert [k for k in current if k not in ranked] == [k for k in base if k not in ranked]
    priority = ordered({'volume'})
    matched = [templates[k]['family'] == 'volume' for k in priority]
    assert matched == sorted(matched, reverse=True)
    poison = dict.fromkeys(('open', 'high', 'low', 'close', 'volume', 'traded_value'), object())
    for payload in market['symbols'].values():
        for bar in payload['bars'][90:]:
            bar.update(poison)
    for row in ds['records']:
        if row['date'] > market['trading_sessions'][89]:
            row.update(poison)
    assert ordered() == current


def test_training_order_equal_ranks_defer_within_tier():
    from services.research import template_demand_search as module

    ds = _signal_context()['dataset']
    sample = module._training_sample(ds['candidate_pool_market'], ds, 0.7)
    views = entries(*('qlib_alpha158:' + n for n in ('CNTN5', 'WVMA20', 'WVMA5', 'KMID')))
    templates = [v['entry']['metadata']['alpha_template'] for v in views]
    patterns = {t['origin']['ref']: module._signal_pattern(t, sample) for t in templates}
    assert patterns['CNTN5'].startswith(b'R')
    assert patterns['CNTN5'] == patterns['WVMA20'] != patterns['WVMA5']
    seen, names = set(), []
    for view in module._ordered_template_views(views, {'momentum', 'volume'}, 'tenant-a', seen, sample=sample):
        tpl = view['entry']['metadata']['alpha_template']
        names.append(tpl['origin']['ref'])
        seen.add(tpl['template_id'])
    assert names == ['CNTN5', 'WVMA5', 'WVMA20', 'KMID']


@pytest.mark.parametrize('positive', [2, 3, 57, 58])
def test_training_order_finite_thresholds_and_tied_symbols(positive):
    from services.research import template_demand_search as module

    ds = _rank_context(sessions=116)['dataset']
    history, symbols = sample = module._training_sample(ds['candidate_pool_market'], ds, 0.7)
    tpl = entries('qlib_alpha158:KMID')[0]['entry']['metadata']['alpha_template']
    for n, bars in enumerate(symbols):
        for i, bar in enumerate(bars[history:]):
            bar['open'] = bar['close'] * (0.5 if n * 20 + i < positive else 2)
    pattern = module._signal_pattern(tpl, sample)
    if positive in (3, 57):
        assert pattern == bytes([1] * positive + [0] * (60 - positive))
    else:
        assert pattern == b'R' + bytes([1, 2, 3] * 20)


def test_training_order_marks_missing_scores_and_counts_only_finite_cells(monkeypatch):
    from services.research import template_demand_search as module

    ds = _rank_context(sessions=116)['dataset']
    history, symbols = sample = module._training_sample(ds['candidate_pool_market'], ds, 0.7)
    tpl = entries('qlib_alpha158:KMID')[0]['entry']['metadata']['alpha_template']
    for bars in symbols:
        for bar in bars[history:]:
            bar['open'] = bar['close'] / 2
    for bar in symbols[1][-3:]:
        bar['open'] = bar['close']
    # 57/60 stays signed. Losing one zero yields 57/59 and a missing middle symbol.
    original = module.evaluate_alpha_template_series
    series = [original(tpl, {k: [bar[k] for bar in bars] for k in ('open', 'close')}) for bars in symbols]
    series[1][-1] = math.nan
    monkeypatch.setattr(module, 'evaluate_alpha_template_series', Mock(side_effect=series))
    assert module._signal_pattern(tpl, sample) == b'R' + bytes([1, 2, 3] * 17 + [1, 3, 2] * 2 + [1, 0, 2])
    monkeypatch.setattr(module, 'evaluate_alpha_template_series', Mock(return_value=[math.nan] * len(symbols[0])))
    assert module._signal_pattern(tpl, sample) is None


def test_rank_orders_separate_four_positive_signals_and_preserve_signed_artifacts():
    from services.research.vectorbt.adapter.vectorbt_adapter import GovernedVectorbtInputAdapter, _artifact_order_sizes

    context = _rank_context()
    prepared = GovernedVectorbtInputAdapter().prepare({**context['dataset'], 'strategy_id': 'order-replay'})

    def orders(artifact):
        sizes = _artifact_order_sizes(prepared, artifact)
        return tuple((symbol, day, size) for symbol in sorted(sizes)
                     for day, size in zip(prepared.dates_by_instrument[symbol], sizes[symbol]) if math.isfinite(size))

    base, ranked = set(), set()
    for view in _signal_context()['templates']:
        template = view['entry']['metadata']['alpha_template']
        legacy = _rank_compile(context, template, choice={'convention_id': 'positive_signal_long_v1'})
        artifact = _rank_compile(context, template)
        before, after = orders(legacy), orders(artifact)
        assert before and after
        if template['origin']['ref'] in ('KMID', 'VSUMD10'):
            assert artifact == legacy and after == before
            continue
        base.add(before)
        ranked.add(after)
        logic = artifact['strategy_logic']
        screen = logic['screen']
        assert screen['eligibility'] == legacy['strategy_logic']['screen']['eligibility']
        assert [(s['kind'], s['refresh'], artifact['parameters'][s['count']['const_param']])
                for s in screen['steps']] == [('rank', 'monthly', 60), ('rank', 'monthly', 10)]
        assert screen['steps'][0]['side'] == 'top'
        assert any(size == 0 for _, _, size in after)  # flat on leaving the pool
        # Compare resolved expressions even when lifting assigns different literal keys.
        def resolve(node, params):
            if 'const_param' in node:
                return params[node['const_param']]
            if 'args' in node:
                return node['op'], [resolve(a, params) for a in node['args']]
            return node
        assert resolve(screen['steps'][1]['expression'], artifact['parameters']) == resolve(
            legacy['strategy_logic']['signal'], legacy['parameters'])
    assert len(base) == 1 and len(ranked) == 4


def test_rank_receipt_uses_only_training_decisions_and_forward_returns(tmp_path):
    from services.research.template_demand_search import _compile_choice
    from scipy.stats import spearmanr
    from services.registry.alpha_template import evaluate_alpha_template_series

    search, _, demand, context = setup_search(tmp_path, templates=entries('qlib_alpha158:VMA10'))
    context.update(_rank_context())
    tpl = context['templates'][0]['entry']['metadata']['alpha_template']
    ds = context['dataset']
    market = ds['candidate_pool_market']
    ratio = search.gate.config.in_sample_ratio = 0.6
    split = int(len(market['trading_sessions']) * ratio)
    scores, returns = [], []
    for name in context['universe']:
        bars = market['symbols'][name]['bars'][:split]
        scores.append(evaluate_alpha_template_series(tpl, {'volume': [b['volume'] for b in bars]})[59:-1])
        returns.append([b['close'] / a['close'] - 1 for a, b in zip(bars[59:], bars[60:])])
    expected = [spearmanr(x, y).statistic for x, y in zip(zip(*scores), zip(*returns))]
    receipt, = search.run(demand)['discovery']['template_search']['attempts'].values()
    assert receipt['mean_rank_correlation'] == pytest.approx(sum(expected) / len(expected))
    assert receipt['rank_side'] == ('bottom' if sum(expected) < 0 else 'top')
    assert receipt['positive_share'] == 1.0
    assert receipt['convention_id'] == 'monthly_liquidity60_template10_v1'

    def compile_from_market():
        choice = _compile_choice(tpl, market, ds, context['universe'], ratio)
        assert all(receipt[k] == v for k, v in choice.items())
        return _rank_compile(dict(dataset=ds, universe=context['universe']), tpl, choice=choice)

    before = compile_from_market()
    poison = dict.fromkeys(('open', 'high', 'low', 'close', 'volume', 'traded_value'), -1234)
    later = set(market['trading_sessions'][split:])
    for payload in market['symbols'].values():
        for bar in payload['bars'][split:]:
            bar.update(poison)
    for row in ds['records']:
        if row['date'] in later:
            row.update(poison)
    assert compile_from_market() == before


def test_legacy_positive_receipts_migrate_only_once_and_rank_reuse_is_separate(tmp_path):
    from services.research.template_demand_search import _COMPILE_CONVENTION, _digest, _gate_digest

    templates = entries('qlib_alpha158:KMID', 'qlib_alpha158:VMA10')
    search, store, demand, context = setup_search(tmp_path, templates=templates)
    context.update(_rank_context())
    prior = {}
    for view in templates:
        entry = view['entry']
        tpl = entry['metadata']['alpha_template']
        tid = tpl['template_id']
        family = f"template:qlib_alpha158:{tpl['family']}"
        old_key = _digest([tid, entry['checksum'], context['dataset']['dataset_id'], context['universe'],
                           _COMPILE_CONVENTION, _gate_digest(search.gate)])
        prior[tid] = {'template_id': tid, 'family_id': family, 'status': 'rejected', 'reuse_key': old_key,
                      'attempt_day': store._now().date().isoformat(), 'gate': {'gate_run_id': 'old-' + tid},
                      'family_trial_count': search.gate.record_family_trial(family)}
    store.record_template_search('tenant-a', demand['demand_id'], {'attempts': prior})
    result = search.run(demand)['discovery']['template_search']
    aid, = result['run_attempt_ids']
    fresh = result['attempts'][aid]
    assert fresh['template_id'] == 'qlib_alpha158:VMA10'
    assert fresh['reuse_key'] != prior[fresh['template_id']]['reuse_key']
    assert fresh['family_trial_count'] == 2
    assert all(result['attempts'][tid] == row for tid, row in prior.items())
    other = store.open('tenant-a', {**BODY, 'persona_id': 'other'})
    second = search.run(other)['discovery']['template_search']
    assert second['templates_attempted'] == 0
    reuse = next(r for r in second['attempts'].values() if r['template_id'] == fresh['template_id'])
    assert reuse['reused_from']['attempt_id'] == aid
    for k in ('convention_id', 'rank_side', 'mean_rank_correlation'):
        assert reuse[k] == fresh[k]
    context['dataset']['dataset_id'] += '-revised'
    for row in (demand, other):
        assert search.run(row)['discovery']['template_search']['templates_attempted'] == 0
    assert search.gate.get_family_total_trial_count(fresh['family_id']) == 2


def test_training_order_resumes_from_receipt_ids_and_keeps_repeats(tmp_path):
    search, _, demand, context = setup_search(tmp_path, run_budget=1)
    context.update(_signal_context())
    first = search.run(demand)
    assert _attempted(first) == ['qlib_alpha158:CNTN10']
    held = copy.deepcopy(first['discovery']['template_search']['attempts'])
    search, _, demand, resumed = setup_search(tmp_path, run_budget=2)
    resumed.update(context)
    resumed['templates'].reverse()
    result = search.run(demand)['discovery']['template_search']
    assert {aid: result['attempts'][aid] for aid in held} == held
    assert [result['attempts'][aid]['template_id'] for aid in result['run_attempt_ids']] == [
        'qlib_alpha158:KMID', 'qlib_alpha158:VMA10']
    assert result['templates_attempted'] == 2
    search.run_budget = RUN_BUDGET
    final = search.run(demand)['discovery']['template_search']
    assert final['templates_attempted'] == 3 and len(final['attempts']) == 6
    assert search.gate.get_family_total_trial_count('template:qlib_alpha158:volume') == 4
    assert search.run(demand)['discovery']['template_search']['templates_attempted'] == 0


@pytest.mark.parametrize('equal_ranks', [False, True])
def test_training_order_does_not_count_an_exhausted_family_as_coverage(tmp_path, equal_ranks):
    search, _, demand, context = setup_search(tmp_path, run_budget=2, family_budget=1)
    context.update(_signal_context())
    if equal_ranks:
        # CNTN5 has WVMA20's rank pattern but cannot spend a trial.
        context['templates'] = entries(*('qlib_alpha158:' + n for n in ('CNTN5', 'KMID', 'WVMA20', 'WVMA5')))
    search.gate.record_family_trial('template:qlib_alpha158:momentum')
    expected = 'qlib_alpha158:WVMA20' if equal_ranks else 'qlib_alpha158:VMA10'
    assert _attempted(search.run(demand)) == ['qlib_alpha158:KMID', expected]


def test_training_order_respects_requested_tier_and_configured_calendar(tmp_path, monkeypatch):
    from services.research import template_demand_search as module

    search, store, demand, context = setup_search(tmp_path, run_budget=4)
    context.update(_signal_context())
    _request_match(store, demand, ['volume'])
    ds = context['dataset']
    market = ds['candidate_pool_market']
    # A shorter configured IS, including extra no-bar sessions, must
    # never expand to the default 70% or use a per-symbol positional split.
    search.gate.config.in_sample_ratio = 0.6
    market['trading_sessions'].extend(['2025-01-01', '2025-01-02'])
    split = int(132 * 0.6)
    for payload in market['symbols'].values():
        for bar in payload['bars'][split:]:
            bar.update(close=-1234, open=-1234, volume=-1234)
    original = module.evaluate_alpha_template_series
    reads = []

    def checked(tpl, env):
        for values in env.values():
            assert -1234 not in values
            reads.append(len(values))
        return original(tpl, env)

    monkeypatch.setattr(module, 'evaluate_alpha_template_series', checked)
    result = search.run(demand)
    assert reads and set(reads) == {split - 1}
    assert _attempted(result) == ['qlib_alpha158:' + n for n in ('VMA10', 'VSUMD10', 'VSUMP20', 'WVMA5')]
    assert module._training_sample(market, ds, 0.001) is None
    market['symbols']['0050.TW']['bars'][0]['available_time'] = '2099-01-01T00:00:00Z'
    assert module._training_sample(market, ds, 0.6) is None


@pytest.mark.parametrize('legacy_start', [False, True])
def test_volume_variants_share_each_round_and_resume_across_restarts(tmp_path, legacy_start):
    volume = [view for view in entries()
              if (tpl := view['entry']['metadata']['alpha_template'])['origin']['library'] == 'qlib_alpha158'
              and tpl['family'] == 'volume' and tpl['scope'] == 'time_series']
    assert len(volume) == 40
    family = 'template:qlib_alpha158:volume'
    formulas = ['CORD', 'CORR', 'VMA', 'VSTD', 'VSUMD', 'VSUMN', 'VSUMP', 'WVMA']
    windows = [10, 20, 30, 5, 60]  # registry-id order within each formula
    if legacy_start:
        # Reproduce the ten attempts already on disk before this ordering change.
        prior = sorted(volume, key=lambda view: view['entry']['registry_id'])[:10]
        search, _, demand, _ = setup_search(tmp_path, templates=prior)
        assert set(_attempted(search.run(demand))) == {
            f'qlib_alpha158:{name}{d}' for name in formulas[:2] for d in windows}
        formulas = formulas[2:]

    expected = [f'qlib_alpha158:{name}{d}' for d in windows for name in formulas]
    for start in range(0, len(expected) + 1, RUN_BUDGET):
        # Reload both stores, alternating catalog order even across partial rounds.
        catalog = volume if start % (2 * RUN_BUDGET) == 0 else volume[::-1]
        search, _, demand, _ = setup_search(tmp_path, templates=catalog)
        record = search.run(demand)['discovery']['template_search']
        batch = [record['attempts'][aid]['template_id'] for aid in record['run_attempt_ids']]
        assert batch == expected[start:start + RUN_BUDGET]
        assert record['templates_attempted'] == len(batch)
        assert search.gate.get_family_total_trial_count(family) == len(record['attempts'])
    assert len(record['attempts']) == 40
    assert {r['template_id'] for r in record['attempts'].values()} == {
        view['entry']['metadata']['alpha_template']['template_id'] for view in volume}


def test_variant_rotation_preserves_other_library_and_family_slots_and_refusals(tmp_path):
    # Opaque ids put a different family and another library between siblings.
    names = ['KMID', 'VSTD5', 'VSTD10', 'VSTD20', 'VMA10', 'ROC5', 'VMA20', 'VMA30', 'VSTD30']
    catalog = {t['template_id']: t for t in load_library_templates()}
    views = []
    for i, name in enumerate(names):
        tpl = copy.deepcopy(catalog['qlib_alpha158:' + name])
        tpl['template_id'] = f'test:item{i}'
        if i == 7:
            tpl['origin']['library'] = 'other'
        rid, payload = build_alpha_template_registry_payload(tpl)
        views.append({'entry': {'registry_id': rid, 'artifact_type': 'alpha_template',
                                'owner_tenant': 'tenant-a', 'checksum': payload.checksum,
                                'metadata': payload.metadata}})
    views[1]['entry']['owner_tenant'] = 'tenant-b'
    views[2]['entry']['checksum'] = 'sha256:' + '0' * 64
    views[3]['entry']['metadata']['alpha_template']['status'] = 'retired'
    gate = _PassGate(passed=False)
    search, store, demand, _ = setup_search(tmp_path, templates=views[::-1], gate=gate)
    _request_match(store, demand, ['volume', 'momentum'])
    row = search.run(demand)
    # Only slots 6 and 8 swap. The unrequested kbar follows both requested families.
    assert _attempted(row) == [f'test:item{i}' for i in (4, 5, 8, 7, 6, 0)]
    assert gate.counts == {'template:qlib_alpha158:volume': 3, 'template:other:volume': 1,
                           'template:qlib_alpha158:momentum': 1, 'template:qlib_alpha158:kbar': 1}
    assert row['discovery']['template_search']['excluded_by_reason'] == {
        'template_tenant_mismatch': 1, 'template_checksum_mismatch': 1, 'template_ineligible': 1}


def test_one_search_evaluates_ten_new_templates_and_the_next_one_continues(tmp_path):
    gate = _PassGate(passed=False)
    search, store, demand, _ = setup_search(tmp_path, gate=gate, templates=entries())
    assert (RUN_BUDGET, RUN_TIME_BUDGET_SECONDS, search.run_budget) == (10, 600.0, 10)
    first = search.run(demand)
    record = first['discovery']['template_search']
    assert record['templates_attempted'] == len(gate.families) == 10
    assert record['reason'] == 'run_budget_exhausted'
    assert sum(gate.counts.values()) == 10  # one family trial per evaluation
    second = search.run(demand)
    assert second['discovery']['template_search']['templates_attempted'] == 10
    assert len(_attempted(second)) == len(set(_attempted(second))) == 20 and sum(gate.counts.values()) == 20


@pytest.mark.parametrize('seconds_each, evaluated', [(250, 3), (300, 2), (600, 1)])
def test_no_evaluation_starts_once_the_time_budget_has_passed(tmp_path, seconds_each, evaluated):
    elapsed = [0.0]

    class SlowGate(_PassGate):
        def evaluate_candidate(self, request):
            elapsed[0] += seconds_each
            return super().evaluate_candidate(request)

    search, _, demand, _ = setup_search(tmp_path, gate=SlowGate(passed=False), templates=entries())
    search.clock = lambda: elapsed[0]
    record = search.run(demand)['discovery']['template_search']
    assert record['templates_attempted'] == len(record['attempts']) == evaluated
    assert record['reason'] == 'run_time_budget_exhausted'


def test_time_spent_loading_the_market_counts_toward_the_time_budget(tmp_path):
    elapsed = [0.0]
    gate = _PassGate(passed=False)
    search, _, demand, context = setup_search(tmp_path, gate=gate, templates=entries('qlib_alpha158:KMID'))
    search.clock = lambda: elapsed[0]
    search.context_loader = lambda d: elapsed.__setitem__(0, RUN_TIME_BUDGET_SECONDS) or context
    record = search.run(demand)['discovery']['template_search']
    assert record['reason'] == 'run_time_budget_exhausted' and not gate.families


def test_search_killed_after_the_third_evaluation_keeps_its_receipts_and_never_repeats_them(tmp_path):
    class Killed(BaseException):
        """Not an Exception, so the search cannot catch it and write anything more."""

    class DyingGate(_PassGate):
        def evaluate_candidate(self, request):
            if len(self.families) == 3:
                raise Killed
            return super().evaluate_candidate(request)

    search, store, demand, context = setup_search(tmp_path, gate=DyingGate(passed=False), templates=entries())
    with pytest.raises(Killed):
        search.run(demand)
    reloaded = ResearchDemandStore(store.path)
    row, = reloaded.list('tenant-a')
    kept = dict(row['discovery']['template_search']['attempts'])
    assert len(kept) == 3
    gate = _PassGate(passed=False)
    resumed = TemplateDemandSearch(store=reloaded, gate=gate, context_loader=lambda d: context,
                                   lock_path=tmp_path / 'search.lock', memory_limit_bytes=2 * 1024**3,
                                   cgroup_memory_max_path=tmp_path / 'no-cgroup-memory.max')
    after = resumed.run(row)['discovery']['template_search']['attempts']
    assert {aid: after[aid] for aid in kept} == kept
    assert len(after) == 13 and len({r['template_id'] for r in after.values()}) == 13
    assert len(gate.families) == 10


@pytest.mark.parametrize('failing', [False, True])
def test_a_passed_template_and_a_registration_error_do_not_stop_the_search(tmp_path, failing):
    class Registrar(_Registrar):
        def register_passed_attempt(self, **kwargs):
            registered = super().register_passed_attempt(**kwargs)
            if failing:
                raise RuntimeError('registry unavailable')
            return registered

    registrar = Registrar()
    search, _, demand, _ = setup_search(tmp_path, gate=_PassGate(), templates=entries())
    search.registrar = registrar
    record = search.run(demand)['discovery']['template_search']
    assert record['templates_attempted'] == len(registrar.calls) == 10
    assert record['reason'] == 'run_budget_exhausted'
    key = 'registration_error' if failing else 'registration'
    assert all(key in receipt for receipt in record['attempts'].values())


def test_memory_guard_is_read_before_each_evaluation_and_stops_a_later_one(tmp_path, monkeypatch):
    from services.research import template_demand_search as search_module
    from services.research.alpha_replication import revalidation_worker

    events, mib = [], 1024**2
    gate = _PassGate(passed=False)

    def rss(*_):
        events.append('guard')
        return (100 if len(gate.families) < 3 else 1000) * mib

    monkeypatch.setattr(search_module, 'process_rss_bytes', rss)
    monkeypatch.setattr(search_module, 'container_memory_limit_bytes', lambda *_: 1536 * mib)
    monkeypatch.setattr(revalidation_worker, 'release_free_memory', lambda: events.append('release'))
    search, _, demand, _ = setup_search(tmp_path, gate=gate, templates=entries())
    record = search.run(demand)['discovery']['template_search']
    assert record['templates_attempted'] == len(gate.families) == 3
    assert record['reason'] == (
        f'market_evaluation_over_memory:{1000 * mib}+{EVALUATION_MEMORY_INCREMENT_BYTES}:{1536 * mib}')
    assert events == ['release', 'guard'] * 4


@pytest.mark.parametrize('warm_child_mib,evaluations', [(715, RUN_BUDGET), (760, 1)])
def test_later_evaluations_reserve_the_warm_increment_with_the_service_pages(
        tmp_path, monkeypatch, warm_child_mib, evaluations):
    """Measured 60x487 child sizes with 180 MiB of service pages in a 1536 MiB container (limit 1382.4 MiB):
    245 + 180 + 640 starts, 715 + 180 + 448 = 1343 continues, a grown process (760) is refused."""
    from services.research import template_demand_search as search_module

    mib, gate = 1024**2, _PassGate(passed=False)
    service = tmp_path / 'service-statm'
    monkeypatch.setattr(search_module, 'process_rss_bytes', lambda path: mib * (
        180 if path == service else warm_child_mib if gate.families else 245))
    monkeypatch.setattr(search_module, 'container_memory_limit_bytes', lambda *_: 1536 * mib)
    search, _, demand, _ = setup_search(tmp_path, gate=gate, templates=entries())
    search.service_statm_path = service
    record = search.run(demand)['discovery']['template_search']
    assert record['templates_attempted'] == len(gate.families) == evaluations
    assert record['reason'] == ('run_budget_exhausted' if evaluations == RUN_BUDGET else
                                f'market_evaluation_over_memory:{940 * mib}+{448 * mib}:{1536 * mib}')


def test_run_record_holds_only_its_own_receipts_and_the_demand_total(tmp_path, monkeypatch, configured_owners):
    module = _load_service_module(data_dir=str(tmp_path / 'research'))
    store = module.research_demand_store
    demand = store.open('tenant-dev', {**BODY, 'persona_id': 'persona-template'})
    keys = ('tenant-dev', demand['demand_id'])
    store.record_template_search(*keys, {'attempts': {'earlier': {'status': 'rejected'}}})

    def launch(request):
        store.record_template_search(*keys, {
            'search_id': request['search_id'], 'attempts': {'new': {'status': 'rejected'}},
            'run_attempt_ids': ['new'], 'templates_attempted': 1, 'reason': 'search_completed'})
        return failure

    monkeypatch.setattr(module, '_launch_template_search', launch)
    request = {'tenant_id': 'tenant-dev', 'persona_id': 'persona-template', 'demand_id': demand['demand_id']}
    for failure in (None, 'child_exit_1'):
        result = module._template_search_result({**request, 'search_id': f'search-{failure}'})
        assert set(result['attempts']) == {'new'} and result['demand_receipt_count'] == 2
        row, = store.list('tenant-dev', 'persona-template')
        assert set(row['discovery']['template_search']['attempts']) == {'earlier', 'new'}

    monkeypatch.setattr(module, '_launch_template_search', lambda _: 'child_exit_1')  # died before any commit
    result = module._template_search_result({**request, 'search_id': 'search-dead'})
    assert result['attempts'] == {} and result['demand_receipt_count'] == 2


@pytest.mark.parametrize('reason', ['run_budget_exhausted', 'run_time_budget_exhausted'])
def test_both_budget_stops_read_as_a_normal_end(reason):
    """Every reader of the reason: BFF alpha factory, research task view, and both discovery probe stages."""
    from acceptance.discovery_pipeline_day import stage_gate_attempts, stage_template_search
    from services.control_plane.bff.console_gap import alpha_factory
    from services.control_plane.bff.research.routes import tasks

    now = datetime(2026, 12, 23, 10, 30, tzinfo=timezone.utc)
    demand = {'demand_id': 'rd-796e24e24bf2055d3c42', 'persona_id': 'persona-template',
              'discovery': {'template_search': {'reason': reason}}}
    run = {'run_id': 'rrun-20261223-101', 'status': 'completed', 'updated_at': '2026-12-23T10:10:00Z',
           'parameters': {'action_type': 'template_search', 'demand_id': demand['demand_id']},
           'template_search': {'reason': reason, 'templates_attempted': 3, 'excluded_by_reason': {}, 'attempts': {}}}
    item, = alpha_factory._search_items([demand], [run], {})
    assert (item['reason_code'], item['reason'], item['templates_attempted']) == (reason, reason, 3)
    assert tasks._project_demand({**demand, 'status': 'open', 'tried_families': []},
                                 None)['last_template_search_reason'] == reason
    board = {'data': {'scaffolded': [item], 'discovered': [], 'counts': {'passes': {'status': 'ok', 'value': 0}}},
             'meta': {'surfaces': {k: {'status': 'ok'} for k in ('alpha_factory_demands', 'alpha_factory_runs')}}}
    assert stage_template_search(board, now)['status'] == 'passed'
    assert stage_gate_attempts(board, now)['status'] == 'passed'


def install_baseline_search_child_fixtures():
    """Loaded by sitecustomize.py only inside the disposable baseline-guard child test."""
    import os
    from services.research import governed_market_dataset, template_demand_search

    log_path = Path(os.environ['SEARCH_BASELINE_RSS_LOG'])
    real_rss = template_demand_search.process_rss_bytes
    parent_statm = Path(f'/proc/{os.getppid()}/statm')

    def record_rss(statm_path=template_demand_search.PROC_STATM_PATH):
        value = real_rss(statm_path)
        if Path(statm_path) == parent_statm:
            with log_path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps({'service_rss_bytes': value}) + '\n')
        return value

    template_demand_search.process_rss_bytes = record_rss
    # Use the explicit hosted 1536 MiB limit (1610612736 B) rather than the test host's cgroup limit.
    template_demand_search.CGROUP_MEMORY_MAX_PATH = Path(os.environ['RESEARCH_ORCHESTRATOR_DATA_DIR']) / 'no-cgroup-max'
    real_init = template_demand_search.TemplateDemandSearch.__init__

    def patched_init(self, *args, **kwargs):
        kwargs.setdefault('cgroup_memory_max_path', template_demand_search.CGROUP_MEMORY_MAX_PATH)
        real_init(self, *args, **kwargs)

    template_demand_search.TemplateDemandSearch.__init__ = patched_init

    def load(*, strategy_id, as_of, policy):
        return attested_view(history_days=120)

    def owner(request, timeout):
        if '/api/personas/' in request.full_url:
            persona = request.full_url.split('/')[-1]
            body = {'tenant_id': 'tenant-a', 'persona_id': persona}
        else:
            body = entries(os.environ.get('SEARCH_BASELINE_TEMPLATE_ID', 'qlib_alpha158:KMID'))
        return io.BytesIO(json.dumps(body).encode())

    import urllib.request

    governed_market_dataset.load_settled_market_dataset = load
    urllib.request.urlopen = owner


def test_template_search_memory_guard_baseline_unchanged_after_regime_fit_in_same_service(tmp_path):
    """Run search -> real regime fit -> search in one fresh service process at the hosted 1536 MiB limit."""
    import os
    import subprocess
    import sys
    from services.research import template_search_process
    from services.research.tests.test_regime_research_route import _write_taiex_store

    # AC7: guard constants and time/run budgets remain unchanged.
    assert SEARCH_COLD_BYTES == 640 * 1024**2
    assert EVALUATION_MEMORY_INCREMENT_BYTES == 448 * 1024**2
    assert RUN_BUDGET == 10
    assert RUN_TIME_BUDGET_SECONDS == 600.0
    assert template_search_process.TIMEOUT_SECONDS == 1200

    hosted_limit = 1610612736
    store_root = tmp_path / 'regime-store'
    _, decision_time = _write_taiex_store(store_root, n=3650, seed=0, stay=0.992)
    site_dir = tmp_path / 'site'
    site_dir.mkdir()
    (site_dir / 'sitecustomize.py').write_text(
        "try:\n"
        "    import os\n"
        "    if os.environ.get('SEARCH_BASELINE_CHILD_FIXTURE') == '1':\n"
        "        from services.research.tests.test_template_demand_search import install_baseline_search_child_fixtures\n"
        "        install_baseline_search_child_fixtures()\n"
        "except BaseException:\n"
        "    import os\n"
        "    os._exit(78)\n",
        encoding='utf-8',
    )
    rss_log = tmp_path / 'service_rss.jsonl'
    repo_root = str(Path(__file__).resolve().parents[3])
    data_dir = tmp_path / 'research'
    script = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"os.environ['RESEARCH_ORCHESTRATOR_EVENT_STORE_BOOTSTRAP'] = '0'\n"
        f"os.environ['RESEARCH_ORCHESTRATOR_DATA_DIR'] = {str(data_dir)!r}\n"
        f"os.environ['ALPHA_REPLICATION_DATA_DIR'] = {str(tmp_path / 'alpha')!r}\n"
        f"os.environ['RESEARCH_REPLICATION_TRIAL_COUNTER_PATH'] = {str(tmp_path / 'trials.json')!r}\n"
        f"os.environ['RESEARCH_TEMPLATE_SEARCH_MEMORY_LIMIT_BYTES'] = {str(hosted_limit)!r}\n"
        "os.environ['RESEARCH_PERSONA_SERVICE_TOKEN'] = 'local-fixture'\n"
        "os.environ['RESEARCH_REGISTRY_SERVICE_TOKEN'] = 'local-fixture'\n"
        f"os.environ['RESEARCH_REGIME_STORE_ROOT'] = {str(store_root)!r}\n"
        f"os.environ['RESEARCH_REGIME_TRUSTED_NOW'] = {decision_time!r}\n"
        "os.environ['REGISTRY_STORE_BACKEND'] = 'memory'\n"
        f"os.environ['SEARCH_BASELINE_RSS_LOG'] = {str(rss_log)!r}\n"
        "os.environ['SEARCH_BASELINE_CHILD_FIXTURE'] = '1'\n"
        f"os.environ['PYTHONPATH'] = {os.pathsep.join([str(site_dir), repo_root])!r}\n"
        "import services.research.main as m\n"
        "reg_entries = {}\n"
        "reg_seq = [0]\n"
        "def fake_call(**kw):\n"
        "    if kw['method'] == 'GET':\n"
        "        sid = kw['url'].split('/strategies/')[1].split('/entries')[0]\n"
        "        return [{'entry': e} for e in reg_entries.values() if e['strategy_id'] == sid]\n"
        "    if kw['url'].endswith('/api/registry/entries'):\n"
        "        reg_seq[0] += 1\n"
        "        rid = f'reg-{reg_seq[0]}'\n"
        "        e = {**kw['body'], 'registry_id': rid, 'owner_tenant': kw['tenant_id']}\n"
        "        reg_entries[rid] = e\n"
        "        return {'entry': e}\n"
        "    rid = kw['url'].split('/entries/')[1].split('/advance')[0]\n"
        "    reg_entries[rid]['artifact_state'] = kw['body']['target_state']\n"
        "    return {'entry': reg_entries[rid]}\n"
        "m._retrain_call = fake_call\n"
        "def run_search(n, template_id):\n"
        "    os.environ['SEARCH_BASELINE_TEMPLATE_ID'] = template_id\n"
        "    d = m.research_demand_store.open('tenant-a', {\n"
        "        'persona_id': f'p-{n}', 'mandate': 'TW equity', 'missing_datasets': [],\n"
        "        'tried_families': [], 'short_measure': 'effective_bets', 'pool_version': 0,\n"
        "    })\n"
        "    rid = f'rrun-s-{n}'\n"
        "    params = {'action_type': 'template_search', 'tenant_id': 'tenant-a',\n"
        "              'persona_id': f'p-{n}', 'demand_id': d['demand_id']}\n"
        "    m.store.put_task({'task_id': rid, 'status': 'running', 'tenant_id': 'tenant-a'})\n"
        "    m.store.put_run({'id': rid, 'run_id': rid, 'task_id': rid, 'tenant_id': 'tenant-a',\n"
        "                     'adapter': 'template_demand_gate', 'status': 'queued',\n"
        "                     'created_at': '2026-12-03T23:59:59Z', 'parameters': params, 'events': []})\n"
        "    try:\n"
        "        m._execute_template_search(rid, params)\n"
        "    except (m._RetrainFinished, m._RetrainFailure) as exc:\n"
        "        return m.store.get_run(rid)['template_search']['reason'], type(exc).__name__\n"
        "    raise AssertionError('search did not terminate')\n"
        "s1_reason, s1_exc = run_search(1, 'qlib_alpha158:KMID')\n"
        f"rss_log = Path({str(rss_log)!r})\n"
        "readings_before = [json.loads(line)['service_rss_bytes'] for line in rss_log.read_text().splitlines()]\n"
        "m.store.put_task({'task_id': 'rrun-fit', 'status': 'running', 'tenant_id': 'tenant-a'})\n"
        "m.store.put_run({'id': 'rrun-fit', 'run_id': 'rrun-fit', 'task_id': 'rrun-fit', 'tenant_id': 'tenant-a',\n"
        "                 'adapter': 'regime_classifier_fit', 'status': 'queued', 'paper_only': True,\n"
        "                 'created_at': '2026-12-24T10:00:00Z',\n"
        "                 'parameters': {'action_type': 'regime_classifier_fit', 'tenant_id': 'tenant-a', 'market': 'TW'},\n"
        "                 'events': []})\n"
        "try:\n"
        "    m._execute_regime_fit('rrun-fit', m.store.get_run('rrun-fit')['parameters'])\n"
        "except m._RetrainFinished as done:\n"
        "    fit_outcome = (done.outcome, done.reason)\n"
        "s2_reason, s2_exc = run_search(2, 'qlib_alpha158:KLEN')\n"
        "readings_all = [json.loads(line)['service_rss_bytes'] for line in rss_log.read_text().splitlines()]\n"
        "readings_after = readings_all[len(readings_before):]\n"
        "forbidden = {\n"
        "    'numpy', 'pandas', 'scipy', 'statsmodels', 'sklearn', 'ruptures',\n"
        "    'pantheon_vendor_jumpmodels', 'vectorbt',\n"
        "    'services.research.regime.features', 'services.research.regime.models',\n"
        "    'services.research.regime.validation',\n"
        "}\n"
        "found = sorted(mod for mod in sys.modules if mod in forbidden or mod.split('.')[0] in forbidden)\n"
        "fit_run = m.store.get_run('rrun-fit')\n"
        "print(json.dumps({\n"
        "    's1': [s1_reason, s1_exc],\n"
        "    's2': [s2_reason, s2_exc],\n"
        "    'fit_outcome': fit_outcome,\n"
        "    'child_peak_rss_bytes': fit_run['regime_fit'].get('child_peak_rss_bytes'),\n"
        "    'service_rss_before': readings_before[0],\n"
        "    'service_rss_after': readings_after[0],\n"
        "    'forbidden': found,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, '-B', '-c', script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=180,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data['s1'][0] == 'search_completed' and data['s1'][1] == '_RetrainFinished', data
    assert data['s2'][0] == 'search_completed' and data['s2'][1] == '_RetrainFinished', data
    assert 'market_evaluation_over_memory' not in data['s2'][0]
    assert data['fit_outcome'] == ['regime_fit_completed', 'candidates_only'], data
    assert data['child_peak_rss_bytes'] and data['child_peak_rss_bytes'] > 0
    assert data['forbidden'] == [], data['forbidden']
    assert abs(data['service_rss_after'] - data['service_rss_before']) <= 32 * 1024**2, data


def _refused_then_resent(tmp_path, families_first, *, passing=("momentum",)):
    """One match through the real search and registrar, sent first with ``families_first``."""
    from services.research.tests import test_template_match_receipts as receipts

    gate = receipts.FamilyGate(passing=passing)
    search, store, demand, _ = receipts.build(tmp_path, gate=gate, templates=(receipts.MOMENTUM,))

    def run(families):
        receipts.request_matches(store, demand, (receipts.M_A, "seed-1", families))
        return search.run(demand)["discovery"]["template_search"]["match_evaluations"][receipts.M_A]

    return run, run(families_first), search, gate


@pytest.mark.parametrize("families_first,reason", [
    ([], "match_without_family"),
    (["alpha", "carry"], "no_registered_template_for_families:alpha,carry"),
])
def test_reopened_refusal_never_borrows_an_attempt_that_was_not_made_for_the_match(
        tmp_path, families_first, reason):
    run, first, search, _ = _refused_then_resent(tmp_path, families_first)
    assert (first["status"], first["reason"]) == ("no_eligible_template", reason)
    # The template was already evaluated unbound in the first run, so this match has nothing left to evaluate.
    assert run(["momentum"])["reason"] == "no_unbound_evaluation_for_families:momentum"
    assert not search.registrar.calls[1:]


@pytest.mark.parametrize("passing,status,registrations", [(("momentum",), "registered", 1), ((), "gate_rejected", 0)])
def test_newly_supplied_family_reaches_the_gate_and_registrar_and_the_outcome_is_final(
        tmp_path, passing, status, registrations):
    from services.research.tests import test_template_match_receipts as receipts

    gate = receipts.FamilyGate(passing=passing)
    # The first run can only evaluate a volume template, so momentum is still unspent when its family arrives.
    search, store, demand, _ = receipts.build(tmp_path, gate=gate, templates=(receipts.VOLUME,))
    receipts.request_matches(store, demand, (receipts.M_A, "seed-1", []))
    first = search.run(demand)["discovery"]["template_search"]["match_evaluations"][receipts.M_A]
    assert first["reason"] == "match_without_family"

    loader = search.context_loader
    search.context_loader = lambda d: {**loader(d), "templates": entries(receipts.MOMENTUM)}
    receipts.request_matches(store, demand, (receipts.M_A, "seed-1", ["momentum"]))
    second = search.run(demand)["discovery"]["template_search"]["match_evaluations"][receipts.M_A]
    assert second["status"] == status
    assert len(search.registrar.calls) == registrations and len(gate.families) == 2

    receipts.request_matches(store, demand, (receipts.M_A, "seed-1", ["volume"]))
    third = search.run(demand)["discovery"]["template_search"]["match_evaluations"][receipts.M_A]
    assert third == second and len(gate.families) == 2  # a real evaluation is never reopened


@pytest.mark.parametrize("refused_in_run", [1, 2])
def test_search_in_flight_cannot_restore_a_refusal_that_newer_requests_reopened(tmp_path, refused_in_run):
    """Discovery supplies the family while a search that loaded the older requests is still running."""
    from services.research.tests import test_template_match_receipts as receipts

    gate = receipts.FamilyGate(passing=("momentum",))
    search, store, demand, _ = receipts.build(tmp_path, gate=gate, templates=(receipts.VOLUME,))
    receipts.request_matches(store, demand, (receipts.M_A, "seed-1", []))
    if refused_in_run == 2:  # the stale run carries an earlier refusal; in run 1 it computes one itself
        search.run(demand)
    loader = search.context_loader

    def resend_during_search(d):
        receipts.request_matches(store, demand, (receipts.M_A, "seed-1", ["momentum"]))
        return loader(d)

    search.context_loader = resend_during_search
    stored = search.run(demand)["discovery"]
    assert stored["last_run"]["match_requests"][0]["families"] == ["momentum"]
    assert receipts.M_A not in stored["template_search"]["match_evaluations"]

    search.context_loader = lambda d: {**loader(d), "templates": entries(receipts.MOMENTUM)}
    row = search.run(demand)["discovery"]["template_search"]
    outcome = row["match_evaluations"][receipts.M_A]
    assert outcome["status"] == "registered"
    assert row["attempts"][outcome["registered"][0]]["match_ids"] == [receipts.M_A]


@pytest.mark.parametrize("passing,status", [(("momentum",), "registered"), ((), "gate_rejected")])
def test_search_in_flight_keeps_a_real_outcome_when_newer_requests_differ(tmp_path, passing, status):
    from services.research.tests import test_template_match_receipts as receipts

    run, first, search, _ = _refused_then_resent(tmp_path, ["momentum"], passing=passing)
    assert first["status"] == status
    loader = search.context_loader

    def resend_during_search(d):
        receipts.request_matches(search.store, d, (receipts.M_A, "seed-1", ["volume"]))
        return loader(d)

    search.context_loader = resend_during_search
    assert run(["momentum"]) == first


@pytest.mark.parametrize("persona_id", [
    "persona-2448c7053e33ea48da47", "persona-6507750312870d03a241", "persona-ee7112a829d38b9135ac"])
@pytest.mark.parametrize("hints,status,reason", [
    (["momentum"], "registered", None),
    (["trading volume spikes"], "no_eligible_template", "match_without_family"),
])
def test_scored_seed_match_keeps_its_family_through_search_and_registrar(tmp_path, persona_id, hints, status, reason):
    """Real scorer -> match request -> demand store -> template search -> registrar call, for one seed."""
    from services.control_plane.persona.persona_strategy_discovery import discover_for_demand
    from services.persona.pool_autonomy_cycle import PoolAutonomyCycle
    from services.research.tests import test_template_match_receipts as receipts

    persona = {"persona_id": persona_id, "name": persona_id, "mandate": "TWSE equity", "strategy_family": "pairs",
               "lifecycle_state": "research_only", "status": "active", "created_at": "2026-06-10T00:00:00Z",
               "metadata": {"market_scope": ["TWSE"], "asset_classes": ["equity"], "holding_periods": ["swing"],
                            "allowed_research_backends": ["qlib"], "allowed_source_scopes": ["open"],
                            "data_availability_scope": ["ohlcv"]}}
    seed = {"seed_id": "seed-1", "hypothesis": "TWSE equity momentum news", "asset_class": ["equity"],
            "market_scope": ["TWSE"], "required_data": ["ohlcv"], "feature_hints": hints, "confidence": .6,
            "holding_period": "swing", "backend_hint": "qlib", "metadata": {"source_license_scope": "open"}}
    found = discover_for_demand(persona, {"tried_families": [], "short_measure": "no_live_members"},
                                strategy_seeds=[seed], strategy_specs=[], max_matches=8)
    requests = PoolAutonomyCycle._match_requests(found["matches"])
    assert [r["matched_object_id"] for r in requests] == ["seed-1"]

    search, store, _, _ = receipts.build(tmp_path, gate=receipts.FamilyGate(passing=("momentum",)),
                                         templates=(receipts.MOMENTUM,))
    # this persona's own demand (build opens one for persona-6507 only)
    demand = store.open("tenant-a", dict(persona_id=persona_id, mandate="TW equity", missing_datasets=[],
                                         tried_families=[], short_measure="effective_bets", pool_version=0))
    assert demand["persona_id"] == persona_id
    registered_for, register = [], search.registrar.register_passed_attempt
    search.registrar.register_passed_attempt = lambda **kw: (
        registered_for.append((kw["demand"]["persona_id"], kw["demand"]["demand_id"])), register(**kw))[1]
    store.record_discovery("tenant-a", demand["demand_id"],
                           {"run_at": "2026-12-26T00:00:00Z", "actions": [], "match_requests": requests})
    searched = search.run(demand)
    assert (searched["persona_id"], searched["demand_id"]) == (persona_id, demand["demand_id"])
    row = searched["discovery"]["template_search"]
    assert row["attempts"]
    for attempt in row["attempts"].values():
        assert (attempt["persona_id"], attempt["demand_ref"]) == (persona_id, demand["demand_id"])
    assert registered_for == [(persona_id, demand["demand_id"])]
    outcome = row["match_evaluations"][requests[0]["match_id"]]
    assert (outcome["status"], outcome.get("reason")) == (status, reason)
    assert outcome["families"] == (["momentum"] if status == "registered" else [])
    if status == "registered":
        assert search.registrar.calls == outcome["registered"]
        assert row["attempts"][outcome["registered"][0]]["match_ids"] == [requests[0]["match_id"]]


# --- POOL-REFILL-DISCOVERY-SEARCH-ORDER-20261229: the search starts after this cycle's discovery ---

def _ordered_cycle(tmp_path, monkeypatch, *, queued, passed=True, old_research=False, run_budget=1,
                   templates=('alpha101:#12', 'qlib_alpha158:CORD10')):
    """Real cycle and Research demand routes and run records; only the child interpreter runs in process."""
    from services.persona import test_persona_demand_discovery as discovery

    service = _load_service_module(data_dir=str(tmp_path / 'research'))
    world = discovery.World(tmp_path, [])
    world.demands = service.research_demand_store
    world.registry_specs = [discovery._news_ticket('same', ['tw_price_daily.close', 'tw_price_daily.volume'])]
    gate, registrar = _PassGate(passed=passed), _Registrar()
    context = {'dataset': attested_view(history_days=120), 'universe': ['2330.TW', '0050.TW'],
               'templates': entries(*templates)}
    launches, waiting = [], []

    def launch(request):
        launches.append(request['demand_id'])

        class Store:
            def __getattr__(self, name):
                return getattr(service.research_demand_store, name)

            def record_template_search(self, tenant, demand_id, record, **kwargs):
                return service.research_demand_store.record_template_search(
                    tenant, demand_id, {**record, 'search_id': request['search_id']}, **kwargs)

        TemplateDemandSearch(store=Store(), gate=gate, registrar=registrar, run_budget=run_budget,
                             context_loader=lambda _: context, lock_path=tmp_path / 'search.lock',
                             cgroup_memory_max_path=tmp_path / 'no-cgroup-memory.max').run(
                                 service._search_demand(request))

    def execute(run_id, params):
        try:
            service._execute_template_search(run_id, params)
        except service._RetrainFinished:
            service._retrain_record(run_id, status='completed')

    monkeypatch.setattr(service, '_launch_template_search', launch)
    monkeypatch.setattr(service, '_trigger_retrain_execution',
                        # like the real trigger, a run already waiting for the slot is not started twice
                        (lambda *run: run in waiting or waiting.append(run)) if queued else execute)

    def transport(method, service_name, path, tenant, body=None):
        if path.endswith('/persona-demands/reconcile'):
            if old_research:  # the previous route never reads the flag and never confirms a hold
                body = {k: v for k, v in body.items() if k != 'search'}
            return service.reconcile_persona_research_demands(body, tenant_id=tenant)
        if path.endswith('/actions'):
            return service.record_persona_research_demand_discovery(path.split('/')[-2], body, tenant_id=tenant)
        return world.transport(method, service_name, path, tenant, body)

    world.ports.transport = transport

    def run(packet='pk1'):
        out = world.run(packet)
        while waiting:
            execute(*waiting.pop(0))
        return out

    return SimpleNamespace(world=world, service=service, run=run, launches=launches, gate=gate,
                           registrar=registrar, discovery=discovery)


def _open_cycle_demand(env, measure, tenant=None, persona=None):
    return env.service.research_demand_store.open(tenant or env.discovery.TENANT, dict(
        persona_id=persona or env.discovery.PERSONA['persona_id'], mandate='TW equity', missing_datasets=[],
        tried_families=[], short_measure=measure, pool_version=1))


@pytest.mark.parametrize('queued', [False, True], ids=['immediate', 'queued'])
@pytest.mark.parametrize('existing', [False, True], ids=['new-demand', 'existing-demand'])
@pytest.mark.parametrize('passed', [True, False], ids=['registered', 'gate-rejected'])
def test_cycle_match_is_recorded_before_the_search_picks_its_template(
        tmp_path, monkeypatch, configured_owners, queued, existing, passed):
    env = _ordered_cycle(tmp_path, monkeypatch, queued=queued, passed=passed)
    if existing:
        _open_cycle_demand(env, 'no_live_members')
    out = env.run()
    assert out['status'] == 'completed', out
    row, = env.service.research_demand_store.list(env.discovery.TENANT)
    match, = row['discovery']['last_run']['match_requests']
    assert match['families'] == ['volume']
    search = row['discovery']['template_search']
    attempt, = search['attempts'].values()
    assert attempt['template_id'] == 'qlib_alpha158:CORD10'  # not the registry-order alpha101:#12
    assert attempt['match_ids'] == [match['match_id']]
    assert search['match_evaluations'][match['match_id']]['status'] == ('registered' if passed else 'gate_rejected')
    assert bool(env.registrar.calls) is passed
    assert env.launches == [row['demand_id']]
    assert len(env.service.store.list_runs()) == 1


@pytest.mark.parametrize('broken', [None, 'sources', 'record', 'regime_or_candidates'])
def test_cycle_searches_each_open_demand_once_and_only_in_its_scope(tmp_path, monkeypatch, configured_owners, broken):
    env = _ordered_cycle(tmp_path, monkeypatch, queued=False)
    mine = {_open_cycle_demand(env, m)['demand_id'] for m in ('no_live_members', 'effective_bets')}
    others = [_open_cycle_demand(env, 'no_live_members', tenant='t2'),
              _open_cycle_demand(env, 'no_live_members', persona='p-other')]
    if broken == 'sources':
        env.world.loader_fails = True
    elif broken == 'record':
        monkeypatch.setattr(env.world.ports, 'record_discovery', Mock(side_effect=ConnectionError('down')))
    elif broken:
        monkeypatch.setattr(env.world.ports, 'candidates', Mock(side_effect=ConnectionError('owner down')))
    for cycle, packet in enumerate(('pk1', 'pk2'), 1):
        out = env.run(packet)
        assert out['status'] == ('failed' if broken == 'regime_or_candidates' else 'completed'), out
        if out['status'] == 'failed':
            assert 'owner down' in out['reason']
        assert sorted(env.launches) == sorted(list(mine) * cycle)
    store = env.service.research_demand_store
    for other in others:
        row, = [r for r in store.list(other['tenant_id']) if r['demand_id'] == other['demand_id']]
        assert 'discovery' not in row


def test_reconcile_without_the_search_flag_still_searches(tmp_path, monkeypatch, configured_owners):
    env = _ordered_cycle(tmp_path, monkeypatch, queued=False)
    demand = _open_cycle_demand(env, 'no_live_members')
    body = {'persona_id': demand['persona_id'], 'members': []}
    env.service.reconcile_persona_research_demands({**body, 'search': False}, tenant_id=demand['tenant_id'])
    assert env.launches == [] and env.service.store.list_runs() == []
    env.service.reconcile_persona_research_demands(body, tenant_id=demand['tenant_id'])
    assert env.launches == [demand['demand_id']]


@pytest.mark.parametrize('old_research', [False, True], ids=['new-research', 'old-research'])
def test_a_failed_first_read_searches_the_open_demand_once_and_keeps_its_error(
        tmp_path, monkeypatch, configured_owners, old_research):
    from services.research import query_plan

    env = _ordered_cycle(tmp_path, monkeypatch, queued=False, old_research=old_research)
    demand = _open_cycle_demand(env, 'no_live_members')
    monkeypatch.setattr(query_plan, 'QUERY_VOCABULARY_PATH', tmp_path / 'missing-vocabulary.json')
    out = env.run()
    assert (out['status'], out['step']) == ('failed', 'observe'), out
    assert '503' in out['reason']
    assert env.launches == [demand['demand_id']]


@pytest.mark.parametrize('queued', [False, True], ids=['immediate', 'queued'])
def test_a_research_that_ignores_the_flag_gets_no_extra_search(tmp_path, monkeypatch, configured_owners, queued):
    env = _ordered_cycle(tmp_path, monkeypatch, queued=queued, old_research=True, passed=False,
                         templates=('alpha101:#12', 'qlib_alpha158:CORD10', 'qlib_alpha158:KMID',
                                    'qlib_alpha158:ROC5'))
    _open_cycle_demand(env, 'no_live_members')
    assert env.run()['status'] == 'completed'
    # one per cycle read, as before this change; a queued run waiting for the slot absorbs the second
    assert len(env.launches) == len(env.service.store.list_runs()) == (1 if queued else 2)


def test_no_open_demand_adds_no_read_before_a_pending_publication(tmp_path, monkeypatch, configured_owners):
    env = _ordered_cycle(tmp_path, monkeypatch, queued=False)
    env.world.members = [{'stage': 'active', 'artifact_ref': 'existing'}]
    reads, published, transport = [], [], env.world.ports.transport

    def two_reads_only(method, service_name, path, tenant, body=None):
        if path.endswith('/persona-demands/reconcile'):
            reads.append(path)
            if len(reads) > 2:
                raise TimeoutError('a read with no search work')
        return transport(method, service_name, path, tenant, body)

    env.world.ports.transport = two_reads_only
    env.world.ports.propose_evolution = lambda *_: {'status': 'proposed'}
    env.world.ports.publication_state = lambda _: {'published': {'2': {'status': 'dispatched', 'pool_version': 2}}}
    env.world.ports.publish_pool = lambda _, version: published.append(version) or {'status': 'dispatched'}
    persona = env.discovery.PERSONA
    out = env.world.cycle.run(persona, {'pool': env.world.current(persona['persona_id'], persona['tenant_id']),
                                        'pool_health': {'demand_reasons': []}, 'unavailable': []}, 'pk1')
    assert out['status'] == 'completed', out
    assert len(reads) == 2 and published == [2] and env.launches == []


def test_a_new_demand_is_searched_when_the_read_after_it_gets_no_answer(tmp_path, monkeypatch, configured_owners):
    env = _ordered_cycle(tmp_path, monkeypatch, queued=False)
    reads, transport = [], env.world.ports.transport

    def lose_second_read(method, service_name, path, tenant, body=None):
        if path.endswith('/persona-demands/reconcile'):
            reads.append(path)
            if len(reads) == 2:
                raise TimeoutError('no answer')
        return transport(method, service_name, path, tenant, body)

    env.world.ports.transport = lose_second_read
    out = env.run()
    assert (out['status'], out['step']) == ('failed', 'discover'), out
    row, = env.service.research_demand_store.list(env.discovery.TENANT)
    assert env.launches == [row['demand_id']]


# --- RESEARCH-TEMPLATE-SEARCH-TRANSIENT-RETRY-20261230: bounded transient GET retries in _retrain_call ---

def _fake_json_response(payload):
    return io.BytesIO(json.dumps(payload).encode('utf-8'))


def _fake_http_error(url, code, detail='owner error'):
    import urllib.error

    body = json.dumps({'detail': detail}).encode('utf-8')
    return urllib.error.HTTPError(url, code, detail, {}, io.BytesIO(body))


def _make_transient_error(kind, url='http://persona:8002/api/personas/p-1'):
    import urllib.error

    if kind == 'URLError':
        return urllib.error.URLError('container restarting')
    if kind == 'TimeoutError':
        return TimeoutError('timed out')
    if kind == 'OSError':
        return OSError('connection reset')
    return _fake_http_error(url, kind, f'HTTP {kind} transient')


@pytest.mark.parametrize('error_kind', ['URLError', 'TimeoutError', 'OSError', 502, 503, 504])
@pytest.mark.parametrize('failures', [1, 2])
def test_retrain_call_get_retries_transient_errors_then_succeeds(
    tmp_path, monkeypatch, configured_owners, error_kind, failures
):
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    url = 'http://persona:8002/api/personas/p-1'
    attempts = []
    sleeps = []

    def fake_urlopen(request, timeout):
        attempts.append((request.get_method(), request.full_url, timeout))
        if len(attempts) <= failures:
            raise _make_transient_error(error_kind, url)
        return _fake_json_response(HOSTED_PERSONA)

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    result = module._retrain_call(
        step='template_mandate',
        service='persona',
        method='GET',
        url=url,
        tenant_id='tenant-a',
        token_variable='RESEARCH_PERSONA_SERVICE_TOKEN',
        max_attempts=module._RETRAIN_GET_MAX_ATTEMPTS,
        sleep=sleeps.append,
    )
    assert result == HOSTED_PERSONA
    assert len(attempts) == failures + 1
    assert sleeps == ([0.5] if failures == 1 else [0.5, 1.0])
    assert sum(sleeps) <= 2.0


@pytest.mark.parametrize('error_kind', ['URLError', 'TimeoutError', 'OSError', 502, 503, 504])
def test_retrain_call_get_exhausted_raises_exact_retrain_failure(
    tmp_path, monkeypatch, configured_owners, error_kind
):
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    url = 'http://persona:8002/api/personas/p-1'
    attempts = []
    sleeps = []

    def fake_urlopen(request, timeout):
        attempts.append(request.get_method())
        raise _make_transient_error(error_kind, url)

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(module._RetrainFailure) as exc_info:
        module._retrain_call(
            step='template_mandate',
            service='persona',
            method='GET',
            url=url,
            tenant_id='tenant-a',
            token_variable='RESEARCH_PERSONA_SERVICE_TOKEN',
            max_attempts=module._RETRAIN_GET_MAX_ATTEMPTS,
            sleep=sleeps.append,
        )
    assert exc_info.value.step == 'template_mandate'
    if isinstance(error_kind, int):
        assert exc_info.value.detail == f'persona returned HTTP {error_kind}: HTTP {error_kind} transient'
    else:
        err = _make_transient_error(error_kind, url)
        assert exc_info.value.detail == f'persona request failed: {type(err).__name__}: {err}'
    assert len(attempts) == 3
    assert sleeps == [0.5, 1.0]
    assert sum(sleeps) <= 2.0


def test_retrain_call_get_total_backoff_capped_at_two_seconds(tmp_path, monkeypatch, configured_owners):
    import urllib.error
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    attempts = []
    sleeps = []

    def fake_urlopen(request, timeout):
        attempts.append(request.get_method())
        raise urllib.error.URLError('still reloading')

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(module._RetrainFailure) as exc_info:
        module._retrain_call(
            step='template_mandate',
            service='persona',
            method='GET',
            url='http://persona:8002/api/personas/p-1',
            tenant_id='tenant-a',
            token_variable='RESEARCH_PERSONA_SERVICE_TOKEN',
            max_attempts=10,
            retry_backoffs=(1.5, 1.5),
            sleep=sleeps.append,
        )
    assert exc_info.value.step == 'template_mandate'
    assert len(attempts) == module._RETRAIN_GET_MAX_ATTEMPTS == 3
    assert sleeps == [1.5, 0.5]
    assert sum(sleeps) == pytest.approx(2.0)


@pytest.mark.parametrize('method', ['POST', 'PUT', 'PATCH', 'DELETE'])
@pytest.mark.parametrize('error_kind', ['URLError', 'TimeoutError', 'OSError', 502, 503, 504])
def test_retrain_call_non_get_never_retries(tmp_path, monkeypatch, configured_owners, method, error_kind):
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    url = 'http://registry:8087/api/registry/entries'
    attempts = []
    sleeps = []

    def fake_urlopen(request, timeout):
        attempts.append(request.get_method())
        raise _make_transient_error(error_kind, url)

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(module._RetrainFailure) as exc_info:
        module._retrain_call(
            step='register_candidate',
            service='registry',
            method=method,
            url=url,
            tenant_id='tenant-a',
            token_variable='RESEARCH_REGISTRY_SERVICE_TOKEN',
            body={'ok': True} if method != 'DELETE' else None,
            max_attempts=module._RETRAIN_GET_MAX_ATTEMPTS,
            sleep=sleeps.append,
        )
    assert exc_info.value.step == 'register_candidate'
    assert attempts == [method]
    assert sleeps == []


@pytest.mark.parametrize(
    'status,expected_exc_name',
    [
        (400, '_OwnerRejection'),
        (401, '_RetrainFailure'),
        (403, '_RetrainFailure'),
        (404, '_OwnerRejection'),
        (408, '_RetrainFailure'),
        (409, '_OwnerRejection'),
        (422, '_OwnerRejection'),
        (429, '_RetrainFailure'),
        (500, '_RetrainFailure'),
    ],
)
def test_retrain_call_4xx_and_non_transient_500_never_retry(
    tmp_path, monkeypatch, configured_owners, status, expected_exc_name
):
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    url = 'http://persona:8002/api/personas/p-1'
    attempts = []
    sleeps = []

    def fake_urlopen(request, timeout):
        attempts.append(request.get_method())
        raise _fake_http_error(url, status, f'status {status}')

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    expected_exc = getattr(module, expected_exc_name)
    with pytest.raises(expected_exc) as exc_info:
        module._retrain_call(
            step='template_mandate',
            service='persona',
            method='GET',
            url=url,
            tenant_id='tenant-a',
            token_variable='RESEARCH_PERSONA_SERVICE_TOKEN',
            max_attempts=module._RETRAIN_GET_MAX_ATTEMPTS,
            sleep=sleeps.append,
        )
    if expected_exc_name == '_OwnerRejection':
        assert exc_info.value.status == status
    else:
        assert exc_info.value.step == 'template_mandate'
    assert attempts == ['GET']
    assert sleeps == []


def test_retrain_call_value_error_and_missing_token_fail_closed_without_retry(
    tmp_path, monkeypatch, configured_owners
):
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    attempts = []
    sleeps = []

    def bad_json_urlopen(request, timeout):
        attempts.append(request.get_method())
        return io.BytesIO(b'{not-json')

    monkeypatch.setattr(urllib.request, 'urlopen', bad_json_urlopen)
    with pytest.raises(module._RetrainFailure) as exc_info:
        module._retrain_call(
            step='template_mandate',
            service='persona',
            method='GET',
            url='http://persona:8002/api/personas/p-1',
            tenant_id='tenant-a',
            token_variable='RESEARCH_PERSONA_SERVICE_TOKEN',
            max_attempts=module._RETRAIN_GET_MAX_ATTEMPTS,
            sleep=sleeps.append,
        )
    assert exc_info.value.step == 'template_mandate'
    assert attempts == ['GET']
    assert sleeps == []

    attempts.clear()
    monkeypatch.delenv('RESEARCH_PERSONA_SERVICE_TOKEN', raising=False)
    monkeypatch.delenv('RESEARCH_PERSONA_SERVICE_TOKEN_FILE', raising=False)
    with pytest.raises(module._RetrainFailure) as exc_info:
        module._retrain_call(
            step='template_mandate',
            service='persona',
            method='GET',
            url='http://persona:8002/api/personas/p-1',
            tenant_id='tenant-a',
            token_variable='RESEARCH_PERSONA_SERVICE_TOKEN',
            max_attempts=module._RETRAIN_GET_MAX_ATTEMPTS,
            sleep=sleeps.append,
        )
    assert exc_info.value.step == 'template_mandate'
    assert attempts == []
    assert sleeps == []


def test_template_search_context_recovers_from_transient_template_mandate_urlerror(
    tmp_path, monkeypatch, configured_owners
):
    import urllib.error
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    demand = {'tenant_id': 'tenant-a', 'persona_id': BODY['persona_id'], 'demand_id': 'rd-retry-1'}
    monkeypatch.setattr(module, '_load_template_search_governed_dataset', lambda *a, **kw: attested_view(history_days=10))
    sleeps = []
    monkeypatch.setattr(module, '_RETRAIN_GET_RETRY_SLEEP', sleeps.append)

    # Case A: single URLError on template_mandate recovers cleanly.
    persona_calls = []
    registry_calls = []

    def recover_urlopen(request, timeout):
        if '/api/personas/' in request.full_url:
            persona_calls.append(request.full_url)
            if len(persona_calls) == 1:
                raise urllib.error.URLError('container reload')
            return _fake_json_response(HOSTED_PERSONA)
        assert '/api/registry/alpha-templates' in request.full_url
        registry_calls.append(request.full_url)
        return _fake_json_response(entries('qlib_alpha158:KMID'))

    monkeypatch.setattr(urllib.request, 'urlopen', recover_urlopen)
    ctx = module._template_search_context(demand)
    assert len(persona_calls) == 2
    assert len(registry_calls) == 1
    assert sleeps == [0.5]
    assert ctx['universe'] == ['0050.TW', '2330.TW']
    assert len(ctx['templates']) == 1

    # Case B: exhausted URLErrors on template_mandate raise _RetrainFailure(step="template_mandate").
    persona_calls.clear()
    registry_calls.clear()
    sleeps.clear()

    def exhausted_urlopen(request, timeout):
        if '/api/personas/' in request.full_url:
            persona_calls.append(request.full_url)
            raise urllib.error.URLError('container still down')
        registry_calls.append(request.full_url)
        return _fake_json_response(entries('qlib_alpha158:KMID'))

    monkeypatch.setattr(urllib.request, 'urlopen', exhausted_urlopen)
    with pytest.raises(module._RetrainFailure) as exc_info:
        module._template_search_context(demand)
    assert exc_info.value.step == 'template_mandate'
    assert len(persona_calls) == 3
    assert len(registry_calls) == 0
    assert sleeps == [0.5, 1.0]
    assert sum(sleeps) <= 2.0

    # Case C: single URLError on template_registry recovers cleanly; exhausted fails with step="template_registry".
    persona_calls.clear()
    registry_calls.clear()
    sleeps.clear()

    def registry_recover_urlopen(request, timeout):
        if '/api/personas/' in request.full_url:
            persona_calls.append(request.full_url)
            return _fake_json_response(HOSTED_PERSONA)
        assert '/api/registry/alpha-templates' in request.full_url
        registry_calls.append(request.full_url)
        if len(registry_calls) == 1:
            raise urllib.error.URLError('registry reload')
        return _fake_json_response(entries('qlib_alpha158:KMID'))

    monkeypatch.setattr(urllib.request, 'urlopen', registry_recover_urlopen)
    ctx = module._template_search_context(demand)
    assert len(persona_calls) == 1
    assert len(registry_calls) == 2
    assert sleeps == [0.5]
    assert len(ctx['templates']) == 1

    persona_calls.clear()
    registry_calls.clear()
    sleeps.clear()

    def registry_exhausted_urlopen(request, timeout):
        if '/api/personas/' in request.full_url:
            persona_calls.append(request.full_url)
            return _fake_json_response(HOSTED_PERSONA)
        assert '/api/registry/alpha-templates' in request.full_url
        registry_calls.append(request.full_url)
        raise urllib.error.URLError('registry still down')

    monkeypatch.setattr(urllib.request, 'urlopen', registry_exhausted_urlopen)
    with pytest.raises(module._RetrainFailure) as exc_info:
        module._template_search_context(demand)
    assert exc_info.value.step == 'template_registry'
    assert len(persona_calls) == 1
    assert len(registry_calls) == 3
    assert sleeps == [0.5, 1.0]
    assert sum(sleeps) <= 2.0


@pytest.mark.parametrize('error_kind', ['URLError', 'TimeoutError', 'OSError', 502, 503, 504])
def test_retrain_call_get_defaults_to_single_attempt_without_retry(
    tmp_path, monkeypatch, configured_owners, error_kind
):
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    url = 'http://registry:8087/api/registry/strategy-artifacts/art-1'
    attempts = []
    sleeps = []

    def fake_urlopen(request, timeout):
        attempts.append(request.get_method())
        raise _make_transient_error(error_kind, url)

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(module._RetrainFailure) as exc_info:
        module._retrain_call(
            step='read_alpha_gate',
            service='registry',
            method='GET',
            url=url,
            tenant_id='tenant-a',
            token_variable='RESEARCH_REGISTRY_SERVICE_TOKEN',
            sleep=sleeps.append,
        )
    assert exc_info.value.step == 'read_alpha_gate'
    assert attempts == ['GET']
    assert sleeps == []


@pytest.mark.parametrize(
    'start_at,expected_timeout,expected_end',
    [
        (0.0, 1.0, 1.0),
        (1.9, 0.1, 2.0),
    ],
)
def test_alpha_registry_reader_preserves_board_deadline_and_single_read_cap(
    tmp_path, monkeypatch, configured_owners, start_at, expected_timeout, expected_end
):
    import urllib.request

    module = _load_service_module(data_dir=str(tmp_path))
    now = [0.0]
    sleeps = []
    calls = []

    def fake_sleep(dt):
        sleeps.append(dt)
        now[0] += dt

    monkeypatch.setattr(module.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(module.time, 'sleep', fake_sleep)
    monkeypatch.setattr(module, '_RETRAIN_GET_RETRY_SLEEP', fake_sleep)

    reader = module._alpha_registry_reader('tenant-a')
    now[0] = start_at

    def fake_urlopen(request, timeout):
        calls.append((now[0], timeout, request.get_method()))
        now[0] += timeout
        raise TimeoutError('registry read timed out')

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    result = reader('strategy-artifacts', 'art-1')
    assert result == {}
    assert len(calls) == 1
    assert calls[0][0] == pytest.approx(start_at)
    assert calls[0][1] == pytest.approx(expected_timeout)
    assert calls[0][2] == 'GET'
    assert sleeps == []
    assert now[0] == pytest.approx(expected_end)
    assert now[0] <= 2.0 + 1e-9

    if start_at == 1.9:
        second = reader('strategy-artifacts', 'art-2')
        assert second == {}
        assert len(calls) == 1


@pytest.mark.parametrize('positive,rank', [(0, True), (1, False), (19, False), (20, True)])
def test_rank_thresholds_include_five_and_ninety_five_percent_in_positive_rule(positive, rank):
    from services.research.template_demand_search import _compile_choice

    # 61 training sessions give one decision after 60 prior bars. Perturb
    # only the open at that decision's signal bar to control KMID's sign.
    context = _rank_context(size=20, sessions=88)
    ds = context['dataset']
    market = ds['candidate_pool_market']
    tpl = entries('qlib_alpha158:KMID')[0]['entry']['metadata']['alpha_template']
    for n, symbol in enumerate(context['universe']):
        bar = market['symbols'][symbol]['bars'][59]
        bar['open'] = bar['close'] - 1 if n < positive else bar['close'] + 1
    choice = _compile_choice(tpl, market, ds, context['universe'], 0.7)
    assert choice['positive_share'] == positive / 20
    assert (choice['convention_id'] == 'monthly_liquidity60_template10_v1') is rank
    assert (_rank_compile(context, tpl)['strategy_logic']['screen']['steps'][0]['kind'] == 'rank') is rank


def test_rank_direct_compile_from_governed_records_matches_market():
    context = _rank_context()
    tpl = entries('qlib_alpha158:WVMA5')[0]['entry']['metadata']['alpha_template']
    artifact = _rank_compile(context, tpl)
    assert len(artifact['strategy_logic']['screen']['steps']) == 2
    del context['dataset']['candidate_pool_market']
    context['dataset']['records'].reverse()
    assert _rank_compile(context, tpl) == artifact
