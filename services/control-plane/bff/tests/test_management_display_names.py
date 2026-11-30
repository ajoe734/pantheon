"""BFF-MGMT-DISPLAY-NAMES-20261120: management rows carry BFF-resolved persona/strategy names."""
from __future__ import annotations

import pytest

from services.control_plane.bff.core import display_names
from services.control_plane.bff.core.display_names import (
    DisplayNameResolver,
    annotate_subject_row,
    configure_display_name_source,
)
from services.control_plane.bff.core.owner_reads import request_read_scope
from services.control_plane.bff.governance.human_inbox import _human_inbox_incident_item
from services.control_plane.bff.incidents.service import (
    _project_bff_incident_case,
    _project_incident_detail_incident,
    _project_incident_home_item,
)
from services.control_plane.bff.meetings.router import _annotate_meeting_envelope
from services.control_plane.bff.meetings.client import shape_meeting_detail
from services.control_plane.bff.research.routes.artifacts import _annotate_artifact_payload


class CountingStore:
    def __init__(self, *, fail_strategies: bool = False):
        self.calls = {"personas": 0, "strategies": 0, "bindings": 0}
        self.fail_strategies = fail_strategies

    def list_personas(self):
        self.calls["personas"] += 1
        return [
            {"persona_id": "persona-a", "display_name": "Alpha Trader"},
            {"persona_id": "persona-b", "metadata": {"name": "Beta Chair"}},
        ]

    def get_strategy_labels(self):
        self.calls["strategies"] += 1
        if self.fail_strategies:
            raise RuntimeError("owner down")
        return {"strategy-1": {"title": "Momentum One", "name": "Momentum One"}}

    def list_runtime_bindings(self):
        self.calls["bindings"] += 1
        return [{"binding_id": "rb-1", "persona_id": "persona-a", "strategy_id": "strategy-1"}]


@pytest.fixture
def store():
    s = CountingStore()
    configure_display_name_source(s)
    yield s
    configure_display_name_source(None)


def test_resolver_names_fallback_and_flag(store):
    names = DisplayNameResolver()
    assert names.persona("persona-a") == ("Alpha Trader", False)
    assert names.persona("persona-b") == ("Beta Chair", False)
    assert names.persona("persona-zzz") == ("persona-zzz", True)
    assert names.strategy("strategy-1") == ("Momentum One", False)
    row = names.annotate({"persona_id": "persona-x", "strategy_id": "strategy-1", "name": "kept"})
    assert row["persona_display_name"] == "persona-x"
    assert row["persona_name_missing"] is True
    assert row["strategy_display_name"] == "Momentum One"
    assert "strategy_name_missing" not in row
    assert row["name"] == "kept"


def test_each_directory_is_read_once_per_request(store):
    with request_read_scope():
        for _ in range(5):  # several resolvers in one request share the owner reads
            names = DisplayNameResolver()
            for i in range(20):
                names.annotate({"persona_id": "persona-a", "strategy_id": "strategy-1"})
    assert store.calls == {"personas": 1, "strategies": 1, "bindings": 0}
    names = DisplayNameResolver()  # without a request scope the resolver itself still reads once
    for _ in range(10):
        names.annotate({"persona_id": "persona-a", "strategy_id": "strategy-1"})
    assert store.calls["personas"] == 2 and store.calls["strategies"] == 2


def test_owner_failure_falls_back_to_id():
    failing = CountingStore(fail_strategies=True)
    configure_display_name_source(failing)
    try:
        row = DisplayNameResolver().annotate({"persona_id": "persona-a", "strategy_id": "strategy-1"})
    finally:
        configure_display_name_source(None)
    assert row["persona_display_name"] == "Alpha Trader"
    assert row["strategy_display_name"] == "strategy-1"
    assert row["strategy_name_missing"] is True


def test_runtime_and_deployment_rows_get_names(store):
    names = DisplayNameResolver()
    runtime = names.annotate({"binding_id": "rb-1", "persona_id": "persona-a", "strategy_id": "strategy-1"})
    assert runtime["persona_display_name"] == "Alpha Trader"
    assert runtime["strategy_display_name"] == "Momentum One"
    assert runtime["binding_id"] == "rb-1"


def test_artifact_rows_name_registry_strategy(store):
    payload = {
        "items": [{"id": "reg-1", "name": "strategy-1", "source_kind": "registry"}],
        "data": [{"id": "reg-1", "name": "strategy-1", "source_kind": "registry"}],
    }
    out = _annotate_artifact_payload(payload)
    for row in out["items"] + out["data"]:
        assert row["name"] == "strategy-1"
        assert row["strategy_display_name"] == "Momentum One"
    detail = _annotate_artifact_payload({"data": {"id": "reg-1", "name": "strategy-9", "source_kind": "registry"}})
    assert detail["data"]["strategy_display_name"] == "strategy-9"
    assert detail["data"]["strategy_name_missing"] is True


