"""Opt-in control-room views on the calibrated real hosted row shapes; no main imports."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from services.control_plane.bff.pm12 import service as pm12
from services.control_plane.bff.personas import service as ps
from services.control_plane.bff.tests import test_control_room_cpu_inventory as inventory
from services.control_plane.bff.tests import test_cockpit_hosted_scale_routes as hs
from services.control_plane.bff.tests import test_pm12_request_scoped_reads as source

calibrated_control_room_client = hs.calibrated_control_room_client
AUTH = {"Authorization": source._make_auth_header()}
FOUR_READS = (
    "/bff/management/cockpit?view=overview",
    "/bff/management/quarterly-ranking?view=countdown",
    "/bff/management/shell-summary",
    "/bff/management/data-sources/summary?page_size=200",
)
CAPITAL_FIELDS = ("totalNav", "totalCash", "grossExposure", "pnlToday", "total_pnl", "currency", "as_of", "unavailable_reasons")
BREAKDOWN_FIELDS = ("persona_id", "persona_name", "nav", "cash", "gross_exposure", "pnl", "pnl_today")
OMITTED = {"human_inbox", "operator_home", "alerts", "anomalies"}


@pytest.fixture(autouse=True)
def _isolated_cockpit_read_model():
    # The tenant read model is process-wide; one test's stored overview must not
    # stand in for another test's fixture.
    from services.control_plane.bff.management_read_models.cockpit_read_model import COCKPIT_READ_MODEL
    COCKPIT_READ_MODEL.clear()
    yield
    COCKPIT_READ_MODEL.clear()


# Only six wall-clock metadata fields differ across independent reads. Business
# as_of values and all other source facts remain part of every parity assertion.
def stable(value):
    if isinstance(value, dict):
        # built_at is the read model's own stamp (absent from the per-request default view).
        return {key: "<TIMESTAMP>" if key in {"snapshot_at", "observed_time", "last_known_at", "last_confirmed_at", "checked_at", "computed_at"} and isinstance(item, str)
                else stable(item) for key, item in value.items() if key != "built_at"}
    if isinstance(value, list):
        return [stable(item) for item in value]
    return value


def get(client, path):
    response = client.get(path, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def test_countdown_parity_and_no_provisioning_or_evidence(calibrated_control_room_client):
    client, server = calibrated_control_room_client
    full = get(client, "/bff/management/quarterly-ranking?page_size=200")["data"]
    formula = get(client, "/bff/management/quarterly-ranking/formula")["data"]
    hs._clear_all_caches(server)
    payload = get(client, FOUR_READS[1])
    data = payload["data"]
    assert payload["meta"]["view"] == data["view"] == "countdown"
    assert data["quarter"] == full["quarter"]
    assert data["formula_version"] == formula["formula_version"]
    expected = [{key: item[key] for key in ("persona_id", "quarter", "eligible")} for item in full["items"]]
    assert data["items"] == expected
    assert data["eligible_count"] == sum(item["eligible"] is True for item in full["items"]) == 3
    assert data["disqualified_count"] == len(expected) - data["eligible_count"]
    assert data["total_count"] == len(expected)
    assert server.ledger.calls == 0
    assert server.snapshot_counts().get("evidence_items_collection", 0) == 0
    # The source fixture is the hosted cohort, including retired release probes and paper owners.
    assert len(server.dataset["personas"]) >= 173
    assert any(row.get("state") == "retired" for row in server.dataset["personas"])


@pytest.mark.parametrize("state", ["draft", "provisioning", "active", "retired", "paper"])
def test_countdown_real_persona_state_parity(calibrated_control_room_client, monkeypatch, state):
    client, server = calibrated_control_room_client
    # Use complete real directory, session, binding and ledger rows; change one
    # canonical lifecycle state in both the directory and its full-read merge.
    original_directory = ps._fleet_persona_directory
    original_records = ps._list_persona_records
    target = hs.TRADERS[0]["persona_id"]
    def with_state(rows):
        rows = copy.deepcopy(rows)
        for row in rows:
            if str(row.get("persona_id") or row.get("id")) == target:
                row.update(state=state, lifecycle_state=state, owner_lifecycle_state=state)
                row.setdefault("metadata", {}).update(lifecycle_state=state)
        return rows
    monkeypatch.setattr(ps, "_fleet_persona_directory", lambda *args, **kwargs: with_state(original_directory(*args, **kwargs)))
    monkeypatch.setattr(ps, "_list_persona_records", lambda *args, **kwargs: with_state(original_records(*args, **kwargs)))
    hs._clear_all_caches(server)
    full = get(client, "/bff/management/quarterly-ranking?page_size=200")["data"]
    hs._clear_all_caches(server)
    countdown = get(client, FOUR_READS[1])["data"]
    assert countdown["items"] == [{key: row[key] for key in ("persona_id", "quarter", "eligible")} for row in full["items"]]
    assert countdown["eligible_count"] == sum(row["eligible"] is True for row in full["items"])
    assert countdown["disqualified_count"] == sum(row["eligible"] is not True for row in full["items"])
    assert countdown["quarter"] == full["quarter"]


def test_overview_keeps_rendered_sections_and_capital_without_unused_reads(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    full = get(client, "/bff/management/cockpit")
    book = get(client, "/bff/management/portfolio-book")["data"]
    assert full["data"]["human_inbox"]["data"]["items"]
    assert full["data"]["alerts"]["items"]
    assert full["data"]["anomalies"]
    for name in ("get_human_inbox", "get_operator_home", "get_operator_alerts", "get_management_anomalies"):
        def forbidden(**kwargs):
            pytest.fail("overview computed an unrequested section")
        monkeypatch.setattr(server.cockpit_service, name, forbidden)
    hs._clear_all_caches(server)
    payload = get(client, FOUR_READS[0])
    data = payload["data"]
    assert data["view"] == payload["meta"]["view"] == "overview"
    assert set(payload["meta"]["not_requested_sections"]) == OMITTED
    assert not OMITTED.intersection(data)
    assert not data["incomplete_sections"]
    for key in ("system_health", "today"):
        assert stable(data[key]) == stable(full["data"][key])
    assert stable(data["trading_pulse"]["rankings"]) == stable(full["data"]["trading_pulse"]["rankings"])
    assert stable(data["attention"]["items"]) == stable(full["data"]["attention"]["items"])
    assert "runtime_rows" not in data["trading_pulse"] and "cards" not in data["trading_pulse"]
    assert "active_items" not in data["attention"] and "stale_items" not in data["attention"]
    for name, surface in payload["meta"]["surfaces"].items():
        if name in OMITTED | {"management_anomalies"}:
            assert surface["status"] == "not_requested"
        elif name != "capital_snapshot":
            assert stable(surface) == stable(full["meta"]["surfaces"][name])
    capital = data["portfolio_book_summary"]
    assert {key: capital[key] for key in CAPITAL_FIELDS} == {key: book[key] for key in CAPITAL_FIELDS}
    assert capital["persona_breakdown"] == [{key: row[key] for key in BREAKDOWN_FIELDS} for row in book["persona_breakdown"]]


@pytest.mark.parametrize("failure", [RuntimeError("owner failed"), TimeoutError("owner timeout")])
def test_capital_failure_has_named_state_and_nulls(calibrated_control_room_client, monkeypatch, failure):
    client, server = calibrated_control_room_client
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(pm12, "_control_room_capital_snapshot", fail)
    payload = get(client, FOUR_READS[0])
    assert payload["meta"]["surfaces"]["capital_snapshot"]["status"] == "unavailable"
    capital = payload["data"]["portfolio_book_summary"]
    assert capital["totalNav"] is None and capital["pnlToday"] is None
    assert capital["unavailable_reasons"]["capital_snapshot"] == ("build_deadline_exceeded" if isinstance(failure, TimeoutError) else "capital_read_error")


def test_overview_building_state_replaces_timeout_partial(calibrated_control_room_client):
    """Replaces test_overview_timeout_preserves_completed_sections: the overview has no response
    deadline, so its unfinished state is the read model's `building` answer."""
    client, server = calibrated_control_room_client
    from services.control_plane.bff.management_read_models.cockpit_read_model import COCKPIT_READ_MODEL
    complete = get(client, FOUR_READS[0])
    assert complete["meta"]["read_model"]["status"] in {"current", "refreshing"}
    COCKPIT_READ_MODEL.clear()
    building = COCKPIT_READ_MODEL._building(
        lambda sections, at: server.cockpit_service.compose_management_cockpit_sections(
            dict(sections), snapshot_at=at, view="overview"))
    assert building["meta"]["read_model"]["status"] == "building"
    assert building["meta"]["surfaces"]["capital_snapshot"]["reason"] == "read_model_building"
    assert building["data"]["portfolio_book_summary"]["totalNav"] is None
    assert building["data"]["portfolio_book_summary"]["unavailable_reasons"] == {"capital_snapshot": "read_model_building"}
    assert set(building["meta"]["not_requested_sections"]) == OMITTED
    assert not OMITTED.intersection(building["meta"]["incomplete_sections"])
    assert "read_timeout" not in json.dumps(building)
    assert complete["data"]["portfolio_book_summary"]["totalNav"] is not None


