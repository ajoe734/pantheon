"""Startup cost recovery from canonical (Postgres-shaped) fill history."""
import json
import tempfile
import unittest
from pathlib import Path

from services.telemetry.ingest_svc import CanonicalFillHistoryReader
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.telemetry import test_runtime_summary_projection as _trsp

_T = _trsp.TestPositionNetPnlRecognizedCosts


class _Empty:
    def retained_paper_fill_events(self, **_kw):
        return []


class CompletePaperAccountHistoryTest(unittest.TestCase):
    def setUp(self):
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest
        self.fixture = PaperAccountCarryTest
        self.bindings = self.fixture.bindings()

    def reader(self, rows=None, result=None, error=None):
        def snapshot(ids, tenant):
            self.assertEqual(ids, ['old', 'new'])
            self.assertEqual(tenant, 'tenant-a')
            if error:
                raise error
            return result if result is not None else {'complete': True, 'events': rows}
        def binding_events(*args, **kwargs):
            raise AssertionError('legacy partial reader must never be used')
        binding_events.paper_account_snapshot = snapshot
        return CanonicalFillHistoryReader(_Empty(), binding_events)

    def fills(self):
        old = self.fixture.fill('old:1', 'old', 1, 6, 100, 1)
        new = self.fixture.fill('new:1', 'new', 1, -6, 110, 2)
        old['metadata']['ledger_initial_cash'] = 100000
        return [new, old]

    def test_distinct_binding_counters_stably_ordered_and_replayed(self):
        history = self.reader(self.fills()).complete_paper_account_history(self.bindings[-1], self.bindings)
        self.assertTrue(history['complete'], history)
        self.assertEqual([e['event_id'] for e in history['events']], ['old:1', 'new:1'])
        self.assertEqual(history['binding_lineage'], ['old', 'new'])
        self.assertEqual(history['initial_cash'], 100000)

    def test_failure_partial_exhaustion_duplicates_gaps_and_foreign_identity_refuse(self):
        import copy
        fills = self.fills()
        cases = [self.reader(error=RuntimeError('database unavailable')),
                 self.reader(result={'complete': False, 'reason': 'paper_account_history_page_limit', 'events': fills}),
                 self.reader(fills + [fills[0]]),
                 CanonicalFillHistoryReader(_Empty(), None)]
        for key, value in [('runtime_id', 'foreign'), ('tenant_id', 'foreign'),
                           ('capital_pool_id', 'foreign'), ('deployment_stage', 'live')]:
            bad = copy.deepcopy(fills)
            bad[0][key] = value
            cases.append(self.reader(bad))
        for metadata in ({'ledger_fill_count': 2}, {'kind': 'stock_future'}, {'ledger_committed': False},
                         {'kind': 'cash_share', 'instrument_id': 'ssf:2330:202612'},
                         {'ledger_initial_cash': True}):
            bad = copy.deepcopy(fills)
            bad[0]['metadata'].update(metadata)
            cases.append(self.reader(bad))
        for reader in cases:
            with self.subTest(reader=reader):
                result = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                self.assertFalse(result['complete'], result)
                self.assertTrue(result['reason'].startswith('paper_account_'))
                self.assertNotIn('events', result)

    def test_terminal_gap_and_unavailable_settlement_refuse(self):
        fills = self.fills()
        checkpoint = dict(fills[0], event_type='pnl_snapshot', event_id='checkpoint',
                          metrics={'initial_cash': 100000, 'fill_count': 2})
        settled = dict(fills[0], event_type='paper_futures_settled', event_id='settled')
        for rows, reason in ((fills + [checkpoint], 'paper_account_committed_fill_history_gap'),
                             (fills + [settled], 'paper_account_futures_recovery_requires_settlement_history')):
            result = self.reader(rows).complete_paper_account_history(self.bindings[-1], self.bindings)
            self.assertEqual(result, {'complete': False, 'reason': reason})

    def test_unverified_forward_lineage_refuses_before_durable_read(self):
        from unittest.mock import Mock
        source = Mock()
        source.paper_account_snapshot = Mock(side_effect=AssertionError('unverified source read'))
        bad = [self.bindings[0], dict(self.bindings[1], metadata={})]
        result = CanonicalFillHistoryReader(_Empty(), source).complete_paper_account_history(bad[-1], bad)
        self.assertFalse(result['complete'])
        source.paper_account_snapshot.assert_not_called()

    def test_native_catalog_ambiguity_and_rollback_refuse_before_durable_read(self):
        import copy
        from unittest.mock import Mock
        bindings = self.fixture.native_bindings()
        sibling = copy.deepcopy(bindings[-1])
        sibling.update(binding_id='ambiguous-child', runtime_id='foreign-runtime')
        rollback = copy.deepcopy(bindings)
        rollback[-1]['rollback_parent'] = 'old'
        rollback[-1]['rollback_action_type'] = 'replace'
        for catalog in (bindings + [sibling], rollback):
            with self.subTest(catalog=catalog):
                source = Mock()
                source.paper_account_snapshot = Mock(side_effect=AssertionError('unverified source read'))
                result = CanonicalFillHistoryReader(_Empty(), source).complete_paper_account_history(
                    bindings[-1], catalog)
                self.assertEqual(result, {'complete': False, 'reason': 'paper_account_forward_lineage_unverified'})
                source.paper_account_snapshot.assert_not_called()

    def test_account_wide_page_limit_and_retention_exception_are_explicit(self):
        result = self.reader([self.fills()[0]] * 5000).complete_paper_account_history(self.bindings[-1], self.bindings)
        self.assertEqual(result, {'complete': False, 'reason': 'paper_account_history_page_limit'})
        for binding in self.bindings:
            binding['tenant_id'] = 'tenant-capacity'
        result = self.reader(error=AssertionError('must not read')).complete_paper_account_history(self.bindings[-1], self.bindings)
        self.assertEqual(result, {'complete': False, 'reason': 'paper_account_history_retention_not_guaranteed'})

    def test_verified_closed_ancestor_segments_agree_between_telemetry_and_runtime(self):
        from services.execution.lean_runtime.paper_runtime import (
            PaperExecutionAlgorithm, paper_account_identity,
        )
        fixtures = self.fixture.hosted_closed_segment_fixtures()
        for runtime_id, case in fixtures.items():
            with self.subTest(runtime_id=runtime_id):
                rows = list(reversed(case['fills'])) + [case['snapshot']]

                def _make_source(expected_ids, snapshot_rows):
                    def _src(*_a, **_kw):
                        raise AssertionError('legacy partial reader must never be used')
                    def _snap(ids, tenant):
                        self.assertEqual(ids, expected_ids)
                        self.assertEqual(tenant, 'tenant-dev')
                        return {'complete': True, 'events': snapshot_rows}
                    _src.paper_account_snapshot = _snap
                    return _src

                expected_ids = [b['binding_id'] for b in case['bindings']]
                history = CanonicalFillHistoryReader(
                    _Empty(), _make_source(expected_ids, rows),
                ).complete_paper_account_history(case['bindings'][-1], case['bindings'])
                self.assertTrue(history['complete'], history)
                self.assertEqual(history['initial_cash'], 100000.0)
                self.assertEqual(history['binding_lineage'], expected_ids)
                self.assertEqual(len(history['events']), case['expected_fill_count'])
                self.assertEqual(
                    history['pnl_snapshots'][expected_ids[0]]['event_id'],
                    case['snapshot']['event_id'],
                )
                replay = PaperExecutionAlgorithm._replay_account_fills(
                    paper_account_identity(case['bindings'][-1]),
                    expected_ids,
                    history['events'],
                    history['initial_cash'],
                    pnl_snapshots=history.get('pnl_snapshots'),
                )
                self.assertEqual(replay._fill_count, len(history['events']))
                self.assertAlmostEqual(replay._cash, case['expected_cash'], places=6)
                self.assertAlmostEqual(replay._total_costs, case['expected_total_costs'], places=6)
                self.assertAlmostEqual(replay._realized_pnl, case['expected_realized_pnl'], places=6)
                self.assertAlmostEqual(
                    replay._realized_pnl - replay._total_costs,
                    case['expected_net_realized'],
                    places=6,
                )

    def test_closed_segment_known_cost_retains_explicit_fee_against_control(self):
        import copy
        from services.execution.lean_runtime.paper_runtime import (
            PaperExecutionAlgorithm, paper_account_identity,
        )
        qh = self.fixture.hosted_closed_segment_fixtures()['rt-ad81501b']
        results = {}
        for variant, omit_idx in (('control', None), ('mixed_fallback', 1)):
            bindings = copy.deepcopy(qh['bindings'])
            fills = copy.deepcopy(qh['fills'])
            snap = copy.deepcopy(qh['snapshot'])
            for i in range(4):
                fills[i]['metadata']['fee'] = 0.0
                fills[i]['metadata']['tax'] = 0.0
                fills[i]['metadata']['ledger_cash'] -= 7.0
            fills[0]['metadata']['fee'] = 7.0
            snap['metrics']['cash'] -= 7.0
            snap['metrics']['pnl'] -= 7.0
            if omit_idx is not None:
                del fills[omit_idx]['metadata']['fee']
                del fills[omit_idx]['metadata']['tax']
            def _src(*_a, **_kw):
                raise AssertionError('legacy partial reader must never be used')
            _src.paper_account_snapshot = lambda _ids, _tenant, r=list(fills) + [snap]: {
                'complete': True, 'events': r,
            }
            history = CanonicalFillHistoryReader(_Empty(), _src).complete_paper_account_history(
                bindings[-1], bindings,
            )
            self.assertTrue(history['complete'], (variant, history))
            replay = PaperExecutionAlgorithm._replay_account_fills(
                paper_account_identity(bindings[-1]),
                history['binding_lineage'],
                history['events'],
                history['initial_cash'],
                pnl_snapshots=history.get('pnl_snapshots'),
            )
            results[variant] = replay
        for variant, replay in results.items():
            with self.subTest(variant=variant):
                self.assertAlmostEqual(replay._cash, 88667.09, places=6)
                self.assertAlmostEqual(replay._total_costs, 84.91, places=6)
                self.assertAlmostEqual(replay._realized_pnl, 1730.0, places=6)
                self.assertAlmostEqual(replay._realized_pnl - replay._total_costs, 1645.09, places=6)
                self.assertEqual(replay._fill_count, 7)
        self.assertEqual(results['control']._verified_closed_segments, [])
        self.assertEqual(results['mixed_fallback']._verified_closed_segments, ['rb-3823397e'])

    def test_closed_segment_refusals_and_agora_unfunded_path(self):
        import copy
        fixtures = self.fixture.hosted_closed_segment_fixtures()
        qh = fixtures['rt-ad81501b']
        hy = fixtures['rt-3b65a843']

        def _run(bindings, rows):
            def _src(*_a, **_kw):
                raise AssertionError('legacy partial reader must never be used')
            _src.paper_account_snapshot = lambda _ids, _tenant: {'complete': True, 'events': rows}
            return CanonicalFillHistoryReader(_Empty(), _src).complete_paper_account_history(
                bindings[-1], bindings,
            )

        # Open at retirement (legacy cash-share & stock-future)
        open_qh = copy.deepcopy(qh['fills'])
        open_qh[3]['metrics']['fill_quantity'] = -0.5
        self.assertEqual(
            _run(qh['bindings'], open_qh + [copy.deepcopy(qh['snapshot'])]),
            {'complete': False, 'reason': 'paper_account_closed_segment_open_position'},
        )
        open_hy = copy.deepcopy(hy['fills'])
        open_hy[3]['metrics']['fill_quantity'] = -1.0
        self.assertEqual(
            _run(hy['bindings'], open_hy + [copy.deepcopy(hy['snapshot'])]),
            {'complete': False, 'reason': 'paper_account_closed_segment_open_position'},
        )
        # ledger_cash mismatch
        bad_cash = copy.deepcopy(qh['snapshot'])
        bad_cash['metrics']['cash'] = 102200.0
        self.assertEqual(
            _run(qh['bindings'], copy.deepcopy(qh['fills']) + [bad_cash]),
            {'complete': False, 'reason': 'paper_account_closed_segment_ledger_cash_mismatch'},
        )
        # snapshot fill_count mismatch
        for bad_count in (3, 5):
            bad_cnt = copy.deepcopy(qh['snapshot'])
            bad_cnt['metrics']['fill_count'] = bad_count
            self.assertEqual(
                _run(qh['bindings'], copy.deepcopy(qh['fills']) + [bad_cnt]),
                {'complete': False, 'reason': 'paper_account_closed_segment_snapshot_fill_count_mismatch'},
            )
        # missing snapshot
        self.assertEqual(
            _run(qh['bindings'], copy.deepcopy(qh['fills'])),
            {'complete': False, 'reason': 'paper_account_closed_segment_snapshot_missing'},
        )
        self.assertEqual(
            _run(hy['bindings'], copy.deepcopy(hy['fills'])),
            {'complete': False, 'reason': 'paper_account_closed_segment_snapshot_missing'},
        )
        # Agora rb-95ca4efd single binding, no fills -> unfunded path
        agora = {
            'binding_id': 'rb-95ca4efd', 'runtime_id': 'rt-agora-01',
            'capital_pool_id': 'pool-agora', 'deployment_mode': 'paper', 'status': 'active',
            'metadata': {'tenant_id': 'tenant-dev', 'persona_id': 'persona-agora'},
        }
        unfunded = _run([agora], [])
        self.assertTrue(unfunded['complete'], unfunded)
        self.assertTrue(unfunded.get('unfunded'))
        self.assertIsNone(unfunded['initial_cash'])
        self.assertEqual(unfunded['events'], [])

    def test_corporate_action_event_preserved_replayed_and_returned_for_split_then_sell_zero(self):
        from services.execution.lean_runtime.paper_runtime import (
            PaperExecutionAlgorithm, paper_account_identity,
        )
        identity = paper_account_identity(self.bindings[-1])
        buy = self.fixture.fill('old:buy', 'old', 1, 1000, 188.65, 1)
        buy['created_at'] = '2025-06-17T01:05:00Z'
        buy['metadata'].update({
            'symbol': '0050.TW',
            'kind': 'cash_share',
            'ledger_initial_cash': 1_000_000.0,
            'paper_account': identity,
        })
        ca_event = {
            'event_id': 'old:ca:split',
            'event_type': 'paper_corporate_action_adjusted',
            'created_at': '2025-06-18T01:00:00Z',
            'tenant_id': 'tenant-a',
            'runtime_id': 'runtime-a',
            'capital_pool_id': 'pool-a',
            'binding_id': 'old',
            'runtime_binding_id': 'old',
            'deployment_stage': 'paper',
            'metrics': {
                'action': 'corporate_action_adjusted',
                'quantity_before': 1000.0,
                'quantity_after': 4000.0,
                'quantity_factor': 4.0,
                'price_factor': 0.25,
                'cash_delta': 0.0,
            },
            'metadata': {
                'symbol': '0050',
                'venue': 'TWSE',
                'kind': 'cash_share',
                'action_id': 'twse:2025-06-18:0050:split',
                'action_type': 'split',
                'effective_date': '2025-06-18',
                'quantity_factor': 4.0,
                'price_factor': 0.25,
                'reference_price': 47.57,
                'capital_return': 0.0,
                'ledger_committed': True,
                'ledger_initial_cash': 1_000_000.0,
                'paper_account': identity,
            },
        }
        sell = self.fixture.fill('new:sell', 'new', 2, -4000, 47.57, 2)
        sell['created_at'] = '2025-06-19T01:05:00Z'
        sell['metadata'].update({
            'symbol': '0050.TW',
            'kind': 'cash_share',
            'ledger_initial_cash': 1_000_000.0,
            'paper_account': identity,
        })
        history = self.reader([sell, ca_event, buy]).complete_paper_account_history(
            self.bindings[-1], self.bindings,
        )
        self.assertTrue(history['complete'], history)
        self.assertEqual([e['event_id'] for e in history['events']], ['old:buy', 'new:sell'])
        self.assertEqual(len(history['corporate_actions']), 1)
        self.assertEqual(history['corporate_actions'][0]['action_id'], 'twse:2025-06-18:0050:split')
        replay = PaperExecutionAlgorithm._replay_account_fills(
            identity,
            history['binding_lineage'],
            history['events'],
            history['initial_cash'],
            pnl_snapshots=history.get('pnl_snapshots'),
            corporate_actions=history.get('corporate_actions'),
        )
        self.assertEqual(replay.Portfolio['0050.TW'].Quantity, 0.0)
        self.assertEqual(replay._applied_corporate_action_ids, ['twse:2025-06-18:0050:split'])
        self.assertAlmostEqual(
            replay._cash,
            1_000_000.0 - 1000.0 * 188.65 + 4000.0 * 47.57,
            places=6,
        )

    def test_corporate_action_invalid_uncommitted_or_conflicting_refuses(self):
        import copy
        identity = {
            'tenant_id': 'tenant-a',
            'runtime_id': 'runtime-a',
            'capital_pool_id': 'pool-a',
            'deployment_mode': 'paper',
        }
        buy = self.fixture.fill('old:buy', 'old', 1, 1000, 188.65, 1)
        buy['created_at'] = '2025-06-17T01:05:00Z'
        buy['metadata'].update({'symbol': '0050.TW', 'ledger_initial_cash': 1_000_000.0})
        base_ca = {
            'event_id': 'old:ca:1',
            'event_type': 'paper_corporate_action_adjusted',
            'created_at': '2025-06-18T01:00:00Z',
            'tenant_id': 'tenant-a',
            'runtime_id': 'runtime-a',
            'capital_pool_id': 'pool-a',
            'binding_id': 'old',
            'runtime_binding_id': 'old',
            'deployment_stage': 'paper',
            'metrics': {'action': 'corporate_action_adjusted'},
            'metadata': {
                'symbol': '0050',
                'venue': 'TWSE',
                'kind': 'cash_share',
                'action_id': 'twse:2025-06-18:0050:split',
                'action_type': 'split',
                'effective_date': '2025-06-18',
                'quantity_factor': 4.0,
                'price_factor': 0.25,
                'reference_price': 47.57,
                'capital_return': 0.0,
                'ledger_committed': True,
                'ledger_initial_cash': 1_000_000.0,
                'paper_account': identity,
            },
        }
        uncommitted = copy.deepcopy(base_ca)
        uncommitted['metadata']['ledger_committed'] = False
        non_cash = copy.deepcopy(base_ca)
        non_cash['metadata']['kind'] = 'stock_future'
        missing_factor = copy.deepcopy(base_ca)
        missing_factor['metadata']['quantity_factor'] = None
        conflict_dup = copy.deepcopy(base_ca)
        conflict_dup['event_id'] = 'old:ca:2'
        conflict_dup['metadata']['quantity_factor'] = 2.0
        for rows, expected_reason in (
            ([buy, uncommitted], 'paper_account_corporate_action_uncommitted'),
            ([buy, non_cash], 'paper_account_corporate_action_kind_unsupported'),
            ([buy, missing_factor], 'paper_account_corporate_action_missing_quantity_factor'),
            ([buy, base_ca, conflict_dup], 'paper_account_corporate_action_conflict'),
        ):
            with self.subTest(expected_reason=expected_reason):
                res = self.reader(rows).complete_paper_account_history(self.bindings[-1], self.bindings)
                self.assertEqual(res, {'complete': False, 'reason': expected_reason})


