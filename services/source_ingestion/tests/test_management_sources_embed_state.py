"""Opt-in list state matches point reads, including run-derived revisions and nulls."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from services.source_ingestion.registry.data_source_registry import DataSourceEntryV2
from services.source_ingestion.routers.management import create_management_router
from services.source_ingestion.source_management_models import SourceDesiredState, SourceManagementReceipt
from services.source_ingestion.source_management_store import JsonlSourceManagementStore, PostgresSourceManagementStore
from services.source_ingestion.tests.test_source_observed_from_runs import _prior
from services.source_ingestion.source_management_commands import build_run_derived_observed_state

URL = "/api/source-ingest/management/sources"


def _seed(store, count=35):
    for i in range(count):
        sid = f"src-tw-connector-{i:02d}"
        inst = DataSourceEntryV2(
            data_source_id=sid, definition_id=f"def-{i}", connector_id=f"twse-{i}", provider="twse",
            source_class="market_daily", datasets=[{"dataset_id": "daily_bars", "dataset_class": "market_daily"}], markets=["TWSE", "TPEX"],
            license_scope="internal_dev_research", allowed_use=["backtest_data", "paper_runtime"],
            retention_policy_ref="policy://retention/750d", deletion_policy_ref="policy://deletion/default")
        desired = SourceDesiredState(
            source_instance_id=sid, revision=1, desired_lifecycle="enabled", definition_id=f"def-{i}",
            definition_deployment_sha="sha256-hosted", connector_config={"public": {"symbols": [f"{1100+j}.TWSE" for j in range(180)]}},
            schedule={"cadence": "daily", "timezone": "Asia/Taipei", "enabled": True},
            limits={"max_records": 5000, "max_bytes": 10485760, "timeout_seconds": 300}, allowed_hosts=["twse.com.tw"])
        receipt = SourceManagementReceipt(
            receipt_id=f"receipt-{i}", command_id=f"command-{i}", idempotency_key_hash=f"key-{i}",
            source_instance_id=sid, command_type="create", status="accepted", before_revision=0, after_revision=1,
            effect_refs=[], readback={}, actor_id="market-data-ops", service_deployment_sha="sha256-hosted")
        store.create_instance(inst, desired, receipt)
        if i % 7:
            store.save_observed_snapshot(_prior(sid))
            # Use the real R2 builder/writer: latest observed_revision outranks observed_at.
            observed = build_run_derived_observed_state(
                freshness={"status": "fresh", "last_success_at": "2026-12-01T00:00:00Z",
                           "latest_run": {"ingest_run_id": f"run-{i}", "status": "completed"}},
                run_status="completed", prior=_prior(sid), desired=desired, instance=inst)
            store.save_run_observed_snapshot(replace(observed, observed_at="2026-11-01T00:00:00Z"))


def _client(store):
    app = FastAPI()
    app.include_router(create_management_router(SimpleNamespace(source_management_store=store)))
    return TestClient(app)


def test_opt_in_matches_every_point_read_and_default_bytes(tmp_path, monkeypatch):
    store = JsonlSourceManagementStore(tmp_path)
    _seed(store)
    # A missing state must remain null, not a derived healthy state.
    store._desired.pop("src-tw-connector-00")
    client = _client(store)
    expected = {"sources": [s.to_dict() for s in store.list_instances()], "count": 35}
    from starlette.responses import JSONResponse
    assert client.get(URL).content == JSONResponse(expected).body
    assert client.get(URL, params={"include_state": "false"}).content == JSONResponse(expected).body
    embedded = client.get(URL, params={"include_state": "true"}).json()
    assert embedded["sources"] == expected["sources"]
    for inst in embedded["sources"]:
        sid = inst["data_source_id"]
        point = client.get(f"{URL}/{sid}").json()
        assert embedded["states"][sid] == {k: point[k] for k in ("desired", "observed")}
    assert embedded["states"]["src-tw-connector-00"] == {"desired": None, "observed": None}
    assert "source:run_derived" in embedded["states"]["src-tw-connector-01"]["observed"]["reasons"]
    # No point-reader calls or file reloads inside the JSONL bulk operation.
    def forbidden(*args, **kwargs):
        pytest.fail("bulk read used a point reader")
    monkeypatch.setattr(store, "get_desired_state", forbidden)
    monkeypatch.setattr(store, "get_latest_observed_snapshot", forbidden)
    assert client.get(URL, params={"include_state": "true"}).json() == embedded
    filtered = client.get(URL, params={"include_state": "true", "lifecycle_state": "retired"}).json()
    assert filtered == {"sources": [], "count": 0, "states": {}}
    assert client.get(URL, params={"include_state": "true", "source_kind": "other"}).json() == filtered


@pytest.mark.parametrize("count", [0, 1, 35, 70])
def test_postgres_bulk_queries_are_constant_and_use_latest_revision(tmp_path, monkeypatch, count):
    backing = JsonlSourceManagementStore(tmp_path)
    _seed(backing, count)
    expected = backing.get_instance_states([s.data_source_id for s in backing.list_instances()])
    store = PostgresSourceManagementStore("postgresql://unused/test", bootstrap=False)
    statements = []

    class Connection:
        def execute(self, sql, params):
            statements.append((" ".join(sql.split()), params))
            kind = "observed" if "source_observed_snapshots" in sql else "desired"
            assert "DISTINCT ON (source_instance_id)" in sql
            assert "WHERE source_instance_id = ANY(%s)" in sql
            order = "observed_revision" if kind == "observed" else "revision"
            assert f"ORDER BY source_instance_id, {order} DESC" in sql
            rows = [(sid, json.dumps(state[kind])) for sid, state in expected.items() if state[kind] is not None]
            return SimpleNamespace(fetchall=lambda: rows)

    @contextmanager
    def connect():
        yield Connection()
    monkeypatch.setattr(store, "_connect", connect)
    ids = list(expected)
    assert store.get_instance_states(ids + ids) == expected
    assert len(statements) == (2 if count else 0)
    assert all(params == (ids,) for _, params in statements)


def test_real_postgres_list_state_parity_and_three_select_bound(monkeypatch):
    """Optional isolated PostgreSQL, exercising the actual revision selection and router."""
    import os
    dsn = os.getenv("SOURCE_EMBED_STATE_TEST_DSN")
    if not dsn:
        pytest.skip("set SOURCE_EMBED_STATE_TEST_DSN to an isolated test database")
    store = PostgresSourceManagementStore(dsn)
    _seed(store)
    sid = "src-tw-connector-01"
    old_desired = store.get_desired_state(sid)
    receipt = store.list_receipts(sid)[0]
    store.update_desired_state(sid, 1, replace(old_desired, revision=2, metadata={"new_revision": True}),
                               replace(receipt, receipt_id="receipt-update", command_id="command-update",
                                       idempotency_key_hash="key-update", before_revision=1, after_revision=2))
    client = _client(store)
    before = client.get(URL)
    points = {s["data_source_id"]: client.get(f'{URL}/{s["data_source_id"]}').json()
              for s in before.json()["sources"]}
    statements = []
    original_connect = store._connect

    class Recorder:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, params=()):
            statements.append(" ".join(sql.split()))
            return self.conn.execute(sql, params)

    @contextmanager
    def connect():
        with original_connect() as conn:
            yield Recorder(conn)

    monkeypatch.setattr(store, "_connect", connect)
    embedded = client.get(URL, params={"include_state": "true"}).json()
    assert len(statements) == 3  # list + latest desired + latest observed, independent of N
    assert all(sql.startswith("SELECT") for sql in statements)
    assert embedded["sources"] == before.json()["sources"]
    for instance_id, point in points.items():
        assert embedded["states"][instance_id] == {k: point[k] for k in ("desired", "observed")}
    assert embedded["states"][sid]["desired"]["revision"] == 2
    assert embedded["states"][sid]["observed"]["observed_revision"] == 2
    assert embedded["states"]["src-tw-connector-00"]["observed"] is None
    assert client.get(URL).content == before.content
    assert len(statements) == 4  # the default list still adds only its original single SELECT
