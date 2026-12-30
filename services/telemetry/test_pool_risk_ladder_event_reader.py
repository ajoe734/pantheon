"""Read-only history for the existing paper pool summary upgrade."""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from scripts.disposable_container import PostgresUnavailable, postgres_container
from services.telemetry import main
from services.telemetry import pool_risk_snapshot as prs
from services.telemetry import runtime_summary
from services.telemetry import test_pool_risk_snapshot as snap
from services.telemetry import test_runtime_summary_facts_without_recompute as replay
from services.telemetry.ingest_svc import build_postgres_event_reader
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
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
                            records=[(e["event_id"], e["event_type"],
                                      datetime.fromisoformat(e.get("stored_at", e["created_at"])),
                                      json.dumps(e)) for e in events],
                        )
                    finally:
                        await conn.close()
                asyncio.run(insert())
                return source

            yield load
    except PostgresUnavailable as exc:
        pytest.skip(str(exc))


def _unsequenced(result):
    """A read without the ``ingested_seq`` every returned event carries, one distinct integer each."""
    out = dict(result)
    for key in ("events", "retained_events"):
        if key in out:
            sequences = [e["ingested_seq"] for e in out[key]]
            assert all(isinstance(n, int) for n in sequences) and len(set(sequences)) == len(sequences)
            out[key] = [{k: v for k, v in e.items() if k != "ingested_seq"} for e in out[key]]
    return out


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("idle", [True, False])
def test_multi_binding_read(postgres, index, idle):
    events = _history(index, idle)
    scope = _scope(events)
    foreign = dict(events[1], event_id="other", tenant_id="foreign")
    source = postgres([foreign, *reversed(events)])
    read = source.pool_risk_ladder_events
    result = read(**scope)
    assert _unsequenced(result) == {"complete": True, "events": events}
    policies = [e["metadata"].get("risk_policy_facts") for e in result["events"]]
    assert policies[:-20] == [None] * (3, 3, 7)[index]
    assert [p["risk_policy_version"] for p in policies[-20:]] == ["2.0"] * 6 + ["3.0"] * 14
    assert [p["drawdown_risk_off"] for p in policies[-20:]] == [None] * 6 + [0.05] * 14
    # The same pool still supports the existing account anchor query.
    anchors = source.paper_account_snapshot(scope["binding_ids"], "tenant-dev")
    assert anchors["complete"] and len(anchors["events"]) == (0 if idle else 3)
    assert _unsequenced(read(**dict(scope, expected_event_bindings=None))) == {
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
        assert _unsequenced(read(**scope)) == {"complete": True, "events": events}
    postgres(events[1:])
    assert read(**scope) == {"complete": False, "reason": "ladder_coverage_gap"}


def test_real_page_boundaries_and_limits(postgres):
    base = _history(0, True)[0]
    events = [dict(base, event_id=f"row-{n}", metadata={}) for n in range(5001)]
    for count in (100, 101, 5000):
        read = postgres(events[:count]).pool_risk_ladder_events
        assert _unsequenced(read(**_scope(events[:count]))) == {"complete": True, "events": events[:count]}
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
    assert _unsequenced(read(**scope)) == {"complete": True, "events": [alias]}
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
    assert _unsequenced(read(**_scope(events))) == {"complete": True, "events": events}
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


def _upgrade_case(tmp_path, index, idle, *, heartbeat=True):
    """The R34 history as the real b9495a9d writer stores it, plus its account-bearing heartbeat."""
    events = snap._hosted_shaped_history(index, idle, fill_count=0)
    for event in events:
        event["metadata"]["risk_policy_facts"] = dict(events[-1]["metadata"]["risk_policy_facts"])
    if heartbeat:
        last = events[-1]
        facts = last["metadata"].get("account_facts") or dict(
            initial_cash=100000.0, cash=99000.0, fill_count=1, ledger_revision=1)
        beat = dict(last, event_id="account-hb", event_type="heartbeat", metrics={},
                    created_at=last["created_at"].replace("T06:", "T07:"),
                    metadata={"runtime_binding_id": last["binding_id"], "account_facts": facts})
        events.append(beat)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    return events, path


def _load_inventory(path, events, inventory, through):
    """The production startup loader, reading the inventory file it is configured with."""
    entry = dict(
        _scope(events), expected_event_bindings={e["event_id"]: e["binding_id"] for e in inventory})
    if through is not None:
        entry["account_reads_covered_through"] = through
    file = path.with_name("inventory.json")
    file.write_text(json.dumps({"inventories": [entry]}), encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TELEMETRY_POOL_RISK_LADDER_EVENT_INVENTORY_PATH", str(file))
        return main._load_pool_risk_ladder_event_inventory()


def _upgrade(path, events, source, inventory, through):
    """One startup against the real reader and loader; returns the served summary."""
    lookup = None if inventory is None else _load_inventory(path, events, inventory, through)
    store = RuntimeSummaryProjectionStore(path=str(path))
    store.backfill_pool_risk_ladder_history(
        source,
        binding_store=snap._r8_catalog(
            events[0]["runtime_id"], events, pool=events[0]["capital_pool_id"]),
        expected_event_inventory=lookup,
    )
    served = store.get(events[0]["runtime_id"], tenant_id="tenant-dev")
    store.close()
    return served


_FRESH: dict[str, dict] = {}  # a replay of the same events is the same for every way of starting


def _fresh(tmp_path, events):
    key = json.dumps(events, sort_keys=True)
    if key in _FRESH:
        return copy.deepcopy(_FRESH[key])
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "fresh.json"))
    for event in events:
        store.project_event(copy.deepcopy(event))
    served = store.get(events[0]["runtime_id"], tenant_id="tenant-dev")
    store.close()
    _FRESH[key] = copy.deepcopy(served)
    return served


_RISK_KEYS = ("as_of", "equity", "cash", "peak_equity", "drawdown_pct", "drawdown_limit",
              "drawdown_utilisation", "ladder_state")


def _risk(served):
    return (
        [[row.get(key) for key in _RISK_KEYS] for row in served["pool_risk_snapshots"]],
        [[obs.get(key) for key in ("date", "drawdown", "drawdown_limit")]
         for obs in served["pool_observations"]],
        served["pool_drawdown_ladder_history"]["history_complete"],
    )


def _through(events):
    return max(e["created_at"] for e in events)


def _assert_probes(monkeypatch, served, fresh, events, *, passes):
    day = date.fromisoformat(fresh["pool_risk_snapshots"][-1]["as_of"])
    pool_policy = snap._pool_health_module()

    def health(summary):
        return pool_policy.pool_health([], {}, summary["pool_observations"], pool_policy.load_policy())

    checks = [c for c in (snap._load_daily_check(), snap._load_parent_acceptance_check()) if c]
    for check in checks:
        report, code = snap._run_daily_main(monkeypatch, check, served, health(served), day)
        assert (code == 0) is passes, report
    if passes:
        assert health(served) == health(fresh)


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("idle", [True, False])
def test_r34_proven_inventory_upgrade_matches_fresh_replay(
    postgres, tmp_path, monkeypatch, index, idle,
):
    events, path = _upgrade_case(tmp_path, index, idle)
    source = postgres(events)
    fresh = _fresh(tmp_path, events)
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
        observations = served["pool_observations"][-20:]
        assert served["pool_drawdown_ladder_history"]["history_complete"]
        assert len(observations) == 20 and all(
            o["drawdown_limit"] and o["drawdown"] is not None for o in observations)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


@pytest.mark.parametrize("missing", [
    "inventory", "old_inventory", "stale_coverage", "purged_heartbeat", "purged_snapshot",
])
@pytest.mark.parametrize("idle", [True, False])
def test_r34_unproven_account_reads_refuse_until_the_proof_is_supplied(
    postgres, tmp_path, monkeypatch, idle, missing,
):
    events, path = _upgrade_case(tmp_path, 0, idle)
    fresh = _fresh(tmp_path, events)
    purged = {"purged_heartbeat": events[-1], "purged_snapshot": events[-3]}.get(missing)
    source = postgres([e for e in events if e is not purged])
    inventory, through = events, _through(events)
    if missing == "inventory":
        inventory = None
    elif missing == "old_inventory":
        # The #9448 scope: it omits the heartbeat that is no longer retained and declares nothing.
        inventory, through = events[:-1], None
        source = postgres(events[:-1])
    elif missing == "stale_coverage":
        through = events[-2]["created_at"]
    for _ in range(2):
        served = _upgrade(path, events, source, inventory, through)
        assert all(r["drawdown_utilisation"] is None and r["peak_equity"] is None
                   for r in served["pool_risk_snapshots"])
    _assert_probes(monkeypatch, served, fresh, events, passes=False)

    source = postgres(events)
    served = _upgrade(path, events, source, events, _through(events))
    assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


def test_r34_account_heartbeat_is_read_and_a_plain_one_is_not(postgres, tmp_path):
    events, _ = _upgrade_case(tmp_path, 0, True)
    plain = dict(events[-1], event_id="plain-hb", metadata={})
    later = dict(plain, event_id="plain-hb-later", created_at="2026-12-24T08:00:00+00:00")
    early = dict(plain, event_id="plain-hb-early", created_at="2026-12-24T05:00:00+00:00")
    third = dict(plain, event_id="plain-hb-third", created_at="2026-12-24T09:00:00+00:00")
    result = postgres([early, *events, plain, later, third]).pool_risk_ladder_events(**_scope(events))
    # Two plain heartbeats after that day's close (one for a late write) besides the inventory.
    assert result["complete"] is True
    result = _unsequenced(result)
    assert [e for e in result["events"] if not e["event_id"].startswith("plain-hb")] == events
    assert [e["event_id"] for e in result["events"] if e not in events] == ["plain-hb", "plain-hb-later"]


@pytest.mark.parametrize("through", [5, "", "not-a-time", "2026-12-24T06:00:00", "2026-12-24T06:00:00." + "0" * 30 + "Z"])
def test_r34_malformed_coverage_declaration_rejects_the_inventory(tmp_path, through):
    events = _history(0, True)
    assert _load_inventory(tmp_path / "s.json", events, events, through) is None


@pytest.mark.parametrize("change,proven", [
    ({}, True),
    ({"last_heartbeat_at": "2026-12-24T08:00:00Z"}, False),
    ({"binding_id": "rtb-other"}, False),
    ({"_pool_risk_snapshot_rows": [{"pool_id": "pool-0", "as_of": "2026-01-02"}]}, False),
    ({"_pool_risk_account_facts": {"fill_count": 2}}, False),
])
def test_r34_replay_must_account_for_everything_stored(change, proven):
    replayed = {
        "capital_pool_id": "pool-0", "binding_id": "rtb-a",
        "_pool_risk_snapshot_rows": [{"pool_id": "pool-0", "as_of": "2026-12-24"}],
        "_pool_risk_account_facts": {"fill_count": 1},
    }
    stored = {**replayed, "last_heartbeat_at": "2026-12-24T07:00:00Z", **change}
    assert prs.replay_proves_account_reads(stored, replayed, "2026-12-24T07:00:00Z") is proven


def _r35_case(tmp_path, *, last_type="heartbeat"):
    """One-fill history whose last account read, after the last snapshot, lost 6500."""
    events = snap._hosted_shaped_history(0, True, fill_count=0)
    for event in events:
        meta = event["metadata"]
        meta["risk_policy_facts"] = dict(events[-1]["metadata"]["risk_policy_facts"])
        meta["account_facts"]["fill_count"] = 1
        meta["performance_telemetry"] = {"status": "unchanged", "fill_count": 1}
    last = events[-1]
    facts = copy.deepcopy(last["metadata"]["account_facts"])
    facts.update(ledger_revision=facts["ledger_revision"] + 1, cash=93500.0, realized_pnl=-6500.0)
    events.append(dict(
        last, event_id="account-hb", event_type=last_type, metrics={},
        created_at=last["created_at"].replace("T06:", "T07:"),
        metadata={"runtime_binding_id": last["binding_id"], "account_facts": facts}))
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    return events, path


@pytest.mark.parametrize("last_type", ["heartbeat", "runtime_state_snapshot"])
def test_r35_a_stored_read_the_evidence_never_made_is_not_overwritten(
    postgres, tmp_path, monkeypatch, last_type,
):
    events, path = _r35_case(tmp_path, last_type=last_type)
    fresh = _fresh(tmp_path, events)
    assert fresh["pool_risk_snapshots"][-1]["drawdown_utilisation"] == 1.3
    source = postgres(events[:-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events[:-1], events[-1]["created_at"])
        assert served["pool_risk_snapshots"][-1]["drawdown_utilisation"] is None
        assert served["pool_risk_snapshots"][-1]["cash"] == 93500.0
    _assert_probes(monkeypatch, served, fresh, events, passes=False)

    served = _upgrade(path, events, postgres(events), events, _through(events))
    assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


def test_r35_coverage_must_reach_every_replayed_event(postgres, tmp_path, monkeypatch):
    events, path = _upgrade_case(tmp_path, 0, True)
    older = [e for e in events if e["created_at"] < "2026-12-24"]
    snap._write_real_b9495a9d_summary(path.with_name("older.json"), older)
    path = path.with_name("older.json")
    fresh = _fresh(tmp_path, events)
    source = postgres(events[:-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events[:-1], _through(older))
        assert all(r["drawdown_utilisation"] is None for r in served["pool_risk_snapshots"])
    _assert_probes(monkeypatch, served, fresh, events, passes=False)


def test_r35_a_lineage_contradiction_keeps_the_refusals(postgres, tmp_path, monkeypatch):
    events, path = _upgrade_case(tmp_path, 0, True)
    source = postgres(events)
    fresh = _fresh(tmp_path, events)
    catalog = snap._r8_catalog(
        events[0]["runtime_id"], events, pool=events[0]["capital_pool_id"],
        eff_by_bid={events[-1]["binding_id"]: "2026-12-14T02:00:00Z"})
    for _ in range(2):
        store = RuntimeSummaryProjectionStore(path=str(path))
        stats = store.backfill_pool_risk_ladder_history(
            source, binding_store=catalog,
            expected_event_inventory=_load_inventory(path, events, events, _through(events)))
        served = store.get(events[0]["runtime_id"], tenant_id="tenant-dev")
        store.close()
        assert stats["verified"] == 0
        assert all(r["drawdown_utilisation"] is None for r in served["pool_risk_snapshots"])
    _assert_probes(monkeypatch, served, fresh, events, passes=False)


@pytest.mark.parametrize("today_only", [False, True])
@pytest.mark.parametrize("idle", [True, False])
def test_r35_the_plain_heartbeat_after_a_close_completes_that_day(
    postgres, tmp_path, monkeypatch, idle, today_only,
):
    events, path = _upgrade_case(tmp_path, 0, idle, heartbeat=False)
    last = events[-1]
    plain = dict(last, event_id="plain-hb", event_type="heartbeat", metrics={},
                 metadata={"runtime_binding_id": last["binding_id"]})
    if today_only:
        del events[-1]
    else:
        last["created_at"] = last["created_at"].replace("T06:", "T01:")
    events.append(plain)
    snap._write_real_b9495a9d_summary(path.with_name("plain.json"), events)
    path = path.with_name("plain.json")
    fresh = _fresh(tmp_path, events)
    source = postgres(events)
    listed = events[:-1]
    for _ in range(2):
        served = _upgrade(path, events, source, listed, _through(events))
        assert _risk(served) == _risk(fresh)
    # A valuation read before the close is no owner valuation, fresh or upgraded.
    _assert_probes(monkeypatch, served, fresh, events, passes=idle)


@pytest.mark.parametrize("through", [
    "2026-12-24X07:00:00Z", "9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00",
    "2026-12-24 07:00:00Z", "2026-12-24T07:00:00+0800", "2026-12-24T07:00Z",
])
def test_r35_coverage_time_is_strict_rfc3339_within_utc_range(tmp_path, through):
    events = _history(0, True)
    assert _load_inventory(tmp_path / "s.json", events, events, through) is None


def _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed, *, passes=True):
    """An inventory missing a real event refuses, and supplying it later matches a fresh replay."""
    fresh = _fresh(tmp_path, events)
    source = postgres(listed)
    for _ in range(2):
        served = _upgrade(path, events, source, listed, _through(events))
        _assert_probes(monkeypatch, served, fresh, events, passes=False)
    source = postgres(events)
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=passes)


@pytest.mark.parametrize("idle", [True, False])
def test_r36_retired_policy_the_evidence_contradicts_is_kept(postgres, tmp_path, monkeypatch, idle):
    events = snap._hosted_shaped_history(0, idle, fill_count=1)
    late = next(e for e in events if e["created_at"].startswith("2026-12-03"))
    early = copy.deepcopy(late)
    early.update(event_id="pre-close", created_at="2026-12-03T05:31:00Z")
    if idle:
        early["metadata"]["account_facts"]["ledger_revision"] -= 1
    late["metadata"]["risk_policy_facts"] = dict(events[-1]["metadata"]["risk_policy_facts"])
    events.insert(events.index(late), early)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    listed = [e for e in events if e is not late]
    # The day's own 05:31Z read states no limit, so even the fresh replay is refused by both probes.
    _assert_refused_then_recovered(
        postgres, tmp_path, monkeypatch, events, path, listed, passes=False)


def _r36_loss(events, day, **facts):
    """A copy of ``day``'s close one hour later, after the account lost 6500."""
    close = next(e for e in events if e["created_at"].startswith(day))
    event = copy.deepcopy(close)
    event.update(event_id=f"loss-{day}", created_at=close["created_at"].replace("T06:", "T07:"))
    return event