class AccountCursorFailureTest(unittest.TestCase):
    def test_timeout_on_second_batch_returns_no_partial_book_and_can_recover(self):
        import asyncio
        import sys
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from services.telemetry.ingest_svc import build_postgres_event_reader
        fixture = CompletePaperAccountHistoryTest()
        fixture.setUp()
        fills = fixture.fills()
        # Decoder sees a whole first batch before the next database fetch fails.
        rows = [{'event_id': f'row-{i}', 'payload': json.dumps({'event_id': f'row-{i}'})}
                for i in range(100)]
        captured = []

        class Context:
            async def __aenter__(self): return conn
            async def __aexit__(self, *exc): return False

        class Connection:
            def transaction(self, **kwargs):
                captured.append(kwargs)
                return Context()

            async def cursor(self, sql, *args, timeout):
                captured.append((sql, args, timeout))
                return SimpleNamespace(fetch=AsyncMock(side_effect=batches.pop(0)))

        conn = Connection()
        batches = [[rows, asyncio.TimeoutError()], [[
            {'event_id': fill['event_id'], 'payload': json.dumps(fill)} for fill in fills]]]
        pool = SimpleNamespace(acquire=lambda **kwargs: Context())
        with patch.dict(sys.modules, {'asyncpg': SimpleNamespace(create_pool=AsyncMock(return_value=pool))}):
            _, source = build_postgres_event_reader('postgresql://unused/db')
            reader = CanonicalFillHistoryReader(None, source)
            refused = reader.complete_paper_account_history(fixture.bindings[-1], fixture.bindings)
            self.assertEqual(refused, {'complete': False, 'reason': 'paper_account_history_page_timeout'})
            recovered = reader.complete_paper_account_history(fixture.bindings[-1], fixture.bindings)
        self.assertTrue(recovered['complete'], recovered)
        self.assertEqual(len(recovered['events']), 2)
        self.assertEqual(captured[0], {'isolation': 'repeatable_read', 'readonly': True})
        sql, args, timeout = captured[1]
        self.assertNotIn('OFFSET', sql)
        self.assertIn("'paper_corporate_action_adjusted'", sql)
        self.assertEqual(args, (['old', 'new'], 'tenant-a'))
        self.assertEqual(timeout, 5.0)

    def test_outer_deadline_is_named_without_partial_history(self):
        fixture = CompletePaperAccountHistoryTest()
        fixture.setUp()
        refused = fixture.reader(error=TimeoutError('slow database')).complete_paper_account_history(
            fixture.bindings[-1], fixture.bindings)
        self.assertEqual(refused, {'complete': False, 'reason': 'paper_account_history_deadline'})


