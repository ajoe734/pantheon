"""Research demand -> existing persona strategy discovery -> research ticket, through the real entry points.

Real: PoolAutonomyCycle.run, HttpPoolCyclePorts (open_demand, discover_for_demand, execute_match_action,
record_discovery), ResearchDemandStore, the discovery scorer and the research write owner's ticket creation.
Faked: only the owner HTTP transport, which dispatches to those real owners, and the seed source reads.
"""
from __future__ import annotations

import importlib
import json
from urllib.error import HTTPError

import pytest

from services.persona.pool_autonomy_cycle import HttpPoolCyclePorts, PoolAutonomyCycle, governed_discovery_loader
from services.research.research_demand import ResearchDemandStore
from services.research.tests.test_research_single_owner_routes import _InMemoryStore
from services.research.write_owner import ResearchWriteOwner
from services.source_ingestion.strategy_seed_builder import StrategySpecSeed, StrategySpecSeedStatus

TENANT = "t1"
PERSONA = {"persona_id": "p-mom", "tenant_id": TENANT, "name": "Momentum", "mandate": "Research TWSE equity momentum strategies",
           "strategy_family": "momentum", "lifecycle_state": "paper_owner", "status": "active", "created_at": "2026-06-10T00:00:00Z",
           "required_data_sources": ["ohlcv"],
           "metadata": {"market_scope": ["TWSE"], "asset_classes": ["equity"], "holding_periods": ["swing"],
                        "allowed_source_scopes": ["open"], "data_availability_scope": ["ohlcv", "return labels"], "risk_level": "medium"}}
HEALTH = {"demand_reasons": ["too_few_independent_bets"]}


def seed(seed_id, family="momentum", required=("ohlcv", "return labels"), negative=None, **extra):
    meta = {"strategy_family": family, "source_license_scope": "open", "access_scope": ["research", "strategy_seed"],
            "entitlement_tags": [], "source_status": "active", "execution_route": "none", "data_backfill_available": False}
    fields = dict(
        seed_id=seed_id, source_id="src-1", evidence_bundle_id="bundle-" + seed_id, hypothesis=f"TWSE equity {family} persists over swing periods.",
        asset_class=["equity"], market_scope=["TWSE"], holding_period="swing", required_data=list(required), backend_hint="qlib",
        feature_hints=[family], label_hints=["forward returns"], risk_notes=["medium"], confidence=0.86, status=StrategySpecSeedStatus.DRAFT,
        source_ids=["src-1"], evidence_item_ids=["ev-" + seed_id], citation_refs=["doi:10/x"], trace_refs=["tr-" + seed_id],
        created_at="2026-06-10T00:00:00Z", metadata=meta)
    if negative:
        fields["negative_memory_match"] = negative
    return StrategySpecSeed(**{**fields, **extra})


class World:
    def __init__(self, tmp_path, seeds, *, loader_fails=False, live_member=False):
        self.members = [{"stage": "active", "artifact_ref": "existing"}] if live_member else []
        self.demands = ResearchDemandStore(tmp_path / "demands.json")
        self.tickets = ResearchWriteOwner(tickets_store=_InMemoryStore(), experiments_store=_InMemoryStore(), notes_store=_InMemoryStore())
        self.memory, self.http = [], []
        self.registry_specs, self.ticket_failures = [], 0
        self.seeds, self.loader_fails = seeds, loader_fails
        loader = governed_discovery_loader(seeds=self._seeds, route_policy=lambda p: {}, capability_snapshot=lambda p: {})
        self.ports = HttpPoolCyclePorts(self.transport, pool_store=self, discovery_loader=loader, env={})
        self.cycle = PoolAutonomyCycle(self.ports)

    def _seeds(self, persona):
        if self.loader_fails:
            raise RuntimeError("seed_store_unconfigured")
        return self.seeds

    def current(self, persona_id, tenant_id):
        return {"persona_id": persona_id, "tenant_id": tenant_id, "pool_version": 1, "members": self.members}

    def transport(self, method, service, path, tenant, body=None):
        self.http.append((method, service, path))
        if service == "research" and path.endswith("/actions"):
            return self.demands.record_discovery(tenant, path.split("/")[-2], body)
        if service == "research" and path.endswith("/persona-demands"):
            return self.demands.open(tenant, body)
        if service == "research" and path.endswith("/reconcile"):
            return {"demands": self.demands.reconcile(tenant, body["persona_id"], body["members"])}
        if service == "research" and path == "/api/research-orchestrator/alpha-replication/entries":
            return []
        if service == "research" and path.startswith("/api/research/tickets/"):
            found = self.tickets.get_research_ticket(path.rsplit("/", 1)[1])
            if found is None:
                raise HTTPError(path, 404, "ticket not found", {}, None)
            return found
        if service == "registry" and path == "/api/registry/entries/existing":
            return {"entry": {"metadata": {"data_sources": ["return labels"]}}}
        if service == "registry" and path.startswith("/api/registry/strategy-specs?view=discovery_candidates&"):
            # the owner's bounded discovery page (retired/rejected excluded server side); an unpaged
            # list read falls through to the AssertionError below
            return {"items": [r for r in self.registry_specs
                              if str(r["entry"].get("artifact_state")) not in ("retired", "rejected")],
                    "next_page_token": None}
        if service == "research" and path == "/api/research/tickets":
            if self.ticket_failures:
                self.ticket_failures -= 1
                raise ConnectionError("research owner down")
            return self.tickets.create_research_ticket(
                title=body["title"], description=body["description"], priority=body["priority"], owner=body["owner"],
                actor_id=body["actor_id"], ticket_id=body.get("ticket_id"))
        if service == "memory" and method == "POST":
            self.memory.append(body)
            return {"created": True}
        if service == "memory":
            return {"entries": [{"content": {"tags": m["tags"]}} for m in self.memory]}
        raise AssertionError((method, service, path))

    def run(self, packet="pk1"):
        return self.cycle.run(PERSONA, {"pool": self.current("p-mom", TENANT), "pool_health": HEALTH, "unavailable": []}, packet)


def only_demand(world):
    rows = world.demands.list(TENANT, "p-mom")
    assert len(rows) == 1
    return rows[0]


def test_cycle_demand_to_discovery_match_to_research_ticket(tmp_path):
    world = World(tmp_path, [seed("seed-good")])
    out = world.run()
    assert out["status"] == "completed" and out["decide"]["kind"] == "open_demand"
    demand = only_demand(world)
    found = out["act"]["discovery"]
    assert found[0]["recorded"] and found[0]["matched"] == 1
    action = demand["discovery"]["actions"][0]
    # a strong seed fit is promoted only for operator review; the cycle never reviews its own seeds
    assert (action["action"], action["owner"], action["status"]) == ("promote_seed_candidate", "research:tickets", "review_requested")
    ticket = world.tickets.get_research_ticket(action["ticket_id"])
    assert "reviewer decision required" in ticket["title"]  # the approval gate stays with the seed reviewer
    assert demand["discovery"]["last_run"]["reason"] is None


def ticket_world(tmp_path):
    weak = seed("seed-weak", family="carry", required=("ohlcv",), market_scope=["NYSE"], holding_period="intraday")
    return World(tmp_path, [weak])