@pytest.mark.parametrize("idle", [True, False])
def test_r36_an_amount_seen_on_an_earlier_day_is_no_proof(postgres, tmp_path, monkeypatch, idle):
    events = snap._hosted_shaped_history(0, idle, fill_count=1)
    for event in events:
        event["metadata"]["risk_policy_facts"] = dict(events[-1]["metadata"]["risk_policy_facts"])
    added = []
    for day in ("2026-12-18", "2026-12-23") if idle else ("2026-12-23",):
        event = _r36_loss(events, day)
        if idle:
            account = event["metadata"]["account_facts"]
            account.update(ledger_revision=account["ledger_revision"] + 1, cash=93500.0,
                           realized_pnl=-6500.0)
            event.update(event_type="heartbeat", metrics={},
                         metadata={"runtime_binding_id": event["binding_id"], "account_facts": account})
        else:
            event["metrics"].update(portfolio_value=93500.0, cash=92500.0, pnl=-6500.0)
        events.append(event)
        added.append(event)
    events.sort(key=lambda e: e["created_at"])
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    listed = [e for e in events if e is not added[-1]]
    _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed)


@pytest.mark.parametrize("idle", [True, False])
@pytest.mark.parametrize("beat", ["rollover", "fills"])
def test_r36_a_heartbeat_that_moves_the_valuation_is_read(postgres, tmp_path, monkeypatch, idle, beat):
    events, _ = _upgrade_case(tmp_path, 0, idle, heartbeat=False)
    day = "2026-12-14" if beat == "rollover" else "2026-12-24"
    close = next(e for e in events if e["created_at"].startswith(day))
    metadata = {"runtime_binding_id": close["binding_id"]}
    if beat == "rollover":
        metadata["runtime_binding_effective_at"] = close["metadata"].pop("runtime_binding_effective_at")
    else:
        metadata["performance_telemetry"] = {"fill_count": 1, "status": "unchanged"}
    hb = dict(close, event_id=f"{beat}-hb", event_type="heartbeat", metrics={}, metadata=metadata,
              created_at=f"{day}T0{2 if beat == 'rollover' else 1}:00:00+00:00")
    events.insert(events.index(close), hb)
    path = tmp_path / "moved.json"
    snap._write_real_b9495a9d_summary(path, events)
    fresh = _fresh(tmp_path, events)
    source = postgres(events)
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
        assert served.get("ledger_fill_count") == fresh.get("ledger_fill_count")
    if beat == "rollover" or idle:
        _assert_probes(monkeypatch, served, fresh, events, passes=True)


def _r36_retired_case(tmp_path, idle, *, fill_count=1, early_facts=True):
    """R36: the 12/03 06Z read that alone states v3 is stored but not listed."""
    events = snap._hosted_shaped_history(0, idle, fill_count=fill_count)
    late = next(e for e in events if e["created_at"].startswith("2026-12-03"))
    early = copy.deepcopy(late)
    early.update(event_id="pre-close", created_at="2026-12-03T05:31:00Z")
    if idle:
        early["metadata"]["account_facts"]["ledger_revision"] -= 1
    if not early_facts:
        del early["metadata"]["risk_policy_facts"]
    late["metadata"]["risk_policy_facts"] = dict(events[-1]["metadata"]["risk_policy_facts"])
    events.insert(events.index(late), early)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    return events, path, [e for e in events if e is not late]


@pytest.mark.parametrize("change", [dict(fill_count=0), dict(early_facts=False)])
def test_r37_a_never_filled_or_silent_day_is_no_proof_of_a_carry(postgres, tmp_path, monkeypatch, change):
    events, path, listed = _r36_retired_case(tmp_path, True, **change)
    _assert_refused_then_recovered(
        postgres, tmp_path, monkeypatch, events, path, listed, passes=False)


@pytest.mark.parametrize("idle", [True, False])
@pytest.mark.parametrize("source_kind", ["retained", "none"])
def test_r37_a_start_without_inventory_keeps_the_stored_policy(
    postgres, tmp_path, monkeypatch, idle, source_kind,
):
    events, path, listed = _r36_retired_case(tmp_path, idle)
    source = postgres(listed) if source_kind == "retained" else MagicMock(
        pool_risk_ladder_events=MagicMock(return_value=None))
    _upgrade(path, events, source, None, None)
    _assert_refused_then_recovered(
        postgres, tmp_path, monkeypatch, events, path, listed, passes=False)


@pytest.mark.parametrize("early", ["04:00", "05:31"])
@pytest.mark.parametrize("idle", [True, False])
def test_r37_an_earlier_equal_amount_cannot_form_the_close(postgres, tmp_path, monkeypatch, idle, early):
    events = snap._hosted_shaped_history(0, idle, fill_count=1)
    for event in events:
        event["metadata"]["risk_policy_facts"] = dict(events[-1]["metadata"]["risk_policy_facts"])
    close = next(e for e in events if e["created_at"].startswith("2026-12-23"))
    added = []
    for at, step in ((early, -1), ("07:00", 1)):
        event = copy.deepcopy(close)
        event.update(event_id=f"loss-{step}", created_at=f"2026-12-23T{at}:00Z")
        if idle:
            event["metadata"]["account_facts"]["ledger_revision"] += step
            event["metadata"]["account_facts"].update(cash=93500.0, realized_pnl=-6500.0)
        else:
            event["metrics"].update(portfolio_value=93500.0, cash=92500.0, pnl=-6500.0)
        added.append(event)
    events = sorted(events + added, key=lambda e: e["created_at"])
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    listed = [e for e in events if e is not added[-1]]
    _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed)


def test_r37_a_late_stamped_valuation_counts_for_its_own_day(postgres, tmp_path, monkeypatch):
    events = snap._hosted_shaped_history(0, False, fill_count=1)
    for event in events:
        event["metadata"]["risk_policy_facts"] = dict(events[-1]["metadata"]["risk_policy_facts"])
    next(e for e in events if e["created_at"].startswith("2026-12-23"))["created_at"] = "2026-12-24T01:00:00Z"
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    fresh = _fresh(tmp_path, events)
    source = postgres(events)
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


def _r38_history(idle):
    """Every stated policy is v3 (.05/.025); returns the events and the 12/18 close."""
    events = snap._hosted_shaped_history(0, idle, fill_count=1)
    v3 = events[-1]["metadata"]["risk_policy_facts"]
    for event in events:
        event["metadata"]["risk_policy_facts"] = dict(v3)
    return events, next(e for e in events if e["created_at"].startswith("2026-12-18"))


def _r38_again(close, at, event_id):
    event = copy.deepcopy(close)
    event.update(event_id=event_id, created_at=f"2026-12-18T{at}:00Z")
    return event


def _r38_omitted(postgres, tmp_path, monkeypatch, events, omitted, **kwargs):
    events = sorted(events + [omitted], key=lambda e: e["created_at"])
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    listed = [e for e in events if e is not omitted]
    _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed, **kwargs)


@pytest.mark.parametrize("idle", [True, False])
@pytest.mark.parametrize("seen_on", ["2026-12-02", "2026-12-16"])
def test_r38_an_older_equal_limit_does_not_excuse_an_omitted_policy_read(
    postgres, tmp_path, monkeypatch, idle, seen_on,
):
    events, close = _r38_history(idle)
    if not idle:
        close["metrics"].update(portfolio_value=96600.0, cash=95600.0, pnl=-3400.0)
    v4 = dict(close["metadata"]["risk_policy_facts"], risk_policy_version="4.0",
              risk_policy_digest="4" * 64, drawdown_risk_off=0.03, drawdown_warn=0.015)
    next(e for e in events if e["created_at"].startswith(seen_on))["metadata"]["risk_policy_facts"] = dict(v4)
    late = _r38_again(close, "07:00", "late-policy")
    late["metadata"]["risk_policy_facts"] = dict(v4)
    _r38_omitted(postgres, tmp_path, monkeypatch, events, late)


@pytest.mark.parametrize("shape", ["heartbeat", "one_revision"])
def test_r38_a_later_read_of_the_day_supersedes_an_earlier_equal_amount(
    postgres, tmp_path, monkeypatch, shape,
):
    events, close = _r38_history(True)
    revision = close["metadata"]["account_facts"]["ledger_revision"]
    early, late = _r38_again(close, "05:31", "early-loss"), _r38_again(close, "07:00", "late-loss")
    for event, step in ((early, -1), (late, 1)):
        event["metadata"]["account_facts"].update(cash=93500.0, realized_pnl=-6500.0)
        if shape == "heartbeat":
            event["metadata"]["account_facts"]["ledger_revision"] = revision + step
    if shape == "heartbeat":
        close.update(event_type="heartbeat", metrics={}, metadata={
            "runtime_binding_id": close["binding_id"],
            "account_facts": close["metadata"]["account_facts"]})
    events.insert(events.index(close), early)
    _r38_omitted(postgres, tmp_path, monkeypatch, events, late)


def test_r38_an_equal_equity_does_not_prove_the_closing_valuation(postgres, tmp_path, monkeypatch):
    events, close = _r38_history(False)

    def holding(event, cash, quantity):
        event["metrics"].update(portfolio_value=100900.0, cash=cash, pnl=900.0)
        event["metadata"].update(ledger_cash=cash, position_facts=[
            {"symbol": "2330", "quantity": quantity, "notional": 1000.0 * quantity}])

    holding(close, 99900.0, 1)
    late = _r38_again(close, "07:00", "late-close")
    holding(late, 98900.0, 2)
    _r38_omitted(postgres, tmp_path, monkeypatch, events, late)


@pytest.mark.parametrize("field, value", [
    ("risk_policy_id", "x" * 8000), ("risk_policy_version", "x" * 8000),
    ("risk_policy_digest", "x" * 8000),
    # Within the cap as UTF-8, past it once the store escapes it.
    ("risk_policy_id", "中" * 21), ("risk_policy_version", "\x01" * 16),
])
def test_r38_an_oversized_stored_policy_is_not_saved_again(postgres, tmp_path, field, value):
    events = snap._hosted_shaped_history(0, True, fill_count=1)
    events[-3]["metadata"]["risk_policy_facts"][field] = value
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    for _ in range(2):
        _upgrade(path, events, MagicMock(
            pool_risk_ladder_events=MagicMock(return_value=None)), None, None)
    stored = next(iter(json.loads(path.read_text(encoding="utf-8")).values()))
    kept = [r[prs._PRE_QUARANTINE_KEY] for r in stored[prs.ROWS_KEY] if prs._PRE_QUARANTINE_KEY in r]
    assert any(k.get("oversize") for k in kept)
    assert json.dumps(value)[1:-1] not in json.dumps(kept)


def _boot_without_inventory(path, events):
    _upgrade(path, events, MagicMock(pool_risk_ladder_events=MagicMock(return_value=None)), None, None)


def _no_limit(event):
    event["metadata"]["risk_policy_facts"].update(drawdown_risk_off=None, drawdown_warn=None)


def _v4(event):
    event["metadata"]["risk_policy_facts"].update(
        risk_policy_version="4.0", risk_policy_digest="4" * 64,
        drawdown_risk_off=0.03, drawdown_warn=0.015)


@pytest.mark.parametrize("boot_first", [True, False])
@pytest.mark.parametrize("idle, repeated", [(False, False), (True, True), (True, False)])
def test_r40_an_omitted_read_without_a_limit_is_not_excused(
    postgres, tmp_path, monkeypatch, idle, repeated, boot_first,
):
    events, close = _r38_history(idle)
    if repeated:
        events.append(_r38_again(close, "06:30", "same"))
    late = _r38_again(close, "07:00", "no-limit")
    _no_limit(late)
    events = sorted(events + [late], key=lambda e: e["created_at"])
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    if boot_first:
        _boot_without_inventory(path, events)
    # The day's last read states no limit, so the fresh replay is refused by both probes too.
    _assert_refused_then_recovered(
        postgres, tmp_path, monkeypatch, events, path,
        [e for e in events if e is not late], passes=False)


@pytest.mark.parametrize("boot_first", [True, False])
def test_r40_a_repeated_limit_does_not_hide_an_omitted_write(
    postgres, tmp_path, monkeypatch, boot_first,
):
    events, close = _r38_history(True)
    early, repeat, late = (_r38_again(close, at, at) for at in ("05:31", "06:30", "07:00"))
    _v4(early)
    _v4(late)
    events = sorted(events + [early, repeat, late], key=lambda e: e["created_at"])
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    if boot_first:
        _boot_without_inventory(path, events)
    _assert_refused_then_recovered(
        postgres, tmp_path, monkeypatch, events, path, [e for e in events if e is not late])


@pytest.mark.parametrize("boot_first", [True, False])
@pytest.mark.parametrize("shape, early_at", [
    ("policy", "05:31"), ("active_amount", "05:31"), ("idle_amount", "05:31"), ("idle_amount", "04:00"),
])
def test_r40_a_complete_inventory_delivered_out_of_order_is_accepted(
    postgres, tmp_path, monkeypatch, shape, early_at, boot_first,
):
    events, close = _r38_history(shape == "idle_amount")
    early = _r38_again(close, early_at, "early")
    if shape == "policy":
        _v4(close)
    elif shape == "active_amount":
        close["metrics"].update(portfolio_value=93500.0, cash=92500.0, pnl=-6500.0)
    else:
        early["metadata"]["account_facts"]["ledger_revision"] -= 1
        close["metadata"]["account_facts"].update(cash=93500.0, realized_pnl=-6500.0)
    at = events.index(close)
    events.insert(at, early)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events[:at] + [close, early] + events[at + 2:])
    if boot_first:
        _boot_without_inventory(path, events)
    fresh = _fresh(tmp_path, events)
    source = postgres(events[::-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


def _r41_cases():
    """Codex's #9452 @1603cf0e findings: ``(events, omitted, passes)``; no omission is a complete inventory."""
    def heartbeat(early_policy, omitted_policy):
        events, close = _r38_history(False)
        early, late = _r38_again(close, "05:31", "early"), _r38_again(close, "07:00", "late")
        early_policy(early)
        early_policy(late)
        omitted_policy(close)
        beat = _r38_again(close, "08:00", "beat")
        beat.update(event_type="heartbeat", metrics={}, metadata={})
        beat.pop("pnl_as_of", None)
        return events + [early, late, beat], late

    def idle_then_valued():
        events, close = _r38_history(True)
        early = _r38_again(close, "05:31", "early")
        _v4(early)
        early["metadata"]["account_facts"]["ledger_revision"] -= 1
        valued = next(e for e in _r38_history(False)[0] if e["created_at"].startswith("2026-12-18"))
        return events + [early, _r38_again(valued, "06:30", "valued")]

    def alternating():
        events, close = _r38_history(False)
        burst = []
        for n in range(66):
            event = copy.deepcopy(close)
            event.update(event_id=f"burst-{n}", created_at=f"2026-12-18T06:{n // 60:02d}:{n % 60:02d}Z")
            if not n % 2:
                _v4(event)
            burst.append(event)
        return [e for e in events if e is not close] + burst, burst[0]

    return {
        "heartbeat_no_limit": lambda: (*heartbeat(_no_limit, lambda e: None), False),
        "heartbeat_v4": lambda: (*heartbeat(_v4, lambda e: None), None),
        "idle_then_valued": lambda: (idle_then_valued(), None, True),
        "past_the_old_search": lambda: (*alternating(), None),
    }


@pytest.mark.parametrize("boot_first", [True, False])
@pytest.mark.parametrize("case", sorted(_r41_cases()))
def test_r41_only_writes_the_older_writer_could_make_explain_a_row(
    postgres, tmp_path, monkeypatch, case, boot_first,
):
    events, omitted, passes = _r41_cases()[case]()
    events = sorted(events, key=lambda e: e["created_at"])
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    if boot_first:
        _boot_without_inventory(path, events)
    fresh = _fresh(tmp_path, events)
    if omitted is None:
        source = postgres(events)
        for _ in range(2):
            served = _upgrade(path, events, source, events, _through(events))
            assert _risk(served) == _risk(fresh)
        _assert_probes(monkeypatch, served, fresh, events, passes=passes)
        return
    listed = [e for e in events if e is not omitted]
    source = postgres(listed)
    for _ in range(2):
        served = _upgrade(path, events, source, listed, _through(events))
        assert not served["pool_drawdown_ladder_history"]["history_complete"], served["pool_observations"][-1]
    _assert_probes(monkeypatch, served, fresh, events, passes=False)
    source = postgres(events)
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
    # 66 alternating writes are recoverable too: their count, not their permutations, costs the search.
    assert _risk(served) == _risk(fresh)
    if passes is not None:
        _assert_probes(monkeypatch, served, fresh, events, passes=passes)


def test_r41_repeated_writes_cost_one_shared_search_per_day():
    """23 days of 8 alternating writes: warmed once, and every later judgement reuses the searches."""
    events, _ = _r38_history(False)
    burst = []
    for close in events:
        for minute in range(8):
            event = copy.deepcopy(close)
            event.update(event_id=f"{close['event_id']}-{minute}",
                         created_at=f"{close['created_at'][:10]}T06:{minute:02d}:00Z")
            if minute % 2:
                _v4(event)
            burst.append(event)
    prs._day_end_states.cache_clear()
    prs.warm_legacy_writes(burst)
    searched = prs._day_end_states.cache_info().misses
    end_states = prs._legacy_row_revisions(burst)[2]
    days = {event["created_at"][:10] for event in burst}
    assert all(end_states(day)[1] and max(n for _, n, _ in end_states(day)[0]) == 8 for day in days)
    # Each day: its own orders, those after a late arrival, and two per candidate late write.
    assert len(days) <= searched <= len(days) * (2 + 2 * prs._LEGACY_LATE)
    assert searched == prs._day_end_states.cache_info().misses


@pytest.mark.parametrize("boot_first", [True, False])
def test_r41_past_the_search_bound_an_unprovable_row_stays_incomplete(postgres, tmp_path, monkeypatch, boot_first):
    """Unsearched, only the in-order arrival proves the row: an omitted write refuses, the full list recovers."""
    monkeypatch.setattr(prs, "_LEGACY_SEARCH_STEPS", 4)
    prs._day_end_states.cache_clear()
    events, omitted, _ = _r41_cases()["past_the_old_search"]()
    events = sorted(events, key=lambda e: e["created_at"])
    assert not prs._legacy_row_revisions(events)[2]("2026-12-18")[1]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, events)
    if boot_first:
        _boot_without_inventory(path, events)
    try:
        _assert_refused_then_recovered(
            postgres, tmp_path, monkeypatch, events, path, [e for e in events if e is not omitted])
    finally:
        prs._day_end_states.cache_clear()


def _r42_beat(close, at, event_id, **metadata):
    """A plain heartbeat of the close's binding and day."""
    beat = _r38_again(close, at, event_id)
    beat.update(event_type="heartbeat", metrics={},
                metadata={"runtime_binding_id": close["binding_id"], **metadata})
    beat.pop("pnl_as_of", None)
    return beat


def _r42_omitted_cases():
    """Codex's #9452 @ff3c47b947 findings 1 and 2: ``(arrivals, omitted)``."""
    def rank_two():
        events, close = _r38_history(False)
        again, four, late = (_r38_again(close, at, at) for at in ("06:15", "06:30", "07:00"))
        _v4(four)
        _no_limit(late)
        at = events.index(close) + 1
        return events[:at] + [again, late, four] + events[at:], late

    def new_binding():
        idle, _ = _r38_history(True)
        events, _ = _r38_history(False)
        switch = next(e for e in events if e["created_at"].startswith("2026-12-14"))
        late = copy.deepcopy(switch)
        late.update(event_id="no-limit", created_at="2026-12-14T07:00:00Z")
        _no_limit(late)
        beat = _r42_beat(switch, "05:31", "switch-beat",
                         runtime_binding_effective_at="2026-12-14T01:00:00Z")
        beat["created_at"] = "2026-12-14T05:31:00Z"
        return ([e for e in idle if e["created_at"] < "2026-12-14"] + [beat, late, switch]
                + [e for e in events if e["created_at"] >= "2026-12-15"], late)

    return {"rank_two": rank_two, "new_binding": new_binding}


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", sorted(_r42_omitted_cases()))
def test_r42_one_reachable_state_of_the_bound_account_explains_a_row(
    postgres, tmp_path, monkeypatch, case, start,
):
    arrivals, omitted = _r42_omitted_cases()[case]()
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    listed = [e for e in events if e is not omitted]
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(listed), None, None)
    _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed, passes=False)


