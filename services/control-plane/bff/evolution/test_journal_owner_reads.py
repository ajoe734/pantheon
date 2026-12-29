"""Owner-call accounting and pre-change response characterization (420 decisions)."""
from collections import Counter
from contextvars import ContextVar
import hashlib
import itertools
import json
from threading import Event, Lock
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from services.control_plane.bff.evolution import router as journal
from services.control_plane.bff.evolution.service import JournalIncidentClassCache
from services.control_plane.bff.command_adapters.preconditions import _mutation_review_projection


STAMP = "2026-12-04T00:00:00Z"
PATH = "/bff/management/evolution-journal"
WORKER_CONTEXT = ContextVar("journal_test_context", default=None)


class Owner:
    def __init__(self, incident_count=60):
        self.incidents = {
            f"inc-{i}": {"incident_id": f"inc-{i}", "title": f"Incident {i}",
                         "incident_cluster_id": ("infrastructure:" if i % 3 == 0 else "deployment:" if i % 3 == 1 else "strategy:") + str(i)}
            for i in range(incident_count)
        }
        self.decisions = [
            {"decision_id": f"dec-{i:03}", "created_at": STAMP,
             "status": "approved" if i % 4 == 0 else "proposed", "action_type": "flag_for_review",
             "evidence_class": "threshold_signal" if i % 2 == 0 else "incident_followup",
             "target_type": "persona", "target_id": f"persona-{i % 4}", "risk_level": "low",
             "linked_incident_id": f"inc-{i % incident_count}", "approval_decision_id": f"approval-{i % 10}",
             "linked_postmortem_id": f"pm-{i % 6}", "proposed_changes": {"summary": f"Change {i}"}}
            for i in range(420)
        ]
        self.calls = Counter()
        self.lock = Lock()
        self.active = self.peak = 0
        self.gate = None
        self.contexts = []

    def _count(self, kind, record_id):
        with self.lock:
            self.calls[kind, record_id] += 1

    def get_incident(self, incident_id):
        self._count("incident", incident_id)
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.contexts.append(WORKER_CONTEXT.get())
            if self.gate and self.active == 8:
                self.gate.set()
        try:
            if self.gate:
                assert self.gate.wait(5), "cold reads were serialized"
            return self.incidents.get(incident_id)
        finally:
            with self.lock:
                self.active -= 1

    def get_approval_decision(self, approval_id):
        self._count("approval", approval_id)
        return {"approval_decision_id": approval_id, "status": "approved"}

    get_approval_decision_by_id = get_approval_decision

    def get_persona(self, persona_id):
        self._count("persona", persona_id)
        return {"persona_id": persona_id}

    def get_postmortem(self, postmortem_id):
        self._count("postmortem", postmortem_id)
        return {"postmortem_id": postmortem_id, "title": postmortem_id, "status": "published", "created_at": STAMP}

    def list_evolution_decisions(self):
        return self.decisions

    def list_personas(self, **kwargs):
        return [{"persona_id": f"persona-{i}", "tenant_id": "tenant"} for i in range(4)]

    def list_postmortems(self, **kwargs):
        return [{"postmortem_id": f"pm-{i}", "title": f"pm-{i}", "status": "published" if i % 2 else "draft", "created_at": "2026-12-03T00:00:00Z"} for i in range(6)]

    def list_freeze_orders(self, **kwargs):
        return []

    list_all_rollbacks = list_freeze_orders
    list_bindings = list_freeze_orders
    list_runtime_bindings = list_freeze_orders

    def list_incidents(self):
        return list(self.incidents.values())

    def dataset_source(self, dataset):
        return "owner"


def client_for(owner, factory=journal.create_evolution_router, projection=_mutation_review_projection):
    app = FastAPI()
    app.include_router(factory(
        read_surface=owner, utc_now=lambda: STAMP,
        extract_identity=lambda auth: SimpleNamespace(operator_id="viewer", roles={"viewer"}, claims={"tenant_id": "tenant"}),
        require_read_role=lambda identity: None,
        mutation_review_projection=projection,
    ))
    return TestClient(app)


