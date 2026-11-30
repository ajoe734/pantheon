"""Batch identity query budgets and equivalence with the former per-key path."""
from __future__ import annotations

from math import ceil

import pytest

from services.trade_journey import test_lifecycle_projector as fixtures
from services.trade_journey.lifecycle_projector import RelationalLifecycleProjector
from services.trade_journey.lifecycle_projector_capacity import journey_rows, _journey_event_types
from services.trade_journey.projection_store import ProjectionStore


class _PerKeyProjector(RelationalLifecycleProjector):
    """The previous lookup algorithm, retained only as a regression oracle."""

    def _prefetch_identity_bindings(self, records, known_receipts):
        return {}

    def _bound_journey(self, bindings, identity, identifier_type, value):
        key = (identity["tenant_id"], identity["environment"], identifier_type, value)
        if key not in bindings:
            bindings[key] = self.store.resolve_identity(*key)
        return bindings[key]


@pytest.mark.parametrize("fixture_name", [
    "test_retry_of_projected_decision_with_new_journey_keeps_original_binding",
    "test_retry_in_same_batch_is_ignored_and_distinct_decisions_stay_separate",
    "test_multi_stage_retry_without_decision_id_on_followups_is_ignored",
    "test_retry_journey_with_positive_fill_followup_is_rejected_not_ignored",
    "test_same_decision_with_different_signal_is_still_a_conflict",
    "test_same_decision_in_another_tenant_is_not_treated_as_retry",
    "test_relational_projector_commits_ignored_and_quarantined_receipts_atomically",
])
def test_existing_fixtures_match_per_key_projection(monkeypatch, fixture_name):
    recorder = fixtures._RecordingRelationalStore
    mint = fixtures.mint_trade_envelope

    def deterministic_envelope(*args, **kwargs):
        return mint(*args, **kwargs, id_factory=lambda: fixtures._uuid(4242))

    monkeypatch.setattr(fixtures, "mint_trade_envelope", deterministic_envelope)
    snapshots = []
    for projector_class in (_PerKeyProjector, RelationalLifecycleProjector):
        stores = []

        def record_store(**kwargs):
            store = recorder(**kwargs)
            stores.append(store)
            return store

        with monkeypatch.context() as patch:
            patch.setattr(fixtures, "_RecordingRelationalStore", record_store)
            patch.setattr(fixtures, "RelationalLifecycleProjector", projector_class)
            getattr(fixtures, fixture_name)()
        # Mutations include journeys, stages, links, receipts and quarantine,
        # including rejected transactions; also compare the committed state.
        snapshots.append([
            (store.mutations, store.stage_events, store.identity_links,
             store.receipts, store.controller)
            for store in stores
        ])
    assert snapshots[0] == snapshots[1]


@pytest.mark.parametrize("projector_class", [_PerKeyProjector, RelationalLifecycleProjector])
def test_first_event_binding_is_visible_to_second_event_in_same_batch(projector_class):
    store = fixtures._RecordingRelationalStore()
    original = fixtures.lifecycle_rows()[:1]
    retry = fixtures._retry_rows(original, "tj-same-batch-retry", first_seq=2, count=1)
    projector = projector_class(store, clock=lambda: fixtures.NOW)
    result = projector.project_records(original + retry, mode="live", source_high_watermark=2)
    assert (result.accepted, result.ignored, result.quarantined) == (1, 1, 0)
    assert len(store.mutations) == 1  # No link has been written before classification.
    assert {link.journey_id for link in store.mutations[0].identity_links} == {"tj-paper-001"}
    assert [receipt.disposition for receipt in store.mutations[0].receipts] == ["applied", "ignored"]


class _Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self.rows = []
        if ".identity_links AS link" in sql:
            assert "JOIN (VALUES " in sql
            keys = [tuple(params[i:i + 4]) for i in range(0, len(params), 4)]
            assert len(keys) <= 1000
            self.connection.identity_queries.append(keys)
            self.rows = [(*key, self.connection.links[key]) for key in keys
                         if key in self.connection.links]

    def fetchall(self):
        return self.rows


class _Connection:
    def __init__(self, links=None):
        self.links = links or {}
        self.identity_queries = []
        self.closed = False

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        pass

    def close(self):
        self.closed = True


def _store(connection):
    connects = []

    def connect(dsn, **kwargs):
        connects.append(dsn)
        return connection

    return ProjectionStore("postgresql://fake", connect=connect, reuse_connections=True), connects


@pytest.mark.parametrize("count", [0, 1, 999, 1000, 1001, 2001])
def test_set_lookup_chunks_deduplicates_and_caches_misses_without_extra_connect(count):
    # Same values in different scopes/types must never cross-bind.
    keys = [(f"tenant-{i % 2}", "paper" if i % 3 else "dev", "signal_id", str(i))
            for i in range(count)]
    links = {key: f"journey-{i}" for i, key in enumerate(keys) if i % 2}
    connection = _Connection(links)
    store, connects = _store(connection)
    # Simulate the batch's existing receipt preflight connection.
    store.get_receipts(("batch-event",))
    assert len(connects) == 1
    bindings = store.resolve_identities(keys + keys)
    assert bindings == {key: links.get(key) for key in keys}
    assert len(connection.identity_queries) == ceil(count / 1000)
    queried = [key for query in connection.identity_queries for key in query]
    assert sorted(queried) == sorted(keys)
    assert len(connects) == 1
    store.close()
    assert connection.closed


@pytest.mark.parametrize("count", [1, 334, 500])
def test_projector_batch_query_and_connection_bound(count):
    connection = _Connection()
    read_store, connects = _store(connection)

    class Store(fixtures._RecordingRelationalStore):
        def get_receipts(self, event_ids):
            return read_store.get_receipts(event_ids)

        def resolve_identity(self, *_args):
            pytest.fail("projector used a per-key identity query")

        def resolve_identities(self, keys):
            return read_store.resolve_identities(keys)

        def execute_batch_transaction(self, *args):
            with read_store._connect_db():
                return super().execute_batch_transaction(*args)

    rows = [journey_rows(i, event_types=_journey_event_types(2), starting_seq=i + 1)[0]
            for i in range(count)]
    # Repeated source rows and repeated identity keys must not cause more queries.
    store = Store()
    result = RelationalLifecycleProjector(store).project_records(rows + rows, mode="live")
    assert (result.accepted, result.duplicates) == (count, count)
    queried = [key for query in connection.identity_queries for key in query]
    assert len(queried) == len(set(queried)) == 3 * count
    assert len(connection.identity_queries) == ceil(len(set(queried)) / 1000)
    assert len(connects) == 1
    read_store.close()


def test_duplicate_receipts_do_not_query_resolved_keys_again():
    class Store(fixtures._RecordingRelationalStore):
        def __init__(self):
            super().__init__()
            self.queries = []

        def resolve_identities(self, keys):
            self.queries.append(keys)
            return super().resolve_identities(keys)

    store = Store()
    projector = RelationalLifecycleProjector(store, clock=lambda: fixtures.NOW)
    rows = fixtures.lifecycle_rows()
    projector.project_records(rows, mode="live")
    projector.project_records(rows, mode="live")
    assert len(store.queries[0]) == 3
    assert store.queries[1] == ()