@pytest.mark.parametrize("status", ["open", "in_progress", "closed", "rejected"])
def test_ticket_lifecycle_never_registers_a_candidate_or_repeats_the_request(tmp_path, status):
    world = ticket_world(tmp_path)
    world.run()
    demand = only_demand(world)
    tickets = [a for a in demand["discovery"]["actions"] if a["action"] == "create_research_ticket"]
    assert tickets, demand["discovery"]
    receipt = tickets[0]
    assert receipt["owner"] == "research:tickets" and receipt["status"] == "created"
    stored = world.tickets.get_research_ticket(receipt["ticket_id"])
    assert stored["owner"] == "p-mom" and demand["demand_id"] in stored["title"]
    if status != "open":
        stored = world.tickets.patch_research_ticket(
            receipt["ticket_id"], patch={"status": status, "linked_artifacts": ["unverified"]}, actor_id="fixture")
    did = demand["demand_id"]
    world.demands.record_template_search(TENANT, did, {"attempts": {"art-1": {"status": "rejected"}}})
    for packet in ("pk2", "pk3"):
        again = world.run(packet)
        assert again["decide"]["kind"] == "no_action"
        assert again["orient"]["candidate_count"] == 0
        assert again["orient"]["registration_trace"]["demands"] == {did: []}
        assert again["act"]["discovery"][0]["actions"] == []
    assert world.tickets.get_research_ticket(receipt["ticket_id"]) == stored
    assert world.http.count(("POST", "research", "/api/research/tickets")) == 1
    assert world.http.count(("GET", "research", "/api/research/tickets/" + receipt["ticket_id"])) == 1
    assert only_demand(world)["status"] == "open"
    assert only_demand(world)["discovery"]["actions"] == demand["discovery"]["actions"]
    assert only_demand(world)["discovery"]["run_count"] == 3


@pytest.mark.parametrize("committed", [False, True])
def test_missing_create_receipt_rechecks_before_resubmitting(tmp_path, committed):
    world = ticket_world(tmp_path)

    def ambiguous(method, service, path, tenant, body=None):
        if path == "/api/research/tickets":
            if committed:
                world.transport(method, service, path, tenant, body)
            return {}
        return world.transport(method, service, path, tenant, body)

    world.ports.transport = ambiguous
    world.run()
    first, = only_demand(world)["discovery"]["actions"]
    assert first["status"] == "failed" and "ticket_id" not in first
    world.ports.transport = world.transport
    world.run("pk2")
    world.run("pk3")
    action, = only_demand(world)["discovery"]["actions"]
    assert [a["status"] for a in action["attempts"]] == ["failed", "already_exists" if committed else "created"]
    assert world.http.count(("POST", "research", "/api/research/tickets")) == 1
    assert world.tickets.get_research_ticket(action["ticket_id"])["status"] == "open"


@pytest.mark.parametrize("bad", [None, {}, {"ticket_id": "other"}, {"owner": "other"}, {"tenant_id": "other"},
                                 {"status": ""}, KeyError("missing")])
def test_unconfirmed_read_cannot_replace_or_deduplicate_closed_work(tmp_path, bad):
    world = ticket_world(tmp_path)

    def interrupted(method, service, path, tenant, body=None):
        result = world.transport(method, service, path, tenant, body)
        if path.startswith("/api/research/tickets/"):
            if isinstance(bad, Exception):
                raise bad
            return {**result, **bad} if bad else bad
        if path == "/api/research/tickets":
            raise TimeoutError()
        return result

    world.ports.transport = interrupted
    world.run()
    ticket, = world.tickets.list_research_tickets()
    closed = world.tickets.patch_research_ticket(ticket["ticket_id"], patch={"status": "closed"}, actor_id="fixture")
    world.run("pk2")
    assert world.tickets.get_research_ticket(ticket["ticket_id"]) == closed
    world.ports.transport = world.transport
    world.run("pk3")
    action, = only_demand(world)["discovery"]["actions"]
    assert [a["status"] for a in action["attempts"]] == ["failed", "failed", "already_exists"]
    assert world.http.count(("POST", "research", "/api/research/tickets")) == 1


@pytest.mark.parametrize("field", ["tenant_id", "persona_id"])
def test_foreign_reconcile_row_never_drives_a_ticket(tmp_path, field):
    world = ticket_world(tmp_path)

    def mismatched(method, service, path, tenant, body=None):
        if path.endswith("/reconcile"):
            return {"demands": [{"persona_id": "p-mom", "tenant_id": TENANT, "status": "open",
                                 "short_measure": "no_live_members", "demand_id": "rd-other", field: "other"}]}
        return world.transport(method, service, path, tenant, body)

    world.ports.transport = mismatched
    result = world.run()
    assert result["status"] == "failed" and "research_demand_scope_mismatch" in result["reason"]
    assert not world.tickets.list_research_tickets()


def test_tried_families_and_negative_memory_are_excluded(tmp_path):
    negative = {"warning_level": "blocking", "similarity": 0.9, "reason": "retired", "matched_memory_id": "nm-1"}
    world = World(tmp_path, [seed("seed-tried", family="momentum"), seed("seed-neg", family="value", negative=negative)])
    # the persona's own earlier failure of the momentum family arrives through memory -> demand.tried_families
    world.memory.append({"tags": ["tried_family:momentum"]})
    out = world.run()
    demand = only_demand(world)
    assert demand["tried_families"] == ["momentum"]
    reasons = {e["matched_object_id"]: e["reason"] for e in demand["discovery"]["last_run"]["excluded"]}
    assert reasons == {"seed-tried": "tried_family", "seed-neg": "negative_memory"}
    assert demand["discovery"]["last_run"]["reason"].startswith("all_candidates_excluded")
    assert out["act"]["discovery"][0]["matched"] == 0


def test_empty_pool_skips_backfill_then_reuses_demand_and_limits_tickets(tmp_path):
    world = World(tmp_path, [seed("fixture", risk_notes=["is_real=false"])])
    world.run()
    demand = only_demand(world)
    assert demand["short_measure"] == "no_live_members" and demand["missing_datasets"] == ["ohlcv"]
    assert demand["discovery"]["last_run"]["reason"] == "all_candidates_excluded:test_or_provisioning"
    assert not world.tickets.list_research_tickets()

    world.seeds = [seed(f"seed-{i}", required=("return labels",)) for i in range(4)]
    for packet in ("pk2", "pk3"):
        world.run(packet)
        current = only_demand(world)
        assert current["demand_id"] == demand["demand_id"]
        assert current["discovery"]["last_run"]["matched"] == 3
        assert len(world.tickets.list_research_tickets()) == 3
        assert all(a["action"] != "request_data_backfill" for a in current["discovery"]["actions"])


def test_no_match_records_reason_and_requests_backfill_when_data_is_missing(tmp_path):
    world = World(tmp_path, [seed("seed-other", required=("order book",))], live_member=True)
    world.run()
    demand = only_demand(world)
    last = demand["discovery"]["last_run"]
    assert last["matched"] == 0 and last["reason"].startswith("all_candidates_excluded:missing_datasets_not_required")
    backfill = [a for a in demand["discovery"]["actions"] if a["action"] == "request_data_backfill"]
    assert backfill and backfill[0]["datasets"] == ["ohlcv"] and backfill[0]["status"] == "backfill_requested"
    assert world.tickets.get_research_ticket(backfill[0]["ticket_id"])["title"].startswith("Data backfill request")


def test_unavailable_sources_fail_closed_with_recorded_reason(tmp_path):
    world = World(tmp_path, [], loader_fails=True)
    out = world.run()
    assert out["status"] == "completed"
    last = only_demand(world)["discovery"]["last_run"]
    assert last["matched"] == 0 and last["reason"].startswith("discovery_unavailable:RuntimeError")
    assert only_demand(world)["discovery"]["actions"] == []
    assert not world.tickets.list_research_tickets()


@pytest.mark.parametrize("method", ["discovery_loader", "discover_for_demand", "execute_match_action"])
def test_discovery_failure_never_copies_owner_text_to_last_run_or_attempts(tmp_path, monkeypatch, method):
    from services.control_plane.bff.source_management_client import SourceManagementClientError

    def fail(*args):
        raise SourceManagementClientError(
            "https://private-url Authorization: Bearer private-auth", status_code=503,
            error_code="private-reference", payload={"message": "private-response"})

    world = World(tmp_path, [seed("seed-good")])
    monkeypatch.setattr(world.ports, method, fail)
    entry, = world.run()["act"]["discovery"]
    discovery = only_demand(world)["discovery"]
    if method == "execute_match_action":
        action, = discovery["actions"]
        assert action["status"] == "failed"
        assert action["reason"] == action["attempts"][0]["reason"] == "SourceManagementClientError:http_503"
    else:
        assert entry["reason"] == discovery["last_run"]["reason"]
        assert entry["reason"].endswith(":http_503") and not discovery["actions"]
    assert "private-" not in world.demands.path.read_text() + json.dumps(entry)
    assert not world.tickets.list_research_tickets() and not world.memory