def read(client, **params):
    response = client.get(PATH, params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("view", ["history", "auto_proposals", "all"])
def test_journal_counts_scoped_drafts_from_owner_total_and_proposals_once(view):
    class PagedOwner(Owner):
        def list_postmortems(self, **kwargs):
            pytest.fail("Journal must not load the draft inventory")

        def list_postmortems_page(self, *, status, page_size):
            self._count("page", (status, page_size))
            if status != "draft":
                return {"items": [], "total": 0}
            return {
                "items": [{"postmortem_id": "legacy", "tenant_id": None, "status": "draft"}],
                "total": 3, "hidden_infrastructure_count": 5, "next_page_token": "1",
            }

    owner = PagedOwner()
    proposed = dict(owner.decisions[2], tenant_id="tenant", subject_class="strategy")
    owner.decisions = [owner.decisions[0], proposed, dict(proposed)]
    with client_for(owner, projection=None) as client:
        result = read(client, view=view, page_size=1)
    counts = result["data"]["auto_proposal_counts"]
    assert counts["postmortem_draft"] == 3
    assert counts["threshold"] == counts["total"] == 1
    assert owner.calls["page", ("draft", 1)] == 1
    expected_pages = 1 if view == "auto_proposals" else 2
    assert sum(n for (kind, _), n in owner.calls.items() if kind == "page") == expected_pages


@pytest.mark.parametrize("page_size", [1, 20, 200])
def test_each_owner_record_once_per_request(page_size):
    owner = Owner()
    with client_for(owner) as client:
        first = read(client, view="history", page_size=page_size)
        assert len(owner.incidents) >= 50 and len(owner.decisions) >= 400
        assert max(owner.calls.values()) == 1
        assert {kind for kind, _ in owner.calls} >= {"incident", "approval", "postmortem"}
        assert first["data"]["summary"]["incident_class_reads"] == {"cap": 100, "read": 60, "unreadable": 0, "beyond_cap": 0}
        owner.calls.clear()
        second = read(client, view="history", page_size=page_size)
        assert max(owner.calls.values()) == 1
        assert first == second
        page_incidents = {row["decision"]["linked_incident_id"] for row in second["data"]["items"] if row["entry_type"] == "evolution_decision"}
        # Only fresh page projection reads remain; classification makes zero GETs.
        assert {record_id for kind, record_id in owner.calls if kind == "incident"} == page_incidents


def test_warm_classification_without_page_projection_reads_no_incidents():
    owner = Owner()
    with client_for(owner, projection=None) as client:
        first = read(client, view="history", page_size=200)
        owner.calls.clear()
        assert read(client, view="history", page_size=200) == first
        assert not any(kind == "incident" for kind, _ in owner.calls)


def test_cold_reads_bounded_and_request_context_preserved():
    owner = Owner()
    owner.gate = Event()
    token = WORKER_CONTEXT.set("caller-context")
    try:
        # Calling the sync route directly preserves the context under test.
        router = journal.create_evolution_router(read_surface=owner, require_read_role=lambda _: None)
        endpoint = next(r.endpoint for r in router.routes if r.path == PATH)
        endpoint(view="history", page_size=1, authorization=None)
    finally:
        WORKER_CONTEXT.reset(token)
    assert owner.peak == 8
    assert set(owner.contexts) == {"caller-context"}


def test_cap_failures_and_unclassified_unchanged():
    owner = Owner(120)
    del owner.incidents["inc-2"]
    original = owner.get_incident

    def failed(incident_id):
        if incident_id == "inc-3":
            owner._count("incident", incident_id)
            raise RuntimeError("owner unavailable")
        return original(incident_id)

    owner.get_incident = failed
    with client_for(owner, projection=None) as client:
        body = read(client, view="all", page_size=200)
        assert sum(n for (kind, _), n in owner.calls.items() if kind == "incident") == 100
        owner.calls.clear()
        assert read(client, view="all", page_size=200) == body
        assert {key: count for key, count in owner.calls.items() if key[0] == "incident"} == {("incident", "inc-2"): 1, ("incident", "inc-3"): 1}
    counts = body["data"]["summary"]["incident_class_reads"]
    assert counts == {"cap": 100, "read": 98, "unreadable": 2, "beyond_cap": 20}
    assert all(row["subject_class"] == "unclassified" for row in body["data"]["items"] if row.get("decision", {}).get("linked_incident_id") in {"inc-2", "inc-3", "inc-119"})


def test_expiry_refreshes_mutable_classes_and_caller_scope(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(journal, "JournalIncidentClassCache", lambda: JournalIncidentClassCache(clock=lambda: clock[0]))
    owner = Owner()
    with client_for(owner, projection=None) as client:
        first = read(client, view="all", page_size=200)
        # The changed owner class remains visible only after the absolute TTL.
        owner.incidents["inc-59"]["incident_cluster_id"] = "infrastructure:changed"
        owner.calls.clear()
        clock[0] = 29.0
        assert read(client, view="all", page_size=200) == first
        assert not any(kind == "incident" for kind, _ in owner.calls)
        clock[0] = 30.0
        refreshed = read(client, view="all", page_size=200)
        assert refreshed != first
        assert sum(n for (kind, _), n in owner.calls.items() if kind == "incident") == 60
        rows = [r for r in refreshed["data"]["items"] if r.get("decision", {}).get("linked_incident_id") == "inc-59"]
        assert rows and all(r["subject_class"] == "infrastructure" for r in rows)
        owner.calls.clear()
        response = client.get(PATH, params={"view": "all"}, headers={"Authorization": "Bearer another-caller"})
        assert response.status_code == 200
        assert sum(n for (kind, _), n in owner.calls.items() if kind == "incident") == 60


def test_warm_class_cache_keeps_live_projection_existence():
    owner = Owner()
    with client_for(owner) as client:
        first = read(client, view="history", page_size=1)
        row = first["data"]["items"][0]
        assert row["mutation_review"]["meta"]["surfaces"]["mutation_review"] == "fresh"
        del owner.incidents[row["decision"]["linked_incident_id"]]
        owner.calls.clear()
        second = read(client, view="history", page_size=1)
        assert second["data"]["items"][0]["mutation_review"]["meta"]["surfaces"]["mutation_review"] == "unavailable"
        assert sum(n for (kind, _), n in owner.calls.items() if kind == "incident") == 1


def test_cache_absolute_ttl_lru_bytes_and_scope():
    clock = [0.0]
    cache = JournalIncidentClassCache(clock=lambda: clock[0])
    cache.max_entries = 2
    cache.put("scope", "one", "strategy")
    cache.put("scope", "two", "infrastructure")
    assert cache.get("other", "one") is None
    clock[0] = 29.0
    assert cache.get("scope", "one") == "strategy"
    cache.put("scope", "three", "deployment")
    assert cache.get("scope", "two") is None
    clock[0] = 30.0
    assert cache.get("scope", "one") is None
    assert cache.get("scope", "three") == "deployment"
    cache.put("scope", "x" * cache.max_bytes, "strategy")
    assert len(cache._entries) == 1 and cache._bytes <= cache.max_bytes
    cache.max_bytes = 1200
    for i in range(100):
        cache.put("scope", str(i), "strategy")
    assert cache._bytes <= 1200
    assert len(cache._entries) <= 2
    clock[0] = 100.0
    assert cache.get("scope", "missing") is None
    assert not cache._entries and cache._bytes == 0


def test_proxy_aliases_misses_failures_and_persona_once():
    owner = Owner()
    proxy = journal._JournalApprovalIsolatedReadStore(owner)
    assert proxy.get_approval_decision("approval-1") == proxy.get_approval_decision_by_id("approval-1")
    assert proxy.get_persona("persona-1") == proxy.get_persona("persona-1")
    assert proxy.get_incident("missing") is None
    assert proxy.get_incident("missing") is None
    assert max(owner.calls.values()) == 1
    calls = []

    def broken(incident_id):
        calls.append(incident_id)
        raise RuntimeError("unavailable")

    owner.get_incident = broken
    for _ in range(2):
        with pytest.raises(RuntimeError, match="unavailable"):
            proxy.get_incident("broken")
    assert calls == ["broken"]


def canonical_digest(body):
    def stable(value):
        if isinstance(value, dict):
            return {k: stable(v) for k, v in value.items() if k not in {"snapshot_at", "snapshot_id"}}
        if isinstance(value, list):
            return [stable(v) for v in value]
        return value
    return hashlib.sha256(json.dumps(stable(body), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# Captured from pre-change router at 5295302070e14599e8bd99c94aed03503884ded9.
GOLDEN_DIGESTS = {
    "all/False//1": "0c826583f97b3612014157fe803024047cd21e7dad11a53abf15f0ab4080db9d",
    "all/False//20": "083404b64afc62ea69b469fc55aa3276b310812055bbf4a84f209e6234b785bb",
    "all/False//200": "e610c124eb9ac5e4563cafebc2d27cd20e75a7f874dc480fa02eea4be0260530",
    "all/False/decision/1": "238ffc0c8678f56bd637abec41e21d3fc4b5fcb5863d3d20c2c1c087aae72294",
    "all/False/decision/20": "a75e1c3c52af429349f95c887a56cc66018e06c16308ed609b3d6ccfa33c0cc8",
    "all/False/decision/200": "46901ec8c6c488dbc73af8ca82e1d55b6375656a30a5f80031f7c98f9919480d",
    "all/False/persona/1": "57702edfbfef156b3f279fb112ad4193fc3cda24c81fcce2ded5e2e084d9bdd4",
    "all/False/persona/20": "32a345db37be885168122fc7ae2088ab4573f21f148929a675b223a91c176122",
    "all/False/persona/200": "46eddc597425c603933b92d29894035c8130a328367369f1ae834270225c9fad",
    "all/True//1": "cae4caf5ef225fc066ef7032b59acf983f6d2c342cdd2c0c37c4204d29923117",
    "all/True//20": "4ac172171840d2e153adcf1be46e7d7fa6ff3dde3a4521b30143d035b70ca3c8",
    "all/True//200": "500b7e8c1012257b79c8bfed94a4395c0c84f53c931d96586cad1abfdb86de5a",
    "all/True/decision/1": "c80564d521d326ed04d3ca1f0799e1b18b137bd76dadbf078771f2c2d9982684",
    "all/True/decision/20": "4791aa7174d5e850f27f77605d9e068562f3f1d96a399dc6f7a618cf4defc2ff",
    "all/True/decision/200": "6392e79553dcf0a8a763b2645fd9e1bd2bfadd42195e7bef06427ac0eca10056",
    "all/True/persona/1": "fbba7fc04a21ae6e9aa650a456a13ae31504cd50864a333753825985a43b8c76",
    "all/True/persona/20": "a9bfd47121716e68a6e523bba6639bb8d1df6cc216e6a8d9124e8596b3e81d78",
    "all/True/persona/200": "f2a2c7b21428174639ac187a0d69c5644f7face569103167b60ab41d4aad2dab",
    "auto_proposals/False//1": "4aea83de4e4fec1f1046cad8787208cf3a2579f0f03c9d34d44b410824a0d4ce",
    "auto_proposals/False//20": "e201e6e9aa28e7bab35cd0eec929a95f6fc63a61877f067c495e8d4425e39d2a",
    "auto_proposals/False//200": "a6d9951885fdf01b8f254dbe55f573c8181da886bad8040b697c05d4b3eab565",
    "auto_proposals/False/decision/1": "238ffc0c8678f56bd637abec41e21d3fc4b5fcb5863d3d20c2c1c087aae72294",
    "auto_proposals/False/decision/20": "a75e1c3c52af429349f95c887a56cc66018e06c16308ed609b3d6ccfa33c0cc8",
    "auto_proposals/False/decision/200": "46901ec8c6c488dbc73af8ca82e1d55b6375656a30a5f80031f7c98f9919480d",
    "auto_proposals/False/persona/1": "57702edfbfef156b3f279fb112ad4193fc3cda24c81fcce2ded5e2e084d9bdd4",
    "auto_proposals/False/persona/20": "32a345db37be885168122fc7ae2088ab4573f21f148929a675b223a91c176122",
    "auto_proposals/False/persona/200": "46eddc597425c603933b92d29894035c8130a328367369f1ae834270225c9fad",
    "auto_proposals/True//1": "947f3b2e289c5f4c068166b9190a2b87b92b4b94ff13ff15d410f8edbe0f8c54",
    "auto_proposals/True//20": "66b882ddcef0310e5680ce3c00fb340a7aab32b18126b54a847801b77e2d1a90",
    "auto_proposals/True//200": "df130bebb7712ef113b66f5c8d4ba631d9a6c591fbc485aac8d395071d2f25ee",
    "auto_proposals/True/decision/1": "c80564d521d326ed04d3ca1f0799e1b18b137bd76dadbf078771f2c2d9982684",
    "auto_proposals/True/decision/20": "4791aa7174d5e850f27f77605d9e068562f3f1d96a399dc6f7a618cf4defc2ff",
    "auto_proposals/True/decision/200": "6392e79553dcf0a8a763b2645fd9e1bd2bfadd42195e7bef06427ac0eca10056",
    "auto_proposals/True/persona/1": "fbba7fc04a21ae6e9aa650a456a13ae31504cd50864a333753825985a43b8c76",
    "auto_proposals/True/persona/20": "a9bfd47121716e68a6e523bba6639bb8d1df6cc216e6a8d9124e8596b3e81d78",
    "auto_proposals/True/persona/200": "f2a2c7b21428174639ac187a0d69c5644f7face569103167b60ab41d4aad2dab",
    "history/False//1": "90bab4bf600fbe32d9f7576029546a77bdd895fc7786cc97fe81d4ebd4b4b692",
    "history/False//20": "2e9ac5388c5cc412f40c769234ed189ec48a1eb105d733227d64545ff86396f4",
    "history/False//200": "b63044eb4846648443808c90936d4e7411afd84b1519cc79ce0ea50c1e8b84e5",
    "history/False/decision/1": "238ffc0c8678f56bd637abec41e21d3fc4b5fcb5863d3d20c2c1c087aae72294",
    "history/False/decision/20": "a75e1c3c52af429349f95c887a56cc66018e06c16308ed609b3d6ccfa33c0cc8",
    "history/False/decision/200": "46901ec8c6c488dbc73af8ca82e1d55b6375656a30a5f80031f7c98f9919480d",
    "history/False/persona/1": "57702edfbfef156b3f279fb112ad4193fc3cda24c81fcce2ded5e2e084d9bdd4",
    "history/False/persona/20": "32a345db37be885168122fc7ae2088ab4573f21f148929a675b223a91c176122",
    "history/False/persona/200": "46eddc597425c603933b92d29894035c8130a328367369f1ae834270225c9fad",
    "history/True//1": "74b7e0455fd4a2912a4b7d87ecc9e9e83dec2006ec3474dc9e62b6036cc2a64d",
    "history/True//20": "2ee3c3ab0d8366748c70f2b4c41cf6353a3f13bce3e9c6b4eaca38dc73223f21",
    "history/True//200": "cf626cc88977ae22616706d29da3706e1c8253706fb3d1f1c06cb3745e498cbc",
    "history/True/decision/1": "c80564d521d326ed04d3ca1f0799e1b18b137bd76dadbf078771f2c2d9982684",
    "history/True/decision/20": "4791aa7174d5e850f27f77605d9e068562f3f1d96a399dc6f7a618cf4defc2ff",
    "history/True/decision/200": "6392e79553dcf0a8a763b2645fd9e1bd2bfadd42195e7bef06427ac0eca10056",
    "history/True/persona/1": "fbba7fc04a21ae6e9aa650a456a13ae31504cd50864a333753825985a43b8c76",
    "history/True/persona/20": "a9bfd47121716e68a6e523bba6639bb8d1df6cc216e6a8d9124e8596b3e81d78",
    "history/True/persona/200": "f2a2c7b21428174639ac187a0d69c5644f7face569103167b60ab41d4aad2dab"
}


CASES = list(itertools.product(["history", "auto_proposals", "all"], [False, True], ["", "persona", "decision"], [1, 20, 200]))


@pytest.mark.parametrize("view,include_system,filter_name,page_size", CASES)
def test_response_matches_pre_change_fixture(view, include_system, filter_name, page_size):
    params = dict(view=view, include_system=include_system, page_size=page_size)
    if filter_name:
        params[filter_name] = "persona-1" if filter_name == "persona" else "dec-419"
    with client_for(Owner()) as client:
        body = read(client, **params)
    key = f"{view}/{include_system}/{filter_name}/{page_size}"
    assert canonical_digest(body) == GOLDEN_DIGESTS[key]
