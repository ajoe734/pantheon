"""Focused tests for services/telemetry/heartbeat_retention.py (TELEMETRY-HEARTBEAT-RETENTION-20261117)."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from typing import Any
import urllib.parse
import uuid

import pytest

from scripts.capture_canonical_telemetry_baseline import (
    capture_telemetry_baseline,
    validate_baseline_artifact,
)
from scripts.disposable_container import PostgresUnavailable, postgres_container
from scripts.deploy.staging_sanitize import OWNER_STORE_PATHS, verify_backup_restore_readability
from scripts.project_console_data_rankings_to_bff_surfaces import project_rankings
from services.control_plane.bff.personas.service import _pm12_quarter_metrics
from services.trade_journey.correlation_envelope import (
    mint_trade_envelope,
    propagate_envelope,
)
from services.telemetry.heartbeat_retention import (
    HEARTBEAT_READERS,
    HEARTBEAT_SUMMARY_TABLE,
    INFRASTRUCTURE_HEALTH_READERS,
    INFRA_HEALTH_RETENTION_DAYS_ENV,
    INGESTED_SEQ_CONSUMERS,
    HeartbeatRetentionJob,
    HeartbeatRetentionReaderBlocker,
    check_infra_health_readers_against_retention_window,
    check_readers_against_retention_window,
    compute_hourly_summaries_from_rows,
    extract_referenced_event_ids_from_record,
    parse_infra_health_retention_days,
    parse_retention_days,
    rebuild_runtime_summaries_from_db,
    resolve_protected_infrastructure_health_event_ids,
    resolve_protected_telemetry_anchor_event_ids,
    run_heartbeat_retention,
    truncate_utc_hour,
    STATE_SNAPSHOT_KEEP_STATUSES,
    STATE_SNAPSHOT_PRUNE_SQL,
)
from services.telemetry.ingest_svc import (
    INFRASTRUCTURE_HEALTH_SCHEMA_VERSION,
    build_postgres_event_reader,
    build_postgres_write_fn,
)
from services.telemetry.lineage_read import LineageReadService
import services.telemetry.main as telemetry_main
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.trade_journey.lifecycle_projector import (
    PostgresLifecycleSource,
    RelationalLifecycleProjector,
)
from services.trade_journey.projection_store import ProjectionStore

ROOT = Path(__file__).resolve().parents[2]
MIGRATE = ROOT / "scripts/db_migrate.sh"
TRADE_JOURNEY_MIGRATION = (
    ROOT / "services/trade_journey/migrations/001_create_trade_journey_projection_schema.sql"
)

HOSTED_RUNTIME_IDS = ("rt-49c1c3d1", "rt-3b65a843", "rt-ad81501b", "rt-3252fa75")


@pytest.fixture(scope="module")
def pg_cluster():
    explicit = os.environ.get("TELEMETRY_TEST_PG_DSN")
    if explicit:
        yield explicit
        return
    import asyncpg  # type: ignore[import]

    def _connect(dsn):
        async def _probe():
            conn = await asyncpg.connect(dsn, timeout=1.0)
            await conn.close()

        asyncio.run(_probe())

    try:
        with postgres_container("pantheon-hb-ret", _connect) as dsn:
            yield dsn
    except PostgresUnavailable as exc:
        pytest.skip(str(exc))


async def _create_migrated_db(admin_dsn: str, db_name: str, *, with_trade_journey: bool = True) -> str:
    import asyncpg  # type: ignore[import]

    conn = await asyncpg.connect(admin_dsn)
    try:
        await conn.execute(f"DROP DATABASE IF EXISTS {db_name}")
        await conn.execute(f"CREATE DATABASE {db_name}")
    finally:
        await conn.close()
    parsed = urllib.parse.urlparse(admin_dsn)
    db_dsn = parsed._replace(path=f"/{db_name}").geturl()

    sql = subprocess.run(
        ["bash", str(MIGRATE), "--print-sql"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    conn = await asyncpg.connect(db_dsn)
    try:
        await conn.execute(sql)
        if with_trade_journey:
            tj_sql = TRADE_JOURNEY_MIGRATION.read_text(encoding="utf-8")
            await conn.execute(tj_sql)
    finally:
        await conn.close()
    return db_dsn


def _build_hosted_event(
    event_type: str,
    *,
    runtime_id: str,
    created_at: datetime,
    event_id: str | None = None,
    connectivity_status: str = "connected",
    metrics: dict[str, Any] | None = None,
    metadata_extra: dict[str, Any] | None = None,
    pnl_as_of: str | None = None,
    journey_id: str | None = None,
    loop_run_id: str | None = None,
    sequence_no: int | None = None,
    causal_parent_id: str | None = None,
) -> dict[str, Any]:
    iso_ts = created_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    binding_id = f"rb-{runtime_id}"
    pool_id = f"pool-{runtime_id}"
    artifact_id = f"art-{runtime_id}"
    plan_id = f"plan-{runtime_id}"
    pcb_id = f"pcb-{runtime_id}"
    persona_id = f"persona-{runtime_id}"
    strategy_id = f"strat-{runtime_id}"
    trace_id = f"trace-{runtime_id}"
    eid = event_id or f"evt-{runtime_id}-{event_type}-{uuid.uuid4().hex[:10]}"

    base_meta: dict[str, Any] = {
        "tenant_id": "tenant-dev",
        "runtime_package": "paper_execution_runtime",
        "runtime_binding_effective_at": "2026-10-01T00:00:00Z",
        "engine_bridge_repo": "ajoe734/pantheon-lean.git",
        "engine_bridge_path": "pantheon/lean",
        "engine_bridge_commit": "22b89367a56cdbb4fb8a7345fc7c4ad1d293a118",
        "runtime_adapter_version": "1.0.0",
        "persona_id": persona_id,
    }
    if event_type == "heartbeat":
        base_meta.update(
            {
                "connectivity_status": connectivity_status,
                "broker_status": "ok",
                "runtime_heartbeat": {
                    "connectivity_status": connectivity_status,
                    "broker_status": "ok",
                    "queue_lag_ms": 4.5,
                    "event_delivery_lag_ms": 2.1,
                },
                "performance_telemetry": {
                    "status": "unchanged",
                    "code": "performance_sample_unchanged",
                    "as_of": "2026-11-15T00:00:00Z",
                    "fill_count": 1,
                },
                "member_virtual_books": [
                    {
                        "persona_id": persona_id,
                        "allocated_capital": 250000.0,
                        "nav": 255000.0,
                    }
                ],
            }
        )
    if metadata_extra:
        base_meta.update(metadata_extra)

    ev: dict[str, Any] = {
        "event_id": eid,
        "event_type": event_type,
        "created_at": iso_ts,
        "tenant_id": "tenant-dev",
        "environment": "paper",
        "deployment_stage": "paper",
        "execution_mode": "paper",
        "binding_id": binding_id,
        "runtime_id": runtime_id,
        "capital_pool_id": pool_id,
        "artifact_id": artifact_id,
        "artifact_version": "1.0.0",
        "plan_id": plan_id,
        "persona_capital_binding_id": pcb_id,
        "trace_id": trace_id,
        "target": {
            "strategy_id": strategy_id,
            "artifact_version": "1.0.0",
            "artifact_type": "execution_bundle",
        },
        "metrics": (
            metrics
            if metrics is not None
            else ({"heartbeat": 1} if event_type == "heartbeat" else {"action": event_type})
        ),
        "metadata": base_meta,
    }
    if pnl_as_of:
        ev["pnl_as_of"] = pnl_as_of
    if journey_id and loop_run_id and sequence_no is not None:
        envelope: dict[str, Any] = {
            "schema_version": "pantheon.correlation-envelope.v1",
            "tenant_id": "tenant-dev",
            "environment": "paper",
            "execution_mode": "paper",
            "source_mode": "live",
            "journey_id": journey_id,
            "run_id": loop_run_id,
            "loop_run_id": loop_run_id,
            "signal_id": f"sig-{journey_id}",
            "strategy_id": strategy_id,
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "capital_pool_id": pool_id,
            "persona_id": persona_id,
            "persona_capital_binding_id": pcb_id,
            "artifact_id": artifact_id,
            "artifact_version": "1.0.0",
            "plan_id": plan_id,
            "trace_id": trace_id,
            "sequence_no": sequence_no,
            "occurred_at": iso_ts,
        }
        if causal_parent_id:
            envelope["causation_event_id"] = causal_parent_id
            ev["causal_parent_id"] = causal_parent_id
            ev["metadata"]["causal_parent_id"] = causal_parent_id
        ev["journey_id"] = journey_id
        ev["run_id"] = loop_run_id
        ev["loop_run_id"] = loop_run_id
        ev["signal_id"] = f"sig-{journey_id}"
        ev["sequence_no"] = sequence_no
        ev["source_mode"] = "live"
        ev["authority_refs"] = {"persona_id": persona_id}
        ev["correlation_envelope"] = envelope
        ev["metadata"]["correlation_envelope"] = envelope
        ev["metadata"]["sequence_no"] = sequence_no
    return ev


def _strip_volatile_summary_fields(summary: dict[str, Any]) -> dict[str, Any]:
    cleaned = copy.deepcopy(summary)
    cleaned.pop("projection_updated_at", None)
    return cleaned


# ---------------------------------------------------------------------------
# Unit tests for inventories, reader window gate, and summary folding
# ---------------------------------------------------------------------------


def test_ingested_seq_consumers_and_heartbeat_readers_inventories_are_complete() -> None:
    consumer_modules = {item["module"] for item in INGESTED_SEQ_CONSUMERS}
    assert "services/trade_journey/lifecycle_projector.py" in consumer_modules
    assert "services/trade_journey/incremental_materializer.py" in consumer_modules
    assert "services/trade_journey/projection_store.py" in consumer_modules
    assert "services/telemetry/runtime_summary.py" in consumer_modules
    assert "services/telemetry/ingest_svc.py" in consumer_modules
    assert "services/control-plane/bff/trade_journey_projection_store.py" in consumer_modules
    assert "services/control-plane/bff/agora/operational_readiness.py" in consumer_modules
    assert "services/trade_journey/hosted_lifecycle_probe.py" in consumer_modules
    assert "services/trade_journey/hosted_lifecycle_stimulus.py" in consumer_modules
    assert all(item["stalls_on_ingested_seq_gaps"] is False for item in INGESTED_SEQ_CONSUMERS)

    check = check_readers_against_retention_window(3.0)
    assert check["all_readers_within_window"] is True
    assert check["max_reader_required_age_seconds"] <= 3 * 86400
    assert len(HEARTBEAT_READERS) >= 7


def test_reader_requiring_older_heartbeats_blocks_retention_without_deleting() -> None:
    custom_readers = [
        *HEARTBEAT_READERS,
        {
            "reader_id": "hypothetical_long_horizon_heartbeat_reader",
            "module": "services/hypothetical/reader.py",
            "oldest_heartbeat_needed_seconds": 5 * 86400,
        },
    ]
    with pytest.raises(HeartbeatRetentionReaderBlocker) as exc_info:
        check_readers_against_retention_window(3.0, readers=custom_readers)
    assert exc_info.value.reader_id == "hypothetical_long_horizon_heartbeat_reader"
    assert exc_info.value.required_seconds == 5 * 86400


def test_compute_hourly_summaries_tracks_count_bounds_largest_gap_and_last_status() -> None:
    rows = [
        {
            "event_id": "hb-1",
            "event_type": "heartbeat",
            "created_at": "2026-11-10T08:00:02Z",
            "ingested_seq": 10,
            "runtime_id": "rt-49c1c3d1",
            "connectivity_status": "connected",
        },
        {
            "event_id": "hb-2",
            "event_type": "heartbeat",
            "created_at": "2026-11-10T08:00:12Z",
            "ingested_seq": 11,
            "runtime_id": "rt-49c1c3d1",
            "connectivity_status": "connected",
        },
        {
            "event_id": "hb-3",
            "event_type": "heartbeat",
            "created_at": "2026-11-10T08:01:00Z",
            "ingested_seq": 12,
            "runtime_id": "rt-49c1c3d1",
            "connectivity_status": "degraded",
        },
    ]
    summaries = compute_hourly_summaries_from_rows(rows)
    assert len(summaries) == 1
    s = summaries[0]
    assert s.runtime_id == "rt-49c1c3d1"
    assert s.hour_bucket == datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)
    assert s.heartbeat_count == 3
    assert s.first_heartbeat_at == datetime(2026, 11, 10, 8, 0, 2, tzinfo=timezone.utc)
    assert s.last_heartbeat_at == datetime(2026, 11, 10, 8, 1, 0, tzinfo=timezone.utc)
    assert s.largest_gap_seconds == pytest.approx(48.0)
    assert s.last_connectivity_status == "degraded"


# ---------------------------------------------------------------------------
# Live PostgreSQL tests for AC 1, 2, 3, 4, 5, 8, 9, 10
# ---------------------------------------------------------------------------


def test_retention_summarizes_hours_before_deleting_in_bounded_batches_and_preserves_other_events(
    pg_cluster: str,
) -> None:
    """AC 1 & AC 2: Multi-batch deletion within an hour summarizes the full hour first and never deletes summary or non-heartbeat rows."""
    import asyncpg  # type: ignore[import]

    db_dsn = asyncio.run(_create_migrated_db(pg_cluster, "test_hb_batches", with_trade_journey=False))
    now = datetime(2026, 11, 17, 0, 0, 0, tzinfo=timezone.utc)
    old_hour_1 = datetime(2026, 11, 10, 14, 0, 0, tzinfo=timezone.utc)
    old_hour_2 = datetime(2026, 11, 11, 9, 0, 0, tzinfo=timezone.utc)
    recent_hour = datetime(2026, 11, 16, 12, 0, 0, tzinfo=timezone.utc)

    write_fn = build_postgres_write_fn(db_dsn)
    batch: list[dict[str, Any]] = []

    # 10 old heartbeats in old_hour_1 with gaps: 5s, 5s, ..., and one 25s gap; last status = degraded
    ts = old_hour_1 + timedelta(seconds=10)
    for i in range(10):
        if i == 5:
            ts += timedelta(seconds=25)
        elif i > 0:
            ts += timedelta(seconds=5)
        batch.append(
            _build_hosted_event(
                "heartbeat",
                runtime_id="rt-49c1c3d1",
                created_at=ts,
                event_id=f"hb-old-h1-{i}",
                connectivity_status="degraded" if i == 9 else "connected",
            )
        )

    # 6 old heartbeats in old_hour_2
    for i in range(6):
        batch.append(
            _build_hosted_event(
                "heartbeat",
                runtime_id="rt-3b65a843",
                created_at=old_hour_2 + timedelta(seconds=i * 15),
                event_id=f"hb-old-h2-{i}",
                connectivity_status="connected",
            )
        )

    # Old non-heartbeat events (must NEVER be deleted)
    batch.append(
        _build_hosted_event(
            "deploy_started",
            runtime_id="rt-49c1c3d1",
            created_at=old_hour_1,
            event_id="evt-deploy-old-1",
        )
    )
    batch.append(
        _build_hosted_event(
            "pnl_snapshot",
            runtime_id="rt-49c1c3d1",
            created_at=old_hour_1 + timedelta(minutes=30),
            event_id="evt-pnl-old-1",
            metrics={"pnl": 1500.0},
        )
    )

    # Recent heartbeats within the 3-day window (must be retained)
    for i in range(4):
        batch.append(
            _build_hosted_event(
                "heartbeat",
                runtime_id="rt-49c1c3d1",
                created_at=recent_hour + timedelta(seconds=i * 15),
                event_id=f"hb-recent-{i}",
            )
        )

    res_write = asyncio.run(write_fn(batch))
    assert res_write.success

    # Run with small batch_size=4 and max_batches=2 first to prove bounded multi-step batching
    run1 = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            batch_size=4,
            max_batches=2,
            statement_timeout_ms=10000,
        )
    )
    assert run1.status == "ok"
    assert run1.batches_executed == 2
    assert run1.rows_deleted == 8

    # Finish remaining old heartbeats in run2
    run2 = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            batch_size=4,
            max_batches=10,
            statement_timeout_ms=10000,
        )
    )
    assert run2.status == "ok"
    assert run2.rows_deleted == 8

    async def _verify():
        conn = await asyncpg.connect(db_dsn)
        try:
            remaining = await conn.fetch(
                "SELECT event_id, event_type FROM public.telemetry_events ORDER BY ingested_seq ASC"
            )
            remaining_ids = [r["event_id"] for r in remaining]
            assert "evt-deploy-old-1" in remaining_ids
            assert "evt-pnl-old-1" in remaining_ids
            assert [f"hb-recent-{i}" for i in range(4)] == [
                r["event_id"] for r in remaining if r["event_type"] == "heartbeat"
            ]

            summaries = await conn.fetch(
                f"SELECT * FROM {HEARTBEAT_SUMMARY_TABLE} ORDER BY hour_bucket ASC, runtime_id ASC"
            )
            assert len(summaries) == 2

            s1 = summaries[0]
            assert s1["runtime_id"] == "rt-49c1c3d1"
            assert s1["hour_bucket"] == old_hour_1
            assert s1["heartbeat_count"] == 10
            assert s1["first_heartbeat_at"] == old_hour_1 + timedelta(seconds=10)
            assert s1["last_heartbeat_at"] == old_hour_1 + timedelta(seconds=10 + 8 * 5 + 25)
            assert float(s1["largest_gap_seconds"]) == pytest.approx(25.0)
            assert s1["last_connectivity_status"] == "degraded"

            s2 = summaries[1]
            assert s2["runtime_id"] == "rt-3b65a843"
            assert s2["hour_bucket"] == old_hour_2
            assert s2["heartbeat_count"] == 6
            assert float(s2["largest_gap_seconds"]) == pytest.approx(15.0)
            assert s2["last_connectivity_status"] == "connected"
        finally:
            await conn.close()

    asyncio.run(_verify())


def test_retention_respects_consumer_checkpoints_and_lifecycle_projector_crosses_ingested_seq_gaps(
    pg_cluster: str,
) -> None:
    """AC 3 & AC 4: Never deletes rows ahead of consumer checkpoint; projector advances across resulting ingested_seq gaps without stalling."""
    import asyncpg  # type: ignore[import]

    db_dsn = asyncio.run(_create_migrated_db(pg_cluster, "test_hb_seq_gap", with_trade_journey=True))
    now = datetime(2026, 11, 17, 0, 0, 0, tzinfo=timezone.utc)
    old_t0 = datetime(2026, 11, 10, 10, 0, 0, tzinfo=timezone.utc)
    recent_t0 = datetime(2026, 11, 16, 10, 0, 0, tzinfo=timezone.utc)

    write_fn = build_postgres_write_fn(db_dsn)

    def _lc_event(
        event_type: str,
        *,
        created_at: datetime,
        event_id: str,
        sequence_no: int,
        envelope: dict[str, Any],
    ) -> dict[str, Any]:
        ev = _build_hosted_event(
            event_type,
            runtime_id="rt-49c1c3d1",
            created_at=created_at,
            event_id=event_id,
        )
        ev["run_id"] = "lr-001"
        ev["signal_id"] = "sig-001"
        ev["authority_refs"] = {"persona_id": "persona-rt-49c1c3d1"}
        ev["correlation_envelope"] = envelope
        ev["metadata"].update(
            {
                "run_id": "lr-001",
                "signal_id": "sig-001",
                "persona_id": "persona-rt-49c1c3d1",
                "sequence_no": sequence_no,
                "causal_parent_id": envelope["causation_event_id"],
                "decision_id": "dec-001",
                "client_order_id": "coid-001",
                "order_id": "oid-001",
                "reconciliation_id": "rec-001",
                "correlation_envelope": envelope,
            }
        )
        return ev

    # First batch: 1 old lifecycle event + 5 old heartbeats + 1 old lifecycle event
    eid_sig = str(uuid.UUID(int=1))
    eid_dec = str(uuid.UUID(int=2))
    eid_risk = str(uuid.UUID(int=3))
    env1 = mint_trade_envelope(
        {
            "tenant_id": "tenant-dev",
            "environment": "paper",
            "trace_id": "20000000-0000-0000-0000-000000000001",
        },
        producer="execution.signal-decision",
        event_id=eid_sig,
        journey_id="j-001",
        now=old_t0.isoformat().replace("+00:00", "Z"),
    )
    ev_sig_1 = _lc_event(
        "signal_generation",
        created_at=old_t0,
        event_id=eid_sig,
        sequence_no=1,
        envelope=env1,
    )
    old_hbs = [
        _build_hosted_event(
            "heartbeat",
            runtime_id="rt-49c1c3d1",
            created_at=old_t0 + timedelta(seconds=10 * (i + 1)),
            event_id=f"evt-hb-gap-{i}",
        )
        for i in range(5)
    ]
    t_dec = old_t0 + timedelta(minutes=2)
    env2 = propagate_envelope(
        env1,
        producer="test.lifecycle",
        event_id=eid_dec,
        event_time=t_dec.isoformat().replace("+00:00", "Z"),
    )
    ev_dec_1 = _lc_event(
        "trade_decision",
        created_at=t_dec,
        event_id=eid_dec,
        sequence_no=2,
        envelope=env2,
    )
    asyncio.run(write_fn([ev_sig_1, *old_hbs, ev_dec_1]))

    # Before the projector runs, trade_journey_projection.controller has 0 rows (checkpoint=0).
    # Retention must NOT delete any row before the consumer passes it!
    pre_projector_res = asyncio.run(
        run_heartbeat_retention(db_dsn, now=now, retention_days=3)
    )
    assert pre_projector_res.safe_ingested_seq == 0
    assert pre_projector_res.rows_deleted == 0

    # Also test that a reader blocker prevents deletion
    with pytest.raises(HeartbeatRetentionReaderBlocker):
        asyncio.run(
            run_heartbeat_retention(
                db_dsn,
                now=now,
                retention_days=3,
                readers=[
                    {
                        "reader_id": "test_blocking_reader",
                        "module": "services/test/reader.py",
                        "oldest_heartbeat_needed_seconds": 10 * 86400,
                    }
                ],
            )
        )

    # Now project only up to ingested_seq=3 (passing 2 of the 5 old heartbeats)
    store = ProjectionStore(db_dsn, schema="trade_journey_projection")
    projector = RelationalLifecycleProjector(
        store,
        deployment_sha="22b89367a56cdbb4fb8a7345fc7c4ad1d293a118",
        controller_id="canonical-lifecycle-projector",
    )
    source = PostgresLifecycleSource(db_dsn, include_non_lifecycle=True)

    async def _step_partial_projector():
        high = await source.high_watermark()
        rows = await source.fetch_after(0, limit=3)
        projector.project_records(
            rows,
            mode="live",
            source_high_watermark=high,
            source_frontier_seq=int(rows[-1]["ingested_seq"]),
        )

    asyncio.run(_step_partial_projector())
    assert projector.checkpoint == 3

    # Retention now deletes only the 2 old heartbeats with ingested_seq <= 3
    partial_ret = asyncio.run(
        run_heartbeat_retention(db_dsn, now=now, retention_days=3)
    )
    assert partial_ret.safe_ingested_seq == 3
    assert partial_ret.rows_deleted == 2

    # Advance projector across the remaining events
    async def _step_full_projector():
        high = await source.high_watermark()
        rows = await source.fetch_after(projector.checkpoint, limit=50)
        projector.project_records(
            rows,
            mode="live",
            source_high_watermark=high,
            source_frontier_seq=source.last_frontier_seq,
        )

    asyncio.run(_step_full_projector())
    assert projector.checkpoint == 7
    assert projector.controller["backlog"] == 0

    # Now append more old heartbeats + a newer lifecycle event, advance checkpoint ONLY via frontier after deleting heartbeats
    more_old_hbs = [
        _build_hosted_event(
            "heartbeat",
            runtime_id="rt-49c1c3d1",
            created_at=old_t0 + timedelta(minutes=5, seconds=10 * (i + 1)),
            event_id=f"evt-hb-gap-late-{i}",
        )
        for i in range(4)
    ]
    env3 = propagate_envelope(
        env2,
        producer="test.lifecycle",
        event_id=eid_risk,
        event_time=recent_t0.isoformat().replace("+00:00", "Z"),
    )
    ev_risk_1 = _lc_event(
        "risk_evaluation",
        created_at=recent_t0,
        event_id=eid_risk,
        sequence_no=3,
        envelope=env3,
    )
    asyncio.run(write_fn([*more_old_hbs, ev_risk_1]))

    # Delete the remaining 3 old heartbeats that are <= checkpoint 7
    ret2 = asyncio.run(run_heartbeat_retention(db_dsn, now=now, retention_days=3))
    assert ret2.rows_deleted == 3

    # Also simulate a gap ahead of the projector (e.g. after historical heartbeat cleanup) and verify
    # the projector crosses the ingested_seq hole cleanly to reach ev_risk_1 with backlog=0
    async def _create_gap_and_project():
        conn = await asyncpg.connect(db_dsn)
        try:
            await conn.execute(
                "DELETE FROM public.telemetry_events WHERE event_id LIKE 'evt-hb-gap-late-%' AND event_type = 'heartbeat'"
            )
        finally:
            await conn.close()

        high = await source.high_watermark()
        rows = await source.fetch_after(projector.checkpoint, limit=50)
        assert [r["event_id"] for r in rows] == [eid_risk]
        projector.project_records(
            rows,
            mode="live",
            source_high_watermark=high,
            source_frontier_seq=source.last_frontier_seq,
        )

    asyncio.run(_create_gap_and_project())
    ctrl = projector.controller
    assert ctrl["checkpoint"] == 12
    assert ctrl["backlog"] == 0
    assert ctrl["status"] == "ready"


def test_hosted_shape_runtime_summaries_quarter_equity_and_rankings_identical_before_after_and_cold_rebuild(
    pg_cluster: str,
    tmp_path: Path,
) -> None:
    """AC 5, AC 8, AC 9, AC 10: Hosted shape (4 paper runtimes) parity before/after retention + cold restart rebuild + baseline capture."""
    import asyncpg  # type: ignore[import]

    db_dsn = asyncio.run(_create_migrated_db(pg_cluster, "test_hb_hosted_parity", with_trade_journey=False))
    now = datetime(2026, 11, 17, 0, 0, 0, tzinfo=timezone.utc)
    quarter_window = {
        "quarter": "2026-Q4",
        "start_at": "2026-10-01T00:00:00Z",
        "end_exclusive_at": "2027-01-01T00:00:00Z",
    }

    write_fn = build_postgres_write_fn(db_dsn)
    all_events: list[dict[str, Any]] = []

    # Build a dataset with the hosted shape for the 4 paper runtimes:
    # - Binding start at 2026-10-01T00:00:00Z (deploy_started, deploy_completed)
    # - 2 full UTC days of old heartbeats (2026-11-10 and 2026-11-11: 48 hours * 4 runtimes = 192 summary rows, 96 rows/day)
    # - Trading fills, lifecycle events, and synchronized quarter_equity pnl_snapshot / drawdown_snapshot observations
    # - Recent heartbeats within the 3-day retention window (2026-11-15 and 2026-11-16)
    binding_start = datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc)
    for idx, rid in enumerate(HOSTED_RUNTIME_IDS):
        all_events.append(
            _build_hosted_event(
                "deploy_started",
                runtime_id=rid,
                created_at=binding_start,
                event_id=f"deploy-start-{rid}",
            )
        )
        all_events.append(
            _build_hosted_event(
                "deploy_completed",
                runtime_id=rid,
                created_at=binding_start + timedelta(seconds=5),
                event_id=f"deploy-complete-{rid}",
            )
        )

    # 2 full days (48 UTC hours) of old heartbeats across all 4 runtimes -> 4 * 48 = 192 hourly summary rows (96/day)
    old_day_start = datetime(2026, 11, 10, 0, 0, 0, tzinfo=timezone.utc)
    for hour_offset in range(48):
        hr_time = old_day_start + timedelta(hours=hour_offset)
        for rid in HOSTED_RUNTIME_IDS:
            for sample_idx in range(2):
                all_events.append(
                    _build_hosted_event(
                        "heartbeat",
                        runtime_id=rid,
                        created_at=hr_time + timedelta(seconds=sample_idx * 30 + 5),
                        event_id=f"hb-old-{rid}-h{hour_offset}-{sample_idx}",
                    )
                )

    # Lifecycle + fill + valuation events for each runtime
    val_times = [
        datetime(2026, 11, 11, 12, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc),
    ]
    for idx, rid in enumerate(HOSTED_RUNTIME_IDS):
        base_pnl = float((idx + 1) * 1250.0)
        fill_time = datetime(2026, 11, 11, 6, 0, 0, tzinfo=timezone.utc)
        all_events.append(
            _build_hosted_event(
                "paper_order_simulated",
                runtime_id=rid,
                created_at=fill_time - timedelta(seconds=2),
                event_id=f"ord-{rid}-1",
                metrics={"order_quantity": 10.0, "submitted_to_broker": 1},
                metadata_extra={"symbol": "2330.TW", "order_id": f"oid-{rid}-1"},
                journey_id=f"j-{rid}-1",
                loop_run_id=f"lr-{rid}-1",
                sequence_no=1,
            )
        )
        all_events.append(
            _build_hosted_event(
                "paper_fill_simulated",
                runtime_id=rid,
                created_at=fill_time,
                event_id=f"fill-{rid}-1",
                metrics={
                    "fill_quantity": 10.0,
                    "fill_price": 100.0,
                    "action": "BUY",
                    "submitted_to_broker": 1,
                },
                metadata_extra={
                    "symbol": "2330.TW",
                    "currency": "TWD",
                    "broker": "paper-sim",
                    "order_id": f"oid-{rid}-1",
                    "ledger_fill_count": 1,
                    "ledger_cash": 99000.0,
                    "trade_episode_id": f"ep-{rid}-1",
                },
                journey_id=f"j-{rid}-1",
                loop_run_id=f"lr-{rid}-1",
                sequence_no=2,
                causal_parent_id=f"ord-{rid}-1",
            )
        )
        for v_idx, v_time in enumerate(val_times):
            v_iso = v_time.isoformat().replace("+00:00", "Z")
            pnl_val = base_pnl * (0.8 if v_idx == 0 else 1.2)
            equity_val = 100000.0 + pnl_val
            mark_price = (equity_val - 99000.0) / 10.0
            all_events.append(
                _build_hosted_event(
                    "pnl_snapshot",
                    runtime_id=rid,
                    created_at=v_time,
                    event_id=f"pnl-{rid}-{v_idx}",
                    pnl_as_of=v_iso,
                    metrics={
                        "pnl": pnl_val,
                        "portfolio_value": equity_val,
                        "initial_cash": 100000.0,
                        "cash": 99000.0,
                        "pnl_period_start_at": "2026-10-01T00:00:00Z",
                        "pnl_currency": "TWD",
                        "valuation_mark_count": 1,
                        "fill_count": 1,
                        "sharpe_ratio": 1.5 + idx * 0.2,
                        "avg_slippage_bps": 2.0 + idx * 0.5,
                        "total_trades": 1,
                    },
                    metadata_extra={
                        "valuation_method": "fill_cash_ledger_mark_to_market",
                        "valuation_as_of": v_iso,
                        "mark_refs": [
                            {
                                "symbol": "2330.TW",
                                "price": mark_price,
                                "as_of": v_iso,
                                "source_ref": "twse-closing-quote",
                                "quote_currency": "TWD",
                            }
                        ],
                    },
                )
            )
            all_events.append(
                _build_hosted_event(
                    "drawdown_snapshot",
                    runtime_id=rid,
                    created_at=v_time + timedelta(seconds=1),
                    event_id=f"dd-{rid}-{v_idx}",
                    metrics={
                        "drawdown_pct": 0.02 * (idx + 1),
                        "fill_count": 1,
                    },
                )
            )

    # Recent heartbeats in the 3-day window (2026-11-16)
    recent_base = datetime(2026, 11, 16, 23, 0, 0, tzinfo=timezone.utc)
    for rid in HOSTED_RUNTIME_IDS:
        for s_idx in range(3):
            all_events.append(
                _build_hosted_event(
                    "heartbeat",
                    runtime_id=rid,
                    created_at=recent_base + timedelta(seconds=s_idx * 15),
                    event_id=f"hb-recent-{rid}-{s_idx}",
                )
            )

    all_events.sort(key=lambda e: (e["created_at"], e["event_id"]))
    write_res = asyncio.run(write_fn(all_events))
    assert write_res.success

    # 1. Live summary store populated before retention
    live_store_path = tmp_path / "live_summaries.json"
    live_store, _ = asyncio.run(
        rebuild_runtime_summaries_from_db(db_dsn, summary_store_path=str(live_store_path))
    )
    summaries_before = [
        _strip_volatile_summary_fields(s)
        for s in live_store.list(tenant_id="tenant-dev", now=now)
    ]
    quarter_before = _pm12_quarter_metrics(
        list(HOSTED_RUNTIME_IDS), summaries_before, quarter_window
    )
    os.environ["PANTHEON_BFF_TELEMETRY_SUMMARY_STORE"] = str(live_store_path)
    try:
        rankings_before = project_rankings("2026-11-17T00:00:00Z", timeout=1.0)
    finally:
        os.environ.pop("PANTHEON_BFF_TELEMETRY_SUMMARY_STORE", None)

    # 2. Run retention to delete all old heartbeats (> 3 days)
    retention_res = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            batch_size=100,
            max_batches=50,
            statement_timeout_ms=15000,
        )
    )
    assert retention_res.status == "ok"
    assert retention_res.rows_deleted == 48 * 4 * 2  # 384 old heartbeat rows deleted
    assert retention_res.hours_summarized == 48 * 4  # 192 summary rows (96 per day for 2 days)

    # 3. Cold restart rebuild from telemetry_events after retention
    cold_store_path = tmp_path / "cold_summaries.json"
    cold_store, _ = asyncio.run(
        rebuild_runtime_summaries_from_db(db_dsn, summary_store_path=str(cold_store_path))
    )
    summaries_after_cold = [
        _strip_volatile_summary_fields(s)
        for s in cold_store.list(tenant_id="tenant-dev", now=now)
    ]
    quarter_after_cold = _pm12_quarter_metrics(
        list(HOSTED_RUNTIME_IDS), summaries_after_cold, quarter_window
    )
    os.environ["PANTHEON_BFF_TELEMETRY_SUMMARY_STORE"] = str(cold_store_path)
    try:
        rankings_after_cold = project_rankings("2026-11-17T00:00:00Z", timeout=1.0)
    finally:
        os.environ.pop("PANTHEON_BFF_TELEMETRY_SUMMARY_STORE", None)

    assert summaries_after_cold == summaries_before
    assert quarter_after_cold == quarter_before
    assert quarter_after_cold["pnl_return_status"] == "known"
    assert quarter_after_cold["drawdown_status"] == "known"
    assert rankings_after_cold == rankings_before

    # 4. AC 9: Previous accepted release ingest & read functions keep working after migration & retention
    post_hb = _build_hosted_event(
        "heartbeat",
        runtime_id="rt-49c1c3d1",
        created_at=now - timedelta(seconds=10),
        event_id="hb-post-retention-check",
    )
    assert asyncio.run(write_fn([post_hb])).success
    event_reader, binding_reader = build_postgres_event_reader(db_dsn)
    fetched = event_reader("hb-post-retention-check", tenant_id="tenant-dev")
    assert fetched is not None
    assert fetched["event_id"] == "hb-post-retention-check"
    binding_events = binding_reader("rb-rt-49c1c3d1", tenant_id="tenant-dev", limit=10)
    assert any(e["event_id"] == "hb-post-retention-check" for e in binding_events)

    # 5. AC 10: capture_canonical_telemetry_baseline and backup/restore verification pass after retention
    baseline = capture_telemetry_baseline(
        db_dsn,
        environment="dev",
        deployment_sha="22b89367a56cdbb4fb8a7345fc7c4ad1d293a118",
        history_disposition="partial",
        operator_note="Post-heartbeat-retention baseline verification",
    )
    assert validate_baseline_artifact(baseline)["row_count"] > 0

    backup_record = {
        "backup_id": "bk-post-retention-001",
        "backup_sha256": "sha256:" + "a" * 64,
        "expected_catalog_sha256": "sha256:" + "b" * 64,
        "restored_catalog_sha256": "sha256:" + "b" * 64,
        "restore_completed": True,
        "read_query_verified": True,
        "catalog_tables": [
            "public.telemetry_events",
            "public.telemetry_heartbeat_hourly_summaries",
        ],
        "live_row_counts": {
            "public.telemetry_events": baseline["row_count"],
            "public.telemetry_heartbeat_hourly_summaries": 192,
        },
        "restored_row_counts": {
            "public.telemetry_events": baseline["row_count"],
            "public.telemetry_heartbeat_hourly_summaries": 192,
        },
        "owner_store_backup_sha256": "sha256:" + "c" * 64,
        "owner_store_manifest_sha256": "sha256:" + "d" * 64,
        "restored_owner_store_manifest_sha256": "sha256:" + "d" * 64,
        "owner_store_dirs": list(OWNER_STORE_PATHS),
    }
    assert verify_backup_restore_readability(backup_record)["backup_restore_verified"] is True


def _build_infra_health_event(
    *,
    event_id: str,
    created_at: datetime,
    service_name: str = "runtime-manager",
    health_status: str = "ok",
    severity: str = "info",
    probe_kind: str = "interval_probe",
    tenant_id: str = "tenant-dev",
    producer: str = "control-plane-bff",
    incident_ref: str | None = None,
) -> dict[str, Any]:
    iso_ts = created_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    ev: dict[str, Any] = {
        "schema_version": INFRASTRUCTURE_HEALTH_SCHEMA_VERSION,
        "event_id": event_id,
        "event_type": "infrastructure_health",
        "created_at": iso_ts,
        "tenant_id": tenant_id,
        "producer": producer,
        "component": {
            "service_name": service_name,
            "component_kind": "http_service",
            "endpoint": f"http://{service_name}:8081/__health__",
        },
        "health_status": health_status,
        "severity": severity,
        "observation": {
            "probe_kind": probe_kind,
            "observed_at": iso_ts,
            "window_seconds": 60,
            "sample_count": 4,
            "failure_count": 0 if health_status == "ok" else 3,
            "consecutive_failures": 0 if health_status == "ok" else 3,
            "error_rate": 0.0 if health_status == "ok" else 0.75,
            "latency_ms": 12.5,
            "status_code": 200 if health_status == "ok" else 503,
        },
        "metadata": {
            "controller": "bff-downstream-health-monitor",
            "target_registry_source": "default",
            "configured_component_kind": "http_service",
        },
    }
    if incident_ref:
        ev["incident_ref"] = incident_ref
    return ev


def test_infra_health_retention_days_parsing_and_readers_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify PANTHEON_TELEMETRY_INFRA_HEALTH_RETENTION_DAYS default=7 and reader inventory."""
    monkeypatch.delenv(INFRA_HEALTH_RETENTION_DAYS_ENV, raising=False)
    assert parse_infra_health_retention_days() == 7.0
    assert parse_infra_health_retention_days("14") == 14.0
    monkeypatch.setenv(INFRA_HEALTH_RETENTION_DAYS_ENV, "5.5")
    assert parse_infra_health_retention_days() == 5.5
    with pytest.raises(ValueError):
        parse_infra_health_retention_days(0)
    with pytest.raises(ValueError):
        parse_infra_health_retention_days(-1)
    with pytest.raises(ValueError):
        parse_infra_health_retention_days(True)

    reader_ids = {r["reader_id"] for r in INFRASTRUCTURE_HEALTH_READERS}
    assert {
        "telemetry_accepted_event_lookup",
        "telemetry_lineage_event_trace",
        "incident_and_postmortem_reference_validation",
        "incidents_consume_infrastructure_health",
        "bff_downstream_health_monitor",
        "trade_journey_lifecycle_projector",
    } <= reader_ids

    check = check_infra_health_readers_against_retention_window(7.0)
    assert check["all_readers_within_window"] is True
    assert check["max_reader_required_age_seconds"] <= 7 * 86400

    with pytest.raises(HeartbeatRetentionReaderBlocker):
        check_infra_health_readers_against_retention_window(
            7.0,
            readers=[
                *INFRASTRUCTURE_HEALTH_READERS,
                {
                    "reader_id": "hypothetical_10d_infra_reader",
                    "module": "services/hypothetical/infra_reader.py",
                    "oldest_infra_health_needed_seconds": 10 * 86400,
                },
            ],
        )

    extracted = extract_referenced_event_ids_from_record(
        {
            "incident_id": "inc-infra-1",
            "trace_id": "evt-infra-open-1",
            "telemetry_event_ids": [
                "evt-infra-open-1",
                "evt-infra-resolve-1",
                "merged_incident_id:inc-infra-dup",
                "merged_event:inc-infra-dup:evt-infra-merged-1",
                "resolution_reason:orphan_recovered",
            ],
            "evidence_summary": "non_trading_infrastructure_incident=true; source_event_id=evt-infra-summary-1",
        }
    )
    assert extracted == {
        "evt-infra-open-1",
        "evt-infra-resolve-1",
        "evt-infra-merged-1",
        "evt-infra-summary-1",
    }


