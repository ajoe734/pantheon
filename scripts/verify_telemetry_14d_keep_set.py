#!/usr/bin/env python3
"""Compare the legacy 14-day anchor IDs with the synchronized stored IDs.

Supply TELEMETRY_VERIFY_PG_DSN in the environment and run with --batch-size N.
Exit 0 for equality, 1 for a difference, 2 for incomplete evidence or failure.
This point check does not establish backlog clearance or 24h timeout history.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
import os
from typing import Any

# Freeze the event lists used by the pre-change DISTINCT ON query. The verifier
# must also run standalone, without importing the service or its anchor fold.
LIFECYCLE = frozenset("""
    signal_generation trade_decision risk_evaluation paper_order_simulated
    order_submitted order_accepted order_partially_filled paper_fill_simulated
    fill_received order_filled order_rejection order_rejection_simulated
    order_canceled order_cancelled position_snapshot position_snapshot_received
    broker_position_snapshot paper_corporate_action_adjusted
    reconciliation_completed reconciliation_failed
""".split())
SNAPSHOTS = frozenset("""
    pnl_snapshot drawdown_snapshot position_snapshot
    position_snapshot_received broker_position_snapshot
""".split())

# Limit the raw index walk first. Even a page of entirely excluded events must
# advance the cursor. Extract text in PostgreSQL (including JSON numeric text).
SOURCE_PAGE = """
WITH page AS MATERIALIZED (
    SELECT ingested_seq, event_id, event_type, created_at,
           CASE WHEN event_type NOT IN ('heartbeat', 'infrastructure_health',
                                        'runtime_state_snapshot') THEN payload END AS p
    FROM public.telemetry_events
    WHERE ingested_seq > $1 AND ingested_seq <= $2
    ORDER BY ingested_seq LIMIT $3
)
SELECT ingested_seq, event_id, event_type, created_at,
    CASE WHEN p IS NOT NULL THEN COALESCE(
        NULLIF(trim(p->>'tenant_id'), ''),
        NULLIF(trim(p->'metadata'->>'tenant_id'), ''), 'default') END AS tenant,
    COALESCE(NULLIF(trim(p->>'runtime_id'), ''),
             NULLIF(trim(p->'metadata'->>'runtime_id'), ''), 'unknown') AS runtime,
    COALESCE(NULLIF(trim(p->>'binding_id'), ''),
             NULLIF(trim(p->>'runtime_binding_id'), ''),
             NULLIF(trim(p->'metadata'->>'binding_id'), ''),
             NULLIF(trim(p->'metadata'->>'runtime_binding_id'), ''), '') AS binding,
    COALESCE(NULLIF(trim(p->>'trace_id'), ''),
             NULLIF(trim(p->'metadata'->>'trace_id'), ''),
             NULLIF(trim(p->'correlation_envelope'->>'trace_id'), '')) AS trace,
    jsonb_typeof(p->'metadata'->'member_virtual_books') = 'array' AS books,
    CASE WHEN event_type = ANY($4::text[]) THEN COALESCE(
        NULLIF(trim(p->>'pnl_as_of'), ''),
        NULLIF(trim(p->>'drawdown_as_of'), ''),
        NULLIF(trim(p->'metrics'->>'pnl_as_of'), ''),
        NULLIF(trim(p->'metrics'->>'drawdown_as_of'), ''),
        NULLIF(trim(p->'metadata'->>'valuation_as_of'), ''),
        NULLIF(trim(p->>'created_at'), ''), created_at::text) END AS metric,
    CASE WHEN event_type = 'pnl_snapshot' THEN COALESCE(
        NULLIF(trim(p->>'pnl_as_of'), ''),
        NULLIF(trim(p->'metrics'->>'pnl_as_of'), ''),
        NULLIF(trim(p->'metadata'->>'valuation_as_of'), ''),
        NULLIF(trim(p->>'created_at'), ''), created_at::text) END AS valuation,
    COALESCE(p->'metrics'->>'pnl', '') AS pnl,
    COALESCE(p->'metrics'->>'portfolio_value', '') AS portfolio