def _r42_complete_cases():
    """Findings 3 and 4: ``arrivals`` of a complete inventory."""
    def carried_over(shape):
        events, close = _r38_history(True)
        prior = next(e for e in events if e["created_at"].startswith("2026-12-17"))
        early = copy.deepcopy(prior)
        early.update(event_id="early", created_at="2026-12-17T05:31:00Z")
        early["metadata"]["account_facts"]["ledger_revision"] -= 1
        if shape == "amount":
            early["metadata"]["account_facts"].update(cash=93500.0, realized_pnl=-6500.0)
        else:
            _v4(early)
        later = []
        if shape == "policy_then_valued":
            valued = next(e for e in _r38_history(False)[0] if e["created_at"].startswith("2026-12-18"))
            later = [_r38_again(valued, "07:00", "valued")]
        at = events.index(prior) + 1
        events[at:at] = [early]
        at = events.index(close)
        events[at:at + 1] = [_r42_beat(close, "05:31", "beat"), close, *later]
        return events

    def witnesses(valued):
        events, close = _r38_history(True)
        state = _r38_again(close, "04:00", "pre-close")
        _v4(state)
        state["metadata"]["account_facts"]["ledger_revision"] -= 1
        if valued:
            close_at = next(e for e in _r38_history(False)[0] if e["created_at"].startswith("2026-12-18"))
            last = _r38_again(close_at, "06:00", "valued")
        else:
            last = close
        at = events.index(close)
        events[at:at + 1] = [_r42_beat(close, "05:31", "beat-1"), state,
                             _r42_beat(close, "05:45", "beat-2"), last]
        return events

    return {
        "carried_policy": lambda: carried_over("policy"),
        "carried_amount": lambda: carried_over("amount"),
        "carried_policy_then_valued": lambda: carried_over("policy_then_valued"),
        "two_witnesses_idle": lambda: witnesses(False),
        "two_witnesses_valued": lambda: witnesses(True),
    }


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", sorted(_r42_complete_cases()))
def test_r42_a_complete_inventory_explains_what_earlier_arrivals_left(
    postgres, tmp_path, monkeypatch, case, start,
):
    arrivals = _r42_complete_cases()[case]()
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(events), None, None)
    fresh = _fresh(tmp_path, events)
    source = postgres(events[::-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


def _r43_cases():
    """Codex's #9452 @086bc15aba cases: ``(arrivals, omitted)``; omitted is None when the list is complete."""
    def idle_snapshot(close, at, event_id, revision):
        event = copy.deepcopy(next(
            e for e in _r38_history(True)[0] if e["created_at"][:10] == close["created_at"][:10]))
        event.update(event_id=event_id, created_at=f"{close['created_at'][:10]}T{at}:00Z")
        facts = event["metadata"]["account_facts"]
        if revision is _MISSING:
            facts.pop("ledger_revision", None)
        else:
            facts["ledger_revision"] = revision
        return event

    def unpublished(revision):
        events, close = _r38_history(False)
        idle = idle_snapshot(close, "05:31", "idle-book", revision)
        late = _r38_again(close, "07:00", "no-limit")
        _no_limit(late)
        at = events.index(close)
        events[at:at + 1] = [idle, late, close]
        return events, late

    def older_book():
        events, close = _r38_history(False)
        prior = next(e for e in events if e["created_at"].startswith("2026-12-17"))
        flat_revision = next(
            e for e in _r38_history(True)[0] if e["created_at"][:10] == prior["created_at"][:10]
        )["metadata"]["account_facts"]["ledger_revision"]
        held = idle_snapshot(prior, "05:00", "held-book", flat_revision + 50)
        held["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 1, "notional": 1000}]
        events.insert(events.index(prior), held)
        idle = idle_snapshot(close, "05:31", "idle-book", flat_revision + 49)
        late = _r38_again(close, "07:00", "no-limit")
        _no_limit(late)
        at = events.index(close)
        events[at:at + 1] = [idle, late, close]
        return events, late

    def interleaved(pre_close):
        events, close = _r38_history(True)
        prior = next(e for e in events if e["created_at"].startswith("2026-12-17"))
        state = _r38_again(close, "04:00", "pre-close")
        state["metadata"]["account_facts"]["ledger_revision"] -= 1
        delayed = copy.deepcopy(prior)
        delayed.update(event_id="delayed", created_at="2026-12-17T05:31:00Z")
        delayed["metadata"]["account_facts"]["ledger_revision"] -= 1
        _v4(delayed)
        at = events.index(close)
        events[at:at + 1] = ([state] if pre_close else []) + [
            _r42_beat(close, "05:31", "beat-1"), delayed, _r42_beat(close, "05:45", "beat-2"), close]
        return events, None

    def carried(flip):
        events, close = _r38_history(True)
        prior = next(e for e in events if e["created_at"].startswith("2026-12-17"))
        other = copy.deepcopy(prior)
        other.update(event_id="v4", created_at="2026-12-17T05:31:00Z")
        other["metadata"]["account_facts"]["ledger_revision"] -= 1
        _v4(other)
        late = _r38_again(close, "07:00", "x")
        _no_limit(late)
        at = events.index(prior)
        events[at:at + 1] = [prior, other] if flip else [other, prior]
        at = events.index(close)
        events[at:at + 1] = [late, _r42_beat(close, "05:31", "warm"), close]
        return events, late

    return {
        "no_ledger_revision": lambda: unpublished(_MISSING),
        "null_ledger_revision": lambda: unpublished(None),
        "older_book": older_book,
        "delayed_day_with_pre_close": lambda: interleaved(True),
        "delayed_day_beats_only": lambda: interleaved(False),
        "carried_digest": lambda: carried(False),
        "carried_digest_flipped": lambda: carried(True),
    }


_MISSING = object()


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", sorted(_r43_cases()))
def test_r43_older_writer_publication_order_and_digest(postgres, tmp_path, monkeypatch, case, start):
    arrivals, omitted = _r43_cases()[case]()
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    listed = [e for e in events if e is not omitted]
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(listed), None, None)
    if omitted is None:
        fresh = _fresh(tmp_path, events)
        source = postgres(events[::-1])
        for _ in range(2):
            served = _upgrade(path, events, source, events, _through(events))
            assert _risk(served) == _risk(fresh)
        _assert_probes(monkeypatch, served, fresh, events, passes=True)
    else:
        _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed, passes=False)


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", ["delayed_day_beats_only", "delayed_day_with_pre_close"])
def test_r44_an_unlisted_late_write_is_not_assumed(postgres, tmp_path, monkeypatch, case, start):
    """The stored row needs the previous day's late write; without it in the list the history stays refused."""
    arrivals, _ = _r43_cases()[case]()
    omitted = next(e for e in arrivals if e["event_id"] == "delayed")
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    listed = [e for e in events if e is not omitted]
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(listed), None, None)
    _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed)


