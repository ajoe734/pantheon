from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest
from fastapi.testclient import TestClient

from services.research.research_demand import (
    DemandError,
    ResearchDemandStore,
    is_demand_expired,
    is_demand_open,
    project_demand,
)
from services.research.tests.test_research_orchestrator_http_service import _load_service_module

T0 = datetime(2026, 11, 1, 10, tzinfo=timezone.utc)
BODY = {"persona_id": "p1", "mandate": "momentum", "missing_datasets": ["tw-margin"], "tried_families": ["b", "a", "a"],
        "short_measure": "gross_utilisation", "pool_version": 2}


def store(tmp_path, clock):
    return ResearchDemandStore(tmp_path / "d.json", now=lambda: clock[0])


def test_open_dedupes_and_is_tenant_scoped(tmp_path):
    clock = [T0]
    s = store(tmp_path, clock)
    first = s.open("t1", BODY)
    again = s.open("t1", BODY)
    assert first["created"] and not again["created"] and again["demand_id"] == first["demand_id"]
    assert first["tried_families"] == ["a", "b"] and first["status"] == "open"
    assert s.open("t1", {**BODY, "short_measure": "effective_bets"})["created"]
    assert s.open("t2", BODY)["created"]
    assert len(s.list("t1")) == 2 and len(s.list("t2")) == 1 and s.list("t3") == []


def test_invalid_record_is_refused(tmp_path):
    with pytest.raises(DemandError):
        store(tmp_path, [T0]).open("t1", {**BODY, "short_measure": "vibes"})
    with pytest.raises(DemandError):
        store(tmp_path, [T0]).open("t1", {**BODY, "mandate": ""})


def test_legacy_demand_without_context_still_reconciles(tmp_path):
    s = store(tmp_path, [T0])
    row = s.open("t1", BODY)
    legacy = {k: v for k, v in row.items()
              if not k.startswith(("case_file", "retrieval_influence")) and k != "created"}
    s.path.write_text(json.dumps([legacy]))
    assert not s.open("t1", BODY)["created"]
    later = {"artifact_ref": "new", "joined_at": (T0 + timedelta(days=1)).isoformat()}
    assert s.reconcile("t1", "p1", [later])[0]["status"] == "satisfied"


def test_satisfied_only_by_later_member_of_same_persona(tmp_path):
    clock = [T0]
    s = store(tmp_path, clock)
    s.open("t1", BODY)
    clock[0] = T0 + timedelta(days=1)
    older = {"artifact_ref": "old", "joined_at": (T0 - timedelta(days=5)).isoformat()}
    assert s.reconcile("t1", "p1", [older])[0]["status"] == "open"
    later = {"artifact_ref": "new", "joined_at": clock[0].isoformat()}
    row = s.reconcile("t1", "p1", [older, later])[0]
    assert row["status"] == "satisfied" and row["satisfied_by"] == "new"
    # a satisfied demand no longer blocks a new one
    assert s.open("t1", BODY)["created"]


def test_expires_after_thirty_days_and_new_demand_may_open(tmp_path):
    clock = [T0]
    s = store(tmp_path, clock)
    first = s.open("t1", BODY)
    clock[0] = T0 + timedelta(days=29, hours=23)
    assert s.list("t1", status="open")
    clock[0] = T0 + timedelta(days=30)
    assert s.list("t1", status="open") == [] and s.list("t1", status="expired")[0]["demand_id"] == first["demand_id"]
    assert s.open("t1", BODY)["created"]


def test_http_routes_require_tenant_auth_and_serve_records():
    module = _load_service_module()
    client = TestClient(module.app)
    assert client.get("/api/research/persona-demands").status_code in (401, 403)
    assert not hasattr(module, "discovery_allocator_ports")
    assert not [r for r in module.app.routes if "discovery" in getattr(r, "path", "")]