def test_unknown_views_are_rejected(calibrated_control_room_client):
    client, _ = calibrated_control_room_client
    for route in ("cockpit", "quarterly-ranking"):
        assert client.get(f"/bff/management/{route}?view=unknown", headers=AUTH).status_code == 422


@pytest.mark.skipif(not os.getenv("CONTROL_ROOM_SLIM_VIEWS_OUTPUT"), reason="opt-in measurement, no timing gate")
def test_opt_in_paired_six_to_four_reads(calibrated_control_room_client):
    client, server = calibrated_control_room_client
    rounds = []
    for _ in range(5):
        before = inventory._measure_unprofiled_concurrent(client, server, hs.CONTROL_ROOM_SIX_ROUTES, AUTH, repeats=1)
        after = inventory._measure_unprofiled_concurrent(client, server, FOUR_READS, AUTH, repeats=1)
        # Retained output equality on every measured round, not just the final sample.
        full = before["bodies"][hs.CONTROL_ROOM_SIX_ROUTES[0]]["data"]
        slim = after["bodies"][FOUR_READS[0]]["data"]
        assert stable(slim["system_health"]) == stable(full["system_health"])
        assert stable(slim["trading_pulse"]["rankings"]) == stable(full["trading_pulse"]["rankings"])
        for name in ("today", "attention"):
            assert stable(slim[name]["items"]) == stable(full[name]["items"])
        book = before["bodies"][hs.CONTROL_ROOM_SIX_ROUTES[1]]["data"]
        capital = slim["portfolio_book_summary"]
        assert {key: capital[key] for key in CAPITAL_FIELDS} == {key: book[key] for key in CAPITAL_FIELDS}
        assert capital["persona_breakdown"] == [{key: row[key] for key in BREAKDOWN_FIELDS} for row in book["persona_breakdown"]]
        ranking = before["bodies"][hs.CONTROL_ROOM_SIX_ROUTES[2]]["data"]
        countdown = after["bodies"][FOUR_READS[1]]["data"]
        assert countdown["quarter"] == ranking["quarter"]
        assert countdown["formula_version"] == before["bodies"][hs.CONTROL_ROOM_SIX_ROUTES[3]]["data"]["formula_version"]
        assert countdown["items"] == [{key: row[key] for key in ("persona_id", "quarter", "eligible")} for row in ranking["items"]]
        for route in FOUR_READS[2:]:
            assert stable(before["bodies"][route]) == stable(after["bodies"][route])
        for measurement in (before, after):
            measurement["read_timeout_surfaces"] = {
                route: [name for name, surface in body.get("meta", {}).get("surfaces", {}).items()
                        if isinstance(surface, dict) and surface.get("reason") == "read_timeout"]
                for route, body in measurement["bodies"].items()
            }
            measurement.pop("bodies")
        rounds.append({"before": before, "after": after})
    Path(os.environ["CONTROL_ROOM_SLIM_VIEWS_OUTPUT"]).write_text(json.dumps({"rounds": rounds}, indent=2) + "\n")
