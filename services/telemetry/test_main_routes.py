"""HTTP-layer smoke tests for services.telemetry.main (Flask routes).

Verifies that the deployable Flask surface works correctly when wired with an
authoritative binding_store, covering the two review-required paths:

  1. GET /__health__ returns 200 when the service is running.
  2. POST /api/telemetry/ingest returns 202 for an event with a known binding.
  3. POST /api/telemetry/ingest returns 400 when binding_id is unknown —
     demonstrating that binding-invalid events are rejected at the HTTP surface,
     not just in unit tests that manually inject binding_store.

Run with:
    python3 -m unittest services.telemetry.test_main_routes
"""
from __future__ import annotations

import asyncio
import copy
import json
import pytest
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

import services.telemetry.main as _main
from services.runtime_auth_inbound import encode_jwt_hs256
from services.telemetry.ingest_svc import TelemetryIngestService, build_postgres_event_reader
from services.telemetry.heartbeat_service import build_telemetry_event_from_runtime_heartbeat
from services.telemetry.lineage_read import LineageReadService
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.telemetry.trade_episode_projection import TradeEpisodeProjectionStore
from services.telemetry.dead_letter import TAG_WRITER_ERROR

# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------

_KNOWN_BINDING_ID = "test-binding-001"
_TENANT_ID = "tenant-alpha"
_AUTH_HEADERS = {
    "Authorization": "Bearer telemetry-test:operator",
    "X-Tenant-Id": _TENANT_ID,
}
_AUTH_HEADERS_FOR_VIEWER = {
    "Authorization": "Bearer telemetry-test:viewer",
    "X-Tenant-Id": _TENANT_ID,
}
# Routes that already admitted viewer before the paper-account history route did.
_VIEWER_ROUTES_BEFORE_PAPER_HISTORY = {
    "/api/telemetry/runtime-summaries",
    "/api/telemetry/runtime-summaries/<runtime_id>",
}
_KNOWN_BINDING = types.SimpleNamespace(
    binding_id=_KNOWN_BINDING_ID,
    runtime_id="lean-worker-1",
    capital_pool_id="pool-alpha",
    artifact_id="artifact-123",
    artifact_version="1.0.0",
    plan_id="plan-456",
    persona_capital_binding_id="pcb-789",
    deployment_mode="paper",
    execution_mode="paper",
    effective_at="2026-01-01T00:00:00Z",
    retired_at=None,
)


@pytest.fixture(autouse=True)
def _no_fsync(monkeypatch):
    """These tests write thousands of summaries and assert no durability; fsync only spends the CI time limit."""
    monkeypatch.setattr(os, "fsync", lambda _fd: None)


class _StubBindingStore:
    """Returns a known binding for _KNOWN_BINDING_ID; None for all others."""

    def get_binding(self, binding_id: str):
        return _KNOWN_BINDING if binding_id == _KNOWN_BINDING_ID else None


def _make_event(
    binding_id: str = _KNOWN_BINDING_ID,
    event_id: str = "evt-001",
    *,
    event_type: str = "pnl_snapshot",
    metrics: dict | None = None,
    metadata: dict | None = None,
) -> dict:
    return {
        "tenant_id": _TENANT_ID,
        "event_id": event_id,
        "event_type": event_type,
        "created_at": "2026-04-15T12:00:00Z",
        "execution_mode": "paper",
        "environment": "paper",
        "deployment_stage": "paper",
        "binding_id": binding_id,
        "runtime_id": "lean-worker-1",
        "capital_pool_id": "pool-alpha",
        "artifact_id": "artifact-123",
        "artifact_version": "1.0.0",
        "plan_id": "plan-456",
        "persona_capital_binding_id": "pcb-789",
        "target": {"strategy_id": "test-strategy"},
        "metrics": metrics or {"pnl": 100.0},
        "metadata": metadata or {},
    }


_LINEAGE_CORPUS = {
    "metadata": {
        "task_id": "LIN-002-HTTP",
        "projection_updated_at": "2026-04-15T12:00:00Z",
    },
    "node_sets": {
        "source_records": [
            {
                "source_id": "source-http-001",
                "created_at": "2026-04-15T11:55:00Z",
            }
        ],
        "strategy_specs": [
            {
                "strategy_id": "strategy-http-001",
                "source_id": "source-http-001",
                "created_at": "2026-04-15T11:56:00Z",
            }
        ],
        "experiment_runs": [
            {
                "run_id": "run-http-001",
                "strategy_id": "strategy-http-001",
                "created_at": "2026-04-15T11:57:00Z",
            }
        ],
        "candidate_artifacts": [
            {
                "artifact_id": "artifact-123",
                "artifact_version": "1.0.0",
                "run_id": "run-http-001",
                "created_at": "2026-04-15T11:58:00Z",
            }
        ],
        "approval_decisions": [
            {
                "decision_id": "approval-http-001",
                "target_id": "artifact-123",
                "decision_state": "approved",
                "created_at": "2026-04-15T11:59:00Z",
            }
        ],
        "capital_pools": [
            {
                "pool_id": "pool-alpha",
                "single_runtime_enforced": True,
                "created_at": "2026-04-15T12:00:00Z",
            }
        ],
        "persona_capital_bindings": [
            {
                "binding_id": "pcb-789",
                "capital_pool_id": "pool-alpha",
                "created_at": "2026-04-15T12:00:00Z",
            }
        ],
        "deployment_plans": [
            {
                "plan_id": "plan-456",
                "approval_decision_id": "approval-http-001",
                "capital_pool_id": "pool-alpha",
                "binding_id": "pcb-789",
                "artifact_id": "artifact-123",
                "artifact_version": "1.0.0",
                "created_at": "2026-04-15T12:00:00Z",
            }
        ],
        "runtime_bindings": [
            {
                "binding_id": _KNOWN_BINDING_ID,
                "runtime_id": "lean-worker-1",
                "capital_pool_id": "pool-alpha",
                "artifact_id": "artifact-123",
                "artifact_version": "1.0.0",
                "plan_id": "plan-456",
                "persona_capital_binding_id": "pcb-789",
                "status": "active",
                "effective_at": "2026-04-15T12:00:00Z",
            }
        ],
        "telemetry_events": [
            {
                "event_id": "evt-lineage-001",
                "event_type": "pnl_snapshot",
                "binding_id": _KNOWN_BINDING_ID,
                "plan_id": "plan-456",
                "capital_pool_id": "pool-alpha",
                "persona_capital_binding_id": "pcb-789",
                "artifact_id": "artifact-123",
                "artifact_version": "1.0.0",
                "runtime_id": "lean-worker-1",
                "trace_id": "trace-http-001",
                "strategy_id": "strategy-http-001",
                "registry_id": "registry-http-001",
                "event_produced_at": "2026-04-15T12:00:30Z",
            }
        ],
        "broker_order_events": [
            {
                "order_event_id": "boe-http-001",
                "order_id": "order-http-001",
                "trace_id": "trace-http-001",
                "runtime_binding_id": _KNOWN_BINDING_ID,
                "deployment_plan_id": "plan-456",
                "telemetry_event_id": "evt-lineage-001",
                "broker": "paper_broker",
                "order_status": "submitted",
                "created_at": "2026-04-15T12:00:31Z",
            }
        ],
        "evolution_decisions": [
            {
                "decision_id": "evo-http-001",
                "target_type": "candidate_artifact",
                "target_id": "artifact-123",
                "target_version": "1.0.0",
                "action_type": "observe",
                "decision_state": "approved",
                "evidence_refs": [{"ref_type": "telemetry_summary", "ref_id": "trace-http-001"}],
                "created_at": "2026-04-15T12:00:32Z",
            }
        ],
    },
    "query_families": [],
    "benchmark_cases": [],
}


def _with_tenant_scope(corpus: dict, tenant_id: str) -> dict:
    scoped = copy.deepcopy(corpus)
    for records in scoped.get("node_sets", {}).values():
        if not isinstance(records, list):
            continue
        for record in records:
            if isinstance(record, dict):
                record["tenant_id"] = tenant_id
    return scoped


_LINEAGE_CORPUS = _with_tenant_scope(_LINEAGE_CORPUS, _TENANT_ID)