def test_ports_without_a_discovery_owner_skip_the_step():
    class Bare:
        def reconcile_demands(self, persona, members):
            raise AssertionError("must not be called")
    assert PoolAutonomyCycle(Bare())._discover(PERSONA, {"members": []}) == []


def test_record_discovery_refuses_a_closed_or_unknown_demand(tmp_path):
    store = ResearchDemandStore(tmp_path / "d.json")
    with pytest.raises(Exception, match="not found"):
        store.record_discovery(TENANT, "rd-missing", {"run_at": "2026-11-13T00:00:00Z", "actions": []})


def test_failed_action_is_retried_and_the_success_receipt_replaces_it_with_history(tmp_path):
    weak = seed("seed-weak", family="carry", required=("ohlcv",), market_scope=["NYSE"], holding_period="intraday")
    world = World(tmp_path, [weak])
    world.ticket_failures = 1
    world.run()
    failed = only_demand(world)["discovery"]["actions"][0]
    assert failed["status"] == "failed" and "ticket_id" not in failed
    world.run("pk2")
    action = only_demand(world)["discovery"]["actions"][0]
    assert action["status"] == "created" and action["ticket_id"]
    assert [a["status"] for a in action["attempts"]] == ["failed", "created"]
    assert len(world.tickets.list_research_tickets()) == 1
    world.run("pk3")  # a completed action is neither re-executed nor rewritten
    assert only_demand(world)["discovery"]["actions"] == [action]
    assert len(world.tickets.list_research_tickets()) == 1


def test_spec_match_requests_rapid_eval_from_registry_owner_specs(tmp_path):
    world = World(tmp_path, [])
    world.registry_specs = [{"entry": {"registry_id": "reg-1", "strategy_id": "spec-mom", "artifact_state": "approved",
                                       "metadata": {"strategy_family": "momentum"}}}]
    assert world.ports.read_strategy_specs(PERSONA)[0]["strategy_spec_registry_id"] == "reg-1"
    receipt = world.ports.execute_match_action(PERSONA, {"demand_id": "d1", "short_measure": "m"}, {
        "match_id": "m1", "matched_object_id": "spec-mom", "matched_object_type": "strategy_spec", "score": 0.9,
        "recommended_action": {"type": "run_rapid_eval", "reason": "fits"}})
    assert receipt["status"] == "eval_requested" and receipt["owner"] == "research:tickets"
    assert world.tickets.get_research_ticket(receipt["ticket_id"])["title"].startswith("Rapid evaluation request")
    refused = world.ports.execute_match_action(PERSONA, {"demand_id": "d1", "short_measure": "m"}, {
        "match_id": "m2", "recommended_action": {"type": "delete_everything"}})
    assert refused["status"] == "refused"


def test_lifespan_seed_reader_binds_persona_tenant_and_service_credential(tmp_path, monkeypatch):
    """The real lifespan wiring (no injected seed loader) reads seeds with the background-bound identity."""
    from services.control_plane.bff import source_management_client as smc
    seen = []

    def fake_list_all(self):
        from services.control_plane.bff.core.owner_reads import authorization, selected_tenant
        seen.append((authorization.get(), selected_tenant.get()))
        return []
    monkeypatch.setattr(smc.SourceManagementClient, "list_all", fake_list_all)
    monkeypatch.setenv("PANTHEON_SOURCE_INGEST_API_URL", "http://source-ingest.invalid")
    monkeypatch.setenv("PERSONA_SOURCE_INGEST_SERVICE_TOKEN", "svc-token")
    monkeypatch.setenv("PERSONA_DAILY_CYCLE_ENABLED", "true")
    captured = {}
    import services.persona.pool_autonomy_cycle as pac
    real = pac.HttpPoolCyclePorts
    monkeypatch.setattr(pac, "HttpPoolCyclePorts", lambda *a, **k: captured.setdefault("ports", real(*a, **k)))
    monkeypatch.setattr("services.persona.persona_cycle_controller.run_controller", lambda *a, **k: asyncio.sleep(0))
    import asyncio
    import importlib.util
    import sys
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "control-plane/persona/main.py"
    spec = importlib.util.spec_from_file_location("persona_demand_lifespan_test", path)
    main = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, main)
    monkeypatch.syspath_prepend(str(path.parent))
    spec.loader.exec_module(main)

    async def boot():
        async with main.persona_lifespan(main.app):
            pass
    asyncio.run(boot())
    loader = captured["ports"].discovery_loader
    loader(PERSONA)
    assert seen == [("Bearer svc-token", TENANT)]
    monkeypatch.delenv("PERSONA_SOURCE_INGEST_SERVICE_TOKEN")
    with pytest.raises(RuntimeError, match="seed_store_credential_unconfigured"):
        loader(PERSONA)


def _registry_view(strategy_id, registry_id, family, deps=("ohlcv", "return labels")):
    spec = {"strategy_id": strategy_id, "title": f"TWSE {family} rotation", "hypothesis": f"{family} persists on TWSE equities.",
            "market_scope": {"symbols": ["2330"], "venues": ["TWSE"], "asset_classes": ["equity"], "frequency": "daily"},
            "data_dependencies": [{"ref": d, "kind": "dataset"} for d in deps],
            "execution_profile": {"signal_schema_version": "research-signal-v1", "quantity_type": "PERCENT_PORTFOLIO",
                                  "execution_mode_hint": "paper", "rebalance_cadence": "swing"},
            "governance": {"approval_required": True, "risk_profile": "medium"},
            "provenance": {"source_kind": "workflow", "source_refs": ["n"], "created_at": "2026-06-09T00:00:00Z"},
            "citation_bundle": {"evidence_refs": [{"ref_id": "evref-1"}]}}
    return {"entry": {"registry_id": registry_id, "strategy_id": strategy_id, "artifact_state": "approved", "artifact_type": "strategy_spec",
                      "metadata": {"strategy_family": family, "strategy_spec": spec, "mechanism_status": "tested", "mechanism_support": 1.0},
                      "lineage": {}}, "deployment_stage": None}


def test_registry_shaped_specs_flow_through_cycle_with_dataset_and_tried_family_filters(tmp_path):
    world = World(tmp_path, [], live_member=True)
    world.registry_specs = [_registry_view("spec-mom", "reg-mom", "momentum"),
                            _registry_view("spec-carry", "reg-carry", "carry"),
                            _registry_view("spec-book", "reg-book", "value", deps=("order book",))]
    world.memory.append({"tags": ["tried_family:momentum"]})
    world.run()
    demand = only_demand(world)
    assert demand["discovery"]["last_run"]["matched"] >= 1
    excluded = {e["matched_object_id"]: e["reason"] for e in demand["discovery"]["last_run"]["excluded"]}
    assert excluded.get("spec-mom") == "tried_family" and excluded.get("spec-book") == "missing_datasets_not_required"
    rapid = [a for a in demand["discovery"]["actions"] if a["action"] == "run_rapid_eval"]
    assert rapid and rapid[0]["status"] == "eval_requested"
    assert world.tickets.get_research_ticket(rapid[0]["ticket_id"])["title"].startswith("Rapid evaluation request")


