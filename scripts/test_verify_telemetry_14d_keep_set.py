"""Isolated PostgreSQL regressions for the independent 14-day audit."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys

import pytest

from scripts import verify_telemetry_14d_keep_set as probe
from services.telemetry.heartbeat_retention import (
    LIFECYCLE_IDENTITY_EVENT_TYPES,
    SNAPSHOT_ANCHOR_EVENT_TYPES,
    sync_protected_telemetry_anchors,
)
from services.telemetry.test_heartbeat_retention import (
    _collect_plan_nodes_for_relation,
    _create_migrated_db,
    _reference_protected_telemetry_anchor_event_ids,
    pg_cluster as pg_cluster,
)


@pytest.fixture
def database(pg_cluster):
    return asyncio.run(_create_migrated_db(pg_cluster, "test_14d_audit", with_trade_journey=False))


async def _seed(dsn):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    base = datetime(2026, 10, 1, tzinfo=timezone.utc)
    pnl = {"metrics": {"pnl": 12, "portfolio_value": 99, "pnl_as_of": "2026-11-15"}}
    books = {"metadata": {"member_virtual_books": []}}
    # Sequence order deliberately disagrees with creation time and lexical ID.
    # Rows without a key share (default, unknown, ''). Leave sequence gaps.
    events = [
        ("z-first", "deploy_started", 0, {}),
        ("old-trace", "trade_decision", 1, {"metadata": {"trace_id": "old"}}),
        ("old-books", "deploy_started", 1, books),
        ("z-pnl-first", "pnl_snapshot", 2, pnl),
        ("draw-asof", "drawdown_snapshot", 3, {"metrics": {"drawdown_as_of": "2026-12"}}),
        ("other", "deploy_started", 3, {"metadata": {"runtime_binding_id": " B "}}),
        ("hb", "heartbeat", 99, {}),
        ("infra", "infrastructure_health", 99, {}),
        ("state", "runtime_state_snapshot", 99, {}),
        ("capacity", "pnl_snapshot", 99, {"metadata": {"tenant_id": " tenant-capacity "}}),
        ("a-first-tie", "deploy_completed", 0, {}),
        ("old-recon", "reconciliation_completed", 4, {}),
        ("pnl-middle", "pnl_snapshot", 2, pnl),
        ("pnl-value", "pnl_snapshot", 2, {
            "metadata": {"valuation_as_of": "2026-11-15"},
            "metrics": {"pnl": 13, "portfolio_value": 99},
        }),
        ("portfolio-value", "pnl_snapshot", 2, {
            "pnl_as_of": " 2026-11-15 ", "metrics": {"pnl": 12, "portfolio_value": 100},
        }),
        ("pnl-asof", "pnl_snapshot", 2, pnl),
        ("pnl-created", "pnl_snapshot", 6, {"pnl_as_of": "2026-10-01"}),
        ("draw-created", "drawdown_snapshot", 6, {"drawdown_as_of": "2026-10"}),
        ("z-last-tie", "deploy_started", 9, {}),
        ("trace", "order_filled", 7, {"trace_id": " ", "correlation_envelope": {"trace_id": "t"}}),
        ("recon", "reconciliation_failed", 8, {"trace_id": " "}),
        ("books", "deploy_completed", 8, books),
        ("a-last", "deploy_completed", 9, {"metadata": {"member_virtual_books": {}}}),
        ("other-middle", "deploy_started", 4, {"runtime_binding_id": "B"}),
        ("other-last", "deploy_started", 5, {"binding_id": "B"}),
        ("different-runtime", "signal_generation", 1, {"metadata": {"runtime_id": "rt"}}),
        ("different-tenant", "signal_generation", 1, {"tenant_id": "T"}),
    ]
    await conn.executemany(
        """INSERT INTO public.telemetry_events
           (event_id, event_type, created_at, payload, ingested_seq) VALUES ($1,$2,$3,$4,$5)""",
        [(eid, kind, base + timedelta(days=day), json.dumps(payload), i * 3)
         for i, (eid, kind, day, payload) in enumerate(events, 1)],
    )
    sync = await sync_protected_telemetry_anchors(conn, chunk_size=4)
    assert sync["complete"]
    return conn, len(events), sync["anchor_checkpoint_seq"]


def test_all_legacy_winners_across_pages(database):
    assert probe.LIFECYCLE == set(LIFECYCLE_IDENTITY_EVENT_TYPES)
    assert probe.SNAPSHOTS == set(SNAPSHOT_ANCHOR_EVENT_TYPES)

    async def check():
        conn, total, checkpoint = await _seed(database)
        try:
            expected = await _reference_protected_telemetry_anchor_event_ids(conn)
            assert expected == {
                "z-first", "a-last", "trace", "recon", "books", "z-pnl-first",
                "pnl-asof", "pnl-created", "draw-asof", "draw-created",
                "pnl-value", "portfolio-value", "other", "other-last",
                "different-runtime", "different-tenant",
            }
            for size in (1, 2, 3, 7, total, 5000):
                assert await probe.legacy_ids(conn, checkpoint, size) == (expected, total)
                result = await probe.verify(conn, size)
                assert result["source_rows"] == total
                assert result["anchor_rows"] > result["stored_ids"] == len(expected)
                assert result["legacy_ids"] == len(expected)
                assert result["missing"] == result["extra"] == 0
                assert result["sync_errors"] == result["coverage_errors"] == 0
        finally:
            await conn.close()

    asyncio.run(check())


def _cli(dsn, status):
    proc = subprocess.run(
        [sys.executable, "-B", probe.__file__, "--batch-size", "3"],
        env={**os.environ, "TELEMETRY_VERIFY_PG_DSN": dsn},
        capture_output=True, text=True, timeout=25,
    )
    assert proc.returncode == status and not proc.stderr
    counts = json.loads(proc.stdout)
    assert all(type(n) is int for n in counts.values())
    return counts


def test_cli_counts_both_directions_and_rejects_corruption(database):
    async def check():
        conn, _, _ = await _seed(database)
        try:
            assert _cli(database, 0) == await probe.verify(conn, 3)
            # Same cardinality, different winners with intact anchor metadata.
            await conn.execute("""
                UPDATE public.telemetry_events SET payload = '{}'
                WHERE event_id = 'books'
            """)
            counts = _cli(database, 1)
            assert counts["legacy_ids"] == counts["stored_ids"]
            assert counts["missing"] == counts["extra"] == 1
            await conn.execute("""
                DELETE FROM public.telemetry_retention_14d_anchors WHERE event_id = 'trace'
            """)
            counts = _cli(database, 2)
            assert (counts["missing"], counts["extra"], counts["sync_errors"]) == (2, 1, 1)
            # The schema permits empty text keys. Never hide a corrupt row
            # behind an initial ('', '') pagination boundary.
            await conn.execute("""
                INSERT INTO public.telemetry_retention_14d_anchors
                    (rule_name, group_key, event_id, created_at, ingested_seq)
                VALUES ('', '', 'unrecognized', now(), 3)
            """)
            assert (await probe.verify(conn, 1))["extra"] == 2
        finally:
            await conn.close()

    asyncio.run(check())
    assert _cli("", 2) == {"verification_errors": 1}


def test_incomplete_or_stale_state_fails_closed(database):
    async def check():
        conn, _, _ = await _seed(database)
        try:
            original = await conn.fetchrow("SELECT * FROM public.telemetry_retention_14d_state")
            for change, error in (
                ("anchor_ready = false", "sync_errors"),
                ("anchor_checkpoint_seq = anchor_checkpoint_seq - 1", "coverage_errors"),
                ("anchor_checkpoint_seq = anchor_checkpoint_seq + 1", "coverage_errors"),
                ("anchor_min_source_seq = 4", "coverage_errors"),
                ("anchor_row_count = NULL", "sync_errors"),
                ("anchor_digest_hi = anchor_digest_hi # 1", "sync_errors"),
            ):
                field = change.split()[0]
                await conn.execute("UPDATE public.telemetry_retention_14d_state SET " + change)
                assert (await probe.verify(conn, 2))[error] == 1
                await conn.execute(
                    f"UPDATE public.telemetry_retention_14d_state SET {field} = $1", original[field]
                )
            await conn.execute("DELETE FROM public.telemetry_retention_14d_state")
            assert _cli(database, 2) == {"sync_errors": 1}
        finally:
            await conn.close()

    asyncio.run(check())


def test_read_only_snapshot_spans_state_events_and_anchors(database):
    import asyncpg

    async def check():
        reader, _, _ = await _seed(database)
        writer = await asyncpg.connect(database)
        try:
            class ConcurrentWrite:
                transaction = reader.transaction
                is_in_transaction = reader.is_in_transaction
                fetch = reader.fetch

                async def fetchrow(self, sql):
                    state = await reader.fetchrow(sql)
                    assert await reader.fetchval("SHOW transaction_read_only") == "on"
                    assert await reader.fetchval("SHOW transaction_isolation") == "repeatable read"
                    await writer.execute("""
                        DELETE FROM public.telemetry_events WHERE event_id = 'books';
                        DELETE FROM public.telemetry_retention_14d_anchors WHERE event_id = 'trace';
                    """)
                    return state

            before = await probe.verify(reader, 2)
            assert await probe.verify(ConcurrentWrite(), 2) == before
            after = await probe.verify(reader, 2)
            assert (after["missing"], after["extra"]) == (2, 1)
            async with reader.transaction():
                with pytest.raises(ValueError):
                    await probe.verify(reader, 2)
        finally:
            await reader.close()
            await writer.close()

    asyncio.run(check())


def test_index_page_is_bounded_before_filtering(database):
    import asyncpg

    async def check():
        conn = await asyncpg.connect(database)
        try:
            await conn.execute("""
                INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                SELECT i::text, 'heartbeat', now(), '{}' FROM generate_series(1, 20000) i;
                ANALYZE public.telemetry_events
            """)
            plan = await conn.fetchval(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + probe.SOURCE_PAGE,
                12000, 20000, 7, list(probe.SNAPSHOTS),
            )
            nodes = _collect_plan_nodes_for_relation(json.loads(plan)[0]["Plan"], "telemetry_events")
            assert len(nodes) == 1
            assert nodes[0]["Index Name"] == "idx_telemetry_events_ingested_seq"
            assert nodes[0]["Actual Rows"] == 7
        finally:
            await conn.close()

    asyncio.run(check())