def test_meeting_list_and_detail_carry_persona_names(store):
    listing = {
        "status": "ok",
        "items": [
            {
                "meeting_id": "m1",
                "chair_persona_id": "persona-b",
                "participants": [{"persona_id": "persona-a"}],
            }
        ],
    }
    listing["data"] = {"items": listing["items"]}
    _annotate_meeting_envelope(listing)
    row = listing["data"]["items"][0]
    assert row["chair_persona_display_name"] == "Beta Chair"
    assert row["participants"][0]["persona_display_name"] == "Alpha Trader"

    participants = [{"persona_id": "persona-a"}]
    detail = {"status": "ok", "chair_persona_id": "persona-b", "participants": participants}
    detail["data"] = {"status": "ok", "chair_persona_id": "persona-b", "participants": participants}
    _annotate_meeting_envelope(detail)
    assert detail["chair_persona_display_name"] == "Beta Chair"
    assert detail["data"]["chair_persona_display_name"] == "Beta Chair"
    assert participants[0]["persona_display_name"] == "Alpha Trader"


@pytest.mark.parametrize("status", ["open", "closed"])
def test_real_shaped_meeting_status_is_independent_of_name_read_availability(store, status):
    raw = {"meeting_id": "m1", "status": status, "chair_persona_id": "persona-b",
           "participants": [{"persona_id": "persona-a"}]}
    detail = shape_meeting_detail(raw, is_operator=True, caller_user_id="operator", snapshot_at="now")
    _annotate_meeting_envelope(detail)
    assert detail["status"] == detail["data"]["status"] == status
    assert detail["meta"]["status"] == "ok"
    for row in (detail, detail["data"]):
        assert row["chair_persona_display_name"] == "Beta Chair"
        assert row["participants"][0]["persona_display_name"] == "Alpha Trader"
    assert store.calls["personas"] == 1


@pytest.mark.parametrize("status", ["unavailable", "degraded", "denied"])
def test_unavailable_meeting_source_does_not_resolve_names(store, status):
    payload = {"status": "closed", "chair_persona_id": "persona-b", "meta": {"status": status}}
    assert _annotate_meeting_envelope(payload) == payload
    assert "chair_persona_display_name" not in payload
    assert store.calls["personas"] == 0


def test_incident_and_inbox_titles_are_presented_without_rewriting_stored_title(store):
    record = {
        "incident_id": "inc-1",
        "status": "open",
        "title": "Drawdown breach on rb-1",
        "binding_id": "rb-1",
    }
    case = _project_bff_incident_case(dict(record))
    assert case["title"] == "Drawdown breach on rb-1"
    assert case["title_display"] == "Drawdown breach on Alpha Trader / Momentum One"
    assert case["persona_display_name"] == "Alpha Trader"
    assert case["strategy_display_name"] == "Momentum One"

    home = _project_incident_home_item(dict(record))
    assert home["title"] == "Drawdown breach on rb-1"
    assert home["title_display"].endswith("Alpha Trader / Momentum One")
    detail = _project_incident_detail_incident(dict(record))
    assert detail["strategy_display_name"] == "Momentum One"

    item = _human_inbox_incident_item(dict(record))
    assert item["title"] == "Drawdown breach on rb-1"
    annotate_subject_row(DisplayNameResolver(), item)
    assert item["title_display"] == "Drawdown breach on Alpha Trader / Momentum One"
    assert item["persona_display_name"] == "Alpha Trader"


