"""TRADE-JOURNEY-LIST-READ-COST-20261205: exact list total without a heap scan; open-only incident link."""
from __future__ import annotations

import json
from copy import deepcopy

import psycopg
import pytest
from psycopg.types.json import Jsonb

from services.control_plane.bff.tests.test_trade_journey_list_event_order import (  # noqa: F401
    ROWS, SCOPE, _ephemeral_pg_cluster, recorded_reader,
)
from services.control_plane.bff.tests import test_trade_journey_readable as readable

REAL_PERSONAS = sorted({r["current_identity_summary"]["identifiers"]["persona_id"][0]
                        for r in ROWS if r["current_identity_summary"]["identifiers"].get("persona_id")})


@pytest.fixture
def with_shape_rows(recorded_reader):
    """Extra rows with scalar persona_id, no persona_id and an unwrapped summary, next to the recorded rows."""
    reader = recorded_reader
    base = ROWS[4]
    variants = {}
    scalar = deepcopy(base["current_identity_summary"])
    scalar["identifiers"]["persona_id"] = REAL_PERSONAS[0]
    variants["scalar"] = scalar
    none = deepcopy(base["current_identity_summary"])
    none["identifiers"].pop("persona_id", None)
    variants["nopersona"] = none
    variants["unwrapped"] = {"persona_id": [REAL_PERSONAS[1]]}
    variants["scalar2"] = {**deepcopy(base["current_identity_summary"]), "identifiers": {**base["current_identity_summary"]["identifiers"], "persona_id": REAL_PERSONAS[1]}}
    with psycopg.connect(reader.dsn) as conn, conn.cursor() as cur:
        for name, identity in variants.items():
            cur.execute(f"""INSERT INTO {reader.schema}.journeys
                (tenant_id, environment, journey_id, status, first_occurred_at, last_occurred_at,
                 first_ingested_seq, last_ingested_seq, stage_coverage, current_identity_summary)
                VALUES ('tenant-dev', 'paper', %s, 'completed', '2026-11-18', '2026-11-18', 1, 1, %s::jsonb, %s::jsonb)""",
                (f"shape-{name}", Jsonb(base["stage_coverage"]), Jsonb(identity)))
    yield reader
    with psycopg.connect(reader.dsn) as conn, conn.cursor() as cur:
        cur.execute(f"DELETE FROM {reader.schema}.journeys WHERE journey_id LIKE 'shape-%'")


def _old_total(reader, filters):
    clauses, params = reader._journey_where(**SCOPE, filters=filters)
    with psycopg.connect(reader.dsn) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM {reader.schema}.journeys WHERE {' AND '.join(clauses)}", params)
        return cur.fetchone()[0]


ids = ROWS[4]["current_identity_summary"]["identifiers"]
FILTER_CASES = {
    "default": {},
    "status": {"status": "completed"},
    "status_variance": {"status": "completed_with_variance"},
    "status_unreconciled": {"status": "unreconciled"},
    "status_persona": {"status": "completed", "persona_id": REAL_PERSONAS[0]},
    "date_from": {"date_from": "2026-11-24T00:00:00Z"},
    "stage": {"stage": "order_submission"},
    "attention": {"attention": "attention"},
    "q_exact": {"q": ids["binding_id"][0]},
    "q_like": {"q": "persona-"},
    "persona": {"persona_id": REAL_PERSONAS[0]},
}


@pytest.mark.parametrize("probe_ids", [
    [], [REAL_PERSONAS[0]], REAL_PERSONAS[:2], [REAL_PERSONAS[1], "persona-not-present"], ["persona-not-present"],
], ids=["none", "one", "two", "mixed", "absent"])
@pytest.mark.parametrize("name", list(FILTER_CASES))
def test_total_equals_current_exclusion_count(with_shape_rows, name, probe_ids):
    reader = with_shape_rows
    base = FILTER_CASES[name]
    for filters in (base, {**base, "exclude_persona_ids": probe_ids}):
        page = reader.page_journeys(**SCOPE, filters=filters, page_size=5)
        assert page.total == _old_total(reader, filters), (name, filters)


def test_exclusion_actually_removes_rows_of_both_shapes(with_shape_rows):
    reader = with_shape_rows
    everything = reader.page_journeys(**SCOPE, page_size=1).total
    excluded = reader.page_journeys(**SCOPE, filters={"exclude_persona_ids": [REAL_PERSONAS[0]]}, page_size=1).total
    scalar_and_array = sum(1 for r in ROWS if REAL_PERSONAS[0] in r["current_identity_summary"]["identifiers"].get("persona_id", [])) + 1
    assert everything - excluded == scalar_and_array


# ---- open incident link ----
BINDING = readable.FIXTURE["journeys"]["tj_29473e86"]["identifiers"]["binding_id"][0]


def _incident(incident_id, status, binding):
    return {"incident_id": incident_id, "status": status, "title": "variance", "payload": {"binding_id": binding}}


def _owner(calls):
    newest = [_incident(f"inc-new-{i}", "resolved", f"rb-other-{i}") for i in range(1000)]
    older_open = _incident("infra-bff-cc9b3fe6cf4375", "open", BINDING)

    def list_incidents(open_only=False, **kwargs):
        calls.append({"open_only": open_only, **kwargs})
        return [older_open] if open_only else newest
    return list_incidents


def _variance_reader():
    return readable.Reader([readable.projection("tj_29473e86")])


def test_variance_row_links_open_incident_older_than_newest_1000():
    calls = []
    res = readable.client(_variance_reader(), list_incidents=_owner(calls)).get(readable.LIST, headers=readable.HEADERS)
    assert res.status_code == 200
    item = res.json()["data"]["items"][0]
    assert item["status"] == "completed_with_variance"
    assert json.dumps(item).count("infra-bff-cc9b3fe6cf4375") >= 1
    assert item["next_step"]["href"] == "/incidents/infra-bff-cc9b3fe6cf4375"
    assert calls == [{"open_only": True}]


def test_no_incident_read_without_variance_row():
    calls = []
    reader = readable.Reader([readable.projection("tj_79726064")])
    readable.client(reader, list_incidents=_owner(calls)).get(readable.LIST, headers=readable.HEADERS)
    assert calls == []


def test_failed_incident_read_still_returns_list_without_links():
    def boom(**kwargs):
        raise RuntimeError("owner down")
    res = readable.client(_variance_reader(), list_incidents=boom).get(readable.LIST, headers=readable.HEADERS)
    assert res.status_code == 200
    assert res.json()["data"]["items"][0]["next_step"]["action_needed"] != "review_open_incident"


def test_zero_argument_incident_reader_is_still_accepted():
    res = readable.client(_variance_reader(), list_incidents=lambda: [_incident("inc-legacy", "open", BINDING)]).get(readable.LIST, headers=readable.HEADERS)
    assert res.json()["data"]["items"][0]["next_step"]["href"] == "/incidents/inc-legacy"