def _r44_cases(idle=False):
    """Codex's #9452 @de35367f82 valued rows: ``(arrivals, omitted)``; omitted is empty when the list is complete."""
    def base():
        events, a = _r38_history(idle)
        x, b1, b2 = (_r38_again(a, at, name) for at, name in (("07:00", "x"), ("06:25", "b1"), ("06:40", "b2")))
        _no_limit(x)
        _v4(b1)
        _v4(b2)
        return events, a, x, b1, b2

    def put(events, a, day):
        at = events.index(a)
        return events[:at] + day + events[at + 1:]

    def flat_then_valued():
        events, a, x, _, _ = base()
        a4 = copy.deepcopy(a)
        _v4(a4)
        flat = copy.deepcopy(next(e for e in _r38_history(True)[0] if e["created_at"].startswith("2026-12-18")))
        flat.update(event_id="y", created_at="2026-12-18T05:31:00Z")
        return put(events, a, [x, a4, flat]), [x]

    def valued_then_valued():
        events, a, x, b1, b2 = base()
        return put(events, a, [a, x, b1, b2]), [x]

    def current_digest(gross_limit):
        def case():
            events, a, x, b1, b2 = base()
            a2, b0 = _r38_again(a, "06:10", "a2"), _r38_again(b1, "06:50", "b0")
            b0["metadata"]["risk_policy_facts"]["gross_limit"] = gross_limit
            return put(events, a, [x, b1, b2, a, a2, b0]), [x, b0]
        return case

    return {
        "flat_then_valued": flat_then_valued,
        "valued_then_valued": valued_then_valued,
        "current_digest_no_gross_limit": current_digest(None),
        "current_digest_other_gross_limit": current_digest(1.5),
    }


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", sorted(_r44_cases()))
def test_r44_one_order_explains_a_valued_row_and_the_row_it_replaced(
    postgres, tmp_path, monkeypatch, case, start,
):
    arrivals, omitted = _r44_cases()[case]()
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    listed = [e for e in events if e not in omitted]
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(listed), None, None)
    # The day's last read states no limit, so the fresh replay is refused by both probes too.
    _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed, passes=False)


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", sorted(_r44_cases()))
def test_r44_a_valued_day_without_the_unlisted_write_is_accepted(
    postgres, tmp_path, monkeypatch, case, start,
):
    """The same arrivals where the omitted writes never happened: the list is complete."""
    arrivals, omitted = _r44_cases()[case]()
    arrivals = [e for e in arrivals if e not in omitted]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(events), None, None)
    fresh = _fresh(tmp_path, events)
    source = postgres(events[::-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


def _r46_cases():
    """Codex's #9452 @2339e251e8 flat rows: ``(arrivals, omitted)``; omitted is empty when the list is complete."""
    def burst(count, unlisted):
        def case():
            events, a = _r38_history(True)
            copies = [_r38_again(a, f"06:{n // 60:02d}", f"a{n}") for n in range(count)]
            for n, event in enumerate(copies):
                event["created_at"] = f"2026-12-18T06:{n // 60:02d}:{n % 60:02d}Z"
            x, b1, b2 = (_r38_again(a, at, name) for at, name in (("07:00", "x"), ("05:31", "b1"), ("06:50", "b2")))
            _no_limit(x)
            _v4(b1)
            _v4(b2)
            at = events.index(a)
            day = [*copies, *([x] if unlisted else []), b1, b2]
            return events[:at] + day + events[at + 1:], [x] if unlisted else []
        return case

    return {
        "idle_no_gross_limit": _r44_cases(idle=True)["current_digest_no_gross_limit"],
        "idle_other_gross_limit": _r44_cases(idle=True)["current_digest_other_gross_limit"],
        **{f"burst_{n}_{'omitted' if unlisted else 'complete'}": burst(n, unlisted)
           for n in (2, 12, 65) for unlisted in (True, False)},
    }


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", sorted(_r46_cases()))
def test_r46_one_order_explains_a_flat_row_and_both_its_digests(
    postgres, tmp_path, monkeypatch, case, start,
):
    arrivals, omitted = _r46_cases()[case]()
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    listed = [e for e in events if e not in omitted]
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(listed), None, None)
    if omitted:
        # The day's last read states no limit, so the fresh replay is refused by both probes too.
        _assert_refused_then_recovered(postgres, tmp_path, monkeypatch, events, path, listed, passes=False)
        return
    fresh = _fresh(tmp_path, events)
    source = postgres(events[::-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


def _r47_cases():
    """Codex's #9452 @ee73829525 findings: ``(arrivals, omitted, passes)``; no omission is a complete list."""
    def put(events, a, day):
        at = events.index(a)
        return events[:at] + day + events[at + 1:]

    def foreign_amount(carried):
        events, a = _r38_history(True)
        x = _r38_again(a, "07:00", "x")
        _no_limit(x)
        y = _r42_beat(a, "06:50", "y", risk_policy_facts=dict(a["metadata"]["risk_policy_facts"]))
        first = copy.deepcopy(a)
        b = _r38_again(a, "06:10", "b")
        prior = next(e for e in events if e["created_at"].startswith("2026-12-17"))
        for event in (first, b):
            facts = event["metadata"]["account_facts"]
            facts.update(cash=99000.0, realized_pnl=-1000.0)
            if carried:
                facts["ledger_revision"] = prior["metadata"]["account_facts"]["ledger_revision"] - 1
            else:
                facts.pop("ledger_revision")
        return put(events, a, [first, b, x, y]), [x], False

    def foreign_digest():
        events, a = _r38_history(True)
        x, y = _r38_again(a, "07:00", "x"), _r38_again(a, "06:50", "y")
        _no_limit(x)
        x["metadata"]["account_facts"]["ledger_revision"] += 1
        x["metadata"]["account_facts"]["positions"] = [{"symbol": "2330", "quantity": 1, "notional": 1000}]
        y["metadata"]["account_facts"]["ledger_revision"] += 2
        y["metadata"]["risk_policy_facts"]["gross_limit"] = 1.5
        return put(events, a, [x, a, y]), [x, y], False

    def late_day(day, unlisted=False):
        events, a = _r38_history(True)
        prior = next(e for e in events if e["created_at"].startswith(day))
        delayed = copy.deepcopy(prior)
        delayed.update(event_id="delayed", created_at=f"{day}T05:31:00Z")
        delayed["metadata"]["account_facts"]["ledger_revision"] -= 1
        _v4(delayed)
        arrivals = put(events, a, [_r42_beat(a, "05:31", "beat-1"), delayed, _r42_beat(a, "05:45", "beat-2"), a])
        return arrivals, [delayed] if unlisted else [], True

    def alternating(count):
        events, a = _r38_history(True)
        copies = [_r38_again(a, f"06:{n:02d}", f"a{n}") for n in range(count)]
        for n, event in enumerate(copies):
            event["metadata"]["account_facts"]["ledger_revision"] += n
            if n >= count // 2:
                _v4(event)
        day = [copies[i] for pair in zip(range(count // 2), range(count // 2, count)) for i in pair]
        return put(events, a, day), [], True

    return {
        "foreign_amount": lambda: foreign_amount(False),
        "foreign_amount_carried_revision": lambda: foreign_amount(True),
        "foreign_digest": foreign_digest,
        **{f"late_from_{d[-2:]}_unlisted": (lambda d=d: late_day(d, True))
           for d in ("2026-12-15", "2026-12-16")},
        **{f"late_from_{d[-2:]}": (lambda d=d: late_day(d)) for d in ("2026-12-15", "2026-12-16", "2026-12-17")},
        **{f"alternating_{n}": (lambda n=n: alternating(n)) for n in (6, 10, 12, 14)},
    }


# The omitted-read cases start all three ways; the complete-list ones are refused by the upgrade itself.
@pytest.mark.parametrize("case, start", [
    (case, start) for case in sorted(_r47_cases())
    for start in (["upgrade", "no_source", "retained"] if case.startswith("foreign") else ["upgrade"])
])
def test_r47_stored_rows_and_digests_need_a_reachable_order(
    postgres, tmp_path, monkeypatch, case, start,
):
    arrivals, omitted, passes = _r47_cases()[case]()
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    listed = [e for e in events if e not in omitted]
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(listed), None, None)
    if omitted:
        _assert_refused_then_recovered(
            postgres, tmp_path, monkeypatch, events, path, listed, passes=passes)
        return
    fresh = _fresh(tmp_path, events)
    source = postgres(events[::-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=passes)


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", ["foreign_amount", "foreign_amount_carried_revision", "foreign_digest"])
def test_r47_the_same_day_without_the_unlisted_write_is_accepted(
    postgres, tmp_path, monkeypatch, case, start,
):
    arrivals, omitted, _ = _r47_cases()[case]()
    arrivals = [e for e in arrivals if e not in omitted]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(events), None, None)
    fresh = _fresh(tmp_path, events)
    source = postgres(events[::-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


def _r48_cases():
    """Codex's #9452 @5c81827cb6 findings: a value only another day or binding states spells nothing."""
    def foreign(case, day, change):
        def build():
            arrivals, omitted, _ = _r47_cases()[case]()
            change(next(e for e in arrivals if e["created_at"].startswith(f"2026-{day}")))
            return arrivals, omitted
        return build

    def wider(value):
        return lambda event: event["metadata"]["risk_policy_facts"].update(gross_limit=value)

    return {
        **{f"gross_limit_{value}_on_{day}": foreign("foreign_digest", day, wider(value))
           for day, value in (("11-25", 1.5), ("12-11", 1.5), ("12-14", 1.5), ("12-17", 1.5),
                              ("12-21", 1.5), ("12-24", 1.5), ("12-24", 0.35))},
        **{f"{case}_no_limit_on_{day}": foreign(case, day, _no_limit)
           for case in ("foreign_amount", "foreign_amount_carried_revision")
           for day in ("11-25", "12-11", "12-24")},
    }


@pytest.mark.parametrize("start", ["upgrade", "no_source", "retained"])
@pytest.mark.parametrize("case", sorted(_r48_cases()))
def test_r48_another_day_or_binding_does_not_spell_a_stored_row(
    postgres, tmp_path, monkeypatch, case, start,
):
    arrivals, omitted = _r48_cases()[case]()
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    listed = [e for e in events if e not in omitted]
    if start == "no_source":
        _boot_without_inventory(path, events)
    elif start == "retained":
        _upgrade(path, events, postgres(listed), None, None)
    # The omitted read states no limit and closes the day, so the fresh replay is refused too.
    _assert_refused_then_recovered(
        postgres, tmp_path, monkeypatch, events, path, listed, passes=False)


@pytest.mark.parametrize("case", sorted(_r48_cases()))
def test_r48_the_same_history_without_the_unlisted_write_matches_fresh(
    postgres, tmp_path, monkeypatch, case,
):
    arrivals, omitted = _r48_cases()[case]()
    arrivals = [e for e in arrivals if e not in omitted]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, arrivals)
    events = sorted(arrivals, key=lambda e: e["created_at"])
    fresh = _fresh(tmp_path, events)
    source = postgres(events[::-1])
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)


# The largest claim one row can keep, as the store writes it; 400 retained rows per pool.
_R45_CLAIM_BYTES_PER_ROW = 747


def _claim_bytes(document, row):
    """What ``row``'s kept claim adds to the store file that holds ``document``."""
    size = len(json.dumps(document, indent=2, sort_keys=True))
    claim = row.pop(prs._PRE_QUARANTINE_KEY)
    without = len(json.dumps(document, indent=2, sort_keys=True))
    row[prs._PRE_QUARANTINE_KEY] = claim
    return size - without


@pytest.mark.parametrize("escaped", ["x", "\\", "\x01", "中"])
def test_r45_a_kept_claim_stays_within_its_byte_bound(escaped):
    def filled(cap):
        width = len(json.dumps(escaped)) - 2
        return escaped * (cap // width) + "x" * (cap % width)

    longest = -2.2250738585072014e-308
    source = {
        "policy_ref": {"risk_policy_id": filled(64), "risk_policy_version": filled(32),
                       "risk_policy_digest": filled(64)},
        "gross_limit": longest, "drawdown_limit": longest, "drawdown_warn_limit": longest, "revision": 2**63 - 1,
        "digest": filled(64), "previous_digest": filled(64),
    }
    row = {"as_of": "2026-12-18", prs._PRE_QUARANTINE_KEY: prs._bounded_claim(source)}
    assert _claim_bytes({"key": {prs.ROWS_KEY: [row]}}, row) == _R45_CLAIM_BYTES_PER_ROW
    for key in ("digest", "previous_digest"):
        assert prs._bounded_claim({**source, key: escaped * 65}) == {"oversize": True}


@pytest.mark.parametrize("idle", [True, False])
def test_r45_hosted_shaped_claims_of_three_pools_stay_within_the_bound(tmp_path, idle):
    counts = []
    for index in range(3):
        events = snap._hosted_shaped_history(index, idle, fill_count=1)
        path = tmp_path / f"legacy-{index}.json"
        snap._write_real_b9495a9d_summary(path, events)
        _boot_without_inventory(path, events)
        document = json.loads(path.read_text(encoding="utf-8"))
        rows = [r for summary in document.values() for r in summary[prs.ROWS_KEY]
                if prs._PRE_QUARANTINE_KEY in r]
        counts.append(len(rows))
        assert all(_claim_bytes(document, r) <= _R45_CLAIM_BYTES_PER_ROW for r in rows)
    assert counts == [23, 23, 27]


# R50: a stored policy claim stands only on the read that made it, not on an equal one elsewhere.


def _r50_case(shape, account):
    """Events of one history: what the older writer stored, what this writer read, the omitted read."""
    rt = f"rt-r50-{shape}"
    days, prefix = snap._r49_twenty_days("idle", rt)
    last = days[20]
    switched = shape.endswith("switch")

    def read(day, hour, *, limits=True, binding="rtb-paper-001", **kwargs):
        extra = {} if limits else {"off": None, "warn": None}
        return snap._r49_read("idle", rt, day, hour, binding=binding, **extra, **kwargs)

    now = {"binding": "rtb-paper-002"} if switched else {}
    first_now = dict(now, effective_at=f"{last}T01:00:00Z") if switched else {}
    omitted = read(last, "04", limits=False, account=account, **now)
    if shape.startswith("no_facts"):
        omitted["metadata"]["risk_policy_facts"] = {"unavailable_reason": "risk_policy_facts_missing"}
        today = [omitted]
    elif shape.startswith("earlier_day"):
        prefix = [read(days[0], "03", limits=False), *prefix]
        today = [read(last, "03", **first_now), omitted]
    else:  # same_day: the equal read precedes a read that states the limit
        early = read(last, "00" if switched else "02", limits=False)
        today = [early, read(last, "03", **first_now), omitted]
    tail = read(last, "05", **now)
    del tail["metadata"]["risk_policy_facts"]
    today.append(tail)
    carry = read(last, "06", **now)
    del carry["metadata"]["risk_policy_facts"]
    return prefix, today, omitted, carry


@pytest.mark.parametrize("account", [False, True])
@pytest.mark.parametrize("writer", ["older", "this"])
@pytest.mark.parametrize("shape", [
    "earlier_day", "earlier_day_switch", "same_day", "same_day_switch", "no_facts",
])
def test_r50_an_equal_read_elsewhere_does_not_excuse_an_omitted_one(
    postgres, tmp_path, monkeypatch, shape, writer, account,
):
    prefix, today, omitted, carry = _r50_case(shape, account)
    path = tmp_path / "legacy.json"
    if writer == "older":
        snap._write_real_b9495a9d_summary(path, [*prefix, *today])
    else:  # the older writer stops before the day; this writer reads it after an unproven start
        snap._write_real_b9495a9d_summary(path, prefix)
        _boot_without_inventory(path, prefix)
        store = RuntimeSummaryProjectionStore(path=str(path))
        for event in today:
            store.project_event(copy.deepcopy(event))
        store.close()
    listed = [e for e in (*prefix, *today) if e is not omitted]
    source = postgres(listed)
    _upgrade(path, listed, source, listed, _through(listed))
    store = RuntimeSummaryProjectionStore(path=str(path))
    store.project_event(copy.deepcopy(carry))
    store.close()

    full = [*prefix, *today, carry]
    fresh = _fresh(tmp_path, full)
    listed.append(carry)
    source = postgres(listed)
    for _ in range(2):
        served = _upgrade(path, listed, source, listed, _through(listed))
        assert served["pool_observations"][-1]["drawdown_limit"] is None
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, full, passes=False)

    source = postgres(full)
    served = _upgrade(path, full, source, full, _through(full))
    assert served["pool_drawdown_ladder_history"]["history_complete"] is True
    assert _risk(served) == _risk(fresh)


# R51: a row stamped with a read time needs that read, and an older row answers only to what its writer saw.


def _assert_refused_until_complete(postgres, tmp_path, monkeypatch, path, listed, full, *, ingest=None):
    """Starts over a list missing a read stay refused; the complete list then matches a fresh replay."""
    fresh = _fresh(tmp_path, full)
    source = postgres(listed)
    for _ in range(2):
        served = _upgrade(path, listed, source, listed, _through(listed))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, full, passes=False)
    source = postgres(full if ingest is None else ingest)
    served = _upgrade(path, full, source, full, _through(full))
    assert served["pool_drawdown_ladder_history"]["history_complete"] is True
    assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("rebound", [False, True])
@pytest.mark.parametrize("account", [False, True])
@pytest.mark.parametrize("shape", ["same_day", "same_day_switch", "no_facts"])
def test_r51_an_earlier_days_stamped_row_needs_its_own_read(
    postgres, tmp_path, monkeypatch, shape, account, rebound,
):
    prefix, today, omitted, carry = _r50_case(shape, account)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, prefix)
    _upgrade(path, prefix, postgres(prefix), None, None)
    binding = "rtb-paper-003" if rebound else carry["binding_id"]
    later = snap._r49_read(
        "idle", carry["runtime_id"], date(2026, 12, 28), binding=binding,
        effective_at="2026-12-28T01:00:00Z" if rebound else None)
    store = RuntimeSummaryProjectionStore(path=str(path))
    for event in (*today, carry, later):
        store.project_event(copy.deepcopy(event))
    store.close()
    full = [*prefix, *today, carry, later]
    listed = [e for e in full if e is not omitted]
    _assert_refused_until_complete(postgres, tmp_path, monkeypatch, path, listed, full)


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
def test_r51_a_last_arrival_moved_back_hides_no_read(postgres, tmp_path, monkeypatch, start):
    prefix, today, omitted, carry = _r50_case("same_day", True)
    today[-1]["created_at"] = today[-1]["created_at"].replace("T05:00", "T02:30")
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, [*prefix, *today])
    full = sorted([*prefix, *today, carry], key=lambda e: e["created_at"])
    listed = [e for e in full if e is not omitted]
    if start == "no_source":
        _boot_without_inventory(path, listed)
    _assert_refused_until_complete(postgres, tmp_path, monkeypatch, path, listed, full)


def _r51_later_read(mode, order, prefix, removed):
    """The older writer saw 04Z only, or 06Z before it; the database and inventory hold both."""
    rt = f"rt-r51-{mode}-{order}-{prefix}-{removed}"
    days, history = snap._r49_twenty_days(mode, rt)
    history = history if prefix else []
    missing = dict(off=None, warn=None)
    four = snap._r49_read(mode, rt, days[20], "04", **({} if removed else missing))
    six = snap._r49_read(mode, rt, days[20], **(missing if removed else {}))
    older = [*history, four] if order == "only_04z" else [*history, six, four]
    return older, [*history, four, six]


@pytest.mark.parametrize("prefix", [True, False])
@pytest.mark.parametrize("removed", [True, False])
@pytest.mark.parametrize("order", ["only_04z", "06z_first"])
@pytest.mark.parametrize("mode", ["idle", "valuation"])
@pytest.mark.parametrize("start", ["upgrade", "no_source"])
def test_r51_a_complete_start_matches_fresh_whatever_the_older_writer_saw(
    postgres, tmp_path, monkeypatch, start, mode, order, removed, prefix,
):
    older, events = _r51_later_read(mode, order, prefix, removed)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    if start == "no_source":
        _boot_without_inventory(path, events)
    fresh = _fresh(tmp_path, events)
    source = postgres(events)
    for _ in range(2):
        served = _upgrade(path, events, source, events, _through(events))
        assert _risk(served) == _risk(fresh)
    if prefix:  # a removed limit fails the day; a later stated one passes it
        _assert_probes(monkeypatch, served, fresh, events, passes=not removed)


def test_r52_a_resolved_read_does_not_prove_a_failed_one(postgres, tmp_path, monkeypatch):
    prefix, today, omitted, carry = _r50_case("no_facts", True)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, prefix)
    _upgrade(path, prefix, postgres(prefix), None, None)
    later = snap._r49_read("idle", carry["runtime_id"], date(2026, 12, 28), binding=carry["binding_id"])
    store = RuntimeSummaryProjectionStore(path=str(path))
    for event in (*today, carry, later):
        store.project_event(copy.deepcopy(event))
    store.close()
    full = [*prefix, *today, carry, later]
    sibling = copy.deepcopy(omitted)  # same instant and binding, another event that resolved its policy
    sibling["event_id"] += "-sibling"
    sibling["metadata"]["risk_policy_facts"] = copy.deepcopy(later["metadata"]["risk_policy_facts"])
    listed = [*(e for e in full if e is not omitted), sibling]
    _assert_refused_until_complete(postgres, tmp_path, monkeypatch, path, listed, full)


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("removed", [True, False])
@pytest.mark.parametrize("tail", [("05", "snapshot"), ("07", "snapshot"), ("07", "heartbeat")])
@pytest.mark.parametrize("start", ["upgrade", "no_source"])
def test_r52_a_tail_without_policy_keeps_the_older_writers_last_read(
    postgres, tmp_path, monkeypatch, start, tail, removed, lost,
):
    """The older writer folded 06Z, 04Z, then a read with no policy; ingest kept that order."""
    older, events = _r51_later_read("idle", "06z_first", True, removed)
    hour, kind = tail
    last = copy.deepcopy(older[-1])
    last.update(event_id=f"{last['event_id']}-tail", created_at=f"{last['created_at'][:10]}T{hour}:00:00Z")
    last["metadata"].pop("risk_policy_facts")
    if kind == "heartbeat":
        last["event_type"] = "heartbeat"
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, [*older, last])
    four = older[-1]
    ingest = [*older, last]
    ingest += [e for e in events if e["event_id"] not in {o["event_id"] for o in ingest}]
    full = sorted(ingest, key=lambda e: e["created_at"])
    if start == "no_source":
        _boot_without_inventory(path, full)
        store = RuntimeSummaryProjectionStore(path=str(path))
        served = store.get(four["runtime_id"], tenant_id="tenant-dev")
        store.close()
        assert not {prs.LAST_ARRIVAL_KEY, prs.LAST_SEEN_KEY} & set(served)
    fresh = _fresh(tmp_path, full)
    if lost:  # the held read is missing: the ingest-last listed read says otherwise
        listed = [e for e in full if e["event_id"] != four["event_id"]]
        source = postgres([e for e in ingest if e["event_id"] != four["event_id"]])
        for _ in range(2):
            served = _upgrade(path, listed, source, listed, _through(listed))
            assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
            _assert_probes(monkeypatch, served, fresh, full, passes=False)
    source = postgres(ingest)
    for _ in range(2):
        served = _upgrade(path, full, source, full, _through(full))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)
        assert not {prs.LAST_ARRIVAL_KEY, prs.LAST_SEEN_KEY} & set(served)
    _assert_probes(monkeypatch, served, fresh, full, passes=not removed)


# R53: the older writer's arrival is the event it named, not another one of that instant.


def _r53_copy(event, **changes):
    out = copy.deepcopy(event)
    out.update(event_id=f"{event['event_id']}-copy", **changes)
    return out


def _r53_at(event, stamp):
    return f"{event['created_at'][:11]}{stamp}:00{event['created_at'][19:]}"


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
def test_r53_a_same_instant_stand_in_does_not_move_the_arrival(postgres, tmp_path, monkeypatch, start):
    prefix, (early, three, four, tail), _, carry = _r50_case("same_day", True)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, [*prefix, three, four, tail])
    listed = [*prefix, three, tail, early, _r53_copy(tail), carry]
    if start == "no_source":
        _boot_without_inventory(path, listed)
    full = [*prefix, three, four, tail, early, _r53_copy(tail), carry]
    _assert_refused_until_complete(
        postgres, tmp_path, monkeypatch, path, listed, sorted(full, key=lambda e: e["created_at"]))


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
def test_r53_reads_ingested_after_the_arrival_refuse_nothing(postgres, tmp_path, monkeypatch, start):
    prefix, (early, three, _, tail), _, carry = _r50_case("same_day", True)
    path = tmp_path / "legacy.json"
    older = [*prefix, three, early, tail]
    snap._write_real_b9495a9d_summary(path, older)
    between = _r53_copy(three, created_at=_r53_at(three, "02:30"))
    ingest = [*older, between, _r53_copy(tail), carry]
    full = sorted(ingest, key=lambda e: e["created_at"])
    if start == "no_source":
        _boot_without_inventory(path, full)
    fresh = _fresh(tmp_path, full)
    source = postgres(ingest)
    for _ in range(2):
        served = _upgrade(path, full, source, full, _through(full))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, full, passes=True)


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
def test_r53_a_late_day_without_policy_borrows_no_earlier_read(postgres, tmp_path, monkeypatch, start):
    prefix, (three, four, tail), _, carry = _r50_case("earlier_day", True)
    day = date.fromisoformat(tail["created_at"][:10]) - timedelta(days=1)
    moved = dict(copy.deepcopy(tail), event_id="moved", created_at=f"{day}T07{tail['created_at'][13:]}")
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, [*prefix, three, four, moved])
    listed = [*prefix, three, moved, carry]
    if start == "no_source":
        _boot_without_inventory(path, sorted(listed, key=lambda e: e["created_at"]))
    full = [*prefix, three, four, moved, carry]
    _assert_refused_until_complete(
        postgres, tmp_path, monkeypatch, path,
        sorted(listed, key=lambda e: e["created_at"]), sorted(full, key=lambda e: e["created_at"]),
        ingest=full)  # as it arrived: what follows the last arrival was never read


