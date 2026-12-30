"""Case-file views on the OODA packet detail and Agora panel/memo reads.

Case files are composed by the real knowledge composer over the real memory
service (HTTP transport), persisted as the owners persist them (packet record,
Consultation transcript), then read back through the BFF routes.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.consultation import models as cm
from services.control_plane.bff.agora.committee.client import CommitteeOwnerClient
from services.control_plane.bff.auth.policy import bff_error, extract_identity, require_read_role
from services.control_plane.bff.bootstrap.dependencies import AppDependencies
from services.control_plane.bff.command_queue import CommandStore
from services.control_plane.bff.control_loops.router import create_control_loops_router
from services.control_plane.bff.core.errors import register_error_handlers
from services.control_plane.bff.core.owner_reads import OwnerReadContextMiddleware
from services.control_plane.bff.persona_provisioning import MemoryPersonaProvisioningStore
from services.control_plane.bff.personas.router import create_personas_router
from services.control_plane.bff.personas.service import PersonaService
from services.control_plane.bff.ports import (
    DefaultResearchKnowledgeSourcePort,
    OodaPacketsPort,
    create_in_memory_lifecycle_telemetry_governance_port,
    create_in_memory_operations_consultation_port,
    create_in_memory_persona_capital_runtime_port,
)
from services.control_plane.bff.tests.test_agora_committee_memory_owners import (  # noqa: F401
    PANEL, headers, stack,
)
from services.knowledge import case_file as cf
from services.persona.cron_ooda_closure import append_ooda_packet

TENANT = "tenant-a"
# Persona gate panels are served by the Management meetings center (decision 2026-11-26).
MGMT = "/bff/management/meetings"

EVIDENCE_PERSONA_PACKETS = (
    (
        "persona-2448c7053e33ea48da47",
        (
            "ooda-persona-f18d09ad03612a6c41df58704b3f85b64149e740c98e87ff36f7a5dc63ff7d32",
            "ooda-persona-2d3bba6f386a49e3124f36b0549a8b72d976b6d7938ae67d924040496de3453d",
        ),
    ),
    (
        "persona-ee7112a829d38b9135ac",
        (
            "ooda-persona-c4462c5671f9cb686d8ff95c9ef0486e65e548d72391ccf70b87d8e804abad2a",
            "ooda-persona-e1adeccdbe2914860351fb80a8d58996a45764606209af438051e8adb4397426",
        ),
    ),
    (
        "persona-6507750312870d03a241",
        (
            "ooda-persona-b6c33d8775a0b8a99a131ef6fb1f030936b0fc8e3036c74c865153779aac3ce2",
            "ooda-persona-f323181a0f972b0efcb692ea74ee6081aa4807e88d910e0644cf865e48b04b89",
        ),
    ),
)


TAGS = ["family:momentum", "decision:consult"]


@pytest.fixture
def seeded(stack):
    """Real memory writes tagged for this decision: one committee-shared, one private, one institutional."""
    from uuid import uuid4
    memory = stack[4]["memory.test"]
    common = {"source_event_type": "postmortem_published", "source_event_id": "case-file-view",
              "written_at": "2026-11-12T00:00:00Z", "write_authority": "incident-svc", "reuse_count": 0}
    rows = [("persona-entries", {**common, "memory_id": "pmem-" + str(uuid4()), "persona_id": "persona-a",
                                  "memory_type": "strategy_lesson", "relevance_scope": "persona_private",
                                  "content": {"summary": "momentum consult private lesson", "tags": TAGS}}),
            ("persona-entries", {**common, "memory_id": "pmem-" + str(uuid4()), "persona_id": "persona-a",
                                  "memory_type": "strategy_lesson", "relevance_scope": "persona_and_committee",
                                  "content": {"summary": "momentum consult shared lesson", "tags": TAGS}}),
            ("entries", {**common, "entry_id": "mem-" + str(uuid4()), "knowledge_type": "incident_lesson",
                         "content": {"headline": "momentum consult", "body": "institutional lesson", "tags": TAGS},
                         "scope": "system_wide", "contributing_persona_ids": ["persona-a"]})]
    for endpoint, payload in rows:
        r = memory.post("/api/memory/" + endpoint, headers=headers(), json=payload)
        assert r.status_code == 201, r.text
    return stack


def compose(persona_caller: str):
    token = headers()["Authorization"].removeprefix("Bearer ")
    subject = cf.Subject(decision_type="consult", persona_id="persona-a", tenant_id=TENANT,
                         strategy_family="momentum")
    caller = cf.Caller(actor_id="alice", actor_roles=("operator",), session_id="s-1", persona_id=persona_caller)
    return cf.compose_case_file(subject, caller, cf.Owners(memory=cf.OwnerEndpoint("http://memory.test", token)))


def items(case):
    return [i for g in case["groups"].values() for i in g["items"]]


def packet_with(case, persona_ids=("persona-a",), packet_id="cycle-1", tenant_id=TENANT,
                environment="paper", updated_at="2026-11-21T10:00:00Z", cron_run_at_ms=100, **cycle):
    return {"packet_id": packet_id, "loop_type": "paper_strategy", "status": "decided", "environment": environment,
            "tenant_id": tenant_id, "persona_ids": list(persona_ids),
            "created_at": updated_at, "updated_at": updated_at,
            "producer": {"cron_run_at_ms": cron_run_at_ms},
            "persona_cycle": {"phase": "terminal", "harness_version": 1,
                              "case_files": {case["case_file_id"]: case} if case else {},
                              **cycle}}


def _compose_packet_app(
    tmp_path: Path,
    monkeypatch,
    packets=(),
    *,
    personas=(),
    store_name="ooda_packets.json",
    ooda_port: OodaPacketsPort | None = None,
):
    for env_key in ("PANTHEON_OODA_DATA_DIR", "PANTHEON_CONTROL_PLANE_DATA_DIR"):
        monkeypatch.delenv(env_key, raising=False)
    store_path = tmp_path / store_name / "ooda_packets.json" if store_name.endswith("_dir") else tmp_path / store_name
    store_path.parent.mkdir(parents=True, exist_ok=True)
    for pkt in packets:
        append_ooda_packet(store_path, pkt)
    monkeypatch.setenv("PANTHEON_BFF_OODA_PACKET_STORE", str(store_path))

    deps = AppDependencies.create_default(
        command_store=CommandStore(str(tmp_path / f"commands-{uuid4()}.jsonl")),
        ooda_port=ooda_port,
    )
    if personas:
        persona_rows = [copy.deepcopy(p) for p in personas]
        deps.read_surface.persona_capital_runtime = create_in_memory_persona_capital_runtime_port(
            personas=persona_rows,
        )
        rks = DefaultResearchKnowledgeSourcePort()
        rks._has_injected_strategy_specs = True
        deps.read_surface.research_knowledge_source = rks
        deps.read_surface.operations_consultation = create_in_memory_operations_consultation_port()
        deps.read_surface.lifecycle_telemetry_governance = (
            create_in_memory_lifecycle_telemetry_governance_port()
        )
    service = PersonaService(
        write_owner=deps.persona_write_owner,
        read_store=deps.read_surface,
        ranking_write_owner=deps.ranking_write_owner,
        command_store=deps.command_store,
        provisioning_store=MemoryPersonaProvisioningStore(),
    )
    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(OwnerReadContextMiddleware)
    app.include_router(
        create_control_loops_router(
            read_surface=deps.read_surface,
            extract_identity=extract_identity,
            require_read_role=require_read_role,
            bff_error=bff_error,
        )
    )
    app.include_router(
        create_personas_router(
            service=service,
            extract_identity_fn=extract_identity,
        )
    )
    return TestClient(app, raise_server_exceptions=False), store_path, deps


def packet_client(packet, tmp_path: Path, monkeypatch, *, store_name: str | None = None):
    client, _, _ = _compose_packet_app(
        tmp_path,
        monkeypatch,
        packets=(packet,),
        store_name=store_name or f"packets-{uuid4()}.json",
    )
    return client


def test_packet_with_case_file_shows_items_and_citations(seeded, tmp_path, monkeypatch):
    case = compose("persona-a")
    cited = next(i for i in items(case) if i["kind"].startswith("memory_"))
    assert cited["retrieval_mode"]
    packet = packet_with(case, decisions=[
        {"kind": "no_action", "status": "no_action", "case_file_id": case["case_file_id"],
         "cited_case_file_item_ids": [cited["item_id"], "lessons:ghost"], "none_applicable_reason": None}],
        turn={"prompt": "PRIVATE_PROMPT"})
    r = packet_client(packet, tmp_path, monkeypatch).get("/bff/ooda/packets/cycle-1", headers=headers())
    assert r.status_code == 200, r.text
    view = r.json()["data"]["case_file_view"]
    assert view["status"] == "ok"
    got = {i["item_id"]: i for g in view["case_files"][0]["groups"].values() for i in g["items"]}
    assert got[cited["item_id"]]["excerpt"] == cited["excerpt"]
    assert got[cited["item_id"]]["source_id"] == cited["source_id"]
    assert got[cited["item_id"]]["retrieval_mode"] == cited["retrieval_mode"]
    assert view["decisions"][0]["cited_item_ids"] == [cited["item_id"]]
    assert view["decisions"][0]["unresolved_item_ids"] == ["lessons:ghost"]
    assert "case_files" not in r.json()["data"]["persona_cycle"]


def test_packet_without_case_file_fails_closed_with_reason(stack, tmp_path, monkeypatch):
    packet = packet_with(None, failure_reason="case_file_unavailable:owner_unconfigured")
    r = packet_client(packet, tmp_path, monkeypatch).get("/bff/ooda/packets/cycle-1", headers=headers())
    assert r.status_code == 200
    assert r.json()["data"]["case_file_view"] == {
        "status": "unavailable", "reason": "case_file_unavailable:owner_unconfigured", "case_file": None}


def test_packet_never_shows_another_personas_private_memory(seeded, tmp_path, monkeypatch):
    case = compose("persona-a")
    private = [i for i in items(case) if i.get("relevance_scope") == "persona_private"]
    assert private, "fixture must contain the persona's private memory"
    h = headers()
    own = packet_client(packet_with(case), tmp_path, monkeypatch)
    own_ids = {i["item_id"] for g in own.get("/bff/ooda/packets/cycle-1", headers=h).json()["data"][
        "case_file_view"]["case_files"][0]["groups"].values() for i in g["items"]}
    other = packet_client(packet_with(case, persona_ids=("persona-b",)), tmp_path, monkeypatch)
    view = other.get("/bff/ooda/packets/cycle-1", headers=h).json()["data"]["case_file_view"]
    other_ids = {i["item_id"] for g in view["case_files"][0]["groups"].values() for i in g["items"]}
    assert {p["item_id"] for p in private} <= own_ids
    assert not ({p["item_id"] for p in private} & other_ids)
    assert view["case_files"][0]["private_items_withheld"] == len(private)


def test_normal_composition_persona_summary_and_ooda_routes_resolve_same_owner_packets(
    seeded, tmp_path, monkeypatch
):
    """Prove the 11/21 Dev Root 44915049855 summary-to-detail flow through AppDependencies.create_default."""
    base_case = compose("persona-a")
    cited_item = next(i for i in items(base_case) if i["kind"].startswith("memory_"))
    personas = []
    packets = []
    for idx, (persona_id, packet_ids) in enumerate(EVIDENCE_PERSONA_PACKETS):
        personas.append(
            {
                "persona_id": persona_id,
                "tenant_id": TENANT,
                "name": f"Trading Persona {idx + 1}",
                "status": "active",
                "lifecycle_state": "paper_running",
                "owner_lifecycle_state": "paper_owner",
                "metadata": {"tenant_id": TENANT},
            }
        )
        for p_idx, packet_id in enumerate(packet_ids):
            persona_case = copy.deepcopy(base_case)
            persona_case["case_file_id"] = f"cf-{packet_id}"
            persona_case["subject"]["persona_id"] = persona_id
            packets.append(
                packet_with(
                    persona_case,
                    persona_ids=(persona_id,),
                    packet_id=packet_id,
                    updated_at=f"2026-11-21T10:0{p_idx}:00Z",
                    cron_run_at_ms=200 - p_idx,
                    decisions=[
                        {
                            "kind": "no_action",
                            "status": "no_action",
                            "case_file_id": persona_case["case_file_id"],
                            "cited_case_file_item_ids": [cited_item["item_id"]],
                            "none_applicable_reason": None,
                        }
                    ],
                )
            )
    # Add a foreign-tenant packet and a non-paper packet to verify tenant and paper/live boundaries.
    packets.append(
        packet_with(
            copy.deepcopy(base_case),
            persona_ids=(EVIDENCE_PERSONA_PACKETS[0][0],),
            packet_id="ooda-persona-foreign-tenant",
            tenant_id="tenant-other",
        )
    )
    packets.append(
        packet_with(
            copy.deepcopy(base_case),
            persona_ids=(EVIDENCE_PERSONA_PACKETS[0][0],),
            packet_id="ooda-persona-live-env",
            environment="live",
        )
    )

    client, store_path, _ = _compose_packet_app(
        tmp_path, monkeypatch, packets=packets, personas=personas
    )
    before_bytes = store_path.read_bytes()

    # 1. OODA list resolves the 6 tenant-scoped paper packets.
    listed = client.get("/bff/ooda/packets", headers=headers(TENANT))
    assert listed.status_code == 200, listed.text
    listed_body = listed.json()
    assert listed_body["meta"]["surfaces"]["ooda_packets"]["status"] == "ok"
    assert listed_body["meta"]["surfaces"]["ooda_packets"]["source"] == "store"
    expected_six = {pid for _, pids in EVIDENCE_PERSONA_PACKETS for pid in pids}
    assert {item["packet_id"] for item in listed_body["items"]} == expected_six

    # 2. Each Persona summary returns its paper packet IDs, and every displayed packet ID
    #    resolves to HTTP 200 with case_file_view on GET /bff/ooda/packets/{packet_id}.
    for persona_id, expected_pids in EVIDENCE_PERSONA_PACKETS:
        for route in (f"/bff/personas/{persona_id}", f"/api/v1/operator/persona-management/{persona_id}"):
            summary = client.get(route, headers=headers(TENANT))
            assert summary.status_code == 200, summary.text
            summary_body = summary.json()
            assert summary_body["meta"]["surfaces"]["persona_cycles"]["status"] == "ok"
            cycle_packets = summary_body["data"]["personaCycle"]["cycle"]["packets"]
            assert [p["packet_id"] for p in cycle_packets] == list(expected_pids)
            for pkt in cycle_packets:
                detail = client.get(f"/bff/ooda/packets/{pkt['packet_id']}", headers=headers(TENANT))
                assert detail.status_code == 200, detail.text
                detail_body = detail.json()
                assert detail_body["data"]["packet_id"] == pkt["packet_id"]
                assert detail_body["meta"]["surfaces"]["ooda_packet_detail"]["status"] == "ok"
                assert "case_files" not in detail_body["data"]["persona_cycle"]
                view = detail_body["data"]["case_file_view"]
                assert view["status"] == "ok"
                assert view["case_files"][0]["case_file_id"] == f"cf-{pkt['packet_id']}"
                assert view["decisions"][0]["cited_item_ids"] == [cited_item["item_id"]]

    # 3. Genuine missing packet and non-paper packet return 404 when the owner source exists.
    missing = client.get("/bff/ooda/packets/ooda-persona-does-not-exist", headers=headers(TENANT))
    assert missing.status_code == 404, missing.text
    assert missing.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    live_pkt = client.get("/bff/ooda/packets/ooda-persona-live-env", headers=headers(TENANT))
    assert live_pkt.status_code == 404, live_pkt.text

    # 4. Another tenant cannot read tenant-a personas or OODA packets, even with a spoofed header.
    foreign_headers = {**headers("tenant-other"), "X-Tenant-Id": TENANT}
    foreign_list = client.get("/bff/ooda/packets", headers=foreign_headers)
    assert foreign_list.status_code == 200
    assert foreign_list.json()["items"] == []
    first_pid = EVIDENCE_PERSONA_PACKETS[0][1][0]
    foreign_detail = client.get(f"/bff/ooda/packets/{first_pid}", headers=foreign_headers)
    assert foreign_detail.status_code == 404
    assert "case_file_view" not in foreign_detail.text
    assert store_path.read_bytes() == before_bytes


@pytest.mark.parametrize("contents", [None, "{corrupt-json"])
def test_absent_or_unreadable_owner_store_reports_unavailable_across_persona_and_ooda(
    seeded, tmp_path, monkeypatch, contents
):
    persona_id, (packet_id, _) = EVIDENCE_PERSONA_PACKETS[0]
    persona = {
        "persona_id": persona_id,
        "tenant_id": TENANT,
        "name": "Trading Persona 1",
        "status": "active",
        "lifecycle_state": "paper_running",
        "owner_lifecycle_state": "paper_owner",
        "metadata": {"tenant_id": TENANT},
    }
    client, store_path, _ = _compose_packet_app(
        tmp_path,
        monkeypatch,
        packets=(packet_with(compose("persona-a"), persona_ids=(persona_id,), packet_id=packet_id),),
        personas=(persona,),
        store_name=f"corrupt-or-missing-{uuid4()}.json",
    )
    if contents is None:
        store_path.unlink()
    else:
        store_path.write_text(contents, encoding="utf-8")

    summary = client.get(f"/bff/personas/{persona_id}", headers=headers(TENANT))
    assert summary.status_code == 200
    assert summary.json()["data"]["personaCycle"]["cycle"] is None
    assert summary.json()["meta"]["surfaces"]["persona_cycles"]["status"] == "unavailable"
    assert summary.json()["meta"]["surfaces"]["autonomy_cycles"]["status"] == "unavailable"

    listed = client.get("/bff/ooda/packets", headers=headers(TENANT))
    assert listed.status_code == 200
    assert listed.json()["items"] == []
    assert listed.json()["meta"]["surfaces"]["ooda_packets"]["status"] == "unavailable"

    detail = client.get(f"/bff/ooda/packets/{packet_id}", headers=headers(TENANT))
    assert detail.status_code == 200
    assert detail.json()["data"]["status"] == "degraded"
    assert detail.json()["meta"]["surfaces"]["ooda_packet_detail"]["status"] == "unavailable"


def test_injected_ooda_port_precedence_in_normal_composition(seeded, tmp_path, monkeypatch):
    persona_id = "persona-a"
    case = compose(persona_id)
    injected_packet = packet_with(case, persona_ids=(persona_id,), packet_id="ooda-injected-packet")
    injected_port = OodaPacketsPort(records_provider=lambda: [copy.deepcopy(injected_packet)])
    client, _, _ = _compose_packet_app(
        tmp_path,
        monkeypatch,
        packets=(packet_with(case, persona_ids=(persona_id,), packet_id="ooda-disk-packet"),),
        personas=(
            {
                "persona_id": persona_id,
                "tenant_id": TENANT,
                "name": "Persona A",
                "status": "active",
                "lifecycle_state": "paper_running",
                "owner_lifecycle_state": "paper_owner",
                "metadata": {"tenant_id": TENANT},
            },
        ),
        ooda_port=injected_port,
    )
    summary = client.get(f"/bff/personas/{persona_id}", headers=headers(TENANT)).json()
    assert [p["packet_id"] for p in summary["data"]["personaCycle"]["cycle"]["packets"]] == [
        "ooda-injected-packet"
    ]
    detail = client.get("/bff/ooda/packets/ooda-injected-packet", headers=headers(TENANT))
    assert detail.status_code == 200
    assert detail.json()["data"]["case_file_view"]["status"] == "ok"
    assert client.get("/bff/ooda/packets/ooda-disk-packet", headers=headers(TENANT)).status_code == 404


def record_panel(store, case, *, claims, rejected=None):
    actor = cm.ActorRef(actor_type="persona", actor_id="persona-a")
    base = {"case_file_id": case["case_file_id"], "digest": case["digest"]}
    events = [
        ("panel_case_file_attached", cm.ActorRef(actor_type="service", actor_id="consult"),
         {**base, "case_file": case}),
        ("persona_contribution", actor, {**base, "claims": claims, "recommendation": "approve",
                                         "role": "primary_reviewer"}),
    ]
    if rejected:
        events.append(("panel_contribution_rejected", cm.ActorRef(actor_type="service", actor_id="consult"),
                       {**base, **rejected}))
    store.put_transcript(cm.ConsultTranscript(
        transcript_id="transcript-panel-a", session_id="panel-a", request_id="panel-a",
        events=[cm.TranscriptEvent(event_id=f"e{n}", session_id="panel-a", sequence_no=n, event_type=t,
                                   actor=a, content=c) for n, (t, a, c) in enumerate(events, 1)]))


def test_panel_and_memo_show_case_file_citations_and_rejections(seeded):
    client, _, _, _, _, store = seeded
    case = compose("")  # service caller: shared memory only
    assert not [i for i in items(case) if i.get("relevance_scope") == "persona_private"]
    cited = items(case)[0]["item_id"]
    record_panel(store, case, claims=[{"claim": "grounded", "evidence_refs": [cited]},
                                      {"claim": "stray", "evidence_refs": ["lessons:ghost"]}],
                 rejected={"persona_id": "persona-b", "contribution_id": "c-2", "reason": "claim_uncited"})
    calls_before = len(seeded[1])
    panel = client.get(MGMT + "/panel-a", headers=headers())
    assert panel.status_code == 200, panel.text
    data = panel.json()["data"]
    assert data["session_class"] == "gate_panel"
    assert data["memo"]["memo_id"] == "memo-panel-a"
    assert client.get(PANEL + "/panel-a", headers=headers()).status_code == 404
    for view in (data["case_file_view"],):
        assert view["status"] == "ok"
        assert view["case_file"]["case_file_id"] == case["case_file_id"]
        got = {i["item_id"]: i for g in view["case_file"]["groups"].values() for i in g["items"]}
        assert got[cited]["excerpt"] and got[cited]["retrieval_mode"] and got[cited]["source_id"]
        claims = view["contributions"][0]["claims"]
        assert claims[0]["cited_item_ids"] == [cited]
        assert claims[1]["cited_item_ids"] == [] and claims[1]["unresolved_item_ids"] == ["lessons:ghost"]
        assert view["rejected_contributions"] == [{"persona_id": "persona-b", "contribution_id": "c-2",
                                                   "reason": "claim_uncited", "cited": False}]
    assert all(m == "GET" for m, *_ in seeded[1][calls_before:])


def test_panel_without_case_file_and_foreign_tenant_case_file(stack):
    client, _, _, _, _, store = stack
    body = client.get(MGMT + "/panel-a", headers=headers()).json()["data"]
    assert body["case_file_view"]["reason"] == "no_case_file_recorded"
    assert body["case_file_view"]["case_file"] is None
    foreign = copy.deepcopy(compose(""))
    foreign["subject"]["tenant_id"] = "tenant-other"
    record_panel(store, foreign, claims=[])
    view = client.get(MGMT + "/panel-a", headers=headers()).json()["data"]["case_file_view"]
    assert view == {"status": "unavailable", "reason": "case_file_invalid", "case_file": None}


def test_panel_private_item_is_withheld(seeded):
    client, _, _, _, _, store = seeded
    case = compose("persona-a")  # includes persona-a private memory: must never ship in a panel view
    private = {i["item_id"] for i in items(case) if i.get("relevance_scope") == "persona_private"}
    assert private
    record_panel(store, case, claims=[])
    view = client.get(MGMT + "/panel-a", headers=headers()).json()["data"]["case_file_view"]
    shown = {i["item_id"] for g in view["case_file"]["groups"].values() for i in g["items"]}
    assert not (shown & private)


def test_consultation_outage_is_recorded_not_guessed(stack):
    client, _, control, *_ = stack
    resp = client.get(MGMT + "/panel-a", headers=headers())
    assert resp.status_code == 200
    control["response"][("consultation.test", "/api/consult/requests/panel-a/transcript")] = {"request_id": "x"}
    view = client.get(MGMT + "/panel-a", headers=headers()).json()["data"]["case_file_view"]
    assert view["reason"] == "invalid_transcript_response" and view["case_file"] is None


def record_meeting(
    store,
    *,
    meeting_id: str = "mtg-a",
    tenant_id: str = TENANT,
    case: dict | None = None,
    rounds: list[dict] | None = None,
    rejected_positions: list[dict] | None = None,
    convened_by: dict | None = None,
    participants: list[dict] | None = None,
):
    eff_participants = participants or [
        {"persona_id": "persona-a", "role": "chair", "origin": "institutional"},
        {"persona_id": "persona-b", "role": "advisor", "origin": "institutional"},
    ]
    eff_rounds = rounds if rounds is not None else []
    meeting_record = {
        "meeting_id": meeting_id,
        "tenant_id": tenant_id,
        "meeting_type": "MT-1",
        "meeting_code": "MT-1",
        "topic": "Weekly strategy pool review",
        "agenda": ["Weekly strategy pool review"],
        "status": "closed",
        "outcome": "proposals_issued",
        "chair_persona_id": "persona-a",
        # The Agora committee serves only the caller's own meetings (decision 2026-11-26).
        "convened_by": convened_by or {"kind": "agora_user", "id": "alice"},
        "participants": eff_participants,
        "round": len(eff_rounds),
        "rounds": eff_rounds,
        "rejected_positions": list(rejected_positions or []),
        "case_file_items": items(case) if isinstance(case, dict) and isinstance(case.get("groups"), dict) else [],
        **({"case_file": case} if case is not None else {}),
        "pre_read": [],
        "synthesis": {
            "summary": f"Synthesis for {meeting_id}",
            "outcome": "proposals_issued",
            "proposals": [],
            "dissent_memo_id": f"mem-dissent-{meeting_id}",
            "tally": {"mean_confidence": 0.82},
        },
        "writebacks": [{"persona_id": "persona-a", "entry_id": f"pmem-{meeting_id}"}],
        "usage": {"participants": len(eff_participants), "rounds": len(eff_rounds), "calls": 3},
        "created_at": "2026-11-24T10:00:00Z",
        "closed_at": "2026-11-24T10:05:00Z",
    }
    store.put_meeting(meeting_record)
    store.put_request(
        cm.ConsultRequest(
            request_id=meeting_id,
            tenant_id=tenant_id,
            request_type="persona_policy",
            requested_by=cm.ActorRef(actor_type="persona", actor_id="persona-a"),
            from_persona_id="persona-a",
            target_type="MT-1",
            target_id=meeting_id,
            consultation_type="persona_meeting",
            trace_id=f"trace-{meeting_id}",
            evidence_refs=[],
            status="published",
        )
    )
    for memo_id, memo_type, author_ref, summary in (
        (f"mem-summary-{meeting_id}", "committee_summary", "persona-a", f"Summary memo for {meeting_id}"),
        (f"mem-dissent-{meeting_id}", "dissent", "persona-b", f"Dissent memo for {meeting_id}"),
    ):
        store.put_memo(
            cm.ConsultMemo(
                memo_id=memo_id,
                request_id=meeting_id,
                memo_type=memo_type,
                author_type="persona",
                author_ref=author_ref,
                target_type="MT-1",
                target_id=meeting_id,
                summary=summary,
                recommendation="approve_with_conditions",
                trace_id=f"trace-{meeting_id}",
                status="published",
            )
        )
    return meeting_record


def test_deliberative_meeting_and_memo_show_case_file_citations_and_rejections_without_transcript_read(seeded):
    client, calls, _, _, _, store = seeded
    case = compose("")  # shared committee memory only
    cited = items(case)[0]["item_id"]
    record_meeting(
        store,
        meeting_id="mtg-a",
        case=case,
        rounds=[
            {
                "round": 1,
                "positions": [
                    {
                        "label": "chair_momentum",
                        "persona_id": "persona-a",
                        "role": "chair",
                        "style": "momentum",
                        "stance": "support",
                        "summary": "Grounded in shared case file evidence",
                        "confidence": 0.85,
                        "citations": [cited, "lessons:ghost"],
                        "changed": False,
                    }
                ],
            }
        ],
        rejected_positions=[
            {
                "round": 1,
                "persona_id": "persona-b",
                "role": "advisor",
                "reason": "claim_uncited",
                "citations": [],
            }
        ],
    )

    calls.clear()
    memos_resp = client.get(PANEL + "/mtg-a/memos", headers=headers())
    assert memos_resp.status_code == 200, memos_resp.text
    memo_calls = [(method, host, path) for method, host, path, *_ in calls]
    # Runtime budget: <= 1 GET /api/consult/meetings/{id} + 1 GET /api/consult/memos,
    # and 0 calls to /api/consult/requests/{id}/transcript or /api/consult/requests/{id}.
    assert memo_calls == [
        ("GET", "consultation.test", "/api/consult/meetings/mtg-a"),
        ("GET", "consultation.test", "/api/consult/memos"),
    ]

    meeting_resp = client.get("/bff/agora/committee/meetings/mtg-a", headers=headers())
    session_resp = client.get(PANEL + "/mtg-a", headers=headers())
    assert meeting_resp.status_code == session_resp.status_code == 200
    direct_view = CommitteeOwnerClient(TENANT, "alice", user_id="alice").case_file_view("mtg-a")

    memo_rows = memos_resp.json()["data"]
    assert len(memo_rows) == 2
    for view in (
        meeting_resp.json()["data"]["case_file_view"],
        session_resp.json()["data"]["case_file_view"],
        memo_rows[0]["case_file_view"],
        memo_rows[1]["case_file_view"],
        direct_view,
    ):
        assert view["status"] == "ok"
        assert view["reason"] is None
        assert view["case_file"]["case_file_id"] == case["case_file_id"]
        got = {i["item_id"]: i for g in view["case_file"]["groups"].values() for i in g["items"]}
        assert got[cited]["excerpt"] and got[cited]["retrieval_mode"] and got[cited]["source_id"]
        assert len(view["contributions"]) == 1
        contrib = view["contributions"][0]
        assert contrib["persona_id"] == "persona-a"
        assert contrib["event_id"] == "evt-mtg-a-r1-persona-a"
        assert contrib["recommendation"] == "support"
        assert contrib["role"] == "chair"
        assert contrib["claims"] == [
            {
                "claim": "Grounded in shared case file evidence",
                "cited_item_ids": [cited],
                "unresolved_item_ids": ["lessons:ghost"],
            }
        ]
        assert contrib["summary_cited_item_ids"] == [cited]
        assert contrib["summary_unresolved_item_ids"] == ["lessons:ghost"]
        assert view["rejected_contributions"] == [
            {
                "persona_id": "persona-b",
                "contribution_id": "evt-mtg-a-r1-persona-b-rejected",
                "reason": "claim_uncited",
                "cited": False,
            }
        ]


def test_deliberative_meeting_case_file_privacy_audience_and_missing_case_file_boundaries(seeded):
    client, calls, _, _, _, store = seeded

    # 1. Private items (persona_private and user_private) in a meeting case_file are withheld and counted.
    case_with_private = copy.deepcopy(compose("persona-a"))
    user_priv_item = {
        "item_id": "lessons:user-private-1",
        "kind": "memory_user_private",
        "source_owner": "memory",
        "source_id": "upmem-1",
        "excerpt": "USER_PRIVATE_SERVANT_SECRET_NEVER_LEAK",
        "retrieval_mode": "tag_match",
        "retrieval_score": 0.9,
        "memory_scope": "user_private",
    }
    case_with_private["groups"]["lessons"]["items"].append(user_priv_item)
    private_ids = {
        i["item_id"]
        for i in items(case_with_private)
        if i.get("relevance_scope") == "persona_private" or i.get("memory_scope") == "user_private"
    }
    assert len(private_ids) >= 2
    record_meeting(store, meeting_id="mtg-priv", case=case_with_private)

    for route in (
        "/bff/agora/committee/meetings/mtg-priv",
        PANEL + "/mtg-priv",
        PANEL + "/mtg-priv/memos",
    ):
        resp = client.get(route, headers=headers())
        assert resp.status_code == 200, resp.text
        assert "USER_PRIVATE_SERVANT_SECRET_NEVER_LEAK" not in resp.text
        assert "momentum consult private lesson" not in resp.text
        payload = resp.json()["data"]
        view = payload[0]["case_file_view"] if isinstance(payload, list) else payload["case_file_view"]
        shown_ids = {i["item_id"] for g in view["case_file"]["groups"].values() for i in g["items"]}
        assert not (shown_ids & private_ids)
        assert view["case_file"]["private_items_withheld"] == len(private_ids)
        if isinstance(payload, dict):
            assert "case_file" not in payload
            assert payload["private_items_withheld"] == len(private_ids)

    # 2. Historical or refused deliberative meetings with empty {} or absent case_file return no_case_file_recorded.
    record_meeting(store, meeting_id="mtg-0f7fa4993625ca47", case={})
    record_meeting(store, meeting_id="mtg-absent-case", case=None)
    for mid in ("mtg-0f7fa4993625ca47", "mtg-absent-case"):
        for route in (
            f"/bff/agora/committee/meetings/{mid}",
            f"{PANEL}/{mid}",
            f"{PANEL}/{mid}/memos",
        ):
            resp = client.get(route, headers=headers())
            assert resp.status_code == 200, resp.text
            payload = resp.json()["data"]
            view = payload[0]["case_file_view"] if isinstance(payload, list) else payload["case_file_view"]
            assert view == {
                "status": "unavailable",
                "reason": "no_case_file_recorded",
                "case_file": None,
            }

    # 3. Tenant mismatch and foreign agora_user_id private-servant meetings fail closed with 404 before memo reads.
    record_meeting(store, meeting_id="mtg-foreign-tenant", tenant_id="tenant-b", case=compose(""))
    record_meeting(
        store,
        meeting_id="mtg-bob-servant",
        tenant_id=TENANT,
        case=compose(""),
        convened_by={"kind": "agora_user", "id": "bob"},
        participants=[
            {"persona_id": "persona-a", "role": "chair", "origin": "institutional"},
            {
                "persona_id": "agora-servant-bob",
                "role": "servant",
                "origin": "private_servant",
                "agora_user_id": "bob",
            },
        ],
    )
    for forbidden_id in ("mtg-foreign-tenant", "mtg-bob-servant"):
        calls.clear()
        for route in (
            f"/bff/agora/committee/meetings/{forbidden_id}",
            f"{PANEL}/{forbidden_id}",
            f"{PANEL}/{forbidden_id}/memos",
        ):
            resp = client.get(route, headers=headers())
            assert resp.status_code == 404, (forbidden_id, route, resp.text)
            assert "case_file" not in resp.text
            assert f"Summary memo for {forbidden_id}" not in resp.text
        assert not any(path.startswith("/api/consult/memos") for _, _, path, *_ in calls)


# Original W48 tickets whose declined meeting_action reasons were missing from the
# tenant-dev case_file_view (BFF-MEETING-ACTION-DECISION-REASON-20261130).
W48_DECLINED = ("rt-action-2062525f1f69efb40a3dee02571203bc", "rt-action-ac71eba28b4007b1941a4c4adceab910")


def test_declined_meeting_action_decisions_publish_their_own_recorded_reason(seeded, tmp_path, monkeypatch):
    case = compose("persona-a")
    shared = [i for i in items(case) if i.get("relevance_scope") != "persona_private"]
    private = [i for i in items(case) if i.get("relevance_scope") == "persona_private"]
    assert len(shared) >= 2 and private
    first, second = shared[0]["item_id"], shared[1]["item_id"]
    reason_a = ("Declining: the ticket asks for a momentum re-baseline but the cited inputs only cover "
                "the 2026-W47 window; " + "inputs incomplete. " * 40).strip()
    reason_b = "Declining: baseline already reviewed in the prior cycle; no new evidence changes it."
    assert len(reason_a) > 500 and reason_a != reason_b

    def declined(tid, cited, reason):
        return {"kind": "meeting_action", "status": "declined", "reason": reason, "ticket_id": tid,
                "case_file_id": case["case_file_id"], "cited_case_file_item_ids": [cited],
                "none_applicable_reason": None}

    legacy = {k: v for k, v in declined("rt-action-legacy", first, "x").items() if k != "reason"}
    decisions = [
        declined(W48_DECLINED[0], first, reason_a),
        declined(W48_DECLINED[1], second, reason_b),
        # Non-meeting decision: its own reason/none_applicable_reason semantics are untouched.
        {"kind": "no_action", "status": "no_action", "reason": "NO_ACTION_PRIVATE_NOTE",
         "case_file_id": case["case_file_id"], "cited_case_file_item_ids": [],
         "none_applicable_reason": "no case-file item applies to a quiet day"},
        legacy,
        declined("rt-action-nontext", first, {"text": "not a string"}),
        declined("rt-action-blank", first, "   "),
        declined("rt-action-oversize", first, "y" * 4001),
        # Same status and same citation as the first decline: binding stays per-record.
        declined("rt-action-same-cite", first, "Separate record, separate reason."),
    ]
    packet = packet_with(case, decisions=decisions)
    h = headers()
    r = packet_client(packet, tmp_path, monkeypatch).get("/bff/ooda/packets/cycle-1", headers=h)
    assert r.status_code == 200, r.text
    got = r.json()["data"]["case_file_view"]["decisions"]
    assert [d["status"] for d in got] == [d["status"] for d in decisions]  # order preserved
    assert got[0]["reason"] == reason_a  # verbatim, not truncated
    assert got[0]["cited_item_ids"] == [first] and got[0]["unresolved_item_ids"] == []
    assert got[1]["reason"] == reason_b and got[1]["cited_item_ids"] == [second]
    assert "reason" not in got[2]
    assert got[2]["none_applicable_reason"] == "no case-file item applies to a quiet day"
    assert got[0]["none_applicable_reason"] is None and got[1]["none_applicable_reason"] is None
    assert [g["reason"] for g in got[3:7]] == [None, None, None, None]
    assert got[7]["reason"] == "Separate record, separate reason." and got[7]["cited_item_ids"] == [first]

    # Another persona's view: private memory still withheld, the authorized decision reasons still projected.
    other = packet_client(packet_with(case, persona_ids=("persona-b",), decisions=decisions), tmp_path, monkeypatch,
                          store_name=f"other-{uuid4()}.json")
    view = other.get("/bff/ooda/packets/cycle-1", headers=h).json()["data"]["case_file_view"]
    other_ids = {i["item_id"] for g in view["case_files"][0]["groups"].values() for i in g["items"]}
    assert not ({p["item_id"] for p in private} & other_ids)
    assert view["case_files"][0]["private_items_withheld"] == len(private)
    assert [d.get("reason") for d in view["decisions"][:2]] == [reason_a, reason_b]

    # Tenant boundary: a tenant-a caller cannot read a tenant-b packet at all, and the tenant-b
    # caller gets the existing fail-closed view for a case file composed under tenant-a.
    foreign = packet_client(packet_with(case, tenant_id="tenant-b", decisions=decisions), tmp_path, monkeypatch,
                            store_name=f"foreign-{uuid4()}.json")
    denied = foreign.get("/bff/ooda/packets/cycle-1", headers=h)
    assert denied.status_code == 404 and reason_b not in denied.text
    mismatched = foreign.get("/bff/ooda/packets/cycle-1", headers=headers("tenant-b"))
    assert mismatched.status_code == 200
    assert mismatched.json()["data"]["case_file_view"] == {
        "status": "unavailable", "reason": "case_file_invalid", "case_file": None}


# --- no_action citing meeting_action_result (BFF-MEETING-RESULT-DECISION-REASON-20261226)

def _rehashed_case(case: dict, extra_items_by_group: dict[str, list[dict]], *, facts_status: str = "ok") -> dict:
    updated = copy.deepcopy(case)
    for group_name, extra_items in extra_items_by_group.items():
        group = updated["groups"].setdefault(
            group_name,
            {"status": "ok", "reason": None, "items": [], "unavailable": [], "truncated": False},
        )
        group["items"].extend(copy.deepcopy(extra_items))
        if group_name == "facts":
            group["status"] = facts_status
        elif group.get("status") == "empty" and extra_items:
            group["status"] = "ok"
    body = {k: v for k, v in updated.items() if k not in {"digest", "case_file_id"}}
    digest = cf._digest(body)
    return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **body}


def _meeting_result_item(
    tid: str,
    *,
    persona_id: str = "persona-a",
    accepted: bool = False,
    review_status: str = "submitted",
    group: str = "facts",
    kind: str = "meeting_action_result",
    source_owner: str | None = "research-svc",
    source_id: str | None = None,
    excerpt: str | None = None,
    subject_ref: object = ...,
    meeting_type: object = "MT-1",
    extra: dict | None = None,
    subject_fields_extra: dict | None = None,
) -> dict:
    sid = tid if source_id is None else source_id
    sf = {
        "ticket_id": tid,
        "revision": 1,
        "state": review_status,
        "review_status": review_status,
        "accepted": accepted,
        "owner": persona_id,
        "assignee": persona_id,
        "assignee_kind": "persona",
        "awaiting_chair_review": bool(review_status == "submitted" and not accepted),
        "subject_ref": f"pool:{persona_id}" if subject_ref is ... else subject_ref,
        "meeting_type": meeting_type,
    }
    if subject_fields_extra:
        sf.update(subject_fields_extra)
    item = {
        "item_id": f"facts:meeting_action_result:{tid}",
        "group": group,
        "kind": kind,
        "source_owner": source_owner,
        "source_id": sid,
        "excerpt": (
            f"[{review_status}; persona:{persona_id}] research_note"
            if excerpt is None else excerpt
        ),
        "retrieval_score": None,
        "retrieval_mode": "owner_link",
        "subject_fields": sf,
    }
    if extra:
        item.update(extra)
    return item


def _bound_no_action(
    case: dict,
    cited_ids: list[str],
    reason: object = "NO_ACTION_REASON_DEFAULT",
    *,
    status: str = "no_action",
    scope: str = "cycle",
    digest_override: object = ...,
    omit_reason: bool = False,
    none_applicable_reason: str | None = None,
) -> dict:
    row: dict = {
        "kind": "no_action",
        "status": status,
        "case_file_id": case["case_file_id"],
        "case_file_digest": case["digest"] if digest_override is ... else digest_override,
        "case_file_scope": scope,
        "cited_case_file_item_ids": list(cited_ids),
        "none_applicable_reason": none_applicable_reason,
    }
    if not omit_reason:
        row["reason"] = reason
    return row


def test_no_action_citing_meeting_action_result_projects_bounded_reason(seeded, tmp_path, monkeypatch):
    base_case = compose("persona-a")
    shared = [i for i in items(base_case) if i.get("relevance_scope") != "persona_private"]
    assert len(shared) >= 2

    tid_q1 = "rt-action-978778a2e816de5292558b64c31fb79e"
    tid_q2 = "rt-action-c8c0934c075a98f5d94f4bf7f44faacd"
    tid_mt2 = "rt-action-ac71eba28b4007b1941a4c4adceab910"
    tid_hy = "rt-action-16f4b51de06f6629684a6ab4402dbc5a"
    tid_ac2 = "rt-action-2bebc64659c5aa1913b5e06bea047e92"
    tid_acc = "rt-action-accepted-0001"
    extra_evidence = [
        {
            "item_id": f"evidence:search_excerpt:extra-{idx}",
            "group": "evidence",
            "kind": "search_excerpt",
            "source_owner": "search",
            "source_id": f"extra-{idx}",
            "excerpt": f"Shared public market excerpt {idx}",
            "retrieval_mode": "hybrid",
            "retrieval_score": 0.6,
        }
        for idx in range(8)
    ]
    extra_facts = [
        _meeting_result_item(tid_q1, accepted=True, review_status="accepted"),
        _meeting_result_item(tid_q2, accepted=False, review_status="submitted"),
        _meeting_result_item(tid_mt2, accepted=False, review_status="submitted"),
        _meeting_result_item(tid_hy, accepted=False, review_status="submitted"),
        _meeting_result_item(tid_ac2, accepted=False, review_status="submitted"),
        _meeting_result_item(tid_acc, accepted=True, review_status="accepted"),
    ]
    case = _rehashed_case(base_case, {"facts": extra_facts, "evidence": extra_evidence})
    ev_ids = [e["item_id"] for e in extra_evidence]

    reason_dual = (
        "Reviewed both cited meeting_action_result records and all three supporting items; "
        + "holding current pool weights pending next review. " * 12
    ).strip()
    assert len(reason_dual) > 500
    reason_mt2 = "MT2 result is submitted and awaiting chair review; no action taken today."
    reason_accepted = "Accepted meeting result confirms existing exposure; keeping course."
    reason_same_a = "First decision citing MT2: waiting on chair agenda."
    reason_same_b = "Second decision citing MT2: liquidity check unchanged."
    reason_hy_secret = "HENGYUE_6108_PARTIAL_REASON_WITHHELD"
    reason_ac27_secret = "CHENGCHUAN_AC27_PARTIAL_REASON_WITHHELD"
    reason_exact_4000 = "z" * 4000
    reason_over_4001 = "OVER_4001_SECRET_" + ("x" * 3984)
    assert len(reason_over_4001) == 4001

    decisions = [
        # 0: Dual simultaneous citations (Qinghe 12/24 345d pattern: 5/5 resolved, 0 missing)
        _bound_no_action(case, [
            f"facts:meeting_action_result:{tid_q1}",
            f"facts:meeting_action_result:{tid_q2}",
            *ev_ids[:3],
        ], reason_dual),
        # 1: Pending chair review MT2 (Chengchuan 12/25 cdfc pattern: 9/9 resolved, 0 missing)
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_mt2}", *ev_ids[:8]], reason_mt2),
        # 2: Accepted meeting result
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], reason_accepted),
        # 3 & 4: Same citation, different reasons keep per-record binding and order
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_mt2}"], reason_same_a),
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_mt2}"], reason_same_b),
        # 5: Hengyue 12/23 6108 pattern (1 valid + 2 missing): conservatively withheld, unresolved preserved
        _bound_no_action(case, [
            f"facts:meeting_action_result:{tid_hy}",
            "facts:ghost-1",
            "lessons:ghost-2",
        ], reason_hy_secret),
        # 6: Chengchuan 12/24 ac27 pattern (2 valid + 1 missing): conservatively withheld, unresolved preserved
        _bound_no_action(case, [
            f"facts:meeting_action_result:{tid_ac2}",
            f"facts:meeting_action_result:{tid_mt2}",
            "facts:ghost-missing",
        ], reason_ac27_secret),
        # 7: Exact 4000-char bound projected verbatim
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], reason_exact_4000),
        # 8..15: Over-limit, missing, None, blank, and abnormal types -> reason=None
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], reason_over_4001),
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], omit_reason=True),
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], None),
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], "   \t  "),
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], {"text": "dict-reason"}),
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], ["list-reason"]),
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], 12345),
        _bound_no_action(case, [f"facts:meeting_action_result:{tid_acc}"], True),
    ]

    pkt = packet_with(
        case,
        decisions=decisions,
        case_file={"case_file_id": case["case_file_id"], "digest": case["digest"]},
    )
    pkt["decide"] = {"sponsor_persona_id": "persona-a"}
    client, store_path, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,))
    before_bytes = store_path.read_bytes()

    r = client.get("/bff/ooda/packets/cycle-1", headers=headers())
    assert r.status_code == 200, r.text
    assert store_path.read_bytes() == before_bytes
    view_payload = r.json()["data"]["case_file_view"]
    view_text = json.dumps(view_payload, ensure_ascii=False)
    for hidden in ("OVER_4001_SECRET_", reason_hy_secret, reason_ac27_secret):
        assert hidden not in view_text

    got = view_payload["decisions"]
    assert len(got) == len(decisions)
    assert [d["status"] for d in got] == ["no_action"] * len(decisions)
    assert got[0]["reason"] == reason_dual
    assert len(got[0]["cited_item_ids"]) == 5 and got[0]["unresolved_item_ids"] == []
    assert got[1]["reason"] == reason_mt2
    assert len(got[1]["cited_item_ids"]) == 9 and got[1]["unresolved_item_ids"] == []
    assert got[2]["reason"] == reason_accepted
    assert got[3]["reason"] == reason_same_a
    assert got[4]["reason"] == reason_same_b
    assert "reason" not in got[5]
    assert got[5]["cited_item_ids"] == [f"facts:meeting_action_result:{tid_hy}"]
    assert got[5]["unresolved_item_ids"] == ["facts:ghost-1", "lessons:ghost-2"]
    assert "reason" not in got[6]
    assert got[6]["cited_item_ids"] == [
        f"facts:meeting_action_result:{tid_ac2}",
        f"facts:meeting_action_result:{tid_mt2}",
    ]
    assert got[6]["unresolved_item_ids"] == ["facts:ghost-missing"]
    assert got[7]["reason"] == reason_exact_4000
    assert [got[i]["reason"] for i in range(8, 16)] == [None] * 8
    assert all(d["none_applicable_reason"] is None for d in got)


@pytest.mark.parametrize("state", ["submitted", "accepted"])
def test_no_action_reason_via_real_action_case_file_builder(stack, tmp_path, monkeypatch, state):
    from services.persona.persona_cycle_controller import _action_case_file

    def obs_row(n: int, row_state: str = "submitted") -> dict:
        tid = f"rt-action-{n}" + ("0" * 31)
        return {
            "ticket_id": tid,
            "state": row_state,
            "accepted": row_state == "accepted",
            "revision": 5 if row_state == "submitted" else 6,
            "owner": "persona-a",
            "assignee": "persona-a",
            "assignee_kind": "persona",
            "subject_ref": "pool:persona-a",
            "meeting_id": "mtg-day-1",
            "meeting_type": "MT-1",
            "acceptance_criterion": "Compare both periods",
            "deliverable": "Document both observations",
            "evidence_refs": [{
                "kind": "research_note",
                "artifact_id": f"note-{n}",
                "checksum": "d" * 64,
                "excerpt": "Owner submitted text",
            }],
        }

    built = _action_case_file(
        {"subject": {"tenant_id": TENANT, "persona_id": "persona-a", "decision_type": "research_demand"},
         "groups": {"facts": {"status": "ok", "items": []}},
         "budgets": {}},
        {"meeting_actions": {"verified_results": [obs_row(1, state), obs_row(2, "submitted")]}},
    )
    c1 = f"facts:meeting_action_result:{'rt-action-1' + ('0' * 31)}"
    c2 = f"facts:meeting_action_result:{'rt-action-2' + ('0' * 31)}"
    expected = ["本次不變。\n先等待新的比較結果。", "Evidence for different dates would be needed."]
    pkt = packet_with(built, decisions=[_bound_no_action(built, [c1, c2], r) for r in expected])
    client, store_path, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,))
    before = store_path.read_bytes()
    resp = client.get("/bff/ooda/packets/cycle-1", headers=headers())
    assert resp.status_code == 200, resp.text
    assert store_path.read_bytes() == before
    got = resp.json()["data"]["case_file_view"]["decisions"]
    assert [d.get("reason") for d in got] == expected
    assert all(d["cited_item_ids"] == [c1, c2] and d["unresolved_item_ids"] == [] for d in got)


@pytest.mark.parametrize("collision_mode", ["absent", "wrong_kind", "wrong_source_owner", "private"])
def test_no_action_reason_never_uses_cross_case_file_known_union_or_colliding_item_id(
    seeded, tmp_path, monkeypatch, collision_mode
):
    base_case = compose("persona-a")
    tid = "rt-action-shared-collision-01"
    item_id = f"facts:meeting_action_result:{tid}"
    valid_item = _meeting_result_item(tid, accepted=True, review_status="accepted")
    cf_b = _rehashed_case(base_case, {"facts": [valid_item]})

    if collision_mode == "absent":
        cf_a = _rehashed_case(base_case, {"evidence": [{
            "item_id": "evidence:search_excerpt:only-a",
            "group": "evidence",
            "kind": "search_excerpt",
            "source_owner": "search",
            "source_id": "only-a",
            "excerpt": "Only in case A",
            "retrieval_mode": "hybrid",
            "retrieval_score": 0.5,
        }]})
    elif collision_mode == "wrong_kind":
        cf_a = _rehashed_case(base_case, {"facts": [
            _meeting_result_item(tid, kind="meeting_action_ticket"),
        ]})
    elif collision_mode == "wrong_source_owner":
        cf_a = _rehashed_case(base_case, {"facts": [
            _meeting_result_item(tid, source_owner="memory"),
        ]})
    else:
        cf_a = _rehashed_case(base_case, {"facts": [
            _meeting_result_item(tid, extra={"relevance_scope": "persona_private"}),
        ]})

    assert cf_a["case_file_id"] != cf_b["case_file_id"]
    only_in_a = "evidence:search_excerpt:only-a"
    cf_b_plus = _rehashed_case(base_case, {"facts": [valid_item]})
    if collision_mode == "absent":
        cf_a_for_mix = cf_a
        mixed_other_id = only_in_a
    else:
        tid_other = "rt-action-only-in-a-99"
        mixed_other_id = f"facts:meeting_action_result:{tid_other}"
        cf_a_for_mix = _rehashed_case(cf_a, {"facts": [_meeting_result_item(tid_other)]})

    secret_a = f"CROSS_CASE_SECRET_{collision_mode}"
    secret_mix = f"MIXED_CASE_SECRET_{collision_mode}"
    reason_b = f"AUTHORIZED_CASE_B_REASON_{collision_mode}"
    pkt = {
        "packet_id": "cycle-cross",
        "loop_type": "paper_strategy",
        "status": "decided",
        "environment": "paper",
        "tenant_id": TENANT,
        "persona_ids": ["persona-a"],
        "created_at": "2026-12-25T10:00:00Z",
        "updated_at": "2026-12-25T10:00:00Z",
        "producer": {"cron_run_at_ms": 100},
        "decide": {"sponsor_persona_id": "persona-a"},
        "persona_cycle": {
            "phase": "terminal",
            "harness_version": 1,
            "case_files": {
                cf_a_for_mix["case_file_id"]: cf_a_for_mix,
                cf_b_plus["case_file_id"]: cf_b_plus,
            },
            "decisions": [
                _bound_no_action(cf_a_for_mix, [item_id], secret_a),
                _bound_no_action(cf_b_plus, [item_id], reason_b),
                _bound_no_action(cf_b_plus, [item_id, mixed_other_id], secret_mix),
            ],
        },
    }
    client, store_path, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,))
    before_bytes = store_path.read_bytes()
    r = client.get("/bff/ooda/packets/cycle-cross", headers=headers())
    assert r.status_code == 200, r.text
    assert store_path.read_bytes() == before_bytes
    view_payload = r.json()["data"]["case_file_view"]
    view_text = json.dumps(view_payload, ensure_ascii=False)
    assert secret_a not in view_text
    assert secret_mix not in view_text

    got = view_payload["decisions"]
    assert item_id in got[0]["cited_item_ids"]  # cross-case known union preserved for citation list
    assert "reason" not in got[0]  # NEVER authorized by another case file
    assert got[1]["reason"] == reason_b
    assert got[2]["cited_item_ids"] == [item_id, mixed_other_id]
    assert "reason" not in got[2]  # mixed citation across two case files conservatively withheld


def test_no_action_reason_negative_security_and_integrity_boundaries(seeded, tmp_path, monkeypatch):
    base_case = compose("persona-a")
    shared = [i for i in items(base_case) if i.get("relevance_scope") != "persona_private"]
    private = [i for i in items(base_case) if i.get("relevance_scope") == "persona_private"]
    assert shared and private
    private_id = private[0]["item_id"]

    tid_ok = "rt-action-valid-001"
    tid_ticket = "rt-action-ticket-001"
    tid_mem = "rt-action-mem-owner-001"
    tid_cons = "rt-action-cons-owner-001"
    tid_none_owner = "rt-action-none-owner-001"
    tid_wrong_group = "rt-action-wrong-group-001"
    tid_bad_sid = "rt-action-bad-sid-001"
    tid_bad_sf_tid = "rt-action-bad-sftid-001"
    tid_blank_exc = "rt-action-blank-excerpt-001"
    tid_dup = "rt-action-dup-001"
    tid_priv_persona = "rt-action-priv-persona-001"
    tid_priv_user = "rt-action-priv-user-001"
    tid_foreign_item = "rt-action-foreign-item-001"
    tid_foreign_sf = "rt-action-foreign-sf-001"

    case = _rehashed_case(base_case, {
        "facts": [
            _meeting_result_item(tid_ok),
            {
                **_meeting_result_item(tid_ticket, kind="meeting_action_ticket"),
                "item_id": f"facts:meeting_action_ticket:{tid_ticket}",
            },
            _meeting_result_item(tid_mem, source_owner="memory"),
            _meeting_result_item(tid_cons, source_owner="consultation"),
            _meeting_result_item(tid_none_owner, source_owner=None),
            _meeting_result_item(tid_bad_sid, source_id="rt-action-different"),
            _meeting_result_item(tid_bad_sf_tid, subject_fields_extra={"ticket_id": "rt-action-other"}),
            _meeting_result_item(tid_blank_exc, excerpt="   "),
            _meeting_result_item(tid_dup),
            _meeting_result_item(tid_dup),
            _meeting_result_item(tid_priv_persona, extra={"relevance_scope": "persona_private"}),
            _meeting_result_item(tid_priv_user, extra={"memory_scope": "user_private"}),
            _meeting_result_item(tid_foreign_item, extra={"tenant_id": "tenant-other"}),
            _meeting_result_item(tid_foreign_sf, subject_fields_extra={"tenant_id": "tenant-other"}),
        ],
        "lessons": [
            _meeting_result_item(tid_wrong_group, group="lessons"),
        ],
    })

    cases_to_check = [
        ("NO_ACTION_PRIVATE_NOTE", _bound_no_action(
            case, [], "NO_ACTION_PRIVATE_NOTE", none_applicable_reason="quiet day")),
        ("SECRET_MEMORY_ONLY", _bound_no_action(case, [shared[0]["item_id"]], "SECRET_MEMORY_ONLY")),
        ("SECRET_SIMILAR_TICKET", _bound_no_action(
            case, [f"facts:meeting_action_ticket:{tid_ticket}"], "SECRET_SIMILAR_TICKET")),
        ("SECRET_UNRESOLVED_PREFIX", _bound_no_action(
            case, ["facts:meeting_action_result:rt-action-ghost"], "SECRET_UNRESOLVED_PREFIX")),
        ("SECRET_OWNER_MEMORY", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_mem}"], "SECRET_OWNER_MEMORY")),
        ("SECRET_OWNER_CONSULT", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_cons}"], "SECRET_OWNER_CONSULT")),
        ("SECRET_OWNER_NONE", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_none_owner}"], "SECRET_OWNER_NONE")),
        ("SECRET_WRONG_GROUP", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_wrong_group}"], "SECRET_WRONG_GROUP")),
        ("SECRET_BAD_SOURCE_ID", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_bad_sid}"], "SECRET_BAD_SOURCE_ID")),
        ("SECRET_BAD_SF_TICKET_ID", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_bad_sf_tid}"], "SECRET_BAD_SF_TICKET_ID")),
        ("SECRET_BLANK_EXCERPT", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_blank_exc}"], "SECRET_BLANK_EXCERPT")),
        ("SECRET_DUPLICATE_ITEM", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_dup}"], "SECRET_DUPLICATE_ITEM")),
        ("SECRET_PRIV_RESULT_PERSONA", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_priv_persona}"], "SECRET_PRIV_RESULT_PERSONA")),
        ("SECRET_PRIV_RESULT_USER", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_priv_user}"], "SECRET_PRIV_RESULT_USER")),
        ("SECRET_CITES_PRIVATE_MEM", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}", private_id], "SECRET_CITES_PRIVATE_MEM")),
        ("SECRET_FOREIGN_ITEM_TENANT", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_foreign_item}"], "SECRET_FOREIGN_ITEM_TENANT")),
        ("SECRET_FOREIGN_SF_TENANT", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_foreign_sf}"], "SECRET_FOREIGN_SF_TENANT")),
        ("SECRET_MISSING_DIGEST", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_MISSING_DIGEST", digest_override=None)),
        ("SECRET_WRONG_DIGEST", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_WRONG_DIGEST", digest_override="0" * 64)),
        ("SECRET_BAD_STATUS", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_BAD_STATUS", status="staged")),
        ("SECRET_MIXED_INVALID_FALSE", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}", False], "SECRET_MIXED_INVALID_FALSE")),
        ("SECRET_MIXED_INVALID_NONE", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}", None], "SECRET_MIXED_INVALID_NONE")),
        ("SECRET_MIXED_INVALID_INT", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}", 123], "SECRET_MIXED_INVALID_INT")),
        ("SECRET_MIXED_PARTIAL", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}", "facts:ghost-1"], "SECRET_MIXED_PARTIAL")),
        ("SECRET_MIXED_SPOOFED", _bound_no_action(
            case, [f"facts:meeting_action_result:{tid_ok}", f"facts:meeting_action_result:{tid_mem}"],
            "SECRET_MIXED_SPOOFED")),
    ]
    main_pkt = packet_with(
        case,
        decisions=[d for _, d in cases_to_check],
        case_file={"case_file_id": case["case_file_id"], "digest": case["digest"]},
    )
    main_pkt["decide"] = {"sponsor_persona_id": "persona-a"}

    # Tampered raw case file (injected item without matching SHA-256 digest)
    tampered_case = copy.deepcopy(base_case)
    tampered_case["groups"]["facts"]["items"].append(_meeting_result_item(tid_ok))
    tampered_case["groups"]["facts"]["status"] = "ok"
    tampered_pkt = packet_with(
        tampered_case,
        packet_id="cycle-tampered",
        decisions=[_bound_no_action(tampered_case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_TAMPERED")],
    )
    tampered_pkt["decide"] = {"sponsor_persona_id": "persona-a"}

    # Mismatched cycle.case_file header
    header_mismatch_pkt = packet_with(
        case,
        packet_id="cycle-header-mismatch",
        case_file={"case_file_id": "casefile-other", "digest": "f" * 64},
        decisions=[_bound_no_action(case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_HEADER_MISMATCH")],
    )
    header_mismatch_pkt["decide"] = {"sponsor_persona_id": "persona-a"}

    # cycle.failure_reason set
    failed_cycle_pkt = packet_with(
        case,
        packet_id="cycle-failed",
        failure_reason="broker_timeout",
        decisions=[_bound_no_action(case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_FAILED_CYCLE")],
    )
    failed_cycle_pkt["decide"] = {"sponsor_persona_id": "persona-a"}

    # Non-owner persona, multi-persona, and mismatched sponsor_persona_id
    other_persona_pkt = packet_with(
        case,
        persona_ids=("persona-b",),
        packet_id="cycle-other-persona",
        decisions=[_bound_no_action(case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_OTHER_PERSONA")],
    )
    multi_persona_pkt = packet_with(
        case,
        persona_ids=("persona-a", "persona-b"),
        packet_id="cycle-multi-persona",
        decisions=[_bound_no_action(case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_MULTI_PERSONA")],
    )
    bad_sponsor_pkt = packet_with(
        case,
        packet_id="cycle-bad-sponsor",
        decisions=[_bound_no_action(case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_BAD_SPONSOR")],
    )
    bad_sponsor_pkt["decide"] = {"sponsor_persona_id": "persona-b"}

    # Tenant boundaries
    foreign_pkt = packet_with(
        case,
        tenant_id="tenant-b",
        packet_id="cycle-foreign-tenant",
        decisions=[_bound_no_action(case, [f"facts:meeting_action_result:{tid_ok}"], "SECRET_FOREIGN_TENANT")],
    )

    client, store_path, _ = _compose_packet_app(
        tmp_path,
        monkeypatch,
        packets=(
            main_pkt,
            tampered_pkt,
            header_mismatch_pkt,
            failed_cycle_pkt,
            other_persona_pkt,
            multi_persona_pkt,
            bad_sponsor_pkt,
            foreign_pkt,
        ),
    )
    before_bytes = store_path.read_bytes()

    r = client.get("/bff/ooda/packets/cycle-1", headers=headers())
    assert r.status_code == 200, r.text
    view_payload = r.json()["data"]["case_file_view"]
    view_text = json.dumps(view_payload, ensure_ascii=False)
    got = view_payload["decisions"]
    for idx, (secret, _) in enumerate(cases_to_check):
        assert "reason" not in got[idx], (idx, secret, got[idx])
        assert secret not in view_text
    assert got[0]["none_applicable_reason"] == "quiet day"
    assert got[3]["unresolved_item_ids"] == ["facts:meeting_action_result:rt-action-ghost"]

    for pid, secret in (
        ("cycle-tampered", "SECRET_TAMPERED"),
        ("cycle-header-mismatch", "SECRET_HEADER_MISMATCH"),
        ("cycle-failed", "SECRET_FAILED_CYCLE"),
        ("cycle-other-persona", "SECRET_OTHER_PERSONA"),
        ("cycle-multi-persona", "SECRET_MULTI_PERSONA"),
        ("cycle-bad-sponsor", "SECRET_BAD_SPONSOR"),
    ):
        resp = client.get(f"/bff/ooda/packets/{pid}", headers=headers())
        assert resp.status_code == 200, (pid, resp.text)
        pid_view = resp.json()["data"]["case_file_view"]
        assert secret not in json.dumps(pid_view, ensure_ascii=False)
        assert "reason" not in pid_view["decisions"][0], pid

    denied = client.get("/bff/ooda/packets/cycle-foreign-tenant", headers=headers())
    assert denied.status_code == 404 and "SECRET_FOREIGN_TENANT" not in denied.text
    mismatched = client.get("/bff/ooda/packets/cycle-foreign-tenant", headers=headers("tenant-b"))
    mismatched_view = mismatched.json()["data"]["case_file_view"]
    assert mismatched.status_code == 200 and "SECRET_FOREIGN_TENANT" not in json.dumps(mismatched_view, ensure_ascii=False)
    assert mismatched_view == {
        "status": "unavailable", "reason": "case_file_invalid", "case_file": None}
    assert store_path.read_bytes() == before_bytes


def test_no_action_reason_subject_ref_attribution_and_peer_rules(seeded, tmp_path, monkeypatch):
    from services.control_plane.bff.agora.committee.owner import project_packet
    from services.persona.persona_cycle_controller import _action_case_file

    def obs_row(
        n: int,
        *,
        owner: str = "persona-a",
        subject_ref: object = None,
        meeting_type: object = "MT-1",
        assignee_kind: str = "persona",
        state: str = "submitted",
    ) -> dict:
        tid = f"rt-action-{n}" + ("0" * 31)
        return {
            "ticket_id": tid,
            "state": state,
            "accepted": state == "accepted",
            "revision": 5 if state == "submitted" else 6,
            "owner": owner,
            "assignee": owner,
            "assignee_kind": assignee_kind,
            "subject_ref": f"pool:{owner}" if subject_ref is None else subject_ref,
            "meeting_id": f"mtg-day-{n}",
            "meeting_type": meeting_type,
            "acceptance_criterion": "Compare both periods",
            "deliverable": "Document both observations",
            "evidence_refs": [{
                "kind": "research_note",
                "artifact_id": f"note-{n}",
                "checksum": "d" * 64,
                "excerpt": "Owner submitted text",
            }],
        }

    def key(n: int) -> str:
        return f"facts:meeting_action_result:{'rt-action-' + str(n) + ('0' * 31)}"

    def build_case(rows: list[dict]) -> dict:
        return _action_case_file(
            {"subject": {"tenant_id": TENANT, "persona_id": "persona-a", "decision_type": "research_demand"},
             "groups": {"facts": {"status": "ok", "items": []}},
             "budgets": {}},
            {"meeting_actions": {"verified_results": rows}},
        )

    # Foreign pool:persona-b item rejected alone and in mixed refs; status & citations preserved.
    foreign_case = build_case([obs_row(1, owner="persona-a"), obs_row(2, owner="persona-b")])
    foreign_decisions = [
        _bound_no_action(foreign_case, [key(2)], "SECRET_FOREIGN_POOL_SINGLE"),
        _bound_no_action(foreign_case, [key(1), key(2)], "SECRET_FOREIGN_POOL_MIXED"),
        _bound_no_action(foreign_case, [key(1)], "OWN_ITEM_OK"),
    ]
    got_foreign = project_packet(packet_with(foreign_case, decisions=foreign_decisions))["decisions"]
    assert "reason" not in got_foreign[0] and got_foreign[0]["cited_item_ids"] == [key(2)]
    assert got_foreign[0]["status"] == "no_action"
    assert "reason" not in got_foreign[1] and got_foreign[1]["cited_item_ids"] == [key(1), key(2)]
    assert got_foreign[1]["status"] == "no_action"
    assert got_foreign[2]["reason"] == "OWN_ITEM_OK"

    # Same-pool peer (owner=persona-b, subject_ref=pool:persona-a, meeting_type=MT-1) stays allowed.
    peer_case = build_case([
        obs_row(1, owner="persona-a"),
        obs_row(2, owner="persona-b", subject_ref="pool:persona-a", meeting_type="MT-1"),
    ])
    peer_decisions = [
        _bound_no_action(peer_case, [key(2)], "PEER_POOL_SINGLE_OK"),
        _bound_no_action(peer_case, [key(1), key(2)], "PEER_POOL_MIXED_OK"),
    ]
    got_peer = project_packet(packet_with(peer_case, decisions=peer_decisions))["decisions"]
    assert [d.get("reason") for d in got_peer] == ["PEER_POOL_SINGLE_OK", "PEER_POOL_MIXED_OK"]

    # Personal scope and malformed subject_ref/meeting_type/subject_fields boundaries.
    base_case = compose("persona-a")
    t_self_mt2 = "rt-action-self-mt2-01"
    t_human_mt2 = "rt-action-human-mt2-01"
    t_peer_personal = "rt-action-peer-personal-01"
    t_foreign_personal = "rt-action-foreign-personal-01"
    t_pool_mt2 = "rt-action-pool-mt2-01"
    t_bad_sref_list = "rt-action-bad-sref-list-01"
    t_bad_sref_empty = "rt-action-bad-sref-empty-01"
    t_bad_sref_none = "rt-action-bad-sref-none-01"
    t_bad_mtype_list = "rt-action-bad-mtype-list-01"
    t_bad_sf_list = "rt-action-bad-sf-list-01"
    extra_items = [
        _meeting_result_item(t_self_mt2, subject_ref="persona:persona-a", meeting_type="MT-2",
                             subject_fields_extra={"owner": "persona-a", "assignee_kind": "persona"}),
        _meeting_result_item(t_human_mt2, accepted=True, review_status="accepted",
                             subject_ref="persona:persona-a", meeting_type="MT-2",
                             subject_fields_extra={
                                 "owner": "operator-1",
                                 "assignee": "operator-1",
                                 "assignee_kind": "human",
                                 "review_decision": {
                                     "decision": "accept",
                                     "reviewed_by": "consultation-svc",
                                     "reason": "Signed report checked",
                                     "review_source": "mtg-next-mt2",
                                 },
                             }),
        _meeting_result_item(t_peer_personal, subject_ref="persona:persona-a", meeting_type="MT-2",
                             subject_fields_extra={"owner": "persona-b", "assignee_kind": "persona"}),
        _meeting_result_item(t_foreign_personal, subject_ref="persona:persona-b", meeting_type="MT-2",
                             subject_fields_extra={"owner": "persona-b", "assignee_kind": "persona"}),
        _meeting_result_item(t_pool_mt2, subject_ref="pool:persona-a", meeting_type="MT-2",
                             subject_fields_extra={"owner": "persona-a", "assignee_kind": "persona"}),
        _meeting_result_item(t_bad_sref_list, subject_ref=["pool:persona-a"]),
        _meeting_result_item(t_bad_sref_empty, subject_ref=""),
        _meeting_result_item(t_bad_sref_none, subject_ref=None),
        _meeting_result_item(t_bad_mtype_list, subject_ref="pool:persona-a", meeting_type=["MT-1"]),
        {**_meeting_result_item(t_bad_sf_list), "subject_fields": ["not-a-mapping"]},
    ]
    edge_case = _rehashed_case(base_case, {"facts": extra_items})
    edge_decisions = [
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_self_mt2}"], "SELF_MT2_OK"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_human_mt2}"], "HUMAN_MT2_OK"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_peer_personal}"], "SECRET_PEER_PERSONAL"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_foreign_personal}"], "SECRET_FOREIGN_PERSONAL"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_pool_mt2}"], "SECRET_POOL_MT2"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_bad_sref_list}"], "SECRET_BAD_SREF_LIST"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_bad_sref_empty}"], "SECRET_BAD_SREF_EMPTY"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_bad_sref_none}"], "SECRET_BAD_SREF_NONE"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_bad_mtype_list}"], "SECRET_BAD_MTYPE_LIST"),
        _bound_no_action(edge_case, [f"facts:meeting_action_result:{t_bad_sf_list}"], "SECRET_BAD_SF_LIST"),
    ]
    pkt = packet_with(edge_case, decisions=edge_decisions)
    client, _, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,))
    resp = client.get("/bff/ooda/packets/cycle-1", headers=headers())
    assert resp.status_code == 200, resp.text
    view = resp.json()["data"]["case_file_view"]
    view_text = json.dumps(view, ensure_ascii=False)
    got_edge = view["decisions"]
    assert got_edge[0]["reason"] == "SELF_MT2_OK"
    assert got_edge[1]["reason"] == "HUMAN_MT2_OK"
    for idx in range(2, len(edge_decisions)):
        assert "reason" not in got_edge[idx], (idx, got_edge[idx])
        assert edge_decisions[idx]["reason"] not in view_text


def test_no_action_reason_round3_codex_regressions(stack, tmp_path, monkeypatch):
    from services.persona.persona_cycle_controller import _action_case_file

    def obs_row(
        n: int,
        *,
        owner: str = "persona-a",
        assignee: str | None = None,
        subject_ref: str = "pool:persona-a",
        meeting_type: str = "MT-1",
        assignee_kind: str = "persona",
        state: str = "submitted",
        review_decision: dict | None = None,
    ) -> dict:
        tid = f"rt-action-{n}" + ("0" * 31)
        row = {
            "ticket_id": tid,
            "state": state,
            "accepted": state == "accepted",
            "revision": 5 if state == "submitted" else 6,
            "owner": owner,
            "assignee": owner if assignee is None else assignee,
            "assignee_kind": assignee_kind,
            "subject_ref": subject_ref,
            "meeting_id": f"mtg-day-{n}",
            "meeting_type": meeting_type,
            "acceptance_criterion": "Compare both periods",
            "deliverable": "Document both observations",
            "evidence_refs": [{
                "kind": "research_note",
                "artifact_id": f"note-{n}",
                "checksum": "d" * 64,
                "excerpt": "Owner submitted text",
            }],
        }
        if review_decision is not None:
            row["review_decision"] = review_decision
        return row

    def key(n: int) -> str:
        return f"facts:meeting_action_result:{'rt-action-' + str(n) + ('0' * 31)}"

    def build_case(rows: list[dict]) -> dict:
        return _action_case_file(
            {"subject": {"tenant_id": TENANT, "persona_id": "persona-a", "decision_type": "research_demand"},
             "groups": {"facts": {"status": "ok", "items": []}},
             "budgets": {}},
            {"meeting_actions": {"verified_results": rows}},
        )

    def rehash_replace(case: dict, *, facts_mod=None, evidence_item: dict | None = None) -> dict:
        updated = copy.deepcopy(case)
        if facts_mod is not None:
            facts_mod(updated["groups"]["facts"]["items"])
        if evidence_item is not None:
            updated["groups"]["evidence"] = {
                "status": "ok", "reason": None, "items": [copy.deepcopy(evidence_item)],
                "unavailable": [], "truncated": False,
            }
        body = {k: v for k, v in updated.items() if k not in {"digest", "case_file_id"}}
        digest = cf._digest(body)
        return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **body}

    def read_view(case: dict, decisions: list[dict], pid: str):
        pkt = packet_with(case, packet_id=pid, decisions=decisions)
        client, _, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,), store_name=f"{pid}-{uuid4()}.json")
        resp = client.get(f"/bff/ooda/packets/{pid}", headers=headers())
        assert resp.status_code == 200, (pid, resp.text)
        return resp.json()["data"]["case_file_view"]

    def ev_item(**over) -> dict:
        base = {
            "item_id": "evidence:search_excerpt:item2",
            "group": "evidence",
            "kind": "search_excerpt",
            "source_owner": "search",
            "source_id": "item2",
            "excerpt": "Visible public excerpt",
            "retrieval_mode": "hybrid",
            "retrieval_score": 0.6,
        }
        base.update(over)
        return base

    base_two = build_case([obs_row(1), obs_row(2)])
    valid_review = {
        "decision": "accept",
        "reviewed_by": "consultation-svc",
        "reason": "Signed report verified",
        "review_source": "mtg-next-mt2",
    }

    # Positive controls: pending Persona MT-2, accepted human MT-2 (via _action_case_file),
    # and mixed citation with a visible general evidence excerpt.
    ev_pos_case = rehash_replace(build_case([obs_row(1)]), evidence_item=ev_item())
    ev_pos_view = read_view(ev_pos_case, [_bound_no_action(ev_pos_case, [key(1), "evidence:search_excerpt:item2"], "EV_POS_OK")], "r3-ev-pos")
    assert ev_pos_view["decisions"][0]["reason"] == "EV_POS_OK"

    human_ok_case = build_case([obs_row(
        2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2",
        assignee_kind="human", state="accepted", review_decision=valid_review,
    )])
    human_ok_view = read_view(human_ok_case, [_bound_no_action(human_ok_case, [key(2)], "HUMAN_REAL_OK")], "r3-human-ok")
    assert human_ok_view["decisions"][0]["reason"] == "HUMAN_REAL_OK"

    # Finding 1: explicit private flags and missing/blank excerpts on facts & general items.
    priv_cases = [
        ("facts-priv-bool", rehash_replace(base_two, facts_mod=lambda xs: xs[1].update(private=True)), [key(1), key(2)], True),
        ("facts-priv-single", rehash_replace(base_two, facts_mod=lambda xs: xs[1].update(private=True)), [key(2)], True),
        ("facts-vis-priv", rehash_replace(base_two, facts_mod=lambda xs: xs[1].update(visibility="private")), [key(1), key(2)], True),
        ("facts-sf-vis-priv", rehash_replace(base_two, facts_mod=lambda xs: xs[1]["subject_fields"].update(visibility="private")), [key(1), key(2)], True),
        ("ev-vis-priv", rehash_replace(build_case([obs_row(1)]), evidence_item=ev_item(visibility="private")), [key(1), "evidence:search_excerpt:item2"], True),
        ("ev-priv-bool", rehash_replace(build_case([obs_row(1)]), evidence_item=ev_item(private=True)), [key(1), "evidence:search_excerpt:item2"], True),
        ("ev-no-excerpt", rehash_replace(build_case([obs_row(1)]), evidence_item={k: v for k, v in ev_item().items() if k != "excerpt"}), [key(1), "evidence:search_excerpt:item2"], False),
        ("ev-empty-excerpt", rehash_replace(build_case([obs_row(1)]), evidence_item=ev_item(excerpt="")), [key(1), "evidence:search_excerpt:item2"], False),
        ("ev-blank-excerpt", rehash_replace(build_case([obs_row(1)]), evidence_item=ev_item(excerpt="   ")), [key(1), "evidence:search_excerpt:item2"], False),
        ("ev-none-excerpt", rehash_replace(build_case([obs_row(1)]), evidence_item=ev_item(excerpt=None)), [key(1), "evidence:search_excerpt:item2"], False),
    ]
    for name, case, cites, check_general_kept in priv_cases:
        secret = f"SECRET_{name}"
        view = read_view(case, [_bound_no_action(case, cites, secret)], f"r3-{name}")
        got = view["decisions"][0]
        assert got["status"] == "no_action" and got["cited_item_ids"] == cites, name
        assert "reason" not in got and secret not in json.dumps(view, ensure_ascii=False), name
        if check_general_kept:
            all_ids = {i["item_id"] for g in view["case_files"][0]["groups"].values() for i in g["items"]}
            assert cites[-1] in all_ids, (name, "general projection must remain unchanged")

    # Finding 2: missing subject_ref and personal missing meeting_type (single and mixed).
    def drop_sf(keys: tuple[str, ...], set_sf: dict | None = None):
        def _mod(xs):
            for k in keys:
                xs[1]["subject_fields"].pop(k, None)
            if set_sf:
                xs[1]["subject_fields"].update(set_sf)
        return _mod

    missing_cases = [
        ("drop-sref", rehash_replace(base_two, facts_mod=drop_sf(("subject_ref",)))),
        ("drop-sref-all", rehash_replace(base_two, facts_mod=drop_sf(("subject_ref", "owner", "assignee", "assignee_kind", "meeting_type")))),
        ("personal-drop-mtype", rehash_replace(base_two, facts_mod=drop_sf(("meeting_type",), {"subject_ref": "persona:persona-a"}))),
        ("personal-none-mtype", rehash_replace(base_two, facts_mod=drop_sf((), {"subject_ref": "persona:persona-a", "meeting_type": None}))),
    ]
    for name, case in missing_cases:
        for suffix, cites in (("single", [key(2)]), ("mixed", [key(1), key(2)])):
            secret = f"SECRET_{name}_{suffix}"
            view = read_view(case, [_bound_no_action(case, cites, secret)], f"r3-{name}-{suffix}")
            got = view["decisions"][0]
            assert got["status"] == "no_action" and got["cited_item_ids"] == cites, (name, suffix)
            assert "reason" not in got and secret not in json.dumps(view, ensure_ascii=False), (name, suffix)

    # Finding 3: unaccepted or improperly reviewed personal MT-2 human results.
    bad_human_rows = [
        ("submitted", obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2", assignee_kind="human", state="submitted")),
        ("accepted-no-review", obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2", assignee_kind="human", state="accepted")),
        ("self-review", obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2", assignee_kind="human", state="accepted", review_decision={**valid_review, "reviewed_by": "operator-1"})),
        ("return-decision", obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2", assignee_kind="human", state="accepted", review_decision={**valid_review, "decision": "return"})),
        ("blank-source", obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2", assignee_kind="human", state="accepted", review_decision={**valid_review, "review_source": "  "})),
        ("blank-reason", obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2", assignee_kind="human", state="accepted", review_decision={**valid_review, "reason": ""})),
        ("missing-reviewer", obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2", assignee_kind="human", state="accepted", review_decision={k: v for k, v in valid_review.items() if k != "reviewed_by"})),
        ("human-own-persona-submitted", obs_row(2, owner="persona-a", subject_ref="persona:persona-a", meeting_type="MT-2", assignee_kind="human", state="submitted")),
    ]
    for name, bad_row in bad_human_rows:
        case = build_case([obs_row(1), bad_row])
        for suffix, cites in (("single", [key(2)]), ("mixed", [key(1), key(2)])):
            secret = f"SECRET_HUMAN_{name}_{suffix}"
            view = read_view(case, [_bound_no_action(case, cites, secret)], f"r3-h-{name}-{suffix}")
            got = view["decisions"][0]
            assert got["status"] == "no_action" and got["cited_item_ids"] == cites, (name, suffix)
            assert "reason" not in got and secret not in json.dumps(view, ensure_ascii=False), (name, suffix)


def test_no_action_reason_round4_codex_regressions(stack, tmp_path, monkeypatch):
    from services.persona.persona_cycle_controller import _action_case_file

    def obs_row(
        n: int,
        *,
        owner: str = "persona-a",
        assignee: str | None = None,
        subject_ref: str = "pool:persona-a",
        meeting_type: str = "MT-1",
        assignee_kind: str = "persona",
        state: str = "submitted",
        review_decision: dict | None = None,
    ) -> dict:
        tid = f"rt-action-{n}" + ("0" * 31)
        row = {
            "ticket_id": tid,
            "state": state,
            "accepted": state == "accepted",
            "revision": 5 if state == "submitted" else 6,
            "owner": owner,
            "assignee": owner if assignee is None else assignee,
            "assignee_kind": assignee_kind,
            "subject_ref": subject_ref,
            "meeting_id": f"mtg-day-{n}",
            "meeting_type": meeting_type,
            "acceptance_criterion": "Compare both periods",
            "deliverable": "Document both observations",
            "evidence_refs": [{
                "kind": "research_note",
                "artifact_id": f"note-{n}",
                "checksum": "d" * 64,
                "excerpt": "Owner submitted text",
            }],
        }
        if review_decision is not None:
            row["review_decision"] = review_decision
        return row

    def key(n: int) -> str:
        return f"facts:meeting_action_result:{'rt-action-' + str(n) + ('0' * 31)}"

    def build_case(rows: list[dict]) -> dict:
        return _action_case_file(
            {"subject": {"tenant_id": TENANT, "persona_id": "persona-a", "decision_type": "research_demand"},
             "groups": {"facts": {"status": "ok", "items": []}},
             "budgets": {}},
            {"meeting_actions": {"verified_results": rows}},
        )

    def rehash_mod(case: dict, mod) -> dict:
        updated = copy.deepcopy(case)
        mod(updated["groups"]["facts"]["items"])
        body = {k: v for k, v in updated.items() if k not in {"digest", "case_file_id"}}
        digest = cf._digest(body)
        return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **body}

    def read_packet(pkt: dict, pid: str):
        pkt = {**pkt, "packet_id": pid}
        client, store_path, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,), store_name=f"{pid}-{uuid4()}.json")
        before = store_path.read_bytes()
        resp = client.get(f"/bff/ooda/packets/{pid}", headers=headers())
        assert resp.status_code == 200, (pid, resp.text)
        assert store_path.read_bytes() == before
        return resp.json()["data"]["case_file_view"]

    case_a = build_case([obs_row(1)])
    case_b = build_case([obs_row(2)])
    assert case_a["case_file_id"] != case_b["case_file_id"]
    header_a = {"case_file_id": case_a["case_file_id"], "digest": case_a["digest"], "scope": "cycle"}

    # Finding 1: strict cycle scope & unconditional cycle.case_file header check.
    def _dec_with_scope(case: dict, cites: list[str], reason: str, scope: object = ..., **extra) -> dict:
        d = _bound_no_action(case, cites, reason)
        if scope is ...:
            d.pop("case_file_scope", None)
        else:
            d["case_file_scope"] = scope
        d.update(extra)
        return d

    f1_header_b_cases = [
        ("cycle", "cycle"),
        ("omitted", ...),
        ("list", []),
        ("unknown", "unknown"),
        ("proposal", "proposal"),
    ]
    for label, scope_val in f1_header_b_cases:
        secret = f"SECRET_F1_HEADER_B_{label}"
        pkt = packet_with(
            case_a,
            case_files={case_a["case_file_id"]: case_a, case_b["case_file_id"]: case_b},
            case_file=header_a,
            decisions=[_dec_with_scope(case_b, [key(2)], secret, scope=scope_val)],
        )
        view = read_packet(pkt, f"r4-f1-hb-{label}")
        got = view["decisions"][0]
        assert got["status"] == "no_action" and got["cited_item_ids"] == [key(2)], label
        assert "reason" not in got and secret not in json.dumps(view, ensure_ascii=False), label

    for label, scope_val in (("omitted", ...), ("list", []), ("unknown", "unknown"), ("proposal", "proposal")):
        secret = f"SECRET_F1_NOHDR_{label}"
        pkt = packet_with(case_a, decisions=[_dec_with_scope(case_a, [key(1)], secret, scope=scope_val)])
        view = read_packet(pkt, f"r4-f1-nh-{label}")
        got = view["decisions"][0]
        assert got["status"] == "no_action" and got["cited_item_ids"] == [key(1)], label
        assert "reason" not in got and secret not in json.dumps(view, ensure_ascii=False), label

    bad_headers = [
        ("list", []),
        ("empty", {}),
        ("missing_digest", {"case_file_id": case_a["case_file_id"], "scope": "cycle"}),
        ("proposal_scope", {**header_a, "scope": "proposal"}),
    ]
    for label, bad_header in bad_headers:
        secret = f"SECRET_F1_BADHDR_{label}"
        pkt = packet_with(
            case_a,
            case_file=bad_header,
            decisions=[_bound_no_action(case_a, [key(1)], secret)],
        )
        view = read_packet(pkt, f"r4-f1-bh-{label}")
        got = view["decisions"][0]
        assert got["status"] == "no_action" and got["cited_item_ids"] == [key(1)], label
        assert "reason" not in got and secret not in json.dumps(view, ensure_ascii=False), label

    pos_f1 = read_packet(
        packet_with(case_a, case_file=header_a, decisions=[_bound_no_action(case_a, [key(1)], "F1_POS_OK")]),
        "r4-f1-pos",
    )
    assert pos_f1["decisions"][0]["reason"] == "F1_POS_OK"

    # Finding 2: decision-level privacy and ownership conflicts.
    f2_bad = [
        ("tenant_b", {"tenant_id": "tenant-b"}),
        ("persona_b", {"persona_id": "persona-b"}),
        ("private_true", {"private": True}),
        ("visibility_private", {"visibility": "private"}),
        ("sponsor_b", {"sponsor_persona_id": "persona-b"}),
        ("owner_b", {"owner": "persona-b"}),
        ("rel_private", {"relevance_scope": "persona_private"}),
        ("vis_list", {"visibility": ["private"]}),
        ("tenant_list", {"tenant_id": ["tenant-a"]}),
        ("persona_list", {"persona_id": ["persona-a"]}),
    ]
    for label, extra in f2_bad:
        secret = f"SECRET_F2_{label}"
        d = {**_bound_no_action(case_a, [key(1)], secret), **extra}
        view = read_packet(packet_with(case_a, case_file=header_a, decisions=[d]), f"r4-f2-{label}")
        got = view["decisions"][0]
        assert got["status"] == "no_action" and got["cited_item_ids"] == [key(1)], label
        assert "reason" not in got and secret not in json.dumps(view, ensure_ascii=False), label

    f2_pos_decisions = [
        _bound_no_action(case_a, [key(1)], "F2_PLAIN_OK"),
        {**_bound_no_action(case_a, [key(1)], "F2_MATCH_OK"),
         "tenant_id": TENANT, "persona_id": "persona-a", "private": False, "visibility": "shared"},
    ]
    f2_pos = read_packet(packet_with(case_a, case_file=header_a, decisions=f2_pos_decisions), "r4-f2-pos")
    assert [d.get("reason") for d in f2_pos["decisions"]] == ["F2_PLAIN_OK", "F2_MATCH_OK"]

    # Finding 3: ambiguous personal MT-2 results lacking explicit owner / assignee_kind.
    valid_review = {
        "decision": "accept",
        "reviewed_by": "consultation-svc",
        "reason": "Signed report verified",
        "review_source": "mtg-next-mt2",
    }
    base_personal = build_case([
        obs_row(1),
        obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2",
                assignee_kind="human", state="submitted"),
    ])

    def drop_sf_keys(keys: tuple[str, ...], updates: dict | None = None):
        def _mod(xs):
            for k in keys:
                xs[1]["subject_fields"].pop(k, None)
            if updates:
                xs[1]["subject_fields"].update(updates)
        return _mod

    f3_bad_cases = [
        ("drop_owner_assignee_kind", rehash_mod(base_personal, drop_sf_keys(("owner", "assignee", "assignee_kind")))),
        ("drop_kind_only", rehash_mod(base_personal, drop_sf_keys(("assignee_kind",), {"owner": "persona-a", "assignee": "persona-a"}))),
        ("drop_owner_only", rehash_mod(base_personal, drop_sf_keys(("owner",), {"assignee_kind": "persona", "assignee": "persona-a"}))),
        ("mismatch_assignee", rehash_mod(base_personal, drop_sf_keys((), {"owner": "persona-a", "assignee_kind": "persona", "assignee": "operator-1"}))),
    ]
    for label, case in f3_bad_cases:
        for suffix, cites in (("single", [key(2)]), ("mixed", [key(1), key(2)])):
            secret = f"SECRET_F3_{label}_{suffix}"
            view = read_packet(packet_with(case, decisions=[_bound_no_action(case, cites, secret)]), f"r4-f3-{label}-{suffix}")
            got = view["decisions"][0]
            assert got["status"] == "no_action" and got["cited_item_ids"] == cites, (label, suffix)
            assert "reason" not in got and secret not in json.dumps(view, ensure_ascii=False), (label, suffix)

    f3_positives = [
        ("persona_mt2_pending", obs_row(2, owner="persona-a", subject_ref="persona:persona-a", meeting_type="MT-2",
                                        assignee_kind="persona", state="submitted")),
        ("pool_peer_mt1", obs_row(2, owner="persona-b", subject_ref="pool:persona-a", meeting_type="MT-1",
                                  assignee_kind="persona", state="submitted")),
        ("human_mt2_accepted", obs_row(2, owner="operator-1", subject_ref="persona:persona-a", meeting_type="MT-2",
                                       assignee_kind="human", state="accepted", review_decision=valid_review)),
    ]
    for label, row in f3_positives:
        case = build_case([obs_row(1), row])
        expected = f"F3_POS_{label}"
        view = read_packet(
            packet_with(case, decisions=[_bound_no_action(case, [key(1), key(2)], expected)]),
            f"r4-f3-pos-{label}",
        )
        assert view["decisions"][0]["reason"] == expected, label


@pytest.mark.parametrize("case_name,expect_reason", [
    ("shared-5", True),
    ("shared-9", True),
    ("active-ticket", True),
    ("peer-pool-ticket", True),
    ("same-pool-peer-mixed", True),
    ("other-actor", False),
    ("wrong-person", False),
    ("ev-unavailable", False),
    ("ev-empty", False),
    ("ev-bad-status-list", False),
    ("other-ticket", False),
    ("other-ticket-owner-only", False),
    ("human-foreign-ticket", False),
    ("ev-subject-ref-other", False),
    ("ev-accountable-other", False),
])
def test_no_action_reason_round5_mixed_scope_regressions(stack, tmp_path, monkeypatch, case_name, expect_reason):
    from services.persona.persona_cycle_controller import _action_case_file

    def obs_row(n: int, *, owner: str = "persona-a", subject_ref: str = "pool:persona-a",
                meeting_type: str = "MT-1", assignee_kind: str = "persona", state: str = "submitted",
                accountable: str | None = ..., evidence_refs: list | None = None) -> dict:
        tid = f"rt-action-{n}" + ("0" * 31)
        row = {
            "ticket_id": tid,
            "state": state,
            "accepted": state == "accepted",
            "revision": 0 if state == "open" else 5,
            "owner": owner,
            "assignee": owner,
            "assignee_kind": assignee_kind,
            "subject_ref": subject_ref,
            "meeting_id": f"mtg-day-{n}",
            "meeting_type": meeting_type,
            "acceptance_criterion": "Compare both periods",
            "deliverable": "Document both observations",
            "evidence_refs": [{"kind": "research_note", "artifact_id": f"note-{n}",
                               "checksum": "d" * 64, "excerpt": "Owner submitted text"}]
            if evidence_refs is None else evidence_refs,
        }
        if accountable is not ...:
            row["accountable_persona_id"] = accountable
        return row

    def record(i: int, group: str, kind: str, source: str, **extra) -> dict:
        return {"item_id": f"{group}:{kind}:item{i}", "group": group, "kind": kind,
                "source_owner": source, "source_id": f"item{i}", "excerpt": "Observed variance.",
                "subject_fields": {}, **extra}

    facts: list[dict] = []
    evidence = [record(1, "evidence", "search_excerpt", "search")]
    groups: dict = {"facts": {"status": "ok", "items": facts}, "evidence": {"status": "ok", "items": evidence}}
    result_rows = [obs_row(1)]
    runnable: list[dict] = []

    if case_name in {"shared-5", "shared-9"}:
        facts.extend([record(2, "facts", "strategy_pool", "persona"),
                      record(3, "facts", "member_virtual_book", "persona")])
        if case_name == "shared-9":
            facts.extend([record(i, "facts", "lesson_candidate_status", "persona") for i in range(4, 9)])
        else:
            result_rows.append(obs_row(2))
        result_rows[-1].update(meeting_type="MT-2", subject_ref="persona:persona-a")
    elif case_name == "same-pool-peer-mixed":
        facts.append(record(2, "facts", "strategy_pool", "persona"))
        result_rows = [obs_row(2, owner="persona-b", subject_ref="pool:persona-a", meeting_type="MT-1")]
    elif case_name == "active-ticket":
        runnable.append(obs_row(8, owner="persona-a", subject_ref="persona:persona-a", meeting_type="MT-2",
                                state="open", accountable="persona-a", evidence_refs=[]))
    elif case_name == "peer-pool-ticket":
        runnable.append(obs_row(8, owner="persona-a", subject_ref="pool:persona-b", meeting_type="MT-1",
                                state="open", accountable="persona-a", evidence_refs=[]))
    elif case_name == "other-actor":
        evidence[0]["persona_id"] = "persona-b"
    elif case_name == "wrong-person":
        evidence[0]["subject_fields"]["persona_id"] = "persona-b"
    elif case_name == "ev-unavailable":
        groups["evidence"]["status"] = "unavailable"
    elif case_name == "ev-empty":
        groups["evidence"]["status"] = "empty"
    elif case_name == "ev-bad-status-list":
        groups["evidence"]["status"] = []
    elif case_name == "other-ticket":
        runnable.append(obs_row(8, owner="persona-b", subject_ref="persona:persona-b", meeting_type="MT-2",
                                state="open", accountable="persona-b", evidence_refs=[]))
    elif case_name == "other-ticket-owner-only":
        runnable.append(obs_row(8, owner="persona-b", subject_ref="persona:persona-b", meeting_type="MT-2",
                                state="open", evidence_refs=[]))
    elif case_name == "human-foreign-ticket":
        runnable.append(obs_row(8, owner="persona-a", subject_ref="persona:persona-b", meeting_type="MT-2",
                                assignee_kind="human", state="open", evidence_refs=[]))
    elif case_name == "ev-subject-ref-other":
        evidence[0]["subject_fields"]["subject_ref"] = "persona:persona-b"
    elif case_name == "ev-accountable-other":
        evidence[0]["subject_fields"]["accountable_persona_id"] = "persona-b"

    built = _action_case_file(
        {"subject": {"tenant_id": TENANT, "persona_id": "persona-a", "decision_type": "research_demand"},
         "groups": groups, "budgets": {}},
        {"meeting_actions": {"runnable": runnable, "verified_results": result_rows}},
    )
    ids = [i["item_id"] for g in built["groups"].values() for i in g["items"]]
    if case_name.startswith("shared-"):
        assert len(ids) == int(case_name[-1])
    secret = f"R5_SCOPE_REASON_{case_name}"
    header = {"case_file_id": built["case_file_id"], "digest": built["digest"], "scope": "cycle"}
    pid = f"r5-{case_name}"
    pkt = packet_with(built, packet_id=pid, case_file=header, decisions=[_bound_no_action(built, ids, secret)])
    client, store_path, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,), store_name=f"{pid}-{uuid4()}.json")
    before = store_path.read_bytes()
    resp = client.get(f"/bff/ooda/packets/{pid}", headers=headers())
    assert resp.status_code == 200, (case_name, resp.text)
    assert store_path.read_bytes() == before
    view = resp.json()["data"]["case_file_view"]
    got = view["decisions"][0]
    assert got["status"] == "no_action" and got["cited_item_ids"] == ids, case_name
    projected_ids = {i["item_id"] for g in view["case_files"][0]["groups"].values() for i in g["items"]}
    assert set(ids) <= projected_ids, case_name
    if expect_reason:
        assert got["reason"] == secret, case_name
    else:
        assert "reason" not in got, case_name
        assert secret not in json.dumps(view, ensure_ascii=False), case_name


@pytest.mark.parametrize("shape_case,expect_reason,check_single", [
    ("legal-peer", True, False),
    ("legal-current", True, False),
    ("legit-accepted", True, False),
    ("legal-human-pool", True, False),
    ("legal-human-mt2", True, False),
    ("legal-persona-mt2", True, False),
    ("empty-owner", False, True),
    ("blank-owner", False, True),
    ("mixed-assignee", False, True),
    ("blank-assignee", False, True),
    ("unknown-role", False, True),
    ("result-sf-sref-only", False, True),
    ("unbound-ticket", False, True),
    ("unbound-result", False, True),
    ("wrong-state", False, True),
    ("bad-status", False, True),
    ("bad-approval", False, True),
    ("inconsistent-approval", False, True),
    ("bad-awaiting", False, True),
    ("accepted-awaiting", False, True),
    ("no-owner", False, False),
    ("no-source", False, False),
    ("conflict", False, False),
    ("mismatched-group", False, False),
    ("no-group", False, False),
    ("mismatched-kind", False, False),
    ("no-ticket-state", False, False),
    ("no-ticket-whose", False, False),
    ("no-ticket-key", False, False),
    ("no-ticket-all-three", False, False),
])
def test_no_action_reason_round6_item_shape_regressions(
    stack, tmp_path, monkeypatch, shape_case, expect_reason, check_single
):
    from services.persona.persona_cycle_controller import _action_case_file

    def obs_row(n: int, *, owner: str = "persona-a", state: str = "submitted",
                subject_ref: str = "pool:persona-a", meeting_type: str = "MT-1",
                assignee_kind: str = "persona", review_decision: dict | None = None,
                evidence_refs: list | None = None) -> dict:
        row = {
            "ticket_id": f"rt-action-{n}" + ("0" * 31), "state": state, "review_status": state,
            "accepted": state == "accepted", "revision": 0 if state == "open" else 5,
            "owner": owner, "assignee": owner, "assignee_kind": assignee_kind,
            "subject_ref": subject_ref, "meeting_id": f"mtg-day-{n}", "meeting_type": meeting_type,
            "accountable_persona_id": owner if assignee_kind == "persona" and owner == "persona-a" else None,
            "acceptance_criterion": "Compare both periods", "deliverable": "Document both observations",
            "evidence_refs": [{"kind": "research_note", "artifact_id": f"note-{n}",
                               "checksum": "d" * 64, "excerpt": "Owner submitted text"}]
            if evidence_refs is None else evidence_refs,
        }
        if review_decision is not None:
            row["review_decision"] = review_decision
        return row

    t = obs_row(8, state="open", subject_ref="persona:persona-a", meeting_type="MT-2", evidence_refs=[])
    r = obs_row(1, owner="persona-b", state="accepted" if shape_case in {"legit-accepted", "accepted-awaiting"} else "submitted")
    valid_review = {"decision": "accept", "reviewed_by": "consultation-svc",
                    "reason": "Checked supporting evidence", "review_source": "mtg-review"}
    extra_results: list[dict] = []
    if shape_case in {"legal-current", "legal-persona-mt2"}:
        r.update(owner="persona-a", assignee="persona-a", accountable_persona_id="persona-a")
    if shape_case == "legal-persona-mt2":
        r.update(subject_ref="persona:persona-a", meeting_type="MT-2")
    elif shape_case == "legal-human-pool":
        r.update(owner="operator", assignee="operator", assignee_kind="human")
    elif shape_case == "legal-human-mt2":
        r.update(owner="operator", assignee="operator", assignee_kind="human", state="accepted",
                 review_status="accepted", accepted=True, subject_ref="persona:persona-a",
                 meeting_type="MT-2", review_decision=valid_review)
    elif shape_case == "empty-owner":
        r.update(owner="", assignee="")
    elif shape_case == "blank-owner":
        r.update(owner=" ", assignee=" ")
    elif shape_case == "mixed-assignee":
        r["assignee"] = "other"
    elif shape_case == "blank-assignee":
        r["assignee"] = " "
    elif shape_case == "unknown-role":
        r["assignee_kind"] = "unknown"
    elif shape_case == "wrong-state":
        r.update(state="returned", review_status="returned")
    elif shape_case == "bad-status":
        r["review_status"] = "accepted"
    elif shape_case == "bad-approval":
        r["accepted"] = True
    elif shape_case == "inconsistent-approval":
        r["review_status"] = "returned"
    if check_single:
        extra_results.append(obs_row(2))

    extra = {"item_id": "evidence:search_excerpt:s1", "kind": "search_excerpt", "group": "evidence",
             "source_owner": "search", "source_id": "s1", "excerpt": "Evidence", "subject_fields": {}}
    if shape_case == "no-owner":
        extra.pop("source_owner")
    elif shape_case == "no-source":
        extra.pop("source_id")
    elif shape_case == "conflict":
        extra["source_id"] = "s2"
    elif shape_case == "mismatched-group":
        extra["group"] = "facts"
    elif shape_case == "no-group":
        extra.pop("group")
    elif shape_case == "mismatched-kind":
        extra["kind"] = "other"

    built = _action_case_file(
        {"subject": {"tenant_id": TENANT, "persona_id": "persona-a", "decision_type": "research_demand"},
         "groups": {"facts": {"status": "ok", "items": []}, "evidence": {"status": "ok", "items": [extra]}},
         "budgets": {}},
        {"meeting_actions": {"runnable": [t], "verified_results": [r, *extra_results]}},
    )
    facts = built["groups"]["facts"]["items"]
    tt = next(f["subject_fields"] for f in facts if f["kind"] == "meeting_action_ticket")
    rr = next(f["subject_fields"] for f in facts if f["kind"] == "meeting_action_result")
    r_id = next(f["item_id"] for f in facts if f["kind"] == "meeting_action_result")
    mutated = True
    if shape_case == "result-sf-sref-only":
        rr.clear()
        rr["subject_ref"] = "pool:persona-a"
    elif shape_case == "unbound-result":
        rr.pop("ticket_id")
    elif shape_case == "unbound-ticket":
        rr.pop("state")
    elif shape_case == "bad-awaiting":
        rr["awaiting_chair_review"] = False
    elif shape_case == "accepted-awaiting":
        rr["awaiting_chair_review"] = True
    elif shape_case == "no-ticket-state":
        tt.pop("state")
    elif shape_case == "no-ticket-whose":
        tt.pop("subject_ref")
    elif shape_case == "no-ticket-key":
        tt.pop("ticket_id")
    elif shape_case == "no-ticket-all-three":
        for k in ("state", "subject_ref", "ticket_id"):
            tt.pop(k)
    else:
        mutated = False
    if mutated:
        body = {k: v for k, v in built.items() if k not in {"case_file_id", "digest"}}
        built["digest"] = cf._digest(body)
        built["case_file_id"] = f"casefile-{built['digest'][:24]}"

    refs = [f["item_id"] for f in facts] + [extra["item_id"]]
    secret = f"R6_SHAPE_REASON_{shape_case}"
    decs = [_bound_no_action(built, refs, secret)]
    if check_single:
        decs.append(_bound_no_action(built, [r_id], secret + "_SINGLE"))
    header = {"case_file_id": built["case_file_id"], "digest": built["digest"], "scope": "cycle"}
    pid = f"r6-{shape_case}"
    pkt = packet_with(built, packet_id=pid, case_file=header, decisions=decs)
    client, store_path, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,), store_name=f"{pid}-{uuid4()}.json")
    before = store_path.read_bytes()
    resp = client.get(f"/bff/ooda/packets/{pid}", headers=headers())
    assert resp.status_code == 200, (shape_case, resp.text)
    assert store_path.read_bytes() == before
    view = resp.json()["data"]["case_file_view"]
    projected_ids = {i["item_id"] for g in view["case_files"][0]["groups"].values() for i in g["items"]}
    assert set(refs) <= projected_ids, shape_case
    for idx, got in enumerate(view["decisions"]):
        assert got["status"] == "no_action" and got["cited_item_ids"] == ([r_id] if idx else refs), shape_case
        if expect_reason:
            assert got["reason"] == secret, shape_case
        else:
            assert "reason" not in got, (shape_case, idx)
    if not expect_reason:
        assert secret not in json.dumps(view, ensure_ascii=False), shape_case


@pytest.mark.parametrize("observe_bundle,expect_reason", [
    ({"persona_id": "persona-b"}, False),
    ({"persona_id": "persona-a", "tenant_id": "tenant-b"}, False),
    ({"persona_id": "persona-a", "tenant_id": TENANT}, True),
    ([], False),
])
def test_no_action_reason_rejects_conflicting_observe_bundle_scope(
    seeded, tmp_path, monkeypatch, observe_bundle, expect_reason
):
    from services.persona.persona_cycle_controller import _action_case_file

    tid = "rt-action-1" + ("0" * 31)
    case = _action_case_file(
        {"subject": {"tenant_id": TENANT, "persona_id": "persona-a", "decision_type": "research_demand"},
         "groups": {"facts": {"status": "ok", "items": []}},
         "budgets": {}},
        {"meeting_actions": {"verified_results": [{
            "ticket_id": tid,
            "state": "submitted",
            "accepted": False,
            "revision": 5,
            "owner": "persona-a",
            "assignee": "persona-a",
            "assignee_kind": "persona",
            "subject_ref": "pool:persona-a",
            "meeting_id": "mtg-day-1",
            "meeting_type": "MT-1",
            "acceptance_criterion": "Compare both periods",
            "deliverable": "Document both observations",
            "evidence_refs": [{
                "kind": "research_note",
                "artifact_id": "note-1",
                "checksum": "d" * 64,
                "excerpt": "Owner submitted text",
            }],
        }]}},
    )
    cited = f"facts:meeting_action_result:{tid}"
    secret = "OBSERVE_BUNDLE_SCOPE_REASON"
    pkt = packet_with(case, decisions=[_bound_no_action(case, [cited], secret)])
    pkt["persona_cycle"]["observe_bundle"] = observe_bundle
    client, _, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,))
    resp = client.get("/bff/ooda/packets/cycle-1", headers=headers())
    assert resp.status_code == 200, resp.text
    view = resp.json()["data"]["case_file_view"]
    got = view["decisions"][0]
    assert got["status"] == "no_action"
    assert got["cited_item_ids"] == [cited]
    if expect_reason:
        assert got["reason"] == secret
    else:
        assert "reason" not in got
        assert secret not in json.dumps(view, ensure_ascii=False)


@pytest.mark.parametrize("bad_status", [[], {}, "unavailable"])
def test_no_action_reason_handles_abnormal_facts_status(seeded, tmp_path, monkeypatch, bad_status):
    tid = "rt-action-bad-status-01"
    cited = f"facts:meeting_action_result:{tid}"
    case = _rehashed_case(compose("persona-a"), {"facts": [_meeting_result_item(tid)]}, facts_status=bad_status)
    secret = "ABNORMAL_FACTS_STATUS_SECRET"
    pkt = packet_with(case, decisions=[_bound_no_action(case, [cited], secret)])
    client, _, _ = _compose_packet_app(tmp_path, monkeypatch, packets=(pkt,))
    resp = client.get("/bff/ooda/packets/cycle-1", headers=headers())
    assert resp.status_code == 200, resp.text
    view = resp.json()["data"]["case_file_view"]
    assert view["status"] == "ok"
    got = view["decisions"][0]
    assert got["status"] == "no_action"
    assert got["cited_item_ids"] == [cited]
    assert "reason" not in got
    assert secret not in json.dumps(view, ensure_ascii=False)


# --- the case-file research probe reads what the real BFF surfaces return (CASE-FILE-EVIDENCE-REAL-QUESTION-20261210)

def _question_case_file(case_id="casefile-q"):
    def ex(n, text):
        return {"item_id": f"evidence:search_excerpt:ko-{n}", "kind": "search_excerpt", "source_owner": "search",
                "source_id": f"ko-{n}", "excerpt": text, "retrieval_mode": "hybrid", "retrieval_score": 0.7,
                "page_ref": f"https://news.example/{n}", "citations": [f"doc:ko-{n}"]}
    return {"case_file_id": case_id, "digest": "d", "composed_at": "2026-12-11T00:00:00Z",
            "subject": {"decision_type": "weight_change", "persona_id": "persona-a", "tenant_id": TENANT},
            "groups": {"evidence": {
                "status": "ok", "truncated": False, "unavailable": [],
                "question": {"version": "evidence_question.v1", "keyword_terms": ["鴻海", "2317"],
                             "mechanism_terms": ["momentum"], "underlyings": ["2317"],
                             "search_query": "Recent news about 鴻海 (2317) momentum"},
                "items": [ex(1, "鴻海 reports record shipments"), ex(2, "Hon Hai 2317 shares rise"),
                          ex(3, "Taiwan index closes flat")]}}}


def _load_probe():
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    path = Path(__file__).resolve().parents[4] / "acceptance" / "probes" / "case-file-research-evidence"
    loader = SourceFileLoader("cf_probe_real_bff", str(path))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def test_probe_judges_the_real_packet_projection(stack, tmp_path, monkeypatch):
    packet = packet_with(_question_case_file())
    client = packet_client(packet, tmp_path, monkeypatch)
    view = client.get("/bff/ooda/packets/cycle-1", headers=headers()).json()["data"]["case_file_view"]
    evidence = view["case_files"][0]["groups"]["evidence"]
    assert evidence["question"]["version"] == "evidence_question.v1"
    assert evidence["items"][0]["page_ref"] == "https://news.example/1"
    assert evidence["items"][0]["citations"] == ["doc:ko-1"]
    probe = _load_probe()
    verdict = probe._judge(probe._case_files({"data": {"case_file_view": view}})[0])
    assert verdict["verdict"] == "relevant" and verdict["distinct_pages"] == 3


def test_probe_judges_the_real_meeting_shape_and_no_question_reason():
    from services.control_plane.bff.meetings.client import shape_meeting_detail
    probe = _load_probe()
    case = _question_case_file()

    def shaped(group):
        raw = {"meeting_id": "mtg-1", "case_file": {"groups": {"evidence": group}}}
        return shape_meeting_detail(raw, is_operator=True, caller_user_id="op", snapshot_at="2026-12-11T00:00:00Z")

    found = probe._case_files({"data": shaped(case["groups"]["evidence"])})
    assert probe._judge(found[0])["verdict"] == "relevant"
    empty = {"status": "empty", "reason": "no_question", "items": [], "unavailable": [],
             "question": {"version": "evidence_question.v1", "keyword_terms": [], "mechanism_terms": [],
                          "underlyings": [], "missing": ["underlying", "mechanism"]}}
    found = probe._case_files({"data": shaped(empty)})
    assert probe._judge(found[0])["verdict"] == "no_question"


@pytest.mark.parametrize("composed_at,group", [
    ("2026-12-23T01:52:37Z", "after"),
    ("2026-12-23T01:52:36Z", "at_or_before"),
    ("2026-12-23T01:52:35Z", "at_or_before"),
    (None, "unknown"),
    ("not-a-timestamp", "unknown"),
])
def test_probe_time_split_reads_the_case_file_time_from_the_real_meeting_shape(composed_at, group):
    from services.control_plane.bff.meetings.client import shape_meeting_detail
    probe = _load_probe()
    case = _question_case_file()
    if composed_at is None:
        del case["composed_at"]
    else:
        case["composed_at"] = composed_at
    # Meeting times are all after the cut: none of them may stand in for the case file's own time.
    later = "2026-12-24T00:00:00Z"
    detail = shape_meeting_detail(
        {"meeting_id": "mtg-1", "case_file": case, "created_at": later, "scheduled_at": later,
         "started_at": later, "updated_at": later},
        is_operator=True, caller_user_id="op", snapshot_at=later)
    assert detail["evidence_search"]["composed_at"] == composed_at
    responses = {"/bff/meetings?page_size=50": {"items": [{"meeting_id": "mtg-1"}]},
                 "/bff/meetings/mtg-1": {"data": detail},
                 "/bff/ooda/packets?page_size=100": {"items": []}}
    report = probe.run(responses.__getitem__, probe._parse_instant(probe.FIXED_AFTER))
    split = report["diagnostics"]["time_split"]
    assert {name: split[name]["case_files"] for name in ("after", "at_or_before", "unknown")} == {
        **dict.fromkeys(("after", "at_or_before", "unknown"), 0), group: 1}
    if group == "at_or_before":
        assert not report["passed"] and report["skipped"] and report["relevant"] == 0
        assert report["reason"] == probe.NO_CASE_FILE_AFTER_CUT
    else:
        # Both post-cut and missing/unreadable composed_at case files are judged, never skipped.
        assert report["passed"] and not report["skipped"] and report["relevant"] == 1


@pytest.mark.parametrize("source", ["daily_cycle", "meeting"])
@pytest.mark.parametrize("outcome,status,count,reason", [
    ("hits", "ok", 3, None),
    ("empty", "empty", 0, "search_no_results"),
    ("filtered", "empty", 0, "search_candidates_rejected"),
    ("blank", "empty", 0, "search_no_usable_excerpt"),
    ("missing", "unavailable", 0, "search_access_denied"),
    ("extra_detail", "unavailable", 0, "search_access_denied"),
    ("denied", "unavailable", 0, "search_access_denied"),
    ("offline", "unavailable", 0, "search_unreachable"),
    ("incomplete", "unavailable", 0, "search_incomplete"),
    ("partial", "partial", 1, "insufficient_excerpts"),
    ("partial_hits", "partial", 3, None),
    ("timeout", "unavailable", 0, "search_timeout"),
])
def test_search_outcome_through_case_and_public_readback(monkeypatch, source, outcome, status, count, reason):
    from services.consultation.meetings import compose_meeting_case_file
    from services.control_plane.bff.agora.committee.owner import project_packet
    from services.control_plane.bff.meetings.client import shape_meeting_detail
    from services.persona.persona_cycle_controller import CycleOwners

    calls = []
    incomplete = outcome in ("incomplete", "partial", "partial_hits")

    def owner(endpoint, path, **kwargs):
        if path != "/api/search/v2/query":
            raise cf.OwnerUnavailable("owner_unconfigured")
        calls.append(kwargs["body"]["source_event_id"])
        errors = {"missing": "http_401:credential_missing", "extra_detail": "http_401:credential_missing:private",
                  "denied": "http_403:private-detail", "offline": "owner_unreachable:OSError",
                  "timeout": "owner_timeout:8s"}
        if outcome in errors:
            raise cf.OwnerUnavailable(errors[outcome])
        results = [{"result_id": f"ko-{n}", "answer_context": f"2330 news {n}",
                    "matched_items": [{"knowledge_object_id": f"ko-{n}", "content_ref": f"doc:{n}"}]}
                   for n in range(count)]
        if outcome == "blank":
            results = [{"result_id": "blank", "answer_context": " "}]
        return {"results": results, "rejected_items_count": 2 if outcome == "filtered" else 0,
                "results_incomplete": incomplete, "incomplete_reason": "refill_round_limit_reached" if incomplete else None}

    monkeypatch.setattr(cf, "http_json", owner)
    attempts = 2 if outcome == "timeout" else 1  # only a timeout is sent again, once
    if source == "daily_cycle":
        case = CycleOwners(None, None, env={}).case_file(
            {"persona_id": "persona-a", "tenant_id": TENANT},
            {"cycle_subject": {"families": ["momentum"], "underlyings": ["2330"]}},
            "cycle-1", "research_demand", [])
        detail = {"case_file_view": project_packet(packet_with(case))}
        assert calls == ["cycle-1"] * attempts
    else:
        monkeypatch.setattr("services.consultation.workflow_executor.memory_read_identity", lambda: ("", "", ()))
        case, _, _ = compose_meeting_case_file(
            meeting_id="mtg-1", meeting_code="MT-1", topic="Recent outlook for 2330.TWSE",
            subject_ref=None, evidence_refs=[], attribution_record_id=None, attribution_record=None,
            supplied_case_file=None, tenant_id=TENANT, owners=cf.Owners())
        detail = shape_meeting_detail({"meeting_id": "mtg-1", "case_file": case},
                                      is_operator=True, caller_user_id="op", snapshot_at="2026-12-11T00:00:00Z")
        assert calls == ["mtg-1"] * attempts

    stored = case["groups"]["evidence"]
    probe = _load_probe()
    projected, = probe._case_files({"data": detail})
    evidence, _ = probe._question(projected)
    assert stored["status"] == evidence["status"] == status
    assert len(stored["items"]) == len(evidence["items"]) == count
    for original, visible in zip(stored["items"], evidence["items"]):
        for field in ("item_id", "page_ref", "excerpt"):
            assert visible[field] == original[field]
    assert stored["unavailable"] == evidence["unavailable"]
    refusals = {"missing": "http_401:credential_missing", "extra_detail": "http_401", "denied": "http_403"}
    if outcome in refusals:
        assert stored["unavailable"] == [{"owner": "search_gateway", "reason": refusals[outcome]}]
        assert stored["reason"] == evidence["reason"] == f"search_gateway:{refusals[outcome]}"
    assert stored["truncated"] is evidence["truncated"] is incomplete
    if status == "empty":
        assert stored.get("reason") == evidence.get("reason") == reason
    judgment = probe._judge(projected)
    assert judgment["verdict"] == ("failed" if outcome == "timeout" else "relevant" if count == 3 else "not_relevant")
    assert probe._failure_reason(evidence, judgment) == reason


def test_withheld_excerpts_do_not_imply_an_empty_search():
    from services.control_plane.bff.agora.committee.owner import project_packet
    from services.control_plane.bff.meetings.client import shape_meeting_detail

    case = _question_case_file()
    for item in case["groups"]["evidence"]["items"]:
        item["scope"] = "persona_private"
    packet = project_packet(packet_with(case, persona_ids=("persona-b",)))
    meeting = shape_meeting_detail({"meeting_id": "mtg-1", "case_file": case},
                                   is_operator=True, caller_user_id="op", snapshot_at="2026-12-11T00:00:00Z")
    assert packet["case_files"][0]["private_items_withheld"] == 3
    assert meeting["evidence_search"]["result_count"] == 3
    probe = _load_probe()
    for detail in ({"case_file_view": packet}, meeting):
        projected, = probe._case_files({"data": detail})
        evidence, _ = probe._question(projected)
        assert evidence["items"] == []
        judgment = probe._judge(projected)
        assert judgment["verdict"] == "not_relevant"
        assert probe._failure_reason(evidence, judgment) == "missing_evidence"
