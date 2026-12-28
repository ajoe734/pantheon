"""Read-only history for the existing paper pool summary upgrade."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from scripts.disposable_container import PostgresUnavailable, postgres_container
from services.telemetry import test_runtime_summary_facts_without_recompute as replay
from services.telemetry.ingest_svc import build_postgres_event_reader
from services.telemetry.test_pool_risk_snapshot import _idle_state_snapshot, valuation


def _history(index, idle):
    runtime = replay.HOSTED_ACCOUNTS[index][0]
    bindings = replay.RecordedBookReplay.cases[index][2][-3:]
    switches = [date(2026, 12, 2), date(2026, 12, 9 if index == 1 else 14)]
    days = [date(2026, 12, 24) - timedelta(days=n) for n in range(40)]
    days = sorted(d for d in days if d.weekday() < 5)[-(23, 23, 27)[index]:]
    events = []
    for day in days:
        bid = bindings[sum(day >= switch for switch in switches)]
        kwargs = dict(runtime=runtime, binding=bid, created=f"{day}T06:00:00Z")
        event = _idle_state_snapshot(day, **kwargs) if idle else valuation(day, 100000, **kwargs)
        event.update(tenant_id="tenant-dev", capital_pool_id=f"pool-{index}")
        meta = event["metadata"]
        meta["runtime_binding_id"] = bid
        if day in switches:
            meta["runtime_binding_effective_at"] = f"{day}T01:00:00Z"
        if day < date(2026, 11, 27):
            del meta["risk_policy_facts"]
        else:
            ladder = day >= date(2026, 12, 7)
            version = "3" if ladder else "2"
            meta["risk_policy_facts"].update(
                risk_policy_version=version + ".0", risk_policy_digest=version * 64,
                drawdown_risk_off=0.05 if ladder else None, drawdown_warn=0.025 if ladder else None,
            )
        events.append(event)
    return events


def _scope(events):
    return dict(
        tenant_id=events[0]["tenant_id"], runtime_id=events[0]["runtime_id"],
        capital_pool_id=events[0]["capital_pool_id"],
        binding_ids=list(dict.fromkeys(event["binding_id"] for event in events)),
        expected_event_bindings={e["event_id"]: e["binding_id"] for e in events},
    )


@pytest.fixture(scope="module")
def postgres():
    def probe(dsn):
        async def check():
            conn = await asyncpg.connect(dsn, timeout=1)
            await conn.close()
        asyncio.run(check())

    try:
        with postgres_container("pantheon-ladder-read", probe) as dsn:
            _, source = build_postgres_event_reader(dsn)

            def load(events):
                async def insert():
                    conn = await asyncpg.connect(dsn, timeout=5)
                    try:
                        await conn.execute("""
                            CREATE TABLE IF NOT EXISTS telemetry_events (
                                event_id text PRIMARY KEY, event_type text NOT NULL,
                                created_at timestamptz NOT NULL, payload jsonb NOT NULL,
                                ingested_seq bigserial UNIQUE
                            );
                            TRUNCATE telemetry_events;
                        """)
                        await conn.copy_records_to_table(
                            "telemetry_events", columns=["event_id", "event_type", "created_at", "payload"],
                            records=[(e["event_id"], e["event_type"], datetime.fromisoformat(e["created_at"]),
                                      json.dumps(e)) for e in events],
                        )
                    finally:
                        await conn.close()
                asyncio.run(insert())
                return source

            yield load
    except PostgresUnavailable as exc:
        pytest.skip(str(exc))


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("idle", [True, False])
def test_multi_binding_read(postgres, index, idle):
    events = _history(index, idle)
    scope = _scope(events)
    foreign = dict(events[1], event_id="other", tenant_id="foreign")
    source = postgres([foreign, *reversed(events)])
    read = source.pool_risk_ladder_events
    result = read(**scope)
    assert result == {"complete": True, "events": events}
    policies = [e["metadata"].get("risk_policy_facts") for e in result["events"]]
    assert policies[:-20] == [None] * (3, 3, 7)[index]
    assert [p["risk_policy_version"] for p in policies[-20:]] == ["2.0"] * 6 + ["3.0"] * 14
    assert [p["drawdown_risk_off"] for p in policies[-20:]] == [None] * 6 + [0.05] * 14
    # The same pool still supports the existing account anchor query.
    anchors = source.paper_account_snapshot(scope["binding_ids"], "tenant-dev")
    assert anchors["complete"] and len(anchors["events"]) == (0 if idle else 3)
    assert read(**dict(scope, expected_event_bindings=None)) == {
        "complete": False, "reason": "ladder_coverage_unverified", "retained_events": events,
    }
    assert not read(**dict(scope, tenant_id="foreign"))["complete"]
    retired = events[0]["binding_id"]
    postgres([e for e in events if e["binding_id"] != retired])
    assert read(**scope) == {"complete": False, "reason": "ladder_binding_gap"}


@pytest.mark.parametrize("idle", [True, False])
def test_same_day_overwrite_and_retention_loss(postgres, idle):
    late = next(e for e in _history(0, idle) if e["created_at"].startswith("2026-12-08"))
    early = dict(late, event_id="pre-close", created_at="2026-12-08T12:00:00+08:00")
    late["metadata"] = dict(late["metadata"], risk_policy_facts=dict(
        early["metadata"]["risk_policy_facts"], drawdown_warn=None, drawdown_risk_off=None,
    ))
    pair = dict(late, event_id="a-pair", event_type="drawdown_snapshot")
    unavailable = dict(late, event_id="failed", event_type="heartbeat",
                       metadata={"risk_policy_facts": {"unavailable_reason": "LookupError"}})
    events = [early, late, pair, unavailable]
    scope = _scope(events)
    # Same timestamp is resolved by ingested_seq, even for non-lexical ids.
    for order in ([late, early, pair, unavailable], events):
        read = postgres(order).pool_risk_ladder_events
        assert read(**scope) == {"complete": True, "events": events}
    postgres(events[1:])
    assert read(**scope) == {"complete": False, "reason": "ladder_coverage_gap"}


def test_real_page_boundaries_and_limits(postgres):
    base = _history(0, True)[0]
    events = [dict(base, event_id=f"row-{n}", metadata={}) for n in range(5001)]
    for count in (100, 101, 5000):
        read = postgres(events[:count]).pool_risk_ladder_events
        assert read(**_scope(events[:count])) == {"complete": True, "events": events[:count]}
    postgres(events)
    assert read(**_scope(events[:-1])) == {"complete": False, "reason": "ladder_row_limit"}
    wide = [dict(e, padding="x" * 1024 * 1024) for e in events[:32]]
    postgres(wide)
    assert read(**_scope(wide)) == {"complete": False, "reason": "ladder_byte_limit"}


def test_alias_conflict_is_visible_to_reader(postgres):
    event = _history(1, False)[0]
    scope = _scope([event])
    alias = dict(event, runtime_binding_id=event["binding_id"])
    del alias["binding_id"]
    read = postgres([alias]).pool_risk_ladder_events
    assert read(**scope) == {"complete": True, "events": [alias]}
    for conflict in (dict(alias, binding_id="wrong"), dict(event, tenant_id="other",
                     metadata=dict(event["metadata"], tenant_id="tenant-dev"))):
        postgres([conflict])
        assert read(**scope) == {"complete": False, "reason": "ladder_identity_conflict"}


@pytest.fixture
def fake_reader(monkeypatch):
    pool, conn, cursor = MagicMock(), MagicMock(), MagicMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    conn.cursor = AsyncMock(return_value=cursor)
    cursor.fetch = AsyncMock()
    factory = AsyncMock(return_value=pool)
    monkeypatch.setattr(asyncpg, "create_pool", factory)
    _, source = build_postgres_event_reader("isolated")
    return source.pool_risk_ladder_events, factory, pool, conn, cursor


def _rows(events):
    return [
        dict(event_id=e["event_id"], event_type=e["event_type"], payload=json.dumps(e),
             created_at=datetime.fromisoformat(e["created_at"]), ingested_seq=n * 5,
             total=len(events), ordinal=n)
        for n, e in enumerate(events, 1)
    ]


def test_pages_share_snapshot_and_deadlines(fake_reader):
    read, factory, pool, conn, cursor = fake_reader
    events = _history(1, False)
    rows = _rows(events)
    cursor.fetch.side_effect = [rows[:2], rows[2:], []]
    assert read(**_scope(events)) == {"complete": True, "events": events}
    factory.assert_awaited_once_with("isolated", min_size=1, max_size=4, timeout=5.0)
    pool.acquire.assert_called_once_with(timeout=5.0)
    conn.transaction.assert_called_once_with(isolation="repeatable_read", readonly=True)
    assert conn.cursor.await_count == 1
    assert conn.cursor.await_args.kwargs == {"timeout": 5.0}
    assert cursor.fetch.await_count == 3
    for args, kwargs in cursor.fetch.await_args_list:
        assert args == (100,) and kwargs == {"timeout": 5.0}


def test_partial_or_broken_cursor_never_authorizes_replay(fake_reader):
    read, _, _, conn, cursor = fake_reader
    events = _history(0, True)
    rows = _rows(events)
    scope = _scope(events)
    for pages, reason in (
        ([[]], "ladder_page_gap"),
        ([rows[:3], rows[5:], []], "ladder_page_gap"),
        ([rows[:-1], []], "ladder_page_gap"),
        ([rows[:2], [dict(rows[2], total=3)], []], "ladder_page_gap"),
        ([rows[:2], asyncio.TimeoutError()], "ladder_timeout"),
        ([rows[:2], RuntimeError("private details")], "ladder_read_failed"),
        ([rows, RuntimeError("EOF unavailable")], "ladder_read_failed"),
    ):
        cursor.fetch.side_effect = pages
        assert read(**scope) == {"complete": False, "reason": reason}
    conn.cursor.side_effect = asyncio.TimeoutError()
    assert read(**scope) == {"complete": False, "reason": "ladder_timeout"}


def test_conflicting_identity_or_order_is_not_filtered_out(fake_reader):
    read, _, _, _, cursor = fake_reader
    events = _history(2, False)
    rows = _rows(events)
    first, second = events[:2]
    for bad in (
        dict(second, tenant_id="foreign"), dict(second, runtime_id="wrong"),
        dict(second, capital_pool_id="wrong"), dict(second, deployment_stage="live"),
        dict(second, correlation_envelope={"tenant_id": "foreign"}),
        dict(second, metadata={"paper_account": {"tenant_id": "foreign"}}),
        dict(second, metadata={"binding_id": "wrong"}),
        dict(second, metadata={"risk_policy_facts": "not an object"}),
        dict(second, binding_id=events[-1]["binding_id"], metadata={}),
        dict(second, event_id=first["event_id"], metadata={"risk_policy_facts": {"drawdown_warn": 0.2}}),
    ):
        cursor.fetch.side_effect = [_rows([first, bad, *events[2:]]), []]
        result = read(**_scope(events))
        assert not result["complete"] and set(result) == {"complete", "reason"}
    for change in (
        dict(event_type="heartbeat"), dict(event_id="other"), dict(payload="null"),
        dict(created_at=rows[-1]["created_at"]), dict(ingested_seq=None),
        dict(created_at=rows[0]["created_at"], ingested_seq=1,
             payload=json.dumps(dict(second, created_at=first["created_at"]))),
    ):
        cursor.fetch.side_effect = [[rows[0], dict(rows[1], **change), *rows[2:]], []]
        assert not read(**_scope(events))["complete"]


def test_missing_or_unbounded_scope_fails_before_sql(fake_reader):
    read, factory, *_ = fake_reader
    scope = _scope(_history(0, True))
    for bad in (
        dict(binding_ids=[]), dict(binding_ids=["old", "old"]), dict(binding_ids=[" "]),
        dict(binding_ids=[str(i) for i in range(65)]), dict(tenant_id=""), dict(tenant_id="tenant-capacity"),
        dict(runtime_id=None), dict(capital_pool_id=" "), dict(expected_event_bindings={}),
        dict(expected_event_bindings={"id": scope["binding_ids"][-1]}),
        dict(expected_event_bindings={str(i): "old" for i in range(5001)}),
    ):
        assert not read(**dict(scope, **bad))["complete"]
    factory.assert_not_called()