@pytest.mark.parametrize("hours", [("07", "08", "09", "10"), ("05",)])
@pytest.mark.parametrize("start", ["upgrade", "no_source"])
def test_r53_the_reader_returns_the_older_writers_plain_tail(
    postgres, tmp_path, monkeypatch, start, hours,
):
    older, events = _r51_later_read("idle", "06z_first", True, False)
    beats = []
    for hour in hours:
        beat = dict(copy.deepcopy(older[-1]), event_id=f"plain-{hour}", event_type="heartbeat", metrics={},
                    created_at=_r53_at(older[-1], f"{hour}:00"),
                    metadata={"runtime_binding_id": older[-1]["binding_id"]})
        beats.append(beat)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, [*older, *beats])
    through = _through([*events, *beats])
    if start == "no_source":
        _boot_without_inventory(path, events)
    fresh = _fresh(tmp_path, sorted([*events, *beats], key=lambda e: e["created_at"]))
    source = postgres([*older, *beats, *(e for e in events if e["event_id"] not in {o["event_id"] for o in older})])
    for _ in range(2):
        served = _upgrade(path, events, source, events, through)
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, events, passes=True)


# R54: only a read the older writer accepted and would write is a witness, up to what it had read.


def _r54_case(variant):
    """``(older, listed)`` in ingest order: what the older writer folded, and a list missing its 04Z read."""
    shape = "same_day_switch" if variant == "retired_binding" else "same_day"
    prefix, (early, three, four, tail), _, carry = _r50_case(shape, True)
    if variant == "after_arrival":
        early = dict(early, created_at=_r53_at(early, "04:30"))
        return [*prefix, three, four, tail], [*prefix, three, tail, early, carry], four, carry
    if variant in ("drawdown_snapshot", "unknown_valuation"):
        early = copy.deepcopy(early)
        early["event_type"] = "drawdown_snapshot" if variant == "drawdown_snapshot" else "pnl_snapshot"
        early["metrics"] = {"drawdown_pct": 0}
        early["metadata"].pop("account_facts", None)
    return [*prefix, three, early, four, tail], [*prefix, three, early, tail, carry], four, carry


def _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, listed, ingest, unlisted=()):
    """``ingest`` is the database order of the whole history; ``listed`` misses a read of it.

    ``unlisted`` are ids the database holds but no inventory lists, as the history never reads them.
    """
    by_time = sorted(ingest, key=lambda e: e["created_at"])
    fresh = _fresh(tmp_path, by_time)
    ordered = sorted(listed, key=lambda e: e["created_at"])
    if start == "no_source":
        _boot_without_inventory(path, ordered)
    source = postgres(listed)
    for _ in range(2):
        served = _upgrade(path, ordered, source, ordered, _through(ordered))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, by_time, passes=False)
    source = postgres(ingest)
    inventory = [e for e in by_time if e["event_id"] not in unlisted]
    for _ in range(2):
        served = _upgrade(path, by_time, source, inventory, _through(by_time))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("variant", [
    "retired_binding", "drawdown_snapshot", "unknown_valuation", "after_arrival",
])
def test_r54_a_read_that_wrote_nothing_excuses_no_omission(
    postgres, tmp_path, monkeypatch, start, variant,
):
    older, listed, omitted, carry = _r54_case(variant)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    # The whole history, ingested as the older writer saw it; later deliveries follow.
    seen = {e["event_id"] for e in older}
    ingest = [*older, *(e for e in listed if e["event_id"] not in seen)]
    assert omitted["event_id"] not in {e["event_id"] for e in listed}
    _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, listed, ingest)


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("tail_read", [True, False])
@pytest.mark.parametrize("lost", [False, True])
def test_r54_an_earlier_days_late_policy_is_the_last_write(
    postgres, tmp_path, monkeypatch, start, tail_read, lost,
):
    """The older writer kept the claimed day's date over a late earlier read, with or without a tail."""
    prefix, (_, three, four, tail), _, carry = _r50_case("same_day", True)
    day = date.fromisoformat(tail["created_at"][:10]) - timedelta(days=1)
    late = _r53_copy(four, created_at=f"{day}T07{four['created_at'][13:]}")
    _v4(late)
    older = [*prefix, three, late, *([tail] if tail_read else [])]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    ingest = [*older, carry]
    by_time = sorted(ingest, key=lambda e: e["created_at"])
    if lost:  # without the late read nothing states what the older writer held
        listed = [e for e in ingest if e is not late]
        _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, listed, ingest)
        return
    if start == "no_source":
        _boot_without_inventory(path, by_time)
    fresh = _fresh(tmp_path, by_time)
    source = postgres(ingest)
    for _ in range(2):
        served = _upgrade(path, by_time, source, by_time, _through(by_time))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)
    _assert_probes(monkeypatch, served, fresh, by_time, passes=True)


@pytest.mark.parametrize("by", ["id", "instant"])
@pytest.mark.parametrize("change, reason", [
    ({}, None),
    ({"padding": "x" * (32 * 1024 * 1024)}, "ladder_byte_limit"),
    ({"stored_at": "03:00"}, "ladder_order_conflict"),
    ({"runtime_id": "wrong"}, "ladder_identity_conflict"),
    ({"event_type": "pnl_snapshot"}, None),
])
def test_r54_a_read_named_for_its_order_is_bounded_and_checked(postgres, by, change, reason):
    anchor = _history(0, True)[0]
    day = anchor["created_at"][:11]
    anchor["created_at"] = f"{day}06:00:00+00:00"
    named = {**anchor, "event_id": "named", "event_type": "heartbeat", "metadata": {},
             "created_at": f"{day}02:00:00+00:00", **change}
    if "stored_at" in change:  # the database disagrees with the payload about when it was read
        named["stored_at"] = f"{day}{change['stored_at']}:00+00:00"
    stored_at = named.get("stored_at", named["created_at"])
    ask = {"order_event_ids": ["named"]} if by == "id" else {
        "order_event_ids": ["absent"], "order_instants": [stored_at]}
    scope = _scope([anchor])
    read = postgres([named, anchor]).pool_risk_ladder_events
    result = read(**scope, **ask)
    if reason is not None:
        assert result == {"complete": False, "reason": reason}
    elif change.get("event_type") == "pnl_snapshot":  # a history event: the inventory must list it
        assert result == {"complete": False, "reason": "ladder_coverage_gap"}
    else:
        assert result["complete"]
        assert [a["event_id"] for a in result["order_anchors"]] == ["named"]


def _r55_case(variant):
    """``(older, ingest, lost)``: the older writer's events, the database order and the lost reads."""
    shape = "same_day" if variant.startswith("state_") else "same_day_switch"
    prefix, (early, three, four, tail), _, carry = _r50_case(shape, True)
    new = _r53_copy(three, created_at=_r53_at(three, "03:30"))
    if variant == "rebound_claim_lost_both":  # the kept policy of 03Z is lost with the claimed read
        older = [*prefix, early, three, four, tail]
        return older, [*older, new, carry], [three, four]
    three = copy.deepcopy(three)
    del three["metadata"]["risk_policy_facts"]
    if variant in ("state_early", "state_four"):
        def plain(event):
            return dict(event, event_type="heartbeat", metrics={})
        early, four = (plain(early), four) if variant == "state_early" else (early, plain(four))
    elif variant == "bookless_rollover":  # no book proves no rollover: the older writer rejects it
        early = _r53_copy(four, created_at=_r53_at(three, "02:00"))
        early["metadata"]["account_facts"] = {
            "positions": [], "binding_lineage": ["rtb-paper-001", "rtb-paper-002"]}
    older = [*prefix, early, three, four, tail]
    return older, [*older, new, carry], [four]


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("variant", [
    "rebound_claim", "rebound_claim_lost_both", "state_early", "state_four", "bookless_rollover",
])
def test_r55_only_the_claims_own_binding_and_source_witness_it(
    postgres, tmp_path, monkeypatch, start, variant,
):
    older, ingest, lost = _r55_case(variant)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    gone = {e["event_id"] for e in lost}
    listed = [e for e in ingest if e["event_id"] not in gone]
    _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, listed, ingest)


# R56: an event the stored summary names is required by id, time, kind and binding.


def _r56_case(variant):
    """``(older, listed, full)``: the older writer's events, a list that lost or changed a named one, all."""
    prefix, (early, three, four, tail), _, carry = _r50_case("same_day", True)

    def plain(event, **changes):
        event = copy.deepcopy(dict(event, **changes))
        event["metadata"].pop("account_facts", None)
        return event

    if variant in ("heartbeat_lost", "heartbeat_retimed", "heartbeat_new_id", "heartbeat_rekinded"):
        early = dict(early, event_type="heartbeat", metrics={})
        four = plain(four, event_type="heartbeat", metrics={})
        older = [*prefix, three, early, four, tail]
        kept = [*prefix, three, early]
        if variant == "heartbeat_retimed":
            kept.append(dict(four, created_at=_r53_at(four, "02:30")))
        elif variant == "heartbeat_new_id":
            kept.append(_r53_copy(four))
        elif variant == "heartbeat_rekinded":
            kept.append(dict(four, event_type="runtime_state_snapshot"))
        return older, [*kept, tail, carry], [*older, carry]
    one = _r53_copy(three, created_at=_r53_at(three, "01:00"))
    if variant == "last_snapshot_lost":
        three, four = plain(three), plain(four)
        older = [*prefix, one, four, three]
        return older, [*prefix, one, carry], [*older, carry]
    assert variant == "named_snapshot_then_stated"
    four = plain(four)
    stated = _r53_copy(three, created_at=_r53_at(three, "05:15"))
    older = [*prefix, early, four]
    return older, [*prefix, early, stated, carry], [*older, stated, carry]


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("variant", [
    "heartbeat_lost", "heartbeat_retimed", "heartbeat_new_id", "heartbeat_rekinded",
    "last_snapshot_lost", "named_snapshot_then_stated",
])
def test_r56_a_named_event_missing_or_changed_is_not_replaced(
    postgres, tmp_path, monkeypatch, start, variant,
):
    older, listed, full = _r56_case(variant)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, listed, full)


@pytest.mark.parametrize("live_between", [False, True])
@pytest.mark.parametrize("kept", [True, False])
def test_r56_only_a_plain_heartbeat_still_stored_may_be_unlisted(
    postgres, tmp_path, monkeypatch, live_between, kept,
):
    """The older writer's last heartbeat carried nothing: the list may skip it, the database may not."""
    prefix, (_, three, _, tail), _, carry = _r50_case("same_day", True)
    beat = dict(_r53_copy(tail, created_at=_r53_at(tail, "05:30")), event_type="heartbeat", metrics={})
    beat["metadata"].pop("account_facts", None)
    older = [*prefix, three, tail, beat]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    listed = [*prefix, three, tail, carry]
    if live_between:  # this writer replaces both names before an inventory is configured
        _boot_without_inventory(path, older)
        store = RuntimeSummaryProjectionStore(path=str(path))
        store.project_event(copy.deepcopy(carry))
        later = dict(beat, event_id="r56-live-beat", created_at=_r53_at(beat, "06:30"))
        store.project_event(copy.deepcopy(later))
        store.close()
        older.append(later)
    stored = [*older, carry] if kept else [e for e in (*older, carry) if e is not beat]
    fresh = _fresh(tmp_path, sorted([*older, carry], key=lambda e: e["created_at"]))
    source = postgres(stored)
    for _ in range(2):
        served = _upgrade(path, listed, source, listed, _through([*older, carry]))
        complete = (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        assert bool(complete) is kept
        if kept:
            assert _risk(served) == _risk(fresh)
        _assert_probes(monkeypatch, served, fresh, listed, passes=kept)


# R57: every source the stored summary names is required, not only its last event and heartbeat.


def _r57_case(source):
    """``(older, listed, early)``: an early read alone states the ladder and feeds one stored source."""
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r57"
    early = snap._r49_read("valuation", rt, days[0], "04")
    if source in ("drawdown", "drawdown_as_of"):
        early.update(event_type="drawdown_snapshot", metrics={"drawdown_pct": 0.01})
        early.pop("pnl_as_of", None)
        if source == "drawdown_as_of":  # the source's time is its as-of, not the event's
            early["drawdown_as_of"] = f"{days[0]}T03:30:00Z"
        rest = [snap._r49_read("idle", rt, d, **({} if n < 6 else dict(ver="4.0"))) for n, d in enumerate(days)]
        for event in rest[:6]:
            event["metadata"]["risk_policy_facts"].update(drawdown_risk_off=None, drawdown_warn=None)
    else:
        early["metrics"][source] = 1
        rest = [snap._r49_read("valuation", rt, d, **({} if n < 6 else dict(ver="4.0")))
                for n, d in enumerate(days)]
        for event in rest[:6]:
            event["metadata"]["risk_policy_facts"].update(drawdown_risk_off=None, drawdown_warn=None)
    return [early, *rest], rest, early


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("source", [
    "drawdown", "drawdown_as_of", "sharpe_ratio", "avg_slippage_bps", "total_trades",
])
def test_r57_a_lost_metric_source_is_not_complete(postgres, tmp_path, monkeypatch, start, source):
    older, listed, early = _r57_case(source)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    stored = json.loads(path.read_text())
    assert early["event_id"] in json.dumps(stored)  # the older file still points at the lost read
    _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, listed, older)


@pytest.mark.parametrize("key", [
    "pnl", "drawdown", "sharpe_ratio", "avg_slippage_bps", "total_trades", "retired",
    "quarter_equity_observations", "order_execution_observations",
])
@pytest.mark.parametrize("fault", [None, "gone", "time", "binding", "id", "value", "empty", "long"])
def test_r57_each_named_source_is_matched_by_id_time_binding_and_value(key, fault):
    at, as_of = "2026-12-08T04:00:00Z", "2026-12-08T03:00:00Z"
    event = dict(event_id="e", event_type="pnl_snapshot", binding_id="b", created_at=at, metadata={}, metrics={})
    if key in prs._NAMED_METRICS:
        event["metrics"][key] = 1
        event[f"{key}_as_of"] = as_of
        source = {key: 1, f"{key}_event_id": "e", f"{key}_at": as_of, f"{key}_binding_id": "b"}
    elif key == "retired":
        event.update(event_type="runtime_retired", metadata={"retired_at": as_of})
        source = dict(retired_event_id="e", retired_at=as_of, retired_binding_id="b")
    elif key == "quarter_equity_observations":
        event["pnl_as_of"] = as_of
        row = runtime_summary._quarter_observation(event, at, runtime_summary._strict_rfc3339(at)[1])
        source = {key: [dict(row, event_id="e", binding_id="b")]}
    else:
        event.update(event_type="order_submitted", metadata={"order_submitted_at": as_of},
                     metrics={"order_quantity": 2})
        source = {key: runtime_summary._order_execution_observations(event)}
    stored = dict(binding_id="b", **source)
    series = key.endswith("_observations")
    row = stored[key][0] if series else stored
    time_key = "as_of" if series else "retired_at" if key == "retired" else f"{key}_at"
    binding_key = "binding_id" if series else f"{key}_binding_id" if key != "retired" else "retired_binding_id"
    if fault == "gone":
        event["event_id"] = "other"
    elif fault == "time":
        row[time_key] = "2026-12-08T02:00:00Z"
    elif fault == "binding":
        event["binding_id"] = "c"
    elif fault == "id":
        row["event_id" if series else f"{key}_event_id"] = None
    elif fault in ("empty", "long"):
        row[binding_key] = "" if fault == "empty" else "b" * 65
    elif fault == "value":
        if key == "retired":
            event["event_type"] = "heartbeat"
        elif key in prs._NAMED_METRICS:
            event["metrics"][key] = 2
        elif key.startswith("order"):
            event["metrics"]["order_quantity"] = 3
        else:
            event["metadata"]["valuation_method"] = "fill_cash_ledger_mark_to_market"
    refused = prs._named_event_unproven(stored, [event], [])
    # An id that was never written names nothing to look up, so it stays refused.
    assert refused is bool(fault) or (fault == "id" and key == "retired")


def test_r57_a_lost_order_quantity_does_not_leave_its_submission_proven():
    event = dict(event_id="e", event_type="paper_fill_simulated", binding_id="b",
                 created_at="2026-12-08T03:00:00Z", metadata={"order_submitted_at": "2026-12-08T02:00:00Z"},
                 metrics={"order_quantity": 2, "fill_quantity": 2})
    stored = {"binding_id": "b",
              "order_execution_observations": runtime_summary._order_execution_observations(event)}
    assert len(stored["order_execution_observations"]) == 2
    assert not prs._named_event_unproven(stored, [event], [])
    del event["metrics"]["order_quantity"]
    assert prs._named_event_unproven(stored, [event], [])


