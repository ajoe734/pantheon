"""Persona pool HTTP -> persisted case -> owner outcome -> Memory HTTP ranking.

Registry, cron/provider responses and paper book values are local test fixtures;
the owner policy, case composer, persistence and application routes are real.
This is source integration evidence, not hosted or performance evidence.
"""
import asyncio
import copy
import json
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path

import pytest

from services.control_plane.persona.test_persona_strategy_pool import (
    CHECKSUM, _auth, _decision, _member, _post, env,  # noqa: F401
)
from services.knowledge import case_file as cf
from services.memory.test_hindsight_index import institution, persona
from services.memory.test_usefulness import auth, memory  # noqa: F401
from services.memory.usefulness import usefulness_score
from services.persona.case_file_outcomes import CaseFileOutcomes, OutcomeTrackingController, STATE_KEY
from services.persona.cron_ooda_closure import append_ooda_packet
from services.persona.persona_cycle_controller import (
    CaseFileProposal, _action_case_file, _advisory_cuts, check_proposal_citations, lesson_endorsement_waiting,
)

DECIDED = "2026-11-13T15:00:00+00:00"
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture
def outcome(env, memory, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "control-plane" / "persona"))
    persona_client, registry, owner = env
    memory_client, (_, per) = memory
    module = sys.modules["persona_main_pool_test_module"]
    pool = module.POOL_STORE
    raw = owner._records.get("persona-1")
    assert owner._records.compare_and_set("persona-1", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    registry.add("loser", persona="persona-1")
    before = _post(persona_client, [_member("loser")], 0).json()
    pool._now = lambda: "2026-11-13T14:00:00+00:00"
    book = {"checksum": CHECKSUM, "source_ref": "test:paper-owner-before", "since_inception": True,
            "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional",
            "dates": ["2026-11-10", "2026-11-11", "2026-11-12"], "returns": [.01, .02, -.1]}
    removed = _decision(persona_client, 1, books={"loser": book})
    assert removed.status_code == 201, removed.text
    after = removed.json()
    assert after["members"][0]["stage"] == "removed", after
    learned = persona(tenant_id="tenant-a", persona_id="persona-1",
                      content={"summary": "Reduce momentum exposure", "tags": ["family:momentum"]})
    assert memory_client.post("/api/memory/persona-entries", json=learned.to_dict(), headers=auth("memory-writer")).status_code == 201

    def owner_http(endpoint, path, *, tenant_id, params=None, **kwargs):
        if endpoint.base_url == "memory":
            response = memory_client.get(path, params=params, headers=auth("operator", tenant_id))
            assert response.status_code == 200, response.text
            return response.json()
        if endpoint.base_url == "persona":
            response = persona_client.get(path, headers=_auth(["viewer"], tenant_id))
            assert response.status_code == 200, response.text
            return response.json()
        raise cf.OwnerUnavailable("fixture_owner_unavailable")
    monkeypatch.setattr(cf, "http_json", owner_http)
    case = cf.compose_case_file(cf.Subject("member_removal", "persona-1", "tenant-a", "momentum",
        member_artifact_refs=("loser",)), cf.Caller("memory-operator-1", ("operator",), "fixture-case", "persona-1"),
        cf.Owners(memory=cf.OwnerEndpoint("memory"), pool=cf.OwnerEndpoint("persona"),
                  registry=cf.OwnerEndpoint("registry"), search=cf.OwnerEndpoint("search")))
    item = next(i for i in case["groups"]["lessons"]["items"] if i["source_id"] == learned.memory_id)
    decision = {"kind": "remove", "status": "deterministic_risk_only", "case_file_id": case["case_file_id"],
                "case_file_digest": case["digest"], "cited_case_file_item_ids": [item["item_id"]]}
    packet = {"packet_id": "decision-packet", "tenant_id": "tenant-a", "persona_ids": ["persona-1"],
        "environment": "paper", "created_at": DECIDED, "updated_at": DECIDED,
        "persona_cycle": {"phase": "terminal", "harness_version": 1, "decisions": [decision],
            "case_files": {case["case_file_id"]: case}, "observe_bundle": {"pool": before},
            "risk_result": {"status": "applied", "receipt_ref": "/api/personas/persona-1/strategy-pool/versions/2"}}}
    packets = {packet["packet_id"]: packet}
    sent = []
    def send(payload):
        sent.append(payload)
        response = memory_client.post("/api/memory/writebacks/learn-feedback", json=payload, headers=auth())
        assert response.status_code == 201, response.text
        return response.json()
    tracker = CaseFileOutcomes(owner, pool, now=lambda: NOW, sender=send)
    return SimpleNamespace(owner=owner, pool=pool, packets=packets, tracker=tracker, learned=learned,
        per=per, sent=sent, module=module, memory_client=memory_client, path=tmp_path / "packets.jsonl")


def window(o, returns=-.01, count=10):
    days = [(date(2026, 11, 14) + timedelta(days=i)).isoformat() for i in range(count)]
    # Explicit owner dates (including weekend sessions) are never guessed by production.
    packet = {"packet_id": "outcome-packet", "tenant_id": "tenant-a", "persona_ids": ["persona-1"],
        "environment": "paper", "created_at": "2026-11-25T15:00:00+00:00", "updated_at": "2026-11-25T15:00:00+00:00",
        "persona_cycle": {"phase": "terminal", "harness_version": 1, "observe_bundle": {
            "persona_id": "persona-1", "unavailable": [], "incident_refs": [], "incidents": {"status": "observed"},
            "observations": [{"date": d, "source_ref": "fixture:trading-calendar"} for d in days],
            "books": {"loser": {"checksum": CHECKSUM, "source_ref": "fixture:paper-owner-outcome",
                "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional",
                "dates": days, "returns": [returns] * count}}}}}
    o.packets[packet["packet_id"]] = packet
    return packet


def reviewed(o):
    return next(iter(o.tracker.reconcile("persona-1", o.packets)["decisions"].values()))


EXPERIENCE = "persona_memory:pmem-shown"


def _cite_experience(o, *, initial=1, revision=None, ref=EXPERIENCE):
    cycle = o.packets["decision-packet"]["persona_cycle"]
    decision = cycle["decisions"][0]
    observe = cycle["observe_bundle"]
    experiences = [{"canonical_ref": EXPERIENCE, "source_refs": ["persona_memory:nested"]},
                   {"canonical_ref": "persona_memory:pmem-cut"}]
    observe.update(persona_id="persona-1", tenant_id="tenant-a", tool_experiences=experiences)
    for prefix, keep in (("", initial), ("revision_", revision)):
        if keep is None:
            continue
        cycle[prefix + "turn"] = {"persona_id": "persona-1", "status": "completed"}
        if keep < len(experiences):
            shown = {"tool_experiences": experiences[:keep]} if keep else {}
            cycle[prefix + "advisory_cuts"] = _advisory_cuts(observe, shown)
    decision["cited_case_file_item_ids"].append(ref)
    proposal = CaseFileProposal(kind=decision["kind"], reason="Remove loser", evidence_refs=[],
                                case_file_item_ids=decision["cited_case_file_item_ids"])
    cycle["output"] = {"proposals": [proposal.model_dump(mode="json")]}
    return cycle


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("returns,expected", [(-.01, "helped"), (.01, "hurt"), (0., "no_effect")])
def test_real_pool_removal_routes_mark_cited_lesson_and_change_ranking(outcome, returns, expected, mixed):
    o = outcome
    if mixed:
        cycle = _cite_experience(o)
        proposal = CaseFileProposal.model_validate(cycle["output"]["proposals"][0])
        check_proposal_citations(proposal, next(iter(cycle["case_files"].values())), {EXPERIENCE})
    assert reviewed(o)["status"] == "pending"
    assert not o.sent
    before_score = usefulness_score(o.per.require(o.learned.memory_id))
    window(o, returns)
    row = reviewed(o)
    assert row["outcome"] == expected, row
    entry = o.per.require(o.learned.memory_id)
    assert list(entry.usefulness_marks.values())[0]["outcome"] == expected
    response = o.memory_client.get("/api/memory/retrieve", headers=auth("operator"), params={
        "actor_id": "memory-operator-1", "actor_roles": "operator", "session_id": "outcome-test", "scope": "persona",
        "persona_id": "persona-1", "query": "momentum"})
    assert response.status_code == 200, response.text
    score = response.json()["hits"][0]["relevance_score"]
    assert score == pytest.approx(10 + usefulness_score(entry), abs=.0001)
    assert (usefulness_score(entry) > before_score) == (expected == "helped")
    assert (usefulness_score(entry) < before_score) == (expected == "hurt")
    assert reviewed(o)["outcome"] == expected
    assert len(o.sent) == 1
    mark, = o.sent[0]["marks"]
    assert mark["entry_id"] == o.learned.memory_id
    assert mark["mark"]["cited_item_ids"] == row["cited_item_ids"][:1]
    assert entry.usefulness_marks == {row["decision_id"]: mark["mark"]}
    # Process replacement recovers the same stable decision and delivered receipt.
    o.tracker = CaseFileOutcomes(o.owner, o.pool, now=lambda: NOW, sender=o.tracker.sender)
    assert reviewed(o)["outcome"] == expected and len(o.sent) == 1


@pytest.mark.parametrize("missing", ["book", "checksum", "confounder", "harness", "incident", "window", "scope", "case"])
def test_unresolved_outcomes_never_claim_improvement(outcome, missing):
    o = outcome
    packet = window(o)
    bundle = packet["persona_cycle"]["observe_bundle"]
    if missing == "book":
        bundle["books"] = {}
    elif missing == "checksum":
        bundle["books"]["loser"]["checksum"] = "wrong"
    elif missing == "confounder":
        bundle["confounders"] = ["regime_changed"]
    elif missing == "harness":
        packet["persona_cycle"]["harness_version"] = 2
    elif missing == "incident":
        bundle["incidents"]["status"] = "unavailable"
    elif missing == "window":
        bundle["observations"] = []
    elif missing == "scope":
        packet["tenant_id"] = "other-tenant"
    elif missing == "case":
        o.packets["decision-packet"]["persona_cycle"]["decisions"][0]["case_file_digest"] = "wrong"
    o.tracker.now = lambda: NOW + timedelta(days=20)
    row = reviewed(o)
    assert row["outcome"] == "confounded", row
    assert row["delta"] is None and row["reason"]
    assert usefulness_score(o.per.require(o.learned.memory_id)) == 0


@pytest.mark.parametrize("mixed", [False, True])
def test_delivery_retry_repairs_lost_receipt_without_double_counting(outcome, mixed):
    o = outcome
    if mixed:
        _cite_experience(o)
    window(o)
    sender = o.tracker.sender
    def lost_receipt(payload):
        sender(payload)
        raise OSError("fixture lost response")
    o.tracker.sender = lost_receipt
    assert reviewed(o)["outcome"] == "helped"
    state = o.owner.get("persona-1").metadata[STATE_KEY]
    assert next(iter(state["outbox"].values()))["status"] == "pending"
    o.tracker.sender = sender
    assert reviewed(o)["outcome"] == "helped"
    assert len(o.per.require(o.learned.memory_id).usefulness_marks) == 1
    assert next(iter(o.owner.get("persona-1").metadata[STATE_KEY]["outbox"].values()))["status"] == "delivered"


def test_repeated_proposals_for_one_owner_action_do_not_multiply_harm(outcome):
    o = outcome
    window(o, .01)
    decisions = o.packets["decision-packet"]["persona_cycle"]["decisions"]
    decisions.extend([copy.deepcopy(decisions[0]), copy.deepcopy(decisions[0])])
    result = o.tracker.reconcile("persona-1", o.packets)
    assert [r["outcome"] for r in result["decisions"].values()] == ["hurt", "confounded", "confounded"]
    assert o.per.require(o.learned.memory_id).memory_review is None


def test_production_lifespan_wires_owner_reconciliation_and_routes(outcome, monkeypatch):
    """Actual enabled Persona lifespan, with only cron registration/runner boundaries substituted."""
    o = outcome
    window(o)
    for packet in o.packets.values():
        append_ooda_packet(o.path, packet)
    monkeypatch.setenv("PERSONA_DAILY_CYCLE_ENABLED", "true")
    monkeypatch.setenv("PANTHEON_BFF_OODA_PACKET_STORE", str(o.path))
    import services.persona.persona_cycle_controller as cycle
    import services.control_plane.cron.persona_cron_registrar as cron
    # No terminal cron run in this poll; persisted owner packets still reconcile.
    registrar = SimpleNamespace(reconcile_daily_cycles=lambda p: {"jobs": {}, "failures": []},
                                _get_runtime=lambda: None)
    monkeypatch.setattr(cron, "PersonaCronRegistrar", lambda: registrar)
    reports = []
    async def runner(controller, stop):
        assert isinstance(controller, OutcomeTrackingController)
        controller.outcomes.now = o.tracker.now
        controller.outcomes.sender = o.tracker.sender
        reports.append(controller.reconcile_once())
        await stop.wait()
    monkeypatch.setattr(cycle, "run_controller", runner)
    async def run():
        async with o.module.persona_lifespan(o.module.app):
            await asyncio.sleep(0)
    asyncio.run(run())
    assert reports and reports[0]["failures"] == [], reports
    assert list(o.per.require(o.learned.memory_id).usefulness_marks.values())[0]["outcome"] == "helped"


def _stamp(o):
    return copy.deepcopy(o.owner._records.get("persona-1"))


def test_unchanged_reconcile_pass_performs_no_persona_write(outcome):
    o = outcome
    reviewed(o)  # captures the decision: one real change
    before = _stamp(o)
    writes = []
    real = o.owner._records.compare_and_set
    o.owner._records.compare_and_set = lambda *a, **k: (writes.append(a), real(*a, **k))[1]
    for _ in range(3):
        o.tracker.reconcile("persona-1", o.packets)
    assert not writes
    assert _stamp(o) == before  # updated_at / updated_by / record byte-identical


def test_each_state_change_commits_exactly_once(outcome):
    o = outcome
    writes = []
    real = o.owner._records.compare_and_set
    o.owner._records.compare_and_set = lambda *a, **k: (writes.append(a), real(*a, **k))[1]
    reviewed(o)
    assert len(writes) == 1  # decision capture
    window(o)
    writes.clear()
    reviewed(o)
    assert len(writes) == 2  # observation + delivery attempt
    writes.clear()
    reviewed(o)
    assert not writes


def test_failed_delivery_attempt_commits_once_per_attempt(outcome):
    o = outcome
    window(o)
    o.tracker.sender = lambda payload: (_ for _ in ()).throw(OSError("down"))
    reviewed(o)
    writes = []
    real = o.owner._records.compare_and_set
    o.owner._records.compare_and_set = lambda *a, **k: (writes.append(a), real(*a, **k))[1]
    o.tracker.reconcile("persona-1", o.packets)
    assert len(writes) == 1


def test_first_pass_with_nothing_to_record_creates_no_state_row(outcome):
    o = outcome
    before = _stamp(o)
    assert STATE_KEY not in before.get("metadata", {})
    o.tracker.reconcile("persona-1", {})
    assert _stamp(o) == before


def test_active_paper_owner_refusal_kept(outcome):
    o = outcome
    raw = o.owner._records.get("persona-1")
    assert o.owner._records.compare_and_set("persona-1", raw, {**raw, "lifecycle_state": "frozen"})[0]
    with pytest.raises(ValueError, match="active_paper_owner_required"):
        o.tracker.reconcile("persona-1", {})


def test_concurrent_writer_is_retried_never_overwritten(outcome):
    o = outcome
    real = o.owner._records.compare_and_set
    interleaved = []
    def racing(pid, current, updated):
        if not interleaved:
            interleaved.append(1)
            assert real(pid, current, {**current, "metadata": {**current["metadata"], "other": "kept"}})[0]
        return real(pid, current, updated)
    o.owner._records.compare_and_set = racing
    reviewed(o)
    metadata = o.owner.get("persona-1").metadata
    assert metadata["other"] == "kept" and metadata[STATE_KEY]["decisions"]


def _cite_candidates(o, count=1, *, mixed=False, extra_items=(), shared_id=False):
    cycle = o.packets["decision-packet"]["persona_cycle"]
    decision = cycle["decisions"][0]
    case = cycle["case_files"].pop(decision["case_file_id"])
    for item in extra_items:
        case["groups"][item["group"]]["items"].append(item)
    candidates = [{"lesson_candidate_id": str(uuid.uuid4()), "status": "skipped",
                   "reason": "human_endorsement_required"} for _ in range(count)]
    if shared_id:
        candidates[0]["lesson_candidate_id"] = o.learned.memory_id
    waiting = lesson_endorsement_waiting({"status": "completed", "results": candidates}, "prior-packet")
    case = _action_case_file(case, {"lesson_endorsement_waiting": waiting})
    cycle["case_files"][case["case_file_id"]] = case
    statuses = [i["item_id"] for i in case["groups"]["facts"]["items"] if i["kind"] == "lesson_candidate_status"]
    assert len(statuses) == count
    citations = decision["cited_case_file_item_ids"] if mixed else []
    decision.update(case_file_id=case["case_file_id"], case_file_digest=case["digest"],
                    cited_case_file_item_ids=citations + statuses)
    return decision


def _controller(o):
    for packet in o.packets.values():
        append_ooda_packet(o.path, packet)
    registrar = SimpleNamespace(reconcile_daily_cycles=lambda p: {"jobs": {}, "failures": []},
                                _get_runtime=lambda: None)
    owners = SimpleNamespace(persona_owner=o.owner, pool_store=o.pool,
                             personas=lambda: [o.owner.get("persona-1").model_dump()])
    controller = OutcomeTrackingController(registrar, owners, store_path=o.path)
    controller.outcomes.now = o.tracker.now
    controller.outcomes.sender = o.tracker.sender
    return controller


def _state(o):
    return o.owner.get("persona-1").metadata[STATE_KEY]


@pytest.mark.parametrize("initial,revision", [(1, 0), (0, 1), (0, 2), (2, None)])
def test_controller_keeps_longer_completed_prefix_without_marking_experience(outcome, initial, revision):
    o = outcome
    _cite_candidates(o, mixed=True)
    cycle = _cite_experience(o, initial=initial, revision=revision)
    cited = cycle["decisions"][0]["cited_case_file_item_ids"]
    window(o)
    controller = _controller(o)
    for _ in range(2):
        assert controller.reconcile_once()["failures"] == []
    row, = _state(o)["decisions"].values()
    assert row["outcome"] == "helped" and row["cited_item_ids"] == cited
    payload, = o.sent
    mark, = payload["marks"]
    assert mark["entry_id"] == o.learned.memory_id and mark["mark"]["cited_item_ids"] == cited[:1]


@pytest.mark.parametrize("candidate", [False, True])
def test_experience_without_lesson_never_creates_an_intent(outcome, candidate):
    o = outcome
    if candidate:
        _cite_candidates(o)
    else:
        o.packets["decision-packet"]["persona_cycle"]["decisions"][0]["cited_case_file_item_ids"] = []
    _cite_experience(o)
    window(o)
    row = reviewed(o)
    assert row["outcome"] == "helped" and not row["lessons"]
    assert not _state(o)["outbox"] and not o.sent


@pytest.mark.parametrize("fault", [
    "cut", "both_cut", "phantom_revision", "failed_revision", "bad_count", "elided", "missing", "typo",
    "nested", "tool_result", "persona", "tenant", "turn", "digest", "case_body", "proposal", "index", "kind",
    "item_owner", "proposal_owner", "case_scope", "unknown_alongside_shown",
])
def test_experience_requires_same_visible_proposal_and_case(outcome, fault):
    o = outcome
    ref = {"typo": EXPERIENCE + "7", "nested": "persona_memory:nested",
           "tool_result": "persona_memory:other"}.get(fault, EXPERIENCE)
    cycle = _cite_experience(o, initial=0 if fault in {"cut", "both_cut", "phantom_revision", "failed_revision"} else 1,
                             revision={"both_cut": 0, "failed_revision": 2}.get(fault), ref=ref)
    observe = cycle["observe_bundle"]
    proposal = cycle["output"]["proposals"][0]
    if fault == "phantom_revision":
        cycle["revision_advisory_cuts"] = {"tool_experiences": {"removed": 0}}
    elif fault == "failed_revision":
        cycle["revision_turn"]["status"] = "error"
    elif fault == "bad_count":
        cycle["advisory_cuts"]["tool_experiences"]["removed"] = "0"
    elif fault == "elided":
        observe["tool_experiences"] *= 33
    elif fault == "missing":
        del observe["tool_experiences"]
    elif fault == "tool_result":
        cycle["tool_use"] = {"returned_ids": [ref]}
    elif fault in {"persona", "tenant"}:
        observe[fault + "_id"] = "other"
    elif fault == "turn":
        del cycle["turn"]
    elif fault == "digest":
        cycle["decisions"][0]["case_file_digest"] = "wrong"
    elif fault == "case_body":
        next(iter(cycle["case_files"].values()))["lesson_query"] = "changed"
    elif fault == "proposal":
        del cycle["output"]
    elif fault == "index":
        cycle["output"]["proposals"].insert(0, dict(proposal, case_file_item_ids=[]))
    elif fault == "kind":
        proposal["kind"] = "no_action"
    elif fault == "item_owner":
        observe["tool_experiences"][0]["persona_id"] = "other"
    elif fault == "proposal_owner":
        proposal["tenant_id"] = "other"
    elif fault == "case_scope":
        cycle["decisions"][0]["case_file_scope"] = "cycle"
    elif fault == "unknown_alongside_shown":
        proposal["case_file_item_ids"].append("persona_memory:unknown")
        cycle["decisions"][0]["cited_case_file_item_ids"].append("persona_memory:unknown")
    window(o)
    row = reviewed(o)
    assert row["outcome"] == "confounded" and row["reason"] == "case_file_binding_invalid"
    assert usefulness_score(o.per.require(o.learned.memory_id)) == 0


@pytest.mark.parametrize("change", [
    "none", "missing", "packet_id", "time", "harness", "receipt", "pool", "case", "citations", "visibility",
    "other_check", "observed",
])
def test_recheck_only_identical_pending_mixed_decision(outcome, monkeypatch, change):
    o = outcome
    packet = o.packets["decision-packet"]
    cycle = _cite_experience(o)
    if change == "observed":
        window(o)
    if change == "other_check":
        cycle["decisions"][0]["status"] = "requires_owner_gate"
    # Capture with the previous case-only allowlist, including real CAS and delivery.
    with monkeypatch.context() as old:
        old.setattr("services.persona.case_file_outcomes._shown_tool_experience_refs", lambda *a: set())
        original = reviewed(o)
    assert "case_file_binding_invalid" in original["checks"]
    frozen = _state(o)
    o.tracker = CaseFileOutcomes(o.owner, o.pool, now=lambda: NOW, sender=o.tracker.sender)
    if change == "observed":
        assert reviewed(o) == original and _state(o) == frozen and len(o.sent) == 1
        return
    if change == "missing":
        del o.packets["decision-packet"]
    elif change == "packet_id":
        packet["packet_id"] = "replacement"
    elif change == "time":
        packet["created_at"] = "2026-11-13T15:01:00+00:00"
    elif change == "harness":
        cycle["harness_version"] = 2
    elif change == "receipt":
        cycle["risk_result"]["receipt_ref"] = ""
    elif change == "pool":
        cycle["observe_bundle"]["pool"]["pool_version"] = 2
    elif change == "case":
        del cycle["case_files"]
    elif change == "citations":
        cycle["decisions"][0]["cited_case_file_item_ids"].reverse()
        cycle["output"]["proposals"][0]["case_file_item_ids"].reverse()
    elif change == "visibility":
        cycle["advisory_cuts"]["tool_experiences"]["removed"] = 2
    expected = copy.deepcopy(original)
    if change in {"none", "other_check"}:
        expected["checks"].remove("case_file_binding_invalid")
    assert reviewed(o) == expected and not o.sent
    window(o, count=9)
    assert reviewed(o) == expected and not o.sent
    window(o)
    row = reviewed(o)
    assert row["outcome"] == ("helped" if change == "none" else "confounded")
    if change == "other_check":
        assert row["reason"] == "applied_pool_decision_unavailable"
    assert reviewed(o) == row and len(o.sent) == 1


def test_mixed_citations_only_mark_the_lesson_once(outcome):
    o = outcome
    cited = _cite_candidates(o, mixed=True)["cited_case_file_item_ids"]
    window(o)
    controller = _controller(o)
    for _ in range(3):
        assert controller.reconcile_once()["failures"] == []
    row, = _state(o)["decisions"].values()
    assert row["cited_item_ids"] == cited
    assert row["lessons"] == [{"layer": "persona", "entry_id": o.learned.memory_id, "item_ids": cited[:1]}]
    payload, = o.sent
    mark, = payload["marks"]
    assert mark["mark"]["cited_item_ids"] == cited[:1]
    assert o.per.require(o.learned.memory_id).usefulness_marks == {row["decision_id"]: mark["mark"]}


def test_negative_history_keeps_institutional_writeback(outcome, memory):
    o = outcome
    store = memory[1][0]
    entry = store.create(institution(tenant_id="tenant-a", content={
        "headline": "Avoid momentum exposure", "body": "Reduce exposure after a reversal",
        "tags": ["family:momentum", "negative_memory"]}))
    item = cf._memory_item("similar_history", {"entry": entry.to_dict()}, cf.Budgets(), "negative_memory", {})
    decision = _cite_candidates(o, extra_items=[item])
    decision["cited_case_file_item_ids"].append(item["item_id"])
    window(o)
    row = reviewed(o)
    assert row["lessons"] == [{"layer": "institutional", "entry_id": entry.entry_id, "item_ids": [item["item_id"]]}]
    assert store.require(entry.entry_id).usefulness_marks[row["decision_id"]]["cited_item_ids"] == [item["item_id"]]


@pytest.mark.parametrize("count", [4, 5, 2])
def test_controller_observes_candidate_only_without_sending(outcome, count):
    o = outcome
    cited = _cite_candidates(o, count)["cited_case_file_item_ids"]
    window(o)
    assert _controller(o).reconcile_once()["failures"] == []
    row, = _state(o)["decisions"].values()
    assert row["status"] == "observed" and row["cited_item_ids"] == cited
    assert row["lessons"] == [] and _state(o)["outbox"] == {} and not o.sent


def _record_responses(o):
    codes = []

    def send(payload):
        o.sent.append(payload)
        response = o.memory_client.post("/api/memory/writebacks/learn-feedback", json=payload, headers=auth())
        codes.append(response.status_code)
        response.raise_for_status()
        return response.json()

    o.tracker.sender = send
    return codes


@pytest.mark.parametrize("stage", ["pending", "outbox"])
@pytest.mark.parametrize("mixed,shared_id", [(False, False), (True, False), (True, True)])
def test_repair_previous_targets(outcome, monkeypatch, stage, mixed, shared_id):
    o = outcome
    cited = _cite_candidates(o, mixed=mixed, shared_id=shared_id)["cited_case_file_item_ids"]
    codes = _record_responses(o)
    if stage == "outbox":
        window(o)
    # Persist the original producer's rows, with its owner-only eligibility rule.
    with monkeypatch.context() as old:
        old.setattr("services.persona.case_file_outcomes._is_memory_entry",
                    lambda item: item.get("source_owner") == "memory" and item.get("source_id"))
        original = reviewed(o)
    assert [i for target in original["lessons"] for i in target["item_ids"]] == cited
    if shared_id and stage == "outbox":
        # Same entry id made this legacy mixed mark deliverable. Its receipt is final.
        assert codes == [201]
        delivered = _state(o)["outbox"]
        assert _controller(o).reconcile_once()["failures"] == []
        assert codes == [201] and _state(o)["outbox"] == delivered
        return
    assert codes == ([422] if stage == "outbox" else [])
    assert not o.per.require(o.learned.memory_id).usefulness_marks
    if not shared_id:
        del o.packets["decision-packet"]
    before = _state(o)
    if stage == "pending":
        repaired = reviewed(o)
        assert repaired["status"] == "pending" and len(repaired["lessons"]) == int(mixed)
        assert len(json.dumps(_state(o))) < len(json.dumps(before))
        window(o)
    codes.clear()
    controller = _controller(o)
    assert controller.reconcile_once()["failures"] == []
    state = _state(o)
    row = state["decisions"][original["decision_id"]]
    assert row["status"] == "observed" and row["cited_item_ids"] == cited
    assert len(row["lessons"]) == int(mixed)
    if mixed:
        intent, = state["outbox"].values()
        mark, = intent["payload"]["marks"]
        assert mark["mark"]["cited_item_ids"] == cited[:1]
        assert intent["status"] == "delivered" and intent["attempts"] == (2 if stage == "outbox" else 1)
        assert len(o.per.require(o.learned.memory_id).usefulness_marks) == 1
    else:
        assert state["outbox"] == {}
    for _ in range(2):
        assert controller.reconcile_once()["failures"] == []
    assert codes == ([201] if mixed else [])
    assert _state(o) == state


def test_four_real_refusals_allow_fifth_delivery_and_bounded_fair_retries(outcome, monkeypatch):
    o = outcome
    entries = [persona(tenant_id="tenant-a", persona_id="persona-1") for _ in range(7)]
    items = [cf._memory_item("lessons", {"entry": e.to_dict()}, cf.Budgets(), "committee_shared", {})
             for e in entries]
    decision = _cite_candidates(o, extra_items=items)
    cycle = o.packets["decision-packet"]["persona_cycle"]
    cycle["decisions"] = [dict(decision, cited_case_file_item_ids=[i["item_id"]]) for i in items]
    window(o)
    with monkeypatch.context() as seed:
        seed.setattr(o.tracker, "deliver", lambda pid: [])
        reviewed(o)
    # The owner store sorts keys. Only the fifth persisted target exists in Memory.
    outbox = _state(o)["outbox"]
    ids = list(outbox)
    valid = outbox[ids[4]]["payload"]["marks"][0]["entry_id"]
    o.per.create(next(e for e in entries if e.memory_id == valid))
    codes = _record_responses(o)
    controller = _controller(o)
    assert controller.reconcile_once()["failures"] == [
        {"persona_id": "persona-1", "reason": "case_file_outcome:ValueError"}]
    assert codes == [422, 422, 422, 422, 201]
    assert [p["source_event_id"] for p in o.sent] == ids[:5]
    assert list(o.per.require(valid).usefulness_marks) == [ids[4]]
    assert controller.reconcile_once()["failures"]
    assert codes[5:] == [422] * 5
    assert [p["source_event_id"] for p in o.sent[5:7]] == ids[5:]
    assert _state(o)["outbox"][ids[4]]["attempts"] == 1
