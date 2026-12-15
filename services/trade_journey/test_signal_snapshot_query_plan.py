"""Plan and boundary regressions for the single-statement signal snapshot."""

from __future__ import annotations

import asyncio
import json

import pytest

from services.trade_journey import hosted_lifecycle_probe as probe
from services.trade_journey.test_hosted_lifecycle_probe import (  # noqa: F401 - fixtures
    _SIGNAL_EVENT_TYPES,
    _insert_signal_rows,
    _signal_row,
    _signal_source,
    signal_db,
    signal_pg_dsn,
)


def _nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


def _explain(run, signal_ids, row_limit, max_bytes=probe.MAX_SIGNAL_PAYLOAD_BYTES):
    seen = []

    async def explain(conn):
        value = await conn.fetchval(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + probe._SIGNAL_SNAPSHOT_SQL,
            list(_SIGNAL_EVENT_TYPES),
            sorted(signal_ids),
            row_limit + 1,
            row_limit,
            max_bytes,
        )
        seen.append(json.loads(value)[0]["Plan"])

    run(explain)
    return seen[0]


def _telemetry_scans(plan):
    return [node for node in _nodes(plan) if node.get("Relation Name") == "telemetry_events"]


@pytest.mark.parametrize("signal_ids,row_limit,max_bytes,rows", [
    (["sig-a", "sig-b"], 2000, probe.MAX_SIGNAL_PAYLOAD_BYTES, 4),
    (["sig-absent"], 2000, probe.MAX_SIGNAL_PAYLOAD_BYTES, 1),
    (["sig-a", "sig-b"], 3, probe.MAX_SIGNAL_PAYLOAD_BYTES, 1),
    (["sig-a", "sig-b"], 2000, 10, 1),
])
def test_signal_scope_is_filtered_by_exactly_one_scan(signal_db, signal_ids, row_limit, max_bytes, rows):
    _, run = signal_db
    plan = _explain(run, signal_ids, row_limit, max_bytes)
    scans = _telemetry_scans(plan)
    assert len(scans) == 1 and scans[0]["Actual Loops"] == 1
    # Empty and over-limit results are one statistics row without payloads.
    assert plan["Actual Rows"] == rows


def test_entry_point_issues_one_statement(signal_db, monkeypatch):
    import asyncpg

    dsn, _ = signal_db
    queries = []
    for name in ("fetch", "fetchrow", "fetchval"):
        original = getattr(asyncpg.Connection, name)

        async def record(self, query, *args, _original=original, **kwargs):
            queries.append(query)
            return await _original(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, name, record)
    assert len(asyncio.run(_signal_source(dsn).snapshot_signals(["sig-a"]))) == 3
    assert queries == [probe._SIGNAL_SNAPSHOT_SQL]


@pytest.mark.parametrize("row_limit,byte_slack,overflow", [
    (4, 0, False),
    (5, 0, False),
    (3, 0, True),
    (1, 0, True),
    (4, -1, True),
])
def test_row_and_byte_boundaries_are_exact_and_carry_no_payload(
    signal_db, monkeypatch, row_limit, byte_slack, overflow
):
    import asyncpg

    dsn, run = signal_db
    sizes = []

    async def measure(conn):
        sizes.append(await conn.fetchval(
            "SELECT SUM(OCTET_LENGTH(payload::text)) " + probe._SIGNAL_SCOPE_SQL,
            list(_SIGNAL_EVENT_TYPES),
            ["sig-a", "sig-b"],
        ))

    run(measure)
    monkeypatch.setattr(probe, "MAX_SIGNAL_PAYLOAD_BYTES", int(sizes[0]) + byte_slack)
    fetch = asyncpg.Connection.fetch
    returned = []

    async def record(self, query, *args, **kwargs):
        records = await fetch(self, query, *args, **kwargs)
        returned.extend(records)
        return records

    monkeypatch.setattr(asyncpg.Connection, "fetch", record)
    read = _signal_source(dsn, row_limit=row_limit).snapshot_signals(["sig-a", "sig-b"])
    if not overflow:
        assert [r["event_id"] for r in asyncio.run(read)] == [
            "late-fill", "late-duplicate", "boundary", "early",
        ]
        return
    with pytest.raises(probe.ProbeError) as error:
        asyncio.run(read)
    assert error.value.code == "source_signal_result_overflow"
    assert len(returned) == 1 and returned[0]["payload"] is None and returned[0]["event_id"] is None


def test_non_object_payload_is_returned_to_the_decoder(signal_db):
    """It matches every scope, even one with no signal of its own."""
    dsn, run = signal_db
    run(lambda conn: _insert_signal_rows(conn, [("bad", "paper_order_simulated", "[1]")]))
    with pytest.raises(probe.ProbeError) as error:
        asyncio.run(_signal_source(dsn).snapshot_signals(["sig-absent"]))
    assert error.value.code == "source_decode_error"