def test_infra_health_retention_deletes_expired_in_bounded_batches_respects_ceiling_and_protects_referenced_ids(
    pg_cluster: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 1, AC 2, AC 3, AC 6: Deletes expired unreferenced infrastructure_health rows (>7d) in bounded batches under statement_timeout and safe_ingested_seq while keeping incident/postmortem-referenced IDs resolvable via GET /api/telemetry/events/<id> and lineage trace."""
    import sqlite3
    import types
    import asyncpg  # type: ignore[import]

    db_dsn = asyncio.run(
        _create_migrated_db(pg_cluster, "test_infra_health_ret", with_trade_journey=False)
    )
    now = datetime(2026, 11, 17, 0, 0, 0, tzinfo=timezone.utc)
    # 10 days old (> 7-day default infra_health retention window)
    old_infra_t0 = datetime(2026, 11, 7, 0, 0, 0, tzinfo=timezone.utc)
    # 5 days old (< 7-day infra_health window, but > 3-day heartbeat window)
    mid_t0 = datetime(2026, 11, 12, 0, 0, 0, tzinfo=timezone.utc)
    # 1 day old (within both windows)
    recent_t0 = datetime(2026, 11, 16, 0, 0, 0, tzinfo=timezone.utc)

    write_fn = build_postgres_write_fn(db_dsn)

    # 12 old unreferenced infrastructure_health events (10 days old -> must be deleted)
    unreferenced_old_infra = [
        _build_infra_health_event(
            event_id=f"evt-infra-unref-old-{i}",
            created_at=old_infra_t0 + timedelta(minutes=i),
            incident_ref="inc-historical-resolved" if i % 2 == 0 else None,
        )
        for i in range(12)
    ]

    # 6 old referenced infrastructure_health events (10 days old -> must be PROTECTED!)
    # 1. Referenced by incident.incident_cases telemetry_event_ids (opening event)
    # 2. Referenced by incident.incident_cases telemetry_event_ids (resolving event)
    # 3. Referenced by incident.incident_cases merged_event:<inc_id>:<event_id>
    # 4. Referenced by incident.postmortems telemetry_event_ids / trace_id
    # 5. Referenced by on-disk incidents.json store
    # 6. Referenced by BFF downstream_health.sqlite3 incident_mappings / delivery_outbox
    protected_ids_expected = [
        "evt-infra-ref-inc-open",
        "evt-infra-ref-inc-resolve",
        "evt-infra-ref-inc-merged",
        "evt-infra-ref-postmortem",
        "evt-infra-ref-json-store",
        "evt-infra-ref-bff-sqlite",
    ]
    referenced_old_infra = [
        _build_infra_health_event(
            event_id=eid,
            created_at=old_infra_t0 + timedelta(seconds=30 + idx * 10),
            health_status="degraded",
            severity="critical",
            incident_ref=f"inc-ref-{idx}",
        )
        for idx, eid in enumerate(protected_ids_expected)
    ]

    # 4 infrastructure_health events at 5 days old (within 7-day window -> must be retained!)
    mid_infra = [
        _build_infra_health_event(
            event_id=f"evt-infra-5d-keep-{i}",
            created_at=mid_t0 + timedelta(minutes=i),
        )
        for i in range(4)
    ]

    # 3 recent infrastructure_health events at 1 day old (within 7-day window -> must be retained!)
    recent_infra = [
        _build_infra_health_event(
            event_id=f"evt-infra-1d-keep-{i}",
            created_at=recent_t0 + timedelta(minutes=i),
        )
        for i in range(3)
    ]

    # 4 heartbeats at 5 days old (> 3-day heartbeat window -> must be summarized and deleted!)
    old_hbs = [
        _build_hosted_event(
            "heartbeat",
            runtime_id="rt-49c1c3d1",
            created_at=mid_t0 + timedelta(seconds=i * 15),
            event_id=f"evt-hb-5d-del-{i}",
        )
        for i in range(4)
    ]

    # 2 recent heartbeats at 1 day old (< 3-day window -> must be retained!)
    recent_hbs = [
        _build_hosted_event(
            "heartbeat",
            runtime_id="rt-49c1c3d1",
            created_at=recent_t0 + timedelta(seconds=i * 15),
            event_id=f"evt-hb-1d-keep-{i}",
        )
        for i in range(2)
    ]

    # 2 old trading / deployment events at 10 days old (must NEVER be touched!)
    other_events = [
        _build_hosted_event(
            "deploy_started",
            runtime_id="rt-49c1c3d1",
            created_at=old_infra_t0,
            event_id="evt-deploy-10d-keep",
        ),
        _build_hosted_event(
            "pnl_snapshot",
            runtime_id="rt-49c1c3d1",
            created_at=old_infra_t0 + timedelta(minutes=5),
            event_id="evt-pnl-10d-keep",
            metrics={"pnl": 2500.0},
        ),
    ]

    all_seed = [
        *unreferenced_old_infra[:6],
        *referenced_old_infra,
        *unreferenced_old_infra[6:],
        *other_events,
        *old_hbs,
        *mid_infra,
        *recent_infra,
        *recent_hbs,
    ]
    assert asyncio.run(write_fn(all_seed)).success

    # Create incident.incident_cases and incident.postmortems tables in Postgres
    async def _seed_incident_and_postmortem_stores() -> int:
        conn = await asyncpg.connect(db_dsn)
        try:
            await conn.execute("CREATE SCHEMA IF NOT EXISTS incident")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incident.incident_cases (
                    record_id TEXT PRIMARY KEY,
                    payload JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incident.postmortems (
                    record_id TEXT PRIMARY KEY,
                    payload JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            inc_payload = {
                "incident_id": "inc-infra-001",
                "title": "BFF downstream degradation: runtime-manager",
                "status": "resolved",
                "severity": "high",
                "created_at": "2026-11-07T00:00:30Z",
                "resolved_at": "2026-11-07T00:05:00Z",
                "binding_id": "infra-subject-tenant-dev-control-plane-bff-runtime-manager",
                "deployment_stage": "paper",
                "deployment_plan_id": "infra-plan-control-plane-bff",
                "capital_pool_id": "infra-tenant-tenant-dev",
                "persona_capital_binding_id": "infra-authority-control-plane-bff",
                "artifact_id": "infra-component-runtime-manager",
                "artifact_version": "endpoint-123456789abc",
                "runtime_id": "infra-endpoint-123456789abc",
                "trace_id": "evt-infra-ref-inc-open",
                "telemetry_event_ids": [
                    "evt-infra-ref-inc-open",
                    "evt-infra-ref-inc-resolve",
                    "merged_incident_id:inc-infra-dup-002",
                    "merged_event:inc-infra-dup-002:evt-infra-ref-inc-merged",
                    "resolution_reason:orphan_recovered",
                ],
                "evidence_summary": (
                    "non_trading_infrastructure_incident=true; "
                    "source_event_id=evt-infra-ref-inc-open"
                ),
            }
            pm_payload = {
                "postmortem_id": "pm-inc-infra-002",
                "incident_id": "inc-infra-002",
                "title": "Postmortem draft: BFF downstream degradation",
                "status": "draft",
                "created_at": "2026-11-07T00:10:00Z",
                "binding_id": "infra-subject-tenant-dev-control-plane-bff-runtime-manager",
                "deployment_stage": "paper",
                "deployment_plan_id": "infra-plan-control-plane-bff",
                "capital_pool_id": "infra-tenant-tenant-dev",
                "persona_capital_binding_id": "infra-authority-control-plane-bff",
                "artifact_id": "infra-component-runtime-manager",
                "artifact_version": "endpoint-123456789abc",
                "runtime_id": "infra-endpoint-123456789abc",
                "trace_id": "evt-infra-ref-postmortem",
                "root_cause": "Transient restart",
                "telemetry_event_ids": ["evt-infra-ref-postmortem"],
                "incident_evidence_summary": "source_event_id=evt-infra-ref-postmortem",
            }
            await conn.execute(
                "INSERT INTO incident.incident_cases (record_id, payload) VALUES ($1, $2::jsonb)",
                "inc-infra-001",
                json.dumps(inc_payload),
            )
            await conn.execute(
                "INSERT INTO incident.postmortems (record_id, payload) VALUES ($1, $2::jsonb)",
                "pm-inc-infra-002",
                json.dumps(pm_payload),
            )
            # Return the ingested_seq of the 4th unreferenced old infra event for checkpoint ceiling test
            seq_4 = await conn.fetchval(
                "SELECT ingested_seq FROM public.telemetry_events WHERE event_id = 'evt-infra-unref-old-3'"
            )
            return int(seq_4)
        finally:
            await conn.close()

    partial_seq = asyncio.run(_seed_incident_and_postmortem_stores())

    # Also seed on-disk JSON incident store and BFF SQLite store
    json_store_path = tmp_path / "incidents.json"
    json_store_path.write_text(
        json.dumps(
            {
                "incidents": [
                    {
                        "incident_id": "inc-json-001",
                        "trace_id": "evt-infra-ref-json-store",
                        "telemetry_event_ids": ["evt-infra-ref-json-store"],
                    }
                ],
                "postmortems": [],
            }
        ),
        encoding="utf-8",
    )
    bff_sqlite_path = tmp_path / "downstream_health.sqlite3"
    with sqlite3.connect(str(bff_sqlite_path)) as sq_conn:
        sq_conn.execute(
            "CREATE TABLE incident_mappings (target_name TEXT PRIMARY KEY, opening_event_id TEXT, last_event_id TEXT)"
        )
        sq_conn.execute(
            "CREATE TABLE delivery_outbox (delivery_id TEXT PRIMARY KEY, channel TEXT, event_id TEXT)"
        )
        sq_conn.execute(
            "INSERT INTO incident_mappings VALUES ('runtime-manager', 'evt-infra-ref-bff-sqlite', 'evt-infra-ref-bff-sqlite')"
        )
        sq_conn.commit()

    # 1. Test safe_ingested_seq ceiling: hold consumer checkpoint at partial_seq (4th row)
    res_ceiling = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            infra_health_retention_days=7,
            batch_size=2,
            max_batches=10,
            extra_consumer_checkpoints={"test_consumer": partial_seq},
            incident_store_paths=[json_store_path],
            bff_health_sqlite_path=bff_sqlite_path,
        )
    )
    assert res_ceiling.status == "ok"
    assert res_ceiling.safe_ingested_seq == partial_seq
    assert res_ceiling.heartbeat_rows_deleted == 0  # heartbeats are after partial_seq
    assert res_ceiling.infra_health_rows_deleted == 4  # only the 4 unreferenced rows <= partial_seq
    assert res_ceiling.protected_infra_health_event_ids_count == 6

    # 2. Release checkpoint ceiling and run with bounded batch_size=3, max_batches=2 first
    res_batch1 = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            infra_health_retention_days=7,
            batch_size=3,
            max_batches=2,
            statement_timeout_ms=10000,
            incident_store_paths=[json_store_path],
            bff_health_sqlite_path=bff_sqlite_path,
        )
    )
    assert res_batch1.status == "ok"
    assert res_batch1.heartbeat_rows_deleted == 4  # 4 old heartbeats deleted in 2 batches (3 + 1)
    assert res_batch1.hours_summarized == 1
    assert res_batch1.infra_health_batches_executed == 2
    assert res_batch1.infra_health_rows_deleted == 6  # 2 batches * 3 rows = 6 deleted

    # 3. Finish remaining expired unreferenced infrastructure_health rows (2 left out of 12)
    res_batch2 = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            infra_health_retention_days=7,
            batch_size=3,
            max_batches=10,
            statement_timeout_ms=10000,
            incident_store_paths=[json_store_path],
            bff_health_sqlite_path=bff_sqlite_path,
        )
    )
    assert res_batch2.status == "ok"
    assert res_batch2.heartbeat_rows_deleted == 0
    assert res_batch2.infra_health_rows_deleted == 2

    # 4. Verify database state after retention
    async def _verify_db() -> set[str]:
        conn = await asyncpg.connect(db_dsn)
        try:
            rows = await conn.fetch("SELECT event_id, event_type FROM public.telemetry_events")
            return {str(r["event_id"]) for r in rows}
        finally:
            await conn.close()

    remaining_ids = asyncio.run(_verify_db())
    # All 12 unreferenced old infra_health events and 4 old heartbeats must be gone
    for i in range(12):
        assert f"evt-infra-unref-old-{i}" not in remaining_ids
    for i in range(4):
        assert f"evt-hb-5d-del-{i}" not in remaining_ids

    # All 6 referenced old infra_health events must still exist!
    for eid in protected_ids_expected:
        assert eid in remaining_ids

    # All 5d and 1d infra_health events, recent heartbeats, and other event types must still exist!
    for i in range(4):
        assert f"evt-infra-5d-keep-{i}" in remaining_ids
    for i in range(3):
        assert f"evt-infra-1d-keep-{i}" in remaining_ids
    for i in range(2):
        assert f"evt-hb-1d-keep-{i}" in remaining_ids
    assert "evt-deploy-10d-keep" in remaining_ids
    assert "evt-pnl-10d-keep" in remaining_ids

    # 5. AC 2: Verify every referenced infrastructure_health event ID resolves through
    # GET /api/telemetry/events/<event_id> AND GET /api/telemetry/lineage/events/<event_id>/trace
    fetch_ev, fetch_b = build_postgres_event_reader(db_dsn, table="telemetry_events")
    prev_svc = telemetry_main._svc
    prev_lineage = telemetry_main._lineage_svc
    monkeypatch.setenv("PANTHEON_TELEMETRY_AUTH_MODE", "permissive")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "test-service-token")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TENANTS", "tenant-dev")
    try:
        telemetry_main._lineage_svc = LineageReadService(
            event_reader=fetch_ev,
            binding_events_reader=fetch_b,
        )
        telemetry_main._svc = types.SimpleNamespace(
            get_accepted_event=lambda eid, tenant_id=None: fetch_ev(eid, tenant_id=tenant_id)
        )
        client = telemetry_main.app.test_client()
        headers = {
            "Authorization": "Bearer test-service-token",
            "X-Tenant-Id": "tenant-dev",
        }
        for eid in protected_ids_expected:
            r_ev = client.get(f"/api/telemetry/events/{eid}", headers=headers)
            assert r_ev.status_code == 200, f"GET /api/telemetry/events/{eid} failed: {r_ev.data}"
            ev_body = r_ev.get_json()
            assert ev_body["event_id"] == eid
            assert ev_body["event_type"] == "infrastructure_health"

            r_tr = client.get(f"/api/telemetry/lineage/events/{eid}/trace", headers=headers)
            assert r_tr.status_code == 200, f"GET /api/telemetry/lineage/events/{eid}/trace failed: {r_tr.data}"
            tr_body = r_tr.get_json()
            assert tr_body["target_id"] == eid
            assert tr_body["event_type"] == "infrastructure_health"
            assert tr_body["conflict_markers"] == []

        # Deleted unreferenced old event returns 404 on both routes
        r_gone_ev = client.get("/api/telemetry/events/evt-infra-unref-old-0", headers=headers)
        assert r_gone_ev.status_code == 404
        r_gone_tr = client.get(
            "/api/telemetry/lineage/events/evt-infra-unref-old-0/trace",
            headers=headers,
        )
        assert r_gone_tr.status_code == 404
    finally:
        telemetry_main._svc = prev_svc
        telemetry_main._lineage_svc = prev_lineage

    # 6. AC 6 Rollback: previous accepted release write_fn and event_reader ingest and read unchanged
    post_job_infra = _build_infra_health_event(
        event_id="evt-infra-post-rollback-check",
        created_at=now - timedelta(seconds=5),
    )
    assert asyncio.run(write_fn([post_job_infra])).success
    fetched_post = fetch_ev("evt-infra-post-rollback-check", tenant_id="tenant-dev")
    assert fetched_post is not None
    assert fetched_post["event_id"] == "evt-infra-post-rollback-check"


def test_heartbeat_retention_job_lifecycle_and_main_wiring(pg_cluster: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify HeartbeatRetentionJob background loop and services/telemetry/main.py wiring."""
    db_dsn = asyncio.run(_create_migrated_db(pg_cluster, "test_hb_job_wiring", with_trade_journey=False))

    async def _exercise_job():
        job = HeartbeatRetentionJob(
            db_dsn,
            retention_days=3,
            batch_size=100,
            max_batches_per_run=5,
            interval_seconds=1.0,
            statement_timeout_ms=5000,
            enabled=True,
        )
        await job.start()
        assert job.is_running()
        res = await job.run_once()
        assert res.status == "ok"
        stats = job.stats()
        assert stats["enabled"] is True
        assert stats["runs_completed"] >= 1
        await job.stop()
        assert not job.is_running()

    asyncio.run(_exercise_job())


def test_runtime_state_snapshot_retention_keeps_latest_and_summary_inputs(
    pg_cluster: str,
    tmp_path: Path,
) -> None:
    """PAPER-RUNTIME-STATE-SNAPSHOT-CHANGE-DETECTION-20261118 AC 5: old snapshots are deleted, the
    newest per runtime and quarter-equity "unknown" history stay, the rebuilt summary is unchanged."""
    db_dsn = asyncio.run(
        _create_migrated_db(pg_cluster, "test_state_snapshot_ret", with_trade_journey=False)
    )
    now = datetime(2026, 11, 18, 0, 0, 0, tzinfo=timezone.utc)
    t0 = datetime(2026, 11, 8, 0, 0, 0, tzinfo=timezone.utc)  # 10 days old
    write_fn = build_postgres_write_fn(db_dsn)

    def snap(runtime_id: str, i: int, created_at: datetime, status: str, fill_count: int):
        return _build_hosted_event(
            "runtime_state_snapshot",
            runtime_id=runtime_id,
            created_at=created_at,
            event_id=f"evt-snap-{runtime_id}-{i}",
            metrics={"state_snapshot": 1},
            metadata_extra={
                "performance_telemetry": {
                    "status": status,
                    "attempted_at": created_at.isoformat().replace("+00:00", "Z"),
                    "fill_count": fill_count,
                },
                "member_virtual_books": [
                    {"member_id": f"m-{runtime_id}", "cash": 100.0 - i, "fills": []}
                ],
            },
        )

    events = []
    expected_deleted = []
    for runtime_id in ("rt-a", "rt-b"):
        for i in range(6):  # six old snapshots; the sixth is the newest of that runtime
            status = "marks_unavailable" if i == 2 else "valued"
            ev = snap(runtime_id, i, t0 + timedelta(hours=i), status, fill_count=i // 2)
            events.append(ev)
            if i not in (0, 2, 5):  # i=0 oldest, i=2 summary history, i=5 newest per runtime
                expected_deleted.append(ev["event_id"])
    # a recent snapshot for rt-b (inside window) becomes its newest
    events.append(snap("rt-b", 9, now - timedelta(hours=2), "valued", 3))
    events.append(
        _build_hosted_event(
            "pnl_snapshot", runtime_id="rt-a", created_at=t0, event_id="evt-pnl-keep",
            metrics={"pnl": 1.0},
        )
    )
    events.sort(key=lambda e: (e["created_at"], e["event_id"]))
    assert asyncio.run(write_fn(events)).success

    before, _ = asyncio.run(
        rebuild_runtime_summaries_from_db(db_dsn, summary_store_path=str(tmp_path / "b.json"))
    )
    summaries_before = [
        _strip_volatile_summary_fields(s) for s in before.list(tenant_id="tenant-dev", now=now)
    ]

    result = asyncio.run(
        run_heartbeat_retention(
            db_dsn, now=now, retention_days=3, state_snapshot_retention_days=3,
            batch_size=3, max_batches=50, statement_timeout_ms=15000,
        )
    )
    assert result.status == "ok"
    # rt-b i=5 is no longer the newest (recent one is) so it is deleted too
    expected = set(expected_deleted) | {"evt-snap-rt-b-5"}
    assert result.state_snapshot_rows_deleted == len(expected)
    assert result.state_snapshot_batches_executed >= 2  # bounded batches of 3

    async def remaining() -> set[str]:
        import asyncpg  # type: ignore[import]

        conn = await asyncpg.connect(db_dsn)
        try:
            rows = await conn.fetch(
                "SELECT event_id FROM public.telemetry_events WHERE event_type='runtime_state_snapshot'"
            )
            other = await conn.fetchval(
                "SELECT count(*) FROM public.telemetry_events WHERE event_id='evt-pnl-keep'"
            )
            assert other == 1
            return {r["event_id"] for r in rows}
        finally:
            await conn.close()

    kept = asyncio.run(remaining())
    assert kept == {
        "evt-snap-rt-a-0", "evt-snap-rt-a-2", "evt-snap-rt-a-5",
        "evt-snap-rt-b-0", "evt-snap-rt-b-2", "evt-snap-rt-b-9",
    }

    after, _ = asyncio.run(
        rebuild_runtime_summaries_from_db(db_dsn, summary_store_path=str(tmp_path / "a.json"))
    )
    summaries_after = [
        _strip_volatile_summary_fields(s) for s in after.list(tenant_id="tenant-dev", now=now)
    ]
    assert summaries_after == summaries_before
    assert summaries_after


def test_state_snapshot_retention_days_parsing() -> None:
    from services.telemetry.heartbeat_retention import parse_state_snapshot_retention_days

    assert parse_state_snapshot_retention_days(None) == 3.0
    assert parse_state_snapshot_retention_days("1.5") == 1.5
    for bad in ("0", "-1", "abc", "nan"):
        with pytest.raises(ValueError):
            parse_state_snapshot_retention_days(bad)


def test_telemetry_events_14d_retention_days_parsing_and_readers_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TELEMETRY-EVENTS-RETENTION-14D-20261125 AC 1: PANTHEON_TELEMETRY_EVENTS_RETENTION_DAYS defaults to 14.0 and validates readers."""
    from services.telemetry.heartbeat_retention import (
        TELEMETRY_EVENTS_READERS,
        TELEMETRY_EVENTS_RETENTION_DAYS_ENV,
        check_telemetry_events_readers_against_retention_window,
        parse_telemetry_events_retention_days,
    )

    monkeypatch.delenv(TELEMETRY_EVENTS_RETENTION_DAYS_ENV, raising=False)
    assert parse_telemetry_events_retention_days() == 14.0
    assert parse_telemetry_events_retention_days("21") == 21.0
    monkeypatch.setenv(TELEMETRY_EVENTS_RETENTION_DAYS_ENV, "14.5")
    assert parse_telemetry_events_retention_days() == 14.5
    for bad in (0, -1, "0", "-5", "abc", "nan", True):
        with pytest.raises(ValueError):
            parse_telemetry_events_retention_days(bad)

    reader_ids = {r["reader_id"] for r in TELEMETRY_EVENTS_READERS}
    assert {
        "trade_journey_lifecycle_projector",
        "telemetry_runtime_summary_and_fill_history",
        "trade_episode_projection_store",
        "incident_and_postmortem_reference_validation",
        "agora_operational_readiness",
        "hosted_lifecycle_probe_and_stimulus",
        "telemetry_lineage_binding_reader",
    } <= reader_ids

    check = check_telemetry_events_readers_against_retention_window(14.0)
    assert check["all_readers_within_window"] is True
    assert check["max_reader_required_age_seconds"] <= 14 * 86400

    with pytest.raises(HeartbeatRetentionReaderBlocker):
        check_telemetry_events_readers_against_retention_window(
            14.0,
            readers=[
                *TELEMETRY_EVENTS_READERS,
                {
                    "reader_id": "hypothetical_30d_raw_telemetry_reader",
                    "module": "services/hypothetical/reader.py",
                    "oldest_telemetry_events_needed_seconds": 30 * 86400,
                },
            ],
        )


def test_telemetry_events_14d_pruning_preserves_watermarks_incident_references_anchors_and_projection_invariance(
    pg_cluster: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TELEMETRY-EVENTS-RETENTION-14D-20261125 AC 1, AC 2, AC 3: Prunes >14d unreferenced non-permanent rows in bounded batches while preserving consumer watermarks, incident/postmortem references, latest per-runtime snapshot anchors, and projection invariance across RuntimeSummaryProjectionStore, CanonicalFillHistoryReader, and TradeEpisodeProjectionStore."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.ingest_svc import CanonicalFillHistoryReader

    db_dsn = asyncio.run(
        _create_migrated_db(pg_cluster, "test_telemetry_events_14d_ret", with_trade_journey=False)
    )
    now = datetime(2026, 11, 25, 0, 0, 0, tzinfo=timezone.utc)
    old_25d = datetime(2026, 10, 31, 6, 0, 0, tzinfo=timezone.utc)
    old_20d = datetime(2026, 11, 5, 6, 0, 0, tzinfo=timezone.utc)
    recent_5d = datetime(2026, 11, 20, 6, 0, 0, tzinfo=timezone.utc)
    recent_1d = datetime(2026, 11, 24, 23, 0, 0, tzinfo=timezone.utc)
    quarter_window = {
        "quarter": "2026-Q4",
        "start_at": "2026-10-01T00:00:00Z",
        "end_exclusive_at": "2027-01-01T00:00:00Z",
    }

    write_fn = build_postgres_write_fn(db_dsn)
    rid = "rt-49c1c3d1"

    # 1. Permanent & canonical rows older than 14 days (20-25 days old -> MUST BE PRESERVED)
    permanent_and_canonical_old: list[dict[str, Any]] = [
        _build_hosted_event(
            "deploy_started",
            runtime_id=rid,
            created_at=old_25d,
            event_id="evt-14d-deploy-start-keep",
        ),
        _build_hosted_event(
            "deploy_completed",
            runtime_id=rid,
            created_at=old_25d + timedelta(seconds=5),
            event_id="evt-14d-deploy-complete-keep",
        ),
        _build_hosted_event(
            "governance_decision",
            runtime_id=rid,
            created_at=old_20d,
            event_id="evt-14d-gov-keep",
        ),
        _build_hosted_event(
            "approval_action",
            runtime_id=rid,
            created_at=old_20d + timedelta(seconds=2),
            event_id="evt-14d-appr-keep",
        ),
        _build_hosted_event(
            "persona_instrument_counterfactual",
            runtime_id=rid,
            created_at=old_20d + timedelta(seconds=4),
            event_id="evt-14d-cf-keep",
            metadata_extra={
                "decision_id": "dec-20d-1",
                "instrument_id": "2330.TW",
                "kind": "cash_equity",
                "underlying": "2330.TW",
                "view_direction": "long",
                "chosen": True,
                "units": 10,
                "multiplier": 1.0,
                "entry": 100.0,
                "mark": 105.0,
                "pnl_cf": 50.0,
                "costs": 1.5,
                "margin_use": 0.0,
                "underlying_entry": 100.0,
                "underlying_mark": 105.0,
            },
        ),
        _build_hosted_event(
            "trade_decision",
            runtime_id=rid,
            created_at=old_20d + timedelta(seconds=10),
            event_id="evt-14d-decision-canonical-keep",
            metadata_extra={
                "decision_id": "dec-20d-1",
                "instrument_id": "2330.TW",
                "expression_decision": {"chosen_instrument_id": "2330.TW"},
                "pre_trade_sizing": {"units": 10, "notional": 1000.0},
            },
        ),
        _build_hosted_event(
            "order_submitted",
            runtime_id=rid,
            created_at=old_20d + timedelta(seconds=12),
            event_id="evt-14d-ord-sub-keep",
            metrics={"order_quantity": 10.0, "submitted_to_broker": 1},
            metadata_extra={
                "symbol": "2330.TW",
                "order_id": "oid-20d-1",
                "submission_sizing_evidence": {"units": 10},
            },
        ),
        _build_hosted_event(
            "paper_order_simulated",
            runtime_id=rid,
            created_at=old_20d + timedelta(seconds=14),
            event_id="evt-14d-paper-ord-keep",
            metrics={"order_quantity": 10.0, "submitted_to_broker": 1},
            metadata_extra={
                "symbol": "2330.TW",
                "order_id": "oid-20d-1",
                "trade_episode_id": "ep-20d-1",
            },
        ),
        _build_hosted_event(
            "paper_fill_simulated",
            runtime_id=rid,
            created_at=old_20d + timedelta(seconds=16),
            event_id="evt-14d-fill-keep",
            metrics={
                "fill_quantity": 10.0,
                "fill_price": 100.0,
                "action": "BUY",
                "submitted_to_broker": 1,
            },
            metadata_extra={
                "symbol": "2330.TW",
                "currency": "TWD",
                "broker": "paper-sim",
                "order_id": "oid-20d-1",
                "decision_id": "dec-20d-1",
                "ledger_fill_count": 1,
                "ledger_cash": 99000.0,
                "trade_episode_id": "ep-20d-1",
            },
        ),
        _build_hosted_event(
            "order_rejection",
            runtime_id=rid,
            created_at=old_20d + timedelta(seconds=18),
            event_id="evt-14d-reject-keep",
            metadata_extra={"symbol": "2317.TW", "reason": "risk_limit"},
        ),
    ]

    # 2. Snapshot & valuation rows >14d: superseded/duplicate rows PRUNED, latest/distinct anchors PRESERVED
    val_20d_iso = (old_20d + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    snapshot_and_anchor_old: list[dict[str, Any]] = [
        _build_hosted_event(
            "position_snapshot",
            runtime_id=rid,
            created_at=old_25d + timedelta(minutes=5),
            event_id="evt-14d-pos-snap-superseded-del",
            metrics={"position_qty": 5.0, "price": 98.0, "cash": 99500.0},
        ),
        _build_hosted_event(
            "position_snapshot",
            runtime_id=rid,
            created_at=old_20d + timedelta(minutes=5),
            event_id="evt-14d-pos-snap-latest-keep",
            metrics={"position_qty": 10.0, "price": 105.0, "cash": 99000.0},
        ),
        _build_hosted_event(
            "reconciliation_completed",
            runtime_id=rid,
            created_at=old_25d + timedelta(minutes=6),
            event_id="evt-14d-recon-superseded-del",
        ),
        _build_hosted_event(
            "reconciliation_completed",
            runtime_id=rid,
            created_at=old_20d + timedelta(minutes=6),
            event_id="evt-14d-recon-latest-keep",
        ),
        _build_hosted_event(
            "drawdown_snapshot",
            runtime_id=rid,
            created_at=old_25d + timedelta(minutes=8),
            event_id="evt-14d-dd-superseded-del",
            metrics={"drawdown_pct": 0.01, "fill_count": 1},
        ),
        _build_hosted_event(
            "drawdown_snapshot",
            runtime_id=rid,
            created_at=old_20d + timedelta(minutes=8),
            event_id="evt-14d-dd-latest-keep",
            metrics={"drawdown_pct": 0.02, "fill_count": 1},
        ),
        _build_hosted_event(
            "pnl_snapshot",
            runtime_id=rid,
            created_at=old_20d + timedelta(minutes=10),
            event_id="evt-14d-pnl-first-keep",
            pnl_as_of=val_20d_iso,
            metrics={
                "pnl": 50.0,
                "portfolio_value": 100050.0,
                "initial_cash": 100000.0,
                "cash": 99000.0,
                "pnl_period_start_at": "2026-10-01T00:00:00Z",
                "pnl_currency": "TWD",
                "valuation_mark_count": 1,
                "fill_count": 1,
                "sharpe_ratio": 1.6,
                "avg_slippage_bps": 2.0,
                "total_trades": 1,
            },
            metadata_extra={
                "valuation_method": "fill_cash_ledger_mark_to_market",
                "valuation_as_of": val_20d_iso,
                "mark_refs": [
                    {
                        "symbol": "2330.TW",
                        "price": 105.0,
                        "as_of": val_20d_iso,
                        "source_ref": "twse-closing-quote",
                        "quote_currency": "TWD",
                    }
                ],
            },
        ),
        # Duplicate pnl_snapshot with identical valuation_as_of, pnl, and portfolio_value (superseded by a later event so it is neither earliest observation nor latest pnl_snapshot)
        _build_hosted_event(
            "pnl_snapshot",
            runtime_id=rid,
            created_at=old_20d + timedelta(minutes=11),
            event_id="evt-14d-pnl-dup-del",
            pnl_as_of=val_20d_iso,
            metrics={
                "pnl": 50.0,
                "portfolio_value": 100050.0,
                "initial_cash": 100000.0,
                "cash": 99000.0,
                "pnl_period_start_at": "2026-10-01T00:00:00Z",
                "pnl_currency": "TWD",
                "valuation_mark_count": 1,
                "fill_count": 1,
                "sharpe_ratio": 1.6,
                "avg_slippage_bps": 2.0,
                "total_trades": 1,
            },
            metadata_extra={
                "valuation_method": "fill_cash_ledger_mark_to_market",
                "valuation_as_of": val_20d_iso,
                "mark_refs": [
                    {
                        "symbol": "2330.TW",
                        "price": 105.0,
                        "as_of": val_20d_iso,
                        "source_ref": "twse-closing-quote",
                        "quote_currency": "TWD",
                    }
                ],
            },
        ),
    ]
    val_20d_later_iso = (old_20d + timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
    snapshot_and_anchor_old.append(
        _build_hosted_event(
            "pnl_snapshot",
            runtime_id=rid,
            created_at=old_20d + timedelta(minutes=15),
            event_id="evt-14d-pnl-latest-keep",
            pnl_as_of=val_20d_later_iso,
            metrics={
                "pnl": 80.0,
                "portfolio_value": 100080.0,
                "initial_cash": 100000.0,
                "cash": 99000.0,
                "pnl_period_start_at": "2026-10-01T00:00:00Z",
                "pnl_currency": "TWD",
                "valuation_mark_count": 1,
                "fill_count": 1,
                "sharpe_ratio": 1.7,
                "avg_slippage_bps": 2.0,
                "total_trades": 1,
            },
            metadata_extra={
                "valuation_method": "fill_cash_ledger_mark_to_market",
                "valuation_as_of": val_20d_later_iso,
                "mark_refs": [
                    {
                        "symbol": "2330.TW",
                        "price": 108.0,
                        "as_of": val_20d_later_iso,
                        "source_ref": "twse-closing-quote",
                        "quote_currency": "TWD",
                    }
                ],
            },
        )
    )

    # 3. Incident & postmortem referenced non-infra events >14d (MUST BE PROTECTED)
    incident_referenced_old: list[dict[str, Any]] = [
        _build_hosted_event(
            "signal_generation",
            runtime_id=rid,
            created_at=old_20d + timedelta(minutes=1),
            event_id="evt-14d-sig-ref-incident-keep",
        ),
        _build_hosted_event(
            "reconciliation_failed",
            runtime_id=rid,
            created_at=old_25d + timedelta(minutes=4),
            event_id="evt-14d-recon-fail-ref-pm-keep",
        ),
    ]

    # 4. Unreferenced transient & synthetic tenant-capacity rows >14d (MUST BE PRUNED)
    prunable_old: list[dict[str, Any]] = []
    for i in range(6):
        prunable_old.append(
            _build_hosted_event(
                "signal_generation",
                runtime_id=rid,
                created_at=old_25d + timedelta(minutes=10 + i),
                event_id=f"evt-14d-sig-unref-del-{i}",
            )
        )
    for i in range(4):
        prunable_old.append(
            _build_hosted_event(
                "risk_evaluation",
                runtime_id=rid,
                created_at=old_25d + timedelta(minutes=20 + i),
                event_id=f"evt-14d-risk-unref-del-{i}",
            )
        )
    for i in range(4):
        prunable_old.append(
            _build_hosted_event(
                "order_accepted",
                runtime_id=rid,
                created_at=old_25d + timedelta(minutes=30 + i),
                event_id=f"evt-14d-ord-acc-unref-del-{i}",
            )
        )
    for i in range(2):
        prunable_old.append(
            _build_hosted_event(
                "paper_order_simulated",
                runtime_id=rid,
                created_at=old_25d + timedelta(minutes=40 + i),
                event_id=f"evt-14d-paper-ord-notrade-del-{i}",
                metrics={"order_quantity": 0.0, "submitted_to_broker": 0},
            )
        )
    for i in range(2):
        cap_fill = _build_hosted_event(
            "paper_fill_simulated",
            runtime_id="rt-capacity",
            created_at=old_25d + timedelta(minutes=50 + i),
            event_id=f"evt-14d-cap-fill-del-{i}",
            metrics={"fill_quantity": 1.0, "fill_price": 100.0},
        )
        cap_fill["tenant_id"] = "tenant-capacity"
        cap_fill["metadata"]["tenant_id"] = "tenant-capacity"
        prunable_old.append(cap_fill)

        cap_ord = _build_hosted_event(
            "order_submitted",
            runtime_id="rt-capacity",
            created_at=old_25d + timedelta(minutes=55 + i),
            event_id=f"evt-14d-cap-ord-del-{i}",
            metrics={"order_quantity": 1.0},
        )
        cap_ord["tenant_id"] = "tenant-capacity"
        cap_ord["metadata"]["tenant_id"] = "tenant-capacity"
        prunable_old.append(cap_ord)

    # 5. Recent (<14d) events -> MUST BE RETAINED
    recent_events: list[dict[str, Any]] = [
        _build_hosted_event(
            "signal_generation",
            runtime_id=rid,
            created_at=recent_5d,
            event_id="evt-14d-sig-5d-keep",
        ),
        _build_hosted_event(
            "heartbeat",
            runtime_id=rid,
            created_at=recent_1d,
            event_id="evt-14d-hb-1d-keep",
            # Published cost and cash deliberately differ from the retained fill.
            metadata_extra={"account_facts": {
                "initial_cash": 100000.0,
                "cash": 99008.5,
                "ledger_revision": 2,
                "fill_count": 1,
                "binding_lineage": [f"rb-{rid}"],
                "realized_pnl": 0.0,
                "total_costs": 1.5,
                "positions": [{
                    "instrument_id": "eq:2330",
                    "symbol": "2330.TW",
                    "kind": "cash_share",
                    "multiplier": 1.0,
                    "quantity": 10.0,
                    "average_entry_price": 99.0,
                    "costs": 1.5,
                    "realized_pnl": 0.0,
                    "status": "open",
                }],
            }},
        ),
    ]

    all_events = [
        *permanent_and_canonical_old,
        *snapshot_and_anchor_old,
        *incident_referenced_old,
        *prunable_old,
        *recent_events,
    ]
    all_events.sort(key=lambda e: (e["created_at"], e["event_id"]))
    assert asyncio.run(write_fn(all_events)).success

    async def _seed_incident_refs_and_get_partial_seq() -> int:
        conn = await asyncpg.connect(db_dsn)
        try:
            await conn.execute("CREATE SCHEMA IF NOT EXISTS incident")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incident.incident_cases (
                    record_id TEXT PRIMARY KEY,
                    payload JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incident.postmortems (
                    record_id TEXT PRIMARY KEY,
                    payload JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            await conn.execute(
                "INSERT INTO incident.incident_cases (record_id, payload) VALUES ($1, $2::jsonb)",
                "inc-14d-001",
                json.dumps(
                    {
                        "incident_id": "inc-14d-001",
                        "trace_id": "evt-14d-sig-ref-incident-keep",
                        "telemetry_event_ids": ["evt-14d-sig-ref-incident-keep"],
                    }
                ),
            )
            await conn.execute(
                "INSERT INTO incident.postmortems (record_id, payload) VALUES ($1, $2::jsonb)",
                "pm-14d-001",
                json.dumps(
                    {
                        "postmortem_id": "pm-14d-001",
                        "incident_id": "inc-14d-001",
                        "trace_id": "evt-14d-recon-fail-ref-pm-keep",
                        "telemetry_event_ids": ["evt-14d-recon-fail-ref-pm-keep"],
                    }
                ),
            )
            # Get ingested_seq of the 3rd prunable row to test consumer watermark protection
            seq_val = await conn.fetchval(
                "SELECT ingested_seq FROM public.telemetry_events WHERE event_id = 'evt-14d-sig-unref-del-1'"
            )
            return int(seq_val)
        finally:
            await conn.close()

    partial_seq = asyncio.run(_seed_incident_refs_and_get_partial_seq())

    def reject_backfill(*args, **kwargs):
        pytest.fail("Cold rebuild must not backfill costs from fill history")

    monkeypatch.setattr(
        RuntimeSummaryProjectionStore, "backfill_open_position_costs", reject_backfill, raising=False
    )
    replayed = []
    project_event = RuntimeSummaryProjectionStore.project_event

    def record_projection(store, event):
        replayed.append((event["ingested_seq"], event["event_id"]))
        return project_event(store, event)

    monkeypatch.setattr(RuntimeSummaryProjectionStore, "project_event", record_projection)

    # Capture projections BEFORE 14-day pruning
    before_store_path = tmp_path / "before_14d_summaries.json"
    before_store, before_episodes = asyncio.run(
        rebuild_runtime_summaries_from_db(db_dsn, summary_store_path=str(before_store_path))
    )
    replay_before = replayed.copy()
    replayed.clear()
    summaries_before = [
        _strip_volatile_summary_fields(s)
        for s in before_store.list(tenant_id="tenant-dev", now=now)
    ]
    _, binding_reader_before = build_postgres_event_reader(db_dsn)
    fills_before = CanonicalFillHistoryReader(
        before_episodes, binding_reader_before
    ).retained_paper_fill_events(
        tenant_id="tenant-dev",
        runtime_id=rid,
        binding_id=f"rb-{rid}",
    )
    episodes_before = before_episodes.list(tenant_id="tenant-dev")
    quarter_before = _pm12_quarter_metrics([rid], summaries_before, quarter_window)

    # 1. Consumer watermark protection: hold checkpoint at partial_seq
    res_watermark = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            infra_health_retention_days=7,
            telemetry_events_retention_days=14,
            batch_size=5,
            max_batches=10,
            extra_consumer_checkpoints={"trade_journey_projection": partial_seq},
        )
    )
    assert res_watermark.status == "ok"
    assert res_watermark.safe_ingested_seq == partial_seq
    # Only the prunable rows at or below partial_seq are deleted
    assert 0 < res_watermark.telemetry_events_rows_deleted < 24

    # 2. Release watermark and run bounded multi-batch pruning (batch_size=4, max_batches=3)
    res_batch1 = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            infra_health_retention_days=7,
            telemetry_events_retention_days=14,
            batch_size=4,
            max_batches=3,
        )
    )
    assert res_batch1.status == "ok"
    assert res_batch1.telemetry_events_batches_executed == 3
    assert res_batch1.telemetry_events_rows_deleted == 12

    # 3. Finish remaining >14d prunable rows
    res_batch2 = asyncio.run(
        run_heartbeat_retention(
            db_dsn,
            now=now,
            retention_days=3,
            infra_health_retention_days=7,
            telemetry_events_retention_days=14,
            batch_size=4,
            max_batches=20,
        )
    )
    assert res_batch2.status == "ok"
    total_14d_deleted = (
        res_watermark.telemetry_events_rows_deleted
        + res_batch1.telemetry_events_rows_deleted
        + res_batch2.telemetry_events_rows_deleted
    )
    # 20 prunable_old rows + 4 superseded/duplicate snapshot rows = 24 total deleted
    assert total_14d_deleted == 24

    async def _fetch_remaining_ids() -> set[str]:
        conn = await asyncpg.connect(db_dsn)
        try:
            rows = await conn.fetch("SELECT event_id FROM public.telemetry_events")
            return {str(r["event_id"]) for r in rows}
        finally:
            await conn.close()

    remaining_ids = asyncio.run(_fetch_remaining_ids())

    expected_deleted_ids = {
        *(e["event_id"] for e in prunable_old),
        "evt-14d-pos-snap-superseded-del",
        "evt-14d-recon-superseded-del",
        "evt-14d-dd-superseded-del",
        "evt-14d-pnl-dup-del",
    }
    expected_kept_ids = {
        *(e["event_id"] for e in permanent_and_canonical_old),
        "evt-14d-pos-snap-latest-keep",
        "evt-14d-recon-latest-keep",
        "evt-14d-dd-latest-keep",
        "evt-14d-pnl-first-keep",
        "evt-14d-pnl-latest-keep",
        *(e["event_id"] for e in incident_referenced_old),
        *(e["event_id"] for e in recent_events),
    }
    assert remaining_ids.isdisjoint(expected_deleted_ids)
    assert expected_kept_ids <= remaining_ids

    # 4. Verify projections are 100% invariant AFTER 14-day pruning
    after_store_path = tmp_path / "after_14d_summaries.json"
    after_store, after_episodes = asyncio.run(
        rebuild_runtime_summaries_from_db(db_dsn, summary_store_path=str(after_store_path))
    )
    assert replayed == replay_before == sorted(replay_before)
    assert [eid for _, eid in replayed] == [
        event["event_id"] for event in all_events if event["event_id"] in expected_kept_ids
    ]
    summaries_after = [
        _strip_volatile_summary_fields(s)
        for s in after_store.list(tenant_id="tenant-dev", now=now)
    ]
    _, binding_reader_after = build_postgres_event_reader(db_dsn)
    fills_after = CanonicalFillHistoryReader(
        after_episodes, binding_reader_after
    ).retained_paper_fill_events(
        tenant_id="tenant-dev",
        runtime_id=rid,
        binding_id=f"rb-{rid}",
    )
    episodes_after = after_episodes.list(tenant_id="tenant-dev")
    quarter_after = _pm12_quarter_metrics([rid], summaries_after, quarter_window)

    assert summaries_after == summaries_before
    summary, = summaries_after
    assert summary["positions_source"] == "ledger_book"
    assert (summary["ledger_cash"], summary["ledger_cash_fill_count"]) == (99008.5, 1)
    position, = summary["positions"]
    assert (position["symbol"], position["quantity"], position["average_price"]) == ("2330.TW", 10.0, 99.0)
    assert fills_after == fills_before
    assert fills_after is not None and len(fills_after) == 1
    assert fills_after[0]["event_id"] == "evt-14d-fill-keep"
    assert episodes_after == episodes_before
    assert len(episodes_after["projections"]) == 1
    assert episodes_after["projections"][0]["trade_episode_id"] == "ep-20d-1"
    assert quarter_after == quarter_before
    assert quarter_after["pnl_return_status"] == "known"

    # 5. TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202: verify phase-level reporting and
    # keep-set invariance against the reference full-table query on the remaining rows.
    assert res_batch2.phases["telemetry_events_14d"]["status"] == "ok"
    assert res_batch2.phases["telemetry_events_14d"]["anchor_sync_complete"] is True

    async def _verify_remaining_anchors_match_reference() -> None:
        conn = await asyncpg.connect(db_dsn)
        try:
            bounded_ids = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=7)
            reference_ids = await _reference_protected_telemetry_anchor_event_ids(conn)
            assert bounded_ids == reference_ids
        finally:
            await conn.close()

    asyncio.run(_verify_remaining_anchors_match_reference())


async def _reference_protected_telemetry_anchor_event_ids(conn: Any) -> set[str]:
    """Exact pre-change reference query for resolve_protected_telemetry_anchor_event_ids (AC 1 parity proof)."""
    from services.telemetry.heartbeat_retention import (
        LIFECYCLE_IDENTITY_EVENT_TYPES,
        SNAPSHOT_ANCHOR_EVENT_TYPES,
    )

    rows = await conn.fetch(
        """
        WITH scoped AS (
            SELECT
                e.event_id,
                e.event_type,
                e.created_at,
                e.ingested_seq,
                COALESCE(
                    NULLIF(trim(e.payload->>'tenant_id'), ''),
                    NULLIF(trim(e.payload->'metadata'->>'tenant_id'), ''),
                    'default'
                ) AS tenant_key,
                COALESCE(
                    NULLIF(trim(e.payload->>'runtime_id'), ''),
                    NULLIF(trim(e.payload->'metadata'->>'runtime_id'), ''),
                    'unknown'
                ) AS runtime_key,
                COALESCE(
                    NULLIF(trim(e.payload->>'binding_id'), ''),
                    NULLIF(trim(e.payload->>'runtime_binding_id'), ''),
                    NULLIF(trim(e.payload->'metadata'->>'binding_id'), ''),
                    NULLIF(trim(e.payload->'metadata'->>'runtime_binding_id'), ''),
                    ''
                ) AS binding_key,
                COALESCE(
                    NULLIF(trim(e.payload->>'pnl_as_of'), ''),
                    NULLIF(trim(e.payload->>'drawdown_as_of'), ''),
                    NULLIF(trim(e.payload->'metrics'->>'pnl_as_of'), ''),
                    NULLIF(trim(e.payload->'metrics'->>'drawdown_as_of'), ''),
                    NULLIF(trim(e.payload->'metadata'->>'valuation_as_of'), ''),
                    NULLIF(trim(e.payload->>'created_at'), ''),
                    e.created_at::text
                ) AS metric_as_of_key,
                COALESCE(
                    NULLIF(trim(e.payload->>'pnl_as_of'), ''),
                    NULLIF(trim(e.payload->'metrics'->>'pnl_as_of'), ''),
                    NULLIF(trim(e.payload->'metadata'->>'valuation_as_of'), ''),
                    NULLIF(trim(e.payload->>'created_at'), ''),
                    e.created_at::text
                ) AS valuation_as_of_key,
                COALESCE(e.payload->'metrics'->>'pnl', '') AS pnl_val,
                COALESCE(e.payload->'metrics'->>'portfolio_value', '') AS portfolio_val,
                COALESCE(
                    NULLIF(trim(e.payload->>'trace_id'), ''),
                    NULLIF(trim(e.payload->'metadata'->>'trace_id'), ''),
                    NULLIF(trim(e.payload->'correlation_envelope'->>'trace_id'), '')
                ) AS trace_key,
                (jsonb_typeof(e.payload->'metadata'->'member_virtual_books') = 'array') AS has_member_books
            FROM public.telemetry_events e
            WHERE e.event_type NOT IN ('heartbeat', 'infrastructure_health', 'runtime_state_snapshot')
              AND COALESCE(
                  NULLIF(trim(e.payload->>'tenant_id'), ''),
                  NULLIF(trim(e.payload->'metadata'->>'tenant_id'), ''),
                  'default'
              ) <> 'tenant-capacity'
        )
        SELECT event_id FROM (
            SELECT DISTINCT ON (tenant_key, runtime_key, binding_key) event_id
            FROM scoped
            ORDER BY tenant_key, runtime_key, binding_key, created_at ASC, ingested_seq ASC, event_id ASC
        ) oldest_per_binding
        UNION
        SELECT event_id FROM (
            SELECT DISTINCT ON (tenant_key, runtime_key, binding_key) event_id
            FROM scoped
            ORDER BY tenant_key, runtime_key, binding_key, created_at DESC, ingested_seq DESC, event_id DESC
        ) newest_per_binding
        UNION
        SELECT event_id FROM (
            SELECT DISTINCT ON (tenant_key, runtime_key, binding_key) event_id
            FROM scoped
            WHERE trace_key IS NOT NULL
              AND event_type = ANY($1::text[])
            ORDER BY tenant_key, runtime_key, binding_key, created_at DESC, ingested_seq DESC, event_id DESC
        ) newest_lifecycle_per_binding
        UNION
        SELECT event_id FROM (
            SELECT DISTINCT ON (tenant_key, runtime_key, binding_key, event_type) event_id
            FROM scoped
            WHERE event_type = ANY($2::text[])
            ORDER BY tenant_key, runtime_key, binding_key, event_type, created_at DESC, ingested_seq DESC, event_id DESC
        ) latest_snapshot_by_created
        UNION
        SELECT event_id FROM (
            SELECT DISTINCT ON (tenant_key, runtime_key, binding_key, event_type) event_id
            FROM scoped
            WHERE event_type = ANY($2::text[])
            ORDER BY tenant_key, runtime_key, binding_key, event_type, metric_as_of_key DESC, created_at DESC, ingested_seq DESC, event_id DESC
        ) latest_snapshot_by_as_of
        UNION
        SELECT event_id FROM (
            SELECT DISTINCT ON (tenant_key, runtime_key, binding_key, valuation_as_of_key, pnl_val, portfolio_val) event_id
            FROM scoped
            WHERE event_type = 'pnl_snapshot'
            ORDER BY tenant_key, runtime_key, binding_key, valuation_as_of_key, pnl_val, portfolio_val, created_at ASC, ingested_seq ASC, event_id ASC
        ) distinct_pnl_observations
        UNION
        SELECT event_id FROM (
            SELECT DISTINCT ON (tenant_key, runtime_key, binding_key) event_id
            FROM scoped
            WHERE event_type IN ('reconciliation_completed', 'reconciliation_failed')
            ORDER BY tenant_key, runtime_key, binding_key, created_at DESC, ingested_seq DESC, event_id DESC
        ) latest_reconciliation_per_binding
        UNION
        SELECT event_id FROM (
            SELECT DISTINCT ON (tenant_key, runtime_key, binding_key) event_id
            FROM scoped
            WHERE has_member_books
            ORDER BY tenant_key, runtime_key, binding_key, created_at DESC, ingested_seq DESC, event_id DESC
        ) latest_member_books_per_binding
        """,
        list(LIFECYCLE_IDENTITY_EVENT_TYPES),
        list(SNAPSHOT_ANCHOR_EVENT_TYPES),
    )
    return {str(r["event_id"]) for r in rows if r["event_id"]}


def _collect_plan_nodes_for_relation(plan: dict[str, Any], relation_name: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def _walk(node: dict[str, Any]) -> None:
        if (
            str(node.get("Relation Name") or "") == relation_name
            and str(node.get("Node Type") or "") != "ModifyTable"
        ):
            found.append(dict(node))
        for child in node.get("Plans") or ():
            if isinstance(child, dict):
                _walk(child)

    _walk(plan)
    return found


def test_14d_keep_set_matches_reference_query_on_hosted_row_shapes_and_rebuilds_safely(
    pg_cluster: str,
) -> None:
    """TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 AC 1: bounded incremental keep-set matches reference query across all 8 anchor rules, cold-start/partial safety, read-only fallback, stale rebuild, and superseded anchors."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.heartbeat_retention import (
        resolve_protected_telemetry_anchor_event_ids,
    )

    db_dsn = asyncio.run(
        _create_migrated_db(pg_cluster, "test_14d_keepset_parity", with_trade_journey=False)
    )
    now = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    old_base = datetime(2026, 10, 15, 0, 0, 0, tzinfo=timezone.utc)
    write_fn = build_postgres_write_fn(db_dsn)

    hosted_types = (
        "signal_generation",
        "trade_decision",
        "risk_evaluation",
        "order_submitted",
        "order_accepted",
        "paper_fill_simulated",
        "position_snapshot",
        "pnl_snapshot",
        "drawdown_snapshot",
        "paper_order_simulated",
        "deploy_started",
        "deploy_completed",
        "reconciliation_failed",
        "reconciliation_completed",
        "order_rejection",
    )
    events: list[dict[str, Any]] = []
    runtimes = ("rt-hosted-a", "rt-hosted-b", "rt-hosted-c")
    # Seed realistic hosted-shape payloads (~2.5 KB TOASTed) covering all 8 anchor rules + exemptions
    pad = "p" * 2200
    idx = 0
    for r_i, rid in enumerate(runtimes):
        for t_i, ev_type in enumerate(hosted_types):
            for rep in range(3):
                idx += 1
                created = old_base + timedelta(minutes=idx * 3)
                meta_extra: dict[str, Any] = {"pad": pad}
                metrics: dict[str, Any] = {"seq": idx}
                pnl_as_of: str | None = None
                if ev_type == "pnl_snapshot":
                    # rep 0 and rep 1 share same valuation_as_of/pnl/portfolio_value (duplicate observation);
                    # rep 2 has an earlier as_of than rep 0 so latest_by_created != latest_by_as_of.
                    if rep in (0, 1):
                        pnl_as_of = "2026-10-20T00:00:00Z"
                        metrics = {"pnl": 100.0 + r_i, "portfolio_value": 100100.0 + r_i}
                    else:
                        pnl_as_of = "2026-10-18T00:00:00Z"
                        metrics = {"pnl": 120.0 + r_i, "portfolio_value": 100120.0 + r_i}
                    meta_extra["valuation_as_of"] = pnl_as_of
                elif ev_type == "drawdown_snapshot":
                    metrics = {
                        "drawdown_pct": 0.01 * (rep + 1),
                        "drawdown_as_of": "2026-10-25T00:00:00Z" if rep == 0 else "2026-10-19T00:00:00Z",
                    }
                elif ev_type == "order_submitted":
                    if rep < 2:
                        metrics = {"order_quantity": 5.0}
                        meta_extra["submission_sizing_evidence"] = {"units": 5}
                elif ev_type == "paper_order_simulated":
                    metrics = {
                        "order_quantity": 5.0 if rep == 0 else 0.0,
                        "submitted_to_broker": 1 if rep == 0 else 0,
                    }
                elif ev_type == "trade_decision" and rep == 0:
                    meta_extra["instrument_id"] = "2330.TW"
                    meta_extra["pre_trade_sizing"] = {"units": 5}
                if rep == 1 and ev_type in ("signal_generation", "position_snapshot"):
                    meta_extra["member_virtual_books"] = [{"persona_id": f"p-{r_i}", "nav": 1000.0 + idx}]
                ev = _build_hosted_event(
                    ev_type,
                    runtime_id=rid,
                    created_at=created,
                    event_id=f"evt-parity-{r_i}-{t_i}-{rep}",
                    metrics=metrics,
                    metadata_extra=meta_extra,
                    pnl_as_of=pnl_as_of,
                )
                # Exercise missing trace_id on the newest lifecycle event so rule 2 must pick the newest with trace_id
                if rep == 2 and ev_type == "reconciliation_completed":
                    ev.pop("trace_id", None)
                events.append(ev)

        # Also add a tenant-capacity row (must be excluded from anchors and prunable)
        cap_ev = _build_hosted_event(
            "pnl_snapshot",
            runtime_id=rid,
            created_at=old_base + timedelta(hours=1, minutes=r_i),
            event_id=f"evt-parity-cap-{r_i}",
            metrics={"pnl": 999.0, "portfolio_value": 1999.0},
            metadata_extra={"pad": pad},
        )
        cap_ev["tenant_id"] = "tenant-capacity"
        cap_ev["metadata"]["tenant_id"] = "tenant-capacity"
        events.append(cap_ev)

        # Dedicated types (must be excluded from 14d anchors)
        events.append(
            _build_hosted_event(
                "heartbeat",
                runtime_id=rid,
                created_at=now - timedelta(hours=1),
                event_id=f"evt-parity-hb-{r_i}",
            )
        )

    assert asyncio.run(write_fn(events)).success

    async def _verify_parity_and_rebuild() -> None:
        conn = await asyncpg.connect(db_dsn)
        try:
            ref_ids = await _reference_protected_telemetry_anchor_event_ids(conn)
            assert len(ref_ids) > 20

            # Multi-chunk incremental build (chunk_size=19 forces ~8 chunks)
            bounded_ids = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=19)
            assert bounded_ids == ref_ids

            # Read-only transaction fallback produces the exact same keep set
            async with conn.transaction(readonly=True):
                ro_ids = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=19)
            assert ro_ids == ref_ids

            # Cold-start partial rebuild safety: reset state and run with max_batches=1, anchor_chunk_size=10
            # -> anchor sync is incomplete, so 0 rows may be deleted!
            await conn.execute("DELETE FROM public.telemetry_retention_14d_anchors")
            await conn.execute(
                """
                UPDATE public.telemetry_retention_14d_state
                SET anchor_checkpoint_seq = 0,
                    anchor_min_source_seq = 0,
                    anchor_ready = FALSE,
                    prune_cursor_seq = 0,
                    prune_first_young_seq = NULL
                WHERE state_id = 'default'
                """
            )
            partial_res = await run_heartbeat_retention(
                db_dsn,
                now=now,
                batch_size=20,
                max_batches=1,
                anchor_chunk_size=10,
            )
            assert partial_res.status == "ok"
            assert partial_res.phases["telemetry_events_14d"]["anchor_sync_complete"] is False
            assert partial_res.telemetry_events_rows_deleted == 0

            # External deletion of an anchor triggers safe bounded rebuild and exact parity
            # First complete the anchor sync
            full_ids_before_del = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=19)
            assert full_ids_before_del == ref_ids
            victim_anchor = sorted(full_ids_before_del)[0]
            await conn.execute("DELETE FROM public.telemetry_events WHERE event_id = $1", victim_anchor)
            ref_after_del = await _reference_protected_telemetry_anchor_event_ids(conn)
            rebuilt_ids = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=19)
            assert victim_anchor not in rebuilt_ids
            assert rebuilt_ids == ref_after_del

            # Run full 14d prune to drain all prunable rows
            drain_res = await run_heartbeat_retention(
                db_dsn,
                now=now,
                batch_size=25,
                max_batches=50,
                anchor_chunk_size=25,
            )
            assert drain_res.status == "ok"
            assert drain_res.telemetry_events_rows_deleted > 0

            # Keep set over remaining rows still matches reference query
            remaining_ref = await _reference_protected_telemetry_anchor_event_ids(conn)
            remaining_bounded = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=19)
            assert remaining_bounded == remaining_ref
            assert remaining_ref == ref_after_del

            # Newly arriving position_snapshot supersedes an old anchor behind prune_cursor_seq:
            # verify the superseded old anchor is rechecked and pruned cleanly.
            old_pos_anchor = "evt-parity-0-6-2"
            assert await conn.fetchval(
                "SELECT COUNT(*) FROM public.telemetry_events WHERE event_id = $1", old_pos_anchor
            ) == 1
            newer_pos = _build_hosted_event(
                "position_snapshot",
                runtime_id="rt-hosted-a",
                created_at=now - timedelta(days=20),
                event_id="evt-parity-0-pos-superseder",
                metadata_extra={"pad": pad},
            )
            assert (await write_fn([newer_pos])).success
            post_res = await run_heartbeat_retention(
                db_dsn,
                now=now,
                batch_size=25,
                max_batches=10,
                anchor_chunk_size=25,
            )
            assert post_res.status == "ok"
            # Both old_pos_anchor (superseded) and newer_pos (new latest position_snapshot):
            # old_pos_anchor is deleted (unless still protected by another rule like newest_per_binding)
            final_ref = await _reference_protected_telemetry_anchor_event_ids(conn)
            assert "evt-parity-0-pos-superseder" in final_ref
            if old_pos_anchor not in final_ref:
                assert await conn.fetchval(
                    "SELECT COUNT(*) FROM public.telemetry_events WHERE event_id = $1", old_pos_anchor
                ) == 0
        finally:
            await conn.close()

    asyncio.run(_verify_parity_and_rebuild())


