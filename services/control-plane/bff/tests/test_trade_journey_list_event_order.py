"""Event ordering on the recorded hosted rows, through the real PostgreSQL reader."""
from __future__ import annotations

import json
import os
from collections import Counter
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
import psycopg
from psycopg.types.json import Jsonb

from services.control_plane.bff.trade_journey_projection_store import TradeJourneyProjectionStore, InvalidPageToken
from services.trade_journey.projection_store import ProjectionStore
from services.trade_journey.test_projection_store import _ephemeral_pg_cluster  # noqa: F401

ROOT = Path(__file__).resolve().parents[4]
CAPTURE = json.loads((ROOT / "acceptance/fixtures/hosted_trade_journeys_list_order_20261201.json").read_text())
ROWS = CAPTURE["order_by_write_time"]
SCOPE = {"tenant_id": "tenant-dev", "environment": "paper"}


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def expected(sort="updated_at_desc", rows=ROWS):
    field = "first_occurred_at" if sort.startswith("created") else "last_occurred_at"
    return [r["journey_id"] for r in sorted(rows, key=lambda r: (instant(r[field]), r["journey_id"]), reverse=sort.endswith("desc"))]


@pytest.fixture(scope="module")
def recorded_reader(_ephemeral_pg_cluster):
    dsn = _ephemeral_pg_cluster
    schema = "test_event_order_" + uuid4().hex[:8]
    writer = ProjectionStore(dsn, schema=schema, bootstrap=True)
    # Re-applying all migrations proves the concurrent IF NOT EXISTS path is safe.
    writer.bootstrap_schema()
    columns = list(ROWS[0])
    try:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            for row in ROWS:
                values = [Jsonb(row[c]) if isinstance(row[c], dict) else row[c] for c in columns]
                cur.execute(f"INSERT INTO {schema}.journeys ({', '.join(columns)}, first_ingested_seq, last_ingested_seq) VALUES ({', '.join(['%s'] * len(columns))}, 1, 1)", values)
        yield TradeJourneyProjectionStore(dsn, schema=schema, token_secret="event-order-test-secret")
    finally:
        writer.close()
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.mark.parametrize("sort", ["updated_at_desc", "updated_at_asc", "created_at_desc", "created_at_asc"])
def test_real_rows_sort_and_keyset_pages(recorded_reader, sort):
    reader = recorded_reader
    seen, token = [], None
    while True:
        page = reader.page_journeys(**SCOPE, sort=sort, page_size=3, page_token=token)
        seen.extend(p.journey_id for p in page.items)
        for p in page.items:
            raw = next(r for r in ROWS if r["journey_id"] == p.journey_id)
            assert instant(p.snapshot["updated_at"]) == instant(raw["last_occurred_at"])
            assert instant(p.snapshot["created_at"]) == instant(raw["first_occurred_at"])
        token = page.next_page_token
        if not token:
            break
    assert seen == expected(sort)
    assert len(seen) == len(set(seen)) == len(ROWS)
    if sort == "updated_at_desc":
        assert seen[0].startswith("tj_57d5c248")
        late_rewrites = ROWS[:4]
        assert all(instant(r["updated_at"]).date().isoformat() == "2026-12-01" for r in late_rewrites)
        for old in late_rewrites:
            assert all(seen.index(r["journey_id"]) < seen.index(old["journey_id"]) for r in ROWS if instant(r["last_occurred_at"]) > instant(old["last_occurred_at"]))
        assert sum(r["last_occurred_at"] == "2026-11-30T06:48:16+00:00" for r in ROWS) == 4


@pytest.mark.parametrize("filters", [{"date_from": "2026-11-30T00:00:00Z"}, {"date_to": "2026-11-19T00:00:00Z"}, {"date_from": "2026-11-17T00:00:00Z", "date_to": "2026-11-19T00:00:00Z"}])
def test_date_filters_use_event_instant(recorded_reader, filters):
    rows = [r for r in ROWS if (not filters.get("date_from") or instant(r["last_occurred_at"]) >= instant(filters["date_from"])) and (not filters.get("date_to") or instant(r["last_occurred_at"]) <= instant(filters["date_to"]))]
    page = recorded_reader.page_journeys(**SCOPE, filters=filters, page_size=200)
    assert [p.journey_id for p in page.items] == expected(rows=rows)
    assert page.total == len(rows)


def test_cursor_still_rejects_other_sort_filter_or_scope(recorded_reader):
    page = recorded_reader.page_journeys(**SCOPE, page_size=3)
    assert page.next_page_token
    old_payload = recorded_reader.tokens.decode(page.next_page_token, expected={})
    old_payload["v"] = 1
    old_payload["after"][0] = ROWS[0]["updated_at"]
    with pytest.raises(InvalidPageToken):
        recorded_reader.page_journeys(**SCOPE, page_token=recorded_reader.tokens.encode(old_payload))
    for change in ({"sort": "created_at_desc"}, {"sort": "updated_at_asc"}, {"filters": {"status": "expired"}}, {"filters": {"date_to": "2026-12-01T00:00:00Z"}}, {"tenant_id": "other"}, {"environment": "live"}):
        with pytest.raises(InvalidPageToken):
            recorded_reader.page_journeys(**{**SCOPE, **change}, page_token=page.next_page_token)