def test_transient_ticket_read_failure_never_overwrites_an_existing_ticket(tmp_path):
    world = World(tmp_path, [])
    demand = {"demand_id": "d1", "short_measure": "m"}
    match = {"match_id": "m1", "matched_object_id": "s", "matched_object_type": "strategy_spec", "score": 0.9,
             "recommended_action": {"type": "run_rapid_eval", "reason": "fits"}}
    first = world.ports.execute_match_action(PERSONA, demand, match)
    before = world.tickets.get_research_ticket(first["ticket_id"])
    real = world.transport

    def flaky(method, service, path, tenant, body=None):
        if method == "GET" and path.startswith("/api/research/tickets/"):
            raise ConnectionError("transient")
        return real(method, service, path, tenant, body)
    world.ports.transport = flaky
    with pytest.raises(ConnectionError):
        world.ports.execute_match_action(PERSONA, demand, match)  # fail closed: no POST
    world.ports.transport = real
    assert world.tickets.get_research_ticket(first["ticket_id"]) == before
    assert world.ports.execute_match_action(PERSONA, demand, match)["status"] == "already_exists"


def _boot_lifespan(monkeypatch, tmp_path, surface, *, source_token=None):
    """Boot the real persona lifespan; the owner read surface is the only double (the BFF read owner)."""
    import asyncio
    import importlib.util
    import sys
    from pathlib import Path
    from services.control_plane.bff import source_management_client as smc
    if source_token is None:
        monkeypatch.setattr(smc.SourceManagementClient, "list_all", lambda self: [seed("s-qlib")])
    monkeypatch.setenv("PANTHEON_SOURCE_INGEST_API_URL", "http://source-ingest.invalid")
    monkeypatch.setenv("PERSONA_SOURCE_INGEST_SERVICE_TOKEN", source_token or "svc-token")
    monkeypatch.setenv("PERSONA_DAILY_CYCLE_ENABLED", "true")
    captured = {}
    import services.persona.pool_autonomy_cycle as pac
    monkeypatch.setattr(pac, "HttpPoolCyclePorts", lambda *a, **k: captured.setdefault("ports", HttpPoolCyclePorts(*a, **k)))
    monkeypatch.setattr("services.persona.persona_cycle_controller.run_controller", lambda *a, **k: asyncio.sleep(0))
    path = Path(__file__).resolve().parents[1] / "control-plane/persona/main.py"
    spec = importlib.util.spec_from_file_location("persona_demand_owner_reads_test", path)
    main = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, main)
    monkeypatch.syspath_prepend(str(path.parent))
    spec.loader.exec_module(main)
    main._OWNER_READ_SURFACE = surface

    async def boot():
        async with main.persona_lifespan(main.app):
            pass
    asyncio.run(boot())
    return captured["ports"]


class _Surface:
    def __init__(self, policy=None, snapshot=None, fail=False):
        self.policy, self.snapshot, self.fail, self.tenants = policy, snapshot, fail, []

    def list_route_policies(self):
        from services.control_plane.bff.core.owner_reads import selected_tenant
        self.tenants.append(selected_tenant.get())
        if self.fail:
            raise ConnectionError("route policy owner down")
        return [self.policy] if self.policy else []

    def get_capability_snapshot_for_persona(self, persona_id):
        return self.snapshot


def test_lifespan_daily_loader_resolves_reference_shaped_persona_policy_and_blocks_backend(monkeypatch, tmp_path):
    referenced = {**PERSONA, "route_policy_id": "rp-block-qlib"}
    surface = _Surface(policy={"policy_id": "rp-block-qlib", "persona_id": "p-mom", "blocked_backends": ["qlib"]})
    ports = _boot_lifespan(monkeypatch, tmp_path, surface)
    sources = ports.discovery_loader(referenced)
    assert sources["route_policy"]["blocked_backends"] == ["qlib"]
    assert surface.tenants == [TENANT]
    demand = {"demand_id": "d1", "persona_id": "p-mom", "tenant_id": TENANT, "status": "open", "missing_families": [],
              "missing_datasets": [], "tried_families": [], "reasons": ["too_few_independent_bets"]}
    ports.read_strategy_specs = lambda persona, **kw: []
    result = ports.discover_for_demand(referenced, demand)
    assert not result.get("matches")


def test_lifespan_daily_loader_fails_closed_when_referenced_policy_owner_is_unavailable(monkeypatch, tmp_path):
    referenced = {**PERSONA, "route_policy_id": "rp-block-qlib"}
    ports = _boot_lifespan(monkeypatch, tmp_path, _Surface(fail=True))
    with pytest.raises(ConnectionError):
        ports.discovery_loader(referenced)
    ports = _boot_lifespan(monkeypatch, tmp_path, _Surface(policy=None))
    with pytest.raises(RuntimeError, match="^route_policy_unavailable:rp-block-qlib$") as caught:
        ports.discovery_loader(referenced)
    assert caught.value.error_code == "route_policy_unavailable"


@pytest.mark.parametrize("source", ["route_policy", "capability_snapshot"])
def test_lifespan_missing_reference_is_internal_only_on_first_read(monkeypatch, tmp_path, source):
    monkeypatch.setitem(PERSONA, source + "_id", "private-reference")
    ports = _boot_lifespan(monkeypatch, tmp_path, _Surface())
    code = source + "_unavailable"
    with pytest.raises(RuntimeError, match=f"^{code}:private-reference$") as caught:
        ports.discovery_loader(PERSONA)
    assert caught.value.error_code == code
    world = World(tmp_path, [])
    world.ports.discovery_loader = ports.discovery_loader
    entry, = world.run()["act"]["discovery"]
    discovery = only_demand(world)["discovery"]
    last = discovery["last_run"]
    assert entry["reason"] == last["reason"] == f"discovery_unavailable:RuntimeError: {code}"
    assert last["partial"] and not last["candidates_considered"] and not last["match_requests"]
    assert "private-reference" not in world.demands.path.read_text()
    assert not discovery["actions"] and not world.tickets.list_research_tickets() and not world.memory


def test_lifespan_daily_loader_without_the_policy_would_have_recommended_the_blocked_seed(monkeypatch, tmp_path):
    referenced = {**PERSONA, "route_policy_id": "rp-open"}
    ports = _boot_lifespan(monkeypatch, tmp_path, _Surface(policy={"policy_id": "rp-open", "persona_id": "p-mom"}))
    ports.read_strategy_specs = lambda persona, **kw: []
    demand = {"demand_id": "d1", "persona_id": "p-mom", "tenant_id": TENANT, "status": "open", "missing_families": [],
              "missing_datasets": [], "tried_families": [], "reasons": ["too_few_independent_bets"]}
    assert ports.discover_for_demand(referenced, demand).get("matches")


def _real_surface(policies):
    """Real ReadSurfacePorts whose only double is the in-memory owner catalog of route policies."""
    from services.control_plane.bff.ports.read_surface_ports import ReadSurfacePorts

    class _Catalog:
        def list_route_policies(self):
            return list(policies)
    return ReadSurfacePorts(operations_consultation=_Catalog())


def _demand():
    return {"demand_id": "d1", "persona_id": "p-mom", "tenant_id": TENANT, "status": "open", "missing_families": [],
            "missing_datasets": [], "tried_families": [], "reasons": ["too_few_independent_bets"]}


def test_lifespan_loader_resolves_shared_policy_by_policy_id_through_real_read_surface(monkeypatch, tmp_path):
    referenced = {**PERSONA, "route_policy_id": "rp-block-qlib"}
    surface = _real_surface([{"policy_id": "rp-block-qlib", "blocked_backends": ["qlib"]}])  # shared: no persona_id
    ports = _boot_lifespan(monkeypatch, tmp_path, surface)
    assert ports.discovery_loader(referenced)["route_policy"]["blocked_backends"] == ["qlib"]
    ports.read_strategy_specs = lambda persona, **kw: []
    assert not ports.discover_for_demand(referenced, _demand()).get("matches")