@pytest.mark.parametrize("total, fills, value, refused", [
    (3, 3, 2, False), (3, 3, 3, False), (3, 3, 4, True), (5, 3, 5, False), (5, 3, 4, True),
])
def test_r57_the_fill_counter_only_bounds_the_total_it_raised(total, fills, value, refused):
    at = "2026-12-08T04:00:00Z"
    event = dict(event_id="e", event_type="pnl_snapshot", binding_id="b", created_at=at,
                 metrics={"total_trades": value})
    stored = dict(binding_id="b", total_trades=total, executed_trade_count=fills,
                  total_trades_event_id="e", total_trades_at=at, total_trades_binding_id="b")
    assert prs._named_event_unproven(stored, [event], []) is refused


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("source", ["drawdown", "sharpe_ratio", "avg_slippage_bps", "total_trades"])
def test_r57_a_rewritten_metric_source_is_not_complete(postgres, tmp_path, monkeypatch, start, source):
    """The read keeps its id, kind, binding and time, but lost its ladder and states another value."""
    older, _, early = _r57_case(source)
    rewritten = copy.deepcopy(early)
    rewritten["metadata"].pop("risk_policy_facts")
    metric = "drawdown_pct" if source == "drawdown" else source
    rewritten["metrics"][metric] = 0.9 if source == "drawdown" else 2
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    altered = [rewritten, *older[1:]]
    _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, altered, older)


@pytest.mark.parametrize("fault", ["short", "total", "duplicate"])
def test_r57_a_broken_by_name_page_is_never_complete(fake_reader, fault):
    read, _, _, _, cursor = fake_reader
    events = _history(0, True)
    named = [dict(row, total=2, bytes=1) for row in _rows(events)[:2]]
    if fault == "total":
        named[1]["total"] = 3
    elif fault == "duplicate":
        named[1] = dict(named[0], ordinal=2)
    pages = [named[:1], []] if fault == "short" else [named, []]
    cursor.fetch.side_effect = [*pages, _rows(events), []]
    result = read(**_scope(events), order_event_ids=[e["event_id"] for e in events[:2]])
    reason = "ladder_duplicate_or_invalid_event_id" if fault == "duplicate" else "ladder_page_gap"
    assert result == {"complete": False, "reason": reason}


def test_r57_more_names_than_can_be_read_are_never_proven():
    rows = [dict(event_id=str(n), as_of="2026-12-08T04:00:00Z", binding_id="b") for n in range(5001)]
    named = prs._summary_named_events({"quarter_equity_observations": rows})
    assert len(named) == 5001 and named[-1] == [None] * 4
    at_cap = prs._summary_named_events({"quarter_equity_observations": rows[:5000]})
    assert len(at_cap) == 5000 and [None] * 4 not in at_cap


@pytest.mark.parametrize("padding, complete", [(1, True), (17, False)])
def test_r57_both_reads_share_one_byte_budget(postgres, padding, complete):
    anchor = _history(0, True)[0]
    day = anchor["created_at"][:11]
    anchor["created_at"] = f"{day}06:00:00+00:00"
    named = {**anchor, "event_id": "named", "event_type": "heartbeat", "metadata": {},
             "created_at": f"{day}02:00:00+00:00", "padding": "x" * (padding * 1024 * 1024)}
    anchor["padding"] = named["padding"]
    result = postgres([named, anchor]).pool_risk_ladder_events(**_scope([anchor]), order_event_ids=["named"])
    assert result["complete"] is complete
    assert complete or result["reason"] == "ladder_byte_limit"


def test_r57_every_name_is_read_and_a_shared_one_only_once(postgres):
    anchor = _history(0, True)[0]
    day = anchor["created_at"][:11]
    anchor["created_at"] = f"{day}06:00:00+00:00"
    anchor["padding"] = "x" * (20 * 1024 * 1024)  # read by name and in the history: counted once
    beats = [{**anchor, "event_id": f"beat-{n}", "event_type": "heartbeat", "metadata": {}, "padding": "",
              "created_at": f"{day}02:{n // 60:02d}:{n % 60:02d}+00:00"} for n in range(250)]
    names = [anchor["event_id"], *(b["event_id"] for b in beats)]
    result = postgres([*beats, anchor]).pool_risk_ladder_events(**_scope([anchor]), order_event_ids=names)
    assert result["complete"] and [e["event_id"] for e in result["events"]] == [anchor["event_id"]]
    assert sorted(a["event_id"] for a in result["order_anchors"]) == sorted(names)


# R59: the lifecycle identity and policy, and the receipts that keep an id alone, are sources too.


def _r59_case(source):
    """``(older, listed, early, unlisted)``: the older summary still points at ``early`` through ``source``."""
    older, listed, early = _r57_case("drawdown")
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    early = copy.deepcopy(early)
    early["event_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"r59-{source}"))
    early["execution_mode"] = "paper"
    early.pop("trace_id", None)
    facts = early["metadata"]["risk_policy_facts"]
    extra = []
    if source in ("lifecycle_risk", "lifecycle_order", "recent_id"):
        kind = "order_submitted" if source == "lifecycle_order" else "risk_evaluation"
        early.update(event_type=kind, trace_id="trace-r59",
                     metrics={"order_quantity": 2} if kind == "order_submitted" else {"action": "measure"},
                     metadata={"risk_policy_facts": facts})
        if source == "recent_id":
            later = dict(copy.deepcopy(early), event_id=str(uuid.uuid5(uuid.NAMESPACE_URL, "r59-later")),
                         created_at=_r53_at(early, "05:00"), metadata={})
            extra = [later]
    elif source == "counterfactual":
        early.update(event_type="persona_instrument_counterfactual", metrics={})
        early["metadata"].update(decision_id="decision-r59", instrument_id="2330")
    else:
        assert source == "counted_fill"
        early.update(event_type="paper_fill_simulated", metrics={"fill_quantity": 1, "fill_price": 10})
        early["metadata"]["derived_from_threshold_evaluation"] = True
    return [early, *extra, *listed], [*extra, *listed], early, {e["event_id"] for e in extra}


_R59_SOURCES = ["lifecycle_risk", "lifecycle_order", "recent_id", "counterfactual", "counted_fill"]


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("source", _R59_SOURCES)
def test_r59_a_lost_receipt_source_is_not_complete(postgres, tmp_path, monkeypatch, start, source):
    older, listed, early, unlisted = _r59_case(source)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    assert early["event_id"] in path.read_text()  # the older file still points at the lost read
    _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, listed, older, unlisted)


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("fault", ["nulled", "removed_and_unlisted", "removed"])
@pytest.mark.parametrize("source", ["lifecycle_risk", "lifecycle_order"])
def test_r59_a_lost_lifecycle_policy_is_not_complete(
    postgres, tmp_path, monkeypatch, start, fault, source,
):
    """The event keeps its id, time, kind and binding, but no longer states the stored policy."""
    older, listed, early, _ = _r59_case(source)
    altered = copy.deepcopy(early)
    if fault == "nulled":
        altered["metadata"]["risk_policy_facts"].update(drawdown_risk_off=None, drawdown_warn=None)
    else:
        altered["metadata"].pop("risk_policy_facts")
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    start_list = listed if fault == "removed_and_unlisted" else [altered, *listed]
    if start == "no_source":
        _boot_without_inventory(path, start_list)
    source_db = postgres([altered, *listed])
    for _ in range(2):
        served = _upgrade(path, start_list, source_db, start_list, _through(start_list))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
    source_db = postgres(older)
    fresh = _fresh(tmp_path, older)
    for _ in range(2):
        served = _upgrade(path, older, source_db, older, _through(older))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("fault", ["unlisted", "other_kind", "other_binding", "out_of_order", "moved_tail"])
def test_r59_a_lost_binding_switch_heartbeat_is_not_complete(
    postgres, tmp_path, monkeypatch, start, fault,
):
    """The new binding has no book yet, so only the switch wait still points at its policy heartbeat."""
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r59"
    def state(day, hour, binding, **kw):
        event = snap._idle_state_snapshot(
            day, runtime=rt, binding=binding, created=f"{day}T{hour}:00:00Z", fill_count=1, **kw)
        event.update(tenant_id="tenant-dev", capital_pool_id=snap.POOL, event_id=f"{rt}-{day}-{hour}")
        event["metadata"]["runtime_binding_id"] = binding
        return event

    old = state(date(2026, 12, 7), "06", "rtb-paper-001")
    first = state(days[0], "03", "rtb-paper-002", effective_at=f"{days[0]}T03:00:00Z")
    first["metadata"].pop("account_facts")
    beats = [dict(copy.deepcopy(first), event_type="heartbeat", metrics={},
                  event_id=f"{rt}-{days[0]}-{hour}", created_at=f"{days[0]}T{hour}:00:00Z")
             for hour in ("04", "05")]
    beats[1]["metadata"].pop("risk_policy_facts")
    rest = [snap._r49_read("valuation", rt, d, binding="rtb-paper-002", account=False) for d in days[1:]]
    older = [old, first, *beats, *rest]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    assert beats[0]["event_id"] in path.read_text()
    listed = [old, first, *rest]
    unlisted = {beats[1]["event_id"]}
    if fault == "unlisted":
        _r54_refused_until_complete(postgres, tmp_path, monkeypatch, path, start, listed, older, unlisted)
        return
    altered = dict(copy.deepcopy(beats[0]), metadata={})
    if fault == "out_of_order":
        altered["created_at"] = f"{days[0]}T05:01:00Z"  # now later than the beat stored after it
    elif fault == "moved_tail":
        altered = dict(copy.deepcopy(beats[1]), created_at=f"{days[0]}T05:01:00Z")  # not heartbeat_at
    elif fault == "other_kind":
        altered["event_type"] = "risk_evaluation"
    elif fault == "other_binding":
        altered.update(binding_id="rtb-paper-001", runtime_binding_id="rtb-paper-001")
        altered["metadata"] = {"runtime_binding_id": "rtb-paper-001"}
    # The database still holds every read; only the first heartbeat changed, and no inventory lists it.
    start_list = [altered if e["event_id"] == altered["event_id"] else e for e in older]
    if start == "no_source":
        _boot_without_inventory(path, start_list)
    source_db = postgres(start_list)
    for _ in range(2):
        served = _upgrade(path, start_list, source_db, listed, _through(start_list))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
    source_db = postgres(older)
    inventory = [e for e in older if e["event_id"] not in unlisted]
    for _ in range(2):
        served = _upgrade(path, older, source_db, inventory, _through(older))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(_fresh(tmp_path, older))


# R60: a receipt that keeps an id alone still says which list wrote it.


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("source, listed_as, shared_metric", [
    ("recent_id", "heartbeat", False),
    ("counted_fill", "heartbeat", False),
    ("recent_id", "drawdown_snapshot", False),
    ("counted_fill", "drawdown_snapshot", False),
    ("recent_id", "drawdown_snapshot", True),  # the same id also feeds another stored source
    ("counted_fill", "drawdown_snapshot", True),
    ("recent_id", "no_trace", False),
])
def test_r60_a_same_id_read_of_another_kind_proves_no_receipt(
    postgres, tmp_path, monkeypatch, start, source, listed_as, shared_metric,
):
    older, listed, early, unlisted = _r59_case(source)
    if shared_metric:
        early["metrics"]["sharpe_ratio"] = 1
    altered = copy.deepcopy(early)
    if listed_as == "no_trace":
        altered.pop("trace_id")
    else:
        altered.update(event_type=listed_as, metadata={},
                       metrics={"sharpe_ratio": 1} if shared_metric else {})
        if listed_as == "drawdown_snapshot":
            altered["metrics"]["drawdown_pct"] = 0.01
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    start_list = [altered, *listed]
    if start == "no_source":
        _boot_without_inventory(path, start_list)
    inventory = [e for e in start_list if e["event_id"] not in unlisted]
    source_db = postgres(start_list)
    for _ in range(2):
        served = _upgrade(path, start_list, source_db, inventory, _through(start_list))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, _fresh(tmp_path, older), older, passes=False)
    source_db = postgres(older)
    inventory = [e for e in older if e["event_id"] not in unlisted]
    for _ in range(2):
        served = _upgrade(path, older, source_db, inventory, _through(older))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(_fresh(tmp_path, older))


@pytest.mark.parametrize("receipt, change, refused", [
    ("recent_lifecycle", {}, False),
    ("recent_lifecycle", {"binding_id": ""}, False),
    ("recent_lifecycle", {"trace_id": "", "correlation_envelope": {"trace_id": "t"}}, False),
    ("recent_lifecycle", {"trace_id": " "}, True),
    ("recent_lifecycle", {"event_type": "heartbeat"}, True),
    ("recent_lifecycle", {"binding_id": "c"}, True),
    ("counted_fill", {}, False),
    ("counted_fill", {"binding_id": "c"}, False),  # fills are carried across a rollover
    ("counted_fill", {"event_type": "order_filled"}, True),
    ("counted_fill", {"metadata": {"paper_account": {"runtime_id": "other"}}}, True),
    ("switch_heartbeat", {"event_type": "heartbeat"}, False),
    ("switch_heartbeat", {}, True),
    ("switch_heartbeat", {"event_type": "heartbeat", "binding_id": "c"}, True),
    ("switch_heartbeat", {"event_type": "heartbeat", "binding_id": ""}, True),
])
@pytest.mark.parametrize("held", [False, True])
def test_r60_each_receipt_admits_only_what_its_list_was_written_from(receipt, change, refused, held):
    if held and receipt == "switch_heartbeat":
        pytest.skip("the switch wait is on the summary itself")
    event = dict(event_id="e", event_type="paper_fill_simulated", trace_id="t", binding_id="b",
                 created_at="2026-12-08T03:00:00Z", metadata={})
    event.update(change)
    holder = {"recent_lifecycle": {"recent_lifecycle_event_ids": ["e"]},
              "counted_fill": {"_counted_fill_ids": ["e"]},
              "switch_heartbeat": {}}[receipt]
    switch = {"heartbeat_ids": ["e"] if receipt == "switch_heartbeat" else [],
              "heartbeat_at": "2026-12-08T03:00:00Z"}
    stored = dict(binding_id="b", runtime_id="rt", tenant_id="t", capital_pool_id="p",
                  deployment_stage="paper", _binding_switch=switch)
    if held:
        switch["held"] = {"binding_id": "b", **holder}
    else:
        stored.update(holder)
    assert prs._named_event_unproven(stored, [event], []) is refused


def test_r60_a_receipt_of_a_named_id_does_not_use_up_the_cap():
    rows = [dict(event_id=str(n), as_of="2026-12-08T04:00:00Z", binding_id="b") for n in range(5000)]
    named = prs._summary_named_events(
        {"quarter_equity_observations": rows, "_counted_fill_ids": ["0", "1"]})
    assert len(named) == 5002 and [None] * 4 not in named
    over = prs._summary_named_events(
        {"quarter_equity_observations": rows, "_counted_fill_ids": ["0", "new"]})
    assert over[-1] == [None] * 4 and len(over) == 5002  # the first id's receipt stays


def _r61_fills(count):
    """Events of ``count`` distinct fills and the summary their two observations each leave."""
    events = [dict(event_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"r61-{n}")), binding_id="b",
                   event_type="paper_fill_simulated", metadata={},
                   created_at=f"2026-12-08T03:{n // 100:02d}:{n % 60:02d}.{n:06d}+00:00",
                   metrics={"order_quantity": 10, "fill_quantity": 10}) for n in range(count)]
    rows = [row for e in events for row in runtime_summary._order_execution_observations(e)]
    stored = dict(binding_id="b", order_execution_observations=rows,
                  _counted_fill_ids=[e["event_id"] for e in events[-1000:]])
    return events, stored


@pytest.mark.parametrize("count, refused", [(2500, False), (2501, False), (5000, False), (5001, True)])
def test_r61_the_cap_counts_distinct_ids_not_the_entries_of_one_id(count, refused):
    events, stored = _r61_fills(count)
    named = prs._summary_named_events(stored)
    assert ([None] * 4 in named) is refused
    assert len(named) == min(count, 5000) * 2 + min(count, 1000)  # past the cap one of them marks it
    assert prs._named_event_unproven(stored, events, []) is refused
    assert len(json.dumps(named)) <= prs._MAX_NAMED_EVIDENCE_BYTES + 3 * len(named)
    if not refused:  # every condition of an id stays: losing one observation's value is caught
        events[0]["metrics"]["order_quantity"] = 11
        assert prs._named_event_unproven(stored, events, [])