def test_lineage_nodes_resolve_persona_strategy_artifact_pool_and_run_names(store):
    names = DisplayNameResolver()
    nodes = [
        {"id": "persona-a", "label": "persona-a", "type": "Persona"},
        {"id": "reg-spec-1", "label": "reg-spec-1", "type": "Strategy", "strategy_id": "strategy-1", "version": "1.0.1"},
        {"id": "art-baseline", "label": "art-baseline", "type": "Artifact", "strategy_id": "strategy-1", "version": "1.0.0"},
        {"id": "art-1", "label": "art-1", "type": "Artifact", "strategy_id": "strategy-1", "version": "1.2.0"},
        {"id": "pool-1", "label": "pool-1", "type": "CapitalPool"},
        {"id": "run-1", "label": "run-1", "type": "Experiment"},
        {"id": "pool-shared", "label": "pool-shared", "type": "CapitalPool"},
        {"id": "reg-spec-2", "label": "reg-spec-2", "type": "Strategy", "strategy_id": "strategy-unknown", "version": "1.0.0"},
        {"id": "ds-1", "label": "ds-1", "type": "Dataset"},
    ]
    edges = [
        {"from": "run-1", "to": "reg-spec-1", "label": "source_run"},
        {"from": "reg-spec-1", "to": "art-1", "label": "source_strategy_spec"},
        {"from": "art-baseline", "to": "art-1", "label": "parent"},
        {"from": "art-1", "to": "persona-a", "label": "persona"},
        {"from": "art-baseline", "to": "pool-1", "label": "capital_pool"},
        {"from": "art-1", "to": "pool-1", "label": "capital_pool"},
        {"from": "art-1", "to": "pool-shared", "label": "capital_pool"},
        {"from": "reg-spec-2", "to": "pool-shared", "label": "capital_pool"},
        {"from": "ds-1", "to": "reg-spec-1", "label": "source_dataset"},
    ]
    annotated = {n["id"]: n for n in names.annotate_lineage_nodes(nodes, edges)}
    for nid, n in annotated.items():
        assert n["label"] == nid

    assert annotated["persona-a"]["display_name"] == "Alpha Trader"
    assert annotated["persona-a"]["name_missing"] is False
    assert annotated["reg-spec-1"]["display_name"] == "Momentum One"
    assert annotated["reg-spec-1"]["name_missing"] is False
    assert annotated["art-baseline"]["display_name"] == "Momentum One"
    assert annotated["art-baseline"]["name_missing"] is False
    assert annotated["art-1"]["display_name"] == "Momentum One"
    assert annotated["art-1"]["name_missing"] is False
    # pool-1 links to both baseline and forward artifacts of strategy-1 -> still one owning strategy
    assert annotated["pool-1"]["display_name"] == "Momentum One (CapitalPool)"
    assert annotated["pool-1"]["name_missing"] is False
    assert annotated["run-1"]["display_name"] == "Momentum One (Experiment)"
    assert annotated["run-1"]["name_missing"] is False
    # Shared across two distinct strategies: not one owning strategy -> null display_name
    assert annotated["pool-shared"]["display_name"] is None
    assert annotated["pool-shared"]["name_missing"] is True
    assert annotated["reg-spec-2"]["display_name"] is None
    assert annotated["reg-spec-2"]["name_missing"] is True
    assert annotated["ds-1"]["display_name"] is None
    assert annotated["ds-1"]["name_missing"] is True
    assert store.calls == {"personas": 1, "strategies": 1, "bindings": 0}
    assert names.surface() == {"status": "ok", "source": "display_name_resolver"}


def test_composed_store_still_wins_over_explicit_read_store_for_other_callers(monkeypatch):
    from services.control_plane.bff.personas import service as persona_service_mod

    composed = CountingStore()

    class _ComposedPersonaService:
        def get_read_store(self):
            return composed

    class ExplicitStore:
        def list_personas(self):
            return [{"persona_id": "persona-a", "display_name": "Wrong Explicit Name"}]

        def get_strategy_labels(self):
            return {"strategy-1": {"title": "Wrong Explicit Strategy"}}

    monkeypatch.setattr(persona_service_mod, "_composed_persona_service", _ComposedPersonaService(), raising=False)
    configure_display_name_source(None)

    # Runtimes pass an explicit read_store to current_resolver(read_store)
    runtime_row = display_names.current_resolver(ExplicitStore()).annotate(
        {"binding_id": "rb-1", "persona_id": "persona-a", "strategy_id": "strategy-1"}
    )
    assert runtime_row["persona_display_name"] == "Alpha Trader"
    assert runtime_row["strategy_display_name"] == "Momentum One"

    # Deployments call current_resolver().annotate(...)
    deployment_row = display_names.current_resolver().annotate(
        {"deployment_id": "dep-1", "persona_id": "persona-a", "strategy_id": "strategy-1"}
    )
    assert deployment_row["persona_display_name"] == "Alpha Trader"
    assert deployment_row["strategy_display_name"] == "Momentum One"

    # Meetings call _annotate_meeting_envelope via current_resolver()
    meeting_env = {
        "status": "ok",
        "items": [{"meeting_id": "m1", "chair_persona_id": "persona-b", "participants": [{"persona_id": "persona-a"}]}],
    }
    meeting_env["data"] = {"items": meeting_env["items"]}
    _annotate_meeting_envelope(meeting_env)
    assert meeting_env["data"]["items"][0]["chair_persona_display_name"] == "Beta Chair"
    assert meeting_env["data"]["items"][0]["participants"][0]["persona_display_name"] == "Alpha Trader"

    # Human inbox calls _human_inbox_incident_item via current_resolver()
    inbox_item = _human_inbox_incident_item(
        {"incident_id": "inc-1", "status": "open", "title": "Drawdown breach on rb-1", "binding_id": "rb-1"}
    )
    annotate_subject_row(display_names.current_resolver(), inbox_item)
    assert inbox_item["title_display"] == "Drawdown breach on Alpha Trader / Momentum One"
    assert inbox_item["persona_display_name"] == "Alpha Trader"