def test_lifespan_loader_ignores_stale_persona_scoped_row_and_uses_the_referenced_policy(monkeypatch, tmp_path):
    referenced = {**PERSONA, "route_policy_id": "rp-block-qlib"}
    surface = _real_surface([{"policy_id": "rp-old-open", "persona_id": "p-mom"},
                             {"policy_id": "rp-block-qlib", "blocked_backends": ["qlib"]}])
    ports = _boot_lifespan(monkeypatch, tmp_path, surface)
    assert ports.discovery_loader(referenced)["route_policy"]["policy_id"] == "rp-block-qlib"
    ports.read_strategy_specs = lambda persona, **kw: []
    assert not ports.discover_for_demand(referenced, _demand()).get("matches")


def test_lifespan_loader_fails_closed_when_only_a_mismatched_persona_row_exists(monkeypatch, tmp_path):
    referenced = {**PERSONA, "route_policy_id": "rp-block-qlib"}
    ports = _boot_lifespan(monkeypatch, tmp_path, _real_surface([{"policy_id": "rp-old-open", "persona_id": "p-mom"}]))
    with pytest.raises(RuntimeError, match="^route_policy_unavailable:rp-block-qlib$"):
        ports.discovery_loader(referenced)


def test_cycle_keeps_registration_attempts_separate_from_ticket_matches(tmp_path):
    world = World(tmp_path, [seed("seed-good")])
    first = world.run()
    action = first["act"]["discovery"][0]["actions"][0]
    did = only_demand(world)["demand_id"]
    assert action["action"] == "promote_seed_candidate"
    # Research merged these on the open demand between two daily cycles.
    def admitted(aid, error):
        return {"status": "admitted", "artifact": {"artifact_id": aid}, "tenant_id": TENANT,
                "persona_id": PERSONA["persona_id"], "paper_only": True, "demand_ref": did,
                "registration_error": error, "gate": {"private": "not for the packet"}}

    world.demands.record_template_search(TENANT, did, {"attempts": {
        "art-1": admitted("art-1", "TimeoutError:owner details"),
        "art-2": admitted("art-2", "CandidateRegistrationError:governance_approval_not_decided_approved"),
        "art-3": {"status": "rejected"},
    }})
    next_cycle = world.run("pk2")
    assert next_cycle["act"]["discovery"][0]["actions"] == []  # ticket already exists
    assert next_cycle["orient"]["registration_trace"] == {"tenant_id": TENANT, "demands": {did: [
        {"attempt_id": "art-1", "status": "missing_readback"},
        {"attempt_id": "art-2", "status": "registration_refused"},
    ]}}
    assert next_cycle["orient"]["candidate_count"] == 0


@pytest.mark.parametrize("bad", [{"tenant_id": "foreign"}, {"persona_id": "foreign"}, {"demand_ref": "other"},
                                  {"paper_only": False}, {"artifact": {"artifact_id": "other"}}])
def test_registration_trace_never_exports_a_mismatched_attempt(bad):
    from services.persona.pool_autonomy_cycle import _registration_trace
    attempt = {"status": "admitted", "artifact": {"artifact_id": "art"}, "tenant_id": TENANT,
               "persona_id": PERSONA["persona_id"], "paper_only": True, "demand_ref": "rd", **bad}
    demand = {"status": "open", "demand_id": "rd", "tenant_id": TENANT, "persona_id": PERSONA["persona_id"],
              "discovery": {"template_search": {"attempts": {"art": attempt}}}}
    assert _registration_trace(PERSONA, [demand], []) == {"error": "registration_identity_mismatch"}


def test_oversized_registration_trace_fails_without_partial_results():
    from services.persona.pool_autonomy_cycle import _registration_trace
    attempts = {}
    for i in range(60):
        aid = "a" * 120 + str(i)
        attempts[aid] = {"status": "admitted", "tenant_id": TENANT, "persona_id": PERSONA["persona_id"],
                         "demand_ref": "rd", "paper_only": True, "artifact": {"artifact_id": aid}}
    demand = {"status": "open", "demand_id": "rd", "tenant_id": TENANT, "persona_id": PERSONA["persona_id"],
              "discovery": {"template_search": {"attempts": attempts}}}
    assert _registration_trace(PERSONA, [demand], []) == {"error": "registration_trace_limit"}


def _registry_ticket_spec(
    strategy_id: str,
    registry_id: str,
    *,
    title: str,
    hypothesis: str,
    metadata: dict,
    venues=("NYSE",),
    asset_classes=("futures",),
    cadence="intraday",
    risk_profile="high",
) -> dict:
    spec = {
        "strategy_id": strategy_id,
        "title": title,
        "hypothesis": hypothesis,
        "market_scope": {"symbols": ["2330"], "venues": list(venues), "asset_classes": list(asset_classes),
                         "frequency": "daily"},
        "data_dependencies": [{"ref": "ohlcv", "kind": "dataset"}],
        "execution_profile": {"signal_schema_version": "research-signal-v1", "quantity_type": "PERCENT_PORTFOLIO",
                              "execution_mode_hint": "paper", "rebalance_cadence": cadence},
        "governance": {"approval_required": True, "risk_profile": risk_profile},
        "provenance": {"source_kind": "workflow", "source_refs": ["src-note"], "created_at": "2026-06-09T00:00:00Z"},
        "citation_bundle": {"evidence_refs": [{"ref_id": "evref-1"}]},
    }
    return {
        "entry": {
            "registry_id": registry_id,
            "strategy_id": strategy_id,
            "artifact_state": "draft",
            "artifact_type": "strategy_spec",
            "metadata": {**metadata, "strategy_spec": spec},
            "lineage": {},
        },
        "deployment_stage": None,
    }


def test_match_requests_spec_declared_family_not_crowded_out_by_title_words(tmp_path):
    world = World(tmp_path, [])
    world.registry_specs = [
        _registry_ticket_spec(
            "spec-crowd",
            "reg-crowd",
            title="Alpha Beta Carry Delta Equity Factor Gamma Hedge",
            hypothesis="Additional nonfamily narrative words persist.",
            metadata={"strategy_family": "momentum"},
        )
    ]
    out = world.run()
    assert out["status"] == "completed"
    demand = only_demand(world)
    last = demand["discovery"]["last_run"]
    assert last["matched"] == 1
    reqs = last["match_requests"]
    assert len(reqs) == 1
    assert reqs[0]["matched_object_type"] == "strategy_spec"
    assert reqs[0]["matched_object_id"] == "spec-crowd"
    assert 40 <= reqs[0]["score"] < 65
    assert reqs[0]["families"] == ["momentum"]


def test_match_requests_seed_declared_family_not_crowded_out_by_text_words(tmp_path):
    crowded_seed = seed(
        "seed-crowd",
        family="momentum",
        required=("ohlcv",),
        hypothesis="Alpha beta carry delta equity factor gamma hedge persists.",
        feature_hints=["alpha", "beta", "carry"],
        confidence=0.45,
        market_scope=["NYSE"],
        asset_class=["futures"],
        holding_period="intraday",
        backend_hint=None,
        risk_notes=["high"],
    )
    world = World(tmp_path, [crowded_seed])
    out = world.run()
    assert out["status"] == "completed"
    last = only_demand(world)["discovery"]["last_run"]
    assert last["matched"] == 1
    reqs = last["match_requests"]
    assert len(reqs) == 1
    assert reqs[0]["matched_object_type"] == "strategy_spec_seed"
    assert reqs[0]["matched_object_id"] == "seed-crowd"
    assert 40 <= reqs[0]["score"] < 70
    assert reqs[0]["families"] == ["momentum"]


