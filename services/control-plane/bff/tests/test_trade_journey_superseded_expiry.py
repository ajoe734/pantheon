"""A decision superseded by a publication keeps that reason on every surface."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import runpy
from uuid import uuid4

import pytest

from services.execution.lean_runtime.test_paper_signal_producer import retirement_producer, retirement_r2_case
from services.trade_journey.materializer import JourneyProjection
from services.control_plane.bff import trade_journeys as tj
from services.control_plane.bff.trade_journey_projection_store import TimelinePage
from services.control_plane.bff.tests.test_trade_journey_readable import Reader, HEADERS, LIST
from services.control_plane.bff.tests.test_trade_journey_parked_expired import assert_bodies, parked_client, project_events

SUPERSEDED = "superseded_by_publication"
GENERIC = "target_session_not_reconciled_by_expiry"
PROBE = Path(__file__).resolve().parents[4] / "acceptance/probes/trade-journey-parked-expired"
FIXTURES = Path(__file__).parent / "fixtures/trade_journey_superseded_20261214"


class TimelineReader(Reader):
    def page_timeline(self, **kwargs):
        [projection] = self.items
        return TimelinePage(items=projection.timeline, next_page_token=None, total=len(projection.timeline))


def before_this_change(projection):
    """The stored shape of rows projected before the projector kept reason_code."""
    old = deepcopy(projection)
    for event in old.timeline:
        event.pop("reason_code", None)
    return old


def timeline_of(projection, now):
    response = parked_client(TimelineReader([projection]), now).get(
        f"/bff/management/trade-journeys/{projection.journey_id}/timeline?tenant_id=tenant-dev&environment=paper", headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


def run_probe(projection, now, mutate=None):
    client = parked_client(TimelineReader([projection]), now)

    def fetch(path):
        response = client.get(path, headers=HEADERS)
        assert response.status_code == 200, response.text
        payload = response.json()
        if mutate:
            mutate(path, payload)
        return payload

    manifest = {"deployedAt": "2026-11-25T00:00:00Z"}
    return runpy.run_path(str(PROBE))["check"](fetch, manifest, now=now)


def assert_superseded(projection, now):
    row, detail = assert_bodies(projection, "expired", SUPERSEDED, now=now)
    assert row["next_step"] is None and detail["next_step"] is None
    assert timeline_of(projection, now)[-1]["reason_code"] == SUPERSEDED
    assert tj._attention_item(projection, now=now) is None
    return row


@pytest.mark.parametrize("retired_at,successor,before_retirement", [
    ("2026-11-27T04:00:00Z", "rb-replacement", True),
    ("2026-11-26T23:00:00Z", None, False),
])
@pytest.mark.parametrize("action", ["buy", "sell", "hold"])
def test_real_retirement_chain_old_and_new_projections(retired_at, successor, before_retirement, action):
    producer, store, emitter, raw, binding = retirement_producer(retired_at)
    binding["replacement_binding_id"] = successor
    producer.tick([binding], "2026-11-27T05:00:00Z")
    events = deepcopy(emitter.events)
    for event in events:  # the recording is HOLD; BUY/SELL are derived order intents
        event["metadata"]["side"] = action
        event["metadata"]["reason_detail"].pop("decision_action", None)
    projection = project_events(events)
    assert projection.timeline[-1]["reason_code"] == SUPERSEDED
    now = datetime(2026, 11, 27, 10, tzinfo=timezone.utc)
    for candidate in (projection, before_this_change(projection)):
        row = assert_superseded(candidate, now)
        detail = row["outcome"]["reason_detail"]
        settled = store.get_decision_record(raw["#intraday-pending"]["decision_id"] + "#intraday-settlement")
        for key in ("target_day", "expired_at", "retired_at", "retired_binding_id", "replacement_binding_id"):
            assert detail[key] == settled[key]
        assert detail["replacement_binding_id"] == successor
        assert detail["decision_day"] and detail["expires_at"] and detail["decision_action"] == action
        assert detail["target_open_before_retirement"] is before_retirement
        report = run_probe(candidate, now)
        assert (report["failed"], report["exit_code"], report["checked_expired"]) == ([], 0, 1)
    without_target = before_this_change(projection)
    without_target.timeline[-1].pop("execution_target_bar_start")
    assert "target_open_before_retirement" not in assert_superseded(without_target, now)["outcome"]["reason_detail"]


def pre_cutover_projection():
    """Real producer: retired after its target open, still unpriced at expiry."""
    producer, stores, old, new, _ = retirement_r2_case()
    producer._daily_bar_reader = producer._intraday_bar_reader = lambda *_: []
    producer._strategy = lambda *_: []
    producer.tick([old, new], "2026-12-02T02:00:00Z")
    # The park goes out under the retired binding, the close under its successor.
    events = sorted((e for b in (old, new) for e in producer._telemetry_for(b).events
                     if e["metadata"].get("decision_id") == "dec-r2-2026-11-30"), key=lambda e: e["sequence_no"])
    expire = events[-1]["metadata"]
    assert expire["reason_code"] == GENERIC
    assert expire["reason_detail"]["retired_binding_id"] == old["binding_id"]
    assert expire["reason_detail"]["expired_at"] != expire["reason_detail"]["retired_at"]
    for event in events:
        event["metadata"]["side"] = "buy"
        event["metadata"]["reason_detail"].pop("decision_action", None)
    return project_events(events)


def test_pre_cutover_expiry_without_price_stays_ordinary():
    projection = pre_cutover_projection()
    now = datetime(2026, 12, 2, 3, tzinfo=timezone.utc)
    for candidate in (projection, before_this_change(projection)):
        row, detail = assert_bodies(candidate, "expired", GENERIC, now=now)
        assert row["next_step"]["action_needed"] == detail["next_step"]["action_needed"] == "review_market_data_refresh"
        assert timeline_of(candidate, now)[-1]["reason_code"] == GENERIC
        assert run_probe(candidate, now)["failed"] == []


def recorded_hosted_projection():
    detail = json.loads((FIXTURES / "detail_tj_f16478e6.json").read_text())["data"]
    park = json.loads((FIXTURES / "timeline_tj_f16478e6.json").read_text())["data"]["items"][0]
    return JourneyProjection(detail["journey_id"], detail["tenant_id"], detail["environment"],
                             [park, detail["stage_events"]["trade_decision"]], detail,
                             detail["graph_edges"], detail["diagnostics"])


def test_recorded_hosted_old_projection_reads_superseded():
    projection = recorded_hosted_projection()
    assert "reason_code" not in projection.timeline[-1]
    now = datetime(2026, 12, 25, 4, tzinfo=timezone.utc)
    row = assert_superseded(projection, now)
    assert row["outcome"]["reason_detail"]["target_open_before_retirement"] is False
    assert row["outcome"]["reason_detail"]["decision_action"] == "buy"


@pytest.mark.parametrize("surface", ["reason", "next_step"])
def test_release_probe_rejects_old_answer_for_rows_projected_before_release(surface):
    projection = recorded_hosted_projection()
    now = datetime(2026, 12, 25, 4, tzinfo=timezone.utc)

    def mutate(path, payload):
        if "status=expired" not in path:
            if path.startswith("/bff/management/trade-journeys?"):
                payload["data"]["items"] = []  # isolate the 30-day scan
            return
        [row] = payload["data"]["items"]
        if surface == "reason":
            row["outcome"]["reason_code"] = GENERIC
        row["next_step"] = {"action_needed": "review_market_data_refresh"}

    failed = run_probe(projection, now, mutate)["failed"]
    prefix = "expire_outcome:" if surface == "reason" else "expire_next_step:"
    assert prefix + projection.journey_id in failed


def test_release_probe_bounds_the_recent_expired_scan_to_five_pages():
    check = runpy.run_path(str(PROBE))["check"]
    calls = []

    def fetch(path):
        more = "status=expired" in path
        if more:
            calls.append(path)
        return {"data": {"items": []}, "page_info": {"next_page_token": str(len(calls)) if more else None}}

    with pytest.raises(ValueError, match="page bound exceeded"):
        check(fetch, {"deployedAt": "2026-12-24T00:00:00Z"}, now=datetime(2026, 12, 25, tzinfo=timezone.utc))
    assert len(calls) == 5
    assert "from=2026-11-25" in calls[0] and "include_probe=false" in calls[0]


# (decision event fields, whether the list filter keeps it in attention)
SQL_CASES = {
    "recorded": ({}, False),
    "old-pair": ({"reason_code": None}, False),
    "clock-expiry": ({"reason_code": None, "reason_detail": {"retired_binding_id": "rb", "expired_at": "2026-12-02T02:00:00+00:00", "retired_at": "2026-12-01T10:00:00Z"}}, True),
    "explicit-other": ({"reason_code": GENERIC}, True),
    "no-binding": ({"reason_code": None, "reason_detail": {"expired_at": "x", "retired_at": "x"}}, True),
    "empty-times": ({"reason_code": None, "reason_detail": {"retired_binding_id": "rb", "expired_at": "", "retired_at": ""}}, True),
    "numeric-times": ({"reason_code": None, "reason_detail": {"retired_binding_id": "rb", "expired_at": 1, "retired_at": 1}}, True),
    "no-detail": ({"reason_code": None, "reason_detail": None}, True),
}


def test_postgres_attention_filter_matches_the_read_rule():
    import psycopg
    from services.trade_journey.projection_store import ProjectionStore
    from services.control_plane.bff.trade_journey_projection_store import TradeJourneyProjectionStore
    from services.control_plane.bff.tests.test_trade_journey_readable_residuals import _ephemeral_postgres_dsn

    gen = _ephemeral_postgres_dsn()
    dsn = next(gen)
    schema = "test_superseded_" + uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    base = recorded_hosted_projection()
    events = {}
    for name, (fields, _) in SQL_CASES.items():
        event = deepcopy(base.timeline[-1])
        event["reason_code"] = SUPERSEDED
        event.update(deepcopy(fields))
        events[name] = {key: value for key, value in event.items() if value is not None}
    real = pre_cutover_projection()
    for name, projection in (("real-pre-cutover", real), ("real-pre-cutover-old", before_this_change(real))):
        events[name] = projection.timeline[-1]
    try:
        ProjectionStore(dsn, schema=schema, bootstrap=True)
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            for index, (name, event) in enumerate(events.items(), 1):
                cur.execute(
                    f"INSERT INTO {schema}.journeys "
                    "(tenant_id, environment, journey_id, status, stage_coverage, is_terminal, first_occurred_at, last_occurred_at, first_ingested_seq, last_ingested_seq, current_identity_summary, diagnostic_summary, projection_revision) "
                    "VALUES ('tenant-dev','paper',%s,'expired',%s::jsonb,true,%s,%s,%s,%s,'{}'::jsonb,'{\"diagnostics\": []}'::jsonb,1)",
                    (name, json.dumps(base.snapshot["stages"]), now - timedelta(days=2), now - timedelta(days=1), index, index),
                )
                cur.execute(
                    f"INSERT INTO {schema}.journey_stages "
                    "(tenant_id, environment, journey_id, source_event_id, stage_name, stage_status, stage_ordinal, source_ingested_seq, event_sequence, occurred_at, recorded_at, contract_fields) "
                    "VALUES ('tenant-dev','paper',%s,%s,'trade_decision','expired',8,%s,2,%s,%s,%s::jsonb)",
                    (name, "event-" + name, index, now - timedelta(days=1), now, json.dumps(event)),
                )
        reader = TradeJourneyProjectionStore(dsn, schema=schema, token_secret="s" * 16)
        page = reader.page_journeys(tenant_id="tenant-dev", environment="paper", filters={"attention": "attention"}, page_size=50)
        kept = {name for name, (_, in_attention) in SQL_CASES.items() if in_attention}
        kept |= {"real-pre-cutover", "real-pre-cutover-old"}
        assert {p.journey_id for p in page.items} == kept
        for name, event in events.items():
            assert tj._is_superseded_expiry(event) is (name not in kept), name
        client = parked_client(reader, now)
        for value in ("attention", "recon_mismatch", "partial_fill", "broker_reject", "risk_reject"):
            response = client.get(LIST + "&attention=" + value, headers=HEADERS)
            assert response.status_code == 200, response.text
            assert response.json()["page_info"]["total"] == (len(kept) if value == "attention" else 0)
        response = client.get("/bff/management/trade-journeys/attention?tenant_id=tenant-dev&environment=paper", headers=HEADERS)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["items"] == []
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        gen.close()