def _assert_anchor_page_plan(raw: str, *, first: bool, count: int) -> None:
    plan = json.loads(raw)[0]["Plan"]
    (anchor,) = _collect_plan_nodes_for_relation(plan, "telemetry_retention_14d_anchors")
    assert anchor["Index Name"] == "telemetry_retention_14d_anchors_pkey"
    assert anchor["Actual Rows"] == count and anchor["Actual Loops"] == 1
    assert anchor.get("Rows Removed by Filter", 0) == 0
    if not first:
        assert "key_hash" in anchor["Index Cond"]
        assert "collision_slot" in anchor["Index Cond"]
    (source,) = _collect_plan_nodes_for_relation(plan, "telemetry_events")
    assert source["Index Name"] == "telemetry_events_pkey"
    assert "event_id" in source["Index Cond"]
    assert source["Actual Rows"] == 1 and source["Actual Loops"] == count
    assert source.get("Rows Removed by Filter", 0) == 0


def test_14d_anchor_integrity_seeks_each_page_and_probes_source_by_id(pg_cluster: str) -> None:
    """Count filtered rows too: an ordered index scan can still discard the entire prefix."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.heartbeat_retention import (
        _anchor_integrity_sql,
        ensure_retention_14d_schema,
    )

    async def _check() -> None:
        dsn = await _create_migrated_db(pg_cluster, "test_anchor_pages", with_trade_journey=False)
        conn = await asyncpg.connect(dsn)
        try:
            await ensure_retention_14d_schema(conn)
            await conn.execute("""
                INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                SELECT md5(g::text), 'pnl_snapshot', now(), '{}'::jsonb
                FROM generate_series(1, 56100) g;
                INSERT INTO public.telemetry_retention_14d_anchors
                    (rule_name, group_key, event_id, created_at, ingested_seq, collision_slot)
                SELECT CASE WHEN ingested_seq <= 53511 THEN 'distinct_pnl_observations'
                            ELSE 'latest_snapshot_by_created' END,
                       lpad(ingested_seq::text, 5, '0'), event_id, created_at, ingested_seq, ingested_seq
                FROM public.telemetry_events ORDER BY event_id;
                ANALYZE public.telemetry_events;
                ANALYZE public.telemetry_retention_14d_anchors;
                SET statement_timeout = '15s';
            """)
            keys = await conn.fetch("""
                SELECT key_hash, collision_slot FROM public.telemetry_retention_14d_anchors
                ORDER BY key_hash, collision_slot
            """)
            assert len(keys) == 56100
            for mode in ("force_generic_plan", "force_custom_plan"):
                await conn.execute(f"SET plan_cache_mode = {mode}")
                for start, count in ((0, 5000), (50000, 5000), (55000, 1100)):
                    first = start == 0
                    args = "5000" if first else f"5000, {keys[start-1][0]}, {keys[start-1][1]}"
                    await conn.execute(f"PREPARE verify_page AS {_anchor_integrity_sql(first=first)}")
                    execute = f"EXECUTE verify_page({args})"
                    for _ in range(6):
                        row = await conn.fetchrow(execute)
                        assert row["checked_rows"] == count
                        assert tuple(row["last_key"]) == tuple(keys[start + count - 1])
                        assert row["has_missing"] is False
                    raw = await conn.fetchval(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {execute}")
                    await conn.execute("DEALLOCATE verify_page")
                    _assert_anchor_page_plan(raw, first=first, count=count)
        finally:
            await conn.close()

    asyncio.run(_check())


@pytest.fixture(scope="module", params=[54644, 56100])
def wide_anchors(pg_cluster: str, request: pytest.FixtureRequest) -> tuple[str, int, dict[str, int]]:
    """Build real composite keys, then replace winners without adding new groups."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.heartbeat_retention import sync_protected_telemetry_anchors

    count = request.param
    # Each binding also has oldest, newest and two latest-snapshot anchors.
    observations = count - 4 * 172

    async def _build() -> tuple[str, int, dict[str, int]]:
        dsn = await _create_migrated_db(pg_cluster, f"test_wide_{count}", with_trade_journey=False)
        conn = await asyncpg.connect(dsn)
        try:
            # 172 bindings, one with a strategy suffix. Only the production
            # chunk upsert constructs the JSON group keys.
            await conn.execute("""
                INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                SELECT 'evt-' || md5(g::text), 'pnl_snapshot', ts,
                       jsonb_build_object(
                           'tenant_id', 'tenant-dev',
                           'runtime_id', 'rt-' || left(md5(b::text), 8),
                           'binding_id', 'rb-' || md5(b::text) ||
                               CASE WHEN b = 0 THEN '-strategy-' || md5('strategy') ELSE '' END,
                           'pnl_as_of', to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
                           'metrics', jsonb_build_object('pnl', 0.01 + g % 1000,
                                                        'portfolio_value', 10000.00 + g))
                FROM (SELECT g, g % 172 AS b,
                             timestamptz '2026-01-01 UTC' + g * interval '1 minute' AS ts
                      FROM generate_series(1, $1::int) g) observations
                ORDER BY g
            """, observations)
            totals = {}
            for stage in ("initial", "updated"):
                if stage == "updated":
                    # Re-report the last valuation for 86 bindings with a later
                    # creation time. The distinct observation keeps its first ID.
                    await conn.execute("""
                        INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                        SELECT 'evt-' || md5(event_id), event_type, created_at + interval '1 day', payload
                        FROM public.telemetry_events ORDER BY ingested_seq DESC LIMIT 86
                    """)
                # Bulk inserts can start autoanalyze, which conflicts with the SHARE fence.
                sync = await sync_protected_telemetry_anchors(
                    conn, max_chunks=20, statement_timeout_ms=15_000, writer_fence_lock_timeout_ms=15_000,
                )
                assert sync["settled"]
                assert sync["complete"]
                if stage == "updated":
                    assert not sync["rebuilt"] and sync["rows_scanned"] == 86
                # Include auxiliary forks for both indexes, just as pg_indexes_size does.
                sizes = dict(await conn.fetchrow("""
                    SELECT pg_relation_size(a) AS heap, pg_table_size(a) AS table_bytes,
                           pg_total_relation_size('public.telemetry_retention_14d_anchors_pkey') AS pk,
                           pg_total_relation_size('public.idx_telemetry_retention_14d_anchors_event_id') AS event_idx,
                           pg_indexes_size(a) AS indexes, pg_total_relation_size(a) AS total
                    FROM (SELECT 'public.telemetry_retention_14d_anchors'::regclass AS a) relation
                """))
                assert sizes["pk"] > 0 and sizes["event_idx"] > 0
                assert sizes["indexes"] == sizes["pk"] + sizes["event_idx"]
                assert sizes["total"] == sizes["table_bytes"] + sizes["indexes"]
                totals[stage] = sizes["total"]
                widths = dict(await conn.fetch("""
                    SELECT octet_length(group_key), count(*)
                    FROM public.telemetry_retention_14d_anchors GROUP BY 1 ORDER BY 1
                """))
                assert sum(widths.values()) == count
                assert (min(widths), max(widths)) == (68, 156)
                reference = await _reference_protected_telemetry_anchor_event_ids(conn)
                assert len(reference) == observations + (86 if stage == "updated" else 0)
                stored = await conn.fetch("SELECT DISTINCT event_id FROM public.telemetry_retention_14d_anchors")
                assert {r["event_id"] for r in stored} == reference
                print(json.dumps({"anchors": count, "stage": stage, "bytes": sizes,
                                  "group_key_bytes": widths, "kept_ids": len(reference)}))
            return dsn, count, totals
        finally:
            await conn.close()

    return asyncio.run(_build())


