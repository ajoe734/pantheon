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
            # behind an initial cursor boundary.
            await conn.execute("""
                INSERT INTO public.telemetry_retention_14d_anchors
                    (rule_name, group_key, event_id, created_at, ingested_seq, collision_slot)
                VALUES ('', '', 'unrecognized', now(), 3, 1)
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


async def _append_tail(conn, checkpoint, size):
    # Leave gaps so the bound is on retained rows, not sequence distance.
    await conn.execute("""
        INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload, ingested_seq)
        SELECT 'private-tail-' || i,
               (ARRAY['heartbeat', 'infrastructure_health', 'runtime_state_snapshot'])[1 + i % 3],
               now(), CASE WHEN i % 2 = 0 THEN '{"tenant_id":"tenant-capacity"}'::jsonb
                           ELSE '{}'::jsonb END, $1::bigint + i * 3
        FROM generate_series(1, $2::int) i
    """, checkpoint, size)


def _tail_cli(dsn, status, size=3):
    proc = subprocess.run(
        [sys.executable, "-B", probe.__file__, "--prove-excluded-tail", "--batch-size", str(size)],
        env={**os.environ, "TELEMETRY_VERIFY_PG_DSN": dsn},
        capture_output=True, text=True, timeout=25,
    )
    assert proc.returncode == status and not proc.stderr
    counts = json.loads(proc.stdout)
    assert all(type(n) is int for n in counts.values())
    assert counts["exit_code"] == status
    assert "private-tail" not in proc.stdout and "books" not in proc.stdout
    return counts


def test_excluded_tail_full_legacy_walk_and_equal_size_substitution(database):
    async def check():
        conn, total, cp = await _seed(database)
        try:
            assert _tail_cli(database, 0)["strict_exit_code"] == 0
            await _append_tail(conn, cp, 7)
            assert _cli(database, 2) == {"coverage_errors": 1}
            counts = _tail_cli(database, 0)
            assert counts["checkpoint_seq"] == cp and counts["anchor_min_source_seq"] == 3
            assert counts["anchor_range_errors"] == 0
            assert (counts["snapshot_min_seq"], counts["snapshot_max_seq"]) == (3, cp + 21)
            assert counts["coverage_errors"] == 1 and counts["strict_exit_code"] == 2
            assert counts["tail_rows"] == 7 and counts["source_rows"] == total + 7
            assert counts["missing"] == counts["extra"] == counts["sync_errors"] == 0
            assert counts["stored_ids"] == counts["legacy_ids"] == 16
            assert await probe.legacy_ids(conn, cp + 21, 2) == (
                await _reference_protected_telemetry_anchor_event_ids(conn), total + 7,
            )
            await conn.execute("UPDATE public.telemetry_events SET payload = '{}' WHERE event_id = 'books'")
            diff = _tail_cli(database, 1)
            assert diff["strict_exit_code"] == 2 and diff["source_rows"] == total + 7
            assert diff["legacy_ids"] == diff["stored_ids"]
            assert diff["missing"] == diff["extra"] == 1
        finally:
            await conn.close()

    asyncio.run(check())


def test_tail_must_be_excluded_even_if_event_cannot_change_winners(database):
    async def check():
        conn, _, cp = await _seed(database)
        try:
            await _append_tail(conn, cp, 8)
            await conn.execute("ALTER TABLE public.telemetry_events ALTER COLUMN event_type DROP NOT NULL")
            # First, middle and last pages, including tenant-capacity rows.
            for i, kind in ((1, "pnl_snapshot"), (5, "order_filled"), (8, "unknown"), (8, None)):
                await conn.execute(
                    "UPDATE public.telemetry_events SET event_type = $1 WHERE ingested_seq = $2",
                    kind, cp + i * 3,
                )
                rejected = _tail_cli(database, 2)
                assert rejected["strict_exit_code"] == 2 and rejected["tail_errors"] == 1
                assert "tail_exit_code" not in rejected
                await conn.execute(
                    "UPDATE public.telemetry_events SET event_type = 'heartbeat' WHERE ingested_seq = $1",
                    cp + i * 3,
                )
        finally:
            await conn.close()

    asyncio.run(check())


def test_tail_requires_checkpoint_lower_bound_and_intact_anchors(database):
    async def check():
        conn, _, cp = await _seed(database)
        try:
            await _append_tail(conn, cp, 3)
            state = "public.telemetry_retention_14d_state"
            original = await conn.fetchrow(f"SELECT * FROM {state}")
            for field, value, error in (
                ("anchor_ready", False, "sync_errors"),
                ("anchor_checkpoint_seq", 0, "coverage_errors"),
                ("anchor_checkpoint_seq", cp + 1, "tail_errors"),  # gap, anchors still in range
                ("anchor_checkpoint_seq", cp + 10, "coverage_errors"),
                ("anchor_min_source_seq", 0, "coverage_errors"),
                ("anchor_min_source_seq", 4, "coverage_errors"),
                ("anchor_row_count", None, "sync_errors"),
                ("anchor_digest_lo", None, "sync_errors"),
                ("anchor_digest_hi", original["anchor_digest_hi"] ^ 1, "sync_errors"),
            ):
                await conn.execute(f"UPDATE {state} SET {field} = $1", value)
                counts = await probe.verify(conn, 2, prove_excluded_tail=True)
                assert counts[error] and "tail_exit_code" not in counts
                await conn.execute(f"UPDATE {state} SET {field} = $1", original[field])
            # A real earlier checkpoint with valid digest but anchors beyond it.
            await conn.execute(f"UPDATE {state} SET anchor_checkpoint_seq = $1", cp - 3)
            outside = _tail_cli(database, 2)
            assert outside["coverage_errors"] == 1 and outside["sync_errors"] == 0
            assert outside["anchor_range_errors"] > 0
            await conn.execute(f"DELETE FROM {state}")
            assert _tail_cli(database, 2)["sync_errors"] == 1
        finally:
            await conn.close()

    asyncio.run(check())
    assert _tail_cli("", 2)["verification_errors"] == 1


def test_tail_limit_and_index_plan(database):
    async def check():
        conn, total, cp = await _seed(database)
        try:
            assert probe.MAX_TAIL_ROWS == 5000
            await _append_tail(conn, cp, 5000)
            good = _tail_cli(database, 0, 5000)
            assert good["tail_rows"] == good["tail_limit"] == 5000
            assert good["source_rows"] == total + 5000
            await conn.execute("""
                INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload, ingested_seq)
                VALUES ('one-more', 'heartbeat', now(), '{}', $1)
            """, cp + 15001)
            assert _tail_cli(database, 2, 4999)["tail_errors"] == 1
            for invalid in (0, 5001):
                assert _tail_cli(database, 2, invalid)["verification_errors"] == 1
            await conn.execute("ANALYZE public.telemetry_events")
            plan = await conn.fetchval(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + probe.TAIL_PAGE, cp + 6000, cp + 15001, 7,
            )
            nodes = _collect_plan_nodes_for_relation(json.loads(plan)[0]["Plan"], "telemetry_events")
            assert len(nodes) == 1 and nodes[0]["Index Name"] == "idx_telemetry_events_ingested_seq"
            assert nodes[0]["Actual Rows"] == 7
        finally:
            await conn.close()

    asyncio.run(check())


def test_tail_and_legacy_pages_share_snapshot_during_concurrent_commits(database):
    import asyncpg

    async def check():
        reader, total, cp = await _seed(database)
        writer = await asyncpg.connect(database)
        try:
            await _append_tail(reader, cp, 5)

            class ConcurrentWrite:
                transaction = reader.transaction
                is_in_transaction = reader.is_in_transaction
                fetchval = reader.fetchval
                fetchrow = reader.fetchrow
                pages = []

                async def fetch(self, sql, *args):
                    page = await reader.fetch(sql, *args)
                    if sql == probe.TAIL_PAGE:
                        self.pages.append(args)
                        if len(self.pages) == 1:
                            assert await reader.fetchval("SHOW transaction_read_only") == "on"
                            assert await reader.fetchval("SHOW transaction_isolation") == "repeatable read"
                            await writer.execute("""
                                UPDATE public.telemetry_events SET payload = '{}' WHERE event_id = 'books';
                                UPDATE public.telemetry_events SET event_type = 'trade_decision', payload = '{}'
                                WHERE event_id = 'private-tail-4';
                                INSERT INTO public.telemetry_events
                                    (event_id, event_type, created_at, payload, ingested_seq)
                                VALUES ('concurrent', 'deploy_started', now(), '{}', 1000);
                            """)
                    return page

            concurrent = ConcurrentWrite()
            result = await probe.verify(concurrent, 2, prove_excluded_tail=True)
            assert concurrent.pages == [(cp + offset, cp + 15, 2) for offset in (0, 6, 12)]
            assert result["tail_exit_code"] == 0 and result["source_rows"] == total + 5
            assert result["snapshot_max_seq"] == cp + 15 and result["tail_rows"] == 5
            after = _tail_cli(database, 2, 2)
            assert after["snapshot_max_seq"] == 1000 and after["tail_errors"] == 1
        finally:
            await reader.close()
            await writer.close()

    asyncio.run(check())


def test_incomplete_tail_or_legacy_page_never_proves_equality(database):
    async def check():
        conn, _, cp = await _seed(database)
        try:
            await _append_tail(conn, cp, 5)

            class MissingRow:
                transaction = conn.transaction
                is_in_transaction = conn.is_in_transaction
                fetchval = conn.fetchval
                fetchrow = conn.fetchrow

                async def fetch(self, sql, *args):
                    page = await conn.fetch(sql, *args)
                    if sql == self.query:
                        return [r for r in page if r["ingested_seq"] != self.seq]
                    return page

            broken = MissingRow()
            broken.query = probe.TAIL_PAGE
            broken.seq = cp + 15
            assert (await probe.verify(broken, 2, prove_excluded_tail=True))["tail_errors"] == 1
            for query in (probe.TAIL_PAGE, probe.SOURCE_PAGE):
                broken.query = query
                broken.seq = cp + 6
                with pytest.raises(ValueError, match="tail sequence mismatch"):
                    await probe.verify(broken, 2, prove_excluded_tail=True)
                assert not conn.is_in_transaction()
        finally:
            await conn.close()

    asyncio.run(check())


@pytest.mark.parametrize("chunk_size", [1, 2])
def test_same_bucket_preserves_distinct_keys_and_updates_only_exact_match(database, chunk_size):
    """Two real oldest_per_binding keys have MD5 prefix 31322d32."""
    import asyncpg

    async def check():
        conn = await asyncpg.connect(database)
        try:
            await conn.execute("""
                INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                VALUES ('a', 'deploy_started', '2026-01-02', '{"binding_id":"binding-20732"}'),
                       ('b', 'deploy_started', '2026-01-02', '{"binding_id":"binding-51978"}')
            """)
            winners = """
                SELECT key_hash, collision_slot, group_key, event_id
                FROM public.telemetry_retention_14d_anchors
                WHERE rule_name = 'oldest_per_binding' ORDER BY group_key
            """
            for ids in (["a", "b"], ["a", "earlier-b"]):
                sync = await sync_protected_telemetry_anchors(conn, chunk_size=chunk_size)
                assert sync["complete"] and not sync["rebuilt"]
                rows = await conn.fetch(winners)
                assert [r["event_id"] for r in rows] == ids
                assert [r["key_hash"] for r in rows] == [0x31322D32] * 2
                assert len({r["collision_slot"] for r in rows}) == 2
                assert len({r["group_key"] for r in rows}) == 2
                expected = await _reference_protected_telemetry_anchor_event_ids(conn)
                actual = await probe.verify(conn, 1)
                assert actual["stored_ids"] == actual["legacy_ids"] == len(expected)
                assert actual["sync_errors"] == actual["missing"] == actual["extra"] == 0
                if ids[1] == "b":
                    await conn.execute("""
                        INSERT INTO public.telemetry_events (event_id, event_type, created_at, payload)
                        SELECT 'earlier-b', event_type, created_at - interval '1 day', payload
                        FROM public.telemetry_events WHERE event_id = 'b'
                    """)
            await conn.execute("""
                UPDATE public.telemetry_retention_14d_anchors SET collision_slot = 42
                WHERE event_id = 'earlier-b'
            """)
            assert (await probe.verify(conn, 1))["sync_errors"] == 1
            assert (await sync_protected_telemetry_anchors(conn, chunk_size=1))["rebuilt"]
            assert (await probe.verify(conn, 1))["sync_errors"] == 0
        finally:
            await conn.close()

    asyncio.run(check())