FROM page ORDER BY ingested_seq
"""

Order = tuple[datetime, int, str]
Group = tuple[str, ...]


async def legacy_ids(conn: Any, checkpoint: int, batch_size: int) -> tuple[set[str], int]:
    """Reduce each legacy group over all pages, then union the winning IDs."""
    winners: dict[Group, Order] = {}
    as_of: dict[Group, tuple[str, Order]] = {}
    cursor = scanned = 0
    while cursor < checkpoint:
        page = await conn.fetch(SOURCE_PAGE, cursor, checkpoint, batch_size, list(SNAPSHOTS))
        if not page:
            raise ValueError("source ended before checkpoint")
        cursor = page[-1]["ingested_seq"]
        scanned += len(page)
        snapshots = []
        for row in page:
            if row["tenant"] in (None, "tenant-capacity"):
                continue
            binding = (row["tenant"], row["runtime"], row["binding"])
            kind = row["event_type"]
            order = (row["created_at"], row["ingested_seq"], row["event_id"])

            def keep(key: Group, *, earliest: bool = False) -> None:
                choose = min if earliest else max
                winners[key] = choose(order, winners.get(key, order))

            keep(("oldest", *binding), earliest=True)
            keep(("newest", *binding))
            if kind in LIFECYCLE and row["trace"] is not None:
                keep(("lifecycle", *binding))
            if kind in SNAPSHOTS:
                keep(("created", *binding, kind))
                snapshots.append(((*binding, kind), row["metric"], order))
            if kind == "pnl_snapshot":
                keep(("pnl", *binding, row["valuation"], row["pnl"], row["portfolio"]),
                     earliest=True)
            if kind in ("reconciliation_completed", "reconciliation_failed"):
                keep(("reconciliation", *binding))
            if row["books"]:
                keep(("books", *binding))

        # The old SQL sorts as-of *text* under the database collation. Rank
        # only this page and the prior leaders of groups touched on this page.
        if snapshots:
            metrics = {metric for _, metric, _ in snapshots}
            metrics.update(as_of[key][0] for key, _, _ in snapshots if key in as_of)
            ordered = await conn.fetch(
                "SELECT value FROM unnest($1::text[]) AS t(value) ORDER BY value", list(metrics)
            )
            rank = {r["value"]: i for i, r in enumerate(ordered)}
            for key, metric, order in snapshots:
                old = as_of.get(key)
                if old is None or (rank[metric], order) > (rank[old[0]], old[1]):
                    as_of[key] = (metric, order)

    ids = {event_id for _, _, event_id in winners.values() if event_id}
    ids.update(order[2] for _, order in as_of.values() if order[2])
    return ids, scanned


# Match the deployed state's two signed XOR halves, including duplicate IDs
# that win more than one rule. Compare the distinct event IDs separately.
ANCHOR_SELECT = r"""
SELECT rule_name, group_key, event_id, ingested_seq,
       decode(md5(rule_name || E'\x1f' || group_key || E'\x1f' || event_id || E'\x1f' ||
                  to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US') ||
                  E'\x1f' || ingested_seq::text || E'\x1f' || metric_as_of_key), 'hex') AS digest
FROM public.telemetry_retention_14d_anchors
"""
ANCHOR_ORDER = " ORDER BY rule_name, group_key LIMIT $1"
FIRST_ANCHORS = ANCHOR_SELECT + ANCHOR_ORDER
NEXT_ANCHORS = ANCHOR_SELECT + " WHERE (rule_name, group_key) > ($2, $3)" + ANCHOR_ORDER


async def verify(conn: Any, batch_size: int) -> dict[str, int]:
    if not 1 <= batch_size <= 5000:
        raise ValueError("batch size must be 1..5000")
    if conn.is_in_transaction():
        raise ValueError("verification requires its own read-only snapshot")
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        state = await conn.fetchrow("""
            SELECT anchor_ready, anchor_checkpoint_seq, anchor_min_source_seq,
                   anchor_row_count, anchor_digest_lo, anchor_digest_hi,
                   (SELECT min(ingested_seq) FROM public.telemetry_events) AS first_seq,
                   (SELECT max(ingested_seq) FROM public.telemetry_events) AS last_seq
            FROM public.telemetry_retention_14d_state WHERE state_id = 'default'
        """)
        if not state or not state["anchor_ready"]:
            return {"sync_errors": 1}
        checkpoint = state["anchor_checkpoint_seq"]
        first = state["first_seq"]
        lower = state["anchor_min_source_seq"]
        if (checkpoint != (state["last_seq"] or 0)
                or (first is None and lower != 0)
                or (first is not None and not 0 < lower <= first)):
            return {"coverage_errors": 1}

        expected, scanned = await legacy_ids(conn, checkpoint, batch_size)
        stored = set()
        count = lo = hi = outside = 0
        page = await conn.fetch(FIRST_ANCHORS, batch_size)
        while page:
            for row in page:
                stored.add(row["event_id"])
                count += 1
                outside += int(first is None or not first <= row["ingested_seq"] <= checkpoint)
                lo ^= int.from_bytes(row["digest"][:8], "big", signed=True)
                hi ^= int.from_bytes(row["digest"][8:], "big", signed=True)
            if len(page) < batch_size:
                break
            page = await conn.fetch(
                NEXT_ANCHORS, batch_size, page[-1]["rule_name"], page[-1]["group_key"]
            )
        recorded = (state["anchor_row_count"], state["anchor_digest_lo"], state["anchor_digest_hi"])
        return {
            "source_rows": scanned, "anchor_rows": count,
            "legacy_ids": len(expected), "stored_ids": len(stored),
            "missing": len(expected - stored), "extra": len(stored - expected),
            "sync_errors": int(recorded != (count, lo, hi)), "coverage_errors": outside,
        }


async def _run(batch_size: int) -> dict[str, int]:
    import asyncpg

    dsn = os.environ.get("TELEMETRY_VERIFY_PG_DSN")
    if not dsn:
        raise ValueError("missing DSN")
    conn = await asyncpg.connect(dsn, timeout=10, command_timeout=15)
    try:
        return await verify(conn, batch_size)
    finally:
        await conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=5000)
    args = parser.parse_args()
    try:
        counts = asyncio.run(_run(args.batch_size))
    except Exception:
        # Driver errors can contain connection details, event IDs or payloads.
        counts = {"verification_errors": 1}
    print(json.dumps(counts, sort_keys=True))
    if any(counts.get(k) for k in ("verification_errors", "sync_errors", "coverage_errors")):
        return 2
    return int(bool(counts["missing"] or counts["extra"]))


if __name__ == "__main__":
    raise SystemExit(main())