def test_match_requests_without_declared_family_use_only_exact_catalog_hints(tmp_path):
    undeclared_seed = seed(
        "seed-undeclared",
        required=("ohlcv",),
        hypothesis="Alpha beta momentum carry delta equity factor gamma persists.",
        feature_hints=["momentum", "Momentum", "alpha", "trading volume spikes"],
        confidence=0.45,
        market_scope=["NYSE"],
        asset_class=["futures"],
        holding_period="intraday",
        backend_hint=None,
        risk_notes=["high"],
        metadata={
            "source_license_scope": "open",
            "access_scope": ["research", "strategy_seed"],
            "entitlement_tags": [],
            "source_status": "active",
            "execution_route": "none",
            "data_backfill_available": False,
        },
    )
    world = World(tmp_path, [undeclared_seed])
    world.registry_specs = [
        _registry_ticket_spec(
            "spec-undeclared",
            "reg-undeclared",
            title="Alpha Beta Momentum Carry Delta Equity Factor Gamma",
            hypothesis="Momentum persists over time.",
            metadata={},
        )
    ]
    out = world.run()
    assert out["status"] == "completed"
    last = only_demand(world)["discovery"]["last_run"]
    assert last["matched"] == 2
    reqs = last["match_requests"]
    assert len(reqs) == 2
    assert {r["matched_object_id"] for r in reqs} == {"seed-undeclared", "spec-undeclared"}
    families = {r["matched_object_id"]: r["families"] for r in reqs}
    assert families == {"seed-undeclared": ["momentum"], "spec-undeclared": []}


def test_match_requests_declared_family_preserved_when_family_score_is_zero(tmp_path):
    world = World(tmp_path, [])
    world.registry_specs = [
        _registry_ticket_spec(
            "spec-carry",
            "reg-carry",
            title="TWSE Rotation Strategy",
            hypothesis="Cross asset carry persists.",
            metadata={"strategy_family": "carry"},
            venues=("TWSE",),
            asset_classes=("equity",),
            cadence="swing",
            risk_profile="high",
        )
    ]
    out = world.run()
    assert out["status"] == "completed"
    last = only_demand(world)["discovery"]["last_run"]
    assert last["matched"] == 1
    reqs = last["match_requests"]
    assert len(reqs) == 1
    assert reqs[0]["matched_object_id"] == "spec-carry"
    assert 40 <= reqs[0]["score"] < 65
    assert reqs[0]["families"] == ["carry"]


# Strategy ids and whole hints from the bounded tenant-dev read on 2026-12-26.
_NEWS_HINTS = {
    "strat-collector:collector-news-rss:news-cna-202611183004-aspx:02ecbe71c911-68fc94100256":
        ["tw_monthly_revenue.yoy", "tw_monthly_revenue.mom", "tw_monthly_revenue.revenue"],
    "strat-collector:collector-news-rss:news-udn-9902955:ff0275d51627-8687857763ed":
        ["tw_price_daily.close", "tw_price_daily.volume", "tw_community_attention.attention_zscore",
         "tw_industry_classification.industry_code", "tw_monthly_revenue.yoy"],
    "strat-collector:collector-news-rss:news-udn-9909307:036baec87257-15a2843b7bc7":
        ["tw_monthly_revenue.mom", "tw_monthly_revenue.yoy", "tw_quarterly_statements.eps"],
}


def _news_ticket(sid, hints, **metadata):
    return _registry_ticket_spec(sid, "reg-" + sid, title="TWSE equity news", hypothesis="News event",
                                 metadata={"feature_hints": hints, **metadata},
                                 venues=("TWSE",), asset_classes=("equity",), cadence="swing")


@pytest.mark.parametrize("passing_replay", [False, True])
def test_news_refusal_reopens_once_through_real_search_gate_and_registration(tmp_path, monkeypatch, passing_replay):
    from services.research.tests import test_candidate_registration as registration

    env = registration.OwnerEnvironment(tmp_path, monkeypatch)
    world = World(tmp_path, [])
    world.demands = env.research.research_demand_store
    tenant = registration.TENANT
    persona = {**PERSONA, "tenant_id": tenant, "persona_id": "persona-6507750312870d03a241"}
    demand = world.demands.open(tenant, dict(persona_id=persona["persona_id"], mandate="TW equity",
                                           missing_datasets=[], tried_families=[], short_measure="no_live_members",
                                           pool_version=0))
    dataset = registration._recorded_dataset()
    runs = registration.SharedBacktestRunStore(env.data_dir / "backtest_runs.json")
    gate = registration.SharedReplicationGate(trial_counter_path=tmp_path / "trials.json", backtest_run_store=runs)
    if passing_replay:
        # Replay the registration suite's recorded protocol input. The gate and approval decision still run.
        evaluate = gate.evaluate_candidate

        def with_recorded_backtest(request):
            recorded = registration._governed_passing_evaluation_for_artifact(
                request.research_handoff["strategy_artifact"], dataset)
            runs.record(recorded)
            request.backtest_evaluation = recorded
            return evaluate(request)

        monkeypatch.setattr(gate, "evaluate_candidate", with_recorded_backtest)
    registrar = registration.TemplateCandidateRegistrar(
        data_dir=env.data_dir, owner_call=env.owner_call, admission_store=env.research.alpha_replication_admission_store,
        queue_store=env.research.alpha_replication_queue, backtest_run_store=runs)
    templates = []
    search = registration.TemplateDemandSearch(
        store=world.demands, gate=gate, registrar=registrar, run_budget=1, lock_path=tmp_path / "search.lock",
        context_loader=lambda _: {"dataset": dataset, "universe": ["2330"], "templates": templates})

    def discover():
        world.ports._spec_reads.clear()
        result, = world.cycle._discover(persona, {"members": []})
        assert result["recorded"] and result["matched"] == 3, result
        return world.demands.list(tenant, persona["persona_id"])[0]["discovery"]

    # Reproduce both the older unsupported family tokens and the subsequent empty requests.
    legacy = {"strategy_family": "actual"} if passing_replay else {}
    world.registry_specs = [_news_ticket(sid, [], **legacy) for sid in _NEWS_HINTS]
    original = discover()
    mid = "psm-3563eda473e8bfa9"
    before = search.run(demand)["discovery"]["template_search"]
    refusal = before["match_evaluations"][mid]
    assert refusal["status"] == "no_eligible_template"
    assert refusal["reason"] == ("no_registered_template_for_families:actual" if legacy else "match_without_family")
    assert not before["attempts"]
    world.registry_specs = [_news_ticket(sid, hints) for sid, hints in _NEWS_HINTS.items()]
    updated = discover()
    assert updated["actions"] == original["actions"]
    requests = updated["last_run"]["match_requests"]
    assert [r["families"] for r in requests] == [["volume"], [], []]
    assert requests[0]["match_id"] == mid
    assert mid not in updated["template_search"]["match_evaluations"]
    for r in requests[1:]:
        assert updated["template_search"]["match_evaluations"][r["match_id"]] == before["match_evaluations"][r["match_id"]]

    templates.extend(registration._template_entries("qlib_alpha158:CORR5"))
    after = search.run(demand)["discovery"]["template_search"]
    assert after["templates_attempted"] == 1, after["reason"]
    outcome = after["match_evaluations"][mid]
    aid, = outcome["attempts"]
    attempt = after["attempts"][aid]
    assert attempt["match_ids"] == [mid] and attempt["family_id"] == "template:qlib_alpha158:volume"
    assert (attempt["tenant_id"], attempt["persona_id"], attempt["demand_ref"]) == (
        tenant, persona["persona_id"], demand["demand_id"])
    if passing_replay:
        assert outcome["status"] == "registered" and outcome["registered"] == [aid], attempt.get("registration_error")
        assert attempt["registration"]["status"] == "approved"
        assert attempt["baseline_ref"] in env.governance.decisions
    else:
        assert outcome["status"] == "gate_rejected" and attempt["status"] == "rejected"
        assert not env.governance.decisions and "registration" not in attempt

    # A different family cannot reset a real trial, or duplicate the audit ticket.
    world.registry_specs[1]["entry"]["metadata"]["strategy_family"] = "volatility"
    assert discover()["actions"] == original["actions"]
    again = search.run(demand)["discovery"]["template_search"]
    assert again["match_evaluations"] == after["match_evaluations"]
    assert again["templates_attempted"] == 0 and again["attempts"] == after["attempts"]
    assert gate.get_family_total_trial_count(attempt["family_id"]) == 1


