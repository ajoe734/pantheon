"""Runtime submission events through PostgreSQL and the journey read API."""
from uuid import uuid4

import psycopg
import pytest

from services.control_plane.bff.tests.test_trade_journey_readable import HEADERS, LIST, client
from services.control_plane.bff.trade_journey_projection_store import TradeJourneyProjectionStore
from services.execution.lean_runtime.test_paper_submission_no_trade_status import (
    NO_TRADE_CASES, NOW, produce_case,
)
from services.trade_journey.lifecycle_projector import RelationalLifecycleProjector
from services.trade_journey.projection_store import ProjectionStore
from services.trade_journey.test_projection_store import _ephemeral_pg_cluster, postgres_dsn  # noqa: F401


@pytest.mark.parametrize("case", NO_TRADE_CASES)
def test_submission_no_trade_runtime_postgres_api_roundtrip(case, postgres_dsn, tmp_path, monkeypatch):
    events, telemetry, _, _ = produce_case(case, tmp_path, monkeypatch)
    [source] = telemetry
    assert source["event_type"] == "paper_order_simulated"
    assert source["metadata"]["risk_status"] == "skipped"
    jid = source["journey_id"]
    reason = events[0].metadata["reason_code"]
    schema = "test_submission_nt_" + uuid4().hex[:8]
    store = ProjectionStore(postgres_dsn, schema=schema, bootstrap=True)
    rows = [{"ingested_seq": 1, "ingested_at": NOW, "created_at": source["created_at"],
             "event_id": source["event_id"], "event_type": source["event_type"], "payload": source}]
    try:
        projector = RelationalLifecycleProjector(store, deployment_sha="submission-status-test", clock=lambda: NOW)
        result = projector.project_records(rows, mode="live", source_high_watermark=1)
        assert result.accepted == 1 and result.quarantined == 0
        reader = TradeJourneyProjectionStore(postgres_dsn, schema=schema, token_secret="s" * 32)
        with client(reader) as api:
            response = api.get(LIST, headers=HEADERS)
            assert response.status_code == 200, response.text
            [item] = response.json()["data"]["items"]
            assert item["journey_id"] == jid
            assert item["status"] == "no_order"
            assert item["outcome"]["kind"] == "no_trade"
            assert item["outcome"]["reason_code"] == reason
            query = "?tenant_id=tenant-dev&environment=paper"
            response = api.get(f"/bff/management/trade-journeys/{jid}{query}", headers=HEADERS)
            assert response.status_code == 200, response.text
            detail = response.json()["data"]
            assert detail["status"] == "no_order"
            assert detail["stages"]["order_submission"]["status"] == "skipped"
            assert all(stage["status"] != "succeeded" for stage in detail["stages"].values())
            assert detail["outcome"] == item["outcome"]
            response = api.get(f"/bff/management/trade-journeys/{jid}/timeline{query}", headers=HEADERS)
            assert response.status_code == 200, response.text
            order = next(e for e in response.json()["data"]["items"] if e["stage"] == "order_submission")
            assert order["reason_code"] == reason
            if case == "already_at_target":
                expected = {
                    "target_notional": 10000.0,
                    "existing_same_direction_exposure": 10125.0,
                    "existing_same_direction_weight": 0.100938,
                    "also_zero_caps": ["max_single_name_weight"],
                    "requested_quantity": 45.0,
                }
                assert item["outcome"]["reason_detail"] == expected
                assert detail["outcome"]["reason_detail"] == expected
                assert order["reason_detail"] == expected
        replay = RelationalLifecycleProjector(store, clock=lambda: NOW).project_records(
            rows, mode="replay", source_high_watermark=1,
        )
        assert replay.accepted == 0 and replay.duplicates == 1
    finally:
        store.close()
        with psycopg.connect(postgres_dsn) as conn:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