def test_r61_the_entries_have_their_own_byte_cap(monkeypatch):
    events, stored = _r61_fills(10)
    full = prs._summary_named_events(stored)
    size = sum(len(json.dumps(entry)) for entry in full)
    monkeypatch.setattr(prs, "_MAX_NAMED_EVIDENCE_BYTES", size)
    assert prs._summary_named_events(stored) == full
    monkeypatch.setattr(prs, "_MAX_NAMED_EVIDENCE_BYTES", size - 1)
    over = prs._summary_named_events(stored)
    assert over == [*full[:-1], [None] * 4]
    assert prs._named_event_unproven(stored, events, [])


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
def test_r61_a_reordered_switch_heartbeat_does_not_move_the_ladder_start(
    postgres, tmp_path, monkeypatch, start,
):
    """The only limit before 12/16 is on the first beat, whose older copy lost it and moved later."""
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r61"

    def state(day, hour, binding, **kw):
        event = snap._idle_state_snapshot(
            day, runtime=rt, binding=binding, created=f"{day}T{hour}:00:00Z", fill_count=1, **kw)
        event.update(tenant_id="tenant-dev", capital_pool_id=snap.POOL, event_id=f"{rt}-{day}-{hour}")
        event["metadata"]["runtime_binding_id"] = binding
        return event

    def policy(event, version, **limits):
        event["metadata"]["risk_policy_facts"].update(
            risk_policy_version=f"{version}.0", risk_policy_digest=str(version) * 64, **limits)

    none = dict(drawdown_risk_off=None, drawdown_warn=None)
    old = state(date(2026, 12, 7), "06", "rtb-paper-001")
    first = state(days[0], "03", "rtb-paper-002", effective_at=f"{days[0]}T03:00:00Z")
    first["metadata"].pop("account_facts")
    beats = [dict(copy.deepcopy(first), event_type="heartbeat", metrics={},
                  event_id=f"{rt}-{days[0]}-{hour}", created_at=f"{days[0]}T{hour}:00:00Z")
             for hour in ("04", "05")]
    beats[1]["metadata"].pop("risk_policy_facts")
    rest = [snap._r49_read("valuation", rt, d, binding="rtb-paper-002", account=False) for d in days[1:]]
    for event in (old, first, *rest[:5]):
        policy(event, 2, **none)
    policy(beats[0], 3, drawdown_risk_off=0.05, drawdown_warn=0.025)
    for event in rest[5:]:
        policy(event, 4)
    older = [old, first, *beats, *rest]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    altered = dict(copy.deepcopy(beats[0]), metadata={}, created_at=f"{days[0]}T05:01:00Z")
    database = [altered if e["event_id"] == altered["event_id"] else e for e in older]
    listed = [old, first, *rest]
    fresh = _fresh(tmp_path, older)
    if start == "no_source":
        _boot_without_inventory(path, listed)
    source_db = postgres(database)
    for _ in range(2):
        served = _upgrade(path, older, source_db, listed, _through(database))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, older, passes=False)
    source_db = postgres(older)
    inventory = [e for e in older if e["event_id"] != beats[1]["event_id"]]
    for _ in range(2):
        served = _upgrade(path, older, source_db, inventory, _through(older))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert _risk(served) == _risk(fresh)
        _assert_probes(monkeypatch, served, fresh, older, passes=False)


def test_r61_the_switch_order_outlives_the_wait():
    events = [dict(event_id=name, event_type="heartbeat", binding_id="b", metadata={},
                   created_at=f"2026-12-08T0{hour}:00:00Z") for name, hour in (("one", 4), ("two", 5))]
    stored = dict(binding_id="b", runtime_id="rt", tenant_id="t", capital_pool_id="p",
                  deployment_stage="paper",
                  _binding_switch={"heartbeat_ids": ["one", "two"], "heartbeat_at": events[1]["created_at"]})
    assert prs.note_unseen_reads(stored)
    del stored["_binding_switch"]  # the new binding's book ends the wait
    stored = json.loads(json.dumps(stored))  # and the process restarts
    assert not prs._named_event_unproven(stored, events, [])
    events[0]["created_at"] = "2026-12-08T05:00:00Z"  # no longer strictly earlier
    assert prs._named_event_unproven(stored, events, [])


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("stated", ["plain_by_name", "listed_without_limit"])
def test_r62_a_receipt_moved_before_the_binding_is_not_complete(
    postgres, tmp_path, monkeypatch, start, stated,
):
    """Still earlier than the next switch beat, but before anything accepted of this binding."""
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r62"

    def state(day, hour, binding, **kw):
        event = snap._idle_state_snapshot(
            day, runtime=rt, binding=binding, created=f"{day}T{hour}:00:00Z", fill_count=1, **kw)
        event.update(tenant_id="tenant-dev", capital_pool_id=snap.POOL, event_id=f"{rt}-{day}-{hour}")
        event["metadata"]["runtime_binding_id"] = binding
        return event

    def policy(event, version, **limits):
        event["metadata"]["risk_policy_facts"].update(
            risk_policy_version=f"{version}.0", risk_policy_digest=str(version) * 64, **limits)

    none = dict(drawdown_risk_off=None, drawdown_warn=None)
    old = state(date(2026, 12, 7), "06", "rtb-paper-001")
    first = state(days[0], "03", "rtb-paper-002", effective_at=f"{days[0]}T03:00:00Z")
    first["metadata"].pop("account_facts")
    beats = [dict(copy.deepcopy(first), event_type="heartbeat", metrics={},
                  event_id=f"{rt}-{days[0]}-{hour}", created_at=f"{days[0]}T{hour}:00:00Z")
             for hour in ("04", "05")]
    beats[1]["metadata"].pop("risk_policy_facts")
    rest = [snap._r49_read("valuation", rt, d, binding="rtb-paper-002", account=False) for d in days[1:]]
    for event in (old, first, *rest[:5]):
        policy(event, 2, **none)
    policy(beats[0], 3, drawdown_risk_off=0.05, drawdown_warn=0.025)
    for event in rest[5:]:
        policy(event, 4)
    older = [old, first, *beats, *rest]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    altered = dict(copy.deepcopy(beats[0]), created_at=f"{days[0]}T02:59:00Z",
                   metadata={} if stated == "plain_by_name" else copy.deepcopy(first["metadata"]))
    database = [altered if e["event_id"] == altered["event_id"] else e for e in older]
    listed = [old, first, *rest] if stated == "plain_by_name" else [old, altered, first, *rest]
    fresh = _fresh(tmp_path, older)
    if start == "no_source":
        _boot_without_inventory(path, listed)
    source_db = postgres(database)
    for _ in range(2):
        served = _upgrade(path, older, source_db, listed, _through(database))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, older, passes=False)
    source_db = postgres(older)
    inventory = [e for e in older if e["event_id"] != beats[1]["event_id"]]
    for _ in range(2):
        served = _upgrade(path, older, source_db, inventory, _through(older))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("moved", ["2026-12-08T03:59:00Z", "2027-01-06T06:01:00Z"])
@pytest.mark.parametrize("source", ["recent_id", "counted_fill", "drawdown_as_of"])
def test_r62_a_source_outside_the_binding_times_is_not_complete(
    postgres, tmp_path, monkeypatch, start, moved, source,
):
    """The same id, kind and binding, without its policy, at a time the older writer never accepted."""
    if source == "drawdown_as_of":
        older, _, early = _r57_case(source)
        unlisted = set()
    else:
        older, _, early, unlisted = _r59_case(source)
    altered = dict(copy.deepcopy(early), created_at=moved)
    altered["metadata"].pop("risk_policy_facts")
    database = [altered if e["event_id"] == early["event_id"] else e for e in older]
    # A metric source is in the history; a receipt only is fetched by name.
    hidden = unlisted if source == "drawdown_as_of" else {*unlisted, early["event_id"]}
    listed = sorted((e for e in database if e["event_id"] not in hidden), key=lambda e: e["created_at"])
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    fresh = _fresh(tmp_path, older)
    if start == "no_source":
        _boot_without_inventory(path, listed)
    source_db = postgres(database)
    for _ in range(2):
        served = _upgrade(path, older, source_db, listed, _through(database))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, older, passes=False)
    source_db = postgres(older)
    inventory = [e for e in older if e["event_id"] not in unlisted]
    for _ in range(2):
        served = _upgrade(path, older, source_db, inventory, _through(older))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("stamp,refused", [
    ("03:59:59", True), ("04:00:00", False), ("06:00:00", False), ("06:00:01", True),
])
def test_r62_the_older_binding_times_outlive_a_rollover_and_restart(stamp, refused):
    events = [dict(event_id=name, event_type="heartbeat", binding_id="b", metadata={},
                   created_at=f"2026-12-08T{at}Z")  # "start" and "end" show the two recorded times
              for name, at in (("one", stamp), ("start", "04:00:00"), ("end", "06:00:00"))]
    stored = dict(binding_id="b", runtime_id="rt", tenant_id="t", capital_pool_id="p",
                  deployment_stage="paper", recent_lifecycle_event_ids=[],
                  _counted_fill_ids=[], _binding_first_event_at="2026-12-08T04:00:00Z",
                  _binding_latest_event_at="2026-12-08T06:00:00Z",
                  _binding_switch={"heartbeat_ids": ["one"], "heartbeat_at": events[0]["created_at"]})
    assert prs._named_event_unproven(stored, events, []) is refused  # before anything is noted
    assert prs.note_unseen_reads(stored)
    del stored["_binding_switch"]
    stored.update(binding_id="next", _binding_first_event_at="2026-12-09T00:00:00Z",
                  _binding_latest_event_at="2026-12-09T00:00:00Z")
    stored = json.loads(json.dumps(stored))
    assert prs._named_event_unproven(stored, events, []) is refused
    assert prs.NAMED_BOUNDS_KEY not in prs.served_view(stored)


def _r63_case(shape, stated, rebound=False):
    """``(older, continued, early)``: the older file keeps one end of its binding's times from ``early``.

    ``first``: the older writer wrote every day, ``early`` first. ``latest``: it stopped after a read
    stamped before ``early`` and delivered after it, and this writer goes on with the days.
    ``rebound`` = the days from 12/16 are another binding's, folded by this writer.
    ``stated`` = ``beat`` states the ladder on a heartbeat, whose id a later plain heartbeat replaces.
    """
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = "rt-r63"
    early = snap._r49_read("idle", rt, days[0], "04")
    rest = [snap._r49_read("idle", rt, d, **({} if n < 6 else dict(ver="4.0"))) for n, d in enumerate(days)]
    for event in rest[:6]:
        _no_limit(event)
    if rebound:
        rest[6:] = [snap._r49_read("idle", rt, d, ver="4.0", binding="rtb-paper-002",
                                   effective_at=f"{days[6]}T01:00:00Z") for d in days[6:]]
    late = []
    if shape == "latest":
        late = [snap._r49_read("idle", rt, days[0], "02")]
        _no_limit(late[0])
    tail = []
    if stated == "beat":
        early.update(event_type="heartbeat", metrics={})
        early["metadata"].pop("account_facts", None)
        last = late[-1] if late else early
        hour = "03" if late else "05"
        tail = [dict(copy.deepcopy(last), event_type="heartbeat", metrics={}, metadata={},
                     event_id=f"{rt}-{days[0]}-{hour}", created_at=f"{days[0]}T{hour}:00:00Z")]
    older = [early, *late, *tail]
    if shape == "latest":
        return older, rest, early
    kept = 6 if rebound else len(rest)
    return [*older, *rest[:kept]], rest[kept:], early


@pytest.mark.parametrize("start", ["upgrade", "no_source", "rebound"])
@pytest.mark.parametrize("stated", ["read", "beat"])
@pytest.mark.parametrize("shape", ["first", "latest"])
def test_r63_each_end_of_the_older_binding_times_needs_its_own_source(
    postgres, tmp_path, monkeypatch, shape, stated, start,
):
    older, continued, early = _r63_case(shape, stated, rebound=start == "rebound")
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    stored = json.loads(path.read_text())
    summary = next(iter(stored.values())) if "runtime_id" not in stored else stored
    assert early["created_at"] in json.dumps(summary)  # the older file still states the instant
    if continued:
        store = RuntimeSummaryProjectionStore(path=str(path))
        for event in continued:
            store.project_event(copy.deepcopy(event))
        store.close()
    history = [*older, *continued]
    by_time = sorted(history, key=lambda e: e["created_at"])
    fresh = _fresh(tmp_path, by_time)
    listed = [e for e in by_time if e["event_id"] != early["event_id"]]
    if start == "no_source":
        _boot_without_inventory(path, listed)
    plain = {e["event_id"] for e in by_time if e["event_type"] == "heartbeat" and not e["metadata"]}
    source = postgres([e for e in history if e["event_id"] != early["event_id"]])  # in arrival order
    for _ in range(2):
        served = _upgrade(path, listed, source, [e for e in listed if e["event_id"] not in plain],
                          _through(listed))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, by_time, passes=False)
    source = postgres(history)
    for _ in range(2):
        served = _upgrade(path, by_time, source, [e for e in by_time if e["event_id"] not in plain],
                          _through(by_time))
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert _risk(served) == _risk(fresh)
        _assert_probes(monkeypatch, served, fresh, by_time, passes=False)


@pytest.mark.parametrize("end, change, unread", [
    (1, {}, False),
    (1, {"binding_id": "other"}, True),
    (1, {"created_at": "2026-12-08T04:00:00.000001Z"}, True),
    (1, {"created_at": "2026-12-08T12:00:00+08:00"}, False),
    (2, {}, False),
    (2, {"binding_id": ""}, True),
])
def test_r63_only_the_bindings_own_read_of_that_instant_shows_it(end, change, unread):
    bounds = ["b", "2026-12-08T04:00:00Z", "2026-12-09T06:00:00Z"]
    reads = [dict(created_at=bounds[n], binding_id="b") for n in (1, 2)]
    reads[end - 1].update(change)
    found = [(r["created_at"], "heartbeat", r["binding_id"]) for r in reads]
    assert prs._binding_end_unread(bounds, found) is unread


@pytest.mark.parametrize("start", ["upgrade", "no_source", "rebound"])
@pytest.mark.parametrize("shape, kind", [
    *[(shape, kind) for shape in ("first", "latest") for kind in ("beat", "account_beat", "lifecycle", "pnl")],
    ("first", "snapshot_without_limit"),
])
def test_r64_a_late_event_the_older_writer_cannot_have_read_shows_no_end(
    postgres, tmp_path, monkeypatch, shape, kind, start,
):
    older, continued, early = _r63_case(shape, "read", rebound=start == "rebound")
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    if continued:
        store = RuntimeSummaryProjectionStore(path=str(path))
        for event in continued:
            store.project_event(copy.deepcopy(event))
        store.close()
    history = [*older, *continued]
    by_time = sorted(history, key=lambda e: e["created_at"])
    fresh = _fresh(tmp_path, by_time)
    other = dict(copy.deepcopy(early), event_id="other", event_type="heartbeat", metrics={}, metadata={})
    other.pop("pnl_as_of", None)
    facts = {"account_facts": early["metadata"]["account_facts"]}
    if kind == "beat":
        other["metrics"] = {"heartbeat": 1}
    elif kind == "account_beat":
        other["metadata"] = copy.deepcopy(facts)
    elif kind == "lifecycle":
        other.update(event_type="risk_evaluation", trace_id="trace-other")
    elif kind == "pnl":
        other.update(event_type="pnl_snapshot", metrics=copy.deepcopy(early["metrics"]))
    else:
        other.update(event_type="runtime_state_snapshot", metadata=copy.deepcopy(facts))
    listed = [e for e in by_time if e["event_id"] != early["event_id"]]
    if start == "no_source":
        _boot_without_inventory(path, listed)
    kept = sorted([other, *listed], key=lambda e: e["created_at"])
    inventory = listed if kind == "beat" else kept
    arrived = [e for e in history if e["event_id"] != early["event_id"]]
    source = postgres([*arrived, other])  # ingested after all the older writer read
    for _ in range(2):
        served = _upgrade(path, kept, source, inventory, _through(listed))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, by_time, passes=False)
    plain = {e["event_id"] for e in by_time if e["event_type"] == "heartbeat" and not e["metadata"]}
    source = postgres(history)
    for _ in range(2):
        served = _upgrade(path, by_time, source, [e for e in by_time if e["event_id"] not in plain],
                          _through(by_time))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("kind", ["deploy_completed", "risk_evaluation", "order_submitted", "heartbeat"])
@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_r64_the_event_that_moves_the_binding_is_replayed_whatever_its_type(
    postgres, tmp_path, monkeypatch, mode, kind,
):
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r64-{mode}-{kind}"
    reads = [snap._r49_read(mode, rt, d, **({} if n < 6 else dict(binding="rtb-paper-002")))
             for n, d in enumerate(days)]
    move = dict(copy.deepcopy(reads[6]), event_id=f"{rt}-move", event_type=kind, metrics={},
                metadata={"runtime_binding_effective_at": f"{days[6]}T01:00:00Z"},
                created_at=f"{days[6]}T04:00:00Z")  # the only event that states the boundary
    move.pop("pnl_as_of", None)
    history = sorted([*reads, move], key=lambda e: e["created_at"])
    effective = {"rtb-paper-001": f"{days[0]}T01:00:00Z", "rtb-paper-002": f"{days[6]}T01:00:00Z"}
    fresh = _fresh(tmp_path, history)
    source = postgres(history)
    for name, inventory in (("unlisted", reads), ("listed", history)):
        path = tmp_path / f"{name}.json"
        snap._write_real_b9495a9d_summary(path, history)
        for _ in range(2):
            lookup = _load_inventory(path, history, inventory, _through(history))
            store = RuntimeSummaryProjectionStore(path=str(path))
            store.backfill_pool_risk_ladder_history(
                source, binding_store=snap._r8_catalog(rt, history, eff_by_bid=effective),
                expected_event_inventory=lookup)
            served = store.get(rt, tenant_id="tenant-dev")
            store.close()
            assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
            assert served["pool_drawdown_ladder_history"]["history_complete"] is True
            assert _risk(served) == _risk(fresh)
            _assert_probes(monkeypatch, served, fresh, history, passes=True)


def _project(path, events):
    store = RuntimeSummaryProjectionStore(path=str(path))
    for event in events:
        store.project_event(copy.deepcopy(event))
    served = store.get(events[-1]["runtime_id"], tenant_id="tenant-dev")
    store.close()
    return served