class CanonicalCostRecoveryTest(unittest.TestCase):
    def _setup(self, tmp):
        path, fill, _ = _T()._legacy_file(tmp, retained=False)
        return path, fill

    def _reader(self, rows):
        calls = []

        def be(bid, tenant_id=None, limit=50):
            calls.append((bid, tenant_id))
            return rows
        return CanonicalFillHistoryReader(_Empty(), be), calls

    def test_known_srf_fill_recovered_across_restart_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, fill = self._setup(tmp)
            reader, calls = self._reader([fill, dict(fill)])
            store = RuntimeSummaryProjectionStore(path=path)
            self.assertEqual(store.backfill_open_position_costs(reader), 1)
            store.project_event(dict(fill))
            row = store.project_event(_T._mark(97.1, 1))["positions"][0]
            self.assertEqual(row["costs"], 19.884)
            self.assertEqual(row["realized_pnl"], -19.884)
            self.assertEqual(calls[0], ("rb-cost-001", "tenant-dev"))
            again = RuntimeSummaryProjectionStore(path=path)
            self.assertEqual(again.backfill_open_position_costs(reader), 0)
            row = again.project_event(_T._mark(97.1, 1))["positions"][0]
            self.assertEqual(row["realized_pnl"], -19.884)

    def test_foreign_tenant_runtime_binding_ignored_stays_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, fill = self._setup(tmp)
            bad = []
            for k, v in (("tenant_id", "other"), ("runtime_id", "rt-x"), ("binding_id", "rb-x")):
                e = json.loads(json.dumps(fill)); e[k] = v; bad.append(e)
            reader, _ = self._reader(bad)
            store = RuntimeSummaryProjectionStore(path=path)
            store.backfill_open_position_costs(reader)
            row = store.project_event(_T._mark(97.1, 1))["positions"][0]
            self.assertEqual(row["costs_status"], "unknown")
            self.assertNotIn("realized_pnl", row)

    def test_reader_failure_or_missing_reader_stays_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, fill = self._setup(tmp)

            def boom(*a, **k):
                raise RuntimeError("db down")
            for r in (CanonicalFillHistoryReader(_Empty(), boom), CanonicalFillHistoryReader(_Empty(), None)):
                store = RuntimeSummaryProjectionStore(path=path)
                store.backfill_open_position_costs(r)
                row = store.project_event(_T._mark(97.1, 1))["positions"][0]
                self.assertEqual(row["costs_status"], "unknown")