def test_demand_case_file_search_carries_decision_type_and_owned_demand_id(tmp_path, monkeypatch):
    """RETRIEVAL-CASE-FILE-QUERY-ATTRIBUTION-20261130: open() -> composer -> Search body attribution."""
    from services.knowledge import case_file as cf

    searched = []

    def http_json(endpoint, path, *, tenant_id, params=None, method="GET", body=None, timeout=None):
        if path == "/api/search/v2/query":
            searched.append(body)
            return {"retrieval_mode": "hybrid", "results": []}
        if path.endswith("/instruments"):
            return {"persona_id": BODY["persona_id"], "instruments": ["2330.TWSE"]}
        return {"hits": []} if path == "/api/memory/retrieve" else {}

    monkeypatch.setattr(cf, "http_json", http_json)
    for key, url in (("PANTHEON_SEARCH_API_URL", "http://search"), ("PANTHEON_MEMORY_API_URL", "http://memory"),
                     ("PANTHEON_REGISTRY_API_URL", "http://registry"), ("PANTHEON_PERSONA_API_URL", "http://persona")):
        monkeypatch.setenv(key, url)
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ID", "research-svc")
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ROLES", "researcher")
    row = store(tmp_path, [T0]).open("t1", BODY)
    assert row["created"] and row["case_file_id"] and row["demand_id"].startswith("rd-")
    assert len(searched) == 1
    assert searched[0]["caller_decision_type"] == "research_demand"
    assert searched[0]["source_event_id"] == row["demand_id"]
    assert searched[0]["request_id"] == f"case-file-{row['demand_id']}"


def test_list_expiry_and_compaction_are_read_only_without_save_or_lock(tmp_path, monkeypatch):
    clock = [T0]
    s = store(tmp_path, clock)
    created = s.open("t1", BODY)
    assert is_demand_open(created, now=T0) and not is_demand_expired(created, now=T0)
    at_expiry = T0 + timedelta(days=30)
    assert not is_demand_open(created, now=at_expiry) and is_demand_expired(created, now=at_expiry)

    # Pure projection never mutates caller input, including nested attempt receipts.
    sample = {
        **created,
        "discovery": {
            "template_search": {
                "attempts": {
                    "a1": {
                        "template_id": "tpl-1",
                        "status": "rejected",
                        "gate": {"heavy": True},
                        "artifact": {"body": "large"},
                    }
                }
            }
        },
    }
    projected, changed = project_demand(sample, now=T0 + timedelta(days=91))
    assert changed is True
    assert sample["status"] == "open"
    assert "gate" in sample["discovery"]["template_search"]["attempts"]["a1"]
    assert projected["status"] == "expired"
    assert projected["discovery"]["template_search"]["attempts"]["a1"] == {"template_id": "tpl-1", "status": "rejected", "compacted": True}

    s.record_template_search("t1", created["demand_id"], {
        "run_at": T0.isoformat(),
        "attempts": {"a1": {"template_id": "tpl-1", "status": "rejected", "gate": {"heavy": True}, "artifact": {"body": "large"}}},
        "templates_attempted": 1,
        "paper_only": True,
    })

    lock_path = s.path.with_suffix(s.path.suffix + ".lock")
    if lock_path.exists():
        lock_path.unlink()
    before_names = sorted(p.name for p in tmp_path.iterdir())
    before_bytes = s.path.read_bytes()

    write_calls = []
    with monkeypatch.context() as spy:
        spy.setattr(s, "_save", lambda rows: write_calls.append("save"))
        spy.setattr(s, "_locked", lambda: write_calls.append("locked"))

        clock[0] = T0 + timedelta(days=30)
        assert s.list("t1", status="open") == []
        expired_rows = s.list("t1", status="expired")
        assert len(expired_rows) == 1 and expired_rows[0]["demand_id"] == created["demand_id"]

        clock[0] = T0 + timedelta(days=91)
        compacted_rows = s.list("t1")
        assert len(compacted_rows) == 1
        attempt = compacted_rows[0]["discovery"]["template_search"]["attempts"]["a1"]
        assert attempt == {"template_id": "tpl-1", "status": "rejected", "compacted": True}
        assert write_calls == []
        assert sorted(p.name for p in tmp_path.iterdir()) == before_names
        assert s.path.read_bytes() == before_bytes
        assert json.loads(before_bytes.decode())[0]["status"] == "open"

    # Write paths still persist expiry on the real store when unlocked.
    reopened = s.open("t1", BODY)
    assert reopened["created"] is True and reopened["demand_id"] != created["demand_id"]
    persisted = {r["demand_id"]: r for r in json.loads(s.path.read_text())}
    assert persisted[created["demand_id"]]["status"] == "expired"
    assert persisted[created["demand_id"]]["discovery"]["template_search"]["attempts"]["a1"]["compacted"] is True
    assert persisted[reopened["demand_id"]]["status"] == "open"
    reconciled = s.reconcile("t1", "p1", [{"artifact_ref": "a-new", "joined_at": (clock[0] + timedelta(seconds=1)).isoformat()}])
    by_id = {r["demand_id"]: r for r in reconciled}
    assert by_id[reopened["demand_id"]]["status"] == "satisfied"
    assert by_id[created["demand_id"]]["status"] == "expired"