def test_top_three_refusals_yield_only_to_untried_supported_tickets(tmp_path):
    from services.research.tests.test_template_demand_search import entries, setup_search

    world = World(tmp_path, [])
    world.registry_specs = [_news_ticket("a", ["volatility"]), _news_ticket("b", ["tw_price_daily.close"]),
                            _news_ticket("c", ["tw_monthly_revenue.yoy"]), _news_ticket("d", ["tw_price_daily.volume"])]
    world.registry_specs[-1]["entry"]["metadata"]["strategy_spec"]["execution_profile"]["rebalance_cadence"] = "intraday"
    world.run()
    demand = only_demand(world)
    first = demand["discovery"]["last_run"]["match_requests"]
    assert [r["matched_object_id"] for r in first] == ["a", "b", "c"]
    search, _, _, context = setup_search(tmp_path / "search", templates=[], run_budget=1)
    search.store = world.demands
    refused = search.run(demand)["discovery"]["template_search"]["match_evaluations"]
    assert [refused[r["match_id"]]["reason"] for r in first] == [
        "no_registered_template_for_families:volatility", "match_without_family", "match_without_family"]

    world.run("second")
    after = only_demand(world)
    second = after["discovery"]["last_run"]["match_requests"]
    assert [r["matched_object_id"] for r in second] == ["d", "a", "b"]
    assert second[0]["families"] == ["volume"] and second[1:] == first[:2]
    assert 40 <= second[0]["score"] < first[0]["score"]
    assert len(after["discovery"]["actions"]) == 4
    assert after["discovery"]["template_search"]["match_evaluations"] == refused
    assert world.http.count(("POST", "research", "/api/research/tickets")) == 4

    # The fourth ticket must own the actual trial, even though a refused ticket left the top three.
    context["templates"] = entries("qlib_alpha158:CORR5")
    result = search.run(after)["discovery"]["template_search"]
    mid = second[0]["match_id"]
    aid, = result["match_evaluations"][mid]["attempts"]
    assert result["templates_attempted"] == 1
    assert result["attempts"][aid]["match_ids"] == [mid]
    assert result["attempts"][aid]["family_id"] == "template:qlib_alpha158:volume"
    assert all(result["match_evaluations"][key] == row for key, row in refused.items())

    # No promotion when all libraries for the family are spent, or when the declaration overrides the hint.
    def requests(tried):
        found = world.ports.discover_for_demand(PERSONA, {**after, "tried_families": tried})
        return PoolAutonomyCycle._match_requests(found["matches"])

    assert requests(["template:qlib_alpha158:volume"]) == second
    assert requests(["template:qlib_alpha158:volume", "template:alpha101:volume"]) == first
    assert requests(["volume"]) == first
    world.registry_specs[-1]["entry"]["metadata"]["strategy_family"] = "carry"
    world.ports._spec_reads.clear()
    assert requests([]) == first


def _restart_discovery(monkeypatch, tmp_path, world, registry, seed_page, *, surface=None):
    """Keep only the owner files and tickets between boots. Stub HTTP at the transport boundary."""
    from services.control_plane.bff.source_management_client import SourceManagementClient
    from services.runtime_auth_inbound import encode_jwt_hs256

    token = encode_jwt_hs256({"tenant_id": TENANT, "sub": "seed-reader"}, secret="test-only")
    ports = _boot_lifespan(monkeypatch, tmp_path, surface or _Surface(), source_token=token)

    def source(self, method, path, *, params, headers_override, timeout_seconds, **kwargs):
        assert method == "GET" and path == "/api/source-ingest/management/strategy-seeds"
        assert headers_override["Authorization"] == "Bearer " + token and headers_override["X-Tenant-Id"] == TENANT
        assert params["fields"] == "match" and timeout_seconds == 10
        return seed_page(params["page_token"], params["page_size"])

    monkeypatch.setattr(SourceManagementClient, "_http_request", source)
    world.demands = ResearchDemandStore(tmp_path / "demands.json")
    world.demands.open(TENANT, dict(persona_id=PERSONA["persona_id"], short_measure="effective_bets",
                                    pool_version=1, mandate=PERSONA["mandate"], missing_datasets=["ohlcv"]))

    def transport(method, service, *args):
        owner = registry if service == "registry" else world
        return owner.transport(method, service, *args)

    ports.transport = transport
    entry, = PoolAutonomyCycle(ports)._discover(PERSONA, {"members": world.members})
    assert entry["recorded"]
    assert token not in world.demands.path.read_text()
    return only_demand(world)["discovery"]["last_run"]


def test_restart_discovery_covers_both_owner_windows_and_matches_only_at_tail(monkeypatch, tmp_path):
    from services.persona.test_pool_autonomy_cycle import FakeRegistry, reg_entry
    from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore
    from services.source_ingestion.routers.management import _match_projection

    world = World(tmp_path, [], live_member=True)
    path = tmp_path / "seeds.jsonl"
    with path.open("w") as stream:
        for i in range(10000):
            row = {"seed_id": f"seed-{i}", "required_data": ["news"], "metadata": {"strategy_family": "carry"}}
            if i == 9999:
                row = seed("seed-9999").to_dict()
            stream.write(json.dumps(row) + "\n")
    store = StrategySpecSeedStore(path=path)
    seen = []

    def page(cursor, size):
        assert size == 100
        rows, following = store.read_window(page_token=cursor, max_scan=size)
        seen.extend(row["seed_id"] for row in rows)
        return {"items": [_match_projection(row) for row in rows], "next_page_token": following}

    registry = FakeRegistry([reg_entry(i) for i in range(3672)])
    for entry in registry.entries[:-1]:
        entry["metadata"]["strategy_spec"]["data_dependencies"] = [{"ref": "news"}]
    registry.entries[-1].update(_registry_view("spec-3671", "reg-03671", "momentum")["entry"])

    def run():
        return _restart_discovery(monkeypatch, tmp_path, world, registry, page)

    first = run()
    assert first["matched"] == 0 and first["candidates_considered"] == 7000
    assert first["seed_read"] == dict(seeds_seen=5000, pages=50, partial=True, resumed=False, stop_reason="page_cap")
    assert first["spec_read"]["stop_reason"] == "page_cap" and first["spec_read"]["pages"] == 40
    assert first["read_resume"]["spec"] == "reg-01999" and first["read_resume"]["seed"].startswith("5000.")
    assert not world.tickets.list_research_tickets()
    tail = run()
    assert tail["matched"] == 2 and tail["candidates_considered"] == 6672
    assert tail["partial"] and "read_resume" not in tail
    assert tail["seed_read"] == dict(seeds_seen=5000, pages=50, partial=True, resumed=True, stop_reason="resumed_tail")
    assert tail["spec_read"]["resumed"] and tail["spec_read"]["stop_reason"] == "resumed_tail"
    assert tail["spec_read"]["specs_seen"] == 1672 and tail["spec_read"]["pages"] == 34
    assert seen == [f"seed-{i}" for i in range(10000)]
    assert len(registry.requests) == 74 and registry.requests[40][1]["page_token"] == "reg-01999"
    assert {a["matched_object_id"] for a in only_demand(world)["discovery"]["actions"]} == {"seed-9999", "spec-3671"}
    head = run()
    assert head["read_resume"] == first["read_resume"] and not head["spec_read"]["resumed"]
    assert seen[10000:] == seen[:5000] and "page_token" not in registry.requests[74][1]
    assert len(world.tickets.list_research_tickets()) == 2