class _SqlSemanticsEvents:
    """Emulates production SQL: legacy binding reader = newest-100 of ALL types;
    `paper_fills` = event_type/tenant/binding filter applied BEFORE limit/offset."""

    def __init__(self, events):
        self.events = list(events)  # newest first
        self.fill_calls = []

    def __call__(self, bid, tenant_id=None, limit=50):
        return self.events[: min(limit, 100)]

    def paper_fills(self, bid, tenant_id=None, limit=100, offset=0):
        self.fill_calls.append((bid, tenant_id, limit, offset))
        fills = [e for e in self.events if e.get("event_type") == "paper_fill_simulated"]
        return fills[offset: offset + limit]


class CanonicalCostRecoveryPagingTest(unittest.TestCase):
    def _noise(self, n):
        return [
            {"event_type": "runtime_heartbeat", "event_id": f"hb-{i}", "tenant_id": "tenant-dev",
             "runtime_id": "rt-x", "binding_id": "rb-cost-001"}
            for i in range(n)
        ]

    def test_old_fill_hidden_by_101_newer_heartbeats_is_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, fill = CanonicalCostRecoveryTest()._setup(tmp)
            fill = dict(fill, event_type="paper_fill_simulated")
            be = _SqlSemanticsEvents(self._noise(101) + [fill])
            self.assertEqual(be("rb-cost-001", limit=100)[-1]["event_type"], "runtime_heartbeat")
            store = RuntimeSummaryProjectionStore(path=path)
            self.assertEqual(store.backfill_open_position_costs(CanonicalFillHistoryReader(_Empty(), be)), 1)
            row = store.project_event(_T._mark(97.1, 1))["positions"][0]
            self.assertEqual(row["costs"], 19.884)
            self.assertEqual(row["realized_pnl"], -19.884)
            again = RuntimeSummaryProjectionStore(path=path)
            self.assertEqual(again.project_event(_T._mark(97.1, 1))["positions"][0]["realized_pnl"], -19.884)

    def test_main_build_service_startup_recovers_fill_hidden_by_newer_nonfill_events(self):
        import os
        from unittest.mock import patch
        import services.telemetry.main as _main
        with tempfile.TemporaryDirectory() as tmp:
            path, fill = CanonicalCostRecoveryTest()._setup(tmp)
            fill = dict(fill, event_type="paper_fill_simulated")
            be = _SqlSemanticsEvents(self._noise(101) + [fill])
            (Path(tmp) / "p.json").write_text("{}", encoding="utf-8")
            (Path(tmp) / "e.json").write_text("{}", encoding="utf-8")
            env = {
                "TELEMETRY_STORAGE_DIR": tmp,
                "TELEMETRY_RUNTIME_SUMMARY_STORE": str(path),
                "TELEMETRY_TRADE_EPISODE_PROJECTION_STORE": str(Path(tmp) / "p.json"),
                "TELEMETRY_TRADE_EPISODE_EVENTS_STORE": str(Path(tmp) / "e.json"),
                "TELEMETRY_BUFFER_BACKEND": "memory",
                "TELEMETRY_DB_DSN": "postgresql://unused/unused",
            }
            with patch.dict(os.environ, env), patch.object(
                _main, "build_postgres_write_fn", return_value=None
            ), patch.object(
                _main, "build_postgres_event_reader", return_value=(lambda *a, **k: None, be)
            ):
                _main._build_service()
            reloaded = RuntimeSummaryProjectionStore(path=path)
            row = reloaded.project_event(_T._mark(97.1, 1))["positions"][0]
            self.assertEqual(row["costs"], 19.884)
            self.assertEqual(row["realized_pnl"], -19.884)

    def test_fill_sequence_beyond_one_page_is_fully_read(self):
        fill = {"event_type": "paper_fill_simulated", "event_id": "f0", "tenant_id": "tenant-dev",
                "runtime_id": "rt-cost-001", "binding_id": "rb-cost-001"}
        fills = []
        for i in range(250):
            e = dict(fill, event_id=f"f{i}", metadata={"ledger_fill_count": 250 - i})
            fills.append(e)
        be = _SqlSemanticsEvents(self._noise(150) + fills)
        out = CanonicalFillHistoryReader(_Empty(), be).retained_paper_fill_events(
            tenant_id="tenant-dev", runtime_id="rt-cost-001", binding_id="rb-cost-001")
        self.assertEqual(len(out), 250)
        self.assertEqual([c[3] for c in be.fill_calls], [0, 100, 200])

    def test_paging_failure_midway_returns_no_partial_history(self):
        calls = []

        def be(*a, **k):
            raise AssertionError("legacy reader must not be used")

        def paper_fills(bid, tenant_id=None, limit=100, offset=0):
            calls.append(offset)
            if offset:
                raise RuntimeError("db down")
            return [{"event_type": "paper_fill_simulated", "event_id": str(i)} for i in range(limit)]
        be.paper_fills = paper_fills
        out = CanonicalFillHistoryReader(_Empty(), be).retained_paper_fill_events(
            tenant_id="t", runtime_id="r", binding_id="b")
        self.assertEqual(out, [])
        self.assertEqual(calls, [0, 100])

    def test_postgres_reader_filters_event_type_before_limit(self):
        import sys, types
        from unittest.mock import AsyncMock, patch
        from services.telemetry.ingest_svc import build_postgres_event_reader
        captured = []

        class Conn:
            async def fetch(self, sql, *args, timeout=None):
                captured.append((sql, args))
                return []

        class Pool:
            def acquire(self, timeout=None):
                class C:
                    async def __aenter__(_s): return Conn()
                    async def __aexit__(_s, *e): return False
                return C()

        fake = types.SimpleNamespace(create_pool=AsyncMock(return_value=Pool()))
        with patch.dict(sys.modules, {"asyncpg": fake}):
            _, binding = build_postgres_event_reader("postgresql://x/db")
            self.assertEqual(binding.paper_fills("rb-1", tenant_id="t-1", limit=500, offset=200), [])
        sql, args = captured[0]
        self.assertIn("event_type = 'paper_fill_simulated'", sql)
        self.assertLess(sql.index("event_type"), sql.index("LIMIT"))
        self.assertEqual(args, ("rb-1", "t-1", 100, 200))
        # Binding filter must be index-usable JSONB containment, not text-extract OR scans.
        self.assertNotIn("payload->>'binding_id'", sql)
        self.assertNotIn("payload->>'runtime_binding_id'", sql)
        self.assertNotIn("metadata'->>'binding_id'", sql)
        self.assertIn("payload @> jsonb_build_object('binding_id', $1::text)", sql)
        self.assertIn("payload @> jsonb_build_object('runtime_binding_id', $1::text)", sql)
        self.assertIn("jsonb_build_object('metadata', jsonb_build_object('binding_id', $1::text))", sql)
        # tenant scope retained, ordering/paging retained.
        self.assertIn("payload->>'tenant_id' = $2", sql)
        self.assertIn("ORDER BY created_at DESC, ingested_seq DESC LIMIT $3 OFFSET $4", sql)