@pytest.mark.parametrize("stage", ["initial", "updated"])
def test_14d_wide_anchor_storage_budget(wide_anchors, stage: str) -> None:
    _, count, totals = wide_anchors
    # #8258 reports 4,808,704 bytes as 4.81 MB, including both indexes.
    limit = 24_000_000
    assert totals[stage] <= limit, (count, stage, totals[stage])


def test_14d_wide_anchor_pages_and_rebuild(wide_anchors) -> None:
    import asyncpg  # type: ignore[import]
    from scripts.verify_telemetry_14d_keep_set import verify
    from services.telemetry.heartbeat_retention import (
        _ANCHOR_CHUNK_UPSERT_SQL,
        LIFECYCLE_IDENTITY_EVENT_TYPES,
        SNAPSHOT_ANCHOR_EVENT_TYPES,
        _anchor_integrity_sql,
        sync_protected_telemetry_anchors,
    )

    dsn, count, _ = wide_anchors

    async def _check() -> None:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("""
                ANALYZE public.telemetry_events;
                ANALYZE public.telemetry_retention_14d_anchors;
            """)
            winners = """
                SELECT key_hash, collision_slot, rule_name, group_key, event_id, created_at,
                       ingested_seq, metric_as_of_key
                FROM public.telemetry_retention_14d_anchors ORDER BY key_hash, collision_slot
            """
            before = await conn.fetch(winners)
            integrity = """
                SELECT anchor_row_count, anchor_digest_lo, anchor_digest_hi
                FROM public.telemetry_retention_14d_state WHERE state_id = 'default'
            """
            state = await conn.fetchrow(integrity)
            assert state["anchor_row_count"] == count
            await conn.execute("SET statement_timeout = '15s'")
            await conn.execute(f"PREPARE first_page AS {_anchor_integrity_sql(first=True)}")
            await conn.execute(f"PREPARE next_page AS {_anchor_integrity_sql(first=False)}")
            for mode in ("force_generic_plan", "force_custom_plan"):
                await conn.execute(f"SET plan_cache_mode = {mode}")
                execute = "EXECUTE first_page(5000)"
                for start in range(0, count, 5000):
                    end = min(start + 5000, count)
                    row = await conn.fetchrow(execute)
                    assert row["checked_rows"] == end - start
                    assert row["has_missing"] is False
                    assert tuple(row["last_key"]) == before[end - 1][:2]
                    raw = await conn.fetchval(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {execute}")
                    _assert_anchor_page_plan(raw, first=start == 0, count=end - start)
                    bucket, slot = row["last_key"]
                    execute = f"EXECUTE next_page(5000, {bucket}, {slot})"
            # Exercise both bucket probes on a full cache. Replaying the
            # last 86 IDs and adding one binding must leave no durable writes.
            tx = conn.transaction()
            await tx.start()
            try:
                last = await conn.fetchval("SELECT max(ingested_seq) FROM public.telemetry_events")
                await conn.execute("""
                    INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                    VALUES ('new', 'pnl_snapshot', now(), '{"binding_id":"new"}')
                """)
                raw = await conn.fetchval(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + _ANCHOR_CHUNK_UPSERT_SQL,
                    last - 86, last + 1, 5000, list(LIFECYCLE_IDENTITY_EVENT_TYPES),
                    list(SNAPSHOT_ANCHOR_EVENT_TYPES), 0,
                )
                probes = _collect_plan_nodes_for_relation(
                    json.loads(raw)[0]["Plan"], "telemetry_retention_14d_anchors",
                )
                assert len(probes) == 2
                for node in probes:
                    assert node["Index Name"] == "telemetry_retention_14d_anchors_pkey"
                    assert "key_hash" in node["Index Cond"]
                    assert 0 < node["Actual Loops"] <= 87 * 5
                    assert node["Actual Rows"] <= 1
                print(json.dumps({"anchors": count, "bucket_lookups": [n["Actual Loops"] for n in probes]}))
            finally:
                await tx.rollback()
            await conn.execute("RESET plan_cache_mode")
            audit = await verify(conn, 5000)
            assert audit["anchor_rows"] == count
            assert audit["sync_errors"] == audit["coverage_errors"] == 0
            assert audit["missing"] == audit["extra"] == 0
            print(json.dumps({"anchors": count, "audit": audit}))
            await conn.execute("RESET statement_timeout")
            await conn.execute("TRUNCATE public.telemetry_retention_14d_anchors")
            sync = await sync_protected_telemetry_anchors(
                conn, max_chunks=20, statement_timeout_ms=15_000, writer_fence_lock_timeout_ms=15_000,
            )
            assert sync["settled"]
            assert sync["complete"] and sync["rebuilt"]
            assert await conn.fetch(winners) == before
            assert await conn.fetchrow(integrity) == state
        finally:
            await conn.close()

    asyncio.run(_check())


def test_14d_per_batch_statements_touch_bounded_rows_independent_of_table_size(
    pg_cluster: str,
) -> None:
    """TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 AC 2: EXPLAIN ANALYZE proves per-batch anchor sync, candidate select, and delete touch bounded rows independent of table size."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.heartbeat_retention import (
        CANONICAL_FILL_AND_REJECTION_EVENT_TYPES,
        LIFECYCLE_IDENTITY_EVENT_TYPES,
        PERMANENT_TELEMETRY_EVENT_TYPES,
        SNAPSHOT_ANCHOR_EVENT_TYPES,
        _ANCHOR_CHUNK_UPSERT_SQL,
        _build_14d_delete_sql,
        _build_14d_window_candidate_sql,
        sync_protected_telemetry_anchors,
    )

    now = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    cutoff_dt = now - timedelta(days=14)
    old_ts = now - timedelta(days=30)
    batch_size = 50
    pad = "x" * 2400

    async def _measure_table(db_name: str, total_rows: int) -> dict[str, Any]:
        db_dsn = await _create_migrated_db(pg_cluster, db_name, with_trade_journey=False)
        conn = await asyncpg.connect(db_dsn)
        try:
            payload_sig = json.dumps(
                {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-scale-1",
                    "binding_id": "rb-scale-1",
                    "trace_id": "trace-scale-1",
                    "metadata": {"tenant_id": "tenant-dev", "pad": pad},
                    "metrics": {"action": "signal_generation"},
                }
            )
            payload_deploy = json.dumps(
                {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-scale-1",
                    "binding_id": "rb-scale-1",
                    "metadata": {"tenant_id": "tenant-dev", "pad": pad},
                    "metrics": {"action": "deploy_started"},
                }
            )
            await conn.execute(
                """
                INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                SELECT
                    'evt-sz-' || g,
                    CASE WHEN g % 5 = 0 THEN 'deploy_started' ELSE 'signal_generation' END,
                    $1::timestamptz + (g * interval '1 second'),
                    CASE WHEN g % 5 = 0 THEN $3::jsonb ELSE $2::jsonb END
                FROM generate_series(1, $4) AS g
                """,
                old_ts,
                payload_sig,
                payload_deploy,
                total_rows,
            )
            await conn.execute("ANALYZE public.telemetry_events")
            sync_res = await sync_protected_telemetry_anchors(conn, chunk_size=batch_size, max_chunks=None)
            assert sync_res["complete"] is True
            await conn.execute("ANALYZE public.telemetry_retention_14d_anchors")

            safe_seq = int(await conn.fetchval("SELECT MAX(ingested_seq) FROM public.telemetry_events"))
            start_cursor = total_rows // 2

            # 1. EXPLAIN ANALYZE candidate window select
            cand_plan_raw = await conn.fetchval(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {_build_14d_window_candidate_sql()}",
                cutoff_dt,
                safe_seq,
                [],
                list(PERMANENT_TELEMETRY_EVENT_TYPES),
                list(CANONICAL_FILL_AND_REJECTION_EVENT_TYPES),
                start_cursor,
                batch_size,
                batch_size,
            )
            cand_plan = json.loads(cand_plan_raw)[0]["Plan"]
            cand_nodes = _collect_plan_nodes_for_relation(cand_plan, "telemetry_events")
            assert cand_nodes
            cand_rows_touched = sum(
                int(n.get("Actual Rows", 0)) * max(1, int(n.get("Actual Loops", 1)))
                for n in cand_nodes
            )
            cand_has_seq_scan = any(n.get("Node Type") == "Seq Scan" for n in cand_nodes)

            # 2. EXPLAIN ANALYZE delete on a batch of candidate IDs (rolled back)
            cand_row = await conn.fetchrow(
                _build_14d_window_candidate_sql(),
                cutoff_dt,
                safe_seq,
                [],
                list(PERMANENT_TELEMETRY_EVENT_TYPES),
                list(CANONICAL_FILL_AND_REJECTION_EVENT_TYPES),
                start_cursor,
                batch_size,
                batch_size,
            )
            cand_ids = list(cand_row["candidate_event_ids"])
            assert 0 < len(cand_ids) <= batch_size

            async with conn.transaction():
                del_plan_raw = await conn.fetchval(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {_build_14d_delete_sql()}",
                    cutoff_dt,
                    safe_seq,
                    [],
                    list(PERMANENT_TELEMETRY_EVENT_TYPES),
                    list(CANONICAL_FILL_AND_REJECTION_EVENT_TYPES),
                    cand_ids,
                )
                del_plan = json.loads(del_plan_raw)[0]["Plan"]
                del_nodes = _collect_plan_nodes_for_relation(del_plan, "telemetry_events")
                assert del_nodes
                del_rows_touched = sum(
                    int(n.get("Actual Rows", 0)) * max(1, int(n.get("Actual Loops", 1)))
                    for n in del_nodes
                )
                del_has_seq_scan = any(n.get("Node Type") == "Seq Scan" for n in del_nodes)

                # 3. EXPLAIN ANALYZE anchor chunk sync on one bounded chunk
                anc_plan_raw = await conn.fetchval(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {_ANCHOR_CHUNK_UPSERT_SQL}",
                    start_cursor,
                    safe_seq,
                    batch_size,
                    list(LIFECYCLE_IDENTITY_EVENT_TYPES),
                    list(SNAPSHOT_ANCHOR_EVENT_TYPES),
                    0,
                )
                anc_plan = json.loads(anc_plan_raw)[0]["Plan"]
                anc_nodes = _collect_plan_nodes_for_relation(anc_plan, "telemetry_events")
                assert anc_nodes
                anc_rows_touched = sum(
                    int(n.get("Actual Rows", 0)) * max(1, int(n.get("Actual Loops", 1)))
                    for n in anc_nodes
                )
                anc_has_seq_scan = any(n.get("Node Type") == "Seq Scan" for n in anc_nodes)
                raise _RollbackProbe()
        except _RollbackProbe:
            pass
        finally:
            await conn.close()

        return {
            "total_rows": total_rows,
            "cand_rows_touched": cand_rows_touched,
            "cand_has_seq_scan": cand_has_seq_scan,
            "del_rows_touched": del_rows_touched,
            "del_has_seq_scan": del_has_seq_scan,
            "anc_rows_touched": anc_rows_touched,
            "anc_has_seq_scan": anc_has_seq_scan,
        }

    class _RollbackProbe(Exception):
        pass

    small = asyncio.run(_measure_table("test_14d_explain_small", 400))
    large = asyncio.run(_measure_table("test_14d_explain_large", 4000))

    for stats in (small, large):
        assert stats["cand_has_seq_scan"] is False
        assert stats["del_has_seq_scan"] is False
        assert stats["anc_has_seq_scan"] is False
        assert stats["cand_rows_touched"] <= batch_size
        assert stats["del_rows_touched"] <= batch_size
        assert stats["anc_rows_touched"] <= batch_size
    assert large["cand_rows_touched"] == small["cand_rows_touched"] == batch_size
    assert large["anc_rows_touched"] == small["anc_rows_touched"] == batch_size


def test_14d_candidate_select_does_not_rescan_leading_exempt_rows(
    pg_cluster: str,
) -> None:
    """TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 AC 3: when oldest rows are exempt (episode, permanent, canonical, anchors), later batches resume from prune_cursor_seq and never rescan them."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.heartbeat_retention import (
        CANONICAL_FILL_AND_REJECTION_EVENT_TYPES,
        PERMANENT_TELEMETRY_EVENT_TYPES,
        _build_14d_window_candidate_sql,
    )

    db_dsn = asyncio.run(
        _create_migrated_db(pg_cluster, "test_14d_exempt_cursor", with_trade_journey=False)
    )
    now = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    old_ts = now - timedelta(days=30)
    young_ts = now - timedelta(days=5)
    cutoff_dt = now - timedelta(days=14)
    pad = "z" * 2200

    async def _seed_and_verify() -> None:
        conn = await asyncpg.connect(db_dsn)
        try:
            # 1,000 leading exempt rows (ingested_seq 1..1000):
            # - 350 episode rows (signal_generation carrying trade_episode_id)
            # - 350 permanent type rows (deploy_started)
            # - 150 canonical fills (paper_fill_simulated)
            # - 150 distinct pnl_snapshot anchor rows
            rows_to_insert: list[tuple[str, str, datetime, str]] = []
            for i in range(1, 351):
                rows_to_insert.append(
                    (
                        f"evt-ex-ep-{i}",
                        "signal_generation",
                        old_ts + timedelta(seconds=i),
                        json.dumps(
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": "rt-exempt",
                                "binding_id": "rb-exempt",
                                "metadata": {
                                    "tenant_id": "tenant-dev",
                                    "trade_episode_id": f"ep-{i}",
                                    "pad": pad,
                                },
                            }
                        ),
                    )
                )
            for i in range(1, 351):
                rows_to_insert.append(
                    (
                        f"evt-ex-perm-{i}",
                        "deploy_started",
                        old_ts + timedelta(seconds=400 + i),
                        json.dumps(
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": "rt-exempt",
                                "binding_id": "rb-exempt",
                                "metadata": {"tenant_id": "tenant-dev", "pad": pad},
                            }
                        ),
                    )
                )
            for i in range(1, 151):
                rows_to_insert.append(
                    (
                        f"evt-ex-fill-{i}",
                        "paper_fill_simulated",
                        old_ts + timedelta(seconds=800 + i),
                        json.dumps(
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": "rt-exempt",
                                "binding_id": "rb-exempt",
                                "metadata": {"tenant_id": "tenant-dev", "pad": pad},
                            }
                        ),
                    )
                )
            for i in range(1, 151):
                rows_to_insert.append(
                    (
                        f"evt-ex-pnl-anc-{i}",
                        "pnl_snapshot",
                        old_ts + timedelta(seconds=1000 + i),
                        json.dumps(
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": "rt-exempt",
                                "binding_id": "rb-exempt",
                                "pnl_as_of": (old_ts + timedelta(seconds=1000 + i))
                                .isoformat()
                                .replace("+00:00", "Z"),
                                "metrics": {"pnl": float(i), "portfolio_value": 100000.0 + i},
                                "metadata": {"tenant_id": "tenant-dev", "pad": pad},
                            }
                        ),
                    )
                )
            # 120 old prunable rows (ingested_seq 1001..1120)
            for i in range(1, 121):
                rows_to_insert.append(
                    (
                        f"evt-prunable-{i}",
                        "signal_generation",
                        old_ts + timedelta(seconds=2000 + i),
                        json.dumps(
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": "rt-exempt",
                                "binding_id": "rb-exempt",
                                "metadata": {"tenant_id": "tenant-dev", "pad": pad},
                            }
                        ),
                    )
                )
            # 20 young (<14d) rows (ingested_seq 1121..1140)
            for i in range(1, 21):
                rows_to_insert.append(
                    (
                        f"evt-young-{i}",
                        "signal_generation",
                        young_ts + timedelta(seconds=i),
                        json.dumps(
                            {
                                "tenant_id": "tenant-dev",
                                "runtime_id": "rt-exempt",
                                "binding_id": "rb-exempt",
                                "metadata": {"tenant_id": "tenant-dev", "pad": pad},
                            }
                        ),
                    )
                )

            await conn.executemany(
                "INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload) VALUES ($1, $2, $3, $4::jsonb)",
                rows_to_insert,
            )
            await conn.execute("ANALYZE public.telemetry_events")

            # Pass 1: batch_size=50, max_batches=21 scans the 1,000 exempt rows (20 windows of 50)
            # and deletes the first 50 prunable rows (window 21), advancing prune_cursor_seq to 1050.
            pass1 = await run_heartbeat_retention(
                db_dsn,
                now=now,
                batch_size=50,
                max_batches=21,
                anchor_chunk_size=500,
            )
            assert pass1.status == "ok"
            assert pass1.telemetry_events_rows_deleted == 50
            assert pass1.phases["telemetry_events_14d"]["prune_cursor_seq"] == 1050

            # Verify via EXPLAIN ANALYZE that the next batch starts at cursor=1050 and touches <= 50 rows
            safe_seq = int(await conn.fetchval("SELECT MAX(ingested_seq) FROM public.telemetry_events"))
            plan_raw = await conn.fetchval(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {_build_14d_window_candidate_sql()}",
                cutoff_dt,
                safe_seq,
                [],
                list(PERMANENT_TELEMETRY_EVENT_TYPES),
                list(CANONICAL_FILL_AND_REJECTION_EVENT_TYPES),
                1050,
                50,
                50,
            )
            plan = json.loads(plan_raw)[0]["Plan"]
            te_nodes = _collect_plan_nodes_for_relation(plan, "telemetry_events")
            assert te_nodes
            assert all(n.get("Node Type") != "Seq Scan" for n in te_nodes)
            touched = sum(
                int(n.get("Actual Rows", 0)) * max(1, int(n.get("Actual Loops", 1)))
                for n in te_nodes
            )
            assert touched == 50

            # Pass 2: finishes the remaining 70 prunable rows in <= 3 windows (NEVER rescanning 1..1000)
            pass2 = await run_heartbeat_retention(
                db_dsn,
                now=now,
                batch_size=50,
                max_batches=5,
                anchor_chunk_size=500,
            )
            assert pass2.status == "ok"
            assert pass2.telemetry_events_rows_deleted == 70
            assert pass2.phases["telemetry_events_14d"]["prune_windows_scanned"] <= 3
            # Cursor wraps to first_young_seq - 1 (1120), NOT back to 0!
            assert pass2.phases["telemetry_events_14d"]["prune_cursor_seq"] == 1120

            # Pass 3 (steady state): scans only 1 window (the 20 young rows), never touches 1..1000
            pass3 = await run_heartbeat_retention(
                db_dsn,
                now=now,
                batch_size=50,
                max_batches=5,
                anchor_chunk_size=500,
            )
            assert pass3.status == "ok"
            assert pass3.telemetry_events_rows_deleted == 0
            assert pass3.phases["telemetry_events_14d"]["prune_windows_scanned"] == 1
            assert pass3.phases["telemetry_events_14d"]["prune_cursor_seq"] == 1120

            # Pass 4 (+20 days later): the 20 young rows (except the newest_per_binding anchor) now expire and are deleted!
            pass4 = await run_heartbeat_retention(
                db_dsn,
                now=now + timedelta(days=20),
                batch_size=50,
                max_batches=5,
                anchor_chunk_size=500,
            )
            assert pass4.status == "ok"
            assert pass4.telemetry_events_rows_deleted == 19
            # All 1,000 leading exempt rows + 1 newest anchor remain intact
            remaining_count = int(await conn.fetchval("SELECT COUNT(*) FROM public.telemetry_events"))
            assert remaining_count == 1001
        finally:
            await conn.close()

    asyncio.run(_seed_and_verify())