class _AuthorizedClient:
    """Flask test-client wrapper that applies the normal telemetry authority."""

    def __init__(self, client):
        self._client = client

    def _call(self, method: str, *args, **kwargs):
        headers = dict(_AUTH_HEADERS)
        headers.update(kwargs.pop("headers", {}) or {})
        return getattr(self._client, method)(*args, headers=headers, **kwargs)

    def get(self, *args, **kwargs):
        return self._call("get", *args, **kwargs)

    def post(self, *args, **kwargs):
        return self._call("post", *args, **kwargs)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestMainRoutes(unittest.TestCase):
    """HTTP-surface integration tests using Flask's test client."""

    @classmethod
    def setUpClass(cls):
        cls._old_runtime_manager_url = os.environ.get("PANTHEON_RUNTIME_MANAGER_URL")
        cls._old_telemetry_db_dsn = os.environ.get("TELEMETRY_DB_DSN")
        cls._old_auth_mode = os.environ.get("PANTHEON_TELEMETRY_AUTH_MODE")
        cls._old_allowed_tenants = os.environ.get("PANTHEON_TELEMETRY_ALLOWED_TENANTS")
        os.environ["PANTHEON_RUNTIME_MANAGER_URL"] = "http://runtime-manager.test"
        os.environ["PANTHEON_TELEMETRY_AUTH_MODE"] = "permissive"
        os.environ["PANTHEON_TELEMETRY_ALLOWED_TENANTS"] = _TENANT_ID
        os.environ.pop("TELEMETRY_DB_DSN", None)

        # Start a dedicated asyncio event loop in a daemon thread so the
        # TelemetryIngestService batch writer can run during the test.
        loop = asyncio.new_event_loop()

        def _run_loop():
            asyncio.set_event_loop(loop)
            loop.run_forever()

        t = threading.Thread(target=_run_loop, daemon=True, name="test-telemetry-loop")
        t.start()
        cls._loop = loop

        svc = TelemetryIngestService(
            batch_size=10,
            batch_interval=0.05,
            binding_store=_StubBindingStore(),
            runtime_summary_store=RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=10_000_000_000),
            trade_episode_projection_store=TradeEpisodeProjectionStore(),
        )
        asyncio.run_coroutine_threadsafe(svc.start(), loop).result(timeout=5)

        # Inject the pre-wired service and loop into the module globals so that
        # _get_service() and _run_async() work from Flask route handlers.
        _main._loop = loop
        _main._svc = svc
        lineage_svc = LineageReadService()
        lineage_svc.load_corpus(_LINEAGE_CORPUS)
        _main._lineage_svc = lineage_svc

        cls._svc = svc
        cls._lineage_svc = lineage_svc
        cls.raw_client = _main.app.test_client()
        cls.client = _AuthorizedClient(cls.raw_client)

    def test_paper_account_history_is_tenant_scoped_and_incomplete_is_typed(self):
        from unittest.mock import Mock
        binding = dict(vars(_KNOWN_BINDING), tenant_id=_TENANT_ID)
        owner = Mock()
        owner.get_binding.return_value = binding
        owner.list_by_pool.return_value = [binding]
        reader = Mock()
        reader.complete_paper_account_history.return_value = {
            'complete': True, 'initial_cash': 100000, 'events': []}
        svc = types.SimpleNamespace(_binding_store=owner, _paper_account_history_reader=reader)
        url = '/api/telemetry/paper-accounts/lean-worker-1/history?binding_id=' + _KNOWN_BINDING_ID
        with patch.object(_main, '_get_service', return_value=svc):
            result = self.client.get(url)
            self.assertEqual(result.status_code, 200)
            reader.complete_paper_account_history.assert_called_once_with(binding, [binding])
            reader.reset_mock()
            result = self.client.get(url.replace('lean-worker-1', 'foreign-runtime'))
            self.assertEqual(result.status_code, 404)
            reader.complete_paper_account_history.assert_not_called()
            owner.get_binding.return_value = dict(binding, tenant_id='foreign-tenant')
            self.assertEqual(self.client.get(url).status_code, 404)
            owner.get_binding.return_value = binding
            reader.complete_paper_account_history.return_value = {
                'complete': False, 'reason': 'paper_account_history_page_limit'}
            result = self.client.get(url)
            self.assertEqual(result.status_code, 503)
            self.assertEqual(result.json, {'complete': False, 'reason': 'paper_account_history_page_limit'})
            self.assertEqual(self.raw_client.get(url).status_code, 401)

    def test_paper_account_history_accepts_viewer_without_widening_other_routes(self):
        from unittest.mock import Mock
        binding = dict(vars(_KNOWN_BINDING), tenant_id=_TENANT_ID)
        owner = Mock()
        owner.get_binding.return_value = binding
        owner.list_by_pool.return_value = [binding]
        reader = Mock()
        reader.complete_paper_account_history.return_value = {
            'complete': True, 'initial_cash': 100000, 'events': []}
        svc = types.SimpleNamespace(_binding_store=owner, _paper_account_history_reader=reader)
        url = '/api/telemetry/paper-accounts/lean-worker-1/history?binding_id=' + _KNOWN_BINDING_ID
        viewer = {**_AUTH_HEADERS_FOR_VIEWER}
        with patch.object(_main, '_get_service', return_value=svc):
            self.assertEqual(self.raw_client.get(url, headers=viewer).status_code, 200)
            self.assertEqual(self.raw_client.get(url).status_code, 401)
            # Tenant, runtime and binding checks are unchanged for a viewer.
            self.assertEqual(
                self.raw_client.get(url.replace('lean-worker-1', 'foreign-runtime'), headers=viewer).status_code, 404)
            owner.get_binding.return_value = dict(binding, tenant_id='foreign-tenant')
            self.assertEqual(self.raw_client.get(url, headers=viewer).status_code, 404)
        # Only this route gained viewer: every other route keeps its roles.
        import re
        source = open(_main.__file__, encoding='utf-8').read()
        gated = re.findall(
            r'@app\.route\("([^"]+)"[^\n]*\n@require_telemetry_authority\(\(([^)]*)\)\)', source)
        viewer_routes = {path for path, roles in gated if '"viewer"' in roles}
        self.assertIn('/api/telemetry/paper-accounts/<runtime_id>/history', viewer_routes)
        self.assertEqual(
            viewer_routes - {'/api/telemetry/paper-accounts/<runtime_id>/history'},
            _VIEWER_ROUTES_BEFORE_PAPER_HISTORY)

    def test_built_service_exposes_ledger_book_account_through_summary_gets(self):
        import tempfile
        from unittest.mock import Mock
        from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, facts, heartbeat
        source = Mock()
        env = {"TELEMETRY_BUFFER_BACKEND": "memory", "TELEMETRY_DB_DSN": "postgresql://unused/unused",
               "PANTHEON_RUNTIME_MANAGER_URL": "http://owner.test"}
        row = dict(ROW_2330, quantity=6.0, average_entry_price=100.0, costs=1.0)
        event = heartbeat(facts(7, cash=99399.0, rows=(row,), binding_lineage=("old", "new")),
                          binding="new", at="2026-12-02T10:00:00Z")
        event.update(tenant_id=_TENANT_ID, runtime_id="runtime-a", event_id="heartbeat-new")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, dict(env, TELEMETRY_STORAGE_DIR=tmp)), \
                patch.object(_main, "build_postgres_write_fn", return_value=None), \
                patch.object(_main, "build_postgres_event_reader", return_value=(Mock(), source)), \
                patch.object(_main, "_RuntimeBindingAdapter", return_value=Mock()):
            svc = _main._build_service()
            svc._runtime_summary_store.project_event(event)
            with patch.object(_main, "_get_service", return_value=svc):
                result = self.client.get("/api/telemetry/runtime-summaries/runtime-a")
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json["positions_source"], "ledger_book")
                self.assertEqual(result.json["executed_trade_count"], 1)
                self.assertEqual(result.json["positions"][0]["quantity"], 6)
                self.assertEqual(result.json["ledger_cash"], 99399)
                rows = self.client.get("/api/telemetry/runtime-summaries").json["summaries"]
                self.assertEqual(rows[0]["executed_trade_count"], 1)
                self.assertEqual(rows[0]["positions"][0]["quantity"], 6)
                source.paper_account_snapshot.assert_not_called()  # GETs never cause history reads

    @classmethod
    def tearDownClass(cls):
        if cls._svc is not None:
            asyncio.run_coroutine_threadsafe(
                cls._svc.stop(graceful=True), cls._loop
            ).result(timeout=5)
        _main._svc = None
        _main._lineage_svc = None
        if cls._loop and cls._loop.is_running():
            cls._loop.call_soon_threadsafe(cls._loop.stop)
        _main._loop = None
        if cls._old_runtime_manager_url is None:
            os.environ.pop("PANTHEON_RUNTIME_MANAGER_URL", None)
        else:
            os.environ["PANTHEON_RUNTIME_MANAGER_URL"] = cls._old_runtime_manager_url
        if cls._old_telemetry_db_dsn is None:
            os.environ.pop("TELEMETRY_DB_DSN", None)
        else:
            os.environ["TELEMETRY_DB_DSN"] = cls._old_telemetry_db_dsn
        if cls._old_auth_mode is None:
            os.environ.pop("PANTHEON_TELEMETRY_AUTH_MODE", None)
        else:
            os.environ["PANTHEON_TELEMETRY_AUTH_MODE"] = cls._old_auth_mode
        if cls._old_allowed_tenants is None:
            os.environ.pop("PANTHEON_TELEMETRY_ALLOWED_TENANTS", None)
        else:
            os.environ["PANTHEON_TELEMETRY_ALLOWED_TENANTS"] = cls._old_allowed_tenants

    # --- health ---

    def test_health_returns_200(self):
        resp = self.client.get("/__health__")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["service"], "telemetry-ingest")

    # --- ingest: happy path ---

    def test_known_binding_accepted_202(self):
        event = _make_event(
            binding_id=_KNOWN_BINDING_ID,
            event_id="route-known-001",
        )
        resp = self.client.post(
            "/api/telemetry/ingest",
            json=event,
        )
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.get_json()["status"], "accepted")

        readback = self.client.get("/api/telemetry/events/route-known-001")
        self.assertEqual(readback.status_code, 200)
        self.assertEqual(readback.get_json(), event)

    def test_batch_requires_at_least_one_durable_acceptance(self):
        wholly_rejected = self.client.post(
            "/api/telemetry/ingest/batch",
            json={
                "events": [
                    _make_event(
                        binding_id="missing-batch-binding",
                        event_id="route-batch-rejected-001",
                    )
                ]
            },
        )
        empty = self.client.post(
            "/api/telemetry/ingest/batch",
            json={"events": []},
        )

        self.assertEqual(wholly_rejected.status_code, 400)
        self.assertEqual(
            wholly_rejected.get_json(),
            {
                "status": "rejected",
                "ingested": 0,
                "rejected": 1,
                "error": {
                    "code": "BATCH_NOT_ACCEPTED",
                    "message": "No telemetry event received a durable acknowledgement",
                },
            },
        )
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(empty.get_json()["error"]["code"], "EMPTY_BATCH")

    def test_mixed_batch_returns_202_with_explicit_partial_semantics(self):
        response = self.client.post(
            "/api/telemetry/ingest/batch",
            json={
                "events": [
                    _make_event(event_id="route-batch-accepted-001"),
                    _make_event(
                        binding_id="missing-batch-binding",
                        event_id="route-batch-rejected-002",
                    ),
                ]
            },
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.get_json(),
            {
                "status": "partially_accepted",
                "ingested": 1,
                "rejected": 1,
            },
        )
        readback = self.client.get(
            "/api/telemetry/events/route-batch-accepted-001"
        )
        self.assertEqual(readback.status_code, 200)

    def test_ingest_rejects_missing_authority(self):
        resp = self.raw_client.post(
            "/api/telemetry/ingest",
            json=_make_event(event_id="route-missing-auth-001"),
            headers={"X-Tenant-Id": _TENANT_ID},
        )
        self.assertEqual(resp.status_code, 401)

    def test_strict_jwt_without_explicit_role_is_forbidden(self):
        secret = "telemetry-strict-test-secret"
        token = encode_jwt_hs256(
            {
                "sub": "roleless-telemetry-caller",
                "allowed_tenants": [_TENANT_ID],
            },
            secret=secret,
        )
        with patch.dict(
            os.environ,
            {
                "PANTHEON_TELEMETRY_AUTH_MODE": "strict",
                "PANTHEON_TELEMETRY_JWT_SECRET": secret,
                # An unrelated runtime-manager default must not grant
                # telemetry authority to a roleless JWT.
                "PANTHEON_RUNTIME_DEFAULT_ROLE": "admin",
            },
            clear=True,
        ):
            resp = self.raw_client.post(
                "/api/telemetry/ingest",
                json=_make_event(event_id="route-roleless-jwt-001"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Tenant-Id": _TENANT_ID,
                },
            )

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["error"]["code"], "AUTH_FORBIDDEN")

    def test_ingest_rejects_cross_tenant_header_and_payload(self):
        forbidden_scope = self.client.post(
            "/api/telemetry/ingest",
            json=_make_event(event_id="route-forbidden-scope-001"),
            headers={"X-Tenant-Id": "tenant-beta"},
        )
        self.assertEqual(forbidden_scope.status_code, 403)
        self.assertEqual(
            forbidden_scope.get_json()["error"]["code"],
            "TENANT_FORBIDDEN",
        )

        payload_mismatch = self.client.post(
            "/api/telemetry/ingest",
            json={
                **_make_event(event_id="route-payload-mismatch-001"),
                "tenant_id": "tenant-beta",
            },
        )
        self.assertEqual(payload_mismatch.status_code, 403)
        self.assertEqual(
            payload_mismatch.get_json()["error"]["code"],
            "TENANT_PAYLOAD_MISMATCH",
        )

    def test_service_token_can_ingest_only_its_tenant(self):
        with patch.dict(
            os.environ,
            {
                "PANTHEON_TELEMETRY_SERVICE_TOKEN": "telemetry-service-secret",
                "PANTHEON_TELEMETRY_SERVICE_TENANTS": _TENANT_ID,
            },
        ):
            accepted = self.raw_client.post(
                "/api/telemetry/ingest",
                json=_make_event(event_id="route-service-token-001"),
                headers={
                    "Authorization": "Bearer telemetry-service-secret",
                    "X-Tenant-Id": _TENANT_ID,
                },
            )
            forbidden = self.raw_client.post(
                "/api/telemetry/ingest",
                json={
                    **_make_event(event_id="route-service-token-beta-001"),
                    "tenant_id": "tenant-beta",
                },
                headers={
                    "Authorization": "Bearer telemetry-service-secret",
                    "X-Tenant-Id": "tenant-beta",
                },
            )

        self.assertEqual(accepted.status_code, 202)
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(
            forbidden.get_json()["error"]["code"],
            "TENANT_FORBIDDEN",
        )

    def test_service_token_without_dedicated_tenant_scope_is_forbidden(self):
        with patch.dict(
            os.environ,
            {
                "PANTHEON_TELEMETRY_SERVICE_TOKEN": "telemetry-service-secret",
                "PANTHEON_TELEMETRY_ALLOWED_TENANTS": _TENANT_ID,
            },
            clear=True,
        ):
            resp = self.raw_client.post(
                "/api/telemetry/ingest",
                json=_make_event(event_id="route-unscoped-service-token-001"),
                headers={
                    "Authorization": "Bearer telemetry-service-secret",
                    "X-Tenant-Id": _TENANT_ID,
                },
            )

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.get_json()["error"]["code"],
            "TENANT_SCOPE_UNCONFIGURED",
        )

    def test_exact_event_read_is_tenant_scoped(self):
        event_id = "route-tenant-read-001"
        accepted = self.client.post(
            "/api/telemetry/ingest",
            json=_make_event(event_id=event_id),
        )
        self.assertEqual(accepted.status_code, 202)

        with patch.dict(
            os.environ,
            {"PANTHEON_TELEMETRY_ALLOWED_TENANTS": "tenant-alpha,tenant-beta"},
        ):
            hidden = self.client.get(
                f"/api/telemetry/events/{event_id}",
                headers={"X-Tenant-Id": "tenant-beta"},
            )
        self.assertEqual(hidden.status_code, 404)

    def test_missing_accepted_event_returns_404(self):
        resp = self.client.get("/api/telemetry/events/route-missing-001")

        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.get_json()["error"]["code"],
            "TELEMETRY_EVENT_NOT_FOUND",
        )

    def test_accepted_event_readback_stays_exact_across_replays(self):
        event = _make_event(
            binding_id=_KNOWN_BINDING_ID,
            event_id="route-exact-replay-001",
        )
        first = self.client.post("/api/telemetry/ingest", json=event)
        exact_replay = self.client.post(
            "/api/telemetry/ingest",
            json=dict(event),
        )
        conflicting_replay = self.client.post(
            "/api/telemetry/ingest",
            json={
                **event,
                "metrics": {
                    **event["metrics"],
                    "pnl": 999.0,
                },
            },
        )

        self.assertEqual(first.status_code, 202)
        self.assertEqual(exact_replay.status_code, 202)
        self.assertEqual(conflicting_replay.status_code, 400)
        readback = self.client.get(
            "/api/telemetry/events/route-exact-replay-001"
        )
        self.assertEqual(readback.status_code, 200)
        self.assertEqual(readback.get_json(), event)

    def test_readyz_exposes_writer_and_dlq_metrics(self):
        resp = self.client.get("/readyz")
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["dependencies"]["canonical_telemetry_table"]["status"], "ok")
        self.assertEqual(payload["dependencies"]["canonical_telemetry_table"]["backend"], "memory")
        self.assertEqual(payload["dependencies"]["telemetry_writer"]["status"], "ok")
        self.assertTrue(payload["dependencies"]["telemetry_writer"]["running"])
        self.assertIn("last_successful_write_at", payload["dependencies"]["telemetry_writer"])
        self.assertIn("failure_dlq_entries", payload["dependencies"]["telemetry_writer"])
        self.assertEqual(payload["dependencies"]["dead_letter_queue"]["status"], "ok")
        self.assertIn("writer_total_written", payload["metrics"])
        self.assertIn("writer_failure_dlq_entries", payload["metrics"])
        self.assertIn("writer_seconds_since_last_successful_write", payload["metrics"])
        self.assertIn("dlq_memory_entries", payload["metrics"])
        self.assertIn("startup_dlq_loaded", payload["metrics"])

    def test_readyz_fails_when_telemetry_writer_task_is_dead(self):
        """When writer background task terminates or crashes, /readyz reports error status with 503."""
        resp = self.client.get("/readyz")
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["dependencies"]["telemetry_writer"]["status"], "ok")
        self.assertTrue(payload["dependencies"]["telemetry_writer"]["running"])

        svc = _main._get_service()
        writer = svc._writer
        try:
            if writer._task:
                async def _cancel_and_wait():
                    writer._task.cancel()
                    try:
                        await writer._task
                    except asyncio.CancelledError:
                        pass
                    writer._mark_write_failure("nats: timeout")
                fut = asyncio.run_coroutine_threadsafe(_cancel_and_wait(), _main._loop)
                fut.result(timeout=2.0)

            self.assertFalse(writer.is_running())
            self.assertFalse(writer.stats()["running"])

            # /readyz must fail with 503 Service Unavailable
            resp_dead = self.client.get("/readyz")
            self.assertEqual(resp_dead.status_code, 503)
            dead_payload = resp_dead.get_json()
            self.assertEqual(dead_payload["status"], "degraded")
            self.assertFalse(dead_payload["ready"])
            self.assertEqual(dead_payload["dependencies"]["telemetry_writer"]["status"], "error")
            self.assertFalse(dead_payload["dependencies"]["telemetry_writer"]["running"])
            self.assertEqual(dead_payload["dependencies"]["telemetry_writer"]["last_error"], "nats: timeout")

            # Metrics must reflect writer_running=0
            metrics_resp = self.client.get("/metrics")
            self.assertEqual(metrics_resp.status_code, 200)
            metrics = metrics_resp.get_json()
            self.assertEqual(metrics["metrics"]["writer_running"], 0)
        finally:
            # Restore writer task for other test methods in this test case
            asyncio.run_coroutine_threadsafe(writer.start(), _main._loop).result(timeout=2.0)

    def test_readyz_fails_when_canonical_table_missing(self):
        class _MissingTableConnection:
            async def fetchval(self, _query, table):
                self.table = table
                return None

            async def fetch(self, *_args):
                return []

            async def close(self):
                self.closed = True

        async def connect(dsn, timeout=None):
            self.assertEqual(dsn, "postgresql://example/db")
            self.assertEqual(timeout, 2.0)
            return _MissingTableConnection()

        fake_asyncpg = types.SimpleNamespace(connect=connect)
        with patch.dict(os.environ, {"TELEMETRY_DB_DSN": "postgresql://example/db"}):
            with patch.dict(sys.modules, {"asyncpg": fake_asyncpg}):
                resp = self.client.get("/readyz")

        self.assertEqual(resp.status_code, 503)
        payload = resp.get_json()
        dependency = payload["dependencies"]["canonical_telemetry_table"]
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(dependency["status"], "error")
        self.assertFalse(dependency["table_exists"])
        self.assertIn("scripts/db_migrate.sh", dependency["message"])

    def test_startup_timeout_is_env_backed_and_bounded(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TELEMETRY_STARTUP_TIMEOUT_SECONDS", None)
            self.assertEqual(_main._startup_timeout_seconds(), 180.0)

        with patch.dict(os.environ, {"TELEMETRY_STARTUP_TIMEOUT_SECONDS": "2.5"}):
            self.assertEqual(_main._startup_timeout_seconds(), 2.5)

        with patch.dict(os.environ, {"TELEMETRY_STARTUP_TIMEOUT_SECONDS": "0"}):
            self.assertEqual(_main._startup_timeout_seconds(), 1.0)

        with patch.dict(os.environ, {"TELEMETRY_STARTUP_TIMEOUT_SECONDS": "invalid"}):
            self.assertEqual(_main._startup_timeout_seconds(), 180.0)

    def test_replay_route_replays_write_failure_entry(self):
        _main._svc._dlq.reject(
            _make_event(
                binding_id=_KNOWN_BINDING_ID,
                event_id="route-dlq-replay-001",
            ),
            tags=[TAG_WRITER_ERROR],
            reason="simulated transient write outage",
        )

        resp = self.client.post("/api/telemetry/replay")
        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(resp.get_json()["replayed"], 1)

    def test_dlq_read_and_replay_are_tenant_scoped(self):
        _main._svc._dlq.reject(
            {
                **_make_event(event_id="route-dlq-tenant-alpha"),
                "tenant_id": _TENANT_ID,
            },
            tags=[TAG_WRITER_ERROR],
            reason="tenant alpha outage",
        )
        _main._svc._dlq.reject(
            {
                **_make_event(event_id="route-dlq-tenant-beta"),
                "tenant_id": "tenant-beta",
            },
            tags=[TAG_WRITER_ERROR],
            reason="tenant beta outage",
        )

        listing = self.client.get("/api/telemetry/dlq")
        self.assertEqual(listing.status_code, 200)
        listed_ids = {
            entry["event"]["event_id"]
            for entry in listing.get_json()["entries"]
        }
        self.assertIn("route-dlq-tenant-alpha", listed_ids)
        self.assertNotIn("route-dlq-tenant-beta", listed_ids)

        replay = self.client.post("/api/telemetry/replay")
        self.assertEqual(replay.status_code, 200)
        self.assertGreaterEqual(replay.get_json()["replayed"], 1)
        self.assertIsNone(
            _main._svc.get_accepted_event(
                "route-dlq-tenant-beta",
                tenant_id=_TENANT_ID,
            )
        )

    def test_replay_rejects_service_only_role(self):
        with patch.dict(
            os.environ,
            {
                "PANTHEON_TELEMETRY_SERVICE_TOKEN": "telemetry-service-secret",
                "PANTHEON_TELEMETRY_SERVICE_TENANTS": _TENANT_ID,
            },
        ):
            resp = self.raw_client.post(
                "/api/telemetry/replay",
                headers={
                    "Authorization": "Bearer telemetry-service-secret",
                    "X-Tenant-Id": _TENANT_ID,
                },
            )
        self.assertEqual(resp.status_code, 403)

    def test_paper_heartbeat_updates_runtime_summary_route(self):
        resp = self.client.post(
            "/api/telemetry/ingest",
            json=_make_event(
                binding_id=_KNOWN_BINDING_ID,
                event_id="route-heartbeat-summary-001",
                event_type="heartbeat",
                metrics={"heartbeat": 1},
                metadata={
                    "engine_bridge_repo": "ajoe734/pantheon-lean.git",
                    "engine_bridge_path": "pantheon/lean",
                    "engine_bridge_commit": "abc1234",
                },
            ),
        )
        self.assertEqual(resp.status_code, 202)

        summary_resp = self.client.get("/api/telemetry/runtime-summaries/lean-worker-1")
        self.assertEqual(summary_resp.status_code, 200)
        summary = summary_resp.get_json()
        self.assertEqual(summary["last_heartbeat_at"], "2026-04-15T12:00:00Z")
        self.assertEqual(summary["runtime_binding_id"], _KNOWN_BINDING_ID)
        self.assertEqual(summary["deployment_stage"], "paper")
        self.assertEqual(summary["engine_bridge_repo"], "ajoe734/pantheon-lean.git")
        self.assertEqual(summary["engine_bridge_commit"], "abc1234")

        list_resp = self.client.get("/api/telemetry/runtime-summaries")
        self.assertEqual(list_resp.status_code, 200)
        self.assertGreaterEqual(list_resp.get_json()["count"], 1)

    def test_runtime_summary_include_pool_equity_history_and_unknown_include(self):
        # create the summary read below, so the test does not depend on another test's ingest
        ingested = self.client.post(
            "/api/telemetry/ingest",
            json=_make_event(
                binding_id=_KNOWN_BINDING_ID,
                event_id="route-pool-equity-include-heartbeat-001",
                event_type="heartbeat",
                metrics={"heartbeat": 1},
            ),
        )
        self.assertEqual(ingested.status_code, 202)
        base = "/api/telemetry/runtime-summaries/lean-worker-1"
        default = self.client.get(base)
        self.assertEqual(default.status_code, 200)
        self.assertNotIn("pool_equity_history", default.get_json())
        # unknown include value (alone or beside a known one) is a typed 400
        for query in ("?include=nope", "?include=pool_equity_history,nope"):
            bad = self.client.get(base + query)
            self.assertEqual(bad.status_code, 400)
            self.assertEqual(bad.get_json()["error"]["code"], "UNKNOWN_INCLUDE")
        # the known include leaves every other field as the default response has it
        ok = self.client.get(base + "?include=pool_equity_history")
        self.assertEqual(ok.status_code, 200)
        body = ok.get_json()
        history = body.pop("pool_equity_history", None)
        self.assertEqual(body, default.get_json())
        self.assertTrue(history is None or isinstance(history, list))
        # the list response takes no include and is unchanged
        listed = self.client.get("/api/telemetry/runtime-summaries?include=pool_equity_history")
        self.assertEqual(listed.status_code, 200)
        self.assertTrue(all("pool_equity_history" not in item for item in listed.get_json()["summaries"]))

    def test_runtime_heartbeat_endpoint_accepts_payload_and_status_query(self):
        heartbeat = {
            "runtime_id": "lean-worker-1",
            "runtime_binding_id": _KNOWN_BINDING_ID,
            "capital_pool_id": "pool-alpha",
            "artifact_id": "artifact-123",
            "deployment_mode": "paper",
            "heartbeat_time": "2026-04-15T12:00:05Z",
            "connectivity_status": "connected",
            "broker_status": "ok",
            "queue_lag_ms": 7,
            "event_delivery_lag_ms": 12,
            "health_summary": {
                "runtime": "ok",
                "telemetry": "ok",
                "broker": "ok",
            },
            "target": {"strategy_id": "strategy-http-001"},
        }

        resp = self.client.post("/api/v1/telemetry/heartbeats", json=heartbeat)
        self.assertEqual(resp.status_code, 202)
        accepted = resp.get_json()
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(accepted["runtime_id"], "lean-worker-1")
        self.assertEqual(accepted["runtime_binding_id"], _KNOWN_BINDING_ID)
        self.assertEqual(accepted["heartbeat_status"]["status"], "connected")

        status_resp = self.client.get("/api/v1/telemetry/runtime/lean-worker-1/heartbeat")
        self.assertEqual(status_resp.status_code, 200)
        status = status_resp.get_json()
        self.assertEqual(status["runtime_id"], "lean-worker-1")
        self.assertEqual(status["runtime_binding_id"], _KNOWN_BINDING_ID)
        self.assertEqual(status["last_heartbeat_at"], "2026-04-15T12:00:05Z")
        self.assertEqual(status["deployment_mode"], "paper")
        self.assertEqual(status["status"], "connected")
        self.assertEqual(status["broker_status"], "ok")
        self.assertEqual(status["queue_lag_ms"], 7)
        self.assertEqual(status["event_delivery_lag_ms"], 12)

    def test_runtime_heartbeat_canary_execution_mode_remains_canary(self):
        binding = types.SimpleNamespace(
            binding_id="canary-binding-001",
            runtime_id="lean-worker-canary",
            capital_pool_id="pool-canary",
            artifact_id="artifact-canary",
            artifact_version="1.0.0",
            plan_id="plan-canary",
            persona_capital_binding_id="pcb-canary",
            deployment_mode="canary",
            execution_mode="canary",
        )
        event = build_telemetry_event_from_runtime_heartbeat(
            {
                "runtime_id": "lean-worker-canary",
                "runtime_binding_id": "canary-binding-001",
                "capital_pool_id": "pool-canary",
                "artifact_id": "artifact-canary",
                "deployment_mode": "canary",
                "heartbeat_time": "2026-04-15T12:00:06Z",
                "connectivity_status": "connected",
                "broker_status": "ok",
                "target": {"strategy_id": "strategy-canary"},
            },
            binding=binding,
        )

        self.assertEqual(event["execution_mode"], "canary")
        self.assertEqual(event["deployment_stage"], "canary")

    def test_runtime_heartbeat_endpoint_rejects_unknown_binding(self):
        heartbeat = {
            "runtime_id": "lean-worker-1",
            "runtime_binding_id": "missing-binding-001",
            "capital_pool_id": "pool-alpha",
            "artifact_id": "artifact-123",
            "deployment_mode": "paper",
            "heartbeat_time": "2026-04-15T12:00:10Z",
            "connectivity_status": "connected",
            "broker_status": "ok",
            "health_summary": {},
        }

        resp = self.client.post("/api/v1/telemetry/heartbeats", json=heartbeat)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["error"]["code"], "BINDING_NOT_FOUND")

    # --- ingest: binding-invalid rejection through HTTP surface ---

    def test_unknown_binding_rejected_400(self):
        """Events with a binding_id not in the binding_store must be rejected
        with HTTP 400 through the Flask surface, not just via injected unit-test stubs."""
        resp = self.client.post(
            "/api/telemetry/ingest",
            json=_make_event(binding_id="nonexistent-binding-xyz", event_id="route-bad-001"),
        )
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data["status"], "rejected")

    # --- ingest: malformed body ---

    def test_non_object_body_returns_400(self):
        resp = self.client.post(
            "/api/telemetry/ingest",
            data=b'"just-a-string"',
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

    # --- lineage: runtime binding projection ---

    def test_runtime_binding_projection_returns_200(self):
        resp = self.client.get(
            f"/api/telemetry/lineage/runtime-bindings/{_KNOWN_BINDING_ID}/projection"
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["target_type"], "runtime_binding")
        self.assertEqual(data["target_id"], _KNOWN_BINDING_ID)
        self.assertIs(data["derived_only"], True)
        self.assertEqual(data["binding_status"], "active")

    def test_telemetry_event_trace_returns_200(self):
        resp = self.client.get("/api/telemetry/lineage/events/evt-lineage-001/trace")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["target_type"], "telemetry_event")
        self.assertEqual(data["target_id"], "evt-lineage-001")
        self.assertEqual(data["event_type"], "pnl_snapshot")
        self.assertIn("trace-http-001", data["refs"]["trace_ids"])
        self.assertIn("strategy-http-001", data["refs"]["strategy_ids"])
        self.assertIn("registry-http-001", data["refs"]["registry_ids"])

    def test_source_runtime_telemetry_trace_returns_200(self):
        resp = self.client.get(
            "/api/telemetry/lineage/traces/trace-http-001/source-runtime-telemetry"
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["target_type"], "trace")
        self.assertEqual(data["target_id"], "trace-http-001")
        self.assertIs(data["derived_only"], True)
        self.assertEqual(data["missing_edges"], [])
        self.assertEqual(data["refs"]["source_record_ids"], ["source-http-001"])
        self.assertEqual(data["refs"]["experiment_run_ids"], ["run-http-001"])
        self.assertEqual(data["refs"]["approval_decision_ids"], ["approval-http-001"])
        self.assertEqual(data["refs"]["broker_order_event_ids"], ["boe-http-001"])
        self.assertEqual(data["refs"]["evolution_decision_ids"], ["evo-http-001"])

    def test_all_lineage_routes_are_tenant_scoped_and_hide_legacy_records(self):
        urls = (
            f"/api/telemetry/lineage/runtime-bindings/{_KNOWN_BINDING_ID}/projection",
            "/api/telemetry/lineage/capital-pools/pool-alpha/projection",
            "/api/telemetry/lineage/events/evt-lineage-001/trace",
            "/api/telemetry/lineage/traces/trace-http-001/source-runtime-telemetry",
            "/api/telemetry/lineage/plans/plan-456/forensic-trace",
        )

        for url in urls:
            with self.subTest(url=url, tenant="tenant-alpha"):
                self.assertEqual(self.client.get(url).status_code, 200)

        with patch.dict(
            os.environ,
            {"PANTHEON_TELEMETRY_ALLOWED_TENANTS": "tenant-alpha,tenant-beta"},
        ):
            for url in urls:
                with self.subTest(url=url, tenant="tenant-beta"):
                    hidden = self.client.get(
                        url,
                        headers={"X-Tenant-Id": "tenant-beta"},
                    )
                    self.assertEqual(hidden.status_code, 404)
                    self.assertEqual(
                        hidden.get_json()["error"]["code"],
                        "LINEAGE_TARGET_NOT_FOUND",
                    )

        legacy_corpus = copy.deepcopy(_LINEAGE_CORPUS)
        for records in legacy_corpus["node_sets"].values():
            for record in records:
                record.pop("tenant_id", None)
        legacy_service = LineageReadService()
        legacy_service.load_corpus(legacy_corpus)
        current_service = _main._lineage_svc
        try:
            _main._lineage_svc = legacy_service
            for url in urls:
                with self.subTest(url=url, tenant="legacy-unscoped"):
                    hidden = self.client.get(url)
                    self.assertEqual(hidden.status_code, 404)
        finally:
            _main._lineage_svc = current_service

    def test_missing_lineage_target_returns_404(self):
        resp = self.client.get("/api/telemetry/lineage/events/evt-does-not-exist/trace")
        self.assertEqual(resp.status_code, 404)
        data = resp.get_json()
        self.assertEqual(data["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

    def test_missing_source_runtime_trace_returns_404(self):
        resp = self.client.get(
            "/api/telemetry/lineage/traces/trace-does-not-exist/source-runtime-telemetry"
        )
        self.assertEqual(resp.status_code, 404)
        data = resp.get_json()
        self.assertEqual(data["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

    def test_trade_episodes_list_and_get(self):
        opened_event = {
            "tenant_id": _TENANT_ID,
            "event_id": "00000000-0000-0000-0000-000000000003",
            "schema_version": "1.0",
            "event_type": "trade_episode.opened",
            "occurred_at": "2026-07-11T12:00:00Z",
            "ingested_at": "2026-07-11T12:00:05Z",
            "trace_id": "00000000-0000-0000-0000-000000000001",
            "trade_episode_id": "00000000-0000-0000-0000-000000000002",
            "persona_id": "persona-macro",
            "environment": "paper",
            "producer": "trade-journal-service",
            "sequence_number": 1,
            "payload": {
                "strategy_id": "strategy-quant-01",
                "instrument_id": "SPY",
                "side": "long",
                "thesis": "Fed meeting catalyst",
                "requested_quantity": 100.0,
            }
        }

        # Ingest the event via Flask
        resp = self.client.post("/api/telemetry/ingest", json=opened_event)
        self.assertEqual(resp.status_code, 202)

        # Verify it shows up in list
        resp_list = self.client.get("/api/telemetry/trade-episodes?persona_id=persona-macro")
        self.assertEqual(resp_list.status_code, 200)
        data = resp_list.get_json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["projections"][0]["trade_episode_id"], "00000000-0000-0000-0000-000000000002")

        # Verify it shows up in detail
        resp_detail = self.client.get("/api/telemetry/trade-episodes/00000000-0000-0000-0000-000000000002")
        self.assertEqual(resp_detail.status_code, 200)
        proj = resp_detail.get_json()
        self.assertEqual(proj["status"], "open")
        self.assertEqual(proj["instrument_id"], "SPY")

    def test_startup_serves_stored_ledger_book_and_never_rebuilds_from_episode_fills(self):
        import json
        import tempfile
        from pathlib import Path

        hosted_cases = [
            {
                "runtime_id": "rt-535a82a3",
                "binding_id": "rb-a1c3ada3d5894d57bc2e012f337753be",
                "symbol": "2330.TWSE",
                "fills": [
                    (1, -1.0, 2370.0),
                    (2, -1.0, 2330.0),
                    (3, -1.0, 2295.0),
                    (4, -1.0, 2260.0),
                    (5, -1.0, 2240.0),
                ],
                "mark": 2240.0,
                "qty": -5.0,
                "expected_avg": 2299.0,
                "expected_unrealized": 295.0,
                "expected_realized": 0.0,
            },
            {
                "runtime_id": "rt-8b0d8649",
                "binding_id": "rb-fd733d7c192f45898bbe0e90c8555878",
                "symbol": "0050.TWSE",
                "fills": [
                    (1, -1.0, 104.95),
                    (2, -1.0, 104.1),
                    (3, -1.0, 100.6),
                    (4, -1.0, 99.85),
                    (5, -1.0, 97.15),
                ],
                "mark": 97.15,
                "qty": -5.0,
                "expected_avg": 101.33,
                "expected_unrealized": 20.9,
                "expected_realized": 0.0,
            },
            {
                "runtime_id": "rt-c98e4223",
                "binding_id": "rb-eda9b9a3379d4fb5a09f0e8432c84f20",
                "symbol": "2317.TWSE",
                "fills": [
                    (1, -1.0, 245.5),
                    (2, 1.0, 251.0),
                    (3, -1.0, 245.5),
                    (4, -1.0, 240.0),
                    (5, -1.0, 235.0),
                ],
                "mark": 235.0,
                "qty": -3.0,
                "expected_avg": 240.166667,
                "book_avg": 720.5 / 3.0,
                "expected_unrealized": 15.5,
                "expected_realized": -5.5,
            },
            {
                "runtime_id": "rt-342d76ff",
                "binding_id": "rb-73cafebb37064f039751a7a64d0cf04c",
                "symbol": "2330.TW",
                "fills": [
                    (1, -1.0, 2240.0),
                ],
                "mark": 2240.0,
                "qty": -1.0,
                "expected_avg": 2240.0,
                "expected_unrealized": 0.0,
                "expected_realized": 0.0,
            },
        ]

        summaries_payload = {}
        episode_events_payload = {}
        for case in hosted_cases:
            rt_id = case["runtime_id"]
            b_id = case["binding_id"]
            sym = case["symbol"]
            base_sym = sym.split(".", 1)[0]
            summaries_payload[json.dumps([_TENANT_ID, rt_id], separators=(",", ":"))] = {
                "id": rt_id,
                "runtime_id": rt_id,
                "tenant_id": _TENANT_ID,
                "binding_id": b_id,
                "runtime_binding_id": b_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "state": "active",
                "last_event_at": "2026-11-05T02:00:00Z",
                "_binding_latest_event_at": "2026-11-05T02:00:00Z",
                "ledger_fill_count": len(case["fills"]),
                "executed_trade_count": len(case["fills"]),
                "_currency_by_symbol": {sym: "TWD"},
                "_broker_by_symbol": {sym: "tw-paper-sim"},
                # State a previous release wrote: dropped on load, never read again.
                "_positions_by_symbol": {sym: case["qty"] * 100.0},
                "_cost_by_symbol": {sym: {"average_price": 1.0, "realized_pnl": 999.0, "costs": 0.0}},
                "ledger_book": {
                    "revision": 12, "event_time": "2026-11-05T02:00:00Z", "binding_id": b_id,
                    "paper_account": None, "refusal": None,
                    "account_facts": {
                        "initial_cash": 1_000_000.0, "cash": 900_000.0, "fill_count": len(case["fills"]),
                        "ledger_revision": 12, "realized_pnl": case["expected_realized"], "total_costs": 0.0,
                        "binding_lineage": [b_id], "turnover_by_session": {"2026-11-05": 1.0},
                        "positions": [{
                            "instrument_id": f"eq:{base_sym}", "symbol": sym, "normalised_underlying": base_sym,
                            "kind": "cash_share", "contract": None, "contract_month": None, "multiplier": 1.0,
                            "quantity": case["qty"], "average_entry_price": case.get("book_avg", case["expected_avg"]), "costs": 0.0,
                            "realized_pnl": case["expected_realized"], "status": "open",
                            "opened_session": "2026-11-05", "last_fill_session": "2026-11-05"}],
                    },
                },
                "_marks_by_symbol": {
                    sym: {
                        "as_of": "2026-11-04T00:00:00Z",
                        "observed_at": "2026-11-04T06:00:00Z",
                        "lineage": {
                            "source_ids": [f"tw-official:tw_price_daily:TWSE:{base_sym}:test"],
                            "connector_ids": ["tw-twse-tpex-official-market"],
                        },
                        "binding_id": b_id,
                        "price": case["mark"],
                        "source_ref": f"source-ingest://snapshots/mss-{rt_id}",
                    }
                },
                "positions": [
                    {
                        "symbol": sym,
                        "quantity": case["qty"],
                        "mark_price": case["mark"],
                        "mark_as_of": "2026-11-04T00:00:00Z",
                        "mark_source_ref": f"source-ingest://snapshots/mss-{rt_id}",
                        "market_value": round(case["qty"] * case["mark"], 6),
                    }
                ],
                "position_count": 1,
            }
            ep_id = f"ep-{rt_id}"
            episode_events_payload[ep_id] = [
                {
                    "event_id": f"evt-{rt_id}-fill-{lfc}",
                    "event_type": "paper_fill_simulated",
                    "created_at": f"2026-11-05T01:00:0{lfc}Z",
                    "tenant_id": _TENANT_ID,
                    "runtime_id": rt_id,
                    "binding_id": b_id,
                    "trade_episode_id": ep_id,
                    "metrics": {
                        "fill_quantity": qty,
                        "fill_price": price,
                        "action": "BUY" if qty > 0 else "SELL",
                        "submitted_to_broker": True,
                    },
                    "metadata": {
                        "symbol": sym,
                        "currency": "TWD",
                        "broker": "tw-paper-sim",
                        "ledger_fill_count": lfc,
                    },
                }
                for lfc, qty, price in case["fills"]
            ]

        # Also add a gapped runtime (ledger_fill_count=3, only fills 1 and 3 retained)
        summaries_payload[json.dumps([_TENANT_ID, "rt-gap-startup"], separators=(",", ":"))] = {
            "id": "rt-gap-startup",
            "runtime_id": "rt-gap-startup",
            "tenant_id": _TENANT_ID,
            "binding_id": "rb-gap-startup",
            "runtime_binding_id": "rb-gap-startup",
            "deployment_stage": "paper",
            "environment": "paper",
            "state": "active",
            "last_event_at": "2026-11-05T05:30:00Z",
            "_binding_latest_event_at": "2026-11-05T05:30:00Z",
            "ledger_fill_count": 3,
            "executed_trade_count": 3,
            "_currency_by_symbol": {"2330.TWSE": "TWD"},
            "_broker_by_symbol": {"2330.TWSE": "tw-paper-sim"},
            "_positions_by_symbol": {"2330.TWSE": -2.0},
            "_marks_by_symbol": {
                "2330.TWSE": {
                    "as_of": "2026-11-05T05:30:00Z",
                    "binding_id": "rb-gap-startup",
                    "price": 2240.0,
                    "source_ref": "source-ingest://snapshots/mss-gap",
                }
            },
            "positions": [{"symbol": "2330.TWSE", "quantity": -2.0}],
            "position_count": 1,
        }
        episode_events_payload["ep-gap-startup"] = [
            {
                "event_id": f"evt-gap-fill-{lfc}",
                "event_type": "paper_fill_simulated",
                "created_at": f"2026-11-05T01:00:0{lfc}Z",
                "tenant_id": _TENANT_ID,
                "runtime_id": "rt-gap-startup",
                "binding_id": "rb-gap-startup",
                "trade_episode_id": "ep-gap-startup",
                "metrics": {"fill_quantity": -1.0, "fill_price": 2300.0},
                "metadata": {
                    "symbol": "2330.TWSE",
                    "currency": "TWD",
                    "broker": "tw-paper-sim",
                    "ledger_fill_count": lfc,
                },
            }
            for lfc in (1, 3)
        ]

        with tempfile.TemporaryDirectory() as tmp_dir:
            summary_file = Path(tmp_dir) / "runtime_summaries.json"
            ep_proj_file = Path(tmp_dir) / "trade_episode_projections.json"
            ep_events_file = Path(tmp_dir) / "trade_episode_events.json"
            summary_file.write_text(json.dumps(summaries_payload), encoding="utf-8")
            ep_proj_file.write_text("{}", encoding="utf-8")
            ep_events_file.write_text(json.dumps(episode_events_payload), encoding="utf-8")

            env_overrides = {
                "TELEMETRY_STORAGE_DIR": tmp_dir,
                "TELEMETRY_RUNTIME_SUMMARY_STORE": str(summary_file),
                "TELEMETRY_TRADE_EPISODE_PROJECTION_STORE": str(ep_proj_file),
                "TELEMETRY_TRADE_EPISODE_EVENTS_STORE": str(ep_events_file),
                "TELEMETRY_BUFFER_BACKEND": "memory",
            }
            orig_svc = _main._svc
            try:
                with patch.dict(os.environ, env_overrides):
                    built_svc = _main._build_service()
                    _main._svc = built_svc

                    for case in hosted_cases:
                        resp = self.client.get(
                            f"/api/telemetry/runtime-summaries/{case['runtime_id']}"
                        )
                        self.assertEqual(resp.status_code, 200)
                        body = resp.get_json()
                        self.assertEqual(body["positions_source"], "ledger_book")
                        self.assertEqual(body["executed_trade_count"], len(case["fills"]))
                        row = body["positions"][0]
                        self.assertEqual(row["quantity"], case["qty"])
                        self.assertEqual(row["average_price"], case["expected_avg"])
                        self.assertEqual(row["unrealized_pnl"], case["expected_unrealized"])
                        self.assertEqual(row["realized_pnl"], case["expected_realized"])
                        self.assertEqual(row["currency"], "TWD")
                        self.assertEqual(row["broker_id"], "tw-paper-sim")

                    gap_resp = self.client.get("/api/telemetry/runtime-summaries/rt-gap-startup")
                    self.assertEqual(gap_resp.status_code, 200)
                    gap = gap_resp.get_json()
                    # No stored book: the episode fills are not folded into positions, cost or cash.
                    self.assertEqual(gap["positions_source"], "ledger_book_unavailable")
                    self.assertEqual(gap["positions_status"], "unavailable")
                    self.assertEqual(gap["positions_unavailable_reason"], "ledger_book_missing")
                    self.assertEqual(gap["positions"], [])
                    self.assertIsNone(gap["position_count"])
                    self.assertNotIn("ledger_cash", gap)
                    self.assertEqual(gap["executed_trade_count"], 3)

                    # Second start changes nothing
                    after_first = summary_file.read_text(encoding="utf-8")
                    _main._build_service()
                    self.assertEqual(summary_file.read_text(encoding="utf-8"), after_first)
            finally:
                _main._svc = orig_svc


class TestTelemetryFuturesEpisodeStartupBackfill(unittest.TestCase):
    """PAPER-FUTURES-FILL-EPISODE-20261110 with the hosted rt-3b65a843 shape."""

    RUNTIME = "rt-3b65a843"
    BINDING = "rb-3516fc86e6f84649a499fc89f3c562b3"
    JOURNEY = "tj_2c054286-acd5-5444-80bc-d0d922962bd0"
    INST = "ssf:SRF:202611"

    def _journey_events(self, journey, base_ts, fill_event_id, lfc, post_qty, fill_qty):
        types_ = [
            "risk_evaluation",
            "order_submitted",
            "order_accepted",
            "paper_fill_simulated",
            "position_snapshot",
        ]
        out = []
        for seq, et in enumerate(types_, start=1):
            meta = {
                "symbol": "0050.TW",
                "instrument_id": self.INST,
                "kind": "stock_future",
                "contract_month": "202611",
                "multiplier": 2000.0,
            }
            if et == "paper_fill_simulated":
                meta.update(
                    {
                        "ledger_fill_count": lfc,
                        "position_quantity": post_qty,
                        "ledger_committed": True,
                    }
                )
            out.append(
                {
                    "event_id": fill_event_id if et == "paper_fill_simulated" else f"{journey}-{seq}",
                    "event_type": et,
                    "created_at": f"{base_ts}",
                    "tenant_id": _TENANT_ID,
                    "runtime_id": self.RUNTIME,
                    "binding_id": self.BINDING,
                    "journey_id": journey,
                    "sequence_no": seq,
                    "ingested_seq": seq,
                    "metrics": {"fill_quantity": fill_qty, "fill_price": 97.1},
                    "metadata": meta,
                }
            )
        return out

    def test_startup_backfill_projects_missing_stock_future_episode(self):
        import json
        import tempfile
        import uuid
        from pathlib import Path

        summary = {
            "id": self.RUNTIME,
            "runtime_id": self.RUNTIME,
            "tenant_id": _TENANT_ID,
            "binding_id": self.BINDING,
            "runtime_binding_id": self.BINDING,
            "deployment_stage": "paper",
            "environment": "paper",
            "state": "active",
            "last_event_at": "2026-11-10T07:01:46Z",
            "ledger_fill_count": 1,
            "executed_trade_count": 1,
        }
        events_db = self._journey_events(
            self.JOURNEY, "2026-11-10T07:01:46Z",
            "8b86a000-146f-469f-82ee-59313f2a9952", 1, 2.0, 2.0,
        )
        calls = []

        def fake_binding_events(binding_id, tenant_id=None, limit=50):
            calls.append((binding_id, tenant_id, limit))
            # real reader returns newest first and may include foreign runtimes
            foreign = dict(events_db[0], event_id="foreign", runtime_id="rt-other")
            return list(reversed(events_db)) + [foreign]

        expected_ep = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"pantheon:trade-episode:{self.BINDING}:{self.INST}:{self.JOURNEY}",
            )
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            summary_file = Path(tmp_dir) / "runtime_summaries.json"
            proj_file = Path(tmp_dir) / "trade_episode_projections.json"
            ev_file = Path(tmp_dir) / "trade_episode_events.json"
            summary_file.write_text(
                json.dumps({json.dumps([_TENANT_ID, self.RUNTIME], separators=(",", ":")): summary}),
                encoding="utf-8",
            )
            proj_file.write_text("{}", encoding="utf-8")
            ev_file.write_text("{}", encoding="utf-8")
            env = {
                "TELEMETRY_STORAGE_DIR": tmp_dir,
                "TELEMETRY_RUNTIME_SUMMARY_STORE": str(summary_file),
                "TELEMETRY_TRADE_EPISODE_PROJECTION_STORE": str(proj_file),
                "TELEMETRY_TRADE_EPISODE_EVENTS_STORE": str(ev_file),
                "TELEMETRY_BUFFER_BACKEND": "memory",
                "TELEMETRY_DB_DSN": "postgresql://unused/unused",
            }
            with patch.dict(os.environ, env), patch.object(
                _main, "build_postgres_write_fn", return_value=None
            ), patch.object(
                _main,
                "build_postgres_event_reader",
                return_value=(lambda *a, **k: None, fake_binding_events),
            ):
                _main._build_service()
            # One canonical binding-history read: the episode backfill. There is no open-position cost
            # backfill any more: positions and cost come only from the runtime's published ledger book.
            self.assertEqual(calls, [(self.BINDING, _TENANT_ID, 100)])
            stored = json.loads(ev_file.read_text(encoding="utf-8"))
            self.assertEqual(list(stored), [expected_ep])
            self.assertEqual(len(stored[expected_ep]), 5)
            self.assertNotIn("foreign", [e["event_id"] for e in stored[expected_ep]])
            projections = json.loads(proj_file.read_text(encoding="utf-8"))
            self.assertIn(expected_ep, projections)

            # restart is idempotent
            with patch.dict(os.environ, env), patch.object(
                _main, "build_postgres_write_fn", return_value=None
            ), patch.object(
                _main,
                "build_postgres_event_reader",
                return_value=(lambda *a, **k: None, fake_binding_events),
            ):
                _main._build_service()
            self.assertEqual(
                len(json.loads(ev_file.read_text(encoding="utf-8"))[expected_ep]), 5
            )

    def test_scale_in_close_and_reversal_get_deterministic_episode_ids(self):
        import uuid

        store_events = {}

        class _Store:
            def retained_paper_fill_events(self, **_kw):
                return []

            def project_event(self, ev):
                store_events.setdefault(ev["metadata"]["trade_episode_id"], []).append(ev)
                return {}

        journeys = []
        specs = [
            ("tj-a", "2026-11-10T07:00:00Z", "f-a", 1, 2.0, 2.0),
            ("tj-b", "2026-11-10T07:10:00Z", "f-b", 2, 3.0, 1.0),
            ("tj-c", "2026-11-10T07:20:00Z", "f-c", 3, -2.0, -5.0),
            ("tj-d", "2026-11-10T07:30:00Z", "f-d", 4, 0.0, 2.0),
        ]
        for spec in specs:
            journeys.extend(self._journey_events(*spec))
        summary = {
            "runtime_id": self.RUNTIME, "tenant_id": _TENANT_ID,
            "binding_id": self.BINDING, "state": "active", "ledger_fill_count": 4,
        }
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            store = RuntimeSummaryProjectionStore(str(Path(tmp) / "s.json"))
            store._summaries = {"k": summary}
            n = store.backfill_missing_trade_episodes(
                _Store(), lambda b, tenant_id=None, limit=50: list(reversed(journeys))
            )
        self.assertEqual(n, 20)

        def ep(j):
            return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pantheon:trade-episode:{self.BINDING}:{self.INST}:{j}"))

        self.assertEqual(set(store_events), {ep("tj-a"), ep("tj-c")})
        self.assertEqual(len(store_events[ep("tj-a")]), 10)  # entry + scale-in
        self.assertEqual(len(store_events[ep("tj-c")]), 10)  # reversal-open + close
        rev_fill = [e for e in store_events[ep("tj-c")] if e["event_id"] == "f-c"][0]
        self.assertEqual(rev_fill["metadata"]["reversal"]["closed_episode_id"], ep("tj-a"))

    def test_retained_fills_skip_backfill(self):
        class _Store:
            def retained_paper_fill_events(self, **_kw):
                return [{"event_id": "x"}]

            def project_event(self, ev):
                raise AssertionError("must not project")

        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            store = RuntimeSummaryProjectionStore(str(Path(tmp) / "s.json"))
            store._summaries = {"k": {
                "runtime_id": self.RUNTIME, "tenant_id": _TENANT_ID,
                "binding_id": self.BINDING, "state": "active", "ledger_fill_count": 1,
            }}

            def reader(*_a, **_k):
                raise AssertionError("reader must not be called")

            self.assertEqual(store.backfill_missing_trade_episodes(_Store(), reader), 0)


class TestTelemetryDurableLineageReadRestart(unittest.TestCase):
    def test_complete_paper_account_snapshot_pages_and_detects_terminal_gap(self):
        import asyncpg
        import json
        from datetime import datetime, timedelta, timezone
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader
        bindings = PaperAccountCarryTest.bindings()
        # Isolate from every other integration fixture's tenant and binding ids.
        for index, binding in enumerate(bindings):
            binding.update(tenant_id=self._TENANT, runtime_id='account-replay-runtime',
                           capital_pool_id='account-replay-pool', binding_id=f'account-replay-{index}')
        bindings[1]['metadata']['replacement_parent_binding_id'] = bindings[0]['binding_id']
        rows = []
        for i in range(126):
            bid = bindings[0 if i < 125 else 1]['binding_id']
            event = PaperAccountCarryTest.fill(f'account-replay-fill-{i:03}', bid, i + 1 if i < 125 else 1, 1, 100, 1)
            event.update(tenant_id=self._TENANT, runtime_id='account-replay-runtime', capital_pool_id='account-replay-pool',
                         created_at=(datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(seconds=i)).isoformat())
            event['metadata']['ledger_initial_cash'] = 100000
            rows.append(event)
        checkpoint = dict(rows[0], event_id='account-replay-checkpoint', event_type='pnl_snapshot',
                          metrics={'initial_cash': 100000, 'fill_count': 125})
        async def insert(events):
            connection = await asyncpg.connect(self.dsn)
            try:
                for event in events:
                    await connection.execute(
                        'INSERT INTO telemetry_events(event_id,event_type,created_at,payload) VALUES($1,$2,$3,$4::jsonb) '
                        'ON CONFLICT(event_id) DO UPDATE SET payload=EXCLUDED.payload',
                        event['event_id'], event['event_type'], datetime.fromisoformat(event['created_at']), json.dumps(event))
            finally:
                await connection.close()
        asyncio.run(insert(rows + [checkpoint]))
        _, source = build_postgres_event_reader(self.dsn)
        reader = CanonicalFillHistoryReader(None, source)
        history = reader.complete_paper_account_history(bindings[-1], bindings)
        self.assertTrue(history['complete'], history)
        self.assertEqual(len(history['events']), 126)
        self.assertEqual(history['events'][125]['event_id'], 'account-replay-fill-125')
        checkpoint['metrics']['fill_count'] = 126
        asyncio.run(insert([checkpoint]))
        history = reader.complete_paper_account_history(bindings[-1], bindings)
        self.assertEqual(history, {'complete': False, 'reason': 'paper_account_committed_fill_history_gap'})
    def test_account_cursor_uses_indexes_at_hosted_fill_scale(self):
        """240k unrelated rows, default planner, real cursor and EXPLAIN BUFFERS."""
        from pathlib import Path
        import asyncpg
        import json
        import time
        import uuid
        from unittest.mock import patch
        table = 'account_scale_' + uuid.uuid4().hex[:10]
        queries, batches = [], []
        original_cursor = asyncpg.Connection.cursor
        original_fetch = asyncpg.cursor.Cursor.fetch

        def cursor(connection, query, *args, **kwargs):
            queries.append((query, args))
            return original_cursor(connection, query, *args, **kwargs)

        async def fetch(cursor, *args, **kwargs):
            started = time.monotonic()
            records = await original_fetch(cursor, *args, **kwargs)
            batches.append({'rows': len(records), 'seconds': time.monotonic() - started})
            return records

        async def setup():
            conn = await asyncpg.connect(self.dsn)
            try:
                await conn.execute(f"CREATE TABLE {table} (LIKE telemetry_events INCLUDING DEFAULTS)")
                await conn.execute(f"""
                    INSERT INTO {table} (event_id, event_type, created_at, payload)
                    SELECT 'noise-' || i, CASE WHEN i <= 120000 THEN 'paper_fill_simulated' ELSE 'pnl_snapshot' END,
                           now(), jsonb_build_object('event_id', 'noise-' || i, 'tenant_id', 'scale-tenant',
                           'binding_id', 'unrelated-' || (i % 4000),
                           'runtime_binding_id', 'unrelated-' || (i % 4000),
                           'metadata', jsonb_build_object('binding_id', 'unrelated-' || (i % 4000)))
                    FROM generate_series(1, 240000) i;
                    CREATE INDEX {table}_binding ON {table} ((payload->>'binding_id'), created_at DESC, ingested_seq DESC);
                    CREATE INDEX {table}_payload ON {table} USING gin(payload);
                    CREATE INDEX {table}_type ON {table}(event_type);
                """)
                # Alias-only and conflicting rows must remain visible for strict
                # identity validation; redundant aliases must not duplicate fills.
                for i in range(126):
                    payload = {'event_id': f'scale-{i:03}', 'tenant_id': 'scale-tenant',
                               'binding_id': 'old' if i < 125 else 'new'}
                    if i < 3:
                        payload['runtime_binding_id'] = payload['binding_id']
                        payload['metadata'] = {'binding_id': payload['binding_id']}
                    if i == 3:
                        payload.pop('binding_id')
                        payload['runtime_binding_id'] = 'old'
                    if i == 4:
                        payload.pop('binding_id')
                        payload['metadata'] = {'binding_id': 'old'}
                    if i == 5:
                        payload.update(binding_id='foreign', runtime_binding_id='old')
                    await conn.execute(f"INSERT INTO {table}(event_id,event_type,created_at,payload) "
                                       "VALUES($1,'paper_fill_simulated',now(),$2::jsonb)",
                                       payload['event_id'], json.dumps(payload))
                await conn.execute(f'ANALYZE {table}')
            finally:
                await conn.close()

        async def explain(query, args):
            conn = await asyncpg.connect(self.dsn)
            try:
                async with conn.transaction(readonly=True):
                    return json.loads(await conn.fetchval(
                        'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + query, *args, timeout=5.0))[0]
            finally:
                await conn.close()

        async def cleanup():
            conn = await asyncpg.connect(self.dsn)
            try:
                await conn.execute(f'DROP TABLE IF EXISTS {table}')
            finally:
                await conn.close()

        try:
            asyncio.run(setup())
            _, source = build_postgres_event_reader(self.dsn, table=table)
            with patch.object(asyncpg.Connection, 'cursor', cursor), patch.object(asyncpg.cursor.Cursor, 'fetch', fetch):
                history = source.paper_account_snapshot(['old', 'new', 'third'], 'scale-tenant')
                empty = source.paper_account_snapshot(['no-history'], 'scale-tenant')
            self.assertTrue(history['complete'], history)
            self.assertEqual(len(history['events']), 126)
            self.assertEqual(len({e['event_id'] for e in history['events']}), 126)
            self.assertEqual([e['event_id'] for e in history['events']], [f'scale-{i:03}' for i in range(126)])
            self.assertEqual(empty, {'complete': True, 'events': []})
            self.assertEqual(len(queries), 2)  # one execution per account, no OFFSET reruns
            plans = [asyncio.run(explain(*query)) for query in queries]
            for plan in plans:
                encoded = json.dumps(plan)
                self.assertIn(table + '_binding', encoded)
                self.assertIn(table + '_payload', encoded)
                self.assertNotIn('"Node Type": "Seq Scan"', encoded)
                self.assertLess(plan['Execution Time'], 1000)  # ample margin below 5s operation deadline
            self.assertTrue(all(batch['seconds'] < 1 for batch in batches), batches)
            report = {'rows': 240126, 'unrelated_fills': 120000, 'unrelated_anchors': 120000,
                      'batches': batches, 'plans': plans}
            output = os.getenv('PAPER_ACCOUNT_QUERY_EVIDENCE')
            if output:
                Path(output).write_text(json.dumps(report, indent=2) + '\n')
            print('account query scale evidence: ' + json.dumps({
                'batches': batches, 'explain_execution_ms': [plan['Execution Time'] for plan in plans]}))
        finally:
            asyncio.run(cleanup())

    """Reproduces and resolves the lineage read restart gap across telemetry restarts.

    Acceptance criteria:
    - Counterexample reproduction:
      - Event d39cabae-3276-4af1-a017-f4c171161ad4 (active binding rb-d16978f8faaa402090d9f8d3fb04936d)
      - Event 69fff59d-83c9-4cf6-b4a7-9deb5d0a5236 (paused binding rb-63be17dc01eb40b48b3302e218079b70)
    - Before wiring Postgres or with fresh in-memory service: 404 (LINEAGE_TARGET_NOT_FOUND).
    - After restart with Postgres event reader wired: 200 with resolved trace and projection.
    - Paused binding maintains read-only historical status 'paused'.
    - Unknown or foreign tenant target fails closed with 404.
    - Unavailable Postgres fails closed with 503 (LINEAGE_UNAVAILABLE / SERVICE_UNAVAILABLE).
    """

    _E1_ID = "d39cabae-3276-4af1-a017-f4c171161ad4"
    _E1_SECOND_ID = "d39cabae-3276-4af1-a017-f4c171161ad5"
    _E1_BINDING = "rb-d16978f8faaa402090d9f8d3fb04936d"
    _E2_ID = "69fff59d-83c9-4cf6-b4a7-9deb5d0a5236"
    _E2_BINDING = "rb-63be17dc01eb40b48b3302e218079b70"
    _E_UNVERIFIED_ID = "evt-monitor-negative-961-unverified"
    _E_UNVERIFIED_BINDING = "rb-monitor-negative-961-unverified"
    _TENANT = "tenant-dev"
    _FOREIGN_TENANT = "tenant-foreign"
    _container_name: str | None = None

    @classmethod
    def setUpClass(cls):
        cls._orig_auth_mode = os.environ.get("PANTHEON_TELEMETRY_AUTH_MODE")
        cls._orig_allowed_tenants = os.environ.get("PANTHEON_TELEMETRY_ALLOWED_TENANTS")
        cls._orig_svc = _main._svc
        cls._orig_lineage_svc = _main._lineage_svc

        os.environ["PANTHEON_TELEMETRY_AUTH_MODE"] = "permissive"
        os.environ["PANTHEON_TELEMETRY_ALLOWED_TENANTS"] = f"{cls._TENANT},{cls._FOREIGN_TENANT}"

        cls.dsn = cls._find_pg_dsn()
        if not cls.dsn:
            raise unittest.SkipTest("No owned disposable PostgreSQL available for durable lineage restart test")

        cls._init_db_events()
        cls.client = _main.app.test_client()

    @classmethod
    def tearDownClass(cls):
        if cls._orig_auth_mode is not None:
            os.environ["PANTHEON_TELEMETRY_AUTH_MODE"] = cls._orig_auth_mode
        else:
            os.environ.pop("PANTHEON_TELEMETRY_AUTH_MODE", None)

        if cls._orig_allowed_tenants is not None:
            os.environ["PANTHEON_TELEMETRY_ALLOWED_TENANTS"] = cls._orig_allowed_tenants
        else:
            os.environ.pop("PANTHEON_TELEMETRY_ALLOWED_TENANTS", None)

        _main._svc = cls._orig_svc
        _main._lineage_svc = cls._orig_lineage_svc

        if cls._container_name:
            import subprocess
            subprocess.run(["docker", "rm", "-f", "-v", cls._container_name], check=False, capture_output=True)

    @classmethod
    def _find_pg_dsn(cls) -> str | None:
        explicit = os.getenv("TELEMETRY_TEST_PG_DSN")
        if explicit:
            return explicit
        import shutil, socket, subprocess, time, uuid, asyncpg
        from scripts.disposable_container import label_args
        if shutil.which("docker") is None:
            return None
        probe = subprocess.run(["docker", "info"], check=False, capture_output=True, text=True)
        if probe.returncode != 0:
            return None
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        cls._container_name = f"pantheon-lineage-qa-{uuid.uuid4().hex[:10]}"
        started = subprocess.run(
            [
                "docker", "run", "--rm", "-d", *label_args("pantheon-lineage-qa"),
                "--name", cls._container_name,
                "-e", "POSTGRES_PASSWORD=postgres",
                "-p", f"127.0.0.1:{port}:5432",
                "postgres:16-alpine",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if started.returncode != 0:
            return None
        dsn = f"postgresql://postgres:postgres@127.0.0.1:{port}/postgres"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                async def _probe():
                    conn = await asyncpg.connect(dsn, timeout=1.0)
                    await conn.close()
                asyncio.run(_probe())
                return dsn
            except Exception:
                time.sleep(0.3)
        return None

    @classmethod
    def _init_db_events(cls):
        import asyncpg
        import datetime
        import json

        async def _setup():
            conn = await asyncpg.connect(cls.dsn)
            await conn.execute('''
                CREATE TABLE IF NOT EXISTS telemetry_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    payload JSONB NOT NULL,
                    ingested_seq BIGSERIAL,
                    ingested_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_telemetry_events_ingested_seq ON telemetry_events USING btree (ingested_seq);
                CREATE INDEX IF NOT EXISTS idx_telemetry_events_ingested_at ON telemetry_events USING btree (ingested_at DESC);
                CREATE INDEX IF NOT EXISTS idx_telemetry_events_event_type_ingested_seq ON telemetry_events USING btree (event_type, ingested_seq);
                CREATE INDEX IF NOT EXISTS idx_telemetry_events_created_at ON telemetry_events USING btree (created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_telemetry_events_event_type ON telemetry_events USING btree (event_type);
                CREATE INDEX IF NOT EXISTS idx_telemetry_events_binding_id ON telemetry_events USING btree (((payload ->> 'binding_id'::text)));
                CREATE INDEX IF NOT EXISTS idx_telemetry_events_runtime_id ON telemetry_events USING btree (((payload ->> 'runtime_id'::text)));
                CREATE INDEX IF NOT EXISTS idx_telemetry_events_deployment_stage ON telemetry_events USING btree (((payload ->> 'deployment_stage'::text)));
                CREATE INDEX IF NOT EXISTS idx_telemetry_events_payload_gin ON telemetry_events USING gin (payload);
            ''')
            ev1 = {
                "event_id": cls._E1_ID,
                "event_type": "heartbeat",
                "created_at": "2026-10-10T13:36:04Z",
                "tenant_id": cls._TENANT,
                "binding_id": cls._E1_BINDING,
                "runtime_id": "rt-3739472a",
                "artifact_id": "artifact-persona-paper-0a906806ac32538fc7df",
                "artifact_version": "1.0.0",
                "capital_pool_id": "pool-persona-paper-0a906806ac32538fc7df",
                "plan_id": "plan-persona-paper-0a906806ac32538fc7df",
                "persona_capital_binding_id": "pcb-persona-paper-0a906806ac32538fc7df",
                "deployment_mode": "paper",
                "binding_status": "active",
            }
            ev2 = {
                "event_id": cls._E2_ID,
                "event_type": "heartbeat",
                "created_at": "2026-10-10T00:00:11Z",
                "tenant_id": cls._TENANT,
                "binding_id": cls._E2_BINDING,
                "runtime_id": "rt-04c8e486",
                "artifact_id": "artifact-persona-paper-c3f293d04cd3cb396e92",
                "artifact_version": "1.0.0",
                "capital_pool_id": "pool-persona-paper-c3f293d04cd3cb396e92",
                "plan_id": "plan-persona-paper-c3f293d04cd3cb396e92",
                "persona_capital_binding_id": "pcb-persona-paper-c3f293d04cd3cb396e92",
                "deployment_mode": "paper",
                "binding_status": "paused",
                "effective_at": "2026-10-07T22:17:32Z",
            }
            ev3_unverified = {
                "event_id": cls._E_UNVERIFIED_ID,
                "event_type": "heartbeat",
                "created_at": "2026-10-10T12:00:00Z",
                "tenant_id": cls._TENANT,
                "binding_id": cls._E_UNVERIFIED_BINDING,
                "runtime_id": "rt-unverified",
            }
            ev1_second = {
                "event_id": cls._E1_SECOND_ID,
                "event_type": "heartbeat",
                "created_at": "2026-10-10T14:00:00Z",
                "tenant_id": cls._TENANT,
                "binding_id": cls._E1_BINDING,
                "runtime_id": "rt-3739472a",
                "artifact_id": "artifact-persona-paper-0a906806ac32538fc7df",
                "artifact_version": "1.0.0",
                "capital_pool_id": "pool-persona-paper-0a906806ac32538fc7df",
                "plan_id": "plan-persona-paper-0a906806ac32538fc7df",
                "persona_capital_binding_id": "pcb-persona-paper-0a906806ac32538fc7df",
                "deployment_mode": "paper",
                "binding_status": "active",
            }
            for ev in [ev1, ev2, ev3_unverified, ev1_second]:
                dt = datetime.datetime.fromisoformat(ev["created_at"].replace("Z", "+00:00"))
                await conn.execute(f'''
                    INSERT INTO telemetry_events (event_id, event_type, created_at, payload)
                    VALUES ('{ev["event_id"]}', '{ev["event_type"]}', '{dt.isoformat()}', '{json.dumps(ev)}')
                    ON CONFLICT (event_id) DO UPDATE SET payload = EXCLUDED.payload
                ''')
            await conn.close()

        asyncio.run(_setup())


    def _auth_headers(self, tenant: str | None = None) -> dict[str, str]:
        return {
            "Authorization": "Bearer telemetry-test:operator",
            "X-Tenant-Id": tenant or self._TENANT,
        }

    def test_01_pre_restart_without_pg_reader_returns_404(self):
        """Before PG reader is wired or after memory-only cache flush, endpoints fail closed with 404."""
        _main._lineage_svc = LineageReadService()
        _main._svc = types.SimpleNamespace(get_accepted_event=lambda eid, tenant_id=None: None)

        headers = self._auth_headers()
        r_trace = self.client.get(f"/api/telemetry/lineage/events/{self._E1_ID}/trace", headers=headers)
        self.assertEqual(r_trace.status_code, 404)
        self.assertEqual(r_trace.get_json()["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

        r_proj = self.client.get(f"/api/telemetry/lineage/runtime-bindings/{self._E2_BINDING}/projection", headers=headers)
        self.assertEqual(r_proj.status_code, 404)
        self.assertEqual(r_proj.get_json()["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

        r_evt = self.client.get(f"/api/telemetry/events/{self._E1_ID}", headers=headers)
        self.assertEqual(r_evt.status_code, 404)
        self.assertEqual(r_evt.get_json()["error"]["code"], "TELEMETRY_EVENT_NOT_FOUND")

    def test_02_post_restart_with_pg_reader_resolves_event_trace_200(self):
        """After restart with PG reader wired, event trace resolves without re-ingest."""
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")
        _main._lineage_svc = LineageReadService(event_reader=fetch_ev, binding_events_reader=fetch_b)
        _main._svc = types.SimpleNamespace(
            get_accepted_event=lambda eid, tenant_id=None: fetch_ev(eid) if (not tenant_id or fetch_ev(eid).get("tenant_id") == tenant_id) else None
        )

        headers = self._auth_headers()
        resp = self.client.get(f"/api/telemetry/lineage/events/{self._E1_ID}/trace", headers=headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["target_id"], self._E1_ID)
        self.assertEqual(data["conflict_markers"], [])
        upstream_bindings = [node["id"] for node in data.get("upstream_chain", []) if node.get("type") == "runtime_binding"]
        self.assertIn(self._E1_BINDING, upstream_bindings)

    def test_03_post_restart_with_pg_reader_resolves_paused_binding_projection_200(self):
        """After restart with PG reader, paused binding projection resolves with status='paused'."""
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")
        _main._lineage_svc = LineageReadService(event_reader=fetch_ev, binding_events_reader=fetch_b)
        _main._svc = types.SimpleNamespace(
            get_accepted_event=lambda eid, tenant_id=None: fetch_ev(eid) if (not tenant_id or fetch_ev(eid).get("tenant_id") == tenant_id) else None
        )

        headers = self._auth_headers()
        resp = self.client.get(f"/api/telemetry/lineage/runtime-bindings/{self._E2_BINDING}/projection", headers=headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["target_id"], self._E2_BINDING)
        self.assertEqual(data["binding_status"], "paused")
        self.assertGreaterEqual(data.get("telemetry_event_count", 0), 1)
        downstream_events = [node["id"] for node in data.get("downstream_chain", []) if node.get("type") == "telemetry_event"]
        self.assertIn(self._E2_ID, downstream_events)

    def test_04_post_restart_with_pg_reader_resolves_accepted_event_200(self):
        """After restart with PG reader, accepted event route returns exact stored payload."""
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")
        _main._lineage_svc = LineageReadService(event_reader=fetch_ev, binding_events_reader=fetch_b)
        _main._svc = types.SimpleNamespace(
            get_accepted_event=lambda eid, tenant_id=None: fetch_ev(eid) if (not tenant_id or fetch_ev(eid).get("tenant_id") == tenant_id) else None
        )

        headers = self._auth_headers()
        resp = self.client.get(f"/api/telemetry/events/{self._E1_ID}", headers=headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["event_id"], self._E1_ID)
        self.assertEqual(data["binding_id"], self._E1_BINDING)
        self.assertEqual(data["tenant_id"], self._TENANT)

    def test_05_foreign_tenant_fails_closed_with_404(self):
        """Foreign tenant request cannot access stored event or binding and fails closed with 404."""
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")
        _main._lineage_svc = LineageReadService(event_reader=fetch_ev, binding_events_reader=fetch_b)
        _main._svc = types.SimpleNamespace(
            get_accepted_event=lambda eid, tenant_id=None: fetch_ev(eid) if (not tenant_id or fetch_ev(eid).get("tenant_id") == tenant_id) else None
        )

        foreign_headers = self._auth_headers(tenant=self._FOREIGN_TENANT)

        r_trace = self.client.get(f"/api/telemetry/lineage/events/{self._E1_ID}/trace", headers=foreign_headers)
        self.assertEqual(r_trace.status_code, 404)
        self.assertEqual(r_trace.get_json()["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

        r_proj = self.client.get(f"/api/telemetry/lineage/runtime-bindings/{self._E2_BINDING}/projection", headers=foreign_headers)
        self.assertEqual(r_proj.status_code, 404)
        self.assertEqual(r_proj.get_json()["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

        r_evt = self.client.get(f"/api/telemetry/events/{self._E1_ID}", headers=foreign_headers)
        self.assertEqual(r_evt.status_code, 404)
        self.assertEqual(r_evt.get_json()["error"]["code"], "TELEMETRY_EVENT_NOT_FOUND")

    def test_06_unavailable_postgres_fails_closed_with_503(self):
        """Unreachable Postgres causes lineage queries and event reads to fail closed with 503."""
        unreachable_dsn = "postgresql://postgres:pw@127.0.0.1:59999/postgres"
        bad_ev, bad_b = build_postgres_event_reader(unreachable_dsn)
        _main._lineage_svc = LineageReadService(event_reader=bad_ev, binding_events_reader=bad_b)
        _main._svc = types.SimpleNamespace(get_accepted_event=lambda eid, tenant_id=None: bad_ev(eid))

        headers = self._auth_headers()
        r_trace = self.client.get(f"/api/telemetry/lineage/events/{self._E1_ID}/trace", headers=headers)
        self.assertEqual(r_trace.status_code, 503)
        self.assertEqual(r_trace.get_json()["error"]["code"], "LINEAGE_UNAVAILABLE")

        r_evt = self.client.get(f"/api/telemetry/events/{self._E1_ID}", headers=headers)
        self.assertEqual(r_evt.status_code, 503)
        self.assertEqual(r_evt.get_json()["error"]["code"], "SERVICE_UNAVAILABLE")

    def test_07_unverified_binding_without_status_fails_closed_with_404_not_manufactured_active(self):
        """Unverified binding without authoritative store or persisted status fails closed with 404, not manufactured active."""
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")
        _main._lineage_svc = LineageReadService(event_reader=fetch_ev, binding_events_reader=fetch_b)
        _main._svc = types.SimpleNamespace(
            get_accepted_event=lambda eid, tenant_id=None: fetch_ev(eid, tenant_id=tenant_id)
        )

        headers = self._auth_headers()
        r_proj = self.client.get(f"/api/telemetry/lineage/runtime-bindings/{self._E_UNVERIFIED_BINDING}/projection", headers=headers)
        self.assertEqual(r_proj.status_code, 404)
        self.assertEqual(r_proj.get_json()["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

        r_trace = self.client.get(f"/api/telemetry/lineage/events/{self._E_UNVERIFIED_ID}/trace", headers=headers)
        self.assertEqual(r_trace.status_code, 404)
        self.assertEqual(r_trace.get_json()["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

        direct_proj = _main._lineage_svc.query("runtime_binding_projection", binding_id=self._E_UNVERIFIED_BINDING, tenant_id=self._TENANT)
        self.assertIsNone(direct_proj.get("binding_status"))
        self.assertTrue(any(m.get("code") == "node_not_found" for m in direct_proj.get("conflict_markers", [])))

    @staticmethod
    def _recorded_pg_reads(captured: list, timeouts: Optional[list] = None) -> Any:
        """Context manager recording (sql, args) of every asyncpg fetch the readers issue,
        and the per-statement ``timeout`` passed to it when ``timeouts`` is given."""
        import asyncpg
        orig = asyncpg.Connection.fetch

        async def _rec(conn, query, *args, **kwargs):
            captured.append((query, args))
            if timeouts is not None:
                timeouts.append(kwargs.get("timeout"))
            return await orig(conn, query, *args, **kwargs)

        return patch.object(asyncpg.Connection, "fetch", _rec)

    # Selective indexes a binding read may use. A scan of any other index on the event table
    # (notably the created_at ordering index) is a full-table walk with a filter, not an indexed read.
    _SELECTIVE_EVENT_INDEXES = frozenset({
        "idx_telemetry_events_binding_id",
        "idx_telemetry_events_payload_gin",
        "telemetry_events_pkey",
    })

    def _unindexed_event_scans(self, sql: str, args: tuple) -> list:
        """Plan nodes that read the event table without a selective binding/PK index (structural, not timed)."""
        import asyncpg, json

        async def _explain():
            conn = await asyncpg.connect(self.dsn)
            try:
                # Small test tables make the planner prefer a seq scan on cost grounds; disabling it
                # makes an unindexed predicate fall back to a full Index Scan on the ordering index,
                # so Seq Scan alone is not enough: the index used must also be a selective one.
                await conn.execute("SET enable_seqscan = off")
                raw = await conn.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args)
            finally:
                await conn.close()
            return json.loads(raw) if isinstance(raw, str) else raw

        found: list = []

        def _walk(node):
            ntype = node.get("Node Type")
            if ntype == "Seq Scan":
                found.append(("Seq Scan", node.get("Relation Name"), None))
            elif ntype in ("Index Scan", "Index Only Scan", "Bitmap Index Scan"):
                idx = node.get("Index Name")
                if idx not in self._SELECTIVE_EVENT_INDEXES:
                    found.append((ntype, node.get("Relation Name"), idx))
            for child in node.get("Plans", []) or []:
                _walk(child)

        _walk(asyncio.run(_explain())[0]["Plan"])
        return found

    def _assert_reads_are_indexed(self, captured: list) -> None:
        """The binding read must plan without a sequential or full ordering-index scan of the event table."""
        self.assertTrue(captured, "reader issued no PostgreSQL query")
        for sql, args in captured:
            self.assertEqual(self._unindexed_event_scans(sql, args), [], f"unindexed scan in: {sql}")

    def test_08_owned_pg_exclusive_lock_fetch_deadline_fails_closed_within_bounds(self):
        """Under concurrent ACCESS EXCLUSIVE table lock, fetch fails closed at its deadline with RuntimeError.

        Event proof: the lock stays held until the test releases it. The fetch must raise while the
        lock is still held, so it failed by its own deadline and not because the lock went away.
        """
        import threading, asyncio, asyncpg
        held = threading.Event()
        release = threading.Event()

        async def _hold():
            conn = await asyncpg.connect(self.dsn)
            try:
                async with conn.transaction():
                    await conn.execute("LOCK TABLE telemetry_events IN ACCESS EXCLUSIVE MODE")
                    held.set()
                    # Safety net only (not asserted): if the deadline were dropped the fetch
                    # succeeds once this wait expires and assertRaises fails the test.
                    await asyncio.get_running_loop().run_in_executor(None, release.wait, 30.0)
            finally:
                await conn.close()

        t = threading.Thread(target=lambda: asyncio.run(_hold()))
        t.start()
        try:
            self.assertTrue(held.wait(5.0))
            fetch_ev, _ = build_postgres_event_reader(self.dsn, table="telemetry_events")
            timeouts: list = []
            with self._recorded_pg_reads([], timeouts):
                with self.assertRaises(RuntimeError):
                    fetch_ev(self._E1_ID, tenant_id=self._TENANT)
            # The statement was issued under the bounded 5s fetch deadline budget.
            self.assertTrue(timeouts and all(t is not None and t <= 5.0 for t in timeouts), timeouts)
            self.assertFalse(release.is_set(), "lock was released before the fetch failed")
        finally:
            release.set()
            t.join()

    def test_09_mismatched_and_missing_provenance_fails_closed_with_404(self):
        """Mismatched canonical owner tenant, runtime, artifact, or missing binding fails closed with 404."""
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")

        class FixtureBindingStore:
            def __init__(self, mode: str):
                self.mode = mode

            def get_binding(self, bid: str):
                if self.mode == "missing":
                    return None
                if self.mode == "foreign":
                    return {
                        "binding_id": bid,
                        "tenant_id": TestTelemetryDurableLineageReadRestart._FOREIGN_TENANT,
                        "runtime_id": "rt-3739472a",
                        "artifact_id": "artifact-persona-paper-0a906806ac32538fc7df",
                        "artifact_version": "1.0.0",
                        "status": "active",
                    }
                if self.mode == "mismatched_runtime":
                    return {
                        "binding_id": bid,
                        "tenant_id": TestTelemetryDurableLineageReadRestart._TENANT,
                        "runtime_id": "rt-different",
                        "artifact_id": "artifact-persona-paper-0a906806ac32538fc7df",
                        "artifact_version": "1.0.0",
                        "status": "active",
                    }
                if self.mode == "mismatched_artifact":
                    return {
                        "binding_id": bid,
                        "tenant_id": TestTelemetryDurableLineageReadRestart._TENANT,
                        "runtime_id": "rt-3739472a",
                        "artifact_id": "artifact-different",
                        "artifact_version": "1.0.0",
                        "status": "active",
                    }
                return None

        headers = self._auth_headers()
        for mode in ("foreign", "mismatched_runtime", "mismatched_artifact", "missing"):
            _main._lineage_svc = LineageReadService(
                event_reader=fetch_ev,
                binding_events_reader=fetch_b,
                binding_store=FixtureBindingStore(mode),
            )
            r_trace = self.client.get(f"/api/telemetry/lineage/events/{self._E1_ID}/trace", headers=headers)
            self.assertEqual(r_trace.status_code, 404, f"mode={mode} expected 404, got {r_trace.status_code}")
            self.assertEqual(r_trace.get_json()["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

            direct = _main._lineage_svc.query("telemetry_event_trace", event_id=self._E1_ID, tenant_id=self._TENANT)
            self.assertTrue(any(m.get("code") == "node_not_found" for m in direct.get("conflict_markers", [])))
            self.assertEqual(direct.get("refs", {}).get("runtime_binding_ids", []), [])

    def test_10_canonical_owner_metadata_tenant_envelope_regressions(self):
        """Owner top-level and metadata tenant envelope validation: flat-only, metadata-only, matching, conflicting, foreign, missing, and invalid."""
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")

        class EnvelopeBindingStore:
            def __init__(self, mode: str):
                self.mode = mode

            def get_binding(self, bid: str):
                base_data = {
                    "binding_id": bid,
                    "runtime_id": "rt-3739472a",
                    "artifact_id": "artifact-persona-paper-0a906806ac32538fc7df",
                    "artifact_version": "1.0.0",
                    "capital_pool_id": "pool-persona-paper-0a906806ac32538fc7df",
                    "plan_id": "plan-persona-paper-0a906806ac32538fc7df",
                    "status": "active",
                }
                if self.mode == "flat_only":
                    return {**base_data, "tenant_id": TestTelemetryDurableLineageReadRestart._TENANT, "metadata": {}}
                if self.mode == "metadata_only_dict":
                    return {**base_data, "metadata": {"tenant_id": TestTelemetryDurableLineageReadRestart._TENANT}}
                if self.mode == "metadata_only_namespace":
                    return types.SimpleNamespace(**base_data, metadata={"tenant_id": TestTelemetryDurableLineageReadRestart._TENANT})
                if self.mode == "both_matching":
                    return {**base_data, "tenant_id": TestTelemetryDurableLineageReadRestart._TENANT, "metadata": {"tenant_id": TestTelemetryDurableLineageReadRestart._TENANT}}
                if self.mode == "conflicting":
                    return {**base_data, "tenant_id": TestTelemetryDurableLineageReadRestart._TENANT, "metadata": {"tenant_id": TestTelemetryDurableLineageReadRestart._FOREIGN_TENANT}}
                if self.mode == "foreign_metadata":
                    return {**base_data, "metadata": {"tenant_id": TestTelemetryDurableLineageReadRestart._FOREIGN_TENANT}}
                if self.mode == "missing":
                    return {**base_data, "metadata": {}}
                if self.mode == "invalid_metadata":
                    return {**base_data, "metadata": "invalid_not_an_envelope"}
                if self.mode == "recursive_not_inferred":
                    return {**base_data, "metadata": {"runtime_context": {"tenant_id": TestTelemetryDurableLineageReadRestart._TENANT}}}
                if self.mode == "numeric_metadata":
                    return {**base_data, "metadata": {"tenant_id": 123}}
                if self.mode == "numeric_toplevel":
                    return {**base_data, "tenant_id": 123}
                if self.mode == "empty_metadata":
                    return {**base_data, "metadata": {"tenant_id": ""}}
                if self.mode == "empty_toplevel":
                    return {**base_data, "tenant_id": ""}
                if self.mode == "boolean_metadata":
                    return {**base_data, "metadata": {"tenant_id": True}}
                return None

        headers = self._auth_headers()

        # Success modes: flat-only, metadata-only dict, metadata-only namespace, both matching
        for mode in ("flat_only", "metadata_only_dict", "metadata_only_namespace", "both_matching"):
            _main._lineage_svc = LineageReadService(
                event_reader=fetch_ev,
                binding_events_reader=fetch_b,
                binding_store=EnvelopeBindingStore(mode),
            )
            r_trace = self.client.get(f"/api/telemetry/lineage/events/{self._E1_ID}/trace", headers=headers)
            self.assertEqual(r_trace.status_code, 200, f"mode={mode} expected 200, got {r_trace.status_code}")
            data = r_trace.get_json()
            self.assertEqual(data["conflict_markers"], [])
            upstream_bindings = [node["id"] for node in data.get("upstream_chain", []) if node.get("type") == "runtime_binding"]
            self.assertIn(self._E1_BINDING, upstream_bindings)

        # Fail-closed 404 modes: conflicting, foreign_metadata, missing, invalid_metadata, recursive_not_inferred, numeric/empty/boolean
        for mode in ("conflicting", "foreign_metadata", "missing", "invalid_metadata", "recursive_not_inferred", "numeric_metadata", "numeric_toplevel", "empty_metadata", "empty_toplevel", "boolean_metadata"):
            _main._lineage_svc = LineageReadService(
                event_reader=fetch_ev,
                binding_events_reader=fetch_b,
                binding_store=EnvelopeBindingStore(mode),
            )
            r_trace = self.client.get(f"/api/telemetry/lineage/events/{self._E1_ID}/trace", headers=headers)
            self.assertEqual(r_trace.status_code, 404, f"mode={mode} expected 404, got {r_trace.status_code}")
            self.assertEqual(r_trace.get_json()["error"]["code"], "LINEAGE_TARGET_NOT_FOUND")

            direct = _main._lineage_svc.query("telemetry_event_trace", event_id=self._E1_ID, tenant_id=self._TENANT)
            self.assertTrue(any(m.get("code") == "node_not_found" for m in direct.get("conflict_markers", [])))
            self.assertEqual(direct.get("refs", {}).get("runtime_binding_ids", []), [])
            if mode == "numeric_metadata":
                direct_num = _main._lineage_svc.query("telemetry_event_trace", event_id=self._E1_ID, tenant_id="123")
                self.assertTrue(any(m.get("code") == "node_not_found" for m in direct_num.get("conflict_markers", [])))
                self.assertEqual(direct_num.get("refs", {}).get("runtime_binding_ids", []), [])

    def test_11_fresh_reader_recovers_trace_and_paused_projection_with_adapter_metadata_envelope(self):
        """Fresh LineageReadService after restart recovers event trace and paused binding projection with RuntimeBindingAdapter metadata envelope without re-ingest."""
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")

        class SimulatedRuntimeBindingAdapter:
            """Simulates actual served537 RuntimeBindingAdapter GET responses (metadata.tenant_id with absent top-level tenant_id)."""
            def get_binding(self, bid: str):
                if bid == TestTelemetryDurableLineageReadRestart._E1_BINDING:
                    return types.SimpleNamespace(
                        binding_id=bid,
                        runtime_id="rt-3739472a",
                        artifact_id="artifact-persona-paper-0a906806ac32538fc7df",
                        artifact_version="1.0.0",
                        capital_pool_id="pool-persona-paper-0a906806ac32538fc7df",
                        plan_id="plan-persona-paper-0a906806ac32538fc7df",
                        status="active",
                        metadata={"tenant_id": TestTelemetryDurableLineageReadRestart._TENANT},
                    )
                if bid == TestTelemetryDurableLineageReadRestart._E2_BINDING:
                    return types.SimpleNamespace(
                        binding_id=bid,
                        runtime_id="rt-04c8e486",
                        artifact_id="artifact-persona-paper-c3f293d04cd3cb396e92",
                        artifact_version="1.0.0",
                        capital_pool_id="pool-persona-paper-c3f293d04cd3cb396e92",
                        plan_id="plan-persona-paper-c3f293d04cd3cb396e92",
                        status="paused",
                        effective_at="2026-10-07T22:17:32Z",
                        metadata={"tenant_id": TestTelemetryDurableLineageReadRestart._TENANT},
                    )
                return None

        # Fresh lineage service (empty graph/cache simulating service restart)
        adapter = SimulatedRuntimeBindingAdapter()
        _main._lineage_svc = LineageReadService(
            event_reader=fetch_ev,
            binding_events_reader=fetch_b,
            binding_store=adapter,
        )
        _main._svc = types.SimpleNamespace(
            get_accepted_event=lambda eid, tenant_id=None: fetch_ev(eid) if (not tenant_id or fetch_ev(eid).get("tenant_id") == tenant_id) else None
        )

        headers = self._auth_headers()

        # 1. Event trace recovers without re-ingest
        r_trace = self.client.get(f"/api/telemetry/lineage/events/{self._E1_ID}/trace", headers=headers)
        self.assertEqual(r_trace.status_code, 200)
        trace_data = r_trace.get_json()
        self.assertEqual(trace_data["target_id"], self._E1_ID)
        self.assertEqual(trace_data["conflict_markers"], [])
        upstream = [node["id"] for node in trace_data.get("upstream_chain", []) if node.get("type") == "runtime_binding"]
        self.assertIn(self._E1_BINDING, upstream)

        # 2. Paused binding projection recovers with status='paused' and downstream events
        r_proj = self.client.get(f"/api/telemetry/lineage/runtime-bindings/{self._E2_BINDING}/projection", headers=headers)
        self.assertEqual(r_proj.status_code, 200)
        proj_data = r_proj.get_json()
        self.assertEqual(proj_data["target_id"], self._E2_BINDING)
        self.assertEqual(proj_data["binding_status"], "paused")
        self.assertGreaterEqual(proj_data.get("telemetry_event_count", 0), 1)
        downstream = [node["id"] for node in proj_data.get("downstream_chain", []) if node.get("type") == "telemetry_event"]
        self.assertIn(self._E2_ID, downstream)

        # 3. Direct query checks on fresh reader
        direct_trace = _main._lineage_svc.query("telemetry_event_trace", event_id=self._E1_ID, tenant_id=self._TENANT)
        self.assertEqual(direct_trace.get("conflict_markers"), [])
        direct_proj = _main._lineage_svc.query("runtime_binding_projection", binding_id=self._E2_BINDING, tenant_id=self._TENANT)
        self.assertEqual(direct_proj.get("binding_status"), "paused")
        self.assertEqual(direct_proj.get("conflict_markers"), [])

    def test_12_durable_event_pair_order_verification_and_negatives(self):
        """Owner durable order proof: strictly ordered accepted before observed succeeds; out-of-order, equal, missing, foreign, and unavailable fail closed."""
        fetch_ev, _ = build_postgres_event_reader(self.dsn, table="telemetry_events")
        _main._svc = TelemetryIngestService(event_reader=fetch_ev)
        headers = self._auth_headers()

        # 1. Strictly ordered accepted before observed succeeds with 200 and pair details
        r_ok = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}", headers=headers)
        self.assertEqual(r_ok.status_code, 200)
        data = r_ok.get_json()
        self.assertEqual(data["status"], "verified")
        pair = data["pair"]
        self.assertEqual(pair["accepted_event_id"], self._E1_ID)
        self.assertEqual(pair["observed_event_id"], self._E1_SECOND_ID)
        self.assertLess(pair["accepted_ingested_seq"], pair["observed_ingested_seq"])
        self.assertEqual(pair["binding_id"], self._E1_BINDING)
        self.assertEqual(pair["runtime_id"], "rt-3739472a")

        # 2. Out of order (observed before accepted) fails with 409
        r_rev = self.client.get(f"/api/telemetry/events/{self._E1_SECOND_ID}?observed_event_id={self._E1_ID}", headers=headers)
        self.assertEqual(r_rev.status_code, 409)
        self.assertEqual(r_rev.get_json()["error"]["reason"], "out_of_order_ingested_seq")

        # 3. Equal event IDs fails with 409
        r_eq = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_ID}", headers=headers)
        self.assertEqual(r_eq.status_code, 409)
        self.assertEqual(r_eq.get_json()["error"]["reason"], "equal_event_id")

        # 4. Foreign tenant fails closed with 404
        r_foreign = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}", headers=self._auth_headers(tenant=self._FOREIGN_TENANT))
        self.assertEqual(r_foreign.status_code, 404)

        # 5. Missing event fails closed with 404
        r_missing = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id=nonexistent-event-id", headers=headers)
        self.assertEqual(r_missing.status_code, 404)
        self.assertEqual(r_missing.get_json()["error"]["reason"], "event_not_found")

        # 6. Mismatched binding / runtime fails with 409
        r_mismatch = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E2_ID}", headers=headers)
        self.assertEqual(r_mismatch.status_code, 409)
        self.assertEqual(r_mismatch.get_json()["error"]["reason"], "binding_mismatch")

        # 7. Expected identity match succeeds; mismatch fails closed with 409
        r_exp = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}&binding_id={self._E1_BINDING}&runtime_id=rt-3739472a", headers=headers)
        self.assertEqual(r_exp.status_code, 200)
        r_bad_b = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}&binding_id=rb-wrong", headers=headers)
        self.assertEqual(r_bad_b.status_code, 409)
        self.assertEqual(r_bad_b.get_json()["error"]["reason"], "expected_identity_mismatch")

        # 8. Unavailable Postgres fails with 503
        bad_ev, _ = build_postgres_event_reader("postgresql://postgres:pw@127.0.0.1:59999/postgres")
        _main._svc = TelemetryIngestService(event_reader=bad_ev)
        r_unavail = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}", headers=headers)
        self.assertEqual(r_unavail.status_code, 503)
        self.assertEqual(r_unavail.get_json()["error"]["code"], "SERVICE_UNAVAILABLE")

        # 9. No event reader configured fails with 503
        _main._svc = TelemetryIngestService()
        r_no_db = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}", headers=headers)
        self.assertEqual(r_no_db.status_code, 503)

        # 10. Single bounded DB roundtrip reads both events
        pair_dict = fetch_ev([self._E1_ID, self._E1_SECOND_ID], tenant_id=self._TENANT)
        self.assertEqual(len(pair_dict), 2)
        self.assertIn(self._E1_ID, pair_dict)
        self.assertIn(self._E1_SECOND_ID, pair_dict)

        # 11. Real PG test for forged payload-order: injected payload sequence is ignored, true immutable PG sequence enforced
        import asyncpg, json
        async def _insert_forged():
            conn = await asyncpg.connect(self.dsn)
            try:
                forged_ev = {
                    "event_id": "evt-forged-seq-001",
                    "event_type": "heartbeat",
                    "created_at": "2026-10-10T15:00:00Z",
                    "tenant_id": self._TENANT,
                    "binding_id": self._E1_BINDING,
                    "runtime_id": "rt-3739472a",
                    "artifact_id": "artifact-persona-paper-0a906806ac32538fc7df",
                    "artifact_version": "1.0.0",
                    "ingested_seq": 1,
                }
                await conn.execute(f"""
                    INSERT INTO telemetry_events (event_id, event_type, created_at, payload)
                    VALUES ('{forged_ev["event_id"]}', '{forged_ev["event_type"]}', '2026-10-10T15:00:00+00:00', '{json.dumps(forged_ev)}')
                    ON CONFLICT (event_id) DO UPDATE SET payload = EXCLUDED.payload
                """)
            finally:
                await conn.close()
        asyncio.run(_insert_forged())

        _main._svc = TelemetryIngestService(event_reader=fetch_ev)
        r_forged = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id=evt-forged-seq-001", headers=headers)
        self.assertEqual(r_forged.status_code, 200)
        self.assertGreater(r_forged.get_json()["pair"]["observed_ingested_seq"], 1)

        r_forged_rev = self.client.get(f"/api/telemetry/events/evt-forged-seq-001?observed_event_id={self._E1_ID}", headers=headers)
        self.assertEqual(r_forged_rev.status_code, 409)
        self.assertEqual(r_forged_rev.get_json()["error"]["reason"], "out_of_order_ingested_seq")

        # 12. Typed tenant validation: non-string tenant or query param mismatch fails closed
        r_bad_q_tid = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}&tenant_id=foreign-tenant", headers=headers)
        self.assertEqual(r_bad_q_tid.status_code, 404)

        ok_num, err_num, _ = _main._svc.get_accepted_event_pair_order(self._E1_ID, self._E1_SECOND_ID, tenant_id=123)
        self.assertFalse(ok_num)
        self.assertEqual(err_num, "tenant_mismatch")

        # 13. Unsupported batch returning non-dict fails closed with 503
        nondict_reader = lambda eids, tenant_id=None: [fetch_ev(self._E1_ID), fetch_ev(self._E1_SECOND_ID)]
        _main._svc = TelemetryIngestService(event_reader=nondict_reader)
        r_nondict = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}", headers=headers)
        self.assertEqual(r_nondict.status_code, 503)
        self.assertEqual(r_nondict.get_json()["error"]["code"], "SERVICE_UNAVAILABLE")

        # 14. TypeError legacy slow reader fails closed with 503 without two reads or authscope drop
        legacy_calls = []
        def legacy_slow_reader(*args, **kwargs):
            legacy_calls.append((args, kwargs))
            if len(args) > 1 or isinstance(args[0], (list, tuple)) or "tenant_id" in kwargs:
                raise TypeError("reader() does not support batch or tenant_id")
            return fetch_ev(args[0])

        _main._svc = TelemetryIngestService(event_reader=legacy_slow_reader)
        r_legacy = self.client.get(f"/api/telemetry/events/{self._E1_ID}?observed_event_id={self._E1_SECOND_ID}", headers=headers)
        self.assertEqual(r_legacy.status_code, 503)
        self.assertEqual(r_legacy.get_json()["error"]["code"], "SERVICE_UNAVAILABLE")
        self.assertEqual(len(legacy_calls), 1)

        # 15. Malformed non-string event_id and expected anchors reject without coercion
        _main._svc = TelemetryIngestService(event_reader=fetch_ev)
        ok_eid, err_eid, _ = _main._svc.get_accepted_event_pair_order(123, self._E1_SECOND_ID, tenant_id=self._TENANT)
        self.assertFalse(ok_eid)
        self.assertEqual(err_eid, "missing_event_id")

        ok_exp, err_exp, _ = _main._svc.get_accepted_event_pair_order(self._E1_ID, self._E1_SECOND_ID, tenant_id=self._TENANT, expected_binding_id=123)
        self.assertFalse(ok_exp)
        self.assertEqual(err_exp, "expected_identity_mismatch")

    def test_13_cold_historical_sparse_binding_indexed_read_and_negatives(self):
        """Prove cold historical sparse-binding owner read with owned disposable PG under original deadline with full index shape.
        Tests exact-ordered valid bothalias, top-level and metadata tenant cases, and missing/foreign/dualalias-conflict negatives."""
        import asyncpg, datetime, json, time, types
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")
        hist_bid = "rb-52d16f8d2ace4104868caf3f3fc4c898"
        base_hist = datetime.datetime.fromisoformat("2026-06-01T00:00:00+00:00")

        async def _seed_sparse():
            conn = await asyncpg.connect(self.dsn)
            try:
                ev_sparse1 = {
                    "event_id": "evt-hist-sparse-001", "event_type": "heartbeat",
                    "created_at": base_hist.isoformat(),
                    "tenant_id": self._TENANT, "binding_id": hist_bid,
                    "runtime_id": "rt-75d06572", "artifact_id": "artifact-persona-paper-272cfd5e65f5f4d2f9e2", "artifact_version": "1.0.0",
                }
                ev_sparse2 = {
                    "event_id": "evt-hist-sparse-002", "event_type": "heartbeat",
                    "created_at": (base_hist + datetime.timedelta(seconds=60)).isoformat(),
                    "runtime_binding_id": hist_bid, "metadata": {"tenant_id": self._TENANT},
                    "runtime_id": "rt-75d06572", "artifact_id": "artifact-persona-paper-272cfd5e65f5f4d2f9e2", "artifact_version": "1.0.0",
                }
                ev_sparse3 = {
                    "event_id": "evt-hist-sparse-003", "event_type": "heartbeat",
                    "created_at": (base_hist + datetime.timedelta(seconds=120)).isoformat(),
                    "tenant_id": self._TENANT, "binding_id": hist_bid, "runtime_binding_id": hist_bid,
                    "runtime_id": "rt-75d06572", "artifact_id": "artifact-persona-paper-272cfd5e65f5f4d2f9e2", "artifact_version": "1.0.0",
                }
                ev_conflict = {
                    "event_id": "evt-hist-conflict-004", "event_type": "heartbeat",
                    "created_at": (base_hist + datetime.timedelta(seconds=180)).isoformat(),
                    "tenant_id": self._TENANT, "binding_id": hist_bid, "runtime_binding_id": "rb-foreign-conflict",
                    "runtime_id": "rt-75d06572", "artifact_id": "artifact-persona-paper-272cfd5e65f5f4d2f9e2", "artifact_version": "1.0.0",
                }
                ev_foreign = {
                    "event_id": "evt-hist-foreign-005", "event_type": "heartbeat",
                    "created_at": (base_hist + datetime.timedelta(seconds=240)).isoformat(),
                    "tenant_id": self._FOREIGN_TENANT, "binding_id": hist_bid,
                    "runtime_id": "rt-75d06572", "artifact_id": "artifact-persona-paper-272cfd5e65f5f4d2f9e2", "artifact_version": "1.0.0",
                }
                rows = [
                    (e["event_id"], e["event_type"], datetime.datetime.fromisoformat(e["created_at"]), json.dumps(e))
                    for e in [ev_sparse1, ev_sparse2, ev_sparse3, ev_conflict, ev_foreign]
                ]
                now = datetime.datetime.fromisoformat("2026-10-11T00:00:00+00:00")
                for i in range(1200):
                    e_noise = {
                        "event_id": f"evt-noise-{i}", "event_type": "heartbeat",
                        "created_at": (now + datetime.timedelta(seconds=i*5)).isoformat(),
                        "tenant_id": self._TENANT, "binding_id": f"rb-noise-{i%50}",
                    }
                    rows.append((e_noise["event_id"], e_noise["event_type"], datetime.datetime.fromisoformat(e_noise["created_at"]), json.dumps(e_noise)))
                await conn.executemany(
                    "INSERT INTO telemetry_events (event_id, event_type, created_at, payload) VALUES ($1, $2, $3, $4::jsonb) ON CONFLICT (event_id) DO NOTHING",
                    rows
                )
                await conn.execute("ANALYZE telemetry_events;")
            finally:
                await conn.close()

        asyncio.run(_seed_sparse())

        # 1. Cold historical owner read within original deadline (< 2s << 5s)
        captured: list = []
        with self._recorded_pg_reads(captured):
            events = fetch_b(hist_bid, tenant_id=self._TENANT, limit=50)
        self._assert_reads_are_indexed(captured)

        # 2. Strict ordering and exact results: latest 3 valid events (ev3, ev2, ev1), no duplicates for bothalias ev3
        self.assertEqual(len(events), 3)
        self.assertEqual([e["event_id"] for e in events], ["evt-hist-sparse-003", "evt-hist-sparse-002", "evt-hist-sparse-001"])
        self.assertNotIn("evt-hist-conflict-004", [e["event_id"] for e in events])
        self.assertNotIn("evt-hist-foreign-005", [e["event_id"] for e in events])

        # 3. Limit behavior
        events_lim = fetch_b(hist_bid, tenant_id=self._TENANT, limit=2)
        self.assertEqual(len(events_lim), 2)
        self.assertEqual([e["event_id"] for e in events_lim], ["evt-hist-sparse-003", "evt-hist-sparse-002"])

        # 4. HTTP route binding projection with adapter metadata envelope
        class SparseBindingAdapter:
            def get_binding(self, bid: str):
                if bid == hist_bid:
                    return types.SimpleNamespace(
                        binding_id=bid,
                        runtime_id="rt-75d06572",
                        artifact_id="artifact-persona-paper-272cfd5e65f5f4d2f9e2",
                        artifact_version="1.0.0",
                        status="paused",
                        metadata={"tenant_id": TestTelemetryDurableLineageReadRestart._TENANT},
                    )
                return None

        _main._lineage_svc = LineageReadService(
            event_reader=fetch_ev,
            binding_events_reader=fetch_b,
            binding_store=SparseBindingAdapter(),
        )
        headers = self._auth_headers()
        r_proj = self.client.get(f"/api/telemetry/lineage/runtime-bindings/{hist_bid}/projection", headers=headers)
        self.assertEqual(r_proj.status_code, 200)
        proj = r_proj.get_json()
        self.assertEqual(proj["target_id"], hist_bid)
        self.assertEqual(proj["binding_status"], "paused")
        downstream = [node["id"] for node in proj.get("downstream_chain", []) if node.get("type") == "telemetry_event"]
        self.assertEqual(set(downstream), {"evt-hist-sparse-003", "evt-hist-sparse-002", "evt-hist-sparse-001"})
        self.assertEqual(len(downstream), 3)
        self.assertNotIn("evt-hist-conflict-004", downstream)
        self.assertNotIn("evt-hist-foreign-005", downstream)

        # 5. Missing / foreign / dualalias conflict negatives fail closed
        r_missing = self.client.get("/api/telemetry/lineage/runtime-bindings/rb-nonexistent/projection", headers=headers)
        self.assertEqual(r_missing.status_code, 404)

        headers_foreign = self._auth_headers(tenant=self._FOREIGN_TENANT)
        r_foreign = self.client.get(f"/api/telemetry/lineage/runtime-bindings/{hist_bid}/projection", headers=headers_foreign)
        self.assertEqual(r_foreign.status_code, 404)

        conflict_events = fetch_b("rb-foreign-conflict", tenant_id=self._TENANT)
        self.assertEqual(conflict_events, [])

    def test_14_canonical_binding_reader_capacity_equivalence_and_malformed_types(self):
        """Verify local multi-binding shape capacity, 50/100 cutoffs, genuine cutoff ties crossing boundaries against in-memory oracle, valid control, and malformed alias types.

        Note: Disposable PG environment uses 3500 noise rows across 70 distinct bindings to verify
        local multi-binding selectivity and index shape under original 5s deadline budget.
        This provides local test coverage; it does not reproduce full production scale (4.56M rows / 10GB)
        or prove cold-cache performance. Actual VM point-reads (at 00:24:28Z for 533 and 00:04:16Z for 98cd)
        show sequential reads under 5s deadline, which may warm cache and do not assert cold-cache or
        causal speedup proof.
        """
        import asyncpg, datetime, hashlib, json, time
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")
        target_bid = "rb-capacity-target-20261011"
        base_time = datetime.datetime.fromisoformat("2026-08-01T12:00:00+00:00")
        tie_50_dt = base_time + datetime.timedelta(days=1)
        tie_100_dt = base_time + datetime.timedelta(hours=6)

        oracle_target_rows = []

        async def _seed_capacity():
            nonlocal oracle_target_rows
            conn = await asyncpg.connect(self.dsn)
            try:
                # 1. Group A: 40 newest distinct events (occupy ranks 0..39)
                group_a = []
                for i in range(40):
                    dt = base_time + datetime.timedelta(days=2, minutes=i*10)
                    eid = f"evt-cap-a-{i:03d}"
                    if i % 2 == 0:
                        payload = {"event_id": eid, "event_type": "heartbeat", "created_at": dt.isoformat(), "tenant_id": self._TENANT, "binding_id": target_bid, "runtime_id": "rt-cap-001"}
                    else:
                        payload = {"event_id": eid, "event_type": "heartbeat", "created_at": dt.isoformat(), "runtime_binding_id": target_bid, "metadata": {"tenant_id": self._TENANT}, "runtime_id": "rt-cap-001"}
                    group_a.append((eid, "heartbeat", dt, json.dumps(payload)))

                # 2. Group B: 20 events with identical created_at tie_50_dt (occupy ranks 40..59, strictly crossing 50 cutoff)
                group_b = []
                for i in range(20):
                    eid = f"evt-tie50-{i:03d}"
                    if i % 2 == 0:
                        payload = {"event_id": eid, "event_type": "heartbeat", "created_at": tie_50_dt.isoformat(), "tenant_id": self._TENANT, "binding_id": target_bid, "runtime_id": "rt-cap-001"}
                    else:
                        payload = {"event_id": eid, "event_type": "heartbeat", "created_at": tie_50_dt.isoformat(), "tenant_id": self._TENANT, "binding_id": target_bid, "runtime_binding_id": target_bid, "runtime_id": "rt-cap-001"}
                    group_b.append((eid, "heartbeat", tie_50_dt, json.dumps(payload)))

                # 3. Group C: 30 distinct events between cutoffs (occupy ranks 60..89)
                group_c = []
                for i in range(30):
                    dt = base_time + datetime.timedelta(hours=12, minutes=i*10)
                    eid = f"evt-cap-c-{i:03d}"
                    if i % 2 == 0:
                        payload = {"event_id": eid, "event_type": "heartbeat", "created_at": dt.isoformat(), "tenant_id": self._TENANT, "binding_id": target_bid, "runtime_id": "rt-cap-001"}
                    else:
                        payload = {"event_id": eid, "event_type": "heartbeat", "created_at": dt.isoformat(), "runtime_binding_id": target_bid, "metadata": {"tenant_id": self._TENANT}, "runtime_id": "rt-cap-001"}
                    group_c.append((eid, "heartbeat", dt, json.dumps(payload)))

                # 4. Group D: 20 events with identical created_at tie_100_dt (occupy ranks 90..109, strictly crossing 100 cutoff)
                group_d = []
                for i in range(20):
                    eid = f"evt-tie100-{i:03d}"
                    if i % 2 == 0:
                        payload = {"event_id": eid, "event_type": "heartbeat", "created_at": tie_100_dt.isoformat(), "tenant_id": self._TENANT, "binding_id": target_bid, "runtime_id": "rt-cap-001"}
                    else:
                        payload = {"event_id": eid, "event_type": "heartbeat", "created_at": tie_100_dt.isoformat(), "tenant_id": self._TENANT, "binding_id": target_bid, "runtime_binding_id": target_bid, "runtime_id": "rt-cap-001"}
                    group_d.append((eid, "heartbeat", tie_100_dt, json.dumps(payload)))

                # 5. Group E: 10 older distinct events (occupy ranks 110..119, beyond 100 cutoff)
                group_e = []
                for i in range(10):
                    dt = base_time + datetime.timedelta(minutes=i*10)
                    eid = f"evt-cap-e-{i:03d}"
                    payload = {"event_id": eid, "event_type": "heartbeat", "created_at": dt.isoformat(), "tenant_id": self._TENANT, "binding_id": target_bid, "runtime_binding_id": target_bid, "runtime_id": "rt-cap-001"}
                    group_e.append((eid, "heartbeat", dt, json.dumps(payload)))

                # Total valid target events = 40 + 20 + 30 + 20 + 10 = 120 events.
                valid_target_rows = group_a + group_b + group_c + group_d + group_e

                # 6. Valid control & malformed alias types:
                # - Positive valid control: string "99999" on both binding_id and runtime_binding_id
                valid_control = (
                    "owned-positive-string-both", "heartbeat", base_time + datetime.timedelta(hours=1),
                    json.dumps({
                        "event_id": "owned-positive-string-both", "event_type": "heartbeat",
                        "created_at": (base_time + datetime.timedelta(hours=1)).isoformat(),
                        "binding_id": "99999", "runtime_binding_id": "99999", "tenant_id": self._TENANT,
                    })
                )
                # - Negative mixed numeric: string "99999" on binding_id, but NUMERIC integer 99999 on runtime_binding_id (must be DENIED)
                negative_mixed_numeric = (
                    "owned-negative-mixed-numeric", "heartbeat", base_time + datetime.timedelta(hours=1, minutes=1),
                    json.dumps({
                        "event_id": "owned-negative-mixed-numeric", "event_type": "heartbeat",
                        "created_at": (base_time + datetime.timedelta(hours=1, minutes=1)).isoformat(),
                        "binding_id": "99999", "runtime_binding_id": 99999, "tenant_id": self._TENANT,
                    })
                )
                # - Negative malformed numeric only
                negative_num_b = (
                    "evt-malformed-num-b", "heartbeat", base_time + datetime.timedelta(hours=1, minutes=2),
                    json.dumps({
                        "event_id": "evt-malformed-num-b", "event_type": "heartbeat",
                        "created_at": (base_time + datetime.timedelta(hours=1, minutes=2)).isoformat(),
                        "binding_id": 88888, "tenant_id": self._TENANT,
                    })
                )
                negative_num_rb = (
                    "evt-malformed-num-rb", "heartbeat", base_time + datetime.timedelta(hours=1, minutes=3),
                    json.dumps({
                        "event_id": "evt-malformed-num-rb", "event_type": "heartbeat",
                        "created_at": (base_time + datetime.timedelta(hours=1, minutes=3)).isoformat(),
                        "runtime_binding_id": 77777, "tenant_id": self._TENANT,
                    })
                )
                # - Negative booleans (lowercase true/false and uppercase True/False)
                negative_bool_true = (
                    "evt-malformed-bool-true", "heartbeat", base_time + datetime.timedelta(hours=1, minutes=4),
                    json.dumps({
                        "event_id": "evt-malformed-bool-true", "event_type": "heartbeat",
                        "created_at": (base_time + datetime.timedelta(hours=1, minutes=4)).isoformat(),
                        "runtime_binding_id": True, "tenant_id": self._TENANT,
                    })
                )
                negative_bool_false = (
                    "evt-malformed-bool-false", "heartbeat", base_time + datetime.timedelta(hours=1, minutes=5),
                    json.dumps({
                        "event_id": "evt-malformed-bool-false", "event_type": "heartbeat",
                        "created_at": (base_time + datetime.timedelta(hours=1, minutes=5)).isoformat(),
                        "runtime_binding_id": False, "tenant_id": self._TENANT,
                    })
                )
                negative_root_bool = (
                    "evt-malformed-root-bool", "heartbeat", base_time + datetime.timedelta(hours=1, minutes=6),
                    json.dumps({
                        "event_id": "evt-malformed-root-bool", "event_type": "heartbeat",
                        "created_at": (base_time + datetime.timedelta(hours=1, minutes=6)).isoformat(),
                        "binding_id": True, "tenant_id": self._TENANT,
                    })
                )
                control_and_malformed = [
                    valid_control, negative_mixed_numeric, negative_num_b, negative_num_rb,
                    negative_bool_true, negative_bool_false, negative_root_bool,
                ]

                # 7. Realistic cardinality noise rows (3500 rows across 70 distinct bindings)
                now_dt = datetime.datetime.fromisoformat("2026-10-11T12:00:00+00:00")
                noise_events = [
                    (
                        f"evt-cap-noise-{i}", "heartbeat", now_dt + datetime.timedelta(seconds=i),
                        json.dumps({
                            "event_id": f"evt-cap-noise-{i}", "event_type": "heartbeat",
                            "created_at": (now_dt + datetime.timedelta(seconds=i)).isoformat(),
                            "tenant_id": self._TENANT, "binding_id": f"rb-noise-pool-{i%70}",
                        })
                    )
                    for i in range(3500)
                ]

                all_rows = valid_target_rows + control_and_malformed + noise_events
                await conn.executemany(
                    "INSERT INTO telemetry_events (event_id, event_type, created_at, payload) VALUES ($1, $2, $3, $4::jsonb) ON CONFLICT (event_id) DO NOTHING",
                    all_rows
                )
                await conn.execute("ANALYZE telemetry_events;")

                # Fetch all valid target events from DB to construct exact in-memory oracle
                oracle_target_rows = await conn.fetch(
                    "SELECT event_id, created_at, ingested_seq FROM telemetry_events WHERE (payload->>'binding_id' = $1 OR payload->>'runtime_binding_id' = $1) AND (payload->>'tenant_id' = $2 OR payload->'metadata'->>'tenant_id' = $2)",
                    target_bid, self._TENANT
                )
            finally:
                await conn.close()

        asyncio.run(_seed_capacity())

        # 1. Realistic cold query performance under original 5s deadline budget
        captured: list = []
        with self._recorded_pg_reads(captured):
            res_50 = fetch_b(target_bid, tenant_id=self._TENANT, limit=50)
        self._assert_reads_are_indexed(captured)

        # 2. In-memory oracle construction: sort all valid rows by (created_at DESC, ingested_seq DESC)
        self.assertEqual(len(oracle_target_rows), 120)
        oracle_sorted = sorted(oracle_target_rows, key=lambda r: (r["created_at"], r["ingested_seq"]), reverse=True)
        expected_top50 = [r["event_id"] for r in oracle_sorted[:50]]
        expected_top100 = [r["event_id"] for r in oracle_sorted[:100]]

        # 3. Exact matching of res_50 against in-memory oracle top 50
        self.assertEqual(len(res_50), 50)
        self.assertEqual([r["event_id"] for r in res_50], expected_top50)

        # 4. Prove genuine cutoff tie crossing at 50:
        # Group B (20 events at tie_50_dt) spans ranks 40..59; 10 must be in res_50, 10 must be outside
        tie50_in_res50 = [r["event_id"] for r in res_50 if r["event_id"].startswith("evt-tie50-")]
        self.assertEqual(len(tie50_in_res50), 10)

        # 5. Strict 100 cutoff verification and upper bound clamp against in-memory oracle
        res_100 = fetch_b(target_bid, tenant_id=self._TENANT, limit=100)
        self.assertEqual(len(res_100), 100)
        self.assertEqual([r["event_id"] for r in res_100], expected_top100)

        # res_50 must be exact prefix of res_100
        self.assertEqual([r["event_id"] for r in res_50], [r["event_id"] for r in res_100[:50]])

        # limit=200 must be clamped to max 100
        res_200 = fetch_b(target_bid, tenant_id=self._TENANT, limit=200)
        self.assertEqual(len(res_200), 100)
        self.assertEqual([r["event_id"] for r in res_100], [r["event_id"] for r in res_200])

        # 6. Prove genuine cutoff tie crossing at 100:
        # Group D (20 events at tie_100_dt) spans ranks 90..109; 10 must be in res_100, 10 must be excluded
        tie100_in_res100 = [r["event_id"] for r in res_100 if r["event_id"].startswith("evt-tie100-")]
        self.assertEqual(len(tie100_in_res100), 10)

        # 7. Valid control vs mixed-numeric negative:
        # Querying string "99999" MUST return valid string control "owned-positive-string-both"
        # and MUST DENY / NOT return "owned-negative-mixed-numeric" (NUMERIC runtime_binding_id)
        res_control = fetch_b("99999", tenant_id=self._TENANT, limit=50)
        self.assertEqual([r["event_id"] for r in res_control], ["owned-positive-string-both"])

        # 8. Malformed numeric and boolean types fail closed:
        self.assertEqual(fetch_b("88888", tenant_id=self._TENANT, limit=50), [])
        self.assertEqual(fetch_b("77777", tenant_id=self._TENANT, limit=50), [])
        self.assertEqual(fetch_b("true", tenant_id=self._TENANT, limit=50), [])
        self.assertEqual(fetch_b("True", tenant_id=self._TENANT, limit=50), [])
        self.assertEqual(fetch_b("false", tenant_id=self._TENANT, limit=50), [])
        self.assertEqual(fetch_b("False", tenant_id=self._TENANT, limit=50), [])

        # 9. Dualalias conflict negative: querying conflicted binding returns empty
        res_conflict = fetch_b("rb-foreign-conflict", tenant_id=self._TENANT, limit=50)
        self.assertEqual(res_conflict, [])

        # 10. Non-matching tenant returns empty
        res_wrong_tenant = fetch_b(target_bid, tenant_id="tenant-foreign", limit=50)
        self.assertEqual(res_wrong_tenant, [])

    def test_15_canonical_binding_reader_disjoint_branch_union_all_capacity_and_skew_equivalence(self):
        """Verify UNION ALL equivalence on disjoint branches under realistic skew, noise cardinality, and payload size.

        Specifically exercises the branch-2 path (runtime_binding_id set, binding_id IS NULL)
        corresponding to production runtime-health drift projections (e.g. rb-2480fb4d26884cfdb4d6ed9202172683),
        as well as branch-1 only and mixed branches. Proves exact in-memory oracle equivalence,
        prefix cutoff consistency, deterministic tie-breaking on ingested_seq DESC, and bounded capacity
        well within the original 5s SLA.
        """
        import asyncpg, datetime, hashlib, json, time
        fetch_ev, fetch_b = build_postgres_event_reader(self.dsn, table="telemetry_events")
        target_b2_only = "rb-skew-b2-2480-target"
        target_b1_only = "rb-skew-b1-root-target"
        base_time = datetime.datetime.fromisoformat("2026-09-01T08:00:00+00:00")
        tie_dt = base_time + datetime.timedelta(days=3)

        oracle_b2_rows = []

        async def _seed_skew_capacity():
            nonlocal oracle_b2_rows
            conn = await asyncpg.connect(self.dsn)
            try:
                # 1. Target B2 events (60 events: all with runtime_binding_id set and binding_id IS NULL)
                # Realistic payload ~1.5KB each
                b2_rows = []
                for i in range(60):
                    if 20 <= i < 40:
                        dt = tie_dt  # 20 tie events spanning 50-limit cutoff boundary
                    else:
                        dt = base_time + datetime.timedelta(days=2, minutes=i * 15)
                    eid = f"evt-skew-b2-{i:03d}"
                    payload = {
                        "event_id": eid,
                        "event_type": "runtime_state",
                        "created_at": dt.isoformat(),
                        "runtime_binding_id": target_b2_only,
                        "metadata": {"tenant_id": self._TENANT} if i % 2 == 1 else {},
                        "tenant_id": self._TENANT if i % 2 == 0 else None,
                        "runtime_id": "rt-3b7c2155",
                        "drift_details": {
                            "category": "runtime_health",
                            "evidence": f"drift-evidence-payload-padding-{'z' * 500}",
                        },
                    }
                    b2_rows.append((eid, "runtime_state", dt, json.dumps(payload)))

                # 2. Target B1 events (60 events: all with binding_id set and runtime_binding_id IS NULL)
                b1_rows = []
                for i in range(60):
                    dt = base_time + datetime.timedelta(days=1, minutes=i * 10)
                    eid = f"evt-skew-b1-{i:03d}"
                    payload = {
                        "event_id": eid,
                        "event_type": "heartbeat",
                        "created_at": dt.isoformat(),
                        "binding_id": target_b1_only,
                        "tenant_id": self._TENANT,
                        "runtime_id": "rt-feabfde4",
                        "padding": "x" * 600,
                    }
                    b1_rows.append((eid, "heartbeat", dt, json.dumps(payload)))

                # 3. Realistic noise cardinality:
                # 2000 events with binding_id IS NULL (exercising index selectivity and Branch 2 filter)
                # 1000 events with generic binding_id
                now_dt = datetime.datetime.fromisoformat("2026-10-12T04:00:00+00:00")
                noise_null_b = [
                    (
                        f"evt-noise-nullb-{i}",
                        "heartbeat",
                        now_dt + datetime.timedelta(seconds=i),
                        json.dumps({
                            "event_id": f"evt-noise-nullb-{i}",
                            "event_type": "heartbeat",
                            "created_at": (now_dt + datetime.timedelta(seconds=i)).isoformat(),
                            "tenant_id": self._TENANT,
                            "runtime_id": f"rt-noise-{i % 30}",
                            "noise_blob": "n" * 500,
                        }),
                    )
                    for i in range(2000)
                ]
                noise_generic_b = [
                    (
                        f"evt-noise-genb-{i}",
                        "heartbeat",
                        now_dt + datetime.timedelta(seconds=i),
                        json.dumps({
                            "event_id": f"evt-noise-genb-{i}",
                            "event_type": "heartbeat",
                            "created_at": (now_dt + datetime.timedelta(seconds=i)).isoformat(),
                            "tenant_id": self._TENANT,
                            "binding_id": f"rb-noise-pool-{i % 50}",
                            "noise_blob": "m" * 500,
                        }),
                    )
                    for i in range(1000)
                ]

                all_skew_rows = b2_rows + b1_rows + noise_null_b + noise_generic_b
                await conn.executemany(
                    "INSERT INTO telemetry_events (event_id, event_type, created_at, payload) VALUES ($1, $2, $3, $4::jsonb) ON CONFLICT (event_id) DO NOTHING",
                    all_skew_rows,
                )
                await conn.execute("ANALYZE telemetry_events;")

                # Fetch all valid target B2 events from DB for exact in-memory oracle comparison
                oracle_b2_rows = await conn.fetch(
                    "SELECT event_id, created_at, ingested_seq FROM telemetry_events WHERE payload @> jsonb_build_object('runtime_binding_id', $1::text) AND payload->>'binding_id' IS NULL AND (payload->>'tenant_id' = $2 OR payload->'metadata'->>'tenant_id' = $2)",
                    target_b2_only, self._TENANT,
                )
            finally:
                await conn.close()

        asyncio.run(_seed_skew_capacity())

        # 1. Cold query performance under original 5s deadline budget (proves capacity counter)
        captured: list = []
        with self._recorded_pg_reads(captured):
            res_50_b2 = fetch_b(target_b2_only, tenant_id=self._TENANT, limit=50)
        self._assert_reads_are_indexed(captured)

        # 2. In-memory oracle comparison
        self.assertEqual(len(oracle_b2_rows), 60)
        oracle_sorted = sorted(oracle_b2_rows, key=lambda r: (r["created_at"], r["ingested_seq"]), reverse=True)
        expected_top50 = [r["event_id"] for r in oracle_sorted[:50]]

        # 3. Exact matching of res_50_b2 against oracle top 50
        self.assertEqual(len(res_50_b2), 50)
        self.assertEqual([r["event_id"] for r in res_50_b2], expected_top50)

        # 4. Strict descending order (created_at DESC, ingested_seq DESC)
        for idx in range(len(res_50_b2) - 1):
            curr_item = res_50_b2[idx]
            next_item = res_50_b2[idx + 1]
            curr_key = (curr_item["created_at"], curr_item["ingested_seq"])
            next_key = (next_item["created_at"], next_item["ingested_seq"])
            self.assertGreaterEqual(curr_key, next_key)

        # 5. Deterministic tie-breaking on ingested_seq DESC for identical created_at
        tie_in_50 = [r for r in res_50_b2 if 20 <= int(r["event_id"].split("-")[-1]) < 40]
        self.assertGreater(len(tie_in_50), 0)
        seqs = [r["ingested_seq"] for r in tie_in_50]
        self.assertEqual(seqs, sorted(seqs, reverse=True))

        # 6. Branch 1 only query also proves exact ordering and cutoff
        res_50_b1 = fetch_b(target_b1_only, tenant_id=self._TENANT, limit=50)
        self.assertEqual(len(res_50_b1), 50)
        res_100_b1 = fetch_b(target_b1_only, tenant_id=self._TENANT, limit=100)
        self.assertEqual(len(res_100_b1), 60)  # total 60 events
        self.assertEqual([r["event_id"] for r in res_50_b1], [r["event_id"] for r in res_100_b1[:50]])

        # 7. Non-matching tenant returns empty
        res_foreign = fetch_b(target_b2_only, tenant_id="tenant-foreign", limit=50)
        self.assertEqual(res_foreign, [])

        # 8. Late full-payload join integrity verification
        self.assertTrue(all("drift_details" in r for r in res_50_b2))
        self.assertTrue(all("padding" in r for r in res_50_b1))


class TestPoolRiskLadderStartupBackfill(unittest.TestCase):
    """End-to-end startup replay via main._build_service() using #9448's reader contract."""

    @staticmethod
    def _write_real_b9495a9d_summary(summary_path: Path, events: list[dict[str, Any]]) -> None:
        from services.telemetry import test_pool_risk_snapshot as tprs

        tprs._write_real_b9495a9d_summary(summary_path, events)

    @staticmethod
    def _hosted_history(index: int, idle: bool, *, fill_count: int = 1) -> list[dict[str, Any]]:
        from services.telemetry import test_pool_risk_snapshot as tprs

        return tprs._hosted_shaped_history(index, idle, fill_count=fill_count)

    @staticmethod
    def _catalog_for(events: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        bids = list(dict.fromkeys(e["binding_id"] for e in events))
        tenant_id = events[0]["tenant_id"]
        runtime_id = events[0]["runtime_id"]
        pool_id = events[0]["capital_pool_id"]
        catalog = []
        by_id = {}
        for i, bid in enumerate(bids):
            meta: dict[str, Any] = {"tenant_id": tenant_id, "persona_id": f"persona-{pool_id}"}
            if i > 0:
                meta["replacement_kind"] = "forward"
                meta["replacement_parent_binding_id"] = bids[i - 1]
            item: dict[str, Any] = {
                "binding_id": bid,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": f"persona-{pool_id}",
                "deployment_mode": "paper",
                "deployment_stage": "paper",
                "status": "retired" if i < len(bids) - 1 else "active",
                "metadata": meta,
            }
            if i < len(bids) - 1:
                item["replacement_binding_id"] = bids[i + 1]
            catalog.append(item)
            by_id[bid] = item
        return by_id, catalog

    @staticmethod
    def _fake_binding_store(by_id: dict[str, dict[str, Any]], catalog: list[dict[str, Any]]):
        class _Store:
            def get_binding(self, binding_id: str):
                return by_id.get(binding_id)

            def list_by_pool(self, pool_id: str):
                return list(catalog)

        return _Store()

    @staticmethod
    def _write_frozen_summary(summary_path: Path, events: list[dict[str, Any]]) -> RuntimeSummaryProjectionStore:
        from services.telemetry import pool_risk_snapshot as prs

        fresh = RuntimeSummaryProjectionStore(path=str(summary_path))
        for ev in events:
            fresh.project_event(json.loads(json.dumps(ev)))
        fresh.close()
        raw = json.loads(summary_path.read_text(encoding="utf-8"))
        for item in raw.values():
            item.pop(prs.LADDER_EVIDENCE_KEY, None)
        summary_path.write_text(json.dumps(raw, indent=2, sort_keys=True), encoding="utf-8")
        return fresh

    def _run_startup(
        self,
        tmp_dir: str,
        summary_file: Path,
        binding_events_fn,
        binding_store,
        *,
        inventory_path: Optional[Path] = None,
    ):
        env = {
            "TELEMETRY_STORAGE_DIR": tmp_dir,
            "TELEMETRY_RUNTIME_SUMMARY_STORE": str(summary_file),
            "TELEMETRY_TRADE_EPISODE_PROJECTION_STORE": str(Path(tmp_dir) / "ep_proj.json"),
            "TELEMETRY_TRADE_EPISODE_EVENTS_STORE": str(Path(tmp_dir) / "ep_ev.json"),
            "TELEMETRY_BUFFER_BACKEND": "memory",
            "TELEMETRY_DB_DSN": "postgresql://unused/unused",
            "PANTHEON_RUNTIME_MANAGER_URL": "http://owner.test",
        }
        if inventory_path is not None:
            env["TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH"] = str(inventory_path)
        else:
            env["TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH"] = ""
        with patch.dict(os.environ, env), patch.object(
            _main, "build_postgres_write_fn", return_value=None
        ), patch.object(
            _main, "build_postgres_event_reader", return_value=(lambda *a, **k: None, binding_events_fn)
        ), patch.object(
            _main, "_RuntimeBindingAdapter", return_value=binding_store
        ):
            return _main._build_service()

    def test_build_service_backfills_all_three_hosted_pools_with_idempotent_restart(self):
        from services.telemetry import pool_risk_snapshot as prs

        for index in range(3):
            for idle in (True, False):
                with self.subTest(index=index, idle=idle), tempfile.TemporaryDirectory() as tmp_dir:
                    events = self._hosted_history(index, idle)
                    rt = events[0]["runtime_id"]
                    pool_id = events[0]["capital_pool_id"]
                    bids = list(dict.fromkeys(e["binding_id"] for e in events))
                    expected_map = {e["event_id"]: e["binding_id"] for e in events}
                    by_id, catalog = self._catalog_for(events)
                    summary_file = Path(tmp_dir) / "runtime_summaries.json"
                    fresh_file = Path(tmp_dir) / "fresh.json"
                    fresh = self._write_frozen_summary(fresh_file, events)
                    summary_file.write_text(fresh_file.read_text(encoding="utf-8"), encoding="utf-8")

                    inv_file = Path(tmp_dir) / "inventory.json"
                    inv_file.write_text(
                        json.dumps(
                            {
                                "inventories": [
                                    {
                                        "tenant_id": "tenant-dev",
                                        "runtime_id": rt,
                                        "capital_pool_id": pool_id,
                                        "binding_ids": bids,
                                        "expected_event_bindings": expected_map,
                                    }
                                ]
                            }
                        ),
                        encoding="utf-8",
                    )
                    calls = []

                    def fake_reader(binding_id, tenant_id=None, limit=50):
                        return []

                    def fake_ladder(binding_ids, tenant_id, *, runtime_id, capital_pool_id, expected_event_bindings=None, **_order):
                        calls.append((list(binding_ids), tenant_id, runtime_id, capital_pool_id, expected_event_bindings))
                        if expected_event_bindings == expected_map:
                            return {"complete": True, "events": events}
                        return {"complete": False, "reason": "ladder_coverage_gap"}

                    fake_reader.pool_risk_ladder_events = fake_ladder
                    svc = self._run_startup(
                        tmp_dir,
                        summary_file,
                        fake_reader,
                        self._fake_binding_store(by_id, catalog),
                        inventory_path=inv_file,
                    )
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0], bids)
                    self.assertEqual(calls[0][4], expected_map)

                    served = svc.get_runtime_summary(rt, tenant_id="tenant-dev")
                    served_fresh = fresh.get(rt, tenant_id="tenant-dev")
                    for field in (
                        "pool_risk_snapshots",
                        "pool_observations",
                        "pool_risk_snapshot_retained_days",
                        "pool_drawdown_ladder_history",
                    ):
                        self.assertEqual(served[field], served_fresh[field])
                    self.assertTrue(served["pool_drawdown_ladder_history"]["history_complete"])
                    self.assertNotIn(prs.LADDER_EVIDENCE_KEY, served)
                    self.assertNotIn(prs.POLICY_RESOLVED_DAY_KEY, served)

                    # Second restart is idempotent: 0 reader calls and identical file bytes.
                    after_first = summary_file.read_text(encoding="utf-8")
                    self._run_startup(
                        tmp_dir,
                        summary_file,
                        fake_reader,
                        self._fake_binding_store(by_id, catalog),
                        inventory_path=inv_file,
                    )
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(summary_file.read_text(encoding="utf-8"), after_first)

    def test_build_service_without_inventory_uses_positive_evidence_only(self):
        from services.telemetry import pool_risk_snapshot as prs

        with tempfile.TemporaryDirectory() as tmp_dir:
            events = self._hosted_history(0, True)
            rt = events[0]["runtime_id"]
            # Earlier 12/04 04Z ladder read was purged from summary rows but still retained in DB.
            early_ladder = json.loads(json.dumps(events[0]))
            early_ladder["event_id"] = "early-ladder-1204"
            early_ladder["created_at"] = "2026-12-04T04:00:00Z"
            early_ladder["metadata"]["risk_policy_facts"] = {
                "risk_policy_id": "rp-paper-low-v2",
                "risk_policy_version": "3.0",
                "risk_policy_digest": "3" * 64,
                "gross_limit": 0.10,
                "drawdown_risk_off": 0.05,
                "drawdown_warn": 0.025,
            }
            by_id, catalog = self._catalog_for(events)
            summary_file = Path(tmp_dir) / "runtime_summaries.json"
            self._write_frozen_summary(summary_file, events)
            calls = []

            def fake_reader(*_a, **_k):
                return []

            def fake_ladder(binding_ids, tenant_id, *, runtime_id, capital_pool_id, expected_event_bindings=None, **_order):
                calls.append(expected_event_bindings)
                return {
                    "complete": False,
                    "reason": "ladder_coverage_unverified",
                    "retained_events": [early_ladder, *events],
                }

            fake_reader.pool_risk_ladder_events = fake_ladder
            svc = self._run_startup(
                tmp_dir, summary_file, fake_reader, self._fake_binding_store(by_id, catalog), inventory_path=None
            )
            self.assertEqual(calls, [None])
            served = svc.get_runtime_summary(rt, tenant_id="tenant-dev")
            hist = served["pool_drawdown_ladder_history"]
            self.assertFalse(hist["history_complete"])
            self.assertEqual(hist["first_ladder_day"], "2026-12-04")
            self.assertNotIn(prs.LADDER_EVIDENCE_KEY, served)

    def test_build_service_lineage_and_reader_fault_matrix_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            events = self._hosted_history(1, False)
            rt = events[0]["runtime_id"]
            pool_id = events[0]["capital_pool_id"]
            bids = list(dict.fromkeys(e["binding_id"] for e in events))
            expected_map = {e["event_id"]: e["binding_id"] for e in events}
            by_id, catalog = self._catalog_for(events)
            inv_file = Path(tmp_dir) / "inv.json"
            inv_file.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": bids,
                                "expected_event_bindings": expected_map,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            # Broken catalog variants must never mark history_complete=True.
            bad_missing_retired = (dict(by_id), catalog[1:])
            bad_rollback_edge_cat = json.loads(json.dumps(catalog))
            bad_rollback_edge_cat[-1]["rollback_parent"] = bids[0]
            bad_rollback = ({b["binding_id"]: b for b in bad_rollback_edge_cat}, bad_rollback_edge_cat)
            bad_second_rt_cat = json.loads(json.dumps(catalog)) + [
                dict(catalog[-1], binding_id="rtb-other-rt", runtime_id="rt-other")
            ]
            bad_second_rt = ({b["binding_id"]: b for b in bad_second_rt_cat}, bad_second_rt_cat)
            for label, pair in (
                ("missing_store", None),
                ("missing_retired", bad_missing_retired),
                ("rollback_edge", bad_rollback),
                ("second_runtime", bad_second_rt),
            ):
                with self.subTest(lineage=label):
                    sf = Path(tmp_dir) / f"lin-{label}.json"
                    self._write_frozen_summary(sf, events)

                    def reader(*_a, **_k):
                        return []

                    reader.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": events}
                    bstore = None if pair is None else self._fake_binding_store(*pair)
                    svc = self._run_startup(tmp_dir, sf, reader, bstore, inventory_path=inv_file)
                    hist = svc.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]
                    self.assertFalse(hist["history_complete"])

            # Reader faults & cross-tenant/cross-pool/duplicate payloads fail closed without crashing startup.
            dup_events = [events[0], dict(events[0])]
            foreign_tenant = [dict(events[0], tenant_id="foreign"), *events[1:]]
            foreign_pool = [dict(events[0], capital_pool_id="other-pool"), *events[1:]]
            foreign_rt = [dict(events[0], runtime_id="other-rt"), *events[1:]]
            env_mismatch = [
                dict(events[0], correlation_envelope={"tenant_id": "foreign"}),
                *events[1:],
            ]
            bad_results = [
                ("page_gap", {"complete": False, "reason": "ladder_page_gap"}),
                ("row_limit", {"complete": False, "reason": "ladder_row_limit"}),
                ("byte_limit", {"complete": False, "reason": "ladder_byte_limit"}),
                ("timeout", {"complete": False, "reason": "ladder_timeout"}),
                ("read_failed", {"complete": False, "reason": "ladder_read_failed"}),
                ("dup_event_id", {"complete": True, "events": dup_events}),
                ("cross_tenant", {"complete": True, "events": foreign_tenant}),
                ("cross_pool", {"complete": True, "events": foreign_pool}),
                ("cross_runtime", {"complete": True, "events": foreign_rt}),
                ("envelope_mismatch", {"complete": True, "events": env_mismatch}),
                ("raises_timeout", TimeoutError("deadline")),
                ("raises_runtime", RuntimeError("boom")),
            ]
            for label, outcome in bad_results:
                with self.subTest(fault=label):
                    sf = Path(tmp_dir) / f"fault-{label}.json"
                    self._write_frozen_summary(sf, events)

                    def reader(*_a, **_k):
                        return []

                    def ladder_fault(*_a, _out=outcome, **_k):
                        if isinstance(_out, Exception):
                            raise _out
                        return _out

                    reader.pool_risk_ladder_events = ladder_fault
                    svc = self._run_startup(
                        tmp_dir, sf, reader, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                    )
                    hist = svc.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]
                    self.assertFalse(hist["history_complete"])

            # Recovery after transient fault succeeds on next startup.
            sf_retry = Path(tmp_dir) / "fault-retry.json"
            self._write_frozen_summary(sf_retry, events)
            attempt = {"n": 0}

            def retry_reader(*_a, **_k):
                return []

            def retry_ladder(*_a, **_k):
                attempt["n"] += 1
                if attempt["n"] == 1:
                    raise TimeoutError("transient")
                return {"complete": True, "events": events}

            retry_reader.pool_risk_ladder_events = retry_ladder
            svc1 = self._run_startup(
                tmp_dir, sf_retry, retry_reader, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            self.assertFalse(
                svc1.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]["history_complete"]
            )
            svc2 = self._run_startup(
                tmp_dir, sf_retry, retry_reader, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            self.assertTrue(
                svc2.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]["history_complete"]
            )

    def test_inventory_loader_rejects_malformed_and_tenant_capacity(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_json = Path(tmp_dir) / "bad.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            with patch.dict(os.environ, {"TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH": str(bad_json)}):
                self.assertIsNone(_main._load_pool_risk_ladder_event_inventory())

            cap_json = Path(tmp_dir) / "cap.json"
            cap_json.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-capacity",
                                "runtime_id": "rt-1",
                                "capital_pool_id": "pool-1",
                                "binding_ids": ["b1"],
                                "expected_event_bindings": {"e1": "b1"},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH": str(cap_json)}):
                self.assertIsNone(_main._load_pool_risk_ladder_event_inventory())

            dup_json = Path(tmp_dir) / "dup.json"
            entry = {
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-1",
                "capital_pool_id": "pool-1",
                "binding_ids": ["b1"],
                "expected_event_bindings": {"e1": "b1"},
            }
            dup_json.write_text(json.dumps({"inventories": [entry, entry]}), encoding="utf-8")
            with patch.dict(os.environ, {"TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH": str(dup_json)}):
                self.assertIsNone(_main._load_pool_risk_ladder_event_inventory())

            # Duplicate event_id key in expected_event_bindings JSON must be rejected.
            dup_key_json = Path(tmp_dir) / "dup-key.json"
            dup_key_json.write_text(
                '{"inventories":[{"tenant_id":"tenant-dev","runtime_id":"rt-1","capital_pool_id":"pool-1",'
                '"binding_ids":["b1"],"expected_event_bindings":{"e1":"other","e1":"b1"}}]}',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH": str(dup_key_json)}):
                self.assertIsNone(_main._load_pool_risk_ladder_event_inventory())

            # Unhashable values ([] / {}) must return None (not TypeError) so startup degrades safely.
            for label, bad_val in (("list_val", []), ("dict_val", {})):
                bad_val_json = Path(tmp_dir) / f"{label}.json"
                bad_val_json.write_text(
                    json.dumps(
                        {
                            "inventories": [
                                {
                                    "tenant_id": "tenant-dev",
                                    "runtime_id": "rt-1",
                                    "capital_pool_id": "pool-1",
                                    "binding_ids": ["b1"],
                                    "expected_event_bindings": {"e1": bad_val},
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.dict(os.environ, {"TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH": str(bad_val_json)}):
                    self.assertIsNone(_main._load_pool_risk_ladder_event_inventory())

                # End-to-end: _build_service() still calls backfill_pool_risk_ladder_history in retained-only mode.
                events = self._hosted_history(0, True)
                rt = events[0]["runtime_id"]
                by_id, catalog = self._catalog_for(events)
                sf = Path(tmp_dir) / f"sf-{label}.json"
                self._write_frozen_summary(sf, events)
                seen_expected = []

                def fake_reader(*_a, **_k):
                    return []

                def fake_ladder(binding_ids, tenant_id, *, runtime_id, capital_pool_id, expected_event_bindings=None, **_order):
                    seen_expected.append(expected_event_bindings)
                    return {"complete": False, "reason": "ladder_coverage_unverified", "retained_events": events}

                fake_reader.pool_risk_ladder_events = fake_ladder
                svc = self._run_startup(
                    tmp_dir, sf, fake_reader, self._fake_binding_store(by_id, catalog), inventory_path=bad_val_json
                )
                self.assertEqual(seen_expected, [None])
                self.assertFalse(
                    svc.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]["history_complete"]
                )

    def test_build_service_repairs_real_b9495a9d_never_filled_and_respects_lineage(self):
        from datetime import date
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs

        with tempfile.TemporaryDirectory() as tmp_dir:
            # 1A: real b9495a9d 12/08 04Z/06Z + 5 days + 14 days v4 (fill_count=0) repaired by _build_service().
            days = tprs._trading_days_from(date(2026, 12, 8), 20)
            rt = "rt-3252fa75"
            pool_id = "pool-0"
            ev_04z = tprs._ladder_event(
                "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                created="2026-12-08T04:00:00Z", event_id="e-04z",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
            )
            ev_06z = tprs._ladder_event(
                "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                created="2026-12-08T06:00:00Z", event_id="e-06z",
                version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
            )
            events_1a = [
                ev_04z,
                ev_06z,
                *[
                    tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                                       version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0)
                    for i, d in enumerate(days[1:6], start=1)
                ],
                *[
                    tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                                       version="4.0", digest="4" * 64, risk_off=0.05, warn=0.025, fill_count=0)
                    for i, d in enumerate(days[6:], start=6)
                ],
            ]
            bids_1a = ["rtb-paper-001"]
            inv_1a = Path(tmp_dir) / "inv-1a.json"
            inv_1a.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": bids_1a,
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in events_1a},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            sf_1a = Path(tmp_dir) / "sf-1a.json"
            self._write_real_b9495a9d_summary(sf_1a, events_1a)
            by_id_1a, cat_1a = self._catalog_for(events_1a)

            def reader_1a(*_a, **_k):
                return []

            reader_1a.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": events_1a}
            svc_1a = self._run_startup(
                tmp_dir, sf_1a, reader_1a, self._fake_binding_store(by_id_1a, cat_1a), inventory_path=inv_1a
            )
            served_1a = svc_1a.get_runtime_summary(rt, tenant_id="tenant-dev")
            self.assertEqual(served_1a["pool_drawdown_ladder_history"]["first_ladder_day"], "2026-12-08")
            self.assertTrue(all(r["drawdown_limit"] is None for r in served_1a["pool_risk_snapshots"][:6]))

            # 1B: real b9495a9d hosted-shaped fill_count=0 repaired to first_ladder_day=2026-12-07 & idempotent restart.
            events_1b = self._hosted_history(0, True, fill_count=0)
            rt_1b = events_1b[0]["runtime_id"]
            pool_1b = events_1b[0]["capital_pool_id"]
            bids_1b = list(dict.fromkeys(e["binding_id"] for e in events_1b))
            inv_1b = Path(tmp_dir) / "inv-1b.json"
            inv_1b.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt_1b,
                                "capital_pool_id": pool_1b,
                                "binding_ids": bids_1b,
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in events_1b},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            sf_1b = Path(tmp_dir) / "sf-1b.json"
            self._write_real_b9495a9d_summary(sf_1b, events_1b)
            by_id_1b, cat_1b = self._catalog_for(events_1b)
            calls_1b = []

            def reader_1b(*_a, **_k):
                return []

            def ladder_1b(*a, **k):
                calls_1b.append(1)
                return {"complete": True, "events": events_1b}

            reader_1b.pool_risk_ladder_events = ladder_1b
            svc_1b = self._run_startup(
                tmp_dir, sf_1b, reader_1b, self._fake_binding_store(by_id_1b, cat_1b), inventory_path=inv_1b
            )
            served_1b = svc_1b.get_runtime_summary(rt_1b, tenant_id="tenant-dev")
            self.assertEqual(served_1b["pool_drawdown_ladder_history"]["first_ladder_day"], "2026-12-07")
            self.assertTrue(served_1b["pool_drawdown_ladder_history"]["history_complete"])
            self.assertEqual(len(calls_1b), 1)
            self._run_startup(
                tmp_dir, sf_1b, reader_1b, self._fake_binding_store(by_id_1b, cat_1b), inventory_path=inv_1b
            )
            self.assertEqual(len(calls_1b), 1)

            # Finding 2: current-only catalog+inventory when ledger_book lists [retired, current] stays incomplete.
            lin_days = tprs._trading_days_from(date(2026, 11, 27), 20)
            lin_events = []
            for i, d in enumerate(lin_days):
                lad = i >= 6
                ev = tprs._ladder_event(
                    "idle", rt, i, d, binding="rtb-current", pool=pool_id, tenant="tenant-dev",
                    version="3.0" if lad else "2.0",
                    digest=("3" if lad else "2") * 64,
                    risk_off=0.05 if lad else None,
                    warn=0.025 if lad else None,
                )
                ev["metadata"]["account_facts"]["binding_lineage"] = ["rtb-retired", "rtb-current"]
                lin_events.append(ev)
            sf_lin = Path(tmp_dir) / "sf-lin.json"
            self._write_real_b9495a9d_summary(sf_lin, lin_events)
            by_cur, cat_cur = self._catalog_for(lin_events)
            inv_cur = Path(tmp_dir) / "inv-cur.json"
            inv_cur.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": ["rtb-current"],
                                "expected_event_bindings": {e["event_id"]: "rtb-current" for e in lin_events},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            def reader_lin(*_a, **_k):
                return []

            reader_lin.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": lin_events}
            svc_lin = self._run_startup(
                tmp_dir, sf_lin, reader_lin, self._fake_binding_store(by_cur, cat_cur), inventory_path=inv_cur
            )
            self.assertFalse(
                svc_lin.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]["history_complete"]
            )
            self.assertNotIn(prs.POLICY_OBSERVED_AT_KEY, svc_lin.get_runtime_summary(rt, tenant_id="tenant-dev"))

            # When catalog + inventory + reader prove [rtb-retired, rtb-current], history_complete becomes True.
            retired_ev = tprs._ladder_event(
                "idle", rt, 0, lin_days[0], binding="rtb-retired", pool=pool_id, tenant="tenant-dev",
                created="2026-11-27T01:00:00Z", event_id="ret-lin-0",
                version="2.0", digest="2" * 64, risk_off=None, warn=None,
            )
            full_lin_events = [retired_ev, *lin_events]
            by_full_lin, cat_full_lin = self._catalog_for(full_lin_events)
            inv_full_lin = Path(tmp_dir) / "inv-full-lin.json"
            inv_full_lin.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": ["rtb-retired", "rtb-current"],
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in full_lin_events},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            sf_full_lin = Path(tmp_dir) / "sf-full-lin.json"
            self._write_real_b9495a9d_summary(sf_full_lin, lin_events)

            def reader_full_lin(*_a, **_k):
                return []

            reader_full_lin.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": full_lin_events}
            svc_full_lin = self._run_startup(
                tmp_dir, sf_full_lin, reader_full_lin, self._fake_binding_store(by_full_lin, cat_full_lin),
                inventory_path=inv_full_lin,
            )
            self.assertTrue(
                svc_full_lin.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]["history_complete"]
            )

    def test_build_service_round2_findings_1_to_4(self):
        from datetime import date
        from services.telemetry import test_pool_risk_snapshot as tprs

        with tempfile.TemporaryDirectory() as tmp_dir:
            days = tprs._trading_days_from(date(2026, 12, 8), 20)

            # Finding 1: real b9495a9d + no inventory (retained_events missing 06Z / 07Z).
            for label, mode, fc, c1, c2, v_rest in (
                ("fc0", "idle", 0, "2026-12-08T04:00:00Z", "2026-12-08T06:00:00Z", "4.0"),
                ("fc1", "idle", 1, "2026-12-08T06:00:00Z", "2026-12-08T07:00:00Z", "3.0"),
                ("val", "valuation", 1, "2026-12-08T06:00:00Z", "2026-12-08T07:00:00Z", "3.0"),
            ):
                with self.subTest(finding="1", case=label):
                    rt = "rt-3252fa75" if mode == "idle" else "rt-paper-001"
                    pool_id = "pool-0"
                    ev1 = tprs._ladder_event(
                        mode, rt, 0, days[0], created=c1, event_id=f"r2f1-{label}-1",
                        pool=pool_id, tenant="tenant-dev", version="3.0", digest="3" * 64,
                        risk_off=0.05, warn=0.025, fill_count=fc,
                    )
                    ev2 = tprs._ladder_event(
                        mode, rt, 0, days[0], created=c2, event_id=f"r2f1-{label}-2",
                        pool=pool_id, tenant="tenant-dev", version="3.0", digest="3" * 64,
                        risk_off=None, warn=None, fill_count=fc,
                    )
                    rest = [
                        tprs._ladder_event(
                            mode, rt, i, d, pool=pool_id, tenant="tenant-dev",
                            version=v_rest, digest=("4" if v_rest == "4.0" else "3") * 64,
                            risk_off=0.05, warn=0.025, fill_count=fc,
                        )
                        for i, d in enumerate(days[1:], start=1)
                    ]
                    all_ev = [ev1, ev2, *rest]
                    ret_ev = [ev1, *rest]
                    sf = Path(tmp_dir) / f"r2f1-{label}.json"
                    self._write_real_b9495a9d_summary(sf, all_ev)
                    by_id, catalog = self._catalog_for(all_ev)

                    def r1(*_a, **_k):
                        return []

                    r1.pool_risk_ladder_events = lambda *a, _ret=ret_ev, **k: {
                        "complete": False,
                        "reason": "ladder_coverage_unverified",
                        "retained_events": _ret,
                    }
                    svc = self._run_startup(tmp_dir, sf, r1, self._fake_binding_store(by_id, catalog), inventory_path=None)
                    served = svc.get_runtime_summary(rt, tenant_id="tenant-dev")
                    self.assertFalse(served["pool_drawdown_ladder_history"]["history_complete"])
                    self.assertIsNone(served["pool_risk_snapshots"][0]["drawdown_limit"])

            # Finding 2: complete inventory, 12/09 08Z late valuation as-of 12/08 must not fill 12/09.
            rt2, pool2 = "rt-paper-001", "pool-2"
            ev_1208 = tprs._ladder_event(
                "valuation", rt2, 0, days[0], created="2026-12-08T06:00:00Z", event_id="r2f2-1208",
                pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
            )
            ev_1209_miss = tprs._ladder_event(
                "valuation", rt2, 1, days[1], created="2026-12-09T06:00:00Z", event_id="r2f2-1209-miss",
                pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64, risk_off=None, warn=None,
            )
            ev_1209_late = tprs._ladder_event(
                "valuation", rt2, 2, days[0], created="2026-12-09T08:00:00Z", event_id="r2f2-1209-late",
                pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
            )
            ev_1209_late["metadata"]["valuation_as_of"] = f"{days[0].isoformat()}T05:30:00Z"
            ev_1209_late["metadata"]["mark_refs"][0]["as_of"] = f"{days[0].isoformat()}T05:30:00Z"
            ev_1209_late["metrics"]["pnl_as_of"] = f"{days[0].isoformat()}T05:30:00Z"
            ev_1209_late["pnl_as_of"] = f"{days[0].isoformat()}T05:30:00Z"
            rest2 = [
                tprs._ladder_event(
                    "valuation", rt2, i, d, created=f"{d.isoformat()}T06:00:00Z", event_id=f"r2f2-{d}",
                    pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
                )
                for i, d in enumerate(days[2:], start=2)
            ]
            ev2_all = [ev_1208, ev_1209_miss, ev_1209_late, *rest2]
            sf2 = Path(tmp_dir) / "r2f2.json"
            self._write_real_b9495a9d_summary(sf2, ev2_all)
            by2, cat2 = self._catalog_for(ev2_all)
            inv2 = Path(tmp_dir) / "inv2.json"
            inv2.write_text(
                json.dumps({
                    "inventories": [{
                        "tenant_id": "tenant-dev",
                        "runtime_id": rt2,
                        "capital_pool_id": pool2,
                        "binding_ids": ["rtb-paper-001"],
                        "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in ev2_all},
                    }]
                }),
                encoding="utf-8",
            )

            def r2(*_a, **_k):
                return []

            r2.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": ev2_all}
            svc2 = self._run_startup(tmp_dir, sf2, r2, self._fake_binding_store(by2, cat2), inventory_path=inv2)
            rows2 = {r["as_of"]: r for r in svc2.get_runtime_summary(rt2, tenant_id="tenant-dev")["pool_risk_snapshots"]}
            self.assertEqual(rows2["2026-12-08"]["drawdown_limit"], 0.05)
            self.assertIsNone(rows2["2026-12-09"]["drawdown_limit"])

            # Finding 3: A 12/08 .05, B effective 12/09 01Z first snapshot 12/11 missing thresholds.
            rt3, pool3 = "rt-3252fa75", "pool-3"
            ev3_a = tprs._ladder_event(
                "idle", rt3, 0, date(2026, 12, 8), binding="rtb-a", created="2026-12-08T06:00:00Z",
                event_id="r2f3-a", pool=pool3, tenant="tenant-dev", version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=0,
            )
            ev3_b = tprs._ladder_event(
                "idle", rt3, 1, date(2026, 12, 11), binding="rtb-b", created="2026-12-11T06:00:00Z",
                effective_at="2026-12-09T01:00:00Z", event_id="r2f3-b", pool=pool3, tenant="tenant-dev",
                version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=0,
            )
            ev3_all = [ev3_a, ev3_b]
            sf3 = Path(tmp_dir) / "r2f3.json"
            self._write_real_b9495a9d_summary(sf3, ev3_all)
            by3, cat3 = self._catalog_for(ev3_all)
            by3["rtb-b"]["metadata"]["runtime_binding_effective_at"] = "2026-12-09T01:00:00Z"
            inv3 = Path(tmp_dir) / "inv3.json"
            inv3.write_text(
                json.dumps({
                    "inventories": [{
                        "tenant_id": "tenant-dev",
                        "runtime_id": rt3,
                        "capital_pool_id": pool3,
                        "binding_ids": ["rtb-a", "rtb-b"],
                        "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in ev3_all},
                    }]
                }),
                encoding="utf-8",
            )

            def r3(*_a, **_k):
                return []

            r3.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": ev3_all}
            svc3 = self._run_startup(tmp_dir, sf3, r3, self._fake_binding_store(by3, cat3), inventory_path=inv3)
            rows3 = {r["as_of"]: r for r in svc3.get_runtime_summary(rt3, tenant_id="tenant-dev")["pool_risk_snapshots"]}
            self.assertEqual(rows3["2026-12-08"]["drawdown_limit"], 0.05)
            self.assertIsNone(rows3["2026-12-09"]["drawdown_limit"])
            self.assertIsNone(rows3["2026-12-10"]["drawdown_limit"])

            # Finding 4: malformed _retired_binding_ids="rtb-retired" with current-only catalog stays incomplete.
            f4_days = tprs._trading_days_from(date(2026, 11, 27), 20)
            rt4, pool4 = "rt-3252fa75", "pool-4"
            ev4_all = [
                tprs._ladder_event(
                    "idle", rt4, i, d, binding="rtb-current", pool=pool4, tenant="tenant-dev",
                    version="3.0" if i >= 6 else "2.0", digest=("3" if i >= 6 else "2") * 64,
                    risk_off=0.05 if i >= 6 else None, warn=0.025 if i >= 6 else None,
                )
                for i, d in enumerate(f4_days)
            ]
            sf4 = Path(tmp_dir) / "r2f4.json"
            self._write_real_b9495a9d_summary(sf4, ev4_all)
            raw4 = json.loads(sf4.read_text(encoding="utf-8"))
            for item in raw4.values():
                item["_retired_binding_ids"] = "rtb-retired"
            sf4.write_text(json.dumps(raw4, indent=2, sort_keys=True), encoding="utf-8")
            by4, cat4 = self._catalog_for(ev4_all)
            inv4 = Path(tmp_dir) / "inv4.json"
            inv4.write_text(
                json.dumps({
                    "inventories": [{
                        "tenant_id": "tenant-dev",
                        "runtime_id": rt4,
                        "capital_pool_id": pool4,
                        "binding_ids": ["rtb-current"],
                        "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in ev4_all},
                    }]
                }),
                encoding="utf-8",
            )

            def r4(*_a, **_k):
                return []

            r4.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": ev4_all}
            svc4 = self._run_startup(tmp_dir, sf4, r4, self._fake_binding_store(by4, cat4), inventory_path=inv4)
            self.assertFalse(
                svc4.get_runtime_summary(rt4, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]["history_complete"]
            )

    def test_build_service_round3_findings_1_to_5(self):
        from datetime import date
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs

        def _inv_file(tmp_dir: str, name: str, rt: str, pool_id: str, bids: list[str], events: list[dict]) -> Path:
            p = Path(tmp_dir) / name
            p.write_text(
                json.dumps({
                    "inventories": [{
                        "tenant_id": "tenant-dev",
                        "runtime_id": rt,
                        "capital_pool_id": pool_id,
                        "binding_ids": bids,
                        "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in events},
                    }]
                }),
                encoding="utf-8",
            )
            return p

        with tempfile.TemporaryDirectory() as tmp_dir:
            days = tprs._trading_days_from(date(2026, 12, 8), 20)

            # Finding 1: only d19 event, revision=1 backfill in b9495a9d; test no-inv, empty-inv, reader-fail, restart.
            rt1, pool1 = "rt-3252fa75", "pool-r3f1"
            ev_d19 = tprs._ladder_event(
                "idle", rt1, 19, days[19], effective_at="2026-12-08T01:00:00Z",
                created=f"{days[19].isoformat()}T06:00:00Z", event_id="r3f1-d19",
                pool=pool1, tenant="tenant-dev", version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=0,
            )
            by1, cat1 = self._catalog_for([ev_d19])
            empty_inv = Path(tmp_dir) / "inv-r3f1-empty.json"
            empty_inv.write_text(json.dumps({"inventories": []}), encoding="utf-8")
            for label, inv_p, ladder_fn in (
                ("no_inventory", None, lambda *a, **k: {"complete": False, "reason": "ladder_coverage_unverified", "retained_events": [ev_d19]}),
                ("empty_inventory", empty_inv, lambda *a, **k: {"complete": False, "reason": "ladder_coverage_unverified", "retained_events": [ev_d19]}),
                ("reader_error", None, lambda *a, **k: {"complete": False, "reason": "ladder_read_failed"}),
            ):
                with self.subTest(finding="1", mode=label):
                    sf1 = Path(tmp_dir) / f"r3f1-{label}.json"
                    self._write_real_b9495a9d_summary(sf1, [ev_d19])

                    def r1(*_a, **_k):
                        return []

                    r1.pool_risk_ladder_events = ladder_fn
                    svc1 = self._run_startup(tmp_dir, sf1, r1, self._fake_binding_store(by1, cat1), inventory_path=inv_p)
                    served1 = svc1.get_runtime_summary(rt1, tenant_id="tenant-dev")
                    self.assertFalse(served1["pool_drawdown_ladder_history"]["history_complete"])
                    self.assertTrue(all(r["drawdown_limit"] is None for r in served1["pool_risk_snapshots"]))
                    # Restart without inventory keeps failing closed.
                    svc1b = self._run_startup(tmp_dir, sf1, r1, self._fake_binding_store(by1, cat1), inventory_path=None)
                    served1b = svc1b.get_runtime_summary(rt1, tenant_id="tenant-dev")
                    self.assertFalse(served1b["pool_drawdown_ladder_history"]["history_complete"])
                    self.assertTrue(all(r["drawdown_limit"] is None for r in served1b["pool_risk_snapshots"]))

            # Finding 2: d0 .05, d1 04Z missing, d2 gap, d3..19 .05 (and counterexample d0 04Z .05).
            rt2, pool2 = "rt-3252fa75", "pool-r3f2"
            start_at = f"{days[0].isoformat()}T00:00:00Z"
            ev2a = [
                tprs._ladder_event("idle", rt2, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T06:00:00Z",
                                   event_id="r3f2a-d0", pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64,
                                   risk_off=0.05, warn=0.025, fill_count=0),
                tprs._ladder_event("idle", rt2, 1, days[1], effective_at=start_at, created=f"{days[1].isoformat()}T04:00:00Z",
                                   event_id="r3f2a-d1", pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64,
                                   risk_off=None, warn=None, fill_count=0),
                *[
                    tprs._ladder_event("idle", rt2, i, d, effective_at=start_at, created=f"{d.isoformat()}T06:00:00Z",
                                       event_id=f"r3f2a-d{i}", pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64,
                                       risk_off=0.05, warn=0.025, fill_count=0)
                    for i, d in enumerate(days[3:], start=3)
                ],
            ]
            sf2a = Path(tmp_dir) / "r3f2a.json"
            self._write_real_b9495a9d_summary(sf2a, ev2a)
            by2a, cat2a = self._catalog_for(ev2a)
            inv2a = _inv_file(tmp_dir, "inv-r3f2a.json", rt2, pool2, ["rtb-paper-001"], ev2a)

            def r2a(*_a, **_k):
                return []

            r2a.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": ev2a}
            svc2a = self._run_startup(tmp_dir, sf2a, r2a, self._fake_binding_store(by2a, cat2a), inventory_path=inv2a)
            snaps2a = svc2a.get_runtime_summary(rt2, tenant_id="tenant-dev")["pool_risk_snapshots"]
            self.assertEqual(snaps2a[0]["drawdown_limit"], 0.05)
            self.assertIsNone(snaps2a[1]["drawdown_limit"])
            self.assertIsNone(snaps2a[2]["drawdown_limit"])
            self.assertTrue(all(r["drawdown_limit"] == 0.05 for r in snaps2a[3:]))

            ev2b = [
                tprs._ladder_event("idle", rt2, 0, days[0], effective_at=start_at, created=f"{days[0].isoformat()}T04:00:00Z",
                                   event_id="r3f2b-d0", pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64,
                                   risk_off=0.05, warn=0.025, fill_count=0),
                *[
                    tprs._ladder_event("idle", rt2, i, d, effective_at=start_at, created=f"{d.isoformat()}T06:00:00Z",
                                       event_id=f"r3f2b-d{i}", pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64,
                                       risk_off=0.05, warn=0.025, fill_count=0)
                    for i, d in enumerate(days[3:], start=3)
                ],
            ]
            sf2b = Path(tmp_dir) / "r3f2b.json"
            self._write_real_b9495a9d_summary(sf2b, ev2b)
            by2b, cat2b = self._catalog_for(ev2b)
            inv2b = _inv_file(tmp_dir, "inv-r3f2b.json", rt2, pool2, ["rtb-paper-001"], ev2b)

            def r2b(*_a, **_k):
                return []

            r2b.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": ev2b}
            svc2b = self._run_startup(tmp_dir, sf2b, r2b, self._fake_binding_store(by2b, cat2b), inventory_path=inv2b)
            snaps2b = svc2b.get_runtime_summary(rt2, tenant_id="tenant-dev")["pool_risk_snapshots"]
            self.assertTrue(all(r["drawdown_limit"] == 0.05 for r in snaps2b))

            # Finding 3: fc=1 d0 06Z idle .05 + d0 07Z pnl_snapshot _unavail + d1..19 valuation .05.
            rt3, pool3 = "rt-paper-001", "pool-r3f3"
            ev3_val = tprs._ladder_event("valuation", rt3, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z",
                                         event_id="r3f3-d0-val", pool=pool3, tenant="tenant-dev",
                                         version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
            ev3_val["metadata"]["risk_policy_facts"] = {"unavailable_reason": "CapitalPoolReadError"}
            ev3 = [
                tprs._ladder_event("idle", rt3, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
                                   event_id="r3f3-d0-idle", pool=pool3, tenant="tenant-dev",
                                   version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1),
                ev3_val,
                *[
                    tprs._ladder_event("valuation", rt3, i, d, created=f"{d.isoformat()}T06:00:00Z",
                                       event_id=f"r3f3-d{i}", pool=pool3, tenant="tenant-dev",
                                       version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    for i, d in enumerate(days[1:], start=1)
                ],
            ]
            sf3 = Path(tmp_dir) / "r3f3.json"
            self._write_real_b9495a9d_summary(sf3, ev3)
            by3, cat3 = self._catalog_for(ev3)
            inv3 = _inv_file(tmp_dir, "inv-r3f3.json", rt3, pool3, ["rtb-paper-001"], ev3)

            def r3(*_a, **_k):
                return []

            r3.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": ev3}
            svc3 = self._run_startup(tmp_dir, sf3, r3, self._fake_binding_store(by3, cat3), inventory_path=inv3)
            d0_3 = svc3.get_runtime_summary(rt3, tenant_id="tenant-dev")["pool_risk_snapshots"][0]
            self.assertEqual(d0_3["drawdown_limit"], 0.05)
            self.assertEqual(d0_3["policy_unavailable"]["reason"], "CapitalPoolReadError")

            # Finding 4: d0 06Z A .05, B effective 07Z, d0 08Z B _unavail, d1..19 B .05 (no cross-binding merge).
            rt4, pool4 = "rt-paper-001", "pool-r3f4"
            eff_b = f"{days[0].isoformat()}T07:00:00Z"
            ev4_b0 = tprs._ladder_event("idle", rt4, 0, days[0], binding="rtb-b", effective_at=eff_b,
                                        created=f"{days[0].isoformat()}T08:00:00Z", event_id="r3f4-b0",
                                        pool=pool4, tenant="tenant-dev", version="3.0", digest="3" * 64,
                                        risk_off=0.05, warn=0.025, fill_count=1)
            ev4_b0["metadata"]["risk_policy_facts"] = {"unavailable_reason": "CapitalPoolReadError"}
            ev4 = [
                tprs._ladder_event("idle", rt4, 0, days[0], binding="rtb-a", created=f"{days[0].isoformat()}T06:00:00Z",
                                   event_id="r3f4-a0", pool=pool4, tenant="tenant-dev", version="3.0", digest="3" * 64,
                                   risk_off=0.05, warn=0.025, fill_count=1),
                ev4_b0,
                *[
                    tprs._ladder_event("idle", rt4, i, d, binding="rtb-b", effective_at=eff_b,
                                       created=f"{d.isoformat()}T06:00:00Z", event_id=f"r3f4-b{i}",
                                       pool=pool4, tenant="tenant-dev", version="3.0", digest="3" * 64,
                                       risk_off=0.05, warn=0.025, fill_count=1)
                    for i, d in enumerate(days[1:], start=1)
                ],
            ]
            sf4 = Path(tmp_dir) / "r3f4.json"
            self._write_real_b9495a9d_summary(sf4, ev4)
            by4, cat4 = self._catalog_for(ev4)
            by4["rtb-b"]["metadata"]["runtime_binding_effective_at"] = eff_b
            inv4 = _inv_file(tmp_dir, "inv-r3f4.json", rt4, pool4, ["rtb-a", "rtb-b"], ev4)

            def r4(*_a, **_k):
                return []

            r4.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": ev4}
            svc4 = self._run_startup(tmp_dir, sf4, r4, self._fake_binding_store(by4, cat4), inventory_path=inv4)
            served4 = svc4.get_runtime_summary(rt4, tenant_id="tenant-dev")
            self.assertIsNone(served4["pool_risk_snapshots"][0]["drawdown_limit"])
            self.assertEqual(served4["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"], "CapitalPoolReadError")
            self.assertFalse(served4["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"])

            # Finding 5: b9495a9d d0 07Z missing -> startup -> live d0 06Z .05 -> restart (retained=[06Z,07Z]) -> d1 hb.
            for fc in (0, 1):
                with self.subTest(finding="5", fill_count=fc):
                    rt5, pool5 = "rt-3252fa75", f"pool-r3f5-{fc}"
                    ev5_06 = tprs._ladder_event("idle", rt5, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
                                                event_id=f"r3f5-{fc}-06", pool=pool5, tenant="tenant-dev",
                                                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=fc)
                    ev5_07 = tprs._ladder_event("idle", rt5, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z",
                                                event_id=f"r3f5-{fc}-07", pool=pool5, tenant="tenant-dev",
                                                version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=fc)
                    hb5_d1 = {
                        "event_id": f"r3f5-{fc}-hb1",
                        "event_type": "heartbeat",
                        "created_at": f"{days[1].isoformat()}T06:00:00Z",
                        "tenant_id": "tenant-dev",
                        "runtime_id": rt5,
                        "binding_id": "rtb-paper-001",
                        "capital_pool_id": pool5,
                        "deployment_stage": "paper",
                        "execution_mode": "paper",
                        "metrics": {},
                        "metadata": {},
                    }
                    sf5 = Path(tmp_dir) / f"r3f5-{fc}.json"
                    self._write_real_b9495a9d_summary(sf5, [ev5_07])
                    by5, cat5 = self._catalog_for([ev5_07])

                    def r5a(*_a, **_k):
                        return []

                    r5a.pool_risk_ladder_events = lambda *a, _ev=[ev5_07], **k: {
                        "complete": False, "reason": "ladder_coverage_unverified", "retained_events": _ev,
                    }
                    svc5a = self._run_startup(tmp_dir, sf5, r5a, self._fake_binding_store(by5, cat5), inventory_path=None)
                    svc5a._runtime_summary_store.project_event(json.loads(json.dumps(ev5_06)))
                    svc5a._runtime_summary_store.close()

                    def r5b(*_a, **_k):
                        return []

                    r5b.pool_risk_ladder_events = lambda *a, _ev=[ev5_06, ev5_07], **k: {
                        "complete": False, "reason": "ladder_coverage_unverified", "retained_events": _ev,
                    }
                    svc5b = self._run_startup(tmp_dir, sf5, r5b, self._fake_binding_store(by5, cat5), inventory_path=None)
                    svc5b._runtime_summary_store.project_event(hb5_d1)
                    served5 = svc5b.get_runtime_summary(rt5, tenant_id="tenant-dev")
                    self.assertEqual([r["drawdown_limit"] for r in served5["pool_risk_snapshots"]], [None, None])
                    self.assertFalse(served5["pool_drawdown_ladder_history"]["history_complete"])
                    self.assertNotIn(prs.POLICY_HISTORY_KEY, served5)

    def test_build_service_round4_findings_1_2_3(self):
        from datetime import date
        from services.control_plane.persona import pool_policy
        from services.telemetry import test_pool_risk_snapshot as tprs

        policy = pool_policy.load_policy()
        dev_check = tprs._load_daily_check()
        parent_check = tprs._load_parent_acceptance_check()

        def _assert_probes(served, session_day, *, verdict, exit_code):
            import io
            from contextlib import redirect_stdout
            import pytest
            health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
            for check in (dev_check, parent_check):
                if check is None:
                    continue
                mp = pytest.MonkeyPatch()
                try:
                    with redirect_stdout(io.StringIO()):
                        report, code = tprs._run_daily_main(mp, check, served, health, session_day)
                finally:
                    mp.undo()
                self.assertEqual((report["verdict"], code), (verdict, exit_code))

        with tempfile.TemporaryDirectory() as tmp_dir:
            days = tprs._trading_days_from(date(2026, 12, 8), 20)

            # Finding 2: d19-only idle fc=0 (b9495a9d wrote 20 rows all .05).
            rt2, pool2 = "rt-3252fa75", "pool-r4f2"
            ev_d19 = tprs._ladder_event(
                "idle", rt2, 19, days[19], effective_at="2026-12-08T01:00:00Z",
                created=f"{days[19].isoformat()}T06:00:00Z", event_id="r4f2-d19",
                pool=pool2, tenant="tenant-dev", version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=0,
            )
            by2, cat2 = self._catalog_for([ev_d19])

            # 2a: 65 _retired_binding_ids — must NOT call inventory or reader, must fail closed.
            sf2a = Path(tmp_dir) / "r4f2-65.json"
            self._write_real_b9495a9d_summary(sf2a, [ev_d19])
            raw2a = json.loads(sf2a.read_text(encoding="utf-8"))
            for item in raw2a.values():
                item["_retired_binding_ids"] = [f"ret-{i}" for i in range(65)]
            sf2a.write_text(json.dumps(raw2a), encoding="utf-8")
            inv_calls_2a, reader_calls_2a = [], []

            def r2a(*_a, **_k):
                return []

            r2a.pool_risk_ladder_events = lambda *a, **k: reader_calls_2a.append(1) or {"complete": True, "events": []}
            with patch(
                "services.telemetry.main._load_pool_risk_ladder_event_inventory",
                return_value=lambda **_k: inv_calls_2a.append(1) or {},
            ):
                svc2a = self._run_startup(tmp_dir, sf2a, r2a, self._fake_binding_store(by2, cat2), inventory_path=None)
            self.assertEqual(inv_calls_2a, [])
            self.assertEqual(reader_calls_2a, [])
            served2a = svc2a.get_runtime_summary(rt2, tenant_id="tenant-dev")
            self.assertFalse(served2a["pool_drawdown_ladder_history"]["history_complete"])
            self.assertTrue(all(r["drawdown_limit"] is None for r in served2a["pool_risk_snapshots"]))
            _assert_probes(served2a, days[-1], verdict="failed", exit_code=1)

            # 2b: missing ladder reader (no pool_risk_ladder_events attribute and None).
            for mode_name, reader_obj in (("no_attr", lambda *_a, **_k: []), ("none", None)):
                with self.subTest(finding="2b", reader=mode_name):
                    sf2b = Path(tmp_dir) / f"r4f2-{mode_name}.json"
                    self._write_real_b9495a9d_summary(sf2b, [ev_d19])
                    svc2b = self._run_startup(tmp_dir, sf2b, reader_obj, self._fake_binding_store(by2, cat2), inventory_path=None)
                    served2b = svc2b.get_runtime_summary(rt2, tenant_id="tenant-dev")
                    self.assertFalse(served2b["pool_drawdown_ladder_history"]["history_complete"])
                    self.assertTrue(all(r["drawdown_limit"] is None for r in served2b["pool_risk_snapshots"]))
                    _assert_probes(served2b, days[-1], verdict="failed", exit_code=1)

            # 2c: 50000-layer nested JSON array inventory (100000 B, JSON RecursionError).
            sf2c = Path(tmp_dir) / "r4f2-deep.json"
            self._write_real_b9495a9d_summary(sf2c, [ev_d19])
            deep_inv = Path(tmp_dir) / "inv-deep.json"
            deep_inv.write_text("[" * 50000 + "]" * 50000, encoding="utf-8")
            with patch.dict(os.environ, {"TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH": str(deep_inv)}):
                self.assertIsNone(_main._load_pool_risk_ladder_event_inventory())

            def r2c(*_a, **_k):
                return []

            r2c.pool_risk_ladder_events = lambda *a, **k: {"complete": False, "reason": "ladder_coverage_unverified", "retained_events": [ev_d19]}
            svc2c = self._run_startup(tmp_dir, sf2c, r2c, self._fake_binding_store(by2, cat2), inventory_path=deep_inv)
            served2c = svc2c.get_runtime_summary(rt2, tenant_id="tenant-dev")
            self.assertFalse(served2c["pool_drawdown_ladder_history"]["history_complete"])
            self.assertTrue(all(r["drawdown_limit"] is None for r in served2c["pool_risk_snapshots"]))
            _assert_probes(served2c, days[-1], verdict="failed", exit_code=1)

            # Finding 1 via _run_startup without inventory (fc=1 idle/valuation d0 07Z missing -> 06Z .05).
            for mode in ("idle", "valuation"):
                with self.subTest(finding="1", mode=mode):
                    rt1, pool1 = "rt-3252fa75" if mode == "idle" else "rt-paper-001", f"pool-r4f1-{mode}"
                    ev07 = tprs._ladder_event(
                        mode, rt1, 0, days[0], created=f"{days[0].isoformat()}T07:00:00Z",
                        event_id=f"r4f1m-{mode}-07", pool=pool1, tenant="tenant-dev",
                        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
                    )
                    ev06 = tprs._ladder_event(
                        mode, rt1, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
                        event_id=f"r4f1m-{mode}-06", pool=pool1, tenant="tenant-dev",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    rest1 = [
                        tprs._ladder_event(
                            mode, rt1, i, d, created=f"{d.isoformat()}T06:00:00Z",
                            event_id=f"r4f1m-{mode}-d{i}", pool=pool1, tenant="tenant-dev",
                            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                        )
                        for i, d in enumerate(days[1:], start=1)
                    ]
                    all1 = [ev07, ev06, *rest1]
                    sf1 = Path(tmp_dir) / f"r4f1-{mode}.json"
                    self._write_real_b9495a9d_summary(sf1, all1)
                    by1, cat1 = self._catalog_for(all1)

                    def r1(*_a, **_k):
                        return []

                    r1.pool_risk_ladder_events = lambda *a, **k: {"complete": False, "reason": "ladder_coverage_unverified", "retained_events": []}
                    svc1 = self._run_startup(tmp_dir, sf1, r1, self._fake_binding_store(by1, cat1), inventory_path=None)
                    served1 = svc1.get_runtime_summary(rt1, tenant_id="tenant-dev")
                    self.assertFalse(served1["pool_drawdown_ladder_history"]["history_complete"])
                    self.assertIsNone(served1["pool_risk_snapshots"][0]["drawdown_limit"])
                    _assert_probes(served1, days[-1], verdict="failed", exit_code=1)

            # Finding 3 via _run_startup with complete inventory (forward & reverse reader order).
            for order in ("resolved_then_missing", "missing_then_resolved"):
                with self.subTest(finding="3", order=order):
                    rt3, pool3 = "rt-3252fa75", f"pool-r4f3-{order}"
                    ev_05 = tprs._ladder_event(
                        "idle", rt3, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
                        event_id=f"r4f3m-{order}-05", pool=pool3, tenant="tenant-dev",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    ev_05["aggregate_id"] = "one"
                    ev_05["sequence_no"] = 5
                    ev_miss = tprs._ladder_event(
                        "idle", rt3, 0, days[0], created=f"{days[0].isoformat()}T06:00:00Z",
                        event_id=f"r4f3m-{order}-miss", pool=pool3, tenant="tenant-dev",
                        version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
                    )
                    ev_miss["aggregate_id"] = "two"
                    ev_miss["sequence_no"] = 1
                    rest3 = [
                        tprs._ladder_event(
                            "idle", rt3, i, d, created=f"{d.isoformat()}T06:00:00Z",
                            event_id=f"r4f3m-{order}-d{i}", pool=pool3, tenant="tenant-dev",
                            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                        )
                        for i, d in enumerate(days[1:], start=1)
                    ]
                    ev3 = ([ev_05, ev_miss] if order == "resolved_then_missing" else [ev_miss, ev_05]) + rest3
                    sf3 = Path(tmp_dir) / f"r4f3-{order}.json"
                    self._write_real_b9495a9d_summary(sf3, ev3)
                    by3, cat3 = self._catalog_for(ev3)
                    inv3 = Path(tmp_dir) / f"inv-r4f3-{order}.json"
                    inv3.write_text(
                        json.dumps({
                            "inventories": [{
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt3,
                                "capital_pool_id": pool3,
                                "binding_ids": ["rtb-paper-001"],
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in ev3},
                            }]
                        }),
                        encoding="utf-8",
                    )

                    def r3(*_a, **_k):
                        return []

                    r3.pool_risk_ladder_events = lambda *a, _ev=ev3, **k: {"complete": True, "events": _ev}
                    svc3 = self._run_startup(tmp_dir, sf3, r3, self._fake_binding_store(by3, cat3), inventory_path=inv3)
                    served3 = svc3.get_runtime_summary(rt3, tenant_id="tenant-dev")
                    self.assertTrue(served3["pool_drawdown_ladder_history"]["history_complete"])
                    if order == "resolved_then_missing":
                        self.assertIsNone(served3["pool_risk_snapshots"][0]["drawdown_limit"])
                        _assert_probes(served3, days[-1], verdict="failed", exit_code=1)
                    else:
                        self.assertEqual(served3["pool_risk_snapshots"][0]["drawdown_limit"], 0.05)
                        _assert_probes(served3, days[-1], verdict="passed", exit_code=0)

    def test_build_service_handles_multi_page_and_65_bindings_safely(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Multi-page (>100 events) through real replay validator succeeds when complete.
            base_events = self._hosted_history(0, True)
            rt = base_events[0]["runtime_id"]
            pool_id = base_events[0]["capital_pool_id"]
            bids = list(dict.fromkeys(e["binding_id"] for e in base_events))
            extra_events = [
                {**json.loads(json.dumps(base_events[0])), "event_id": f"extra-{i}"}
                for i in range(105)
            ]
            all_events = [*extra_events, *base_events]
            expected_map = {e["event_id"]: e["binding_id"] for e in all_events}
            by_id, catalog = self._catalog_for(base_events)
            inv_file = Path(tmp_dir) / "inv-page.json"
            inv_file.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": bids,
                                "expected_event_bindings": expected_map,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            sf = Path(tmp_dir) / "page.json"
            self._write_frozen_summary(sf, base_events)

            def paged_reader(*_a, **_k):
                return []

            paged_reader.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": all_events}
            svc = self._run_startup(
                tmp_dir, sf, paged_reader, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            hist = svc.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]
            self.assertTrue(hist["history_complete"])

            # >64 bindings must fail closed without invoking reader.
            sf65 = Path(tmp_dir) / "b65.json"
            self._write_frozen_summary(sf65, base_events)
            raw65 = json.loads(sf65.read_text(encoding="utf-8"))
            for item in raw65.values():
                item["_retired_binding_ids"] = [f"ret-{i}" for i in range(65)]
            sf65.write_text(json.dumps(raw65), encoding="utf-8")
            invoked = []

            def never_reader(*_a, **_k):
                return []

            never_reader.pool_risk_ladder_events = lambda *a, **k: invoked.append(1) or {"complete": True, "events": []}
            svc65 = self._run_startup(
                tmp_dir, sf65, never_reader, self._fake_binding_store(by_id, catalog), inventory_path=None
            )
            self.assertEqual(invoked, [])
            self.assertFalse(
                svc65.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]["history_complete"]
            )

    def test_build_service_with_real_postgres_reader_end_to_end(self):
        import asyncio
        from datetime import datetime
        import asyncpg
        from scripts.disposable_container import PostgresUnavailable, postgres_container

        def probe(dsn: str):
            async def check():
                conn = await asyncpg.connect(dsn, timeout=1)
                await conn.close()
            asyncio.run(check())

        try:
            with postgres_container("pantheon-ladder-main-e2e", probe) as dsn:
                events = self._hosted_history(2, False)
                rt = events[0]["runtime_id"]
                pool_id = events[0]["capital_pool_id"]
                bids = list(dict.fromkeys(e["binding_id"] for e in events))
                expected_map = {e["event_id"]: e["binding_id"] for e in events}
                by_id, catalog = self._catalog_for(events)

                async def seed():
                    conn = await asyncpg.connect(dsn, timeout=5)
                    try:
                        await conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS telemetry_events (
                                event_id text PRIMARY KEY, event_type text NOT NULL,
                                created_at timestamptz NOT NULL, payload jsonb NOT NULL,
                                ingested_seq bigserial UNIQUE
                            );
                            TRUNCATE telemetry_events;
                            """
                        )
                        await conn.copy_records_to_table(
                            "telemetry_events",
                            columns=["event_id", "event_type", "created_at", "payload"],
                            records=[
                                (e["event_id"], e["event_type"], datetime.fromisoformat(e["created_at"]), json.dumps(e))
                                for e in reversed(events)
                            ],
                        )
                    finally:
                        await conn.close()

                asyncio.run(seed())
                _, real_binding_events = build_postgres_event_reader(dsn)
                with tempfile.TemporaryDirectory() as tmp_dir:
                    sf = Path(tmp_dir) / "runtime_summaries.json"
                    self._write_frozen_summary(sf, events)
                    inv_file = Path(tmp_dir) / "inv.json"
                    inv_file.write_text(
                        json.dumps(
                            {
                                "inventories": [
                                    {
                                        "tenant_id": "tenant-dev",
                                        "runtime_id": rt,
                                        "capital_pool_id": pool_id,
                                        "binding_ids": bids,
                                        "expected_event_bindings": expected_map,
                                    }
                                ]
                            }
                        ),
                        encoding="utf-8",
                    )
                    svc = self._run_startup(
                        tmp_dir, sf, real_binding_events, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                    )
                    hist = svc.get_runtime_summary(rt, tenant_id="tenant-dev")["pool_drawdown_ladder_history"]
                    self.assertTrue(hist["history_complete"])
                    self.assertEqual(hist["first_ladder_day"], "2026-12-07")
        except PostgresUnavailable as exc:
            self.skipTest(str(exc))

    def test_round5_startup_backfill_findings_1_2_4(self):
        """Codex R5 Findings 1, 2, 4 end-to-end through TestPoolRiskLadderStartupBackfill._run_startup."""
        from datetime import date
        from services.telemetry import test_pool_risk_snapshot as tprs

        pool_policy = tprs._pool_health_module()
        policy = pool_policy.load_policy()
        dev_check = tprs._load_daily_check()
        parent_check = tprs._load_parent_acceptance_check()
        days = tprs._trading_days_from(date(2026, 12, 8), 20)

        def _assert_probes(served, verdict, exit_code):
            health = pool_policy.pool_health([], {}, served["pool_observations"], policy)

            class _MP:
                def setenv(self, k, v):
                    os.environ[k] = v

                def setattr(self, obj, name, val):
                    setattr(obj, name, val)

            orig_env = {
                k: os.environ.get(k)
                for k in ("ACCEPTANCE_BFF_URL", "ACCEPTANCE_VIEWER_CLIENT_ID", "ACCEPTANCE_VIEWER_CLIENT_SECRET")
            }
            orig_login = dev_check.persona_day._login
            orig_get = dev_check._get_capped
            orig_p_login = parent_check.persona_day._login if parent_check is not None else None
            orig_p_get = parent_check._get_capped if parent_check is not None else None
            try:
                tprs._assert_both_probes(_MP(), dev_check, parent_check, served, health, days[-1],
                                         verdict=verdict, exit_code=exit_code)
            finally:
                for k, v in orig_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                dev_check.persona_day._login = orig_login
                dev_check._get_capped = orig_get
                if parent_check is not None:
                    parent_check.persona_day._login = orig_p_login
                    parent_check._get_capped = orig_p_get

        # Finding 1: real b9495a9d -> _run_startup rejects retired_binding_reclaim for idle & valuation fc=1.
        for mode in ("idle", "valuation"):
            with self.subTest(finding=1, mode=mode), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r5f1-{mode}"
                pool_id = f"pool-r5f1-{mode}"
                eff_a = f"{days[0].isoformat()}T00:00:00Z"
                eff_b = f"{days[0].isoformat()}T07:00:00Z"
                ev_a1 = tprs._ladder_event(
                    mode, rt, 0, days[0], binding="rtb-a", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_a, created=f"{days[0].isoformat()}T06:00:00Z",
                    event_id=f"r5m1-{mode}-a1", version="3.0", digest="3" * 64,
                    risk_off=0.05, warn=0.025, fill_count=1,
                )
                ev_b0 = tprs._ladder_event(
                    mode, rt, 0, days[0], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_b, created=f"{days[0].isoformat()}T08:00:00Z",
                    event_id=f"r5m1-{mode}-b0", version="3.0", digest="3" * 64,
                    risk_off=None, warn=None, fill_count=1,
                )
                ev_a2 = tprs._ladder_event(
                    mode, rt, 0, days[0], binding="rtb-a", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_a, created=f"{days[0].isoformat()}T09:00:00Z",
                    event_id=f"r5m1-{mode}-a2", version="3.0", digest="3" * 64,
                    risk_off=0.05, warn=0.025, fill_count=1,
                )
                rest = [
                    tprs._ladder_event(
                        mode, rt, i, d, binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                        effective_at=eff_b, created=f"{d.isoformat()}T06:00:00Z",
                        event_id=f"r5m1-{mode}-b{i}", version="3.0", digest="3" * 64,
                        risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[1:], start=1)
                ]
                all_ev = [ev_a1, ev_b0, ev_a2, *rest]
                by_id, catalog = self._catalog_for(all_ev)
                by_id["rtb-a"]["effective_at"] = eff_a
                by_id["rtb-b"]["effective_at"] = eff_b
                expected_map = {e["event_id"]: e["binding_id"] for e in all_ev}
                inv_file = Path(tmp_dir) / "inv.json"
                inv_file.write_text(
                    json.dumps(
                        {
                            "inventories": [
                                {
                                    "tenant_id": "tenant-dev",
                                    "runtime_id": rt,
                                    "capital_pool_id": pool_id,
                                    "binding_ids": ["rtb-a", "rtb-b"],
                                    "expected_event_bindings": expected_map,
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, all_ev)
                calls = []

                def reader_fn(binding_id, tenant_id=None, limit=50):
                    return []

                def ladder_fn(binding_ids, tenant_id, *, runtime_id, capital_pool_id, expected_event_bindings=None, **_order):
                    calls.append(expected_event_bindings)
                    if expected_event_bindings is not None:
                        return {"complete": True, "events": all_ev}
                    return {"complete": False, "retained_events": all_ev}

                reader_fn.pool_risk_ladder_events = ladder_fn  # type: ignore[attr-defined]
                svc1 = self._run_startup(
                    tmp_dir, sf, reader_fn, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                )
                self.assertEqual(len(calls), 1)
                s1 = svc1.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertIsNone(s1["pool_risk_snapshots"][0]["drawdown_limit"])
                self.assertTrue(s1["pool_drawdown_ladder_history"]["history_complete"])
                _assert_probes(s1, "failed", 1)

                svc2 = self._run_startup(
                    tmp_dir, sf, reader_fn, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                )
                self.assertEqual(len(calls), 1)
                s2 = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertIsNone(s2["pool_risk_snapshots"][0]["drawdown_limit"])
                self.assertTrue(s2["pool_drawdown_ladder_history"]["history_complete"])
                _assert_probes(s2, "failed", 1)

        # Finding 2: missing reader / no inventory quarantines legacy POLICY_KEY across hb & restart.
        for fc in (0, 1):
            with self.subTest(finding=2, fill_count=fc), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r5f2-fc{fc}"
                pool_id = f"pool-r5f2-fc{fc}"
                ev_07z = tprs._ladder_event(
                    "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                    created=f"{days[0].isoformat()}T07:00:00Z", event_id=f"r5m2-fc{fc}-07",
                    version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=fc,
                )
                ev_06z = tprs._ladder_event(
                    "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                    created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r5m2-fc{fc}-06",
                    version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=fc,
                )
                hb_08z = {
                    **tprs._event("heartbeat", created_at=f"{days[0].isoformat()}T08:00:00Z"),
                    "tenant_id": "tenant-dev", "runtime_id": rt, "binding_id": "rtb-paper-001",
                    "capital_pool_id": pool_id, "event_id": f"r5m2-fc{fc}-hb08", "metadata": {},
                }
                rest = [
                    tprs._ladder_event(
                        "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                        created=f"{d.isoformat()}T06:00:00Z", event_id=f"r5m2-fc{fc}-d{i}",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=fc,
                    )
                    for i, d in enumerate(days[1:], start=1)
                ]
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, [ev_07z, ev_06z])

                svc1 = self._run_startup(tmp_dir, sf, None, None, inventory_path=None)
                svc1._runtime_summary_store.project_event(hb_08z)
                for ev in rest:
                    svc1._runtime_summary_store.project_event(ev)
                svc1._runtime_summary_store.close()

                svc2 = self._run_startup(tmp_dir, sf, None, None, inventory_path=None)
                s2 = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertIsNone(s2["pool_risk_snapshots"][0]["drawdown_limit"])
                self.assertFalse(s2["pool_drawdown_ladder_history"]["history_complete"])
                self.assertTrue(all(r["drawdown_limit"] == 0.05 for r in s2["pool_risk_snapshots"][1:]))
                _assert_probes(s2, "failed", 1)

        # Finding 4: #9448 reader excluding plain heartbeats matches fresh d1=None across two startups.
        with self.subTest(finding=4), tempfile.TemporaryDirectory() as tmp_dir:
            rt = "rt-r5f4"
            pool_id = "pool-r5f4"
            ev_d0 = tprs._ladder_event(
                "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                created=f"{days[0].isoformat()}T06:00:00Z", event_id="r5m4-d0",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
            )
            hb_d1 = {
                **tprs._event("heartbeat", created_at=f"{days[1].isoformat()}T06:00:00Z"),
                "tenant_id": "tenant-dev", "runtime_id": rt, "binding_id": "rtb-paper-001",
                "capital_pool_id": pool_id, "event_id": "r5m4-d1-hb", "metadata": {},
            }
            ev_d1_u = tprs._unavail(
                tprs._ladder_event(
                    "idle", rt, 1, days[1], pool=pool_id, tenant="tenant-dev",
                    created=f"{days[1].isoformat()}T07:00:00Z", event_id="r5m4-d1-u",
                    version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
                ),
                reason="CapitalPoolReadError",
                created=f"{days[1].isoformat()}T07:00:00Z",
                event_id="r5m4-d1-unavail",
            )
            rest = [
                tprs._ladder_event(
                    "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                    created=f"{d.isoformat()}T06:00:00Z", event_id=f"r5m4-d{i}",
                    version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=0,
                )
                for i, d in enumerate(days[2:], start=2)
            ]
            all_4 = [ev_d0, hb_d1, ev_d1_u, *rest]
            reader_4 = [ev_d0, ev_d1_u, *rest]
            by_id, catalog = self._catalog_for(reader_4)
            inv_file = Path(tmp_dir) / "inv.json"
            inv_file.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": ["rtb-paper-001"],
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in reader_4},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, all_4)

            def reader_4_fn(binding_id, tenant_id=None, limit=50):
                return []

            def ladder_4_fn(binding_ids, tenant_id, *, runtime_id, capital_pool_id, expected_event_bindings=None):
                return {"complete": True, "events": reader_4}

            reader_4_fn.pool_risk_ladder_events = ladder_4_fn  # type: ignore[attr-defined]
            for _ in range(2):
                svc = self._run_startup(
                    tmp_dir, sf, reader_4_fn, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                )
                s = svc.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertIsNone(s["pool_risk_snapshots"][1]["drawdown_limit"])
                self.assertNotIn("policy_unavailable", s["pool_risk_snapshots"][1])
                _assert_probes(s, "failed", 1)

    def test_round6_startup_backfill_findings_1_2_3_4(self) -> None:
        """Codex R6 Findings 1-4 via _run_startup() + real b9495a9d + independent inventory."""
        from datetime import date
        from pathlib import Path
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs

        pool_policy = tprs._pool_health_module()
        policy = pool_policy.load_policy()
        dev_check = tprs._load_daily_check()
        parent_check = tprs._load_parent_acceptance_check()
        days = tprs._trading_days_from(date(2026, 12, 8), 20)

        def _assert_probes(served, verdict, exit_code, *, as_of=None, parent_verdict=None, parent_exit=None):
            import io
            from contextlib import redirect_stdout
            import pytest

            health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
            target_day = as_of or days[-1]
            pv = verdict if parent_verdict is None else parent_verdict
            pe = exit_code if parent_exit is None else parent_exit
            for check, exp_v, exp_c in ((dev_check, verdict, exit_code), (parent_check, pv, pe)):
                if check is None:
                    continue
                mp = pytest.MonkeyPatch()
                try:
                    with redirect_stdout(io.StringIO()):
                        report, code = tprs._run_daily_main(mp, check, served, health, target_day)
                finally:
                    mp.undo()
                self.assertEqual((report["verdict"], code), (exp_v, exp_c))

        # Finding 1: A(00Z, .05) -> B(07Z, missing) -> C(12/09 00Z, .05).
        for mode in ("idle", "valuation"):
            with self.subTest(finding=1, mode=mode), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r6f1-{mode}"
                pool_id = f"pool-r6f1-{mode}"
                eff_a = f"{days[0].isoformat()}T00:00:00Z"
                eff_b = f"{days[0].isoformat()}T07:00:00Z"
                eff_c = f"{days[1].isoformat()}T00:00:00Z"
                ev_a = tprs._ladder_event(
                    mode, rt, 0, days[0], binding="rtb-a", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_a, created=f"{days[0].isoformat()}T06:00:00Z",
                    event_id=f"r6m1-{mode}-a", version="3.0", digest="3" * 64,
                    risk_off=0.05, warn=0.025, fill_count=1,
                )
                ev_b = tprs._ladder_event(
                    mode, rt, 0, days[0], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_b, created=f"{days[0].isoformat()}T08:00:00Z",
                    event_id=f"r6m1-{mode}-b", version="3.0", digest="3" * 64,
                    risk_off=None, warn=None, fill_count=1,
                )
                rest = [
                    tprs._ladder_event(
                        mode, rt, i, d, binding="rtb-c", pool=pool_id, tenant="tenant-dev",
                        effective_at=eff_c, created=f"{d.isoformat()}T06:00:00Z",
                        event_id=f"r6m1-{mode}-c{i}", version="3.0", digest="3" * 64,
                        risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[1:], start=1)
                ]
                all_ev = [ev_a, ev_b, *rest]
                by_id, catalog = self._catalog_for(all_ev)
                by_id["rtb-a"]["effective_at"] = eff_a
                by_id["rtb-b"]["effective_at"] = eff_b
                by_id["rtb-c"]["effective_at"] = eff_c
                inv_file = Path(tmp_dir) / "inv.json"
                inv_file.write_text(
                    json.dumps(
                        {
                            "inventories": [
                                {
                                    "tenant_id": "tenant-dev",
                                    "runtime_id": rt,
                                    "capital_pool_id": pool_id,
                                    "binding_ids": ["rtb-a", "rtb-b", "rtb-c"],
                                    "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in all_ev},
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, all_ev)

                def reader_1(binding_id, tenant_id=None, limit=50):
                    return []

                reader_1.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": all_ev}  # type: ignore[attr-defined]
                svc = self._run_startup(
                    tmp_dir, sf, reader_1, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                )
                s = svc.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertIsNone(s["pool_risk_snapshots"][0]["drawdown_limit"])
                self.assertTrue(s["pool_drawdown_ladder_history"]["history_complete"])
                _assert_probes(s, "failed", 1)

        # Finding 2: catalog effective_at cannot resurrect rejected B(08Z .05 without effective_at).
        with self.subTest(finding=2), tempfile.TemporaryDirectory() as tmp_dir:
            rt = "rt-r6f2"
            pool_id = "pool-r6f2"
            eff_a = f"{days[0].isoformat()}T00:00:00Z"
            eff_b = f"{days[0].isoformat()}T07:00:00Z"
            ev_a = tprs._ladder_event(
                "idle", rt, 0, days[0], binding="rtb-a", pool=pool_id, tenant="tenant-dev",
                effective_at=eff_a, created=f"{days[0].isoformat()}T06:00:00Z",
                event_id="r6m2-a", version="3.0", digest="3" * 64,
                risk_off=None, warn=None, fill_count=1,
            )
            ev_b0 = tprs._ladder_event(
                "idle", rt, 0, days[0], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                effective_at=None, created=f"{days[0].isoformat()}T08:00:00Z",
                event_id="r6m2-b0", version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=1,
            )
            for k in ("runtime_binding_effective_at", "binding_effective_at", "runtime_binding", "binding"):
                ev_b0["metadata"].pop(k, None)
            rest = [
                tprs._ladder_event(
                    "idle", rt, i, d, binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_b, created=f"{d.isoformat()}T06:00:00Z",
                    event_id=f"r6m2-b{i}", version="3.0", digest="3" * 64,
                    risk_off=0.05, warn=0.025, fill_count=1,
                )
                for i, d in enumerate(days[1:], start=1)
            ]
            all_ev = [ev_a, ev_b0, *rest]
            by_id, catalog = self._catalog_for(all_ev)
            by_id["rtb-a"]["effective_at"] = eff_a
            by_id["rtb-b"]["effective_at"] = eff_b
            inv_file = Path(tmp_dir) / "inv.json"
            inv_file.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": ["rtb-a", "rtb-b"],
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in all_ev},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, all_ev)

            def reader_2(binding_id, tenant_id=None, limit=50):
                return []

            reader_2.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": all_ev}  # type: ignore[attr-defined]
            svc = self._run_startup(
                tmp_dir, sf, reader_2, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            s = svc.get_runtime_summary(rt, tenant_id="tenant-dev")
            self.assertIsNone(s["pool_risk_snapshots"][0]["drawdown_limit"])
            self.assertEqual(s["pool_drawdown_ladder_history"]["first_ladder_day"], days[1].isoformat())
            _assert_probes(s, "failed", 1)

        # Finding 3: retained_only -> restart -> resent 06Z .05 keeps d0 quarantined.
        with self.subTest(finding=3), tempfile.TemporaryDirectory() as tmp_dir:
            rt = "rt-r6f3"
            pool_id = "pool-r6f3"
            ev_07z = tprs._ladder_event(
                "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                created=f"{days[0].isoformat()}T07:00:00Z", event_id="r6m3-07",
                version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
            )
            ev_06z = tprs._ladder_event(
                "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                created=f"{days[0].isoformat()}T06:00:00Z", event_id="r6m3-06",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            )
            rest = [
                tprs._ladder_event(
                    "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                    created=f"{d.isoformat()}T06:00:00Z", event_id=f"r6m3-d{i}",
                    version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                )
                for i, d in enumerate(days[1:], start=1)
            ]
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, [ev_07z, ev_06z])

            def ret_reader(binding_id, tenant_id=None, limit=50):
                return []

            ret_reader.pool_risk_ladder_events = lambda *a, **k: {"complete": False, "retained_events": [ev_07z, ev_06z]}  # type: ignore[attr-defined]
            svc1 = self._run_startup(tmp_dir, sf, ret_reader, None, inventory_path=None)
            svc1._runtime_summary_store.close()

            svc2 = self._run_startup(tmp_dir, sf, ret_reader, None, inventory_path=None)
            svc2._runtime_summary_store.project_event(dict(ev_06z))
            for ev in rest:
                svc2._runtime_summary_store.project_event(dict(ev))
            svc2._runtime_summary_store.close()

            s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
            self.assertIsNone(s["pool_risk_snapshots"][0]["drawdown_limit"])
            self.assertFalse(s["pool_drawdown_ladder_history"]["history_complete"])
            _assert_probes(s, "failed", 1)

        # Finding 4: 3 hosted-shaped pools: retained_only -> restart -> verified=1 clears quarantine error_without_day.
        for index in range(3):
            with self.subTest(finding=4, pool_index=index), tempfile.TemporaryDirectory() as tmp_dir, tprs._account_coverage():
                # b9495a9d heartbeats prove no account-read coverage: this case checks the replay behind that gate.
                events = self._hosted_history(index, True, fill_count=0)
                rt = events[0]["runtime_id"]
                pool_id = events[0]["capital_pool_id"]
                tenant_id = events[0]["tenant_id"]
                by_id, catalog = self._catalog_for(events)
                inv_file = Path(tmp_dir) / "inv.json"
                inv_file.write_text(
                    json.dumps(
                        {
                            "inventories": [
                                {
                                    "tenant_id": tenant_id,
                                    "runtime_id": rt,
                                    "capital_pool_id": pool_id,
                                    "binding_ids": list(by_id),
                                    "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in events},
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, events)

                def ret_only(binding_id, tenant_id=None, limit=50):
                    return []

                ret_only.pool_risk_ladder_events = lambda *a, **k: {"complete": False, "retained_events": events}  # type: ignore[attr-defined]
                svc1 = self._run_startup(tmp_dir, sf, ret_only, None, inventory_path=None)
                svc1._runtime_summary_store.close()

                def full_reader(binding_id, tenant_id=None, limit=50):
                    return []

                full_reader.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": events}  # type: ignore[attr-defined]
                svc2 = self._run_startup(
                    tmp_dir, sf, full_reader, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                )
                raw = next(iter(svc2._runtime_summary_store._summaries.values()))
                self.assertFalse(raw[prs.LADDER_EVIDENCE_KEY][pool_id].get("error_without_day", False))
                s = svc2.get_runtime_summary(rt, tenant_id=tenant_id)
                self.assertTrue(s["pool_drawdown_ladder_history"]["history_complete"])
                self.assertFalse(s["pool_drawdown_ladder_history"]["pre_ladder_policy_errors"])
                _assert_probes(
                    s, "failed", 1, as_of=date(2026, 12, 24), parent_verdict="pending", parent_exit=0
                )

    def test_round7_startup_backfill_findings_1_2_3(self) -> None:
        """Codex R7 Findings 1-3 via _run_startup() + real b9495a9d + independent inventory."""
        from datetime import date
        from pathlib import Path
        from services.telemetry import test_pool_risk_snapshot as tprs
        from services.telemetry.test_runtime_summary_projection import _event

        pool_policy = tprs._pool_health_module()
        policy = pool_policy.load_policy()
        dev_check = tprs._load_daily_check()
        parent_check = tprs._load_parent_acceptance_check()
        days = tprs._trading_days_from(date(2026, 12, 8), 20)

        def _assert_probes(served, verdict, exit_code):
            import io
            from contextlib import redirect_stdout
            import pytest

            health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
            for check in (dev_check, parent_check):
                if check is None:
                    continue
                mp = pytest.MonkeyPatch()
                try:
                    with redirect_stdout(io.StringIO()):
                        report, code = tprs._run_daily_main(mp, check, served, health, days[-1])
                finally:
                    mp.undo()
                self.assertEqual((report["verdict"], code), (verdict, exit_code))

        # Finding 1: b9495a9d 12/08 07Z missing -> _run_startup(None) -> 19 days -> late 06Z .05 -> _run_startup(None).
        for mode in ("idle", "valuation"):
            with self.subTest(finding=1, mode=mode), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r7m1-{mode}"
                pool_id = f"pool-r7m1-{mode}"
                ev_07z = tprs._ladder_event(
                    mode, rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                    created=f"{days[0].isoformat()}T07:00:00Z", event_id=f"r7m1-{mode}-07z",
                    version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
                )
                ev_06z = tprs._ladder_event(
                    mode, rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                    created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r7m1-{mode}-06z",
                    version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                )
                rest = [
                    tprs._ladder_event(
                        mode, rt, i, d, pool=pool_id, tenant="tenant-dev",
                        created=f"{d.isoformat()}T06:00:00Z", event_id=f"r7m1-{mode}-d{i}",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[1:], start=1)
                ]
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, [ev_07z])
                svc1 = self._run_startup(tmp_dir, sf, None, None, inventory_path=None)
                svc1._runtime_summary_store.close()

                store2 = RuntimeSummaryProjectionStore(path=str(sf))
                for ev in rest:
                    store2.project_event(dict(ev))
                store2.project_event(dict(ev_06z))
                store2.close()

                svc2 = self._run_startup(tmp_dir, sf, None, None, inventory_path=None)
                s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertEqual(len(s["pool_risk_snapshots"]), 20)
                self.assertIsNone(s["pool_risk_snapshots"][0]["drawdown_limit"])
                self.assertTrue(all(r["drawdown_limit"] == 0.05 for r in s["pool_risk_snapshots"][1:]))
                self.assertFalse(s["pool_drawdown_ladder_history"]["history_complete"])
                _assert_probes(s, "failed", 1)

        # Finding 2: all 3 account_facts variants refuse to borrow B's 0.05 through _run_startup().
        for variant in ("unavailable_reason", "missing_account_facts", "non_empty_positions"):
            with self.subTest(finding=2, variant=variant), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r7m2-{variant}"
                pool_id = f"pool-r7m2-{variant}"
                eff_a = f"{days[0].isoformat()}T00:00:00Z"
                eff_b = f"{days[0].isoformat()}T07:00:00Z"
                ev_a = tprs._ladder_event(
                    "idle", rt, 0, days[0], binding="rtb-a", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_a, created=f"{days[0].isoformat()}T04:00:00Z",
                    event_id=f"r7m2-{variant}-a", version="3.0", digest="3" * 64,
                    risk_off=None, warn=None, fill_count=1,
                )
                hb = {
                    **_event("heartbeat", created_at=f"{days[0].isoformat()}T06:00:00Z"),
                    "tenant_id": "tenant-dev", "runtime_id": rt, "binding_id": "rtb-a",
                    "capital_pool_id": pool_id, "event_id": f"r7m2-{variant}-hb",
                }
                hb["metadata"] = {
                    **(hb.get("metadata") or {}),
                    "runtime_binding_id": "rtb-a",
                    "runtime_binding_effective_at": eff_a,
                }
                ev_b0 = tprs._ladder_event(
                    "idle", rt, 0, days[0], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_b, created=f"{days[0].isoformat()}T08:00:00Z",
                    event_id=f"r7m2-{variant}-b0", version="3.0", digest="3" * 64,
                    risk_off=0.05, warn=0.025, fill_count=1,
                )
                if variant == "unavailable_reason":
                    ev_b0["metadata"]["account_facts"] = {"unavailable_reason": "LedgerError"}
                elif variant == "missing_account_facts":
                    ev_b0["metadata"].pop("account_facts", None)
                else:
                    ev_b0["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 100}]
                rest = [
                    tprs._ladder_event(
                        "idle", rt, i, d, binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                        effective_at=eff_b, created=f"{d.isoformat()}T06:00:00Z",
                        event_id=f"r7m2-{variant}-d{i}", version="3.0", digest="3" * 64,
                        risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[1:], start=1)
                ]
                all_ev = [ev_a, hb, ev_b0, *rest]
                reader_ev = [ev_a, ev_b0, *rest]
                by_id, catalog = self._catalog_for(reader_ev)
                by_id["rtb-a"]["effective_at"] = eff_a
                by_id["rtb-b"]["effective_at"] = eff_b
                inv_file = Path(tmp_dir) / "inv.json"
                inv_file.write_text(
                    json.dumps(
                        {
                            "inventories": [
                                {
                                    "tenant_id": "tenant-dev",
                                    "runtime_id": rt,
                                    "capital_pool_id": pool_id,
                                    "binding_ids": ["rtb-a", "rtb-b"],
                                    "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in reader_ev},
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, all_ev)

                def reader_f2(binding_id, tenant_id=None, limit=50):
                    return []

                reader_f2.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": reader_ev}  # type: ignore[attr-defined]
                svc = self._run_startup(
                    tmp_dir, sf, reader_f2, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                )
                s = svc.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertEqual(len(s["pool_risk_snapshots"]), 20)
                self.assertIsNone(s["pool_risk_snapshots"][0]["drawdown_limit"])
                self.assertFalse(s["pool_drawdown_ladder_history"]["history_complete"])
                _assert_probes(s, "failed", 1)

        # Finding 3: rank 1/2 cross-permutations converge through _run_startup().
        f3_cases = [
            ("pnl_fail_06_idle_05_07", None),
            ("idle_05_06_pnl_fail_07", {"reason": "CapitalPoolReadError", "observed_at": f"{days[1]}T07:00:00Z"}),
            ("pnl_05_06_idle_fail_07", {"reason": "CapitalPoolReadError", "observed_at": f"{days[1]}T07:00:00Z"}),
        ]
        for case_name, expected_unavail in f3_cases:
            for order_name in ("fwd", "rev"):
                with self.subTest(finding=3, case=case_name, order=order_name), tempfile.TemporaryDirectory() as tmp_dir:
                    rt = f"rt-r7m3-{case_name}-{order_name}"
                    pool_id = f"pool-r7m3-{case_name}"
                    d1 = days[1]
                    ev_d0 = tprs._ladder_event(
                        "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                        created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r7m3-{case_name}-d0",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    rest = [
                        tprs._ladder_event(
                            "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                            created=f"{d.isoformat()}T06:00:00Z", event_id=f"r7m3-{case_name}-d{i}",
                            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                        )
                        for i, d in enumerate(days[2:], start=2)
                    ]
                    if case_name == "pnl_fail_06_idle_05_07":
                        e1 = tprs._unavail(tprs._ladder_event("valuation", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T06:00:00Z", event_id=f"r7m3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d1}T06:00:00Z", event_id=f"r7m3-{case_name}-e1")
                        e2 = tprs._ladder_event("idle", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T07:00:00Z", event_id=f"r7m3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    elif case_name == "idle_05_06_pnl_fail_07":
                        e1 = tprs._ladder_event("idle", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T06:00:00Z", event_id=f"r7m3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                        e2 = tprs._unavail(tprs._ladder_event("valuation", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T07:00:00Z", event_id=f"r7m3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d1}T07:00:00Z", event_id=f"r7m3-{case_name}-e2")
                    else:
                        e1 = tprs._ladder_event("valuation", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T06:00:00Z", event_id=f"r7m3-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                        e2 = tprs._unavail(tprs._ladder_event("idle", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T07:00:00Z", event_id=f"r7m3-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d1}T07:00:00Z", event_id=f"r7m3-{case_name}-e2")
                    seq = [ev_d0, e1, e2, *rest] if order_name == "fwd" else [ev_d0, e2, e1, *rest]
                    fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                    for ev in seq:
                        fresh_store.project_event(dict(ev))
                    fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                    fresh_store.close()

                    by_id, catalog = self._catalog_for(seq)
                    inv_file = Path(tmp_dir) / "inv.json"
                    inv_file.write_text(
                        json.dumps(
                            {
                                "inventories": [
                                    {
                                        "tenant_id": "tenant-dev",
                                        "runtime_id": rt,
                                        "capital_pool_id": pool_id,
                                        "binding_ids": list(by_id),
                                        "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in seq},
                                    }
                                ]
                            }
                        ),
                        encoding="utf-8",
                    )
                    sf = Path(tmp_dir) / "runtime_summaries.json"
                    self._write_real_b9495a9d_summary(sf, seq)

                    def reader_f3(binding_id, tenant_id=None, limit=50):
                        return []

                    reader_f3.pool_risk_ladder_events = lambda *a, **k: {"complete": True, "events": seq}  # type: ignore[attr-defined]
                    svc = self._run_startup(
                        tmp_dir, sf, reader_f3, self._fake_binding_store(by_id, catalog), inventory_path=inv_file
                    )
                    s = svc.get_runtime_summary(rt, tenant_id="tenant-dev")
                    self.assertEqual(s["pool_risk_snapshots"][1]["drawdown_limit"], 0.05)
                    self.assertEqual(s["pool_risk_snapshots"][1].get("policy_unavailable"), expected_unavail)
                    self.assertEqual(s["pool_observations"], fresh_served["pool_observations"])
                    self.assertEqual(
                        s["pool_drawdown_ladder_history"], fresh_served["pool_drawdown_ladder_history"]
                    )
                    _assert_probes(s, "passed", 0)

    def test_startup_backfill_round8_regressions(self) -> None:
        """Codex R8 Findings 1/2/3 via real b9495a9d, _run_startup() twice, #9448 reader, and both probes."""
        from datetime import date
        from services.telemetry import test_pool_risk_snapshot as tprs
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        pool_policy = tprs._pool_health_module()
        policy = pool_policy.load_policy()
        dev_check = tprs._load_daily_check()
        parent_check = tprs._load_parent_acceptance_check()
        days = tprs._trading_days_from(date(2026, 12, 8), 20)

        def _assert_probes(served, expected_verdict, expected_code):
            import io
            from contextlib import redirect_stdout
            import pytest

            health = pool_policy.pool_health([], {}, served["pool_observations"], policy)
            for check in (dev_check, parent_check):
                if check is None:
                    continue
                mp = pytest.MonkeyPatch()
                try:
                    with redirect_stdout(io.StringIO()):
                        report, code = tprs._run_daily_main(mp, check, served, health, days[-1])
                finally:
                    mp.undo()
                self.assertEqual((report["verdict"], code), (expected_verdict, expected_code))

        def _filter_9448(seq):
            events = [
                e for e in seq
                if e.get("event_type") in ("runtime_state_snapshot", "pnl_snapshot", "drawdown_snapshot")
                or "risk_policy_facts" in (e.get("metadata") or {})
            ]
            from services.telemetry import test_pool_risk_snapshot as tprs

            events = tprs._ReaderEvents(events)
            events.held = list(seq)
            return events

        def _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev):
            p = Path(tmp_dir) / "inv.json"
            p.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": list(by_id),
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in reader_ev},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            return p

        def _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, inv_file):
            def _mk_reader():
                def r(binding_id, tenant_id=None, limit=50):
                    return []
                from services.telemetry import test_pool_risk_snapshot as tprs

                r.pool_risk_ladder_events = tprs._r8_reader(reader_ev).pool_risk_ladder_events  # type: ignore[attr-defined]
                return r

            svc1 = self._run_startup(
                tmp_dir, sf, _mk_reader(), self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            svc1._runtime_summary_store.close()
            return self._run_startup(
                tmp_dir, sf, _mk_reader(), self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )

        # Finding 1A (idle & valuation).
        for mode in ("idle", "valuation"):
            with self.subTest(finding="1A", mode=mode), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r8m1a-{mode}"
                pool_id = f"pool-r8m1a-{mode}"
                eff_a = f"{days[0].isoformat()}T00:00:00Z"
                eff_b = f"{days[0].isoformat()}T07:00:00Z"
                ev_a = tprs._ladder_event(
                    mode, rt, 0, days[0], binding="rtb-a", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_a, created=f"{days[0].isoformat()}T06:00:00Z",
                    event_id=f"r8m1a-{mode}-a", version="3.0", digest="3" * 64,
                    risk_off=0.05, warn=0.025, fill_count=1,
                )
                hb_b = {
                    **tprs._event("heartbeat", created_at=eff_b),
                    "tenant_id": "tenant-dev", "runtime_id": rt, "binding_id": "rtb-b",
                    "capital_pool_id": pool_id, "event_id": f"r8m1a-{mode}-b-hb",
                }
                hb_b["metadata"] = {
                    **(hb_b.get("metadata") or {}),
                    "runtime_binding_id": "rtb-b",
                    "runtime_binding_effective_at": eff_b,
                }
                ev_b0 = tprs._ladder_event(
                    mode, rt, 0, days[0], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                    effective_at=None, created=f"{days[0].isoformat()}T08:00:00Z",
                    event_id=f"r8m1a-{mode}-b0", version="3.0", digest="3" * 64,
                    risk_off=None, warn=None, fill_count=1,
                )
                for k in ("runtime_binding_effective_at", "binding_effective_at", "runtime_binding", "binding"):
                    ev_b0["metadata"].pop(k, None)
                rest = [
                    tprs._ladder_event(
                        mode, rt, i, d, binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                        effective_at=eff_b, created=f"{d.isoformat()}T06:00:00Z",
                        event_id=f"r8m1a-{mode}-d{i}", version="3.0", digest="3" * 64,
                        risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[1:], start=1)
                ]
                all_ev = [ev_a, hb_b, ev_b0, *rest]
                reader_ev = _filter_9448(all_ev)
                by_id, catalog = self._catalog_for(reader_ev)
                by_id["rtb-a"]["effective_at"] = eff_a
                by_id["rtb-b"]["effective_at"] = eff_b
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, all_ev)
                svc2 = _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
                s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertIsNone(s["pool_risk_snapshots"][0]["drawdown_limit"])
                self.assertFalse(s["pool_drawdown_ladder_history"]["history_complete"])
                _assert_probes(s, "failed", 1)

        # Finding 1B (warmup variant).
        with self.subTest(finding="1B"), tempfile.TemporaryDirectory() as tmp_dir:
            rt = "rt-r8m1b"
            pool_id = "pool-r8m1b"
            eff_a = f"{days[0].isoformat()}T00:00:00Z"
            eff_b = f"{days[0].isoformat()}T03:00:00Z"
            ev_a = tprs._ladder_event(
                "idle", rt, 0, days[0], binding="rtb-a", pool=pool_id, tenant="tenant-dev",
                effective_at=eff_a, created=f"{days[0].isoformat()}T02:00:00Z",
                event_id="r8m1b-a", version="2.0", digest="2" * 64,
                risk_off=None, warn=None, fill_count=1,
            )
            hb_b = {
                **tprs._event("heartbeat", created_at=eff_b),
                "tenant_id": "tenant-dev", "runtime_id": rt, "binding_id": "rtb-b",
                "capital_pool_id": pool_id, "event_id": "r8m1b-b-hb",
            }
            hb_b["metadata"] = {
                **(hb_b.get("metadata") or {}),
                "runtime_binding_id": "rtb-b",
                "runtime_binding_effective_at": eff_b,
            }
            ev_b04 = tprs._ladder_event(
                "idle", rt, 0, days[0], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                effective_at=None, created=f"{days[0].isoformat()}T04:00:00Z",
                event_id="r8m1b-b04", version="3.0", digest="3" * 64,
                risk_off=0.05, warn=0.025, fill_count=1,
            )
            for k in ("runtime_binding_effective_at", "binding_effective_at", "runtime_binding", "binding"):
                ev_b04["metadata"].pop(k, None)
            ev_b06 = tprs._ladder_event(
                "idle", rt, 0, days[0], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                effective_at=eff_b, created=f"{days[0].isoformat()}T06:00:00Z",
                event_id="r8m1b-b06", version="2.0", digest="2" * 64,
                risk_off=None, warn=None, fill_count=1,
            )
            rest = [
                tprs._ladder_event(
                    "idle", rt, i, d, binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_b, created=f"{d.isoformat()}T06:00:00Z",
                    event_id=f"r8m1b-d{i}", version="2.0" if i < 6 else "3.0",
                    digest=("2" if i < 6 else "3") * 64,
                    risk_off=None if i < 6 else 0.05, warn=None if i < 6 else 0.025, fill_count=1,
                )
                for i, d in enumerate(days[1:], start=1)
            ]
            all_ev = [ev_a, hb_b, ev_b04, ev_b06, *rest]
            reader_ev = _filter_9448(all_ev)
            by_id, catalog = self._catalog_for(reader_ev)
            by_id["rtb-a"]["effective_at"] = eff_a
            by_id["rtb-b"]["effective_at"] = eff_b
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, all_ev)
            svc2 = _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
            s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
            self.assertEqual(s["pool_drawdown_ladder_history"]["first_ladder_day"], days[0].isoformat())
            self.assertFalse(s["pool_drawdown_ladder_history"]["history_complete"])
            _assert_probes(s, "failed", 1)

        # Finding 2 (non-flat missing limits).
        for variant in ("positions", "unavailable_reason"):
            with self.subTest(finding=2, variant=variant), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r8m2-{variant}"
                pool_id = f"pool-r8m2-{variant}"
                ev_06z = tprs._ladder_event(
                    "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                    created=f"{days[0].isoformat()}T06:00:00Z", event_id=f"r8m2-{variant}-06z",
                    version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                )
                ev_07z = tprs._ladder_event(
                    "idle", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                    created=f"{days[0].isoformat()}T07:00:00Z", event_id=f"r8m2-{variant}-07z",
                    version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1,
                )
                if variant == "positions":
                    ev_07z["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 100}]
                else:
                    ev_07z["metadata"]["account_facts"] = {"unavailable_reason": "LedgerError"}
                rest = [
                    tprs._ladder_event(
                        "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                        created=f"{d.isoformat()}T06:00:00Z", event_id=f"r8m2-{variant}-d{i}",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[1:], start=1)
                ]
                all_ev = [ev_06z, ev_07z, *rest]
                reader_ev = _filter_9448(all_ev)
                by_id, catalog = self._catalog_for(reader_ev)
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, all_ev)
                svc2 = _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
                s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertIsNone(s["pool_risk_snapshots"][0]["drawdown_limit"])
                _assert_probes(s, "failed", 1)

        # Finding 3 (same valuation_as_of, changed amounts, both orders and policy directions).
        for direction in ("07z_resolved_06z_missing", "07z_missing_06z_resolved"):
            for order_name in ("07z_then_06z", "06z_then_07z"):
                with self.subTest(finding=3, direction=direction, order=order_name), tempfile.TemporaryDirectory() as tmp_dir:
                    rt = f"rt-r8m3-{direction}-{order_name}"
                    pool_id = f"pool-r8m3-{direction}-{order_name}"
                    val_as_of = f"{days[0].isoformat()}T00:00:00Z"

                    def _pnl_ev(hour, equity, cash, pnl, risk_off, warn, suffix):
                        ev = tprs._ladder_event(
                            "valuation", rt, 0, days[0], pool=pool_id, tenant="tenant-dev",
                            created=f"{days[0].isoformat()}T{hour}:00:00Z",
                            event_id=f"r8m3-{direction}-{order_name}-{suffix}",
                            version="3.0", digest="3" * 64, risk_off=risk_off, warn=warn, fill_count=1,
                        )
                        ev["pnl_as_of"] = val_as_of
                        ev["metadata"]["valuation_as_of"] = val_as_of
                        ev["metrics"]["portfolio_value"] = equity
                        ev["metrics"]["cash"] = cash
                        ev["metrics"]["pnl"] = pnl
                        ev["metadata"]["ledger_cash"] = cash
                        return ev

                    if direction == "07z_resolved_06z_missing":
                        ev_07z = _pnl_ev("07", 87000.0, 86000.0, -13000.0, 0.05, 0.025, "07z")
                        ev_06z = _pnl_ev("06", 100000.0, 99000.0, 0.0, None, None, "06z")
                    else:
                        ev_07z = _pnl_ev("07", 87000.0, 86000.0, -13000.0, None, None, "07z")
                        ev_06z = _pnl_ev("06", 100000.0, 99000.0, 0.0, 0.05, 0.025, "06z")
                    rest = [
                        tprs._ladder_event(
                            "valuation", rt, i, d, pool=pool_id, tenant="tenant-dev",
                            created=f"{d.isoformat()}T06:00:00Z",
                            event_id=f"r8m3-{direction}-{order_name}-d{i}",
                            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                        )
                        for i, d in enumerate(days[1:], start=1)
                    ]
                    seq = [ev_07z, ev_06z, *rest] if order_name == "07z_then_06z" else [ev_06z, ev_07z, *rest]
                    reader_ev = _filter_9448(seq)
                    fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                    for ev in seq:
                        fresh_store.project_event(dict(ev))
                    fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                    fresh_store.close()
                    by_id, catalog = self._catalog_for(reader_ev)
                    sf = Path(tmp_dir) / "runtime_summaries.json"
                    self._write_real_b9495a9d_summary(sf, seq)
                    svc2 = _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
                    s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
                    self.assertEqual(s["pool_risk_snapshots"][0]["equity"], 87000.0)
                    self.assertEqual(s["pool_risk_snapshots"][0]["cash"], 86000.0)
                    self.assertAlmostEqual(s["pool_risk_snapshots"][0]["drawdown_pct"], 0.13)
                    self.assertTrue(s["pool_drawdown_ladder_history"]["history_complete"])
                    self.assertEqual(s["pool_observations"], fresh_served["pool_observations"])
                    self.assertEqual(
                        s["pool_drawdown_ladder_history"], fresh_served["pool_drawdown_ladder_history"]
                    )
                    import io
                    from contextlib import redirect_stdout
                    import pytest

                    fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
                    up_health = pool_policy.pool_health([], {}, s["pool_observations"], policy)
                    for check in (dev_check, parent_check):
                        if check is None:
                            continue
                        mp = pytest.MonkeyPatch()
                        try:
                            with redirect_stdout(io.StringIO()):
                                rep_f, code_f = tprs._run_daily_main(mp, check, fresh_served, fresh_health, days[-1])
                                rep_u, code_u = tprs._run_daily_main(mp, check, s, up_health, days[-1])
                        finally:
                            mp.undo()
                        self.assertEqual((rep_u["verdict"], code_u), (rep_f["verdict"], code_f))
                        if direction == "07z_missing_06z_resolved":
                            self.assertEqual((rep_u["verdict"], code_u), ("failed", 1))

    def test_startup_backfill_round9_regressions(self) -> None:
        """Codex R9 Findings 1-4 via real b9495a9d, _run_startup() twice, #9448 reader, and both probes."""
        import io
        from contextlib import redirect_stdout
        from datetime import date
        import pytest
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        pool_policy = tprs._pool_health_module()
        policy = pool_policy.load_policy()
        dev_check = tprs._load_daily_check()
        parent_check = tprs._load_parent_acceptance_check()
        days = tprs._trading_days_from(date(2026, 12, 8), 20)

        def _filter_9448(seq):
            events = sorted(
                [
                    e for e in seq
                    if e.get("event_type") in ("runtime_state_snapshot", "pnl_snapshot", "drawdown_snapshot")
                    or "risk_policy_facts" in (e.get("metadata") or {})
                ],
                key=lambda e: e.get("created_at") or "",
            )
            from services.telemetry import test_pool_risk_snapshot as tprs

            events = tprs._ReaderEvents(events)
            events.held = list(seq)
            return events

        def _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev):
            p = Path(tmp_dir) / "inv.json"
            p.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": list(by_id),
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in reader_ev},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            return p

        def _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, inv_file):
            def _mk_reader():
                def r(binding_id, tenant_id=None, limit=50):
                    return []
                from services.telemetry import test_pool_risk_snapshot as tprs

                r.pool_risk_ladder_events = tprs._r8_reader(reader_ev).pool_risk_ladder_events  # type: ignore[attr-defined]
                return r

            svc1 = self._run_startup(
                tmp_dir, sf, _mk_reader(), self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            svc1._runtime_summary_store.close()
            return self._run_startup(
                tmp_dir, sf, _mk_reader(), self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )

        def _assert_parity(fresh_served, up_served, as_of, *, expected_verdict=None, expected_code=None):
            self.assertEqual(up_served["pool_observations"], fresh_served["pool_observations"])
            self.assertEqual(
                up_served["pool_drawdown_ladder_history"], fresh_served["pool_drawdown_ladder_history"]
            )
            fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
            up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
            for check in (dev_check, parent_check):
                if check is None:
                    continue
                mp = pytest.MonkeyPatch()
                try:
                    with redirect_stdout(io.StringIO()):
                        rep_f, code_f = tprs._run_daily_main(mp, check, fresh_served, fresh_health, as_of)
                        rep_u, code_u = tprs._run_daily_main(mp, check, up_served, up_health, as_of)
                finally:
                    mp.undo()
                self.assertEqual((rep_u["verdict"], code_u), (rep_f["verdict"], code_f))
                if expected_verdict is not None:
                    self.assertEqual((rep_u["verdict"], code_u), (expected_verdict, expected_code))

        # Finding 1: A(12/08 04Z .05, 06Z hb) -> B(12/09 04Z no pol, 12/10 06Z .05) -> double startup -> 12/09 07Z B hb + 17d.
        with self.subTest(finding=1), tempfile.TemporaryDirectory() as tmp_dir, tprs._account_coverage():
            # b9495a9d heartbeats prove no account-read coverage: this case checks the replay behind that gate.
            rt = "rt-r9m1"
            pool_id = "pool-r9m1"
            eff_a = f"{days[0].isoformat()}T00:00:00Z"
            eff_b = f"{days[1].isoformat()}T00:00:00Z"
            ev_a04 = tprs._ladder_event(
                "idle", rt, 0, days[0], binding="rtb-a", pool=pool_id, tenant="tenant-dev",
                effective_at=eff_a, created=f"{days[0]}T04:00:00Z", event_id="r9m1-a04",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            )
            hb_a06 = tprs._r9_plain_hb(rt, "rtb-a", f"{days[0]}T06:00:00Z", "r9m1-a06", pool=pool_id, effective_at=eff_a)
            ev_b04 = tprs._r9_strip_pol(tprs._ladder_event(
                "idle", rt, 1, days[1], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                effective_at=eff_b, created=f"{days[1]}T04:00:00Z", event_id="r9m1-b04",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            ))
            ev_b10 = tprs._ladder_event(
                "idle", rt, 2, days[2], binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                effective_at=eff_b, created=f"{days[2]}T06:00:00Z", event_id="r9m1-b10",
                version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
            )
            hb_b09 = tprs._r9_plain_hb(rt, "rtb-b", f"{days[1]}T07:00:00Z", "r9m1-b09-hb", pool=pool_id, effective_at=eff_b)
            rest = [
                tprs._ladder_event(
                    "idle", rt, i, d, binding="rtb-b", pool=pool_id, tenant="tenant-dev",
                    effective_at=eff_b, created=f"{d}T06:00:00Z", event_id=f"r9m1-d{i}",
                    version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                )
                for i, d in enumerate(days[3:], start=3)
            ]
            pre_ev = [ev_a04, hb_a06, ev_b04, ev_b10]
            all_ev = [*pre_ev, hb_b09, *rest]
            fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
            for ev in all_ev:
                fresh_store.project_event(dict(ev))
            fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
            fresh_store.close()

            reader_ev = _filter_9448(pre_ev)
            by_id, catalog = self._catalog_for(reader_ev)
            by_id["rtb-a"]["effective_at"] = eff_a
            by_id["rtb-b"]["effective_at"] = eff_b
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, pre_ev)
            svc2 = _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
            raw2 = next(iter(svc2._runtime_summary_store._summaries.values()))
            d0_raw = [r for r in raw2[prs.ROWS_KEY] if r["as_of"] == days[0].isoformat()][0]
            self.assertEqual(d0_raw.get("_runtime_binding_id"), "rtb-a")
            svc2._runtime_summary_store.project_event(dict(hb_b09))
            for ev in rest:
                svc2._runtime_summary_store.project_event(dict(ev))
            s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
            self.assertIsNone(fresh_served["pool_risk_snapshots"][1]["drawdown_limit"])
            self.assertIsNone(s["pool_risk_snapshots"][1]["drawdown_limit"])
            _assert_parity(fresh_served, s, days[-1], expected_verdict="failed", expected_code=1)

        # Finding 2: 2A (08->07->06 & 06->08->07), 2B (06->08->07), 2D (06->08->07), 2E (hb gap).
        f2_cases = [
            ("2a_08_07_06", (2, 1, 0), None, "failed", 1),
            ("2a_06_08_07", (0, 2, 1), None, "failed", 1),
            ("2b_06_08_07", (0, 2, 1), None, "failed", 1),
            ("2d_val_06_idle08_val07", None, None, "failed", 1),
            ("2e_pnl06_nonflat07_hb08", None, 0.05, "passed", 0),
        ]
        for case_name, perm, exp_limit, exp_verdict, exp_code in f2_cases:
            with self.subTest(finding=2, case=case_name), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r9m2-{case_name}"
                pool_id = f"pool-r9m2-{case_name}"
                d0 = days[0]
                rest = [
                    tprs._ladder_event(
                        "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                        created=f"{d}T06:00:00Z", event_id=f"r9m2-{case_name}-d{i}",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[1:], start=1)
                ]
                if case_name.startswith("2a_"):
                    e0 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"r9m2-{case_name}-e0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    e1 = tprs._unavail(tprs._ladder_event("valuation", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"r9m2-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d0}T07:00:00Z", event_id=f"r9m2-{case_name}-e1")
                    e2 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T08:00:00Z", event_id=f"r9m2-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1)
                    tri = (e0, e1, e2)
                    seq = [tri[perm[0]], tri[perm[1]], tri[perm[2]], *rest]
                elif case_name.startswith("2b_"):
                    e0 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"r9m2-{case_name}-e0", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    e1 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"r9m2-{case_name}-e1", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1)
                    e2 = tprs._unavail(tprs._ladder_event("valuation", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T08:00:00Z", event_id=f"r9m2-{case_name}-e2", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d0}T08:00:00Z", event_id=f"r9m2-{case_name}-e2")
                    tri = (e0, e1, e2)
                    seq = [tri[perm[0]], tri[perm[1]], tri[perm[2]], *rest]
                elif case_name == "2d_val_06_idle08_val07":
                    val_as_of = f"{d0}T00:00:00Z"
                    e06 = tprs._ladder_event("valuation", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"r9m2-{case_name}-06", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    e06["pnl_as_of"] = val_as_of
                    e06["metadata"]["valuation_as_of"] = val_as_of
                    e07 = tprs._ladder_event("valuation", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"r9m2-{case_name}-07", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1)
                    e07["pnl_as_of"] = val_as_of
                    e07["metadata"]["valuation_as_of"] = val_as_of
                    e08 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T08:00:00Z", event_id=f"r9m2-{case_name}-08", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    seq = [e06, e08, e07, *rest]
                else:
                    e06 = tprs._unavail(tprs._ladder_event("valuation", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"r9m2-{case_name}-06", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d0}T06:00:00Z", event_id=f"r9m2-{case_name}-06")
                    e07 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"r9m2-{case_name}-07", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    e07["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 100}]
                    e08_hb = {
                        **tprs._event("heartbeat", created_at=f"{d0}T08:00:00Z"),
                        "tenant_id": "tenant-dev", "runtime_id": rt, "binding_id": "rtb-paper-001",
                        "capital_pool_id": pool_id, "event_id": f"r9m2-{case_name}-08-hb",
                    }
                    e08_hb["metadata"] = {
                        **(e08_hb.get("metadata") or {}),
                        "account_facts": {"initial_cash": 100000.0, "cash": 100000.0, "fill_count": 1, "positions": []},
                    }
                    e08_hb["metadata"].pop("risk_policy_facts", None)
                    seq = [e06, e07, e08_hb, *rest]

                reader_ev = _filter_9448(seq)
                fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                for ev in seq:
                    fresh_store.project_event(dict(ev))
                fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                fresh_store.close()

                by_id, catalog = self._catalog_for(reader_ev)
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, seq)
                svc2 = _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
                s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
                self.assertEqual(fresh_served["pool_risk_snapshots"][0]["drawdown_limit"], exp_limit)
                self.assertEqual(s["pool_risk_snapshots"][0]["drawdown_limit"], exp_limit)
                if case_name.startswith("2e_"):
                    # The summary cannot tell the 08Z heartbeat's account read from one of held positions.
                    self.assertEqual([r["drawdown_utilisation"] for r in s["pool_risk_snapshots"]], [None] * len(days))
                    mp = pytest.MonkeyPatch()
                    try:
                        with redirect_stdout(io.StringIO()):
                            tprs._r30_assert_refused(mp, fresh_served, s, days[-1])
                    finally:
                        mp.undo()
                    continue
                _assert_parity(fresh_served, s, days[-1], expected_verdict=exp_verdict, expected_code=exp_code)

        # Finding 3: 12/08 07Z policy-less idle -> 04Z idle CapitalPoolReadError.
        with self.subTest(finding=3), tempfile.TemporaryDirectory() as tmp_dir:
            rt = "rt-r9m3"
            pool_id = "pool-r9m3"
            d0 = days[0]
            e07 = tprs._r9_strip_pol(tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id="r9m3-07", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1))
            e04 = tprs._unavail(tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T04:00:00Z", event_id="r9m3-04", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d0}T04:00:00Z", event_id="r9m3-04")
            rest = [
                tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev", created=f"{d}T06:00:00Z", event_id=f"r9m3-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                for i, d in enumerate(days[1:], start=1)
            ]
            seq = [e07, e04, *rest]
            reader_ev = _filter_9448(seq)
            fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
            for ev in seq:
                fresh_store.project_event(dict(ev))
            fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
            fresh_store.close()

            by_id, catalog = self._catalog_for(reader_ev)
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, seq)
            svc2 = _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
            s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
            self.assertEqual(fresh_served["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"], "CapitalPoolReadError")
            self.assertEqual(s["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"], "CapitalPoolReadError")
            _assert_parity(fresh_served, s, days[-1], expected_verdict="failed", expected_code=1)

        # Finding 4: 12/08 07Z policy-less idle -> 04Z valuation with calendar_evidence -> 12/09 06Z policy-less idle.
        with self.subTest(finding=4), tempfile.TemporaryDirectory() as tmp_dir:
            rt = "rt-r9m4"
            pool_id = "pool-r9m4"
            d0, d1 = days[0], days[1]
            e07 = tprs._r9_strip_pol(tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id="r9m4-07", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1))
            e04 = tprs._ladder_event("valuation", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T04:00:00Z", event_id="r9m4-04", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
            e1 = tprs._r9_strip_pol(tprs._ladder_event("idle", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T06:00:00Z", event_id="r9m4-d1", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1))
            rest = [
                tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev", created=f"{d}T06:00:00Z", event_id=f"r9m4-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                for i, d in enumerate(days[2:], start=2)
            ]
            seq = [e07, e04, e1, *rest]
            reader_ev = _filter_9448(seq)
            fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
            for ev in seq:
                fresh_store.project_event(dict(ev))
            fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
            fresh_store.close()

            by_id, catalog = self._catalog_for(reader_ev)
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, seq)
            svc2 = _run_twice(tmp_dir, sf, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
            s = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
            self.assertEqual(fresh_served["pool_risk_snapshots"][1]["calendar_basis"], "governed_calendar_evidence")
            self.assertEqual(s["pool_risk_snapshots"][1]["calendar_basis"], "governed_calendar_evidence")
            _assert_parity(fresh_served, s, days[-1])

    def test_startup_backfill_round10_regressions(self) -> None:
        """Codex R10 Findings 1-4 via real b9495a9d, _run_startup() twice, #9448 reader, and both probes."""
        import io
        from contextlib import redirect_stdout
        from datetime import date
        import pytest
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        pool_policy = tprs._pool_health_module()
        policy = pool_policy.load_policy()
        dev_check = tprs._load_daily_check()
        parent_check = tprs._load_parent_acceptance_check()
        days = tprs._trading_days_from(date(2026, 12, 8), 20)

        def _filter_9448(seq):
            events = sorted(
                [
                    e for e in seq
                    if e.get("event_type") in ("runtime_state_snapshot", "pnl_snapshot", "drawdown_snapshot")
                    or "risk_policy_facts" in (e.get("metadata") or {})
                ],
                key=lambda e: e.get("created_at") or "",
            )
            from services.telemetry import test_pool_risk_snapshot as tprs

            events = tprs._ReaderEvents(events)
            events.held = list(seq)
            return events

        def _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev):
            p = Path(tmp_dir) / "inv.json"
            p.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": list(by_id),
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in reader_ev},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            return p

        def _run_twice_and_check_stable(tmp_dir, sf, rt, reader_ev, by_id, catalog, inv_file):
            def _mk_reader():
                def r(binding_id, tenant_id=None, limit=50):
                    return []
                from services.telemetry import test_pool_risk_snapshot as tprs

                r.pool_risk_ladder_events = tprs._r8_reader(reader_ev).pool_risk_ladder_events  # type: ignore[attr-defined]
                return r

            svc1 = self._run_startup(
                tmp_dir, sf, _mk_reader(), self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            s1 = svc1.get_runtime_summary(rt, tenant_id="tenant-dev")
            svc1._runtime_summary_store.close()
            svc2 = self._run_startup(
                tmp_dir, sf, _mk_reader(), self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            s2 = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
            raw2 = next(iter(svc2._runtime_summary_store._summaries.values()))
            for r in raw2.get(prs.ROWS_KEY) or []:
                self.assertNotIn("_sim_measured", r)
            svc2._runtime_summary_store.close()
            self.assertEqual(s2["pool_risk_snapshots"], s1["pool_risk_snapshots"])
            self.assertEqual(s2["pool_observations"], s1["pool_observations"])
            self.assertEqual(s2["pool_drawdown_ladder_history"], s1["pool_drawdown_ladder_history"])
            return s2

        def _assert_parity(fresh_served, up_served, as_of, *, dev_expected=None, parent_expected=None):
            self.assertEqual(
                tprs._r10_strip_history_meta(up_served["pool_risk_snapshots"]),
                tprs._r10_strip_history_meta(fresh_served["pool_risk_snapshots"]),
            )
            self.assertEqual(up_served["pool_observations"], fresh_served["pool_observations"])
            self.assertEqual(
                up_served["pool_drawdown_ladder_history"], fresh_served["pool_drawdown_ladder_history"]
            )
            fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
            up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
            for check, expected in ((dev_check, dev_expected), (parent_check, parent_expected)):
                if check is None:
                    continue
                mp = pytest.MonkeyPatch()
                try:
                    with redirect_stdout(io.StringIO()):
                        rep_f, code_f = tprs._run_daily_main(mp, check, fresh_served, fresh_health, as_of)
                        rep_u, code_u = tprs._run_daily_main(mp, check, up_served, up_health, as_of)
                finally:
                    mp.undo()
                self.assertEqual((rep_u["verdict"], code_u), (rep_f["verdict"], code_f))
                if expected is not None:
                    self.assertEqual((rep_u["verdict"], code_u), expected)

        # Finding 1: both directions and read_error / no_policy middle event.
        for direction, mid_kind, exp_limit, exp_pair in (
            ("val06_05_idle08_miss", "read_error", 0.05, ("passed", 0)),
            ("val06_miss_idle08_05", "read_error", None, ("failed", 1)),
            ("val06_05_idle08_miss", "no_policy", 0.05, ("passed", 0)),
            ("val06_miss_idle08_05", "no_policy", None, ("failed", 1)),
        ):
            with self.subTest(finding=1, direction=direction, mid_kind=mid_kind), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r10m1-{direction}-{mid_kind}"
                pool_id = f"pool-r10m1-{direction}-{mid_kind}"
                d0 = days[0]
                val_as_of = f"{d0}T00:00:00Z"
                v_ro, v_w = (0.05, 0.025) if direction == "val06_05_idle08_miss" else (None, None)
                i_ro, i_w = (None, None) if direction == "val06_05_idle08_miss" else (0.05, 0.025)
                e08 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T08:00:00Z", event_id=f"{rt}-08", version="3.0", digest="3" * 64, risk_off=i_ro, warn=i_w, fill_count=1)
                e07 = tprs._ladder_event("valuation", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"{rt}-07", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                e07["pnl_as_of"] = val_as_of
                e07["metadata"]["valuation_as_of"] = val_as_of
                e07 = tprs._unavail(e07, reason="CapitalPoolReadError", created=f"{d0}T07:00:00Z", event_id=f"{rt}-07") if mid_kind == "read_error" else tprs._r9_strip_pol(e07)
                e06 = tprs._ladder_event("valuation", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"{rt}-06", version="3.0", digest="3" * 64, risk_off=v_ro, warn=v_w, fill_count=1)
                e06["pnl_as_of"] = val_as_of
                e06["metadata"]["valuation_as_of"] = val_as_of
                rest = [
                    tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev", created=f"{d}T06:00:00Z", event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    for i, d in enumerate(days[1:], start=1)
                ]
                seq = [e08, e07, e06, *rest]
                reader_ev = _filter_9448(seq)
                fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                for ev in seq:
                    fresh_store.project_event(dict(ev))
                fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                fresh_store.close()

                by_id, catalog = self._catalog_for(reader_ev)
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, seq)
                s2 = _run_twice_and_check_stable(tmp_dir, sf, rt, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
                self.assertEqual(s2["pool_risk_snapshots"][0]["drawdown_limit"], exp_limit)
                _assert_parity(fresh_served, s2, days[-1], dev_expected=exp_pair, parent_expected=exp_pair)

        # Finding 2A: idle, valuation, and 04Z true-loss control.
        for late_mode, with_ctrl in (("idle", False), ("valuation", False), ("idle", True)):
            with self.subTest(finding="2a", late_mode=late_mode, with_ctrl=with_ctrl), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r10m2a-{late_mode}-{'ctrl' if with_ctrl else 'warm'}"
                pool_id = f"pool-r10m2a-{late_mode}-{'ctrl' if with_ctrl else 'warm'}"
                d0, d1 = days[0], days[1]
                head = [
                    tprs._r9_strip_pol(tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"{rt}-d0-07", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1)),
                    tprs._ladder_event("idle", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T06:00:00Z", event_id=f"{rt}-d1-06", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1),
                    tprs._ladder_event(late_mode, rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"{rt}-d0-06", version="3.0", digest="3" * 64, risk_off=None, warn=None, fill_count=1),
                ]
                if with_ctrl:
                    head.append(tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T04:00:00Z", event_id=f"{rt}-d0-04", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1))
                rest = [
                    tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev", created=f"{d}T06:00:00Z", event_id=f"{rt}-d{i}", version="3.0" if i < 6 else "4.0", digest=("3" if i < 6 else "4") * 64, risk_off=None if i < 6 else 0.05, warn=None if i < 6 else 0.025, fill_count=1)
                    for i, d in enumerate(days[2:], start=2)
                ]
                seq = [*head, *rest]
                reader_ev = _filter_9448(seq)
                fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                for ev in seq:
                    fresh_store.project_event(dict(ev))
                fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                fresh_store.close()

                by_id, catalog = self._catalog_for(reader_ev)
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, seq)
                s2 = _run_twice_and_check_stable(tmp_dir, sf, rt, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
                self.assertIsNone(s2["pool_risk_snapshots"][0].get("policy_unavailable"))
                _assert_parity(
                    fresh_served, s2, days[-1],
                    dev_expected=("failed", 1),
                    parent_expected=("failed", 1) if with_ctrl else ("pending", 0),
                )

        # Finding 2B: d0 07Z no-pol -> d1 06Z read error -> d0 06Z read error.
        with self.subTest(finding="2b"), tempfile.TemporaryDirectory() as tmp_dir:
            rt = "rt-r10m2b"
            pool_id = "pool-r10m2b"
            d0, d1 = days[0], days[1]
            e_d0_07 = tprs._r9_strip_pol(tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"{rt}-d0-07", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1))
            e_d1_06 = tprs._unavail(tprs._ladder_event("idle", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T06:00:00Z", event_id=f"{rt}-d1-06", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d1}T06:00:00Z", event_id=f"{rt}-d1-06")
            e_d0_06 = tprs._unavail(tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"{rt}-d0-06", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d0}T06:00:00Z", event_id=f"{rt}-d0-06")
            rest = [
                tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev", created=f"{d}T06:00:00Z", event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                for i, d in enumerate(days[2:], start=2)
            ]
            seq = [e_d0_07, e_d1_06, e_d0_06, *rest]
            reader_ev = _filter_9448(seq)
            fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
            for ev in seq:
                fresh_store.project_event(dict(ev))
            fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
            fresh_store.close()

            by_id, catalog = self._catalog_for(reader_ev)
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, seq)
            s2 = _run_twice_and_check_stable(tmp_dir, sf, rt, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
            self.assertEqual(s2["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"], "CapitalPoolReadError")
            _assert_parity(fresh_served, s2, days[-1], dev_expected=("failed", 1), parent_expected=("failed", 1))

        # Finding 3: d0 07Z (no-pol / read_error, cash=98500) -> d0 06Z (resolved, cash=100000).
        for e07_kind in ("no_policy", "read_error"):
            with self.subTest(finding=3, e07_kind=e07_kind), tempfile.TemporaryDirectory() as tmp_dir:
                rt = f"rt-r10m3-{e07_kind}"
                pool_id = f"pool-r10m3-{e07_kind}"
                d0 = days[0]
                e07 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"{rt}-07", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                e07["metadata"]["account_facts"]["cash"] = 98500.0
                e07["metadata"]["account_facts"]["realized_pnl"] = -1500.0
                e07 = tprs._r9_strip_pol(e07) if e07_kind == "no_policy" else tprs._unavail(e07, reason="CapitalPoolReadError", created=f"{d0}T07:00:00Z", event_id=f"{rt}-07")
                e06 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"{rt}-06", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                e06["metadata"]["account_facts"]["cash"] = 100000.0
                rest = [
                    tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev", created=f"{d}T06:00:00Z", event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                    for i, d in enumerate(days[1:], start=1)
                ]
                seq = [e07, e06, *rest]
                reader_ev = _filter_9448(seq)
                fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                for ev in seq:
                    fresh_store.project_event(dict(ev))
                fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                fresh_store.close()

                by_id, catalog = self._catalog_for(reader_ev)
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, seq)
                s2 = _run_twice_and_check_stable(tmp_dir, sf, rt, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
                self.assertEqual(s2["pool_risk_snapshots"][0]["equity"], 98500.0)
                _assert_parity(fresh_served, s2, days[-1], dev_expected=("passed", 0), parent_expected=("passed", 0))

        # Finding 4: d0 07Z idle resolved -> d1 06Z valuation with calendar -> d0 06Z idle read_error.
        with self.subTest(finding=4), tempfile.TemporaryDirectory() as tmp_dir:
            rt = "rt-r10m4"
            pool_id = "pool-r10m4"
            d0, d1 = days[0], days[1]
            e_d0_07 = tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T07:00:00Z", event_id=f"{rt}-d0-07", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
            e_d1_val = tprs._ladder_event("valuation", rt, 1, d1, pool=pool_id, tenant="tenant-dev", created=f"{d1}T06:00:00Z", event_id=f"{rt}-d1-val", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
            e_d0_06 = tprs._unavail(tprs._ladder_event("idle", rt, 0, d0, pool=pool_id, tenant="tenant-dev", created=f"{d0}T06:00:00Z", event_id=f"{rt}-d0-06", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1), reason="CapitalPoolReadError", created=f"{d0}T06:00:00Z", event_id=f"{rt}-d0-06")
            rest = [
                tprs._ladder_event("idle", rt, i, d, pool=pool_id, tenant="tenant-dev", created=f"{d}T06:00:00Z", event_id=f"{rt}-d{i}", version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1)
                for i, d in enumerate(days[2:], start=2)
            ]
            seq = [e_d0_07, e_d1_val, e_d0_06, *rest]
            reader_ev = _filter_9448(seq)
            fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
            for ev in seq:
                fresh_store.project_event(dict(ev))
            fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
            fresh_store.close()

            by_id, catalog = self._catalog_for(reader_ev)
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, seq)
            s2 = _run_twice_and_check_stable(tmp_dir, sf, rt, reader_ev, by_id, catalog, _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev))
            self.assertEqual(s2["pool_risk_snapshots"][0]["calendar_basis"], "weekday_default_no_evidence")
            self.assertEqual(s2["pool_risk_snapshots"][1]["calendar_basis"], "governed_calendar_evidence")
            _assert_parity(fresh_served, s2, days[-1], dev_expected=("passed", 0), parent_expected=("passed", 0))

    def test_startup_backfill_round11_regressions(self) -> None:
        """Codex R11 Findings 1-3 via real b9495a9d, _run_startup() twice, #9448 reader, and both probes."""
        import io
        from contextlib import redirect_stdout
        from datetime import date
        import pytest
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        pool_policy = tprs._pool_health_module()
        policy = pool_policy.load_policy()
        dev_check = tprs._load_daily_check()
        parent_check = tprs._load_parent_acceptance_check()
        days = tprs._trading_days_from(date(2026, 12, 8), 20)

        def _filter_9448(seq):
            events = sorted(
                [
                    e for e in seq
                    if e.get("event_type") in ("runtime_state_snapshot", "pnl_snapshot", "drawdown_snapshot")
                    or "risk_policy_facts" in (e.get("metadata") or {})
                ],
                key=lambda e: e.get("created_at") or "",
            )
            from services.telemetry import test_pool_risk_snapshot as tprs

            events = tprs._ReaderEvents(events)
            events.held = list(seq)
            return events

        def _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev):
            p = Path(tmp_dir) / "inv.json"
            p.write_text(
                json.dumps(
                    {
                        "inventories": [
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": rt,
                                "capital_pool_id": pool_id,
                                "binding_ids": list(by_id),
                                "expected_event_bindings": {e["event_id"]: e["binding_id"] for e in reader_ev},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            return p

        def _run_twice_and_check_stable(tmp_dir, sf, rt, reader_ev, by_id, catalog, inv_file):
            def _mk_reader():
                def r(binding_id, tenant_id=None, limit=50):
                    return []
                from services.telemetry import test_pool_risk_snapshot as tprs

                r.pool_risk_ladder_events = tprs._r8_reader(reader_ev).pool_risk_ladder_events  # type: ignore[attr-defined]
                return r

            svc1 = self._run_startup(
                tmp_dir, sf, _mk_reader(), self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            s1 = svc1.get_runtime_summary(rt, tenant_id="tenant-dev")
            svc1._runtime_summary_store.close()
            svc2 = self._run_startup(
                tmp_dir, sf, _mk_reader(), self._fake_binding_store(by_id, catalog), inventory_path=inv_file
            )
            s2 = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
            raw2 = next(iter(svc2._runtime_summary_store._summaries.values()))
            self.assertNotIn(prs.ACCOUNT_OBSERVED_AT_KEY, s2)
            for r in raw2.get(prs.ROWS_KEY) or []:
                self.assertNotIn("_sim_measured", r)
            for r in s2.get("pool_risk_snapshots") or []:
                self.assertNotIn("_measurement_observed_at", r)
            self.assertTrue(s2["pool_drawdown_ladder_history"]["history_complete"])
            self.assertEqual(s2["pool_risk_snapshots"], s1["pool_risk_snapshots"])
            self.assertEqual(s2["pool_observations"], s1["pool_observations"])
            self.assertEqual(s2["pool_drawdown_ladder_history"], s1["pool_drawdown_ladder_history"])
            return svc2, s2

        def _assert_parity(fresh_served, up_served, as_of, *, dev_expected=None, parent_expected=None):
            self.assertEqual(
                tprs._r10_strip_history_meta(up_served["pool_risk_snapshots"]),
                tprs._r10_strip_history_meta(fresh_served["pool_risk_snapshots"]),
            )
            self.assertEqual(up_served["pool_observations"], fresh_served["pool_observations"])
            self.assertEqual(
                up_served["pool_drawdown_ladder_history"], fresh_served["pool_drawdown_ladder_history"]
            )
            fresh_health = pool_policy.pool_health([], {}, fresh_served["pool_observations"], policy)
            up_health = pool_policy.pool_health([], {}, up_served["pool_observations"], policy)
            for check, expected in ((dev_check, dev_expected), (parent_check, parent_expected)):
                if check is None:
                    continue
                mp = pytest.MonkeyPatch()
                try:
                    with redirect_stdout(io.StringIO()):
                        rep_f, code_f = tprs._run_daily_main(mp, check, fresh_served, fresh_health, as_of)
                        rep_u, code_u = tprs._run_daily_main(mp, check, up_served, up_health, as_of)
                finally:
                    mp.undo()
                self.assertEqual((rep_u["verdict"], code_u), (rep_f["verdict"], code_f))
                if expected is not None:
                    self.assertEqual((rep_u["verdict"], code_u), expected)

        # Finding 1: 07Z cash=98500 vs 06Z cash=100000 across policy combinations and orders.
        for e07_kind, e06_kind in (
            ("resolved_05", "resolved_05"),
            ("resolved_05", "missing_limits"),
            ("missing_limits", "resolved_05"),
            ("no_policy", "resolved_05"),
            ("read_error", "resolved_05"),
            ("resolved_05", "read_error"),
        ):
            for order in ("07_then_06", "06_then_07"):
                with self.subTest(finding=1, e07=e07_kind, e06=e06_kind, order=order), tempfile.TemporaryDirectory() as tmp_dir:
                    d0, d1 = days[0], days[1]
                    rt = f"rt-r11m1-{e07_kind}-{e06_kind}-{order}"
                    pool_id = f"pool-r11m1-{e07_kind}-{e06_kind}-{order}"
                    e07 = tprs._r11_make_policy_event(
                        rt, 0, d0, "07", e07_kind, cash=98500.0, realized_pnl=-1500.0,
                        event_id=f"{rt}-07", pool=pool_id,
                    )
                    e06 = tprs._r11_make_policy_event(
                        rt, 0, d0, "06", e06_kind, cash=100000.0, realized_pnl=0.0,
                        event_id=f"{rt}-06", pool=pool_id,
                    )
                    pair = [e07, e06] if order == "07_then_06" else [e06, e07]
                    hb_d1 = tprs._r11_plain_hb(rt, d1, "06", f"{rt}-d1-hb", pool=pool_id)
                    rest = [
                        tprs._ladder_event(
                            "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                            created=f"{d}T06:00:00Z", event_id=f"{rt}-d{i}",
                            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                        )
                        for i, d in enumerate(days[2:], start=2)
                    ]
                    seq = [*pair, hb_d1, *rest]
                    reader_ev = _filter_9448(seq)
                    fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                    for ev in seq:
                        fresh_store.project_event(dict(ev))
                    fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                    fresh_store.close()

                    by_id, catalog = self._catalog_for(reader_ev)
                    sf = Path(tmp_dir) / "runtime_summaries.json"
                    self._write_real_b9495a9d_summary(sf, seq)
                    svc2, s2 = _run_twice_and_check_stable(
                        tmp_dir, sf, rt, reader_ev, by_id, catalog,
                        _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev),
                    )
                    raw2 = next(iter(svc2._runtime_summary_store._summaries.values()))
                    self.assertEqual(raw2[prs.ACCOUNT_KEY]["cash"], 100000.0)
                    svc2._runtime_summary_store.close()
                    if not tprs._r31_parity_or_proven_ambiguity(seq, fresh_served, s2):
                        # The stored 100000 may be an account-only read: refused, never claimed known.
                        for check in (dev_check, parent_check):
                            if check is None:
                                continue
                            mp = pytest.MonkeyPatch()
                            try:
                                with redirect_stdout(io.StringIO()):
                                    report, code = tprs._run_daily_main(mp, check, s2, pool_policy.pool_health(
                                        [], {}, s2["pool_observations"], policy), days[-1])
                            finally:
                                mp.undo()
                            self.assertEqual((report["verdict"], code), ("failed", 1))
                        continue
                    self.assertEqual(s2["pool_risk_snapshots"][0]["equity"], 98500.0)
                    self.assertEqual(s2["pool_risk_snapshots"][1]["equity"], 98500.0)
                    self.assertEqual(s2["pool_risk_snapshots"][0]["drawdown_pct"], 0.015)
                    self.assertEqual(s2["pool_risk_snapshots"][1]["drawdown_pct"], 0.015)
                    exp_pair = ("failed", 1) if e07_kind == "missing_limits" else ("passed", 0)
                    _assert_parity(fresh_served, s2, days[-1], dev_expected=exp_pair, parent_expected=exp_pair)

        # Finding 1 post-upgrade next-day plain heartbeat check.
        with self.subTest(finding="1-post-hb"), tempfile.TemporaryDirectory() as tmp_dir:
            d0, d1 = days[0], days[1]
            rt = "rt-r11m1-post-hb"
            pool_id = "pool-r11m1-post-hb"
            e07 = tprs._r11_make_policy_event(
                rt, 0, d0, "07", "resolved_05", cash=98500.0, realized_pnl=-1500.0,
                event_id=f"{rt}-07", pool=pool_id,
            )
            e06 = tprs._r11_make_policy_event(
                rt, 0, d0, "06", "resolved_05", cash=100000.0, realized_pnl=0.0,
                event_id=f"{rt}-06", pool=pool_id,
            )
            pair = [e07, e06]
            reader_ev = _filter_9448(pair)
            by_id, catalog = self._catalog_for(reader_ev)
            sf = Path(tmp_dir) / "runtime_summaries.json"
            self._write_real_b9495a9d_summary(sf, pair)
            svc2, _ = _run_twice_and_check_stable(
                tmp_dir, sf, rt, reader_ev, by_id, catalog,
                _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev),
            )
            raw_post = next(iter(svc2._runtime_summary_store._summaries.values()))
            self.assertEqual(raw_post[prs.ACCOUNT_KEY]["cash"], 98500.0)
            svc2._runtime_summary_store.project_event(
                tprs._r11_plain_hb(rt, d1, "06", f"{rt}-d1-hb", pool=pool_id)
            )
            after_hb = svc2.get_runtime_summary(rt, tenant_id="tenant-dev")
            svc2._runtime_summary_store.close()
            self.assertEqual(after_hb["pool_risk_snapshots"][0]["equity"], 98500.0)
            self.assertEqual(after_hb["pool_risk_snapshots"][1]["equity"], 98500.0)
            self.assertEqual(after_hb["pool_risk_snapshots"][1]["drawdown_utilisation"], 0.3)

        # Finding 2: forward and exact reverse order of d0 06Z .05, d1 06Z read error, d0 07Z read error.
        for label, order in (("fwd", ("d0_06", "d1_06", "d0_07")), ("rev", ("d0_07", "d1_06", "d0_06"))):
            with self.subTest(finding=2, order=label), tempfile.TemporaryDirectory() as tmp_dir:
                d0, d1 = days[0], days[1]
                rt = f"rt-r11m2-{label}"
                pool_id = f"pool-r11m2-{label}"
                by_name = {
                    "d0_06": tprs._r11_make_policy_event(rt, 0, d0, "06", "resolved_05", event_id=f"{rt}-d0-06", pool=pool_id),
                    "d1_06": tprs._r11_make_policy_event(rt, 1, d1, "06", "read_error", event_id=f"{rt}-d1-06", pool=pool_id),
                    "d0_07": tprs._r11_make_policy_event(rt, 0, d0, "07", "read_error", event_id=f"{rt}-d0-07", pool=pool_id),
                }
                rest = [
                    tprs._ladder_event(
                        "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                        created=f"{d}T06:00:00Z", event_id=f"{rt}-d{i}",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[2:], start=2)
                ]
                seq = [*[by_name[k] for k in order], *rest]
                reader_ev = _filter_9448(seq)
                fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                for ev in seq:
                    fresh_store.project_event(dict(ev))
                fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                fresh_store.close()

                by_id, catalog = self._catalog_for(reader_ev)
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, seq)
                svc2, s2 = _run_twice_and_check_stable(
                    tmp_dir, sf, rt, reader_ev, by_id, catalog,
                    _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev),
                )
                svc2._runtime_summary_store.close()
                expected_u = {"reason": "CapitalPoolReadError", "observed_at": f"{d0}T07:00:00Z"}
                self.assertEqual(s2["pool_risk_snapshots"][0]["policy_unavailable"], expected_u)
                self.assertEqual(s2["pool_risk_snapshots"][1]["policy_ref"]["unavailable_reason"], "CapitalPoolReadError")
                _assert_parity(fresh_served, s2, days[-1], dev_expected=("failed", 1), parent_expected=("failed", 1))

        # Finding 3: d1 06Z idle no_policy -> d0 07Z valuation no_policy -> d0 06Z/04Z idle read error.
        for early_hour in ("06", "04"):
            with self.subTest(finding=3, early_hour=early_hour), tempfile.TemporaryDirectory() as tmp_dir:
                d0, d1 = days[0], days[1]
                rt = f"rt-r11m3-{early_hour}"
                pool_id = f"pool-r11m3-{early_hour}"
                e_d1 = tprs._r11_make_policy_event(rt, 1, d1, "06", "no_policy", event_id=f"{rt}-d1", pool=pool_id)
                e_val07 = tprs._r11_make_policy_event(
                    rt, 0, d0, "07", "no_policy", mode="valuation", event_id=f"{rt}-val07", pool=pool_id
                )
                e_err = tprs._r11_make_policy_event(
                    rt, 0, d0, early_hour, "read_error", mode="idle", event_id=f"{rt}-err{early_hour}", pool=pool_id
                )
                rest = [
                    tprs._ladder_event(
                        "idle", rt, i, d, pool=pool_id, tenant="tenant-dev",
                        created=f"{d}T06:00:00Z", event_id=f"{rt}-d{i}",
                        version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025, fill_count=1,
                    )
                    for i, d in enumerate(days[2:], start=2)
                ]
                seq = [e_d1, e_val07, e_err, *rest]
                reader_ev = _filter_9448(seq)
                fresh_store = RuntimeSummaryProjectionStore(path=str(Path(tmp_dir) / "fresh.json"))
                for ev in seq:
                    fresh_store.project_event(dict(ev))
                fresh_served = fresh_store.get(rt, tenant_id="tenant-dev")
                fresh_store.close()

                by_id, catalog = self._catalog_for(reader_ev)
                sf = Path(tmp_dir) / "runtime_summaries.json"
                self._write_real_b9495a9d_summary(sf, seq)
                svc2, s2 = _run_twice_and_check_stable(
                    tmp_dir, sf, rt, reader_ev, by_id, catalog,
                    _inv_file(tmp_dir, rt, pool_id, by_id, reader_ev),
                )
                svc2._runtime_summary_store.close()
                self.assertEqual(s2["pool_risk_snapshots"][0]["policy_ref"]["unavailable_reason"], "risk_policy_facts_missing")
                self.assertEqual(s2["pool_risk_snapshots"][1]["policy_ref"]["unavailable_reason"], "CapitalPoolReadError")
                _assert_parity(fresh_served, s2, days[-1], dev_expected=("failed", 1), parent_expected=("failed", 1))


if __name__ == "__main__":
    unittest.main()