def test_restart_scoring_failure_replays_only_the_unscored_window(monkeypatch, tmp_path):
    from unittest.mock import patch
    from services.control_plane.persona.persona_strategy_discovery import PersonaStrategyDiscoveryService
    from services.persona.test_pool_autonomy_cycle import FakeRegistry, reg_entry

    world = World(tmp_path, [], live_member=True)
    for owner in ("SEED", "SPEC"):
        monkeypatch.setenv(f"PERSONA_DISCOVERY_{owner}_MAX_PAGES", "1")
        monkeypatch.setenv(f"PERSONA_DISCOVERY_{owner}_PAGE_SIZE", "1")
    registry = FakeRegistry([reg_entry(0), reg_entry(1)])
    registry.entries[0]["metadata"]["strategy_spec"]["data_dependencies"] = [{"ref": "news"}]
    registry.entries[1].update(_registry_view("spec-1", "reg-00001", "momentum")["entry"])
    requests = []

    def page(cursor, size):
        requests.append(cursor)
        if cursor is None:
            return {"items": [], "next_page_token": "s1"}
        return {"items": [seed("seed-tail").to_dict()], "next_page_token": None}

    def run():
        return _restart_discovery(monkeypatch, tmp_path, world, registry, page)

    first = run()
    assert first["matched"] == 0 and first["read_resume"]["seed"] == "s1"
    assert first["read_resume"]["spec"] == "reg-00000"
    with patch.object(PersonaStrategyDiscoveryService, "_rank_candidates",
                      side_effect=ValueError("private-scoring-message")) as rank:
        failed = run()
        rank.assert_called_once()
    assert failed["reason"] == "discovery_unavailable:ValueError"
    assert failed.get("read_resume") == first["read_resume"] and failed["partial"]
    assert failed["matched"] == failed["candidates_considered"] == 0 and not failed.get("match_requests")
    assert "private-scoring-message" not in world.demands.path.read_text()
    assert not only_demand(world)["discovery"]["actions"] and not world.tickets.list_research_tickets()

    recovered = run()
    assert recovered["matched"] == 2 and "read_resume" not in recovered
    assert requests == [None, "s1", "s1"]
    assert [q.get("page_token") for _, q in registry.requests] == [None, "reg-00000", "reg-00000"]
    actions = only_demand(world)["discovery"]["actions"]
    assert {a["matched_object_id"] for a in actions} == {"seed-tail", "spec-1"}
    assert run()["read_resume"] == first["read_resume"]
    assert run()["matched"] == 2
    assert only_demand(world)["discovery"]["actions"] == actions
    assert len(world.tickets.list_research_tickets()) == 2
    assert world.http.count(("POST", "research", "/api/research/tickets")) == 2


def test_restart_empty_partial_seed_windows_never_backfill_until_full_head(monkeypatch, tmp_path):
    from services.persona.test_pool_autonomy_cycle import FakeRegistry
    world = World(tmp_path, [], live_member=True)
    monkeypatch.setenv("PERSONA_DISCOVERY_SEED_MAX_PAGES", "1")
    requests = []

    def page(cursor, size):
        requests.append(cursor)
        return {"items": [], "next_page_token": "opaque+/=" if len(requests) == 1 else None}

    for resumed, stop in [(False, "page_cap"), (True, "resumed_tail")]:
        last = _restart_discovery(monkeypatch, tmp_path, world, FakeRegistry([]), page)
        assert last["partial"] and last["partial_reason"] == stop and last["seed_read"]["resumed"] is resumed
        assert last["reason"] == "partial_seed_read:0_seeds_seen_no_match_yet"
        assert last["seed_pages"] == 1 and last["seeds_seen"] == 0
        assert not only_demand(world)["discovery"]["actions"]
    full = _restart_discovery(monkeypatch, tmp_path, world, FakeRegistry([]), page)
    assert requests == [None, "opaque+/=", None]
    assert not full.get("partial") and full["reason"] == "no_candidates_available"
    action, = only_demand(world)["discovery"]["actions"]
    assert action["action"] == "request_data_backfill"


@pytest.mark.parametrize("source,status", [
    ("seed", 422), ("spec", 400), ("seed", 503), ("spec", 403),
    ("route_policy", 422), ("capability_snapshot", 400),
    ("route_policy", None), ("capability_snapshot", None),
])
def test_restart_owner_failure_retries_unscored_positions_and_resets_rejected_cursor(
        monkeypatch, tmp_path, source, status):
    from services.control_plane.bff.source_management_client import SourceManagementClientError
    from services.persona.test_pool_autonomy_cycle import FakeRegistry, reg_entry
    world = World(tmp_path, [], live_member=True)
    constraint = source in ("route_policy", "capability_snapshot")
    if constraint:
        monkeypatch.setitem(PERSONA, source + "_id", "private-reference")
    for owner in ("SEED", "SPEC"):
        if constraint:
            monkeypatch.setenv(f"PERSONA_DISCOVERY_{owner}_MAX_PAGES", "1")
        else:
            monkeypatch.setenv(f"PERSONA_DISCOVERY_{owner}_BUDGET_SECONDS", "0.000000001")
        monkeypatch.setenv(f"PERSONA_DISCOVERY_{owner}_PAGE_SIZE", "1")
    registry = FakeRegistry([reg_entry(i) for i in range(2)])
    registry.entries[0]["metadata"]["strategy_spec"]["data_dependencies"] = [{"ref": "news"}]
    request = []
    fail = False
    transport = registry.transport

    def registry_page(method, service, path, tenant, body=None):
        if fail and source == "spec":
            raise HTTPError(path, status, "secret-owner-message", {}, None)
        return transport(method, service, path, tenant, body)

    registry.transport = registry_page

    def page(cursor, size):
        assert size == 1
        request.append(cursor)
        if fail and source == "seed":
            raise SourceManagementClientError("secret-owner-message", status_code=status, error_code="FAILED")
        return {"items": [], "next_page_token": "s1" if not cursor else None}

    def reject(*args):
        raise HTTPError("https://private-url", status, "secret-owner-message", {"Authorization": "Bearer private-auth"}, None)

    def run():
        surface = _Surface(policy={"policy_id": "private-reference"}, snapshot={"id": "private-reference"})
        if fail and constraint:
            surface = _Surface()
            if status:
                method = "list_route_policies" if source == "route_policy" else "get_capability_snapshot_for_persona"
                monkeypatch.setattr(surface, method, reject)
        return _restart_discovery(monkeypatch, tmp_path, world, registry, page, surface=surface)

    first = run()
    assert first["partial_reason"] == first["spec_partial_reason"] == ("page_cap" if constraint else "time_budget")
    assert first["read_resume"]["seed"] == "s1" and first["read_resume"]["spec"] == "reg-00000"
    fail = True
    failed = run()
    assert failed["reason"].startswith("discovery_unavailable:")
    if status:
        assert f"http_{status}" in failed["reason"]
    else:
        assert failed["reason"] == f"discovery_unavailable:RuntimeError: {source}_unavailable"
    assert failed["partial"] and not failed["matched"] and failed["candidates_considered"] == 0
    persisted = world.demands.path.read_text()
    assert all(value not in persisted for value in ("secret-owner-message", "private-reference", "private-url", "private-auth"))
    assert not only_demand(world)["discovery"]["actions"]
    assert not failed["match_requests"] and not world.tickets.list_research_tickets() and not world.memory
    if constraint:
        assert failed["read_resume"] == first["read_resume"]
        assert len(registry.requests) == 1
    fail = False
    recovered = run()
    reset_seed = source == "seed" and status in (400, 422)
    reset_spec = source == "spec" and status in (400, 422)
    assert request == [None, "s1", None if reset_seed else "s1"]
    assert registry.requests[-1][1].get("page_token") == (None if reset_spec else "reg-00000")
    assert recovered["partial"] and recovered["seed_read"]["resumed"] == (not reset_seed)
    assert recovered["spec_read"]["resumed"] == (not reset_spec)