def test_pulse_latest_outcome_uses_latest_business_event(recorded_reader):
    from services.control_plane.bff.management_read_models.service import _pulse_latest_outcome
    # Both rows and their identifiers/timestamps are unmodified hosted data:
    # tj_9e434d56 (Nov 24 event, Nov 25 20:48 write) versus tj_00ad6034
    # (Nov 25 12:11 event, Nov 25 13:38 write) in the same paper binding.
    row = ROWS[4]
    ids = row["current_identity_summary"]["identifiers"]
    snap = "2026-11-26T00:00:00Z"
    matches = [r for r in ROWS if r["current_identity_summary"]["identifiers"].get("binding_id") == ids["binding_id"] and instant(r["last_occurred_at"]) <= instant(snap)]
    latest_id = expected(rows=matches)[0]
    latest = next(r for r in matches if r["journey_id"] == latest_id)
    assert any(instant(r["updated_at"]) > instant(latest["updated_at"]) for r in matches)
    binding = {"tenant_id": "tenant-dev", "deployment_stage": "paper", **{k: ids[k][0] for k in ("persona_id", "runtime_id", "binding_id")}}
    result = _pulse_latest_outcome(recorded_reader, binding, snap)
    assert result["status"] == "available", result
    assert result["journey_id"] == latest_id
    assert latest_id.startswith("tj_00ad6034")


def test_agora_scan_keeps_period_call_and_reads_only_event_period(recorded_reader, monkeypatch):
    from services.control_plane.bff.agora.performance.journeys import scan_owner_journeys
    calls = []
    original = recorded_reader.page_journeys
    def capture(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)
    monkeypatch.setattr(recorded_reader, "page_journeys", capture)
    now = instant("2026-12-01T00:00:00Z")
    scan = scan_owner_journeys(recorded_reader, **SCOPE, owner_user_id="unrecorded-owner", period="7d", now=now)
    assert scan.status == "available"
    expected_rows = [r for r in ROWS if instant(r["last_occurred_at"]) >= instant("2026-11-24T00:00:00Z")]
    assert scan.scanned == scan.scope_total == len(expected_rows)
    # This capture has no stage-history ownership proof, so the scan must stay private.
    assert scan.projections == []
    assert len(calls) == 1
    assert calls[0]["sort"] == "updated_at_desc"
    assert calls[0]["filters"] == {"date_from": "2026-11-24T00:00:00Z"}


