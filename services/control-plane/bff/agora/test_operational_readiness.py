"""Unit tests for Agora Operational & Data Readiness (SD-AGC-06).

Verifies:
  1. operational readiness binds source snapshot and producer identity
  2. stale, empty_fresh, and unavailable are distinct and mutually exclusive
  3. route is read-only and never auth-critical (requiredForAuthentication=False)
  4. meta has no_order_route_proof='agora_operational_readiness_read_only'
  5. downstream surface statuses correctly reflect upstream source and producer health
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from .operational_readiness import (
    AgoraOperationalReadinessService,
    AgoraOperationalReadinessEnvelope,
    create_operational_readiness_router,
)


def _utc_now_iso(offset_seconds: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _twse_lny_calendar_evidence() -> dict[str, Any]:
    return {
        "market": "TW",
        "venue": "TWSE",
        "timezone": "Asia/Taipei",
        "authority": "Taiwan Stock Exchange 115 年市場開休市日期",
        "source_url": "https://www.twse.com.tw/holidaySchedule/holidaySchedule?response=json&queryYear=115",
        "fetched_at": "2026-02-23T01:00:00Z",
        "version": "twse-2026-lny-v1",
        "checksum": "55b2e23b9bd30af666a99c98da2dbbfad568dcd655631b1c6347d12ee8381596",
        "coverage_start": "2026-02-11",
        "coverage_end": "2026-02-23",
        "holidays": {
            "2026-02-12": {"name": "市場無交易，僅辦理結算交割作業"},
            "2026-02-13": {"name": "市場無交易，僅辦理結算交割作業"},
            "2026-02-16": {"name": "農曆除夕及春節"},
            "2026-02-17": {"name": "農曆除夕及春節"},
            "2026-02-18": {"name": "農曆除夕及春節"},
            "2026-02-19": {"name": "農曆除夕及春節"},
            "2026-02-20": {"name": "農曆除夕及春節"},
        },
        "trading_days": ["2026-02-11", "2026-02-23"],
    }


def _twse_source_public_holiday_snapshot() -> dict[str, Any]:
    """Return the real-adapter Source contract passed to readiness."""
    from services.source_ingestion.connectors.taiwan_official import (
        TaiwanOfficialMarketDatasetAdapter,
    )
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore

    records = TaiwanOfficialMarketDatasetAdapter(max_records=10).records_from_payload(
        "tw_price_daily",
        "TWSE",
        [
            {"Date": "1150210", "Code": "2330", "ClosingPrice": "950.00"},
            {"Date": "1150211", "Code": "2330", "ClosingPrice": "955.00"},
        ],
        trace_id="trace-readiness-governed-calendar",
    )
    with tempfile.TemporaryDirectory() as tmp_dir:
        snapshot_store = LatestMarketSnapshotStore(Path(tmp_dir) / "snapshots.jsonl")
        snapshot_store.append_normalized_records(
            records,
            ingest_run_id="ingest-twse-lny-calendar",
            observed_at="2026-02-23T02:00:00Z",
        )
        return snapshot_store.get("2330.TWSE").to_public_dict()


@pytest.fixture
def readiness_service() -> AgoraOperationalReadinessService:
    svc = AgoraOperationalReadinessService(default_sla_seconds=86400)
    svc.reset_custom_state()
    return svc


@pytest.fixture
def test_app(readiness_service: AgoraOperationalReadinessService) -> FastAPI:
    app = FastAPI()
    router = create_operational_readiness_router(
        utc_now=lambda: _utc_now_iso(0),
        service=readiness_service,
    )
    app.include_router(router)
    return app


@pytest.fixture
def client(test_app: FastAPI) -> TestClient:
    return TestClient(test_app)


# --------------------------------------------------------------------------- #
# Test Cases
# --------------------------------------------------------------------------- #

def test_operational_readiness_fresh_ok(readiness_service: AgoraOperationalReadinessService) -> None:
    """Fresh source snapshot and active producer yield 'ok' overall readiness."""
    now_iso = _utc_now_iso(0)
    source_ts = _utc_now_iso(-1800)  # 30 mins ago, well within 86400s SLA

    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-test-001",
        "source_instance_id": "src-demo-tw-stock",
        "event_time": source_ts,
        "sla_seconds": 86400,
    })
    readiness_service.set_source_instance({
        "source_instance_id": "src-demo-tw-stock",
        "desired_state": "enabled",
        "observed_state": "healthy",
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "active_binding": "rb-binding-001",
        "consumed_snapshot_id": "mss-test-001",
        "last_success_at": now_iso,
        "enqueued": 12,
        "reason": "healthy",
    })
    readiness_service.set_surface_data("journal", {"status": "ok", "count": 12, "cursor": "sig-012"})
    readiness_service.set_surface_data("decision_events", {"status": "ok", "count": 8, "cursor": "dec-008"})

    envelope = readiness_service.compose_readiness(now_iso=now_iso)

    assert isinstance(envelope, AgoraOperationalReadinessEnvelope)
    data = envelope.data
    meta = envelope.meta

    assert data.status == "ok"
    assert data.source.snapshot_id == "mss-test-001"
    assert data.source.source_instance_id == "src-demo-tw-stock"
    assert data.source.freshness == "fresh"
    assert data.source.age_seconds is not None
    assert data.source.age_seconds <= 86400

    assert data.signal_producer.status == "ok"
    assert data.signal_producer.consumed_snapshot_id == "mss-test-001"
    assert data.signal_producer.enqueued == 12

    assert data.surfaces["journal"].status == "ok"
    assert data.surfaces["journal"].count == 12
    assert data.surfaces["decision_events"].status == "ok"
    assert data.surfaces["decision_events"].count == 8

    assert meta.requiredForAuthentication is False
    assert meta.no_order_route_proof == "agora_operational_readiness_read_only"


def test_operational_readiness_stale_source(readiness_service: AgoraOperationalReadinessService) -> None:
    """Stale source snapshot degrades producer and marks surfaces as unavailable (upstream_stale)."""
    now_iso = _utc_now_iso(0)
    source_ts = _utc_now_iso(-500107)  # ~5.79 days ago (> 86400s SLA)

    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-stale-001",
        "source_instance_id": "src-demo-tw-stock",
        "event_time": source_ts,
        "sla_seconds": 86400,
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "active_binding": "rb-binding-001",
        "consumed_snapshot_id": "mss-stale-001",
        "enqueued": 0,
    })

    envelope = readiness_service.compose_readiness(now_iso=now_iso)
    data = envelope.data

    assert data.status == "degraded"
    assert data.source.freshness == "stale"
    assert data.source.age_seconds is not None
    assert data.source.age_seconds > 86400

    # Producer degraded due to stale source
    assert data.signal_producer.status == "degraded"
    assert data.signal_producer.reason == "source_snapshot_stale"

    # Surfaces marked unavailable with upstream_stale reason
    assert data.surfaces["journal"].status == "unavailable"
    assert data.surfaces["journal"].reason == "upstream_stale"
    assert data.surfaces["decision_events"].status == "unavailable"
    assert data.surfaces["decision_events"].reason == "upstream_stale"


def test_operational_readiness_empty_fresh_distinction(readiness_service: AgoraOperationalReadinessService) -> None:
    """Legitimately fresh source that produces 0 signals is 'empty_fresh', not 'unavailable' or 'stale'."""
    now_iso = _utc_now_iso(0)
    source_ts = _utc_now_iso(-600)  # 10 minutes ago (fresh)

    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-fresh-zero-001",
        "source_instance_id": "src-demo-tw-stock",
        "event_time": source_ts,
        "sla_seconds": 86400,
        "is_empty_fresh": True,
    })
    readiness_service.set_signal_producer({
        "status": "empty_fresh",
        "active_binding": "rb-binding-001",
        "consumed_snapshot_id": "mss-fresh-zero-001",
        "enqueued": 0,
        "reason": "rule_evaluation_zero_signals",
    })

    envelope = readiness_service.compose_readiness(now_iso=now_iso)
    data = envelope.data

    assert data.status == "empty_fresh"
    assert data.source.freshness == "empty_fresh"
    assert data.signal_producer.status == "empty_fresh"
    assert data.signal_producer.reason == "rule_evaluation_zero_signals"

    assert data.surfaces["journal"].status == "empty_fresh"
    assert data.surfaces["journal"].count == 0
    assert data.surfaces["journal"].reason == "rule_evaluation_zero_signals"


def test_operational_readiness_unavailable_source(readiness_service: AgoraOperationalReadinessService) -> None:
    """Unconfigured or unreachable source returns 'unavailable'."""
    now_iso = _utc_now_iso(0)
    readiness_service.reset_custom_state()  # No source configured

    envelope = readiness_service.compose_readiness(now_iso=now_iso)
    data = envelope.data

    assert data.status == "unavailable"
    assert data.source.freshness == "unavailable"
    assert data.signal_producer.status == "unavailable"
    assert data.surfaces["journal"].status == "unavailable"
    assert data.surfaces["journal"].reason == "upstream_unavailable"


def test_operational_readiness_distinct_states_matrix(readiness_service: AgoraOperationalReadinessService) -> None:
    """Ensure stale, empty_fresh, and unavailable states are mutually distinct."""
    states_observed = set()

    # 1. Stale state
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-1",
        "event_time": _utc_now_iso(-200000),
        "sla_seconds": 86400,
    })
    env_stale = readiness_service.compose_readiness(now_iso=_utc_now_iso(0))
    states_observed.add(env_stale.data.source.freshness)
    assert env_stale.data.source.freshness == "stale"

    # 2. Empty fresh state
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-2",
        "event_time": _utc_now_iso(-300),
        "sla_seconds": 86400,
        "is_empty_fresh": True,
    })
    readiness_service.set_signal_producer({"status": "empty_fresh"})
    env_empty_fresh = readiness_service.compose_readiness(now_iso=_utc_now_iso(0))
    states_observed.add(env_empty_fresh.data.source.freshness)
    assert env_empty_fresh.data.source.freshness == "empty_fresh"

    # 3. Unavailable state
    readiness_service.reset_custom_state()
    env_unavail = readiness_service.compose_readiness(now_iso=_utc_now_iso(0))
    states_observed.add(env_unavail.data.source.freshness)
    assert env_unavail.data.source.freshness == "unavailable"

    assert len(states_observed) == 3
    assert states_observed == {"stale", "empty_fresh", "unavailable"}


def test_operational_readiness_http_endpoint(client: TestClient, readiness_service: AgoraOperationalReadinessService) -> None:
    """GET /bff/agora/operational-readiness returns HTTP 200 without auth and matches contract."""
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-http-001",
        "source_instance_id": "src-demo-tw-stock",
        "event_time": _utc_now_iso(-500107),
        "sla_seconds": 86400,
    })
    readiness_service.set_signal_producer({
        "status": "degraded",
        "consumed_snapshot_id": "mss-http-001",
        "enqueued": 0,
        "reason": "source_snapshot_stale",
    })

    resp = client.get("/bff/agora/operational-readiness")
    assert resp.status_code == 200

    body = resp.json()
    assert "data" in body
    assert "meta" in body

    data = body["data"]
    meta = body["meta"]

    assert data["status"] == "degraded"
    assert data["source"]["snapshot_id"] == "mss-http-001"
    assert data["source"]["freshness"] == "stale"
    assert data["signal_producer"]["status"] == "degraded"
    assert data["signal_producer"]["reason"] == "source_snapshot_stale"
    assert data["surfaces"]["journal"]["status"] == "unavailable"
    assert data["surfaces"]["journal"]["reason"] == "upstream_stale"

    assert meta["requiredForAuthentication"] is False
    assert meta["no_order_route_proof"] == "agora_operational_readiness_read_only"
    assert meta["capability"] == "agora.operational_readiness.v1"


def test_operational_readiness_with_auth_header(client: TestClient, readiness_service: AgoraOperationalReadinessService) -> None:
    """Route handles optional auth header and attaches tenant/user audience without breaking."""
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-auth-001",
        "event_time": _utc_now_iso(-100),
        "sla_seconds": 86400,
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "consumed_snapshot_id": "mss-auth-001",
        "enqueued": 5,
    })

    # Even with an arbitrary or bearer auth header, request succeeds
    resp = client.get(
        "/bff/agora/operational-readiness",
        headers={"Authorization": "Bearer some-token", "X-Tenant-Id": "tenant-test"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["status"] == "ok"
    assert body["meta"]["requiredForAuthentication"] is False


def test_operational_readiness_tw_friday_close_fresh_on_saturday(
    readiness_service: AgoraOperationalReadinessService,
) -> None:
    """A valid Friday official TWSE close still reads 'fresh' on Saturday,
    via the same governed Taiwan market-session freshness rule used by
    execution admission, instead of the flat 86400s SLA comparison."""
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-tw-readiness-001",
        "source_instance_id": "src-tw-twse-2330",
        "symbol": "2330.TWSE",
        "event_time": "2026-08-28T05:30:00Z",
        "observed_at": "2026-08-29T11:00:00Z",
        "sla_seconds": 86400,
        "lineage": {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:checksummed"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        },
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "consumed_snapshot_id": "mss-tw-readiness-001",
        "enqueued": 3,
    })

    envelope = readiness_service.compose_readiness(now_iso="2026-08-29T12:00:00Z")
    data = envelope.data

    assert data.source.freshness == "fresh"
    assert data.status == "ok"


def test_operational_readiness_tw_friday_close_stale_after_monday_session(
    readiness_service: AgoraOperationalReadinessService,
) -> None:
    """The same Friday close is stale once Monday's own official session
    has closed, matching the fail-closed weekday behavior of admission."""
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-tw-readiness-002",
        "source_instance_id": "src-tw-twse-2330",
        "symbol": "2330.TWSE",
        "event_time": "2026-08-28T05:30:00Z",
        "observed_at": "2026-08-31T05:45:00Z",
        "sla_seconds": 86400,
        "lineage": {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:checksummed"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        },
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "consumed_snapshot_id": "mss-tw-readiness-002",
        "enqueued": 0,
    })

    envelope = readiness_service.compose_readiness(now_iso="2026-08-31T06:00:00Z")
    data = envelope.data

    assert data.source.freshness == "stale"
    assert data.status == "degraded"


def test_operational_readiness_tw_same_day_close_stale_before_session_completion(
    readiness_service: AgoraOperationalReadinessService,
) -> None:
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-tw-readiness-pre-close",
        "source_instance_id": "src-tw-twse-2330",
        "symbol": "2330.TWSE",
        "event_time": "2026-08-31T00:00:00Z",
        "observed_at": "2026-08-31T01:00:00Z",
        "sla_seconds": 86400,
        "lineage": {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:checksummed"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        },
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "consumed_snapshot_id": "mss-tw-readiness-pre-close",
        "enqueued": 0,
    })

    envelope = readiness_service.compose_readiness(now_iso="2026-08-31T01:00:00Z")

    assert envelope.data.source.freshness == "stale"
    assert envelope.data.status == "degraded"


def test_operational_readiness_tw_same_day_close_stale_for_premature_receipt(
    readiness_service: AgoraOperationalReadinessService,
) -> None:
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-tw-readiness-premature-receipt",
        "source_instance_id": "src-tw-twse-2330",
        "symbol": "2330.TWSE",
        "event_time": "2026-08-31T00:00:00Z",
        "observed_at": "2026-08-31T01:00:00Z",
        "sla_seconds": 86400,
        "lineage": {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:checksummed"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        },
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "consumed_snapshot_id": "mss-tw-readiness-premature-receipt",
        "enqueued": 0,
    })

    envelope = readiness_service.compose_readiness(now_iso="2026-08-31T06:00:00Z")

    assert envelope.data.source.freshness == "stale"
    assert envelope.data.status == "degraded"


def test_operational_readiness_tw_holiday_with_calendar_evidence(
    readiness_service: AgoraOperationalReadinessService,
) -> None:
    """A persisted Source public snapshot stays fresh across the LNY span."""
    source_snapshot = _twse_source_public_holiday_snapshot()
    source_snapshot.update({
        "source_instance_id": "src-tw-twse-2330",
        "sla_seconds": 86400,
    })
    readiness_service.set_source_snapshot(source_snapshot)
    readiness_service.set_signal_producer({
        "status": "ok",
        "consumed_snapshot_id": source_snapshot["snapshot_id"],
        "enqueued": 3,
    })

    envelope = readiness_service.compose_readiness(now_iso="2026-02-23T03:00:00Z")
    data = envelope.data

    assert data.source.freshness == "fresh"
    assert data.status == "ok"


@pytest.mark.parametrize(
    ("event_time", "observed_at"),
    [
        ("2026-08-29T12:00:01Z", "2026-08-29T12:00:00Z"),
        ("2026-08-28T05:30:00Z", "2026-08-29T12:00:01Z"),
    ],
)
def test_operational_readiness_tw_any_future_timestamp_is_stale(
    readiness_service: AgoraOperationalReadinessService,
    event_time: str,
    observed_at: str,
) -> None:
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-tw-readiness-future",
        "source_instance_id": "src-tw-twse-2330",
        "symbol": "2330.TWSE",
        "event_time": event_time,
        "observed_at": observed_at,
        "sla_seconds": 86400,
        "lineage": {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:checksummed"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        },
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "consumed_snapshot_id": "mss-tw-readiness-future",
        "enqueued": 0,
    })

    envelope = readiness_service.compose_readiness(now_iso="2026-08-29T12:00:00Z")

    assert envelope.data.source.freshness == "stale"
    assert envelope.data.status == "degraded"


def test_operational_readiness_healthy_retained_surfaces_only(
    readiness_service: AgoraOperationalReadinessService,
) -> None:
    """Retired signals/inbox surfaces are neither required nor synthesized."""
    now_iso = _utc_now_iso(0)
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-test-001",
        "source_instance_id": "src-demo-tw-stock",
        "event_time": _utc_now_iso(-1800),
        "sla_seconds": 86400,
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "active_binding": "rb-binding-001",
        "consumed_snapshot_id": "mss-test-001",
        "last_success_at": now_iso,
        "enqueued": 3,
        "reason": "healthy",
    })
    retained = ("decision_events", "journal", "candidates", "interactions", "performance")
    for key in retained:
        readiness_service.set_surface_data(key, {"status": "ok", "count": 2})

    data = readiness_service.compose_readiness(now_iso=now_iso).data

    assert set(data.surfaces) == set(retained)
    assert all(s.status == "ok" for s in data.surfaces.values())
    assert data.status == "ok"


def _make_ready_workshop_store(
    *,
    tenant_id: str = "tenant-test",
    user_id: str = "trader-001",
    ready: bool = True,
) -> Any:
    from .strategy_workshop.store import MemoryWorkshopStore

    store = MemoryWorkshopStore()
    workshop_id = "ws-001"
    strategy_id = "strat-001"
    version_id = "wv-001"
    store.create_session({
        "workshop_id": workshop_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "strategy_id": strategy_id,
        "active_strategy_spec_registry_id": strategy_id,
        "selected_version_id": version_id,
        "status": "open",
    })
    store.create_readiness_assessment({
        "assessment_id": "assess-001",
        "workshop_id": workshop_id,
        "strategy_id": strategy_id,
        "workshop_version_id": version_id,
        "strategy_spec_registry_id": strategy_id,
        "assessment_version": 1,
        "highest_ready_gate": "trading_room" if ready else "full_validation",
        "gates": [
            {"gate": "preliminary_research", "state": "ready", "requirements": []},
            {"gate": "full_validation", "state": "ready", "requirements": []},
            {"gate": "trading_room", "state": "ready" if ready else "blocked", "requirements": []},
        ],
        "assessed_at": "2026-08-29T11:55:00Z",
    })
    return store


def test_operational_readiness_no_ready_workshop_strategy_returns_not_configured_without_reads() -> None:
    """A caller with no ready Strategy Workshop StrategySpec returns not_configured and makes no authority reads."""
    from .operational_readiness import EnvironmentAgoraOperationalReadinessProvider
    from .strategy_workshop.store import MemoryWorkshopStore

    def _forbid_read_store() -> Any:
        raise AssertionError("read_store must not be called when caller has no ready workshop strategy")

    def _forbid_http(url: str, _headers: Dict[str, str], _timeout: float) -> Dict[str, Any]:
        raise AssertionError(f"runtime-manager / source-ingest must not be called: {url}")

    def _forbid_telemetry() -> list[Dict[str, Any]]:
        raise AssertionError("telemetry reader must not be called when caller has no ready workshop strategy")

    def _forbid_surfaces(_scope: Any) -> Dict[str, Any]:
        raise AssertionError("surfaces reader must not be called when caller has no ready workshop strategy")

    provider = EnvironmentAgoraOperationalReadinessProvider(
        _forbid_read_store,
        runtime_manager_url="http://runtime-manager:8081",
        source_ingest_url="http://source-ingest:8097",
        http_get_json=_forbid_http,
        telemetry_reader=_forbid_telemetry,
        surfaces_reader=_forbid_surfaces,
    )

    for workshop_store in (
        MemoryWorkshopStore(),
        _make_ready_workshop_store(tenant_id="tenant-test", user_id="trader-001", ready=False),
    ):
        app = FastAPI()
        app.include_router(
            create_operational_readiness_router(
                utc_now=lambda: "2026-08-29T12:00:00Z",
                extract_identity=lambda _auth: {
                    "user_id": "trader-001",
                    "tenant_id": "tenant-test",
                    "roles": ["operator"],
                },
                require_read_role=lambda _id: None,
                read_provider=provider,
                workshop_store=workshop_store,
            )
        )
        resp = TestClient(app).get(
            "/bff/agora/operational-readiness",
            headers={"Authorization": "Bearer token", "X-Tenant-Id": "tenant-test"},
        )
        assert resp.status_code == 200
        body = resp.json()
        data = body["data"]
        assert data["status"] == "not_configured"
        assert data["source"]["freshness"] == "not_configured"
        assert data["source"]["last_failure"] is None
        assert data["signal_producer"]["status"] == "not_configured"
        assert data["signal_producer"]["reason"] == "no_workshop_strategies"
        assert data["signal_producer"]["active_binding"] is None
        assert data["signal_producer"]["consumed_snapshot_id"] is None
        assert data["signal_producer"]["last_success_at"] is None
        for surface in data["surfaces"].values():
            assert surface["status"] == "not_configured"
            assert surface["reason"] == "no_workshop_strategies"
            assert surface["count"] == 0
            assert surface["cursor"] is None
        assert body["meta"]["audience"] == "tenant:tenant-test:user:trader-001"


def test_operational_readiness_with_ready_workshop_strategy_evaluates_authorities(
    readiness_service: AgoraOperationalReadinessService,
) -> None:
    """A caller with at least one ready workshop StrategySpec keeps normal source/producer/surface evaluation."""
    now_iso = "2026-08-29T12:00:00Z"
    source_ts = "2026-08-29T11:30:00Z"
    readiness_service.set_source_snapshot({
        "snapshot_id": "mss-ready-001",
        "source_instance_id": "src-demo-tw-stock",
        "event_time": source_ts,
        "sla_seconds": 86400,
    })
    readiness_service.set_signal_producer({
        "status": "ok",
        "active_binding": "rb-trader-001",
        "consumed_snapshot_id": "mss-ready-001",
        "last_success_at": now_iso,
        "enqueued": 4,
        "reason": "healthy",
    })
    readiness_service.set_surface_data("journal", {"status": "ok", "count": 4, "cursor": "j-4"})

    workshop_store = _make_ready_workshop_store(
        tenant_id="tenant-test",
        user_id="trader-001",
        ready=True,
    )
    app = FastAPI()
    app.include_router(
        create_operational_readiness_router(
            utc_now=lambda: now_iso,
            extract_identity=lambda _auth: {
                "user_id": "trader-001",
                "tenant_id": "tenant-test",
                "roles": ["operator"],
            },
            require_read_role=lambda _id: None,
            service=readiness_service,
            workshop_store=workshop_store,
        )
    )
    resp = TestClient(app).get(
        "/bff/agora/operational-readiness",
        headers={"Authorization": "Bearer token", "X-Tenant-Id": "tenant-test"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "ok"
    assert data["source"]["freshness"] == "fresh"
    assert data["signal_producer"]["active_binding"] == "rb-trader-001"
    assert data["signal_producer"]["consumed_snapshot_id"] == "mss-ready-001"
    assert data["surfaces"]["journal"]["status"] == "ok"
    assert data["surfaces"]["journal"]["count"] == 4


def test_agora_router_wires_workshop_store_into_operational_readiness_and_performance_attribution() -> None:
    """create_agora_router passes workshop_store into operational readiness and performance attribution."""
    from fastapi import HTTPException
    from .router import create_agora_router

    def _forbid_read_store() -> Any:
        raise AssertionError("get_read_store must not be called for trader with no workshop strategy")

    def _forbid_journey_store() -> Any:
        raise AssertionError("get_trade_journey_store must not be called for trader with no workshop strategy")

    app = FastAPI()
    agora_router = create_agora_router(
        extract_identity=lambda _auth, **_kw: {
            "user_id": "trader-empty",
            "tenant_id": "tenant-test",
            "roles": ["operator"],
        },
        require_read_role=lambda _id: None,
        require_write_role=lambda _id: None,
        bff_error=lambda status, _code, msg, _reason, **_kw: HTTPException(status, detail=msg),
        utc_now=lambda: "2026-11-26T15:00:00Z",
        get_read_store=_forbid_read_store,
        get_trade_journey_store=_forbid_journey_store,
        sync_servant_agent=lambda _p: {},
        decision_lock_owner=None,
    )
    app.include_router(agora_router)
    client = TestClient(app)

    readiness_resp = client.get(
        "/bff/agora/operational-readiness",
        headers={"Authorization": "Bearer token", "X-Tenant-Id": "tenant-test"},
    )
    assert readiness_resp.status_code == 200
    r_data = readiness_resp.json()["data"]
    assert r_data["status"] == "not_configured"
    assert r_data["source"]["freshness"] == "not_configured"
    assert r_data["source"]["last_failure"] is None
    assert r_data["signal_producer"]["reason"] == "no_workshop_strategies"
    assert r_data["signal_producer"]["active_binding"] is None
    assert r_data["signal_producer"]["consumed_snapshot_id"] is None
    assert r_data["signal_producer"]["last_success_at"] is None
    for surface in r_data["surfaces"].values():
        assert surface["reason"] == "no_workshop_strategies"

    perf_resp = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy",
        headers={"Authorization": "Bearer token", "X-Tenant-Id": "tenant-test"},
    )
    assert perf_resp.status_code == 200
    p_body = perf_resp.json()
    assert p_body["data"]["items"] == []
    assert p_body["meta"]["surfaces"]["strategy_directory"]["reason"] == "no_workshop_strategies"


def test_operational_readiness_workshop_store_exception_reports_unavailable() -> None:
    """When workshop_store raises, readiness reports unavailable with workshop_store_unavailable instead of not_configured."""

    class _RaisingWorkshopStore:
        def list_sessions(self, **_kwargs: Any) -> Any:
            raise RuntimeError("workshop database connection failed")

    def _forbid_read_store() -> Any:
        raise AssertionError("get_read_store must not be called when workshop_store raises")

    app = FastAPI()
    app.include_router(
        create_operational_readiness_router(
            utc_now=lambda: "2026-11-26T15:00:00Z",
            extract_identity=lambda _auth: {
                "user_id": "trader-001",
                "tenant_id": "tenant-test",
                "roles": ["operator"],
            },
            require_read_role=lambda _id: None,
            get_read_store=_forbid_read_store,
            workshop_store=_RaisingWorkshopStore(),
        )
    )
    resp = TestClient(app).get(
        "/bff/agora/operational-readiness",
        headers={"Authorization": "Bearer token", "X-Tenant-Id": "tenant-test"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "unavailable"
    assert data["source"]["freshness"] == "unavailable"
    assert data["source"]["last_failure"] == "workshop_store_unavailable"
    assert data["signal_producer"]["status"] == "unavailable"
    assert data["signal_producer"]["reason"] == "workshop_store_unavailable"
    assert data["signal_producer"]["active_binding"] is None
    for surface in data["surfaces"].values():
        assert surface["status"] == "unavailable"
        assert surface["reason"] == "workshop_store_unavailable"
        assert surface["freshness"] == "unavailable"
        assert surface["count"] == 0
        assert surface["cursor"] is None


def test_runtime_readiness_mints_scoped_credentials_for_each_route():
    import os
    from types import SimpleNamespace
    from unittest.mock import patch
    from services.runtime_auth_inbound import validate_request_auth
    from .operational_readiness import EnvironmentAgoraOperationalReadinessProvider

    env = {
        "PANTHEON_RUNTIME_AUTH_MODE": "strict",
        "PANTHEON_RUNTIME_JWT_SECRET": "readiness-fixture",
        "PANTHEON_RUNTIME_JWT_AUDIENCE": "runtime",
        "PANTHEON_RUNTIME_JWT_ISSUER": "fixture",
        "PANTHEON_RUNTIME_MANAGER_TOKEN": "legacy:admin",
        "PANTHEON_BFF_TENANT_ID": "tenant-a",
    }
    binding = {"binding_id": "a", "status": "active", "metadata": {"tenant_id": "tenant-a"}}
    now = 1000

    def read(url, headers, timeout):
        nonlocal now
        fleet = url.endswith("/desired-state?stage=paper")
        role = "operator" if fleet else "viewer"
        ctx = validate_request_auth(authorization=headers["Authorization"], required_roles=[role])
        assert ctx.roles == {role}
        assert headers["X-Tenant-Id"] == ctx.claims["tenant_id"] == "tenant-a"
        assert ctx.claims["iat"] == now
        now += 119
        if fleet:
            return {"bindings": [{"binding_id": "b", "tenant_id": "tenant-b"}, binding]}
        assert url.endswith("/runtime-bindings/a")
        return binding

    with patch.dict(os.environ, env, clear=True), patch("time.time", lambda: now):
        provider = EnvironmentAgoraOperationalReadinessProvider(
            lambda: None, runtime_manager_url="http://runtime.test", http_get_json=read,
        )
        for _ in range(2):
            assert provider._active_binding(SimpleNamespace(tenant_id="tenant-a")) == binding
        with pytest.raises(ValueError, match="tenant"):
            provider._active_binding(SimpleNamespace(tenant_id="tenant-b"))