@pytest.mark.parametrize("start", ["no_source", "retained", "listed"])
@pytest.mark.parametrize("source", ["drawdown", "lifecycle_risk", "lifecycle_order", "counterfactual",
                                    "counted_fill"])
def test_r65_an_older_file_that_only_named_events_is_not_a_new_one(
    postgres, tmp_path, monkeypatch, start, source,
):
    """The older writer stored no policy, row or second binding: only what it read ``early`` as."""
    _, rest, early = _r57_case("drawdown") if source == "drawdown" else _r59_case(source)[:3]
    rest = [e for e in rest if e["event_type"] not in ("risk_evaluation", "order_submitted")]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, [early])
    history = [early, *rest]
    fresh = _fresh(tmp_path, history)
    if start == "no_source":
        _boot_without_inventory(path, [early])
    else:
        inventory = [early] if start == "listed" else None
        _upgrade(path, [early], postgres([early]), inventory, _through([early]) if inventory else None)
    served = _project(path, rest)
    assert served["pool_drawdown_ladder_history"]["history_complete"] is (start == "listed")
    _assert_probes(monkeypatch, served, fresh, history, passes=False)
    database = postgres(history)
    for _ in range(2):
        served = _upgrade(path, history, database, history, _through(history))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert _risk(served) == _risk(fresh)
        _assert_probes(monkeypatch, served, fresh, history, passes=False)


def test_r65_a_summary_this_writer_started_is_not_an_older_one(tmp_path):
    _, rest, _ = _r57_case("drawdown")
    path = tmp_path / "new.json"
    for events in (rest[:1], rest[1:]):
        served = _project(path, events)
    assert served["pool_drawdown_ladder_history"] == _fresh(tmp_path, rest)["pool_drawdown_ladder_history"]
    assert served["pool_drawdown_ladder_history"]["history_complete"] is True
    stored = path.read_text()
    assert prs.NAMED_EVENTS_KEY not in stored


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("shape, kind", [
    ("first", "lifecycle"), ("latest", "lifecycle"), ("first", "order"), ("first", "fill"),
    ("latest", "marks_unavailable"),
])
def test_r65_a_read_whose_trace_the_older_file_lacks_shows_no_end(
    postgres, tmp_path, monkeypatch, shape, kind, start,
):
    """The older writer keeps a receipt, order row or quarter row of each such read."""
    older, continued, early = _r63_case(shape, "read")

    def event(name, event_type, hour, **extra):
        out = dict(copy.deepcopy(early), event_id=name, event_type=event_type, metrics={}, metadata={},
                   created_at=_r53_at(early, hour), **extra)
        out.pop("pnl_as_of", None)
        return out

    extra = []
    if kind == "lifecycle":
        # The file names one lifecycle read; a second one it read would be listed with it.
        hour = "05:00" if shape == "first" else "03:00"
        extra = [event("named", "risk_evaluation", hour, trace_id="trace-named")]
        older.insert(1, extra[0])
        other = event("other", "risk_evaluation", "04:00", trace_id="trace-other")
    elif kind in ("order", "fill"):
        other = event("other", "order_submitted" if kind == "order" else "paper_fill_simulated", "04:00")
    else:
        other = event("other", "runtime_state_snapshot", "04:00")
        other["metadata"] = {"performance_telemetry": {"status": "marks_unavailable"}}
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    if continued:
        _project(path, continued)
    history = [*older, *continued]
    by_time = sorted(history, key=lambda e: e["created_at"])
    fresh = _fresh(tmp_path, by_time)
    unlisted = {e["event_id"] for e in extra}
    arrived = [e for e in history if e is not early]
    listed = [e for e in by_time if e is not early and e["event_id"] not in unlisted]
    if start == "no_source":
        _boot_without_inventory(path, listed)
    if kind in ("order", "fill"):
        database = postgres([arrived[0], other, *arrived[1:]])
    else:
        database = postgres([*arrived, other])
    kept = sorted([other, *listed], key=lambda e: e["created_at"])
    inventory = kept if kind == "marks_unavailable" else listed
    for _ in range(2):
        served = _upgrade(path, kept, database, inventory, _through(listed))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, by_time, passes=False)
    database = postgres(history)
    for _ in range(2):
        served = _upgrade(path, by_time, database, [e for e in by_time if e["event_id"] not in unlisted],
                          _through(by_time))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("mode", ["idle", "valuation"])
def test_r65_a_derived_echo_the_older_writer_read_still_shows_its_end(
    postgres, tmp_path, monkeypatch, mode,
):
    """A derived valuation writes no quarter row or metric, and still sets the first instant."""
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r65-echo-{mode}"
    echo = snap._r49_read("valuation", rt, days[0], "04")
    echo["metadata"] = {"derived_from_threshold_evaluation": True}
    history = [echo, *(snap._r49_read(mode, rt, d) for d in days)]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, history)
    fresh = _fresh(tmp_path, history)
    database = postgres(history)
    for _ in range(2):
        served = _upgrade(path, history, database, history, _through(history))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)
        _assert_probes(monkeypatch, served, fresh, history, passes=True)


@pytest.mark.parametrize("snapshots, refused", [(4999, False), (5000, True)])
def test_r65_both_cursors_share_one_event_budget(postgres, snapshots, refused):
    """A named plain heartbeat the history leaves out still counts, once, against the 5000 events."""
    base = dict(_history(0, True)[0], created_at="2026-12-08T06:00:00Z", metadata={})
    events = [dict(base, event_id=f"read-{n}") for n in range(snapshots)]
    beat = dict(base, event_id="beat", event_type="heartbeat", created_at="2026-12-08T02:00:00Z")
    read = postgres([beat, *events]).pool_risk_ladder_events
    result = read(**_scope(events), order_event_ids=["beat", "read-0"])
    if refused:
        assert result == {"complete": False, "reason": "ladder_row_limit"}
    else:
        assert result["complete"] is True
        ids = {e["event_id"] for e in result["events"]} | {a["event_id"] for a in result["order_anchors"]}
        assert len(ids) == 5000


def _r66_event(template, name, event_type, *, hour="04", **extra):
    out = dict(copy.deepcopy(template), event_id=name, event_type=event_type, metrics={}, metadata={},
               created_at=_r53_at(template, f"{hour}:00"), **extra)
    out.pop("pnl_as_of", None)
    return out


def _r66_refused_then_proven(postgres, tmp_path, monkeypatch, *, history, by_time, arrived, listed, kept,
                             inventory, path, unlisted=()):
    """Two starts without the real events refuse; two with them match a fresh replay."""
    fresh = _fresh(tmp_path, by_time)
    database = postgres(arrived)
    for _ in range(2):
        served = _upgrade(path, kept, database, inventory, _through(listed))
        assert not (served.get("pool_drawdown_ladder_history") or {}).get("history_complete")
        _assert_probes(monkeypatch, served, fresh, by_time, passes=False)
    database = postgres(history)
    for _ in range(2):
        served = _upgrade(path, by_time, database, [e for e in by_time if e["event_id"] not in unlisted],
                          _through(by_time))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("kind", ["retired", "fill", "counterfactual"])
def test_r66_a_read_the_older_writer_would_have_kept_shows_no_end(
    postgres, tmp_path, monkeypatch, kind, start,
):
    """A retirement, a counted fill and a grading row that sorts into a full list are all kept."""
    older, continued, early = _r63_case("first", "read")
    extra = []
    if kind == "retired":
        other = _r66_event(early, "other", "runtime_retired")
    elif kind == "fill":
        other = _r66_event(early, "other", "paper_fill_simulated")
        other["metrics"] = {"fill_quantity": 1, "fill_price": 10}
        other["metadata"] = {"derived_from_threshold_evaluation": True}
    else:
        def grade(name, decision):
            out = _r66_event(early, name, "persona_instrument_counterfactual", hour="05")
            out["metadata"] = {"decision_id": decision, "instrument_id": "2330"}
            return out

        extra = [grade(f"grade-{n}", f"d{n:04d}") for n in range(512)]
        older[1:1] = extra
        other = grade("other", "d9999")
        other["created_at"] = early["created_at"]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    history = [*older, *continued]
    by_time = sorted(history, key=lambda e: e["created_at"])
    listed = [e for e in by_time if e is not early]
    if start == "no_source":
        _boot_without_inventory(path, listed)
    kept = sorted([other, *listed], key=lambda e: e["created_at"])
    graded = {e["event_id"] for e in extra}  # no policy read, so no inventory lists them
    _r66_refused_then_proven(
        postgres, tmp_path, monkeypatch, path=path, history=history, by_time=by_time, listed=listed,
        kept=kept, inventory=[e for e in listed if e["event_id"] not in graded], unlisted=graded,
        arrived=[other, *(e for e in history if e is not early)])


@pytest.mark.parametrize("continue_first", [False, True])
@pytest.mark.parametrize("before_late", [True, False])
def test_r66_the_latest_valuation_attempt_needs_its_own_source(
    postgres, tmp_path, monkeypatch, before_late, continue_first,
):
    """An account-only read of the same instant cannot have given the stored attempt time."""
    older, continued, early = _r63_case("latest", "read")
    other = _r66_event(early, "other", "runtime_state_snapshot")
    other["metadata"] = {"account_facts": early["metadata"]["account_facts"]}
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    history = [*older, *continued]
    by_time = sorted(history, key=lambda e: e["created_at"])
    listed = [e for e in by_time if e is not early]
    kept = sorted([other, *listed], key=lambda e: e["created_at"])
    late = older[1]
    arrived = [other, late] if before_late else [late, other]
    if continue_first:
        _project(path, continued)
    else:
        for _ in range(2):
            _upgrade(path, kept, postgres(arrived), kept, _through(older))
        _project(path, continued)
    _r66_refused_then_proven(
        postgres, tmp_path, monkeypatch, path=path, history=history, by_time=by_time, listed=listed,
        kept=kept, inventory=kept, arrived=[*arrived, *continued])


@pytest.mark.parametrize("rebound", [False, True])
@pytest.mark.parametrize("first_kind", ["marks_unavailable", "order"])
def test_r66_the_older_binding_latest_time_sets_the_quarter_floor(
    postgres, tmp_path, monkeypatch, first_kind, rebound,
):
    """The older writer trimmed a read of two quarters ago; its absence proves nothing."""
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r66-{first_kind}-{rebound}"
    stale = snap._r49_read("idle", rt, date(2026, 6, 30), "04")
    if first_kind == "order":
        stale.update(event_type="order_submitted", metrics={}, metadata={})
        stale.pop("pnl_as_of", None)
    else:
        stale["metadata"]["performance_telemetry"] = {"status": "marks_unavailable"}
    reads = [snap._r49_read("idle", rt, d) for d in days]
    kept_count = 6 if rebound else len(reads)
    if rebound:
        reads[6:] = [snap._r49_read("idle", rt, d, binding="rtb-paper-002",
                                    effective_at=f"{days[6]}T01:00:00Z") for d in days[6:]]
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, [stale, *reads[:kept_count]])
    if rebound:
        _project(path, reads[kept_count:])
    history = [stale, *reads]
    fresh = _fresh(tmp_path, history)
    inventory = [e for e in history if e is not stale] if first_kind == "order" else history
    database = postgres(history)
    for _ in range(2):
        served = _upgrade(path, history, database, inventory, _through(history))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)


@pytest.mark.parametrize("event_type, extra, marks, unread", [
    ("heartbeat", {"metadata": {"account_facts": {"fill_count": 3}}}, {"fills": 2}, True),
    ("heartbeat", {"metadata": {"account_facts": {"fill_count": 2}}}, {"fills": 2}, False),
    ("pnl_snapshot", {"metrics": {"fill_count": 0}}, {"fills": None}, True),
    ("heartbeat", {"metadata": {"performance_telemetry": {"status": "unchanged"}}},
     {"attempt": "2026-12-08T03:00:00Z"}, True),
    ("heartbeat", {"metadata": {"performance_telemetry": {"status": "unchanged"}}},
     {"attempt": "2026-12-08T04:00:00Z"}, False),
    ("heartbeat", {"trace_id": "trace-a"}, {"traced": False}, True),
    ("heartbeat", {"trace_id": "trace-a"}, {"traced": True}, False),
])
def test_r66_a_running_maximum_the_older_file_lacks_shows_it_was_not_read(event_type, extra, marks, unread):
    """Fill count, valuation attempt and trace id only move forward within a binding."""
    event = dict(event_id="other", event_type=event_type, created_at="2026-12-08T04:00:00Z",
                 binding_id="b", metrics={}, metadata={})
    event.update(extra)
    stored = {prs.HEARTBEAT_SEEN_KEY: "", prs.NAMED_BOUNDS_KEY: ["b", None, None, None, marks]}
    assert prs._left_trace_missing(stored, [], event, ["b", None, None]) is unread


_R67_QUOTE = {"symbol": "2330", "price": 100.0, "as_of": "2026-12-08T03:00:00Z", "source_ref": "source-ingest://q/r67"}


@pytest.mark.parametrize("continue_first", [False, True])
@pytest.mark.parametrize("meta", [
    {"mark_refs": []}, {"mark_refs": [{}]},
    {"mark_refs": [_R67_QUOTE], "derived_from_threshold_evaluation": True},
], ids=["empty", "invalid", "echo"])
def test_r67_a_snapshot_that_set_no_attempt_is_not_its_source(postgres, tmp_path, monkeypatch, meta, continue_first):
    older, continued, early = _r63_case("latest", "read")
    other = _r66_event(early, "other", "drawdown_snapshot")
    other["metadata"] = copy.deepcopy(meta)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    history = [*older, *continued]
    by_time = sorted(history, key=lambda e: e["created_at"])
    listed = [e for e in by_time if e is not early]
    kept = sorted([other, *listed], key=lambda e: e["created_at"])
    arrived = [other, older[1]]
    if continue_first:
        _project(path, continued)
    else:
        for _ in range(2):
            _upgrade(path, kept, postgres(arrived), kept, _through(older))
        _project(path, continued)
    _r66_refused_then_proven(
        postgres, tmp_path, monkeypatch, path=path, history=history, by_time=by_time, listed=listed,
        kept=kept, inventory=kept, arrived=[*arrived, *continued])


@pytest.mark.parametrize("start", ["upgrade", "no_source"])
@pytest.mark.parametrize("kind", ["envelope_trace", "other_trace", "corporate_action", "quote"])
def test_r67_an_unnamed_read_that_contradicts_the_older_file_shows_no_end(
    postgres, tmp_path, monkeypatch, kind, start,
):
    older, continued, early = _r63_case("first", "read")
    listed_other = kind != "corporate_action"
    if kind in ("envelope_trace", "other_trace"):
        other = _r66_event(early, "other", "runtime_state_snapshot")
        other["metadata"] = {"account_facts": early["metadata"]["account_facts"]}
        if kind == "envelope_trace":
            other["correlation_envelope"] = {"trace_id": "trace-a"}
        else:
            early["trace_id"], other["trace_id"] = "abc", "xyz"
    elif kind == "corporate_action":
        other = _r66_event(early, "other", "paper_corporate_action_adjusted")
        other["metadata"] = dict(replay.PublishedSplitMarks.action, ledger_fill_count=3)
    else:
        other = _r66_event(early, "other", "drawdown_snapshot")
        other["metadata"] = {"mark_refs": [_R67_QUOTE]}
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, older)
    history = [*older, *continued]
    by_time = sorted(history, key=lambda e: e["created_at"])
    listed = [e for e in by_time if e is not early]
    if start == "no_source":
        _boot_without_inventory(path, listed)
    kept = sorted([other, *listed], key=lambda e: e["created_at"])
    _r66_refused_then_proven(
        postgres, tmp_path, monkeypatch, path=path, history=history, by_time=by_time, listed=listed,
        kept=kept, inventory=kept if listed_other else listed,
        arrived=[other, *(e for e in history if e is not early)])


@pytest.mark.parametrize("stated", ["attempted_at", "diagnostic", "offset", "same_instant"])
def test_r67_the_plain_read_that_states_the_attempt_is_fetched(postgres, tmp_path, monkeypatch, stated):
    """A plain heartbeat stored at 04Z gave the older writer an attempt time it states itself."""
    days = snap._trading_days_from(date(2026, 12, 8), 20)
    rt = f"rt-r67-{stated}"
    reads = [snap._r49_read("idle", rt, d) for d in days]
    last = reads[-1]
    last["metadata"].pop("performance_telemetry", None)

    def beat(name, hour, metadata):
        out = _r66_event(last, f"{rt}-{name}", "heartbeat", hour=hour)
        out["metadata"] = metadata
        return out

    at = f"{days[-1]}T11:59:59+08:00" if stated == "offset" else f"{days[-1]}T03:59:59Z"
    perf = {"status": "unchanged", "attempted_at": at}
    if stated == "diagnostic":
        perf = {"diagnostic": perf}
    source_beat = beat("attempt", "04", {"performance_telemetry": perf})
    extra = [source_beat, beat("plain", "05", {})]
    if stated == "same_instant":
        extra.insert(0, beat("twin", "04", {}))
    history = sorted([*reads, *extra], key=lambda e: e["created_at"])
    fresh = _fresh(tmp_path, history)
    path = tmp_path / "legacy.json"
    snap._write_real_b9495a9d_summary(path, history)
    database = postgres(history)
    for _ in range(2):
        served = _upgrade(path, history, database, reads, _through(history))
        assert served["pool_drawdown_ladder_history"] == fresh["pool_drawdown_ladder_history"]
        assert served["pool_drawdown_ladder_history"]["history_complete"] is True
        assert _risk(served) == _risk(fresh)
        _assert_probes(monkeypatch, served, fresh, history, passes=True)