def test_heartbeat_retention_job_reports_14d_phase_failure_independently(
    pg_cluster: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 AC 5: a failure in the 14-day phase is visible on its own while heartbeat, infrastructure_health, and state_snapshot report their own success and existing stats keys keep their names and meaning."""
    import services.telemetry.heartbeat_retention as hr_mod

    db_dsn = asyncio.run(
        _create_migrated_db(pg_cluster, "test_14d_phase_stats", with_trade_journey=False)
    )
    now = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    old_20d = now - timedelta(days=20)
    write_fn = build_postgres_write_fn(db_dsn)

    seed_events: list[dict[str, Any]] = [
        # Old heartbeats (>3d)
        _build_hosted_event("heartbeat", runtime_id="rt-p1", created_at=old_20d, event_id="evt-ph-hb-1"),
        _build_hosted_event("heartbeat", runtime_id="rt-p1", created_at=old_20d + timedelta(seconds=10), event_id="evt-ph-hb-2"),
        # Old infrastructure_health (>7d)
        _build_hosted_event("infrastructure_health", runtime_id="rt-p1", created_at=old_20d, event_id="evt-ph-ih-1"),
        # Old runtime_state_snapshot (>3d): oldest + middle (deletable) + newest
        _build_hosted_event("runtime_state_snapshot", runtime_id="rt-p1", created_at=old_20d, event_id="evt-ph-ss-0"),
        _build_hosted_event("runtime_state_snapshot", runtime_id="rt-p1", created_at=old_20d + timedelta(minutes=1), event_id="evt-ph-ss-1"),
        _build_hosted_event("runtime_state_snapshot", runtime_id="rt-p1", created_at=old_20d + timedelta(minutes=2), event_id="evt-ph-ss-2"),
        # Old non-dedicated rows (>14d): oldest + prunable middle + newest
        _build_hosted_event("deploy_started", runtime_id="rt-p1", created_at=old_20d, event_id="evt-ph-dep-0"),
        _build_hosted_event("signal_generation", runtime_id="rt-p1", created_at=old_20d + timedelta(minutes=1), event_id="evt-ph-sig-del-1"),
        _build_hosted_event("signal_generation", runtime_id="rt-p1", created_at=old_20d + timedelta(minutes=2), event_id="evt-ph-sig-del-2"),
        _build_hosted_event("signal_generation", runtime_id="rt-p1", created_at=now - timedelta(hours=1), event_id="evt-ph-sig-recent"),
    ]
    assert asyncio.run(write_fn(seed_events)).success

    async def _run_scenario() -> None:
        job = HeartbeatRetentionJob(
            db_dsn,
            retention_days=3,
            infra_health_retention_days=7,
            state_snapshot_retention_days=3,
            telemetry_events_retention_days=14,
            batch_size=50,
            max_batches_per_run=5,
            statement_timeout_ms=15000,
            enabled=True,
        )

        # Simulate a statement-timeout failure inside ONLY the 14-day phase
        async def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("canceling statement due to statement timeout")

        monkeypatch.setattr(hr_mod, "sync_protected_telemetry_anchors", _boom)

        res_fail = await job.run_once(now=now)
        assert res_fail.status == "partial_error"
        assert res_fail.heartbeat_rows_deleted == 2
        assert res_fail.infra_health_rows_deleted == 1
        assert res_fail.state_snapshot_rows_deleted == 1
        assert res_fail.telemetry_events_rows_deleted == 0

        stats_after_fail = job.stats()
        # Existing top-level stats keys keep their names and meaning
        for required_key in (
            "enabled",
            "running",
            "retention_days",
            "infra_health_retention_days",
            "state_snapshot_retention_days",
            "telemetry_events_retention_days",
            "batch_size",
            "max_batches_per_run",
            "interval_seconds",
            "statement_timeout_ms",
            "runs_completed",
            "runs_failed",
            "total_rows_deleted",
            "total_heartbeat_rows_deleted",
            "total_infra_health_rows_deleted",
            "total_state_snapshot_rows_deleted",
            "total_telemetry_events_rows_deleted",
            "total_hours_summarized",
            "last_run_at",
            "last_result",
            "last_error",
            "blocking_reader",
            "phases",
        ):
            assert required_key in stats_after_fail

        assert stats_after_fail["runs_failed"] == 1
        assert stats_after_fail["runs_completed"] == 0
        assert stats_after_fail["total_heartbeat_rows_deleted"] == 2
        assert stats_after_fail["total_infra_health_rows_deleted"] == 1
        assert stats_after_fail["total_state_snapshot_rows_deleted"] == 1
        assert stats_after_fail["total_telemetry_events_rows_deleted"] == 0
        assert "statement timeout" in str(stats_after_fail["last_error"])

        # Per-phase visibility: first 3 phases succeeded while 14d phase clearly reports failure
        p = stats_after_fail["phases"]
        assert p["heartbeat"]["last_status"] == "ok"
        assert p["heartbeat"]["last_rows_deleted"] == 2
        assert p["heartbeat"]["last_success_at"] is not None
        assert p["heartbeat"]["last_error"] is None
        assert p["infrastructure_health"]["last_status"] == "ok"
        assert p["infrastructure_health"]["last_rows_deleted"] == 1
        assert p["infrastructure_health"]["last_error"] is None
        assert p["state_snapshot"]["last_status"] == "ok"
        assert p["state_snapshot"]["last_rows_deleted"] == 1
        assert p["state_snapshot"]["last_error"] is None

        assert p["telemetry_events_14d"]["last_status"] == "error"
        assert p["telemetry_events_14d"]["runs_failed"] == 1
        assert p["telemetry_events_14d"]["runs_succeeded"] == 0
        assert p["telemetry_events_14d"]["last_success_at"] is None
        assert p["telemetry_events_14d"]["last_rows_deleted"] == 0
        assert "statement timeout" in str(p["telemetry_events_14d"]["last_error"])

        # Restore normal 14-day anchor sync and run a second pass: 14-day phase recovers and clears its error
        monkeypatch.undo()
        res_ok = await job.run_once(now=now)
        assert res_ok.status == "ok"
        assert res_ok.telemetry_events_rows_deleted == 2

        stats_after_ok = job.stats()
        assert stats_after_ok["runs_completed"] == 1
        assert stats_after_ok["runs_failed"] == 1
        assert stats_after_ok["last_error"] is None
        assert stats_after_ok["total_telemetry_events_rows_deleted"] == 2
        p_ok = stats_after_ok["phases"]["telemetry_events_14d"]
        assert p_ok["last_status"] == "ok"
        assert p_ok["runs_succeeded"] == 1
        assert p_ok["runs_failed"] == 1
        assert p_ok["last_success_at"] is not None
        assert p_ok["last_error"] is None
        assert p_ok["last_rows_deleted"] == 2
        assert p_ok["total_rows_deleted"] == 2

    asyncio.run(_run_scenario())


def test_14d_anchor_checkpoint_is_transaction_safe_under_late_commit(
    pg_cluster: str,
) -> None:
    """TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 AC 1: anchor_checkpoint_seq must never advance past a lower-sequence uncommitted writer regardless of row age (no ingested_at age heuristic)."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.heartbeat_retention import (
        resolve_protected_telemetry_anchor_event_ids,
        run_heartbeat_retention_on_connection,
        sync_protected_telemetry_anchors,
    )

    now = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    old_ts = now - timedelta(days=30)
    stale_ingested_at = now - timedelta(seconds=120)

    async def _run_scenario(db_name: str, *, pre_sync_base: bool) -> None:
        db_dsn = await _create_migrated_db(pg_cluster, db_name, with_trade_journey=False)
        conn = await asyncpg.connect(db_dsn)
        writer_conn = await asyncpg.connect(db_dsn)
        try:
            base_ev = _build_hosted_event(
                "signal_generation",
                runtime_id="rt-late-1",
                created_at=old_ts,
                event_id="evt-late-base",
            )
            await conn.execute(
                """
                INSERT INTO public.telemetry_events (event_id, event_type, created_at, ingested_at, payload)
                VALUES ($1, $2, $3, $4, $5::jsonb)
                """,
                base_ev["event_id"],
                base_ev["event_type"],
                old_ts,
                stale_ingested_at,
                json.dumps(base_ev),
            )
            if pre_sync_base:
                pre_sync = await sync_protected_telemetry_anchors(conn, chunk_size=10)
                assert pre_sync["complete"] is True
                assert pre_sync["settled"] is True
                assert pre_sync["anchor_checkpoint_seq"] == 1
                expected_held_checkpoint = 1
            else:
                expected_held_checkpoint = 0

            # Start an uncommitted transaction inserting a lower-sequence unique pnl_snapshot
            # with ingested_at older than 60s (would have bypassed the old age heuristic).
            late_pnl_ev = _build_hosted_event(
                "pnl_snapshot",
                runtime_id="rt-late-1",
                created_at=old_ts + timedelta(minutes=1),
                event_id="evt-late-pnl",
                metrics={"pnl": 42.5, "portfolio_value": 100042.5},
                pnl_as_of=(old_ts + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
            )
            writer_tx = writer_conn.transaction()
            await writer_tx.start()
            late_seq = int(
                await writer_conn.fetchval(
                    """
                    INSERT INTO public.telemetry_events (event_id, event_type, created_at, ingested_at, payload)
                    VALUES ($1, $2, $3, $4, $5::jsonb)
                    RETURNING ingested_seq
                    """,
                    late_pnl_ev["event_id"],
                    late_pnl_ev["event_type"],
                    old_ts + timedelta(minutes=1),
                    stale_ingested_at,
                    json.dumps(late_pnl_ev),
                )
            )
            assert late_seq == 2

            # Commit a higher-sequence row with ingested_at also older than 60s.
            later_ev = _build_hosted_event(
                "signal_generation",
                runtime_id="rt-late-1",
                created_at=old_ts + timedelta(minutes=2),
                event_id="evt-late-later-visible",
            )
            later_seq = int(
                await conn.fetchval(
                    """
                    INSERT INTO public.telemetry_events (event_id, event_type, created_at, ingested_at, payload)
                    VALUES ($1, $2, $3, $4, $5::jsonb)
                    RETURNING ingested_seq
                    """,
                    later_ev["event_id"],
                    later_ev["event_type"],
                    old_ts + timedelta(minutes=2),
                    stale_ingested_at,
                    json.dumps(later_ev),
                )
            )
            assert later_seq == 3

            # While writer_tx is still uncommitted, sync must NOT advance anchor_checkpoint_seq to 3.
            mid_sync = await sync_protected_telemetry_anchors(
                conn,
                chunk_size=10,
                writer_fence_lock_timeout_ms=50,
            )
            assert mid_sync["settled"] is False
            assert mid_sync["anchor_checkpoint_seq"] == expected_held_checkpoint
            if not pre_sync_base:
                assert mid_sync["complete"] is False

            # resolve_protected_telemetry_anchor_event_ids matches visible reference without advancing checkpoint.
            mid_ref = await _reference_protected_telemetry_anchor_event_ids(conn)
            mid_resolved = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=10)
            assert mid_ref == {"evt-late-base", "evt-late-later-visible"}
            assert mid_resolved == mid_ref
            persisted_ckpt = int(
                await conn.fetchval(
                    "SELECT anchor_checkpoint_seq FROM public.telemetry_retention_14d_state WHERE state_id = 'default'"
                )
            )
            assert persisted_ckpt == expected_held_checkpoint

            # Running retention while writer_tx is uncommitted must not delete rows or advance past the hole.
            mid_ret = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=10,
                max_batches=5,
                anchor_chunk_size=10,
            )
            assert mid_ret.status == "ok"
            assert mid_ret.telemetry_events_rows_deleted == 0
            assert mid_ret.phases["telemetry_events_14d"]["anchor_checkpoint_seq"] == expected_held_checkpoint
            assert mid_ret.phases["telemetry_events_14d"]["prune_cursor_seq"] <= expected_held_checkpoint

            # Now commit the lower-sequence pnl_snapshot row.
            await writer_tx.commit()

            # Next resolve & retention pass must pick up seq=2 and protect the unique pnl observation.
            final_ref = await _reference_protected_telemetry_anchor_event_ids(conn)
            final_resolved = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=10)
            assert final_ref == {"evt-late-base", "evt-late-pnl", "evt-late-later-visible"}
            assert final_resolved == final_ref
            persisted_ckpt_after = int(
                await conn.fetchval(
                    "SELECT anchor_checkpoint_seq FROM public.telemetry_retention_14d_state WHERE state_id = 'default'"
                )
            )
            assert persisted_ckpt_after == 3

            post_ret = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=10,
                max_batches=5,
                anchor_chunk_size=10,
            )
            assert post_ret.status == "ok"
            remaining_ids = {
                str(r["event_id"])
                for r in await conn.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert "evt-late-pnl" in remaining_ids
            assert remaining_ids == {"evt-late-base", "evt-late-pnl", "evt-late-later-visible"}
        finally:
            await writer_conn.close()
            await conn.close()

    asyncio.run(_run_scenario("test_14d_late_commit_presynced", pre_sync_base=True))
    asyncio.run(_run_scenario("test_14d_late_commit_cold", pre_sync_base=False))


def test_14d_anchor_integrity_detects_truncated_missing_and_partially_lost_anchors(
    pg_cluster: str,
) -> None:
    """TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 AC 1: truncated, dropped, partially deleted, or altered anchor state is detected and rebuilt before pruning without manually resetting checkpoint."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.heartbeat_retention import (
        _verify_stored_anchors_integrity,
        resolve_protected_telemetry_anchor_event_ids,
        run_heartbeat_retention_on_connection,
        sync_protected_telemetry_anchors,
    )

    now = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    old_ts = now - timedelta(days=30)

    async def _seed_ten_signals(conn: Any, prefix: str) -> None:
        await conn.execute("TRUNCATE public.telemetry_events RESTART IDENTITY")
        await conn.execute("DELETE FROM public.telemetry_retention_14d_anchors")
        await conn.execute(
            """
            UPDATE public.telemetry_retention_14d_state
            SET anchor_checkpoint_seq     = 0,
                anchor_min_source_seq     = 0,
                anchor_ready              = FALSE,
                anchor_row_count          = 0,
                anchor_digest_lo          = 0,
                anchor_digest_hi          = 0,
                prune_cursor_seq          = 0,
                prune_first_young_seq     = NULL,
                pending_recheck_event_ids = ARRAY[]::text[]
            WHERE state_id = 'default'
            """
        )
        rows = []
        for i in range(1, 11):
            ev = _build_hosted_event(
                "signal_generation",
                runtime_id="rt-trunc-2",
                created_at=old_ts + timedelta(minutes=i),
                event_id=f"{prefix}-e{i}",
            )
            rows.append((ev["event_id"], ev["event_type"], old_ts + timedelta(minutes=i), json.dumps(ev)))
        await conn.executemany(
            "INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload) VALUES ($1, $2, $3, $4::jsonb)",
            rows,
        )

    async def _verify_all_recovery_modes() -> None:
        db_dsn = await _create_migrated_db(pg_cluster, "test_14d_anchor_integrity", with_trade_journey=False)
        conn = await asyncpg.connect(db_dsn)
        try:
            # Initialize schema once
            await sync_protected_telemetry_anchors(conn, chunk_size=10)

            # 1. TRUNCATE only telemetry_retention_14d_anchors while keeping state intact:
            #    resolve must rebuild (never return empty) and retention must NOT delete e1/e10.
            await _seed_ten_signals(conn, "trunc")
            # Multi-chunk build (chunk_size=3 forces ON CONFLICT DO UPDATE across chunks)
            # followed by a verification sync must keep rebuilt=False (proving incremental
            # 128-bit XOR digest matches stored rows without false rebuilds).
            first_sync = await sync_protected_telemetry_anchors(conn, chunk_size=3)
            assert first_sync["complete"] is True
            verify_sync = await sync_protected_telemetry_anchors(conn, chunk_size=3)
            assert verify_sync["complete"] is True
            assert verify_sync["rebuilt"] is False
            assert await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=3) == {
                "trunc-e1",
                "trunc-e10",
            }
            await conn.execute("TRUNCATE public.telemetry_retention_14d_anchors")
            # Do NOT touch telemetry_retention_14d_state!
            trunc_sync = await sync_protected_telemetry_anchors(conn, chunk_size=5)
            assert trunc_sync["rebuilt"] is True
            assert trunc_sync["complete"] is True
            resolved_after_trunc = await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=5)
            assert resolved_after_trunc == {"trunc-e1", "trunc-e10"}

            # Truncate again and verify incomplete bounded rebuild performs ZERO deletions!
            await conn.execute("TRUNCATE public.telemetry_retention_14d_anchors")
            partial_ret = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=10,
                max_batches=1,
                anchor_chunk_size=3,
            )
            assert partial_ret.status == "ok"
            assert partial_ret.phases["telemetry_events_14d"]["anchor_sync_complete"] is False
            assert partial_ret.telemetry_events_rows_deleted == 0
            assert int(await conn.fetchval("SELECT COUNT(*) FROM public.telemetry_events")) == 10

            # Now truncate again and run a full retention pass without resetting checkpoint:
            # must rebuild anchors before pruning and preserve e1 & e10.
            await conn.execute("TRUNCATE public.telemetry_retention_14d_anchors")
            ret_after_trunc = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=10,
                max_batches=5,
                anchor_chunk_size=5,
            )
            assert ret_after_trunc.status == "ok"
            assert ret_after_trunc.telemetry_events_rows_deleted == 8
            remaining_trunc = {
                str(r["event_id"])
                for r in await conn.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_trunc == {"trunc-e1", "trunc-e10"}

            # 2. Partial loss: delete only oldest_per_binding while keeping newest_per_binding and state.
            await _seed_ten_signals(conn, "part")
            assert await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=10) == {
                "part-e1",
                "part-e10",
            }
            await conn.execute(
                "DELETE FROM public.telemetry_retention_14d_anchors WHERE rule_name = 'oldest_per_binding'"
            )
            ret_after_part = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=10,
                max_batches=5,
                anchor_chunk_size=5,
            )
            assert ret_after_part.status == "ok"
            assert ret_after_part.telemetry_events_rows_deleted == 8
            remaining_part = {
                str(r["event_id"])
                for r in await conn.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_part == {"part-e1", "part-e10"}

            # 3. In-place corruption (same row count, surviving event_id exists in telemetry_events):
            #    128-bit XOR digest must detect it and rebuild before pruning.
            await _seed_ten_signals(conn, "corrupt")
            assert await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=10) == {
                "corrupt-e1",
                "corrupt-e10",
            }
            await conn.execute(
                """
                UPDATE public.telemetry_retention_14d_anchors
                SET event_id = 'corrupt-e5'
                WHERE rule_name = 'oldest_per_binding'
                """
            )
            ret_after_corrupt = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=10,
                max_batches=5,
                anchor_chunk_size=5,
            )
            assert ret_after_corrupt.status == "ok"
            assert ret_after_corrupt.telemetry_events_rows_deleted == 8
            remaining_corrupt = {
                str(r["event_id"])
                for r in await conn.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_corrupt == {"corrupt-e1", "corrupt-e10"}

            # 4. Missing table: DROP telemetry_retention_14d_anchors while keeping state.
            await _seed_ten_signals(conn, "dropped")
            assert await resolve_protected_telemetry_anchor_event_ids(conn, chunk_size=10) == {
                "dropped-e1",
                "dropped-e10",
            }
            await conn.execute("DROP TABLE public.telemetry_retention_14d_anchors")
            ret_after_drop = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=10,
                max_batches=5,
                anchor_chunk_size=5,
            )
            assert ret_after_drop.status == "ok"
            assert ret_after_drop.telemetry_events_rows_deleted == 8
            remaining_drop = {
                str(r["event_id"])
                for r in await conn.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_drop == {"dropped-e1", "dropped-e10"}

            # A valid digest alone cannot prove the source still exists. With one
            # row per page the oldest winner is on the last nonempty page, followed by
            # an empty page when the set is intact.
            await _seed_ten_signals(conn, "source")
            await sync_protected_telemetry_anchors(conn, chunk_size=5)
            expected = dict(await conn.fetchrow("""
                SELECT anchor_row_count AS expected_row_count,
                       anchor_digest_lo AS expected_digest_lo,
                       anchor_digest_hi AS expected_digest_hi
                FROM public.telemetry_retention_14d_state WHERE state_id = 'default'
            """))
            # Newest and newest-lifecycle share an event but count as two rows.
            assert expected["expected_row_count"] == 3
            assert await conn.fetchval("""
                SELECT event_id FROM public.telemetry_retention_14d_anchors
                ORDER BY key_hash DESC, collision_slot DESC LIMIT 1
            """) == "source-e1"
            assert await _verify_stored_anchors_integrity(conn, chunk_size=1, **expected)
            for field in expected:
                changed = {**expected, field: expected[field] ^ 1}
                assert not await _verify_stored_anchors_integrity(conn, chunk_size=1, **changed)
                missing = {**expected, field: None}
                assert not await _verify_stored_anchors_integrity(conn, chunk_size=1, **missing)
            await conn.execute("DELETE FROM public.telemetry_events WHERE event_id = 'source-e1'")
            assert not await _verify_stored_anchors_integrity(conn, chunk_size=1, **expected)
            partial = await run_heartbeat_retention_on_connection(
                conn, now=now, batch_size=10, max_batches=1, anchor_chunk_size=3,
            )
            assert partial.status == "ok"
            assert partial.phases["telemetry_events_14d"]["anchor_sync_complete"] is False
            assert partial.telemetry_events_rows_deleted == 0
            assert await conn.fetchval("SELECT COUNT(*) FROM public.telemetry_events") == 9
        finally:
            await conn.close()

    asyncio.run(_verify_all_recovery_modes())


def test_14d_recheck_and_window_deletion_share_single_max_batches_budget(
    pg_cluster: str,
) -> None:
    """TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 AC 6: recheck deletion and normal window deletion share one max_batches budget (default cap 20x5000)."""
    import asyncpg  # type: ignore[import]
    from services.telemetry.heartbeat_retention import (
        DEFAULT_BATCH_SIZE,
        DEFAULT_MAX_BATCHES_PER_RUN,
        run_heartbeat_retention_on_connection,
        sync_protected_telemetry_anchors,
    )

    assert DEFAULT_BATCH_SIZE == 5000
    assert DEFAULT_MAX_BATCHES_PER_RUN == 20

    now = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    old_ts = now - timedelta(days=30)

    async def _seed_and_position(
        conn: Any,
        *,
        prefix: str,
        cursor_seq: int,
        pending_ids: list[str],
    ) -> None:
        await conn.execute("TRUNCATE public.telemetry_events RESTART IDENTITY")
        await sync_protected_telemetry_anchors(conn, chunk_size=20)
        rows = []
        for i in range(1, 11):
            ev = _build_hosted_event(
                "signal_generation",
                runtime_id="rt-budget-1",
                created_at=old_ts + timedelta(minutes=i),
                event_id=f"{prefix}-e{i}",
            )
            rows.append((ev["event_id"], ev["event_type"], old_ts + timedelta(minutes=i), json.dumps(ev)))
        await conn.executemany(
            "INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload) VALUES ($1, $2, $3, $4::jsonb)",
            rows,
        )
        sync_res = await sync_protected_telemetry_anchors(conn, chunk_size=20)
        assert sync_res["complete"] is True
        await conn.execute(
            """
            UPDATE public.telemetry_retention_14d_state
            SET prune_cursor_seq          = $1,
                prune_first_young_seq     = NULL,
                pending_recheck_event_ids = $2::text[]
            WHERE state_id = 'default'
            """,
            cursor_seq,
            pending_ids,
        )

    async def _verify_shared_budget() -> None:
        db_dsn = await _create_migrated_db(pg_cluster, "test_14d_shared_budget", with_trade_journey=False)
        conn = await asyncpg.connect(db_dsn)
        try:
            # 1. Exact reproducer from review: batch_size=2, max_batches=1, cursor=5, pending=[e2]
            #    on 10 old rows must execute at most 1 batch (recheck only) and delete <= 2 rows.
            await _seed_and_position(conn, prefix="b1", cursor_seq=5, pending_ids=["b1-e2"])
            res1 = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=2,
                max_batches=1,
                anchor_chunk_size=20,
            )
            assert res1.status == "ok"
            assert res1.telemetry_events_rows_deleted == 1
            assert res1.telemetry_events_rows_deleted <= 2 * 1
            p1 = res1.phases["telemetry_events_14d"]
            assert p1["batches_executed"] == 1
            assert p1["recheck_batches_executed"] == 1
            assert p1["prune_windows_scanned"] == 0
            assert p1["prune_cursor_seq"] == 5

            # Next pass with max_batches=1 now has empty pending_recheck and runs 1 normal window (e6, e7).
            res1_next = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=2,
                max_batches=1,
                anchor_chunk_size=20,
            )
            assert res1_next.status == "ok"
            assert res1_next.telemetry_events_rows_deleted == 2
            p1_next = res1_next.phases["telemetry_events_14d"]
            assert p1_next["recheck_batches_executed"] == 0
            assert p1_next["prune_windows_scanned"] == 1
            assert p1_next["batches_executed"] == 1
            assert p1_next["prune_cursor_seq"] == 7

            # 2. Combined work within max_batches=2, batch_size=2, cursor=5, pending=[e2]:
            #    1 recheck batch (e2) + 1 normal window batch (e6, e7) = 3 rows in 2 batches (<= 4 rows, <= 2 batches).
            await _seed_and_position(conn, prefix="b2", cursor_seq=5, pending_ids=["b2-e2"])
            res2 = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=2,
                max_batches=2,
                anchor_chunk_size=20,
            )
            assert res2.status == "ok"
            assert res2.telemetry_events_rows_deleted == 3
            assert res2.telemetry_events_rows_deleted <= 2 * 2
            p2 = res2.phases["telemetry_events_14d"]
            assert p2["recheck_batches_executed"] == 1
            assert p2["prune_windows_scanned"] == 1
            assert p2["recheck_batches_executed"] + p2["prune_windows_scanned"] == 2
            assert p2["batches_executed"] == 2
            assert p2["prune_cursor_seq"] == 7

            # 3. Multi-batch recheck capped by max_batches=2, batch_size=2 with 5 pending IDs:
            #    drains 4 IDs in 2 recheck batches, leaves 1 ID pending, and scans 0 normal windows.
            await _seed_and_position(
                conn,
                prefix="b3",
                cursor_seq=7,
                pending_ids=["b3-e2", "b3-e3", "b3-e4", "b3-e5", "b3-e6"],
            )
            res3 = await run_heartbeat_retention_on_connection(
                conn,
                now=now,
                batch_size=2,
                max_batches=2,
                anchor_chunk_size=20,
            )
            assert res3.status == "ok"
            assert res3.telemetry_events_rows_deleted == 4
            p3 = res3.phases["telemetry_events_14d"]
            assert p3["recheck_batches_executed"] == 2
            assert p3["prune_windows_scanned"] == 0
            assert p3["batches_executed"] == 2
            leftover_pending = list(
                await conn.fetchval(
                    "SELECT pending_recheck_event_ids FROM public.telemetry_retention_14d_state WHERE state_id = 'default'"
                )
            )
            assert leftover_pending == ["b3-e6"]
        finally:
            await conn.close()

    asyncio.run(_verify_shared_budget())


def test_14d_concurrent_sync_reset_and_prune_preserve_protected_rows(
    pg_cluster: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 AC 1 & AC 7: deterministic two-connection regressions proving stale verification cannot falsely wipe anchors and both recheck (4b), normal prune (4c), and resolve callers revalidate anchor readiness/epoch/checkpoint."""
    import asyncpg  # type: ignore[import]
    import services.telemetry.heartbeat_retention as hr_mod
    from services.telemetry.heartbeat_retention import (
        resolve_protected_telemetry_anchor_event_ids,
        run_heartbeat_retention_on_connection,
        sync_protected_telemetry_anchors,
    )

    now = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    old_ts = now - timedelta(days=30)

    async def _seed_five_row_fixture(conn: Any, prefix: str, *, include_e5: bool) -> list[str]:
        await conn.execute("TRUNCATE public.telemetry_events RESTART IDENTITY")
        await sync_protected_telemetry_anchors(conn, chunk_size=10)
        events = [
            _build_hosted_event(
                "signal_generation",
                runtime_id="rt-conc-1",
                created_at=old_ts + timedelta(minutes=1),
                event_id=f"{prefix}-e1",
            ),
            _build_hosted_event(
                "signal_generation",
                runtime_id="rt-conc-1",
                created_at=old_ts + timedelta(minutes=2),
                event_id=f"{prefix}-e2",
            ),
            _build_hosted_event(
                "pnl_snapshot",
                runtime_id="rt-conc-1",
                created_at=old_ts + timedelta(minutes=3),
                event_id=f"{prefix}-e3",
                metrics={"pnl": 123.45, "portfolio_value": 100123.45},
                pnl_as_of=(old_ts + timedelta(minutes=3)).isoformat().replace("+00:00", "Z"),
            ),
            _build_hosted_event(
                "signal_generation",
                runtime_id="rt-conc-1",
                created_at=old_ts + timedelta(minutes=4),
                event_id=f"{prefix}-e4",
            ),
        ]
        if include_e5:
            events.append(
                _build_hosted_event(
                    "signal_generation",
                    runtime_id="rt-conc-1",
                    created_at=old_ts + timedelta(minutes=5),
                    event_id=f"{prefix}-e5",
                )
            )
        await conn.executemany(
            "INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload) VALUES ($1, $2, $3, $4::jsonb)",
            [
                (ev["event_id"], ev["event_type"], datetime.fromisoformat(ev["created_at"].replace("Z", "+00:00")), json.dumps(ev))
                for ev in events
            ],
        )
        return [ev["event_id"] for ev in events]

    class _PreQueryHookConn:
        """Transparent asyncpg connection wrapper that runs an async hook before matching fetchrow queries."""

        def __init__(self, inner: Any, *, predicate: Any, hook: Any) -> None:
            self._inner = inner
            self._predicate = predicate
            self._hook = hook
            self._triggered = False

        async def fetchrow(self, query: str, *args: Any, **kwargs: Any) -> Any:
            if not self._triggered and self._predicate(query):
                self._triggered = True
                await self._hook()
            return await self._inner.fetchrow(query, *args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    async def _run_all_concurrency_scenarios() -> None:
        db_dsn = await _create_migrated_db(
            pg_cluster, "test_14d_concurrency_reg", with_trade_journey=False
        )
        conn_a = await asyncpg.connect(db_dsn)
        conn_b = await asyncpg.connect(db_dsn)
        try:
            # ------------------------------------------------------------------
            # Scenario 1: Exact review reproducer — sync A reads checkpoint=4
            # and pauses before verification; retention B syncs e5 to
            # checkpoint=5 (complete=True) and pauses before phase 4b; A resumes
            # with bounded chunk_size=1, max_chunks=1; B resumes into phase 4b/4c.
            # A must detect generation change (no false rebuild) and B must keep
            # all protected rows {e1, e3, e5}.
            # ------------------------------------------------------------------
            await _seed_five_row_fixture(conn_a, "s1", include_e5=False)
            pre_sync = await sync_protected_telemetry_anchors(conn_a, chunk_size=10)
            assert pre_sync["complete"] is True
            assert pre_sync["anchor_checkpoint_seq"] == 4

            e5 = _build_hosted_event(
                "signal_generation",
                runtime_id="rt-conc-1",
                created_at=old_ts + timedelta(minutes=5),
                event_id="s1-e5",
            )
            await conn_a.execute(
                "INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload) VALUES ($1, $2, $3, $4::jsonb)",
                e5["event_id"],
                e5["event_type"],
                old_ts + timedelta(minutes=5),
                json.dumps(e5),
            )
            ref_s1 = await _reference_protected_telemetry_anchor_event_ids(conn_a)
            assert ref_s1 == {"s1-e1", "s1-e3", "s1-e5"}

            orig_verify = hr_mod._verify_stored_anchors_integrity
            orig_resolve_protected = hr_mod.resolve_protected_telemetry_event_ids

            a_paused_before_verify = asyncio.Event()
            b_paused_before_4b = asyncio.Event()
            a_finished = asyncio.Event()
            a_verify_calls = 0

            async def _wrapped_verify(conn: Any, *args: Any, **kwargs: Any) -> bool:
                nonlocal a_verify_calls
                if conn is conn_a:
                    a_verify_calls += 1
                    if a_verify_calls == 1:
                        a_paused_before_verify.set()
                        await asyncio.wait_for(b_paused_before_4b.wait(), timeout=10.0)
                return await orig_verify(conn, *args, **kwargs)

            b_resolve_hits = 0

            async def _wrapped_resolve_protected(conn: Any, *args: Any, **kwargs: Any) -> set[str]:
                nonlocal b_resolve_hits
                res = await orig_resolve_protected(conn, *args, **kwargs)
                if conn is conn_b:
                    b_resolve_hits += 1
                    # Phase 4 calls resolve_protected_telemetry_event_ids right after 4a sync completes.
                    if b_resolve_hits == 1:
                        b_paused_before_4b.set()
                        await asyncio.wait_for(a_finished.wait(), timeout=10.0)
                return res

            with monkeypatch.context() as mp:
                mp.setattr(hr_mod, "_verify_stored_anchors_integrity", _wrapped_verify)
                mp.setattr(hr_mod, "resolve_protected_telemetry_event_ids", _wrapped_resolve_protected)

                async def _task_a() -> dict[str, Any]:
                    try:
                        return await sync_protected_telemetry_anchors(
                            conn_a,
                            chunk_size=1,
                            max_chunks=1,
                        )
                    finally:
                        a_finished.set()

                task_a = asyncio.create_task(_task_a())
                await asyncio.wait_for(a_paused_before_verify.wait(), timeout=10.0)

                task_b = asyncio.create_task(
                    run_heartbeat_retention_on_connection(
                        conn_b,
                        now=now,
                        batch_size=5,
                        max_batches=5,
                        anchor_chunk_size=5,
                    )
                )
                res_a, res_b = await asyncio.wait_for(
                    asyncio.gather(task_a, task_b), timeout=15.0
                )

            assert a_verify_calls == 2, f"Expected stale verify + generation-refreshed retry, got {a_verify_calls}"
            assert b_resolve_hits == 1
            assert res_a["rebuilt"] is False
            assert res_a["complete"] is True
            assert res_a["anchor_checkpoint_seq"] == 5
            assert res_b.status == "ok"
            assert res_b.telemetry_events_rows_deleted == 2
            remaining_s1 = {
                str(r["event_id"])
                for r in await conn_a.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_s1 == ref_s1

            # ------------------------------------------------------------------
            # Scenario 2a: Genuine reset + partial bounded rebuild interleaving
            # right BEFORE Phase 4b (recheck DELETE). Even with a protected row
            # (e3) placed in pending_recheck_event_ids, Phase 4b must revalidate
            # current anchor_ready/checkpoint/epoch under FOR UPDATE and abort
            # with 0 deletions.
            # ------------------------------------------------------------------
            await _seed_five_row_fixture(conn_a, "s2a", include_e5=True)
            assert (await sync_protected_telemetry_anchors(conn_a, chunk_size=10))["complete"] is True
            ref_s2a = await _reference_protected_telemetry_anchor_event_ids(conn_a)
            assert ref_s2a == {"s2a-e1", "s2a-e3", "s2a-e5"}
            await conn_a.execute(
                """
                UPDATE public.telemetry_retention_14d_state
                SET pending_recheck_event_ids = $1::text[]
                WHERE state_id = 'default'
                """,
                ["s2a-e3", "s2a-e4"],
            )

            b2a_before_4b = asyncio.Event()
            a2a_partial_done = asyncio.Event()
            b2a_resolve_hits = 0

            async def _wrapped_resolve_2a(conn: Any, *args: Any, **kwargs: Any) -> set[str]:
                nonlocal b2a_resolve_hits
                res = await orig_resolve_protected(conn, *args, **kwargs)
                if conn is conn_b:
                    b2a_resolve_hits += 1
                    if b2a_resolve_hits == 1:
                        b2a_before_4b.set()
                        await asyncio.wait_for(a2a_partial_done.wait(), timeout=10.0)
                return res

            with monkeypatch.context() as mp:
                mp.setattr(hr_mod, "resolve_protected_telemetry_event_ids", _wrapped_resolve_2a)
                task_b2a = asyncio.create_task(
                    run_heartbeat_retention_on_connection(
                        conn_b,
                        now=now,
                        batch_size=5,
                        max_batches=5,
                        anchor_chunk_size=5,
                    )
                )
                await asyncio.wait_for(b2a_before_4b.wait(), timeout=10.0)
                try:
                    await conn_a.execute("TRUNCATE public.telemetry_retention_14d_anchors")
                    partial_a = await sync_protected_telemetry_anchors(
                        conn_a, chunk_size=1, max_chunks=1
                    )
                    assert partial_a["rebuilt"] is True
                    assert partial_a["complete"] is False
                    assert partial_a["anchor_checkpoint_seq"] == 1
                finally:
                    a2a_partial_done.set()

                res_b2a = await asyncio.wait_for(task_b2a, timeout=15.0)

            assert b2a_resolve_hits == 1
            assert res_b2a.status == "ok"
            assert res_b2a.telemetry_events_rows_deleted == 0
            assert res_b2a.phases["telemetry_events_14d"]["anchor_sync_complete"] is False
            assert res_b2a.phases["telemetry_events_14d"]["recheck_batches_executed"] == 0
            assert res_b2a.phases["telemetry_events_14d"]["prune_windows_scanned"] == 0
            remaining_s2a_mid = {
                str(r["event_id"])
                for r in await conn_a.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_s2a_mid == {"s2a-e1", "s2a-e2", "s2a-e3", "s2a-e4", "s2a-e5"}

            # Follow-up pass finishes rebuild and deletes only non-protected rows.
            res_s2a_clean = await run_heartbeat_retention_on_connection(
                conn_b, now=now, batch_size=5, max_batches=5, anchor_chunk_size=5
            )
            assert res_s2a_clean.status == "ok"
            assert res_s2a_clean.telemetry_events_rows_deleted == 2
            remaining_s2a_final = {
                str(r["event_id"])
                for r in await conn_a.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_s2a_final == ref_s2a

            # ------------------------------------------------------------------
            # Scenario 2b: Genuine reset + partial bounded rebuild interleaving
            # AFTER Phase 4b prep and right BEFORE Phase 4b's per-batch recheck
            # DELETE transaction (with protected e3 in pending_recheck).
            # Phase 4b's DELETE transaction must revalidate under FOR UPDATE and
            # abort with 0 deletions, skipping Phase 4c as well.
            # ------------------------------------------------------------------
            await _seed_five_row_fixture(conn_a, "s2b_recheck", include_e5=True)
            assert (await sync_protected_telemetry_anchors(conn_a, chunk_size=10))["complete"] is True
            await conn_a.execute(
                """
                UPDATE public.telemetry_retention_14d_state
                SET pending_recheck_event_ids = $1::text[]
                WHERE state_id = 'default'
                """,
                ["s2b_recheck-e3", "s2b_recheck-e4"],
            )

            async def _corrupt_before_4b_delete() -> None:
                await conn_a.execute("TRUNCATE public.telemetry_retention_14d_anchors")
                partial = await sync_protected_telemetry_anchors(
                    conn_a, chunk_size=1, max_chunks=1
                )
                assert partial["rebuilt"] is True
                assert partial["complete"] is False
                assert partial["anchor_checkpoint_seq"] == 1

            hooked_conn_b_4b = _PreQueryHookConn(
                conn_b,
                predicate=lambda q: (
                    "pending_recheck_event_ids" in q
                    and "last_protected_event_ids" not in q
                    and "FOR UPDATE" in q
                ),
                hook=_corrupt_before_4b_delete,
            )
            res_b2b_recheck = await run_heartbeat_retention_on_connection(
                hooked_conn_b_4b,
                now=now,
                batch_size=5,
                max_batches=5,
                anchor_chunk_size=5,
            )
            assert hooked_conn_b_4b._triggered is True
            assert res_b2b_recheck.status == "ok"
            assert res_b2b_recheck.telemetry_events_rows_deleted == 0
            assert res_b2b_recheck.phases["telemetry_events_14d"]["anchor_sync_complete"] is False
            assert res_b2b_recheck.phases["telemetry_events_14d"]["recheck_batches_executed"] == 0
            assert res_b2b_recheck.phases["telemetry_events_14d"]["prune_windows_scanned"] == 0
            remaining_s2b_recheck = {
                str(r["event_id"])
                for r in await conn_a.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_s2b_recheck == {
                "s2b_recheck-e1",
                "s2b_recheck-e2",
                "s2b_recheck-e3",
                "s2b_recheck-e4",
                "s2b_recheck-e5",
            }

            # ------------------------------------------------------------------
            # Scenario 2c: Genuine reset + partial bounded rebuild interleaving
            # AFTER Phase 4b finishes and right BEFORE Phase 4c normal DELETE.
            # Phase 4c must revalidate under FOR UPDATE and abort with 0 window
            # deletions, preserving e3 and e5.
            # ------------------------------------------------------------------
            await _seed_five_row_fixture(conn_a, "s2b", include_e5=True)
            assert (await sync_protected_telemetry_anchors(conn_a, chunk_size=10))["complete"] is True
            ref_s2b = await _reference_protected_telemetry_anchor_event_ids(conn_a)
            assert ref_s2b == {"s2b-e1", "s2b-e3", "s2b-e5"}

            async def _corrupt_and_partial_rebuild_before_4c() -> None:
                await conn_a.execute("TRUNCATE public.telemetry_retention_14d_anchors")
                partial = await sync_protected_telemetry_anchors(
                    conn_a, chunk_size=1, max_chunks=1
                )
                assert partial["rebuilt"] is True
                assert partial["complete"] is False
                assert partial["anchor_checkpoint_seq"] == 1

            hooked_conn_b = _PreQueryHookConn(
                conn_b,
                predicate=lambda q: "prune_first_young_seq" in q and "FOR UPDATE" in q,
                hook=_corrupt_and_partial_rebuild_before_4c,
            )
            res_b2b = await run_heartbeat_retention_on_connection(
                hooked_conn_b,
                now=now,
                batch_size=5,
                max_batches=5,
                anchor_chunk_size=5,
            )
            assert hooked_conn_b._triggered is True
            assert res_b2b.status == "ok"
            assert res_b2b.telemetry_events_rows_deleted == 0
            assert res_b2b.phases["telemetry_events_14d"]["anchor_sync_complete"] is False
            assert res_b2b.phases["telemetry_events_14d"]["prune_windows_scanned"] == 0
            remaining_s2b = {
                str(r["event_id"])
                for r in await conn_a.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert remaining_s2b == {"s2b-e1", "s2b-e2", "s2b-e3", "s2b-e4", "s2b-e5"}

            # ------------------------------------------------------------------
            # Scenario 3: Shared-code caller resolve_protected_telemetry_anchor_event_ids
            # (used by scripts/telemetry_heartbeat_reclaim.py and
            # rebuild_runtime_summaries_from_db) vs concurrent truncation +
            # partial bounded rebuild right before reading the anchor table.
            # Must revalidate under FOR SHARE, retry sync, and return full keep set.
            # ------------------------------------------------------------------
            await _seed_five_row_fixture(conn_a, "s3", include_e5=True)
            assert (await sync_protected_telemetry_anchors(conn_a, chunk_size=10))["complete"] is True
            ref_s3 = await _reference_protected_telemetry_anchor_event_ids(conn_a)
            assert ref_s3 == {"s3-e1", "s3-e3", "s3-e5"}

            orig_sync = hr_mod.sync_protected_telemetry_anchors
            sync_calls_s3 = 0

            async def _wrapped_sync_s3(conn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
                nonlocal sync_calls_s3
                result = await orig_sync(conn, *args, **kwargs)
                if conn is conn_a:
                    sync_calls_s3 += 1
                    if sync_calls_s3 == 1:
                        # Interleave a genuine truncation + partial rebuild on conn_b
                        # right before resolve reads telemetry_retention_14d_anchors.
                        await conn_b.execute("TRUNCATE public.telemetry_retention_14d_anchors")
                        partial_b = await orig_sync(conn_b, chunk_size=1, max_chunks=1)
                        assert partial_b["rebuilt"] is True
                        assert partial_b["complete"] is False
                        assert partial_b["anchor_checkpoint_seq"] == 1
                return result

            with monkeypatch.context() as mp:
                mp.setattr(hr_mod, "sync_protected_telemetry_anchors", _wrapped_sync_s3)
                resolved_s3 = await resolve_protected_telemetry_anchor_event_ids(
                    conn_a, chunk_size=2
                )

            assert sync_calls_s3 == 2
            assert resolved_s3 == ref_s3
        finally:
            await conn_b.close()
            await conn_a.close()

    asyncio.run(_run_all_concurrency_scenarios())


# TELEMETRY-STATE-SNAPSHOT-RETENTION-BOUNDED-20261212: the selection the single-scan
# statement replaced, kept verbatim as the semantic reference.
_SNAPSHOT_RUNTIME_EXPR = """COALESCE(
    NULLIF(trim({a}.payload->>'runtime_id'), ''),
    NULLIF(trim({a}.payload->'metadata'->>'runtime_id'), ''),
    'unknown')"""
_ORIGINAL_SNAPSHOT_SELECT_SQL = f"""
SELECT e.event_id
FROM public.telemetry_events e
WHERE e.event_type = 'runtime_state_snapshot'
  AND e.created_at < $1
  AND e.ingested_seq <= $2
  AND COALESCE(e.payload->'metadata'->'performance_telemetry'->>'status', '') <> ALL($4::text[])
  AND EXISTS (
      SELECT 1 FROM public.telemetry_events n
      WHERE n.event_type = 'runtime_state_snapshot'
        AND {_SNAPSHOT_RUNTIME_EXPR.format(a="n")} = {_SNAPSHOT_RUNTIME_EXPR.format(a="e")}
        AND (n.created_at, n.ingested_seq) > (e.created_at, e.ingested_seq))
  AND EXISTS (
      SELECT 1 FROM public.telemetry_events o
      WHERE o.event_type = 'runtime_state_snapshot'
        AND {_SNAPSHOT_RUNTIME_EXPR.format(a="o")} = {_SNAPSHOT_RUNTIME_EXPR.format(a="e")}
        AND (o.created_at, o.ingested_seq) < (e.created_at, e.ingested_seq))
ORDER BY e.ingested_seq ASC
LIMIT $3
"""

_SNAPSHOT_SEED_SQL = """
INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
SELECT $1 || g,
       'runtime_state_snapshot',
       $2::timestamptz + ((g - 1) / $3::int) * interval '1 second',
       $4::jsonb || jsonb_build_object('metadata',
           COALESCE($4::jsonb->'metadata', '{}'::jsonb) || jsonb_build_object(
               'performance_telemetry', jsonb_build_object('status', $5::text),
               'member_virtual_books', (
                   SELECT jsonb_agg(jsonb_build_object(
                       'fill_id', md5(g::text || ':' || i::text), 'symbol', '2330.TW',
                       'side', 'buy', 'quantity', 1000, 'price', 587.5))
                   FROM generate_series(1, $6::int) i)))
FROM generate_series(1, $7::int) g
"""


async def _seed_snapshots(
    conn: Any,
    prefix: str,
    identity: dict[str, Any],
    *,
    count: int,
    start: datetime,
    status: str = "valued",
    fills: int = 1,
    per_timestamp: int = 1,
) -> None:
    await conn.execute(
        _SNAPSHOT_SEED_SQL, prefix, start, per_timestamp, json.dumps(identity), status,
        fills, count, timeout=300,
    )


def test_state_snapshot_prune_statement_matches_original_selection(pg_cluster: str) -> None:
    """Same ids as the replaced selection, batch by batch, across identity forms and ties."""
    import asyncpg  # type: ignore[import]

    async def scenario() -> None:
        db_dsn = await _create_migrated_db(
            pg_cluster, "test_state_snapshot_equiv", with_trade_journey=False
        )
        conn = await asyncpg.connect(db_dsn)
        try:
            old = datetime(2026, 11, 1, tzinfo=timezone.utc)
            young = datetime(2026, 11, 20, tzinfo=timezone.utc)
            cutoff = datetime(2026, 11, 15, tzinfo=timezone.utc)
            # Top-level id (padded to the same trimmed identity) mixed with legacy metadata id;
            # three rows share each timestamp, so oldest and newest are decided by ingested_seq.
            await _seed_snapshots(conn, "top-", {"runtime_id": " rt-a "}, count=12, start=old, per_timestamp=3)
            await _seed_snapshots(conn, "legacy-a-", {"metadata": {"runtime_id": "rt-a"}}, count=6, start=old, per_timestamp=3)
            await _seed_snapshots(conn, "legacy-b-", {"runtime_id": " ", "metadata": {"runtime_id": "rt-b"}}, count=9, start=old, per_timestamp=3)
            await _seed_snapshots(conn, "unknown-", {}, count=9, start=old, per_timestamp=3)
            # Legacy ids only, with a tie at both the oldest and the newest timestamp.
            await _seed_snapshots(conn, "solo-", {"metadata": {"runtime_id": "rt-legacy"}}, count=6, start=old, per_timestamp=3)
            for n, status in enumerate(STATE_SNAPSHOT_KEEP_STATUSES):
                await _seed_snapshots(conn, f"kept-{n}-", {"runtime_id": "rt-kept"}, count=4, start=old, status=status)
            await _seed_snapshots(conn, "young-", {"runtime_id": "rt-a"}, count=3, start=young)
            await _seed_snapshots(conn, "single-", {"runtime_id": "rt-single"}, count=1, start=old)
            await _seed_snapshots(conn, "above-", {"runtime_id": "rt-b"}, count=4, start=old + timedelta(days=1))
            safe_seq = await conn.fetchval(
                "SELECT max(ingested_seq) - 2 FROM public.telemetry_events"
            )  # the last two "above-" rows are past the consumer watermark
            args = (cutoff, safe_seq, 4, list(STATE_SNAPSHOT_KEEP_STATUSES))
            deleted: set[str] = set()
            while True:
                expected = {r["event_id"] for r in await conn.fetch(_ORIGINAL_SNAPSHOT_SELECT_SQL, *args)}
                actual = {r["event_id"] for r in await conn.fetch(STATE_SNAPSHOT_PRUNE_SQL, *args)}
                assert actual == expected
                if not actual:
                    break
                assert len(actual) <= 4
                deleted |= actual
            remaining = {
                r["event_id"] for r in await conn.fetch("SELECT event_id FROM public.telemetry_events")
            }
            assert {"single-1", "young-3", "above-3", "above-4"} <= remaining
            assert sum(e.startswith("kept-") for e in remaining) == 12
            assert {e for e in remaining if e.startswith("unknown-")} == {"unknown-1", "unknown-9"}
            assert {e for e in remaining if e.startswith("solo-")} == {"solo-1", "solo-6"}
            assert {"top-1", "legacy-b-1"} <= remaining
            assert {"top-2", "above-1", "above-2"} <= deleted
            assert not any(e.startswith("kept-") for e in deleted)
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_state_snapshot_phase_finishes_large_payload_backlog_within_statement_timeout(
    pg_cluster: str,
) -> None:
    """Hosted-sized candidate set with compressed out-of-line payloads, unchanged 15s timeout."""
    import asyncpg  # type: ignore[import]

    now = datetime(2026, 11, 20, tzinfo=timezone.utc)
    old = now - timedelta(days=10)

    async def seed() -> str:
        db_dsn = await _create_migrated_db(
            pg_cluster, "test_state_snapshot_scale", with_trade_journey=False
        )
        conn = await asyncpg.connect(db_dsn)
        try:
            for n in range(4):
                await _seed_snapshots(conn, f"big-{n}-", {"runtime_id": f"rt-{n}"}, count=2800, start=old, fills=100)
            await conn.execute("ANALYZE public.telemetry_events")
        finally:
            await conn.close()
        return db_dsn

    db_dsn = asyncio.run(seed())
    result = asyncio.run(
        run_heartbeat_retention(db_dsn, now=now, statement_timeout_ms=15000)
    )
    assert result.phases["state_snapshot"]["error"] is None
    # oldest and newest per runtime stay; 11192 rows go in batches of at most 5000
    assert result.state_snapshot_rows_deleted == 4 * 2798
    assert result.state_snapshot_batches_executed == 3


def test_14d_legacy_cache_rollback_partial_rebuild_and_failed_verification(pg_cluster: str) -> None:
    import asyncpg
    from services.telemetry.heartbeat_retention import (
        ensure_retention_14d_schema,
        run_heartbeat_retention_on_connection,
        sync_protected_telemetry_anchors,
    )

    async def check() -> None:
        dsn = await _create_migrated_db(pg_cluster, "test_14d_cache_upgrade", with_trade_journey=False)
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("""
                INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                SELECT 'e' || i, 'signal_generation', timestamptz '2026-01-01' + i * interval '1 hour', '{}'
                FROM generate_series(1, 6) i ORDER BY i
            """)
            assert (await sync_protected_telemetry_anchors(conn))["complete"]
            await conn.execute("""
                ALTER TABLE public.telemetry_retention_14d_anchors
                    DROP COLUMN key_hash, DROP COLUMN collision_slot,
                    ADD PRIMARY KEY (rule_name, group_key)
            """)
            state = "SELECT * FROM public.telemetry_retention_14d_state"
            anchors = "SELECT * FROM public.telemetry_retention_14d_anchors ORDER BY rule_name"
            original = await conn.fetchrow(state)
            old_rows = await conn.fetch(anchors)
            assert original["anchor_ready"] and len(old_rows) == 2

            class InterruptedUpgrade:
                def __getattr__(self, name):
                    return getattr(conn, name)

                async def execute(self, sql, *args):
                    result = await conn.execute(sql, *args)
                    if "ADD PRIMARY KEY" in sql:
                        raise RuntimeError("interrupted upgrade")
                    return result

            with pytest.raises(RuntimeError, match="interrupted upgrade"):
                await ensure_retention_14d_schema(InterruptedUpgrade())
            assert await conn.fetchrow(state) == original
            assert await conn.fetch(anchors) == old_rows

            async def prune(batches):
                return await run_heartbeat_retention_on_connection(
                    conn, now=datetime(2026, 12, 2, tzinfo=timezone.utc),
                    batch_size=10, max_batches=batches, anchor_chunk_size=2,
                )

            partial = await prune(1)
            assert not partial.phases["telemetry_events_14d"]["anchor_sync_complete"]
            assert partial.telemetry_events_rows_deleted == 0
            pending = await conn.fetchrow(state)
            assert pending["anchor_rebuild_epoch"] > original["anchor_rebuild_epoch"]
            assert not pending["anchor_ready"] and pending["anchor_checkpoint_seq"] == 2
            # Introduce a missing source *during* the final chunk. A correct
            # pre-chunk digest cannot authorize pruning an unverified rebuild.
            await conn.execute("""
                CREATE FUNCTION pg_temp.break_winner() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF NEW.ingested_seq = 6 THEN NEW.event_id := 'absent'; END IF;
                    RETURN NEW;
                END $$;
                CREATE TRIGGER break_winner BEFORE UPDATE ON public.telemetry_retention_14d_anchors
                FOR EACH ROW EXECUTE FUNCTION pg_temp.break_winner()
            """)
            failed = await prune(5)
            assert "failed integrity check" in failed.phases["telemetry_events_14d"]["error"]
            assert failed.telemetry_events_rows_deleted == 0
            assert await conn.fetchval("SELECT count(*) FROM public.telemetry_events") == 6
            retry = await conn.fetchrow(state)
            assert not retry["anchor_ready"] and retry["anchor_checkpoint_seq"] == 4
            await conn.execute("DROP TRIGGER break_winner ON public.telemetry_retention_14d_anchors")
            recovered = await prune(5)
            assert recovered.phases["telemetry_events_14d"]["anchor_sync_complete"]
            assert recovered.telemetry_events_rows_deleted == 4
            assert await _reference_protected_telemetry_anchor_event_ids(conn) == {"e1", "e6"}
            assert await resolve_protected_telemetry_anchor_event_ids(conn) == {"e1", "e6"}
        finally:
            await conn.close()

    asyncio.run(check())