def walk(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from walk(child)


def test_hosted_scale_plans_use_event_indexes(recorded_reader):
    reader = recorded_reader
    with psycopg.connect(reader.dsn) as conn, conn.cursor() as cur:
        # Match hosted status skew (158142 rows), reduced by 11 to the required
        # 158131-row baseline. Keep unmodified captured rows and full JSON shapes;
        # generated rows use older events and separate identities.
        populations = {"unreconciled": 111014, "no_order": 36171,
                       "completed_with_variance": 6943, "completed": 3774,
                       "failed": 202, "expired": 16, "open": 11}
        for status, count in Counter(r["status"] for r in ROWS).items():
            populations[status] -= count
        identity = deepcopy(ROWS[4]["current_identity_summary"])
        identity["identifiers"] = {
            key: ["capacity-only" for _ in values]
            for key, values in identity["identifiers"].items()
        }
        cur.execute(f"""INSERT INTO {reader.schema}.journeys
            (tenant_id, environment, journey_id, status, first_occurred_at, last_occurred_at,
             first_ingested_seq, last_ingested_seq, stage_coverage, current_identity_summary)
            SELECT 'tenant-dev', 'paper', 'capacity-' || status || '-' || n, status,
                '2026-10-01'::timestamptz + n * interval '1 second',
                '2026-10-01'::timestamptz + n * interval '1 second', 1, 1,
                %s::jsonb, %s::jsonb
            FROM unnest(%s::text[], %s::int[]) AS populations(status, count)
            CROSS JOIN LATERAL generate_series(1, count) n""",
            (Jsonb(ROWS[4]["stage_coverage"]), Jsonb(identity),
             list(populations), list(populations.values())))
        cur.execute(f"ANALYZE {reader.schema}.journeys")
        cur.execute(f"SELECT COUNT(*) FROM {reader.schema}.journeys WHERE tenant_id='tenant-dev' AND environment='paper'")
        assert cur.fetchone()[0] == 158131
    ids = ROWS[4]["current_identity_summary"]["identifiers"]
    cases = {
        "default": ({}, 25, "idx_journeys_tenant_env_last_occurred_journey"),
        "status": ({"status": "completed"}, 25, "idx_journeys_tenant_env_status_last_occurred_journey"),
        "status_open": ({"status": "open"}, 25, None),
        "persona": ({"persona_id": ids["persona_id"][0]}, 25, None),
        "pulse": ({**{k: ids[k][0] for k in ("persona_id", "runtime_id", "binding_id")}, "date_to": "2026-12-02T00:00:00Z"}, 1, None),
    }
    cases = {name: (filters, size, index, "updated_at_desc")
             for name, (filters, size, index) in cases.items()}
    cases.update({
        "created_desc": ({}, 50, "idx_journeys_tenant_env_first_occurred_journey", "created_at_desc"),
        "created_asc": ({}, 50, "idx_journeys_tenant_env_first_occurred_journey", "created_at_asc"),
        "created_status": ({"status": "completed"}, 50, "idx_journeys_tenant_env_status_first_occurred_journey", "created_at_desc"),
        "created_unreconciled": ({"status": "unreconciled"}, 50, "idx_journeys_tenant_env_status_first_occurred_journey", "created_at_desc"),
    })
    reports = {}
    try:
        with psycopg.connect(reader.dsn) as conn, conn.cursor() as cur:
            for name, (filters, size, index, sort) in cases.items():
                clauses, params = reader._journey_where(**SCOPE, filters=filters)
                sql, params = reader._journey_page_query(clauses, params, sort=sort, page_size=size)
                cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
                report = cur.fetchone()[0][0]
                reports[name] = report
                nodes = list(walk(report["Plan"]))
                assert not any("Seq Scan" in n["Node Type"] and n.get("Relation Name") == "journeys" for n in nodes), report
                if index:
                    assert index in {n.get("Index Name") for n in nodes}, report
                    assert not any("Sort" in n["Node Type"] for n in nodes), report
            # Total query with probe personas present (array and scalar persona_id shapes):
            # no heap scan of journeys, same numbers as the exclusion COUNT.
            probe_ids = [f"persona-probe-{i}" for i in range(30)]
            probe_identity = deepcopy(ROWS[4]["current_identity_summary"])
            for n in range(73):
                shape = [probe_ids[n % 30]] if n % 2 else probe_ids[n % 30]
                probe_identity["identifiers"]["persona_id"] = shape
                cur.execute(f"""INSERT INTO {reader.schema}.journeys
                    (tenant_id, environment, journey_id, status, first_occurred_at, last_occurred_at,
                     first_ingested_seq, last_ingested_seq, stage_coverage, current_identity_summary)
                    VALUES ('tenant-dev', 'paper', %s, 'completed', '2026-10-02', '2026-10-02', 1, 1, %s::jsonb, %s::jsonb)""",
                    (f"capacity-probe-{n}", Jsonb(ROWS[4]["stage_coverage"]), Jsonb(probe_identity)))
            conn.commit()
            conn.autocommit = True  # VACUUM (visibility map, as autovacuum keeps it on hosted) cannot run in a transaction
            cur.execute(f"VACUUM (PARALLEL 0, ANALYZE) {reader.schema}.journeys")
            conn.autocommit = False
            total_reports = {}
            for name, filters in {"default": {}, "status": {"status": "completed"}}.items():
                filters = {**filters, "exclude_persona_ids": probe_ids}
                sink = []
                clauses, params = reader._journey_where(**SCOPE, filters=filters, probe_exclusion_sink=sink)
                sql, sql_params = reader._journey_total_query(clauses, params, sink)
                cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, sql_params)
                report = cur.fetchone()[0][0]
                total_reports["total_" + name] = report
                assert not any("Seq Scan" in n["Node Type"] and n.get("Relation Name") == "journeys" for n in walk(report["Plan"])), [(n["Node Type"], n.get("Relation Name"), n.get("Index Name")) for n in walk(report["Plan"])]
                if name == "status":
                    filters_text = " ".join(str(n.get("Filter") or "") for n in walk(report["Plan"]))
                    # The planner may serve the containment ORs from the GIN index (Recheck/Index Cond)
                    # and leave only the cheap ?| test as Filter; if both are filters, ?| comes first.
                    assert "?|" in filters_text, filters_text
                    if "@>" in filters_text:
                        assert filters_text.index("?|") < filters_text.index("@>"), filters_text
                cur.execute(sql, sql_params)
                new_total = cur.fetchone()[0]
                cur.execute(f"SELECT COUNT(*) FROM {reader.schema}.journeys WHERE {' AND '.join(clauses)}", params)
                assert new_total == cur.fetchone()[0]
            reports.update(total_reports)
            cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname=%s AND tablename='journeys'", (reader.schema,))
            indexes = {r[0] for r in cur.fetchall()}
            assert {"idx_journeys_tenant_env_updated_journey", "idx_journeys_tenant_env_created_journey", "idx_journeys_tenant_env_status_updated_journey"} <= indexes
        if os.getenv("TRADE_JOURNEY_PLAN_EVIDENCE"):
            Path(os.environ["TRADE_JOURNEY_PLAN_EVIDENCE"]).write_text(json.dumps(reports, indent=2) + "\n")
    finally:
        with psycopg.connect(reader.dsn) as conn, conn.cursor() as cur:
            cur.execute(f"DELETE FROM {reader.schema}.journeys WHERE journey_id LIKE 'capacity-%'")