class PaperAccountDurableHistoryReadFailureDiagnosticTest(unittest.TestCase):
    def setUp(self):
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest
        self.fixture = PaperAccountCarryTest
        self.bindings = self.fixture.bindings()

    def _make_reader(self, side_effect):
        def binding_events(*args, **kwargs):
            raise AssertionError("legacy partial reader must never be used")

        binding_events.paper_account_snapshot = side_effect
        return CanonicalFillHistoryReader(_Empty(), binding_events)

    def test_durable_read_failure_returns_error_class_and_rate_limits_redacted_warning(self):
        import logging
        from unittest.mock import patch

        class OperationalError(Exception):
            pass

        for exc_cls in (OSError, OperationalError):
            with self.subTest(exc_cls=exc_cls.__name__):
                def _failing_snapshot(_ids, _tenant, _cls=exc_cls):
                    raise _cls(
                        "connect failed https://dbuser:supersecret@pg.internal:5432/telemetry"
                        "?sslmode=require&token=tok_leak_123 "
                        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload123.sig456\n"
                        "X-Api-Key: key_leak_789 headers={'Cookie': 'sid=cookie_leak'} "
                        "password=pw_leak_000 " + ("z" * 400)
                    )

                reader = self._make_reader(_failing_snapshot)
                clock = [1000.0]
                with patch("services.telemetry.ingest_svc.time.monotonic", side_effect=lambda: clock[0]):
                    with self.assertLogs("services.telemetry.ingest_svc", level=logging.WARNING) as cm:
                        first = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                        clock[0] = 1150.0
                        second = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                        clock[0] = 1299.9
                        third = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                        clock[0] = 1300.0
                        fourth = reader.complete_paper_account_history(self.bindings[-1], self.bindings)

                expected = {
                    "complete": False,
                    "reason": "paper_account_durable_history_read_failed",
                    "error_class": exc_cls.__name__,
                }
                for result in (first, second, third, fourth):
                    self.assertEqual(result, expected)

                # Exactly 1 log inside the 300s rate window and a 2nd after it.
                self.assertEqual(len(cm.output), 2, cm.output)
                line = cm.output[0]
                self.assertNotIn("\n", line)
                self.assertIn("tenant=tenant-a", line)
                self.assertIn("binding_id=new", line)
                self.assertIn("lineage_length=2", line)
                self.assertIn(f"error_class={exc_cls.__name__}", line)
                self.assertIn("message=", line)
                logged_message = line.split("message=", 1)[1]
                self.assertLessEqual(len(logged_message), 300)
                for secret in (
                    "supersecret",
                    "sslmode=require",
                    "tok_leak_123",
                    "eyJhbGciOiJIUzI1NiJ9",
                    "key_leak_789",
                    "cookie_leak",
                    "pw_leak_000",
                    "?",
                ):
                    self.assertNotIn(secret, line)

    def test_rate_limit_keys_independently_by_binding_and_error_class(self):
        import logging
        from unittest.mock import patch

        class OperationalError(Exception):
            pass

        err = [OSError("connection refused")]

        def _failing_snapshot(_ids, _tenant):
            raise err[0]

        reader = self._make_reader(_failing_snapshot)
        clock = [500.0]
        with patch("services.telemetry.ingest_svc.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertLogs("services.telemetry.ingest_svc", level=logging.WARNING) as cm:
                reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                # Same (binding_id, error_class) suppressed inside window
                reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                # Different error_class on same binding logs immediately
                err[0] = OperationalError("too many clients")
                reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                # Different binding_id with same error_class logs immediately
                other_bindings = [dict(self.bindings[0], binding_id="other-root")]
                reader.complete_paper_account_history(other_bindings[0], other_bindings)

        self.assertEqual(len(cm.output), 3, cm.output)
        self.assertIn("binding_id=new", cm.output[0])
        self.assertIn("error_class=OSError", cm.output[0])
        self.assertIn("binding_id=new", cm.output[1])
        self.assertIn("error_class=OperationalError", cm.output[1])
        self.assertIn("binding_id=other-root", cm.output[2])
        self.assertIn("lineage_length=1", cm.output[2])

    def test_timeout_value_error_and_complete_paths_keep_existing_behavior_without_warning(self):
        import logging

        logger = logging.getLogger("services.telemetry.ingest_svc")
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                if record.levelno >= logging.WARNING:
                    records.append(record)

        handler = _Capture()
        logger.addHandler(handler)
        try:
            # TimeoutError branch keeps paper_account_history_deadline and no error_class
            timeout_reader = self._make_reader(lambda *_: (_ for _ in ()).throw(TimeoutError("deadline")))
            self.assertEqual(
                timeout_reader.complete_paper_account_history(self.bindings[-1], self.bindings),
                {"complete": False, "reason": "paper_account_history_deadline"},
            )

            # ValueError branch keeps paper_account_history_unreadable (or paper_account_* reason) and no error_class
            value_reader = self._make_reader(lambda *_: (_ for _ in ()).throw(ValueError("bad payload")))
            self.assertEqual(
                value_reader.complete_paper_account_history(self.bindings[-1], self.bindings),
                {"complete": False, "reason": "paper_account_history_unreadable"},
            )
            prefixed_reader = self._make_reader(
                lambda *_: (_ for _ in ()).throw(ValueError("paper_account_custom_reason"))
            )
            self.assertEqual(
                prefixed_reader.complete_paper_account_history(self.bindings[-1], self.bindings),
                {"complete": False, "reason": "paper_account_custom_reason"},
            )

            # Complete path is unchanged and emits no warnings
            old = self.fixture.fill("old:1", "old", 1, 6, 100, 1)
            new = self.fixture.fill("new:1", "new", 1, -6, 110, 2)
            old["metadata"]["ledger_initial_cash"] = 100000
            ok_reader = self._make_reader(lambda *_: {"complete": True, "events": [new, old]})
            history = ok_reader.complete_paper_account_history(self.bindings[-1], self.bindings)
            self.assertTrue(history["complete"], history)
            self.assertEqual([e["event_id"] for e in history["events"]], ["old:1", "new:1"])
            self.assertEqual(history["initial_cash"], 100000)
            self.assertNotIn("error_class", history)
            self.assertEqual(records, [])
        finally:
            logger.removeHandler(handler)

    def test_durable_read_failure_masks_quoted_headers_mappings_and_standalone_headers(self):
        import json as _json
        import logging

        cases = [
            (
                "json_headers_mapping",
                _json.dumps(
                    {
                        "headers": {
                            "Ocp-Apim-Subscription-Key": "SYNTHETIC_SUBSCRIPTION_CREDENTIAL_987",
                            "X-Service-Cred": "SYNTHETIC_SERVICE_CREDENTIAL_123",
                        },
                        "detail": "upstream 503",
                    }
                ),
                ["SYNTHETIC_SUBSCRIPTION_CREDENTIAL_987", "SYNTHETIC_SERVICE_CREDENTIAL_123", "Ocp-Apim-Subscription-Key", "X-Service-Cred"],
                "upstream 503",
            ),
            (
                "python_repr_headers_mapping",
                repr(
                    {
                        "headers": {
                            "Ocp-Apim-Subscription-Key": "SYNTHETIC_SUBSCRIPTION_CREDENTIAL_987",
                            "X-Service-Cred": "SYNTHETIC_SERVICE_CREDENTIAL_123",
                        },
                        "status": 502,
                    }
                ),
                ["SYNTHETIC_SUBSCRIPTION_CREDENTIAL_987", "SYNTHETIC_SERVICE_CREDENTIAL_123"],
                "502",
            ),
            (
                "wrapped_and_list_headers_and_braces_in_value",
                "RequestError(headers=Headers({'X-Weird': 'val}SYNTHETIC_BRACE_1', 'Ocp-Apim-Subscription-Key': 'SYNTHETIC_WRAP_2'}), "
                "request_headers=[('Authorization', 'Bearer SYNTHETIC_TUPLE_3')], status=504)",
                ["SYNTHETIC_BRACE_1", "SYNTHETIC_WRAP_2", "SYNTHETIC_TUPLE_3"],
                "status=504",
            ),
            (
                "escaped_json_headers_and_unclosed_headers",
                'wrapper "{\\"headers\\": {\\"Ocp-Apim-Subscription-Key\\": \\"SYNTHETIC_ESC_1\\"}}" '
                'tail {"headers": {"X-Service-Cred": "SYNTHETIC_UNCLOSED_2',
                ["SYNTHETIC_ESC_1", "SYNTHETIC_UNCLOSED_2"],
                "wrapper",
            ),
            (
                "standalone_json_and_python_quoted_headers",
                _json.dumps(
                    {
                        "Ocp-Apim-Subscription-Key": "SYNTHETIC_SUBSCRIPTION_CREDENTIAL_987",
                        "X-Service-Cred": "SYNTHETIC_SERVICE_CREDENTIAL_123",
                        "status": 503,
                    }
                )
                + " "
                + repr({"Authorization": "Bearer SYNTHETIC_BEARER_456", "X-Custom-Auth": "SYNTHETIC_PY_789"}),
                [
                    "SYNTHETIC_SUBSCRIPTION_CREDENTIAL_987",
                    "SYNTHETIC_SERVICE_CREDENTIAL_123",
                    "SYNTHETIC_BEARER_456",
                    "SYNTHETIC_PY_789",
                ],
                "503",
            ),
            (
                "standalone_unquoted_name_quoted_value_tuple_and_cookies",
                'X-Service-Cred: "SYNTHETIC_QUOTED_VAL_1", Ocp-Apim-Subscription-Key=\'SYNTHETIC_QUOTED_VAL_2\', '
                "('X-Service-Cred', 'SYNTHETIC_STANDALONE_TUPLE_3'), Cookie: sid=SYNTHETIC_C1; other=SYNTHETIC_C2",
                [
                    "SYNTHETIC_QUOTED_VAL_1",
                    "SYNTHETIC_QUOTED_VAL_2",
                    "SYNTHETIC_STANDALONE_TUPLE_3",
                    "SYNTHETIC_C1",
                    "SYNTHETIC_C2",
                ],
                "X-Service-Cred: [redacted]",
            ),
        ]

        for label, payload, forbidden, expected_fragment in cases:
            with self.subTest(case=label):
                def _failing_snapshot(_ids, _tenant, _msg=payload):
                    raise OSError(_msg)

                reader = self._make_reader(_failing_snapshot)
                with self.assertLogs("services.telemetry.ingest_svc", level=logging.WARNING) as cm:
                    result = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                self.assertEqual(
                    result,
                    {
                        "complete": False,
                        "reason": "paper_account_durable_history_read_failed",
                        "error_class": "OSError",
                    },
                )
                self.assertEqual(len(cm.output), 1, cm.output)
                line = cm.output[0]
                for secret in forbidden:
                    self.assertNotIn(secret, line, f"secret {secret!r} leaked in {line!r}")
                self.assertIn(expected_fragment, line)
                logged_message = line.split("message=", 1)[1]
                self.assertLessEqual(len(logged_message), 300)

        # Verify long diagnostic messages are truncated to <= 300 characters with ellipsis.
        long_reader = self._make_reader(lambda *_: (_ for _ in ()).throw(OSError("pg error " + ("x" * 400))))
        with self.assertLogs("services.telemetry.ingest_svc", level=logging.WARNING) as cm:
            long_reader.complete_paper_account_history(self.bindings[-1], self.bindings)
        logged_message = cm.output[0].split("message=", 1)[1]
        self.assertEqual(len(logged_message), 300)
        self.assertTrue(logged_message.endswith("..."))

    def test_durable_read_failure_redacts_escaped_brace_headers_and_unclosed_quoted_values(self):
        import json as _json
        import logging
        from unittest.mock import patch

        cases = [
            (
                "double_json_escaped_headers_with_brace_in_value",
                _json.dumps(
                    _json.dumps(
                        {
                            "headers": {
                                "Ocp-Apim-Subscription-Key": "prefix}SYNTHETIC_CREDENTIAL_987",
                            },
                            "detail": "503",
                        }
                    )
                ),
                ["SYNTHETIC_CREDENTIAL_987", "Ocp-Apim-Subscription-Key"],
                "503",
            ),
            (
                "unclosed_double_quoted_password",
                'connection error password="SYNTHETIC_LEAK_C',
                ["SYNTHETIC_LEAK_C"],
                "connection error password=[redacted]",
            ),
            (
                "unclosed_double_quoted_headers_string",
                'request failed headers="Custom: SYNTHETIC_LEAK_D',
                ["SYNTHETIC_LEAK_D", "Custom:"],
                "request failed headers=[redacted]",
            ),
            (
                "triple_json_and_repr_escaped_headers_with_inner_quotes_and_braces",
                _json.dumps(
                    _json.dumps(
                        _json.dumps(
                            {
                                "headers": {
                                    "Ocp-Apim-Subscription-Key": 'a"}b}SYNTHETIC_TRIPLE_1',
                                },
                                "detail": "502",
                            }
                        )
                    )
                )
                + " "
                + repr(_json.dumps({"headers": {"X-Auth": 'v"x}SYNTHETIC_REPR_2'}, "status": 504})),
                ["SYNTHETIC_TRIPLE_1", "SYNTHETIC_REPR_2", "Ocp-Apim-Subscription-Key", "X-Auth"],
                "504",
            ),
            (
                "escaped_and_unclosed_secret_kv_headers_and_tuples",
                _json.dumps(_json.dumps({"password": 'prefix"SYNTHETIC_ESC_PW_1', "detail": "503"}))
                + " "
                + _json.dumps('connection error password="SYNTHETIC_ESC_UNCLOSED_2'),
                ["SYNTHETIC_ESC_PW_1", "SYNTHETIC_ESC_UNCLOSED_2"],
                "503",
            ),
            (
                "unclosed_single_quoted_headers_and_standalone_header_comma_and_tuple",
                "X-Custom: \"prefix, SYNTHETIC_COMMA_3\" "
                "('X-Service-Cred', 'prefix)SYNTHETIC_TUPLE_4') "
                "headers='Custom: SYNTHETIC_SINGLE_HDR_5",
                ["SYNTHETIC_COMMA_3", "SYNTHETIC_TUPLE_4", "SYNTHETIC_SINGLE_HDR_5"],
                "headers=[redacted]",
            ),
            (
                "unclosed_standalone_header_with_comma",
                'X-Custom: "prefix, SYNTHETIC_UNCLOSED_COMMA',
                ["SYNTHETIC_UNCLOSED_COMMA"],
                "X-Custom: [redacted]",
            ),
            (
                "unclosed_header_tuple_with_paren",
                "('X-Service-Cred', 'prefix)SYNTHETIC_UNCLOSED_TUPLE",
                ["SYNTHETIC_UNCLOSED_TUPLE"],
                "(X-Service-Cred: [redacted])",
            ),
            (
                "repr_double_json_password_even_escapes",
                repr(_json.dumps(_json.dumps({"password": "SYNTHETIC_SECRET_987", "detail": "503"}))),
                ["SYNTHETIC_SECRET_987"],
                "503",
            ),
            (
                "repr_double_json_headers_string_even_escapes",
                repr(
                    _json.dumps(
                        _json.dumps(
                            {"headers": "Custom: prefix, SYNTHETIC_SECRET_987", "detail": "503"}
                        )
                    )
                ),
                ["SYNTHETIC_SECRET_987", "Custom:"],
                "503",
            ),
            (
                "unquoted_colon_delimited_headers_string",
                "request failed headers: Custom: SYNTHETIC_SECRET_987",
                ["SYNTHETIC_SECRET_987", "Custom:"],
                "request failed headers=[redacted]",
            ),
            (
                "unquoted_colon_delimited_headers_with_comma_and_multiline",
                "request failed headers: Custom: prefix, SYNTHETIC_SECRET_987\nOther: SYNTHETIC_SECRET_988",
                ["SYNTHETIC_SECRET_987", "SYNTHETIC_SECRET_988", "Custom:"],
                "request failed headers=[redacted]",
            ),
            (
                "truncated_even_escape_password_and_headers_strings",
                repr(_json.dumps(_json.dumps({"password": "SYNTHETIC_SECRET_987", "detail": "503"})))[:-20],
                ["SYNTHETIC_SECRET_987"],
                "password",
            ),
            (
                "truncated_even_escape_headers_string",
                repr(
                    _json.dumps(
                        _json.dumps(
                            {"headers": "Custom: prefix, SYNTHETIC_SECRET_987", "detail": "503"}
                        )
                    )
                )[:-20],
                ["SYNTHETIC_SECRET_987", "Custom:"],
                "headers=[redacted]",
            ),
            (
                "repr_single_json_inner_quote_password_and_headers_mapping",
                repr(_json.dumps({"password": 'a"bSYNTHETIC_SECRET_987', "detail": "503"}))
                + " "
                + repr(
                    _json.dumps(
                        {"headers": {"X-Auth": 'a"}bSYNTHETIC_SECRET_988'}, "status": 504}
                    )
                ),
                ["SYNTHETIC_SECRET_987", "SYNTHETIC_SECRET_988", "X-Auth"],
                "504",
            ),
            (
                "repr_escaped_newline_secret_and_truncated_url_credentials",
                repr("err\npassword=SYNTHETIC_SECRET_987")
                + " "
                + 'connect failed https://dbuser:SYNTHETIC_SECRET_988',
                ["SYNTHETIC_SECRET_987", "SYNTHETIC_SECRET_988"],
                "https://[redacted]",
            ),
        ]

        for label, payload, forbidden, expected_fragment in cases:
            with self.subTest(case=label):
                def _failing_snapshot(_ids, _tenant, _msg=payload):
                    raise OSError(_msg)

                reader = self._make_reader(_failing_snapshot)
                clock = [2000.0]
                with patch("services.telemetry.ingest_svc.time.monotonic", side_effect=lambda: clock[0]):
                    with self.assertLogs("services.telemetry.ingest_svc", level=logging.WARNING) as cm:
                        first = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                        clock[0] = 2100.0
                        second = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                        clock[0] = 2300.0
                        third = reader.complete_paper_account_history(self.bindings[-1], self.bindings)

                expected = {
                    "complete": False,
                    "reason": "paper_account_durable_history_read_failed",
                    "error_class": "OSError",
                }
                for result in (first, second, third):
                    self.assertEqual(result, expected)
                # Rate limit retained: 1 log inside 300s window, 2nd after window elapses.
                self.assertEqual(len(cm.output), 2, cm.output)
                for line in cm.output:
                    for secret in forbidden:
                        self.assertNotIn(secret, line, f"secret {secret!r} leaked in {line!r}")
                    self.assertIn(expected_fragment, line)
                    logged_message = line.split("message=", 1)[1]
                    self.assertLessEqual(len(logged_message), 300)

    def test_durable_read_failure_redacts_conninfo_punctuation_bytes_repr_and_escaped_queries(self):
        import json as _json
        import logging
        from unittest.mock import patch

        marker = "SYNTHETIC_CREDENTIAL_987"
        marker2 = "SYNTHETIC_SECOND_654"
        comma_conninfo = f"host=pg.internal user=reader password=prefix,{marker} dbname=telemetry"
        semi_conninfo = f"host=pg.internal user=reader password=prefix;{marker} dbname=telemetry"

        try:
            import psycopg.conninfo as _conninfo
        except ImportError:
            _conninfo = None
        if _conninfo is not None:
            self.assertEqual(_conninfo.conninfo_to_dict(comma_conninfo)["password"], f"prefix,{marker}")
            self.assertEqual(_conninfo.conninfo_to_dict(semi_conninfo)["password"], f"prefix;{marker}")

        cases = [
            (
                "libpq_conninfo_comma_password",
                comma_conninfo,
                [marker, "prefix,"],
                "host=pg.internal user=reader password=[redacted] dbname=telemetry",
            ),
            (
                "libpq_conninfo_semicolon_password",
                semi_conninfo,
                [marker, "prefix;"],
                "host=pg.internal user=reader password=[redacted] dbname=telemetry",
            ),
            (
                "libpq_conninfo_brackets_quotes_angles_and_escaped_space_passwords",
                f"host=pg.internal password=prefix){marker} dbname=telemetry "
                f"token=prefix>{marker2} secret=prefix\\ {marker} auth=[redacted],{marker2} status=503",
                [marker, marker2],
                "status=503",
            ),
            (
                "bytes_repr_single_and_double_quoted_passwords",
                f"host=pg.internal user=reader password=b'{marker}' token=b\"{marker2}\" dbname=telemetry",
                [marker, marker2],
                "host=pg.internal user=reader password=[redacted] token=[redacted] dbname=telemetry",
            ),
            (
                "bytes_repr_nested_json_repr_inner_quote_and_truncated",
                repr(_json.dumps(_json.dumps({"msg": f'host=pg password=b"{marker}"', "detail": "503"})))
                + " "
                + f"password=b'prefix\\'{marker2}' token=b'{marker}",
                [marker, marker2],
                "503",
            ),
            (
                "bytes_keys_header_tuples_and_bytearray_wrapper",
                f"{{b'password': b'{marker}', b'detail': b'503'}} "
                f"[(b'x-service-cred', b'{marker2}')] "
                f"Error(secret=bytearray(b'{marker}'), code=504)",
                [marker, marker2],
                "code=504",
            ),
            (
                "escaped_url_query_u0026_plain",
                f"request failed https://host/path?api_key=prefix\\u0026{marker}",
                [marker, "\\u0026", "api_key"],
                "request failed https://host/path",
            ),
            (
                "escaped_url_query_u003f_and_standalone_relative_query",
                f"request failed https://host/path\\u003fapi_key=prefix\\u0026{marker} "
                f"GET /v1/events?api_key=prefix\\u0026{marker2} status=503",
                [marker, marker2, "\\u0026", "\\u003f", "api_key"],
                "https://host/path GET /v1/events status=503",
            ),
            (
                "escaped_url_query_nested_json_and_repr",
                repr(
                    _json.dumps(
                        _json.dumps(
                            {
                                "msg": f"request failed https://host/path?api_key=prefix\\u0026{marker}",
                                "url": f'https://host/v2?api_key=prefix"{marker2}',
                                "detail": "503",
                            }
                        )
                    )
                ),
                [marker, marker2, "u0026", "api_key"],
                "503",
            ),
            (
                "escaped_url_query_truncated_inputs_and_escaped_userinfo",
                repr(_json.dumps({"url": f"https://host/path?api_key=prefix\\u0026{marker}", "detail": "503"}))[:-20]
                + " "
                + f"https://user\\u003a{marker2}",
                [marker, marker2, "u0026", "api_key"],
                "https://host/path",
            ),
            (
                "escaped_url_query_raw_truncated",
                f"request failed https://host/path?api_key=prefix\\u0026{marker}"[:-3],
                [marker[:-3], "\\u0026", "api_key"],
                "request failed https://host/path",
            ),
            (
                "compact_json_and_multiline_adjacent_secrets",
                f'{{"msg":"failed https://host/path?api_key=prefix\\u0026{marker}","password":"{marker2} spaced"}} '
                + repr(f"GET https://host/ok?k=1\\u0026{marker}\nX-Api-Key: {marker2}"),
                [marker, marker2, "api_key"],
                "X-Api-Key: [redacted]",
            ),
            (
                "trailing_backslash_headers_mapping",
                f"headers={{'X-A': 'abc\\\\', 'X-B': 'val}}{marker}'}} status=502",
                [marker, "X-A", "X-B"],
                "headers=[redacted] status=502",
            ),
        ]

        for label, payload, forbidden, expected_fragment in cases:
            with self.subTest(case=label):
                def _failing_snapshot(_ids, _tenant, _msg=payload):
                    raise OSError(_msg)

                reader = self._make_reader(_failing_snapshot)
                clock = [3000.0]
                with patch("services.telemetry.ingest_svc.time.monotonic", side_effect=lambda: clock[0]):
                    with self.assertLogs("services.telemetry.ingest_svc", level=logging.WARNING) as cm:
                        first = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                        clock[0] = 3100.0
                        second = reader.complete_paper_account_history(self.bindings[-1], self.bindings)
                        clock[0] = 3300.0
                        third = reader.complete_paper_account_history(self.bindings[-1], self.bindings)

                expected = {
                    "complete": False,
                    "reason": "paper_account_durable_history_read_failed",
                    "error_class": "OSError",
                }
                for result in (first, second, third):
                    self.assertEqual(result, expected)
                self.assertEqual(len(cm.output), 2, cm.output)
                for line in cm.output:
                    for secret in forbidden:
                        self.assertNotIn(secret, line, f"secret {secret!r} leaked in {line!r}")
                    self.assertIn(expected_fragment, line)
                    logged_message = line.split("message=", 1)[1]
                    self.assertLessEqual(len(logged_message), 300)


if __name__ == "__main__":
    unittest.main()
