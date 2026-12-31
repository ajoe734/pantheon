"""Real controller/registrar/owner stores, with only OpenClaw HTTP simulated.

These local fixtures are not hosted, model or trading evidence.
"""
from __future__ import annotations

import copy
import json
import threading
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from integrations.openclaw.persona_memory_bridge import DEFAULT_MEMORY_QUERY, materialize_persona_memory_from_api
from integrations.openclaw.persona_ooda_runtime import CycleTurnOutput
from services.control_plane.cron.persona_cron_registrar import AdapterCronRuntime, PersonaCronRegistrar
from services.control_plane.cron.workflows import PERSONA_DAILY_CYCLE_WORKFLOW_ID as WORKFLOW_ID
from services.control_plane.persona.persona_strategy_pool import (
    AppendPoolVersionRequest, PersonaStrategyPoolStore,
)
from services.foundation.reliable_delivery import AtomicJsonRecordStore
from services.persona import persona_cycle_controller as regime_consumer
from services.persona.cron_ooda_closure import append_ooda_packet
from services.persona.harness import HarnessSurface, PersistentHarnessOwner
from services.persona.persona_cycle_controller import (
    CaseFileProposal,
    CycleOwners, PersonaCycleController, packet_identity, read_packets, read_packet_index, run_is_pruned,
)
from services.persona.write_owner import CreatePersonaRequest, PersistentPersonaOwner
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.agora.store import AgoraEvidenceStore
from services.control_plane.bff.agora.dataset_extraction.extractor import AgoraDatasetStore
from services.agora.service import AgoraEvidenceWriteService
from services.control_plane.bff.agora.evidence.router import HumanEvidenceRequest


SURFACE = {
    "identity_inputs": ["Propose only, cite evidence."],
    "guardrails": {"allowed_tools": ["read"], "forbidden_solo_actions": ["admit", "harness_patch"]},
    "consult_policy": [{"action": "admit", "required_roles": ["risk_persona"]}],
    "tool_guidance": {"read": "Read governed evidence."}, "skills": [],
    "workflow": {"cadence_seconds": 86400, "steps": ["observe", "orient", "decide", "act", "learn"]},
    "cycle_thresholds": {"minimum_evidence_count": 1, "minimum_confidence": 0.8},
    "memory_retrieval_policy": {"scopes": ["own_private", "institutional"], "max_items": 8,
                                "minimum_confidence": 0.8},
}
OUTPUT = {"orient": "Insufficient paper market inputs; propose no action.",
          "proposals": [{"kind": "no_action", "reason": "No validated signal", "evidence_refs": [],
                         "none_applicable_reason": "No case-file item bears on staying flat today."}],
          "memory_candidates": []}
TENANT_A = "tenant-a"


def _private(mid, pid, summary, tags):
    return {"memory_id": f"pmem-{mid:08d}-1111-1111-1111-111111111111", "persona_id": pid,
            "memory_type": "strategy_lesson", "content": {"summary": summary, "tags": tags},
            "source_event_type": "postmortem_published", "source_event_id": f"PM-{mid}",
            "written_at": "2026-06-09T01:00:00Z", "write_authority": "incident-svc",
            "relevance_scope": "persona_private", "reuse_count": 0, "tenant_id": TENANT_A}


def _institutional(mid, headline, tags, family):
    return {"entry_id": f"mem-{mid:08d}-1111-1111-1111-111111111111", "knowledge_type": "research_finding",
            "content": {"headline": headline, "body": headline, "tags": tags},
            "source_event_type": "research_task_completed", "source_event_id": f"rt-{mid}",
            "written_at": "2026-04-20T04:00:00Z", "write_authority": "research-svc",
            "scope": "strategy_family", "scope_filter": family, "contributing_persona_ids": [],
            "reuse_count": 0}


@pytest.fixture(scope="module")
def memory_service(tmp_path_factory):
    """The production Memory Plane app over real HTTP; entries go in through its write routes."""
    import importlib
    import os
    import socket
    import time
    import uvicorn
    from services.knowledge import case_file as cf
    tmp = tmp_path_factory.mktemp("memory")
    keys = ("PANTHEON_MEMORY_STORE", "PANTHEON_PERSONA_MEMORY_STORE", "PANTHEON_MEMORY_STORE_BACKEND",
            "PANTHEON_PERSONA_MEMORY_STORE_BACKEND", "PANTHEON_MEMORY_AUTHZ_MODE", "PANTHEON_RUNTIME_AUTH_MODE")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ.update({"PANTHEON_MEMORY_STORE": str(tmp / "inst.json"),
                       "PANTHEON_PERSONA_MEMORY_STORE": str(tmp / "persona.json"),
                       "PANTHEON_MEMORY_STORE_BACKEND": "json", "PANTHEON_PERSONA_MEMORY_STORE_BACKEND": "json",
                       "PANTHEON_MEMORY_AUTHZ_MODE": "local"})
    os.environ.pop("PANTHEON_RUNTIME_AUTH_MODE", None)
    memory = importlib.import_module("services.memory.main")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(memory.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "memory service did not start"
    endpoint = cf.OwnerEndpoint(f"http://127.0.0.1:{port}")
    post = lambda path, body: cf.http_json(endpoint, path, tenant_id=TENANT_A, method="POST", body=body)
    post("/api/memory/entries", _institutional(1, "momentum 2330 sizing institutional lesson",
                                              ["family:momentum", "underlying:2330"], "momentum"))
    post("/api/memory/entries", _institutional(2, "carry 2882 utilisation institutional lesson",
                                              ["family:carry", "underlying:2882"], "carry"))
    post("/api/memory/persona-entries", _private(1, "persona-cycle-test", "ONE-PRIVATE momentum 2330 sizing",
                                                 ["family:momentum", "underlying:2330"]))
    post("/api/memory/persona-entries", _private(2, "persona-cycle-two", "TWO-PRIVATE carry 2882 low utilisation",
                                                 ["family:carry", "underlying:2882", "shortfall:low_risk_budget_utilisation"]))
    # Each persona's private memory matches the OTHER persona's query terms and tags.
    post("/api/memory/persona-entries", _private(3, "persona-cycle-two", "TWO-SECRET momentum 2330 sizing",
                                                 ["family:momentum", "underlying:2330"]))
    post("/api/memory/persona-entries", _private(4, "persona-cycle-test", "ONE-SECRET carry 2882 utilisation",
                                                 ["family:carry", "underlying:2882"]))
    try:
        yield endpoint.base_url
    finally:
        server.should_exit = True
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


@pytest.fixture
def system(tmp_path, monkeypatch, memory_service):
    state = {"jobs": [], "runs": {}, "turns": 0, "outage": False, "paths": [], "answer": OUTPUT,
             "answer_fn": None, "materialize": [], "prompts": {}, "obs": {}, "workspaces": tmp_path / "ws",
             "broker_runs": {}, "users": [], "memory_ids": [], "record_override": None,
             "ensures": [], "agents": {}, "ensure_status": 200}
    broker_path = "/api/openclaw-adapter/agents/persona-tools/runs"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            # Test double of the adapter's per-run record route (the real broker is exercised by the integration test).
            assert self.headers.get("X-Pantheon-Service-Token") == "fixture-adapter-token"
            assert self.path.startswith(broker_path + "/")
            run = state["broker_runs"].get(self.path.rsplit("/", 1)[1])
            override = state["record_override"]
            if override is not None:
                run = override(run)
            status, result = (200, {"status": "ok", "record": run}) if run is not None else (404, {"status": "not_found"})
            raw = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["paths"].append(self.path)
            if self.path == "/api/openclaw-adapter/gateway/cron":
                state.setdefault("methods", []).append(body["method"])
            status = 200
            if self.path == broker_path:
                assert self.headers.get("X-Pantheon-Service-Token") == "fixture-adapter-token"
                assert body["purpose"] == "daily_cycle"
                ref = f"ptr-{len(state['broker_runs']) + 1}"
                state["broker_runs"][ref] = {"run_ref": ref, "persona_id": body["persona_id"], "purpose": body["purpose"],
                                             "session_user": body["session_user"], "run_id": None, "calls": [], "proposals": []}
                status, result = 201, {"status": "ok", "run": {"run_ref": ref}}
            elif self.path == "/api/openclaw-adapter/gateway/cron":
                assert self.headers.get("X-Pantheon-Service-Token") == "fixture-adapter-token"
                method, params = body["method"], body["params"]
                if method == "cron.list":
                    data = {"jobs": copy.deepcopy(state["jobs"]), "hasMore": False}
                elif method == "cron.add":
                    data = {**params, "id": f"job-{len(state['jobs']) + 1}"}
                    state["jobs"].append(data)
                elif method == "cron.update":
                    job = next(j for j in state["jobs"] if j["id"] == params["id"])
                    job.update(params["patch"])
                    data = job
                elif method == "cron.remove":
                    state["jobs"] = [j for j in state["jobs"] if j["id"] != params["id"]]
                    data = {"removed": True}
                elif method == "cron.runs":
                    data = {"entries": copy.deepcopy(state["runs"].get(params["id"], [])), "hasMore": False}
                else:
                    raise AssertionError(method)
                result = {"status": "ok", "data": data}
            elif self.path == "/api/openclaw-adapter/agents/persona/ensure":
                assert self.headers.get("X-Pantheon-Service-Token") == "fixture-adapter-token"
                assert self.headers.get("Idempotency-Key") and self.headers.get("X-Request-Id")
                state["ensures"].append(body)
                pid = body["persona"]["persona_id"]
                if state["ensure_status"] != 200:
                    status, result = state["ensure_status"], {"status": "upstream_unavailable"}
                else:
                    created = pid not in state["agents"]
                    state["agents"][pid] = True
                    status = 201 if created else 200
                    result = {"status": "ok", "agent": {"agent_id": pid, "status": "created" if created else "unchanged"}}
            elif self.path == "/api/openclaw-adapter/agents/persona/memory/materialize":
                # The real bridge against the real Memory Plane, with the request's own query.
                state["materialize"].append(body)
                materialized = materialize_persona_memory_from_api(
                    memory_api_url=memory_service, persona_id=body["persona_id"],
                    workspace=str(state["workspaces"] / body["persona_id"]), query=body["query"], tags=body["tags"])
                result = {"status": "ok", "memory": materialized.to_dict()}
            elif self.path == "/v1/responses":
                state["turns"] += 1
                pid = body["model"].split("/", 1)[1]
                if pid == 'persona-cycle-test':
                    if "Observe:\n" in body["input"]:
                        sent_observe = json.loads(body["input"].split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
                        assert sent_observe["harness_version"] == 1
                    else:
                        assert '"harness_version": 1' in body["input"]
                state["prompts"][pid] = body["input"]
                status = 503 if state["outage"] else 200
                answer = state["answer_fn"](pid, body["input"]) if state["answer_fn"] else state["answer"]
                state["users"].append(body.get("user"))
                reg = next((r for r in state["broker_runs"].values() if r["session_user"] == body.get("user")), None)
                if reg is not None and not state["outage"] and answer is not None:
                    # What the gateway plugin and broker would record: memory reads, then one call per proposal.
                    reg["run_id"] = f"gw-run-{state['turns']}"
                    if state["memory_ids"]:
                        reg["calls"].append({"tool": "persona_memory_recall", "outcome": "ok",
                                             "canonical_ids": list(state["memory_ids"])})
                    for proposal in answer.get("proposals", []):
                        try:
                            CaseFileProposal.model_validate(proposal)
                            assert bool(proposal.get("case_file_item_ids")) != bool(proposal.get("none_applicable_reason"))
                        except Exception:  # the broker refuses it; nothing is recorded as a proposal
                            reg["calls"].append({"tool": "persona_proposal_submit", "outcome": "refused", "canonical_ids": []})
                            continue
                        reg["calls"].append({"tool": "persona_proposal_submit", "outcome": "recorded", "canonical_ids": []})
                        reg["proposals"].append(proposal)
                # The text reply is deliberately not the proposal channel any more.
                result = {"id": f"gw-run-{state['turns']}", "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": "Cycle done."}]}]}
            else:
                raise AssertionError(self.path)
            stalled = self.path == "/v1/responses" and bool(state.get("before_response"))
            if stalled:
                state["before_response"]()
            raw = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except BrokenPipeError:
                if not stalled:
                    raise

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("OPENCLAW_GATEWAY_URL", base)
    monkeypatch.setenv("OPENCLAW_GATEWAY_TOKEN", "fixture-gateway-token")
    owner = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    owner.create(CreatePersonaRequest(actor_id="fixture-operator", persona_id="persona-cycle-test",
        name="Cycle", mandate="Consult only", tenant_id="tenant-a", workspace_ref="/fixture/persona-cycle-test"))
    raw = owner._records.get("persona-cycle-test")
    assert owner._records.compare_and_set("persona-cycle-test", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    PersistentHarnessOwner(owner).initialize("persona-cycle-test", HarnessSurface.model_validate(SURFACE), "fixture-operator")
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "control-plane" / "persona"))
    # Approved registry and telemetry owner fixtures, persisted through real
    # record/projection stores. They are test inputs, not generated gate proof.
    entries = AtomicJsonRecordStore(tmp_path / "registry.json")
    checksum = "sha256:" + "a" * 64
    entry = {"registry_id": "artifact-cycle", "artifact_state": "approved", "checksum": checksum,
             "owner_tenant": "tenant-a", "approval_decision_id": "fixture-baseline", "approved_at": "2026-11-01T00:00:00Z",
             "metadata": {"persona_id": "persona-cycle-test", "execution_context": "paper",
                          "persona_capital_binding_id": "pcb-cycle",
                          "strategy_artifact": {"strategy_id": "momentum", "parameters": {"symbols": ["2330.TW"]}}}}
    assert entries.compare_and_set("artifact-cycle", None, entry)[0]
    pool = PersonaStrategyPoolStore(AtomicJsonRecordStore(tmp_path / "pools.json"),
        registry_reader=lambda rid, tenant: entries.get(rid), owner_lister=lambda pid, tenant: entries.list_all())
    pool.seed_from_owner_records("persona-cycle-test", "tenant-a", actor_id="fixture-operator")
    telemetry = RuntimeSummaryProjectionStore(path=str(tmp_path / "telemetry.json"))
    book = {"member_id": "artifact-cycle", "checksum": checksum,
            "source_ref": "fixture:owner-book", "since_inception": True,
            "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional",
            "dates": [(date(2026, 10, 1) + timedelta(days=i)).isoformat() for i in range(30)],
            "returns": [.001, -.0005] * 15}
    assert telemetry.project_event({"event_id": "fixture-telemetry", "event_type": "heartbeat",
        "created_at": datetime.now(timezone.utc).isoformat(), "tenant_id": "tenant-a", "runtime_id": "runtime-cycle",
        "deployment_stage": "paper", "binding_id": "rb-cycle", "persona_capital_binding_id": "pcb-cycle",
        "capital_pool_id": "pool-cycle", "artifact_id": "artifact-cycle", "metrics": {"heartbeat": 1},
        "metadata": {"member_virtual_books": [book]}})
    state["telemetry"] = telemetry
    state["entries"] = entries
    state["pool_store"] = pool
    state["book"] = book
    owners = CycleOwners(owner, pool, env={"PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL": base,
                                         "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN": "fixture-adapter-token",
                                         "PANTHEON_MEMORY_API_URL": memory_service},
                         telemetry_reader=lambda tenant: [
                             {**row, "pool_observations": state["obs"].get(row["persona_capital_binding_id"], [])}
                             for row in telemetry.list(tenant_id=tenant)],
                         feedback_owner=AgoraEvidenceStore(AgoraDatasetStore(backend="memory")))
    registrar = PersonaCronRegistrar(AdapterCronRuntime(base, service_token="fixture-adapter-token"))
    controller = PersonaCycleController(registrar, owners, store_path=tmp_path / "packets.jsonl")
    thread.start()
    try:
        yield controller, state, owner, pool
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        assert not thread.is_alive()


def run(number, status="ok"):
    return {"runId": f"run-{number}", "runAtMs": 1794477600000 + number * 86400000,
            "jobId": "job-1", "status": status}


@pytest.fixture
def meeting_turn_system(system, tmp_path, monkeypatch):
    # Reuse the existing Research/CAS HTTP contract fixture; import after module
    # loading because that fixture itself reuses this file's normal cron system.
    from services.persona.test_meeting_action_execution import action_system
    yield from action_system.__wrapped__(system, tmp_path, monkeypatch)


@pytest.mark.parametrize("fault,reason", [
    ("none", None),
    ("deadline", "agent_turn_timeout"),
    ("late_reply", "agent_turn_timeout"),
    ("aborted", "agent_turn_timeout"),
    ("cancelled", "turn_aborted"),
    ("incomplete", "turn_incomplete"),
    ("transport", "turn_transport_unavailable"),
    ("run", "tool_record_unavailable:tool_record_ambiguous"),
    ("persona", "tool_record_unavailable:tool_record_ambiguous"),
    ("run_ref", "tool_record_unavailable:tool_record_ambiguous"),
    ("citation", "case_file_citation_invalid"),
])
def test_normal_daily_multi_action_turn_completion_and_safe_failure(meeting_turn_system, monkeypatch, fault, reason):
    from integrations.openclaw import persona_ooda_runtime as runtime
    from services.persona.persona_cycle_controller import DAILY_CYCLE_TURN_SECONDS, cycle_health
    from services.persona.test_meeting_action_execution import ticket, propose
    controller, gateway, owner, cap, research = meeting_turn_system
    persona = owner.list_json()[0]
    second = ticket(2)
    research["tickets"][second["ticket_id"]] = second
    tids = list(research["tickets"])
    proposals = []
    for tid in tids:
        propose(gateway, tid)
        proposals.extend(copy.deepcopy(gateway["answer"]["proposals"]))
    proposals.append(copy.deepcopy(OUTPUT["proposals"][0]))
    if fault == "citation":
        proposals[1]["case_file_item_ids"] = ["facts:foreign-ticket"]
    gateway["answer"] = {"proposals": proposals}
    clock = [0.0]
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    original = runtime._default_post
    budgets = []

    def post(url, body, headers, timeout):
        budgets.append(timeout)
        raw = original(url, body, headers, timeout)  # HTTP records all proposals before outcome
        clock[0] += 165 if fault != "late_reply" else timeout + 1
        if fault == "deadline":
            raise TimeoutError("SECRET provider token")
        if fault == "transport":
            raise OSError("SECRET provider URL")
        data = json.loads(raw)
        if fault in {"aborted", "cancelled", "incomplete"}:
            data["status"] = fault
            data["error"] = None
        if fault == "run":
            data["id"] = "another-host-run"
        return json.dumps(data).encode()

    monkeypatch.setattr(runtime, "_whole_turn_post", post)
    if fault in {"persona", "run_ref"}:
        key = "persona_id" if fault == "persona" else "run_ref"
        gateway["record_override"] = lambda rec: {**rec, key: "foreign"}
    # Actual normal entry: registrar -> terminal cron -> consume -> turn -> broker -> owners -> packet.
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    report = controller.reconcile_once()
    packet, = read_packets(controller.path).values()
    cycle = packet["persona_cycle"]
    assert budgets == [DAILY_CYCLE_TURN_SECONDS] == [180.0]
    record, = gateway["broker_runs"].values()
    assert len(record["proposals"]) == 3  # authenticated proposals are not owner execution
    assert cycle["failure_reason"] == reason
    assert "SECRET" not in json.dumps(packet)
    assert not packet["act"]["live_capital_side_effects"]
    if reason is None:
        assert packet["status"] == "closed" and cycle["turn"]["elapsed_ms"] == 165000
        assert len(research["notes"]) == len(research["commands"]) == 2
    else:
        assert not research["notes"] and not research["commands"]
        assert not cycle.get("meeting_action_attempts") and not cycle.get("decisions")
        assert all(t["revision"] == 0 and t["action_state"] == "open" for t in research["tickets"].values())
        assert cycle_health(packet)["failure_reason"] == reason
        assert report["failures"][0]["reason"] == reason
    controller.reconcile_once()  # ambiguous/failed run is terminal; no second paid turn
    assert len(budgets) == 1
    # Next ordinary day's run uses unchanged original tickets; no broker-log replay.
    gateway["record_override"] = None
    monkeypatch.setattr(runtime, "_whole_turn_post", original)
    gateway["answer"] = {"proposals": proposals if reason else OUTPUT["proposals"]}
    if fault == "citation":
        proposals[1]["case_file_item_ids"] = [f"facts:meeting_action_ticket:{tids[1]}"]
    later = controller.consume_run(persona, "job-1", run(2))
    assert later["persona_cycle"]["failure_reason"] is None
    assert len(research["notes"]) == len(research["commands"]) == 2
    controller.consume_run(persona, "job-1", run(2))
    assert gateway["turns"] == 2
    assert len(research["notes"]) == len(research["commands"]) == 2


@pytest.mark.parametrize("internal_type_error", [False, True])
def test_injected_daily_runner_keeps_contract_and_is_never_retried(system, internal_type_error):
    controller, gateway, owner, pool = system
    original = controller.turn_runner
    calls = []

    def injected(pid, prompt, session_user=None):
        calls.append((pid, session_user))
        if internal_type_error:
            raise TypeError("internal runner defect")
        return original(pid, prompt, session_user=session_user)

    controller.turn_runner = injected
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert len(calls) == 1 and calls[0][1].startswith("daily-cycle-")
    reason = packet["persona_cycle"]["failure_reason"]
    assert reason == ("agent_turn_or_schema_unavailable:TypeError" if internal_type_error else None)
    assert gateway["turns"] == (0 if internal_type_error else 1)


def test_actual_http_deadline_after_broker_proposals_never_writes_or_retries(meeting_turn_system, monkeypatch):
    from services.persona import persona_cycle_controller as module
    from services.persona.test_meeting_action_execution import ticket, propose
    controller, gateway, owner, cap, research = meeting_turn_system
    persona = owner.list_json()[0]
    second = ticket(2)
    research["tickets"][second["ticket_id"]] = second
    proposals = []
    for tid in research["tickets"]:
        propose(gateway, tid)
        proposals.extend(copy.deepcopy(gateway["answer"]["proposals"]))
    gateway["answer"] = {"proposals": proposals + OUTPUT["proposals"]}
    recorded, release = threading.Event(), threading.Event()

    def stall():
        recorded.set()  # all three tool proposals have been recorded before waiting for the final reply
        assert release.wait(5)

    gateway["before_response"] = stall
    monkeypatch.setattr(module, "DAILY_CYCLE_TURN_SECONDS", 0.1)
    try:
        packet = controller.consume_run(persona, "job-1", run(1))
        assert recorded.is_set()
        assert len(next(iter(gateway["broker_runs"].values()))["proposals"]) == 3
        assert packet["persona_cycle"]["failure_reason"] == "agent_turn_timeout"
        assert not packet["persona_cycle"].get("meeting_action_attempts")
        assert not research["notes"] and not research["commands"]
        assert controller.consume_run(persona, "job-1", run(1)) == packet
        assert gateway["turns"] == 1
    finally:
        release.set()
        gateway["before_response"] = None
    assert all(t["revision"] == 0 and t["action_state"] == "open" for t in research["tickets"].values())
    monkeypatch.setattr(module, "DAILY_CYCLE_TURN_SECONDS", 180.0)
    later = controller.consume_run(persona, "job-1", run(2))
    assert later["persona_cycle"]["failure_reason"] is None
    assert len(research["notes"]) == len(research["commands"]) == 2
    controller.consume_run(persona, "job-1", run(2))
    assert gateway["turns"] == 2
    assert len(research["notes"]) == len(research["commands"]) == 2


def _stateful(gateway, at, status="ok"):
    gateway["jobs"][0]["state"] = {"lastRunAtMs": at, "lastRunStatus": status}


def _calls(gateway, since):
    return gateway["methods"][since:]


@pytest.mark.parametrize("identity", [
    {"persona_class": "consult_panel"}, {"persona_class": "agora_servant"},
    {"persona_class": "agora_advisor"}, {"origin": "private_servant"},
    {"origin": "agora_advisor"}, {"owner_scope": "user_private"},
    {"consult_policy_id": "consult-panel.non-trading"},
    {"agora_user_id": "u", "execution_authority": "none"},
])
@pytest.mark.parametrize("lifecycle", ["paper_owner", "paper_running"])
def test_advisory_paper_owner_removed_before_run_without_book_mutation(system, monkeypatch, identity, lifecycle):
    controller, gateway, owner, pool = system
    # An existing daily job and terminal run survive from before classification.
    assert controller.reconcile_once()["eligible_count"] == 1
    since = len(gateway["methods"])
    gateway["runs"]["job-1"] = [run(1)]
    pid = "persona-cycle-test"
    old = owner._records.get(pid)
    advisory = {**old, "metadata": {**old.get("metadata", {}), **identity}}
    assert owner._records.compare_and_set(pid, old, advisory)[0]
    owner_before = copy.deepcopy(owner._records.get(pid))
    before = {**owner_before, "lifecycle_state": lifecycle}
    if lifecycle == "paper_running":
        # The controller also accepts this legacy read shape; current owner
        # writes allow paper_owner, so replay it at the owner read boundary.
        monkeypatch.setattr(controller.owners, "personas", lambda: [before])
    pool_before = copy.deepcopy(pool._records.list_all())
    telemetry_before = copy.deepcopy(gateway["telemetry"].list(tenant_id=TENANT_A))
    assert not regime_consumer.is_daily_cycle_persona(before)
    report = controller.reconcile_once()
    assert report["excluded"] == [{"persona_id": pid, "reason": "persona_not_enrolled_for_daily_execution"}]
    assert report["jobs"] == {} and report["personas"] == {} and report["failures"] == []
    assert not gateway["jobs"]
    assert "cron.runs" not in _calls(gateway, since)
    with pytest.raises(ValueError, match="persona_not_enrolled_for_daily_execution"):
        controller.consume_run(before, "job-1", run(1))
    assert not read_packets(controller.path) and not controller.path.exists()
    assert gateway["ensures"] == [] and gateway["turns"] == 0
    assert owner._records.get(pid) == owner_before
    assert pool._records.list_all() == pool_before
    assert gateway["telemetry"].list(tenant_id=TENANT_A) == telemetry_before


def test_metadata_free_trading_persona_still_runs(system):
    controller, gateway, owner, _ = system
    persona = owner._records.get("persona-cycle-test")
    assert not persona.get("metadata", {}).get("persona_class")
    assert regime_consumer.is_daily_cycle_persona(persona)
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    report = controller.reconcile_once()
    assert report["excluded"] == [] and report["failures"] == []
    assert len(gateway["ensures"]) == len(read_packets(controller.path)) == 1


def test_poll_budget_idle_pass_is_one_call_and_runs_read_only_on_change(system):
    controller, gateway, _, _ = system
    controller.reconcile_once()
    _stateful(gateway, 1, "ok")
    gateway["runs"]["job-1"] = [run(1)]
    n = len(gateway["methods"])
    assert controller.reconcile_once()["failures"] == []  # no watermark yet: reads runs once
    assert _calls(gateway, n).count("cron.runs") == 1
    n = len(gateway["methods"])
    idle = controller.reconcile_once()
    assert _calls(gateway, n) == ["cron.list"]
    assert idle["personas"]["persona-cycle-test"]["stage"] == "closed"
    _stateful(gateway, 2, "ok")
    gateway["runs"]["job-1"].insert(0, run(2))
    n = len(gateway["methods"])
    controller.reconcile_once()
    assert _calls(gateway, n) == ["cron.list", "cron.runs"]
    assert gateway["turns"] == 2


def test_poll_budget_restart_without_watermark_reads_runs_once(system):
    controller, gateway, _, _ = system
    controller.reconcile_once()
    _stateful(gateway, 1)
    gateway["runs"]["job-1"] = [run(1)]
    controller.reconcile_once()
    restarted = PersonaCycleController(controller.registrar, controller.owners, store_path=controller.path)
    n = len(gateway["methods"])
    restarted.reconcile_once()
    assert _calls(gateway, n).count("cron.runs") == 1
    assert gateway["turns"] == 1


def test_poll_budget_payload_without_state_falls_back_to_runs_every_pass(system):
    controller, gateway, _, _ = system
    controller.reconcile_once()
    n = len(gateway["methods"])
    controller.reconcile_once()
    controller.reconcile_once()
    assert _calls(gateway, n).count("cron.runs") == 2


def test_poll_interval_default_and_env_override():
    from services.persona.persona_cycle_controller import controller_interval_seconds
    assert controller_interval_seconds({}) == 120.0
    assert controller_interval_seconds({"PANTHEON_PERSONA_CYCLE_POLL_SECONDS": "45"}) == 45.0
    assert controller_interval_seconds({"PANTHEON_PERSONA_CYCLE_POLL_SECONDS": "x"}) == 120.0


def test_two_consecutive_cron_cycles_duplicate_provider_outage_and_restart(system):
    controller, gateway, owner, _ = system
    initial = controller.reconcile_once()
    assert initial["failures"] == []
    assert len(gateway["jobs"]) == 1
    assert gateway["jobs"][0]["schedule"]["expr"] == "0 10 * * 1-5"
    for number in (1, 2):
        gateway["runs"]["job-1"] = [run(number), *gateway["runs"].get("job-1", [])]
        result = controller.reconcile_once()
        assert result["failures"] == []
        assert result["personas"]["persona-cycle-test"]["stage"] == "closed"
        controller.reconcile_once()
        assert gateway["turns"] == number
    restarted = PersonaCycleController(controller.registrar, controller.owners, store_path=controller.path)
    restarted.reconcile_once()
    assert gateway["turns"] == 2
    gateway["outage"] = True
    gateway["runs"]["job-1"].insert(0, run(3))
    failed = restarted.reconcile_once()
    assert failed["personas"]["persona-cycle-test"]["stage"] == "observing"
    assert failed["personas"]["persona-cycle-test"]["status"] == "failed"
    restarted.reconcile_once()
    assert gateway["turns"] == 3
    packets = read_packets(controller.path)
    assert len(packets) == 3
    assert all(p["tenant_id"] == "tenant-a" and not p["act"]["live_capital_side_effects"] for p in packets.values())
    assert not any(any(word in path for word in ("broker", "order", "capital")) for path in gateway["paths"])


def test_registration_repairs_duplicates_drift_and_orphans_preserves_first_evaluation(system):
    controller, state, owner, _ = system
    controller.reconcile_once()
    original = copy.deepcopy(state["jobs"][0])
    state["jobs"][0]["schedule"]["expr"] = "* * * * *"
    state["jobs"].append({**copy.deepcopy(original), "id": "duplicate"})
    orphan = copy.deepcopy(original)
    event = json.loads(orphan["payload"]["text"])
    event["persona_id"] = "removed-persona"
    orphan.update(id="orphan", payload={"kind": "systemEvent", "text": json.dumps(event)})
    state["jobs"].append(orphan)
    controller.registrar.register_for_persona("persona-cycle-test", workflow_ids=["pantheon.persona.first-evaluation", "pantheon.review"])
    report = controller.reconcile_once()
    assert report["failures"] == []
    events = [json.loads(j["payload"]["text"]) for j in state["jobs"]]
    assert sorted(e["workflow_id"] for e in events) == [WORKFLOW_ID, "pantheon.persona.first-evaluation"]
    assert len([j for j in state["jobs"] if j["schedule"]["expr"] == "0 10 * * 1-5"]) == 1


def test_concurrent_run_consumers_buy_only_one_turn(system):
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    with ThreadPoolExecutor(max_workers=2) as executor:
        packets = list(executor.map(lambda _: controller.consume_run(persona, "job-1", run(1)), range(2)))
    assert packets[0] == packets[1]
    assert state["turns"] == 1
    assert len(read_packets(controller.path)) == 1


def test_pruned_run_is_never_consumed_again_and_store_stays_bounded(system):
    from datetime import datetime, timedelta, timezone
    controller, state, owner, _ = system
    controller.path = controller.path.with_suffix(".json")  # hosted shape: single JSON document
    persona = owner.list_json()[0]
    first = controller.consume_run(persona, "job-1", run(1))
    turns = state["turns"]
    records = json.loads(controller.path.read_text())
    for record in records:
        record["recorded_at"] = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    controller.path.write_text(json.dumps(records))
    controller.consume_run(persona, "job-1", run(2))  # write-time prune of run 1
    index = read_packet_index(controller.path)
    assert first["packet_id"] not in index["identities"]
    assert run_is_pruned(index, "job-1", run(1))
    assert not run_is_pruned(index, "job-1", run(3))
    before = state["turns"]
    stub = controller.consume_run(persona, "job-1", run(1))
    assert stub["persona_cycle"]["pruned"] is True
    assert state["turns"] == before and before >= turns
    assert first["packet_id"] not in read_packets(controller.path)
    # the persisted cycle packet carries no embedded series
    assert "quarter_equity_observations" not in controller.path.read_text()


def test_restart_does_not_retry_an_uncertain_provider_or_risk_attempt(system):
    controller, state, owner, _ = system
    persona = owner.list_json()[0]

    class ProcessDeath(BaseException):
        pass

    def interrupted(*args, **kwargs):
        raise ProcessDeath()

    controller.turn_runner = interrupted
    with pytest.raises(ProcessDeath):
        controller.consume_run(persona, "job-1", run(1))
    restarted = PersonaCycleController(controller.registrar, controller.owners, store_path=controller.path)
    packet = restarted.consume_run(persona, "job-1", run(1))
    assert packet["status"] == "observing"
    assert packet["persona_cycle"]["failure_reason"] == "interrupted_cycle_outcome_unknown"
    assert state["turns"] == 0


def test_schema_failure_stops_at_observing_and_never_executes_model_commands(system):
    controller, state, owner, _ = system
    state["answer"] = {**OUTPUT, "proposals": [{"kind": "broker_order", "parameters": {"symbol": "2330"}}]}
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["status"] == "observing"
    # The broker refuses the invalid proposal; with nothing recorded there is no proposal and no retry from text.
    assert packet["persona_cycle"]["failure_reason"] == "tool_record_unavailable:no_proposal_submitted"
    assert state["turns"] == 1 and "decisions" not in packet["persona_cycle"]


def test_trading_pool_risk_owner_runs_when_observe_and_agent_are_unavailable(system):
    controller, state, owner, pool = system
    persona = {**owner.list_json()[0], "lifecycle_state": "paper_owner"}
    # Drop a required Observe input while keeping actual telemetry/risk books.
    raw = owner._records.get(persona["persona_id"])
    owner._records.compare_and_set(persona["persona_id"], raw, {**raw, "metadata": {}})
    persona = owner.list_json()[0]
    packet = controller.consume_run(persona, "job-1", run(1))
    assert packet["status"] == "observing"
    assert packet["persona_cycle"]["risk_result"]["receipt_ref"].endswith("/versions/2")
    assert len(pool.versions(persona["persona_id"], persona["tenant_id"])) == 2
    assert state["turns"] == 0
    controller.consume_run(persona, "job-1", run(1))
    assert len(pool.versions(persona["persona_id"], persona["tenant_id"])) == 2


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_packet_claim_storage_replays_both_hosted_shapes(system, tmp_path, suffix):
    controller, state, owner, _ = system
    controller.path = tmp_path / ("shape" + suffix)
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert read_packets(controller.path)[packet["packet_id"]] == packet
    controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert state["turns"] == 1


def test_run_identity_is_tenant_scoped_and_requires_real_identity(system):
    _, _, owner, _ = system
    persona = owner.list_json()[0]
    assert packet_identity(persona, "job-1", run(1)) != packet_identity({**persona, "tenant_id": "tenant-b"}, "job-1", run(1))
    with pytest.raises(ValueError):
        packet_identity(persona, "job-1", {"status": "ok"})


def test_human_teaching_refs_use_actual_owner_consent_and_scope_without_private_content(system):
    controller, _, owner, _ = system
    evidence_owner = controller.owners.feedback_owner
    service = AgoraEvidenceWriteService(evidence_owner)
    now = datetime.now(timezone.utc)
    for eid, tenant, pid in (("own", "tenant-a", "persona-cycle-test"),
                              ("foreign", "tenant-b", "persona-cycle-test"),
                              ("other-persona", "tenant-a", "another-persona")):
        service.submit("signal_feedback", HumanEvidenceRequest(
            evidence_id=eid, persona_id=pid, subject_ref="signal://fixture",
            content={"text": "Private human correction"}, captured_at=now, consent_granted=True),
            scope=SimpleNamespace(roles=["operator"], operator_id="human", user_id="human", tenant_id=tenant),
            idempotency_key=eid, admitted_at=now.isoformat())
    refs = evidence_owner.cycle_references(tenant_id="tenant-a", persona_id="persona-cycle-test")
    assert [r["evidence_id"] for r in refs] == ["own"]
    assert all(set(r) == {"evidence_id", "created_at"} for r in refs)
    assert evidence_owner.cycle_references(tenant_id="tenant-a", persona_id="persona-cycle-test", since=now + timedelta(seconds=1)) == []
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["observe"]["human_feedback_refs"] == ["/bff/agora/human-evidence/own"]
    assert "Private human correction" not in json.dumps(packet)


def test_teaching_cursor_preserves_same_timestamp_remainder(system):
    controller, _, owner, _ = system
    evidence_owner = controller.owners.feedback_owner
    service = AgoraEvidenceWriteService(evidence_owner)
    now = datetime.now(timezone.utc)
    for number in range(101):
        eid = f"same-time-{number:03d}"
        service.submit("signal_feedback", HumanEvidenceRequest(
            evidence_id=eid, persona_id="persona-cycle-test", subject_ref="signal://fixture",
            content={"text": "Learning fixture"}, captured_at=now, consent_granted=True),
            scope=SimpleNamespace(roles=["operator"], operator_id="human", user_id="human", tenant_id="tenant-a"),
            idempotency_key=eid, admitted_at=now.isoformat())
    # Model a transaction whose admissions share one database timestamp.
    for row in evidence_owner.inbox._inbox.values():
        row["created_at"] = now.isoformat()
    first = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert len(first["observe"]["human_feedback_refs"]) == 100
    assert first["persona_cycle"]["observe_bundle"]["human_feedback"]["status"] == "truncated"
    second = controller.consume_run(owner.list_json()[0], "job-1", run(2))
    assert second["observe"]["human_feedback_refs"] == ["/bff/agora/human-evidence/same-time-100"]


def test_management_cycle_health_and_private_packet_tenant_fencing(system):
    from services.control_plane.bff.core.owner_reads import selected_tenant
    from services.control_plane.bff.loop_inventory import list_loop_health_entries, project_persona_cycle_health
    from services.control_plane.bff.ports.ooda_management import OodaPacketsPort
    controller, _, owner, _ = system
    persona = owner.list_json()[0]
    packet = controller.consume_run(persona, "job-1", run(1))
    assert len(list_loop_health_entries()) == 12
    assert project_persona_cycle_health(persona, [packet])["stage"] == "closed"
    assert project_persona_cycle_health({**persona, "tenant_id": "tenant-b"}, [packet])["status"] == "unobserved"
    port = OodaPacketsPort(records_provider=lambda: [packet])
    for tenant, count in ((None, 0), ("tenant-b", 0), ("tenant-a", 1)):
        token = selected_tenant.set(tenant)
        try:
            assert len(port.list_ooda_packets()) == count
        finally:
            selected_tenant.reset(token)


@pytest.mark.parametrize("authorization,requested_tenant,visible", [
    ("Bearer reader:viewer:mfa::tenant-a", None, True),
    ("Bearer reader:viewer:mfa::tenant-b", "tenant-a", False),
    ("Bearer reader:viewer:mfa", None, False),
    ("Bearer reader:viewer:mfa", "tenant-a", False),
    ("Bearer reader:viewer:mfa::tenant-b", None, False),
])
def test_private_packet_routes_do_not_trust_foreign_tenant_header(
    system, authorization, requested_tenant, visible,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.control_plane.bff.core.owner_reads import OwnerReadContextMiddleware
    from services.control_plane.bff.control_loops.router import create_control_loops_router
    from services.control_plane.bff.ports.ooda_management import OodaPacketsPort
    controller, _, owner, _ = system
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    app = FastAPI()
    app.add_middleware(OwnerReadContextMiddleware)
    app.include_router(create_control_loops_router(read_surface=OodaPacketsPort(records_provider=lambda: [packet])))
    with TestClient(app) as client:
        headers = {"Authorization": authorization}
        if requested_tenant:
            headers["X-Tenant-Id"] = requested_tenant
        listing = client.get("/bff/ooda/packets", headers=headers)
        assert listing.status_code == 200
        assert [p["packet_id"] for p in listing.json()["items"]] == ([packet["packet_id"]] if visible else [])
        detail = client.get("/bff/ooda/packets/" + packet["packet_id"], headers=headers)
        # Existing detail routes return an unavailable envelope for a missing
        # record. The private payload must be absent from that envelope.
        assert detail.status_code == 200
        if not visible:
            data = detail.json()["data"]
            assert set(data) == {"id", "status", "readSurface", "message"}
            assert data["status"] == "degraded"
        assert ("persona_cycle" in (detail.json().get("data") or {})) == visible
        # A rejected request cannot leave tenant admission in a later request.
        unscoped = client.get("/bff/ooda/packets", headers={"Authorization": "Bearer reader:viewer:mfa"})
        assert unscoped.json()["items"] == []


@pytest.mark.parametrize("enabled", [False, True])
def test_deployed_persona_lifespan_consumes_cycle_and_stops(system, monkeypatch, enabled):
    """Real app/controller/SDK startup; only HTTP and the DB write boundary are fixtures."""
    import importlib
    import importlib.util
    import sys
    from fastapi.testclient import TestClient
    import services.persona.write_owner as write_owner

    controller, state, owner, pool = system
    persona = owner._records.get("persona-cycle-test")
    assert owner._records.compare_and_set("persona-cycle-test", persona,
        {**persona, "lifecycle_state": "consultable", "strategy_family": "momentum"})[0]
    state["runs"]["job-1"] = [run(1)]
    base = controller.owners.env["PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL"]
    for key, value in {
        "PERSONA_DAILY_CYCLE_ENABLED": str(enabled).lower(),
        "PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL": base,
        "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN": "fixture-adapter-token",
        "PANTHEON_BFF_OODA_PACKET_STORE": str(controller.path),
        "DATABASE_URL": "postgresql://unused-fixture/no-network",
        "PANTHEON_MEMORY_API_URL": controller.owners.env["PANTHEON_MEMORY_API_URL"],
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(write_owner, "build_persona_owner", lambda: owner)
    records = []
    written = threading.Event()

    async def capture_record(self, record):
        records.append(copy.deepcopy(record))
        written.set()

    store_module = importlib.import_module("services.loop-control.store")
    monkeypatch.setattr(store_module.LoopControllerStore, "upsert_record", capture_record)
    path = Path(__file__).resolve().parents[1] / "control-plane/persona/main.py"
    spec = importlib.util.spec_from_file_location("persona_daily_cycle_lifespan_test", path)
    service = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, service)
    spec.loader.exec_module(service)
    monkeypatch.setattr(service, "POOL_STORE", pool)
    with TestClient(service.app) as client:
        assert client.get("/healthz").status_code == 200
        if enabled:
            assert written.wait(timeout=10), "controller did not publish its first reconciliation"
        else:
            assert state["paths"] == []
    # Exiting the actual lifespan awaits the controller and releases its task.
    assert state["turns"] == int(enabled)
    assert len(records) == int(enabled)
    if enabled:
        packet = next(iter(read_packets(controller.path).values()))
        assert packet["status"] == "closed"
        assert records[0]["tenant_id"] == "tenant-a"
        assert records[0]["loop_id"] == "per_persona_ooda"
        assert records[0]["controller_name"] == "persona_cycle_controller"
        assert records[0]["payload"]["persona_cycle_health"]["persona-cycle-test"]["last_packet_id"] == packet["packet_id"]
        # RC2: the consumed run and the successful cycle are now visible (they were always NULL).
        assert records[0]["last_tick_at"] and records[0]["last_success_at"]
        assert records[0]["payload"]["daily_cycle_jobs"]["persona-cycle-test"]


def test_provider_outage_still_removes_member_using_real_deterministic_drawdown_rule(system):
    controller, state, owner, pool = system
    book = {**state["book"], "returns": [.001, -.0005] * 14 + [.001, -.2]}
    state["telemetry"].project_event({"event_id": "drawdown-event", "event_type": "heartbeat",
        "created_at": datetime.now(timezone.utc).isoformat(), "tenant_id": "tenant-a", "runtime_id": "runtime-cycle",
        "deployment_stage": "paper", "binding_id": "rb-cycle", "persona_capital_binding_id": "pcb-cycle",
        "capital_pool_id": "pool-cycle", "artifact_id": "artifact-cycle", "metrics": {"heartbeat": 1},
        "metadata": {"member_virtual_books": [book]}})
    state["outage"] = True
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["status"] == "observing"
    assert state["turns"] == 1
    member = pool.current("persona-cycle-test", "tenant-a")["members"][0]
    assert member["stage"] == "removed"
    assert member["risk_weight"] == 0
    assert member["removal_reason"] == "own_high_water_drawdown"


class _StubLessonRegistrar:
    """Test double for the memory service lesson registry (these tests do not exercise registration)."""
    configured = True

    def register(self, candidates, authorization):
        return {"registered": [c["lesson_candidate_id"] for c in candidates], "already_registered": []}


@pytest.fixture(autouse=True)
def _stub_lesson_registrar(monkeypatch):
    import services.persona.write_owner as write_owner
    monkeypatch.setattr(write_owner, "MemoryLessonRegistrar", _StubLessonRegistrar)


# --- decision-specific retrieval and case files (PERSONA-CYCLE-CASE-FILE-20261113) ---------------

def _add_second_persona(state, owner, pool):
    """A second persona with its own family, underlying, binding and a low-utilisation pool window."""
    checksum = "sha256:" + "b" * 64
    entry = {"registry_id": "artifact-two", "artifact_state": "approved", "checksum": checksum,
             "owner_tenant": TENANT_A, "approval_decision_id": "fixture-baseline-two", "approved_at": "2026-11-01T00:00:00Z",
             "metadata": {"persona_id": "persona-cycle-two", "execution_context": "paper",
                          "persona_capital_binding_id": "pcb-two",
                          "strategy_artifact": {"strategy_id": "carry", "parameters": {"symbols": ["2882.TW"]}}}}
    assert state["entries"].compare_and_set("artifact-two", None, entry)[0]
    owner.create(CreatePersonaRequest(actor_id="fixture-operator", persona_id="persona-cycle-two", name="Two",
        mandate="Consult only", tenant_id=TENANT_A, workspace_ref="/fixture/persona-cycle-two"))
    raw = owner._records.get("persona-cycle-two")
    assert owner._records.compare_and_set("persona-cycle-two", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    PersistentHarnessOwner(owner).initialize("persona-cycle-two", HarnessSurface.model_validate(SURFACE), "fixture-operator")
    # The fixture lister is unfiltered; the real owner lister returns only the persona's own artifacts.
    pool._lister = lambda pid, tenant: [e for e in state["entries"].list_all()
                                        if (e.get("metadata") or {}).get("persona_id") == pid]
    pool.seed_from_owner_records("persona-cycle-two", TENANT_A, actor_id="fixture-operator")
    dates = [(date(2026, 10, 1) + timedelta(days=i)).isoformat() for i in range(30)]
    book = {**state["book"], "member_id": "artifact-two", "checksum": checksum, "dates": dates,
            "returns": [.002, -.001] * 15}
    assert state["telemetry"].project_event({"event_id": "fixture-telemetry-two", "event_type": "heartbeat",
        "created_at": datetime.now(timezone.utc).isoformat(), "tenant_id": TENANT_A, "runtime_id": "runtime-two",
        "deployment_stage": "paper", "binding_id": "rb-two", "persona_capital_binding_id": "pcb-two",
        "capital_pool_id": "pool-two", "artifact_id": "artifact-two", "metrics": {"heartbeat": 1},
        "metadata": {"member_virtual_books": [book]}})
    # Own utilisation of 10% against a 60% floor: a real, known risk-budget shortfall.
    state["obs"]["pcb-two"] = [{"date": d, "source_ref": "fixture:obs", "gross_notional": 1.0, "gross_limit": 10.0,
                                "drawdown": 0.001, "drawdown_limit": 0.1} for d in dates[-20:]]
    return next(p for p in owner.list_json() if p["persona_id"] == "persona-cycle-two")


def _cite_first_lesson(pid, prompt):
    case = json.loads(prompt.rsplit("\n", 1)[1])
    lessons = [i["item_id"] for i in case["groups"]["lessons"]["items"]]
    assert lessons, "case file carried no lessons into the turn"
    return {"orient": "Lessons reviewed.", "memory_candidates": [], "proposals": [
        {"kind": "no_action", "reason": "Stay flat.", "evidence_refs": [], "case_file_item_ids": lessons[:1]}]}


def _lesson_summaries(packet):
    case = next(iter(packet["persona_cycle"]["case_files"].values()))
    return {i["source_id"]: i["excerpt"] for i in case["groups"]["lessons"]["items"]}


def test_two_personas_with_different_shortfalls_get_different_lessons_and_never_each_others_private_memory(system):
    controller, state, owner, pool = system
    two = _add_second_persona(state, owner, pool)
    one = next(p for p in owner.list_json() if p["persona_id"] == "persona-cycle-test")
    state["answer_fn"] = _cite_first_lesson
    packets = {}
    for persona in (one, two):
        runs = {**run(1), "runId": "run-" + persona["persona_id"]}
        packets[persona["persona_id"]] = controller.consume_run(persona, "job-1", runs)
    one_packet, two_packet = packets["persona-cycle-test"], packets["persona-cycle-two"]
    for packet in packets.values():
        assert packet["persona_cycle"]["failure_reason"] is None and packet["status"] == "closed"

    # The cycle's own query: shortfall + families + underlyings, never the generic default.
    queries = {b["persona_id"]: b for b in state["materialize"]}
    assert len(state["materialize"]) == 2
    assert all(b["query"] != DEFAULT_MEMORY_QUERY for b in queries.values())
    assert "momentum" in queries["persona-cycle-test"]["query"] and "2330" in queries["persona-cycle-test"]["query"]
    assert "shortfall:health_inputs_unknown" in queries["persona-cycle-test"]["tags"]
    assert "carry" in queries["persona-cycle-two"]["query"] and "2882" in queries["persona-cycle-two"]["query"]
    assert "low risk budget utilisation" in queries["persona-cycle-two"]["query"]
    assert "shortfall:low_risk_budget_utilisation" in queries["persona-cycle-two"]["tags"]
    assert queries["persona-cycle-test"]["tags"] != queries["persona-cycle-two"]["tags"]

    # Materialised workspace caches: own lessons, never the other persona's private memory.
    one_cache = (state["workspaces"] / "persona-cycle-test" / "MEMORY.md").read_text()
    two_cache = (state["workspaces"] / "persona-cycle-two" / "MEMORY.md").read_text()
    assert "ONE-PRIVATE" in one_cache and "TWO-PRIVATE" not in one_cache and "TWO-SECRET" not in one_cache
    assert "TWO-PRIVATE" in two_cache and "ONE-PRIVATE" not in two_cache and "ONE-SECRET" not in two_cache

    # The case file each agent turn received: different lessons, no foreign private memory.
    one_lessons, two_lessons = _lesson_summaries(one_packet), _lesson_summaries(two_packet)
    assert one_lessons != two_lessons
    assert any("ONE-PRIVATE" in text for text in one_lessons.values())
    assert any("TWO-PRIVATE" in text for text in two_lessons.values())
    for text in one_lessons.values():
        assert "TWO-" not in text
    for text in two_lessons.values():
        assert "ONE-" not in text
    assert "TWO-" not in state["prompts"]["persona-cycle-test"]
    assert "ONE-" not in state["prompts"]["persona-cycle-two"]
    assert "CaseFile" in state["prompts"]["persona-cycle-test"]
    prompt = state["prompts"]["persona-cycle-test"]
    assert "persona_memory_recall" in prompt and "persona_mental_model_read" in prompt
    assert "persona_proposal_submit" in prompt and "none_applicable_reason" in prompt
    assert "Return only JSON" not in prompt

    # The OODA packet records the case file id and digest, for the cycle and for each proposal.
    for packet in (one_packet, two_packet):
        cycle = packet["persona_cycle"]
        stored = cycle["case_files"][cycle["case_file"]["case_file_id"]]
        assert stored["digest"] == cycle["case_file"]["digest"] and stored["execution_may_read"] is False
        decision = cycle["decisions"][0]
        assert decision["case_file_id"] in cycle["case_files"] and decision["case_file_digest"]
        assert decision["cited_case_file_item_ids"]
        assert any(ref.endswith("case_files/" + stored["case_file_id"]) for ref in packet["orient"]["evidence_bundle_refs"])
    assert one_packet["persona_cycle"]["case_file"]["digest"] != two_packet["persona_cycle"]["case_file"]["digest"]


def test_each_proposal_gets_its_own_case_file_composed_for_its_decision(system):
    controller, state, owner, _ = system
    state["answer"] = {"orient": "Pool review.", "memory_candidates": [], "proposals": [
        {"kind": "remove", "reason": "Drawdown.", "evidence_refs": [], "parameters": {"artifact_ref": "artifact-cycle"},
         "none_applicable_reason": "Nothing retrieved applies."},
        {"kind": "demand", "reason": "Short utilisation.", "evidence_refs": [], "none_applicable_reason": "None."}]}
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None
    removal, demand = cycle["decisions"]
    assert cycle["case_files"][removal["case_file_id"]]["subject"]["decision_type"] == "member_removal"
    assert cycle["case_files"][removal["case_file_id"]]["subject"]["member_artifact_refs"] == ["artifact-cycle"]
    assert cycle["case_files"][demand["case_file_id"]]["subject"]["decision_type"] == "research_demand"
    assert removal["case_file_id"] != demand["case_file_id"]
    assert removal["case_file_scope"] == demand["case_file_scope"] == "proposal"


@pytest.mark.parametrize("proposal,failure", [
    # neither / both: the broker refuses the submission, so the record holds no proposal
    ({"kind": "no_action", "reason": "x", "evidence_refs": []}, "tool_record_unavailable:no_proposal_submitted"),
    ({"kind": "no_action", "reason": "x", "evidence_refs": [], "case_file_item_ids": ["lessons:memory_x:not-there"]},
     "case_file_citation_invalid"),
    ({"kind": "no_action", "reason": "x", "evidence_refs": [], "case_file_item_ids": ["facts:strategy_pool:p"],
      "none_applicable_reason": "both"}, "tool_record_unavailable:no_proposal_submitted"),
])
def test_proposal_must_cite_case_file_items_or_state_none_applicable(system, proposal, failure):
    controller, state, owner, _ = system
    state["answer"] = {"proposals": [proposal]}
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["failure_reason"] == failure
    assert packet["status"] == "observing"


def test_citation_accepts_a_canonical_id_returned_to_this_run_and_rejects_a_stranger(system):
    controller, state, owner, _ = system
    returned = "pmem-00000001-1111-1111-1111-111111111111"
    state["memory_ids"] = [returned]
    proposal = {"kind": "no_action", "reason": "x", "evidence_refs": [], "case_file_item_ids": [returned]}
    state["answer"] = {"proposals": [proposal]}
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None and cycle["decisions"][0]["cited_case_file_item_ids"] == [returned]
    state["answer"] = {"proposals": [{**proposal, "case_file_item_ids": ["pmem-99999999-1111-1111-1111-111111111111"]}]}
    stranger = controller.consume_run(owner.list_json()[0], "job-1", run(2))
    assert stranger["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"


def test_the_run_is_registered_as_a_daily_cycle_before_dispatch_and_text_proposals_are_ignored(system):
    controller, state, owner, _ = system
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["failure_reason"] is None
    paths = state["paths"]
    assert paths.index("/api/openclaw-adapter/agents/persona-tools/runs") < paths.index("/v1/responses")
    registration = next(iter(state["broker_runs"].values()))
    assert registration["purpose"] == "daily_cycle" and state["users"] == [registration["session_user"]]
    # A reply whose text carries a valid proposal but whose tool record holds none yields no proposal.
    state["answer"] = None
    text_only = controller.consume_run(owner.list_json()[0], "job-1", run(2))
    assert text_only["persona_cycle"]["failure_reason"] == "tool_record_unavailable:tool_record_no_calls"
    assert "decisions" not in text_only["persona_cycle"] and state["turns"] == 2


@pytest.mark.parametrize("elapsed", [20.0, 91.0])
def test_slow_broker_registration_records_elapsed_and_keeps_timeout_reason(system, monkeypatch, elapsed):
    from integrations.openclaw import persona_ooda_runtime as runtime
    controller, state, owner, _ = system
    original = controller._broker()
    clock = [0.0]
    monkeypatch.setattr(regime_consumer, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    budgets = []

    def post(url, body, headers, timeout):
        budgets.append(timeout)
        clock[0] += min(elapsed, timeout)
        if elapsed > timeout:
            raise TimeoutError("SECRET registration detail")
        payload = json.loads(body)
        registered = original.register_run(**payload)
        return json.dumps({"run": registered}).encode()

    controller.tool_broker = runtime.AdapterToolBrokerClient(
        controller.owners.env["PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL"], "fixture-adapter-token", post=post)
    persona = owner.list_json()[0]
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert budgets == [runtime.BROKER_REGISTER_TIMEOUT_SECONDS]
    assert cycle["broker_register_elapsed_ms"] == int(min(elapsed, budgets[0]) * 1000)
    assert "revision_broker_register_elapsed_ms" not in cycle
    if elapsed < budgets[0]:
        assert cycle["failure_reason"] is None
        assert cycle["turn"]["status"] == "completed" and state["turns"] == 1
    else:
        assert cycle["failure_reason"] == "tool_broker_unavailable:broker_unreachable:TimeoutError"
        assert state["turns"] == 0 and state["broker_runs"] == {}
        assert "turn" not in cycle and cycle["tool_use"] == {}
        assert not cycle.get("decisions")
    assert "SECRET" not in json.dumps(packet)
    assert read_packets(controller.path)[packet["packet_id"]]["persona_cycle"] == cycle
    assert controller.consume_run(persona, "job-1", run(1)) == packet
    assert len(budgets) == 1  # no registration retry for an already-consumed run


@pytest.mark.parametrize("fails", [False, True])
def test_revision_broker_registration_keeps_separate_elapsed_even_on_failure(system, monkeypatch, fails):
    from integrations.openclaw.persona_ooda_runtime import ToolBrokerUnavailable
    controller, state, owner, _ = system
    broker = controller._broker()
    original = broker.register_run
    clock = [0.0]
    monkeypatch.setattr(regime_consumer, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def register(*args, **kwargs):
        clock[0] += 24
        if fails:
            raise ToolBrokerUnavailable("broker_unreachable:TimeoutError")
        return original(*args, **kwargs)

    monkeypatch.setattr(broker, "register_run", register)
    cycle = {"broker_register_elapsed_ms": 20000}
    if fails:
        with pytest.raises(ToolBrokerUnavailable, match="^broker_unreachable:TimeoutError$"):
            controller._brokered_turn(owner.list_json()[0], "revision", cycle=cycle, revision=True)
        assert state["turns"] == 0
    else:
        controller._brokered_turn(owner.list_json()[0], 'revision {"harness_version": 1}',
                                 cycle=cycle, revision=True)
        assert state["turns"] == 1
    assert cycle["broker_register_elapsed_ms"] == 20000
    assert cycle["revision_broker_register_elapsed_ms"] == 24000


def test_blocked_tools_and_auth_failure_are_named_with_the_backend_used(system):
    controller, state, owner, _ = system
    from types import SimpleNamespace as NS
    base = controller.turn_runner

    def blocked(persona_id, prompt, session_user=None):
        return NS(status="completed", persona_id=persona_id, model="openclaw/x", error=None,
                  blocked_reason="persona_tools_blocked:missing_host_identity",
                  model_used="anthropic/claude-sonnet-4-6", provider="claude-cli")
    state["answer"] = None
    controller.turn_runner = blocked
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["failure_reason"] == (
        "persona_tools_blocked:missing_host_identity:model=anthropic/claude-sonnet-4-6:provider=claude-cli")

    def denied(persona_id, prompt, session_user=None):
        return NS(status="error", persona_id=persona_id, model="openclaw/x", error="model_auth_failed")
    controller.turn_runner = denied
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(2))
    assert packet["persona_cycle"]["failure_reason"] == "persona_tools_blocked:model_auth_failed:model=openclaw/x"
    controller.turn_runner = base


@pytest.mark.parametrize("override,reason", [
    (lambda run: None, "tool_record_missing"),
    (lambda run: {**run, "persona_id": "someone-else"}, "tool_record_ambiguous"),
    (lambda run: {**run, "purpose": "panel_interpretation"}, "tool_record_ambiguous"),
    (lambda run: {**run, "proposals": run["proposals"] + run["proposals"]}, "tool_record_ambiguous"),
])
def test_missing_or_ambiguous_tool_record_records_the_reason_and_makes_no_proposal(system, override, reason):
    controller, state, owner, _ = system
    state["record_override"] = override
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["failure_reason"] == "tool_record_unavailable:" + reason
    assert packet["status"] == "observing" and "decisions" not in packet["persona_cycle"]
    assert state["turns"] == 1  # never retried


def test_no_family_or_underlying_fails_closed_with_reason_and_buys_no_turn_or_default_query(system):
    controller, state, owner, _ = system
    raw = state["entries"].get("artifact-cycle")
    metadata = {k: v for k, v in raw["metadata"].items() if k != "strategy_artifact"}
    assert state["entries"].compare_and_set("artifact-cycle", raw, {**raw, "metadata": metadata})[0]
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["failure_reason"] == "observe_prerequisites_unavailable:canonical_memory"
    assert "cycle_query_subject_missing" in packet["persona_cycle"]["observe_bundle"]["canonical_memory_reason"]
    assert state["materialize"] == [] and state["turns"] == 0


def test_case_file_with_every_group_unavailable_fails_closed_before_the_turn(system, monkeypatch):
    controller, state, owner, _ = system
    for key in ("PANTHEON_MEMORY_API_URL",):
        controller.owners.env = {k: v for k, v in controller.owners.env.items() if k != key}
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["failure_reason"] == "case_file_unavailable:all_case_file_groups_unavailable"
    assert state["turns"] == 0


def _seed_decision_lessons(controller, owner, memory_service, base=90):
    from services.knowledge import case_file as cf
    persona = owner.list_json()[0]
    obs = controller.owners.observe(persona)
    cycle_type, _ = controller._cycle_decision(obs)
    families = [f"family:{f}" for f in obs["cycle_subject"]["families"]]
    for mid, summary, decision in ((base, "CYCLE-ONLY " + cycle_type.replace("_", " "), cycle_type),
                                   (base + 1, "REMOVAL-ONLY member removal", "member_removal")):
        entry = _private(mid, persona["persona_id"], summary, ["decision:" + decision, *families])
        cf.http_json(cf.OwnerEndpoint(memory_service), "/api/memory/persona-entries", tenant_id=TENANT_A,
                     method="POST", body=entry)
    return persona


def _remove_citing(marker, seen_prompts):
    def answer(pid, prompt):
        seen_prompts.append(prompt)
        revision = "ProposalCaseFiles: " in prompt
        text = prompt.split("ProposalCaseFiles: ", 1)[1] if revision else prompt.rsplit("\n", 1)[1]
        items = []
        stack = [json.loads(text)]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if "item_id" in node and "excerpt" in node and marker in node["excerpt"]:
                    items.append(node["item_id"])
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
        assert items, "marker item not shown to the turn"
        return {"orient": "Remove.", "memory_candidates": [], "proposals": [
            {"kind": "remove", "reason": "Review.", "evidence_refs": [],
             "parameters": {"artifact_ref": "artifact-cycle"}, "case_file_item_ids": items[:1]}]}
    return answer


def test_proposal_case_content_is_shown_before_finalising_and_citations_bind_to_it(system, memory_service):
    controller, state, owner, _ = system
    persona = _seed_decision_lessons(controller, owner, memory_service)
    prompts = []

    def answer(pid, prompt):
        # first turn only sees the cycle case (CYCLE-ONLY); revision shows the removal case.
        return _remove_citing("REMOVAL-ONLY" if "ProposalCaseFiles: " in prompt else "CYCLE-ONLY", prompts)(pid, prompt)
    state["answer_fn"] = answer
    packet = controller.consume_run(persona, "job-1", run(90))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None and packet["status"] == "closed"
    assert len(prompts) == 2 and "REMOVAL-ONLY" in prompts[1]
    for key in ("broker_register_elapsed_ms", "revision_broker_register_elapsed_ms"):
        assert type(cycle[key]) is int and cycle[key] >= 0
    assert read_packets(controller.path)[packet["packet_id"]]["persona_cycle"] == cycle
    decision = cycle["decisions"][0]
    attached = cycle["case_files"][decision["case_file_id"]]
    assert attached["subject"]["decision_type"] == "member_removal"
    attached_ids = {i["item_id"] for g in attached["groups"].values() for i in g["items"]}
    assert decision["cited_case_file_item_ids"] and set(decision["cited_case_file_item_ids"]) <= attached_ids


def test_citation_outside_the_proposal_case_file_is_rejected_after_revision(system, memory_service):
    controller, state, owner, _ = system
    persona = _seed_decision_lessons(controller, owner, memory_service, base=95)
    prompts = []
    state["answer_fn"] = lambda pid, prompt: _remove_citing("CYCLE-ONLY", prompts)(
        pid, prompt.split("\nRevision:")[0] if "ProposalCaseFiles: " in prompt else prompt)
    packet = controller.consume_run(persona, "job-1", run(90))
    assert packet["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"
    assert packet["status"] == "observing"


@pytest.mark.parametrize("second_kind", ["demand", "no_action", "harness_patch"])
def test_revision_revalidates_every_final_proposal(system, memory_service, second_kind):
    controller, state, owner, _ = system
    persona = _seed_decision_lessons(controller, owner, memory_service,
                                     base=100 + 10 * ["demand", "no_action", "harness_patch"].index(second_kind))

    def answer(pid, prompt):
        revision = "ProposalCaseFiles: " in prompt
        result = _remove_citing("REMOVAL-ONLY" if revision else "CYCLE-ONLY", [])(pid, prompt)
        second = {"kind": second_kind, "reason": "Review another proposal.", "evidence_refs": []}
        if revision:
            second["case_file_item_ids"] = ["lessons:memory_x:not-in-any-case-file"]
        else:
            second["none_applicable_reason"] = "No lesson applies to this second proposal."
        result["proposals"].append(second)
        return result

    state["answer_fn"] = answer
    packet = controller.consume_run(persona, "job-1", run(100))
    assert state["turns"] == 2
    assert packet["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"
    assert packet["status"] == "observing"
    assert "decisions" not in packet["persona_cycle"]


def test_daily_cycle_harness_patch_reaches_the_owner_and_loop_state_is_on_the_cycle_record(system):
    """Real entry: consume the cron run; the harness loop is called by production code, not a test."""
    controller, gateway, owner, _ = system
    unsupported = {"orient": "Raise the evidence bar.", "memory_candidates": [], "proposals": [
        {"kind": "harness_patch", "reason": "weak removals", "evidence_refs": [],
         "none_applicable_reason": "No case-file item bears on this harness change.",
         "parameters": {"patch_type": "threshold", "expected_effect": "fewer weak removals",
                        "proposed_change": {"cycle_thresholds": {"minimum_evidence_count": 3, "minimum_confidence": 0.9}},
                        "evidence_refs": [{"kind": "packet", "ref": "unknown-packet", "moment": "unknown-packet"}]}}]}
    gateway["answer"] = unsupported
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    result = controller.reconcile_once()
    packet = next(iter(read_packets(controller.path).values()))
    loop = packet["persona_cycle"]["harness_loop"]
    decision = packet["persona_cycle"]["decisions"][0]
    assert decision["status"] == "patch_recorded"
    patch = PersistentHarnessOwner(owner).read("persona-cycle-test")["patches"][decision["patch_id"]]
    assert patch["proposal"]["session_id"] == packet["packet_id"] and patch["status"] == "draft"
    # The unresolved evidence is a readable degraded state, visible in the persona cycle health.
    assert loop["status"] == "degraded" and any("trajectory_evidence_unresolved" in r for r in loop["reasons"])
    assert result["personas"]["persona-cycle-test"]["harness_loop"]["status"] == "degraded"


# --- trade-lesson loop callers (TRADE-LESSON-LOOP-CALLERS-20261115) -----------------------------

class _LessonRegistrar:
    configured = True

    def __init__(self):
        self.sent = []

    def register(self, candidates, authorization):
        self.sent.append(candidates)
        return {"registered": [c["lesson_candidate_id"] for c in candidates], "already_registered": []}


def test_daily_cycle_runs_lesson_governance_and_stages_nothing_from_reply_text(system, monkeypatch):
    """Real entry: consume the cron run. The default controller builds the lesson cycle itself."""
    from services.persona.lesson_cycle import LessonCycle
    controller, gateway, owner, _ = system
    registrar = _LessonRegistrar()
    listed = []

    def memory(method, url, headers, body):
        listed.append(url)
        return 200, {"candidates": []}

    monkeypatch.setenv("PERSONA_JWT_SECRET", "controller-test-secret")
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://memory.test")
    assert controller.lesson_cycle is None
    controller.lesson_cycle = LessonCycle(turn_runner=controller.turn_runner, registrar=registrar, http=memory)
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    result = controller.reconcile_once()
    packet = next(iter(read_packets(controller.path).values()))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None
    # Memory candidates were a text-reply field; with no text parsing nothing is staged from the cycle turn.
    assert cycle["lesson_staging"] == [] and registrar.sent == []
    assert cycle["lesson_governance"] == {"status": "completed", "results": []}
    assert any("review_state=proposed" in url for url in listed)
    health = result["personas"]["persona-cycle-test"]["lessons"]
    assert health["staged"] == 0 and health["governance"] == "completed"


def test_lesson_steps_that_cannot_run_are_recorded_and_never_fail_the_cycle(system, monkeypatch):
    controller, gateway, owner, _ = system
    monkeypatch.delenv("PANTHEON_MEMORY_API_URL", raising=False)
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    result = controller.reconcile_once()
    cycle = next(iter(read_packets(controller.path).values()))["persona_cycle"]
    assert cycle["failure_reason"] is None and cycle["decisions"][0]["status"] == "no_action"
    assert cycle["lesson_governance"]["status"] == "unavailable" and cycle["lesson_governance"]["reason"]
    assert result["personas"]["persona-cycle-test"]["lessons"]["governance"] == "unavailable"


def _cycle_with_memory_double(system, monkeypatch, memory):
    from services.persona.lesson_cycle import LessonCycle
    controller, gateway, _owner, _ = system
    monkeypatch.setenv("PERSONA_JWT_SECRET", "controller-test-secret")
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://memory.test")
    controller.lesson_cycle = LessonCycle(turn_runner=controller.turn_runner, registrar=_LessonRegistrar(), http=memory)
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    controller.reconcile_once()
    return next(iter(read_packets(controller.path).values()))["persona_cycle"]


def test_daily_cycle_declares_one_question_per_pool_family_and_risk_lessons_without_regime(system, monkeypatch):
    sent = []

    def memory(method, url, headers, body):
        if method == "PUT":
            sent.append((url, headers, body))
            return 200, {"created": ["risk_lessons"], "updated": [], "unchanged": [], "retired": ["family:old"]}
        return 200, {"candidates": []}

    cycle = _cycle_with_memory_double(system, monkeypatch, memory)
    assert cycle["failure_reason"] is None
    assert len(sent) == 1
    url, headers, body = sent[0]
    assert url == "http://memory.test/api/memory/persona-standing-questions"
    assert headers["Authorization"].startswith("Bearer ") and headers["X-Tenant-Id"]
    families = cycle["observe_bundle"]["cycle_subject"]["families"]
    keys = [q["key"] for q in body["questions"]]
    assert keys == [f"family:{f}" for f in sorted(families)] + ["risk_lessons"]
    assert not any("regime" in k for k in keys) and body["persona_id"]
    assert cycle["standing_questions"]["status"] == "declared" and cycle["standing_questions"]["retired"] == ["family:old"]
    # The declaration is deterministic: the same pool yields byte-identical questions.
    controller = system[0]
    assert controller.standing_questions(families) == body["questions"]


@pytest.mark.parametrize("response,status,reason", [
    ((503, {"detail": {"reason": "llm_layers_disabled"}}), "not_run", "llm_layers_disabled"),
    ((503, {"detail": {"reason": "hindsight_unreachable"}}), "unavailable", "hindsight_unreachable"),
    ((403, None), "unavailable", "http_403"),
])
def test_standing_question_declaration_failure_never_fails_the_cycle(system, monkeypatch, response, status, reason):
    def memory(method, url, headers, body):
        return response if method == "PUT" else (200, {"candidates": []})

    cycle = _cycle_with_memory_double(system, monkeypatch, memory)
    assert cycle["failure_reason"] is None
    assert cycle["standing_questions"] == {"status": status, "reason": reason}


def test_standing_questions_not_declared_without_pool_families(system):
    controller = system[0]
    assert controller._declare_standing_questions({"tenant_id": "t", "persona_id": "p"}, {}) == {
        "status": "not_run", "reason": "pool_families_unavailable"}
    assert controller.standing_questions([]) == [q for q in controller.standing_questions([]) if q["key"] == "risk_lessons"]
    assert [q["key"] for q in controller.standing_questions(["Momentum", "momentum", " "])] == ["family:momentum", "risk_lessons"]


# --- Integration: a cron-dispatched cycle turn through the gateway plugin and the real broker ---------------
# Real here: the compiled pantheon-persona-tools plugin (run by node: its before_tool_call hook, then execute),
# the real adapter app with the real PersonaToolBroker (sqlite per-run record), the real Memory Plane over HTTP,
# the controller's production consume_run path and AdapterToolBrokerClient. The gateway process that would load
# the plugin and call the model is the fixture server's /v1/responses, which executes the agent's scripted tool
# calls through the plugin exactly as the gateway would (registry fixture = governed persona tool policy).

_PLUGIN_DIR = Path(__file__).resolve().parents[2] / "integrations" / "openclaw" / "plugins" / "pantheon-persona-tools"
_ADAPTER_DIR = Path(__file__).resolve().parents[2] / "services" / "openclaw-gateway-adapter"
_DRIVER = """
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
const { config, pluginPath, steps } = JSON.parse(readFileSync(0, "utf8"));
const plugin = (await import(pathToFileURL(pluginPath).href)).default;
let hook, factory;
plugin.register({ pluginConfig: config, registerTool(f) { factory = f; }, on(_n, h) { hook = h; } });
const out = [];
let i = 0;
for (const step of steps) {
  i += 1;
  const ctx = { agentId: step.agentId, sessionKey: step.sessionKey, runId: step.runId };
  const event = { toolName: step.tool, params: step.params ?? {}, runId: step.runId, toolCallId: `tc-${i}` };
  const verdict = await hook(event, ctx);
  if (verdict && verdict.block) { out.push({ blocked: true, reason: verdict.blockReason }); continue; }
  const tool = (factory({ agentId: step.agentId, sessionKey: step.sessionKey }) ?? []).find((t) => t.name === step.tool);
  if (!tool) { out.push({ passed: true, exposed: false }); continue; }
  try {
    const result = await tool.execute(event.toolCallId, event.params);
    out.push({ ok: true, details: result.details });
  } catch (error) { out.push({ error: String(error.message) }); }
}
process.stdout.write(JSON.stringify(out));
"""


_NPM_TAIL_CHARS = 4000


def _npm_attempt_report(label, cmd, result):
    return (
        f"[{label}] command={cmd!r} exit_code={result.returncode}\n"
        f"--- stdout (last {_NPM_TAIL_CHARS} chars) ---\n{(result.stdout or '')[-_NPM_TAIL_CHARS:]}\n"
        f"--- stderr (last {_NPM_TAIL_CHARS} chars) ---\n{(result.stderr or '')[-_NPM_TAIL_CHARS:]}"
    )


def _prepare_plugin_build(plugin_dir, run):
    """Run npm ci (retried once after removing a partial node_modules) and npm run build.

    Failures surface command, exit code and the output tails in the pytest failure message.
    """
    import shutil

    def attempt(label, cmd):
        result = run(cmd, cwd=plugin_dir, capture_output=True, text=True)
        return result, _npm_attempt_report(label, cmd, result)

    if not (plugin_dir / "node_modules" / ".bin" / "tsc").exists():
        ci = ["npm", "ci", "--no-audit", "--no-fund"]
        result, report = attempt("npm ci attempt 1", ci)
        if result.returncode != 0:
            shutil.rmtree(plugin_dir / "node_modules", ignore_errors=True)
            result2, report2 = attempt("npm ci attempt 2", ci)
            if result2.returncode != 0:
                pytest.fail("npm ci failed twice\n" + report + "\n" + report2)
    build = ["npm", "run", "build"]
    result, report = attempt("npm run build", build)
    if result.returncode != 0:
        pytest.fail("npm run build failed\n" + report)


def test_prepare_plugin_build_retries_npm_ci_once(tmp_path):
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        rc = 1 if len(calls) == 1 else 0
        return SimpleNamespace(returncode=rc, stdout="out", stderr="boom" if rc else "")

    (tmp_path / "node_modules").mkdir()
    _prepare_plugin_build(tmp_path, fake)
    assert [c[1] for c in calls] == ["ci", "ci", "run"]
    assert not (tmp_path / "node_modules").exists()


def test_prepare_plugin_build_fails_after_second_npm_ci_failure(tmp_path):
    def fake(cmd, **kw):
        return SimpleNamespace(returncode=7, stdout="", stderr="ENOTFOUND registry")

    with pytest.raises(pytest.fail.Exception) as exc:
        _prepare_plugin_build(tmp_path, fake)
    msg = str(exc.value)
    assert "ENOTFOUND registry" in msg and "attempt 1" in msg and "attempt 2" in msg and "exit_code=7" in msg


def test_prepare_plugin_build_does_not_retry_build(tmp_path):
    calls = []
    (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
    (tmp_path / "node_modules" / ".bin" / "tsc").write_text("")

    def fake(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=2, stdout="", stderr="TS2322")

    with pytest.raises(pytest.fail.Exception) as exc:
        _prepare_plugin_build(tmp_path, fake)
    assert len(calls) == 1 and "TS2322" in str(exc.value)


@pytest.fixture
def brokered(system, memory_service, monkeypatch, tmp_path):
    import shutil
    import socket
    import subprocess
    import sys
    import time
    import uvicorn
    if not shutil.which("node") or not shutil.which("npm"):
        pytest.fail("node and npm are required for the plugin leg of this integration test")
    _prepare_plugin_build(_PLUGIN_DIR, subprocess.run)
    monkeypatch.syspath_prepend(str(_ADAPTER_DIR))
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "registry.lock"))
    import main as adapter
    from persona_tool_broker import BrokerConfig, PersonaToolBroker, http_memory_get
    from integrations.openclaw.persona_agent_sync import persona_agent_runtime_policy
    from integrations.openclaw.persona_ooda_runtime import AdapterToolBrokerClient
    controller, state, owner, _ = system
    config = BrokerConfig(enabled=True, token="it-broker-secret", memory_api_url=memory_service,
                          registry_ttl_seconds=0.0, state_path=str(tmp_path / "broker.sqlite3"))
    tools = persona_agent_runtime_policy()["tools"]
    registry = {"persona-cycle-test": {"id": "persona-cycle-test", "tools": tools}, "main": {"id": "main"}}
    broker = PersonaToolBroker(config, agent_lookup=registry.get, memory_get=http_memory_get(config))
    monkeypatch.setattr(adapter, "_PERSONA_TOOL_BROKER_CONFIG", config)
    monkeypatch.setattr(adapter, "_PERSONA_TOOL_BROKER", broker)
    monkeypatch.setattr(adapter, "_ASSISTANT_SERVICE_TOKEN", "fixture-adapter-token")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(adapter.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    controller.tool_broker = AdapterToolBrokerClient(f"http://127.0.0.1:{port}", "fixture-adapter-token")
    driver = tmp_path / "driver.mjs"
    driver.write_text(_DRIVER)
    plugin_path = _PLUGIN_DIR / "dist" / "src" / "index.js"
    steps_log = []

    def agent_turn(user, script):
        """The gateway session for this OpenResponses `user`: the agent's tool calls go through the plugin."""
        session = f"agent:persona-cycle-test:openresponses-user:{user}"
        steps = [{"agentId": "persona-cycle-test", "sessionKey": session, "runId": f"gw-run-{state['turns'] + 1}", "tool": tool,
                  "params": params} for tool, params in script]
        payload = {"config": {"brokerUrl": f"http://127.0.0.1:{port}/internal/persona-tools/v1", "brokerToken": "it-broker-secret"},
                   "pluginPath": str(plugin_path), "steps": steps}
        done = subprocess.run(["node", str(driver)], input=json.dumps(payload), text=True, capture_output=True, timeout=120)
        assert done.returncode == 0, done.stderr
        results = json.loads(done.stdout)
        steps_log.append(results)
        return results

    state["agent_turn"] = agent_turn
    state["steps_log"] = steps_log
    state["broker"] = broker
    try:
        yield controller, state, owner
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _proposal(item_ids=None, none_reason=None):
    p = {"kind": "no_action", "reason": "Nothing to change today.", "evidence_refs": []}
    if item_ids:
        p["case_file_item_ids"] = item_ids
    if none_reason:
        p["none_applicable_reason"] = none_reason
    return p


def test_cron_dispatched_cycle_turn_through_gateway_plugin_and_broker(brokered):
    controller, state, owner = brokered
    seen = {}

    def answer(pid, prompt):
        return None  # the fixture's own recorder is bypassed; tool calls come from agent_turn below

    state["answer_fn"] = answer
    original_turn = controller.turn_runner

    def dispatch(persona_id, prompt, *, session_user):
        # The OpenResponses user is the registered session identity; the gateway then runs the agent's tool calls.
        results = state["agent_turn"](session_user, state["script"](seen))
        seen["results"] = results
        return original_turn(persona_id, prompt, session_user=session_user)

    controller.turn_runner = dispatch
    persona = owner.list_json()[0]

    # Cycle 1: own-bank recall + standing-question read + a proposal citing a canonical id the recall returned.
    def script_valid(seen_):
        return [("persona_memory_recall", {"query": "momentum 2330 sizing"}),
                ("persona_memory_recall", {"query": "momentum 2330 sizing", "bank": "facts"}),
                ("persona_mental_model_read", {}),
                ("persona_proposal_submit", _proposal(none_reason="No case-file item bears on staying flat."))]
    state["script"] = script_valid
    first = controller.consume_run(persona, "job-1", run(1))
    results = seen["results"]
    assert results[0].get("ok"), results[0]
    own_ids = [h["canonical_ref"] for h in results[0]["details"]["hits"]]
    assert own_ids and all(i.startswith("persona_memory:pmem-") for i in own_ids)
    assert not any("TWO-" in json.dumps(r) for r in results)  # nothing of another persona's bank
    assert results[3]["details"]["recorded"] is True
    assert first["persona_cycle"]["failure_reason"] is None and first["status"] == "closed"
    assert first["persona_cycle"]["decisions"][0]["status"] == "no_action"

    # Cycle 2: cites a canonical id returned to THIS run -> accepted.
    def script_returned(seen_):
        return [("persona_memory_recall", {"query": "momentum 2330 sizing"}),
                ("persona_proposal_submit", _proposal(item_ids=own_ids[:1]))]
    state["script"] = script_returned
    second = controller.consume_run(persona, "job-1", run(2))
    assert second["persona_cycle"]["failure_reason"] is None
    assert second["persona_cycle"]["decisions"][0]["cited_case_file_item_ids"] == own_ids[:1]

    # Cycle 3: cites an id nobody returned (a stranger, even a well-formed one) -> rejected, no decisions.
    def script_stranger(seen_):
        return [("persona_memory_recall", {"query": "momentum 2330 sizing"}),
                ("persona_proposal_submit", _proposal(item_ids=["persona_memory:pmem-99999999-1111-1111-1111-111111111111"]))]
    state["script"] = script_stranger
    third = controller.consume_run(persona, "job-1", run(3))
    assert third["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"
    assert third["status"] == "observing" and "decisions" not in third["persona_cycle"]

    # The broker's per-run records are the only proposal source: three registered daily-cycle runs.
    records = [state["broker"].run_record(ref) for ref in sorted(
        r["run_ref"] for r in (state["broker"]._store._db.execute("SELECT run_ref FROM runs").fetchall()))]
    assert [r["purpose"] for r in records] == ["daily_cycle"] * 3
    assert [len(r["proposals"]) for r in records] == [1, 1, 1]
    assert state["turns"] == 3

# --- SD-REGIME-STATE-ENGINE R13: first-wave regime consumers (real registry routes over HTTP) ---

def _registry_transport(monkeypatch, *, observations="seeded", register_spec=True):
    """Transport over the real registry app: real routes, real stores, the registry's own authentication."""
    for module in ("numpy", "pandas", "scipy", "statsmodels"):
        pytest.importorskip(module)
    from fastapi.testclient import TestClient
    from services.registry import main as registry_service
    from services.registry.regime import routes as regime_routes
    from services.registry.regime.tests import test_evaluator as evaluator_fixtures
    from services.registry.regime.tests import test_routes as route_fixtures
    from services.registry.storage import reset_store

    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")
    monkeypatch.setenv("PANTHEON_REGISTRY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_SECRET", route_fixtures.SECRET)
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_ISSUER", "")
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_AUDIENCE", "")
    reset_store()
    rows = evaluator_fixtures.observations() if observations == "seeded" else [
        o for o in evaluator_fixtures.observations() if o["dataset"] != "tw_index_daily"]
    monkeypatch.setattr(regime_routes, "_observations_loader", lambda: (lambda: rows))
    client = TestClient(registry_service.app)
    headers = route_fixtures._jwt("tenant-a")
    route_fixtures._register_models(client, headers)
    if register_spec:
        route_fixtures._register_spec(client, headers, "momentum", regime={"primary_axis": "volatility", "horizon": "short"})
    session = evaluator_fixtures.sessions()[-1]
    monkeypatch.setattr(regime_consumer, "session_for_run", lambda run: session)
    calls = []

    def transport(method, path, body=None):
        calls.append((method, path))
        response = client.request(method, path, headers=headers, json=body)
        return response.status_code, response.json()

    return transport, calls, session, regime_routes


def test_observe_evaluates_then_reads_active_record_and_case_file_carries_regime_tag(system, monkeypatch):
    from services.registry.regime.store import get_regime_store
    transport, calls, session, _ = _registry_transport(monkeypatch)
    controller, state, owner, _pool = system
    controller.owners.regime_transport = transport
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None
    stored = get_regime_store().list_regimes(strategy_id="momentum", states=("active",))
    assert len(stored) == 1
    record = stored[0]["record"]
    # Evaluate first, then the active read, then the shared market state; one mutating call only.
    assert calls[0] == ("POST", "/api/registry/regime/evaluate")
    assert ("GET", "/api/registry/regime/strategies/momentum/active") in calls
    assert [c for c in calls if c[0] != "GET"] == [("POST", "/api/registry/regime/evaluate")]
    assert packet["orient"]["regime_state_ref"] == "regime-state://" + record["regime_id"]
    assert cycle["regime"]["status"] == "observed" and cycle["regime"]["records"]["momentum"]["regime_id"] == record["regime_id"]
    # The case file subject and the lesson query carry the stored record's class.
    case_file = next(iter(cycle["case_files"].values()))
    assert record["regime_class"] and case_file["subject"]["regime_tag"] == record["regime_class"]
    assert f"regime:{record['regime_class']}" in case_file["lesson_query"]["tags"]
    # The persona's interpretation stays in the packet; the registry record is untouched.
    assert cycle["regime_interpretation"]["written_to_regime_state"] is False
    # Free-text replies are no longer parsed; the brokered tool record carries no orient narrative.
    assert cycle["regime_interpretation"]["text"] is None
    assert get_regime_store().list_regimes(strategy_id="momentum", states=("active",))[0]["record"] == record


@pytest.mark.parametrize("scenario,reason_prefix", [
    ("refused", "evaluate_refused:409:session_data_incomplete"),
    ("no_record", "no_active_record_for_pool_strategies"),
])
def test_registry_refusal_or_missing_record_runs_the_cycle_with_an_explicit_reason(system, monkeypatch, scenario, reason_prefix):
    transport, _calls, _session, _ = _registry_transport(
        monkeypatch, observations="empty" if scenario == "refused" else "seeded", register_spec=scenario != "no_record")
    controller, state, owner, _pool = system
    controller.owners.regime_transport = transport
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None and packet["status"] == "closed"
    assert packet["orient"]["regime_state_ref"] is None
    assert cycle["regime"]["status"] == "unavailable" and cycle["regime"]["reason"].startswith(reason_prefix)
    case_file = next(iter(cycle["case_files"].values()))
    assert case_file["subject"]["regime_tag"] == ""
    assert not any(t.startswith("regime:") for t in case_file["lesson_query"]["tags"])
    assert cycle["regime_interpretation"]["regime_unavailable_reason"].startswith(reason_prefix)


def test_unconfigured_or_failing_registry_never_blocks_or_invents_a_regime(system):
    controller, state, owner, _pool = system
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))  # env has no registry URL/token
    assert packet["persona_cycle"]["regime"]["reason"] == "registry_unconfigured"
    assert packet["orient"]["regime_state_ref"] is None and packet["persona_cycle"]["failure_reason"] is None

    def boom(method, path, body=None):
        raise ConnectionError("registry down")
    controller.owners.regime_transport = boom
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(2))
    assert packet["persona_cycle"]["regime"]["reason"] == "registry_unavailable:ConnectionError"
    assert packet["orient"]["regime_state_ref"] is None and packet["persona_cycle"]["failure_reason"] is None


def test_cycle_only_extends_evaluate_timeout_and_continues_on_expiry(system, monkeypatch):
    from io import BytesIO

    calls = []
    expire = False
    original = regime_consumer.urlopen

    def respond(request, timeout):
        if request.host != "registry":
            return original(request, timeout=timeout)
        calls.append((request.get_method(), request.selector, timeout))
        if expire:
            raise TimeoutError()
        response = BytesIO(b'{"sets": []}')
        response.status = 200
        return response

    monkeypatch.setattr(regime_consumer, "urlopen", respond)
    transport = regime_consumer.transport_from_env(
        {"REGISTRY_URL": "http://registry", "PERSONA_REGISTRY_SERVICE_TOKEN": "test"}, "tenant-a")
    regime_consumer.observe_regime(transport, session="2026-12-24", strategy_ids=["momentum"])
    assert calls == [
        ("POST", "/api/registry/regime/evaluate", 90),
        ("GET", "/api/registry/regime/strategies/momentum/active", 20),
        ("GET", "/api/registry/regime/market-state/TW/2026-12-24", 20),
    ]
    regime_consumer.http_transport("http://registry", "test", "tenant-a")(
        "POST", "/api/registry/regime/evaluate", {})
    assert calls[-1][-1] == 20

    expire = True
    controller, _, owner, _ = system
    controller.owners.regime_transport = transport
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert calls[4:] == [("POST", "/api/registry/regime/evaluate", 90)]
    assert packet["persona_cycle"]["regime"]["reason"] == "registry_unavailable:TimeoutError:evaluate"
    assert packet["persona_cycle"]["failure_reason"] is None


@pytest.mark.parametrize("failed_call,stage", [
    (1, "evaluate"), (2, "active"), (3, "active"), (4, "market-state"),
])
@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
def test_observe_regime_transport_failure_discards_partial_records(failed_call, stage, error):
    calls, receipts = [], []
    requested, evaluated = "2026-12-24", "2026-12-23"
    response = {"sets": [{"computed": True}], "evaluated_session": evaluated}

    def transport(method, path, body):
        calls.append((method, path))
        if len(calls) == failed_call:
            raise error(f"private {path} {body} Bearer secret")
        if method == "POST":
            return 200, response
        return 200, {"regime_id": "partial", "window_end": evaluated, "state": "active"}

    transport.last_request_id = "req-1"
    out = regime_consumer.observe_regime(
        transport, session=requested, strategy_ids=["momentum", "momentum", "carry/private"],
        save_receipt=lambda rid, reply: receipts.append((rid, reply)))
    assert calls == [
        ("POST", "/api/registry/regime/evaluate"),
        ("GET", "/api/registry/regime/strategies/momentum/active"),
        ("GET", "/api/registry/regime/strategies/carry%2Fprivate/active"),
        ("GET", f"/api/registry/regime/market-state/TW/{evaluated}"),
    ][:failed_call]
    assert receipts == ([] if failed_call == 1 else [("req-1", response)])
    reason = (f"registry_unavailable:TimeoutError:{stage}" if error is TimeoutError
              else "registry_unavailable:ConnectionError")
    assert out == {
        "status": "unavailable", "reason": reason, "requested_session": requested,
        "session": requested if failed_call == 1 else evaluated, "records": {},
        "regime_state_ref": None, "regime_tag": "", "macro": None, "market_state": None,
    }


def test_cycle_requests_macro_regime_shift_consultation_only_on_a_change(system, monkeypatch):
    controller, state, owner, _pool = system
    sequence = iter([("2026-11-12", "expansion"), ("2026-11-13", "slowdown"), ("2026-11-16", "slowdown")])

    def regime(persona, observe, run_):
        session, macro = next(sequence)
        return {"status": "unavailable", "reason": "test", "session": session, "regime_state_ref": None,
                "regime_tag": "", "records": {}, "macro": {"state": macro, "session": session}}
    monkeypatch.setattr(controller.owners, "regime", regime)
    persona = owner.list_json()[0]
    first, second, third = (controller.consume_run(persona, "job-1", run(n))["persona_cycle"] for n in (1, 2, 3))
    assert "consult_requests" not in first                      # no earlier session: nothing to compare
    request = second["consult_requests"][0]                     # expansion -> slowdown
    assert request["trigger_rule"] == "macro_regime_shift" and request["status"] == "requested"
    assert request["panel"]["gated_decision"]["type"] == "macro_regime_shift"
    assert "persona-risk-officer" in [p["persona_id"] for p in request["panel"]["participants"]]
    assert "consult_requests" not in third                      # slowdown -> slowdown


def test_daily_cycles_use_the_latest_complete_session_and_reuse_the_stored_result(system, monkeypatch):
    """Hosted timing: the 10:00Z cycle of 2026-12-24 runs before that day's index arrives."""
    from services.registry.regime.store import get_regime_store
    transport, _calls, _session, regime_routes = _registry_transport(monkeypatch)
    from services.registry.regime.tests import test_evaluator as evaluator_fixtures
    rows = evaluator_fixtures.hosted_observations()
    monkeypatch.setattr(regime_routes, "_observations_loader", lambda: (lambda: rows))
    today = {"session": "2026-12-24"}
    monkeypatch.setattr(regime_consumer, "session_for_run", lambda run_: today["session"])
    monkeypatch.setattr(regime_routes, "utc_now_iso", lambda: today["session"] + "T10:02:00Z")
    results = []

    def recording(method, path, body=None):
        status, response = transport(method, path, body)
        if method == "POST":
            results.append(response)
        return status, response

    controller, _state, owner, _pool = system
    controller.owners.regime_transport = recording
    persona = owner.list_json()[0]
    packet = controller.consume_run(persona, "job-1", run(1))
    regime = packet["persona_cycle"]["regime"]
    assert (regime["requested_session"], regime["session"]) == ("2026-12-24", "2026-12-23")
    record = get_regime_store().list_regimes(strategy_id="momentum", states=("active",))[0]["record"]
    assert record["window_end"].startswith("2026-12-23")
    assert packet["orient"]["regime_state_ref"] == "regime-state://" + record["regime_id"]
    assert regime["market_state"]["session"] == "2026-12-23" and regime["macro"]["session"] == "2026-12-23"
    # Two more evaluations of the same cycle (the other two personas), then the next cycle on a day without
    # new data: 2026-12-25 is a holiday and 2026-12-24 has no rows, so 2026-12-23 is still the latest.
    for _ in range(2):
        again = regime_consumer.observe_regime(recording, session="2026-12-24", strategy_ids=["momentum"])
        assert again["regime_state_ref"] == regime["regime_state_ref"]
    today["session"] = "2026-12-25"
    next_cycle = controller.consume_run(persona, "job-1", run(2))["persona_cycle"]
    assert next_cycle["regime"]["regime_state_ref"] == regime["regime_state_ref"]
    assert "consult_requests" not in next_cycle
    assert [r["sets"][0]["computed"] for r in results] == [True, False, False, False]
    assert len(get_regime_store().list_market_states("TW", served_only=False)) == 1


def test_active_record_of_another_session_is_not_read_as_the_evaluated_one():
    def transport(method, path, body=None):
        if method == "POST":
            return 200, {"session": "2026-12-22", "evaluated_session": "2026-12-22", "sets": []}
        if "/strategies/" in path:
            return 200, {"regime_id": "r-old", "state": "active", "window_end": "2026-12-18T23:59:59Z"}
        return 404, None

    out = regime_consumer.observe_regime(transport, session="2026-12-23", strategy_ids=["momentum"])
    assert out["reason"] == "no_active_record_for_pool_strategies" and out["records"] == {}
    assert (out["requested_session"], out["session"]) == ("2026-12-23", "2026-12-22")


def test_cycle_never_counts_a_repeated_evaluated_session_as_a_macro_shift(system, monkeypatch):
    controller, _state, owner, _pool = system
    sequence = iter([("2026-12-18", "expansion"), ("2026-12-22", "slowdown"), ("2026-12-22", "slowdown")])

    def regime(persona, observe, run_):
        session, macro = next(sequence)
        return {"status": "unavailable", "reason": "test", "session": session, "regime_state_ref": None,
                "regime_tag": "", "records": {}, "macro": {"state": macro, "session": session}}
    monkeypatch.setattr(controller.owners, "regime", regime)
    persona = owner.list_json()[0]
    _first, second, third = (controller.consume_run(persona, "job-1", run(n))["persona_cycle"] for n in (1, 2, 3))
    assert second["consult_requests"][0]["trigger_rule"] == "macro_regime_shift"
    assert "consult_requests" not in third


# --- deliberative meeting triggers (MEETING-TRIGGERS-R2-20261116) ---------------------------------------------
def _meeting_controller(controller, opener, *, records=(), weekday=None):
    from services.persona import meeting_triggers as mt

    class Attribution(mt.AttributionPort):
        def __init__(self):
            self.runs = []

        def request_weekly_run(self, window_end):
            self.runs.append(window_end)
            return {"run_id": "run-w", "status": "queued"}

        def new_records(self, since, limit=50):
            return list(records)

    attribution = Attribution()
    controller.meeting_triggers = mt.MeetingTriggers(
        opener=opener, attribution=attribution,
        now=lambda: datetime(2026, 11, 16 + (weekday or 0), 3, tzinfo=timezone.utc))
    return attribution


def test_daily_cycle_convenes_weekly_meetings_and_requests_the_outlier_run_once_per_week(system):
    controller, gateway, owner, _ = system
    calls = []
    attribution = _meeting_controller(
        controller, lambda **kw: calls.append(kw) or {"meeting_id": f"m{len(calls)}", "status": "convened"},
        records=[{"record_id": "r1", "subject_kind": "persona", "subject_id": "persona-cycle-test",
                  "direction": "underperform"}], weekday=2)
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    controller.reconcile_once()
    packet = next(iter(read_packets(controller.path).values()))
    meetings = packet["persona_cycle"]["meetings"]
    assert {"MT-3", "MT-4"} <= {c["meeting_type"] for c in meetings["convened"]}
    assert meetings["weekly_outlier_run"]["status"] == "requested" and len(attribution.runs) == 1
    assert next(c for c in calls if c["meeting_type"] == "MT-4")["attribution_record_id"] == "r1"
    assert all(c["convened_by"] == {"kind": "persona", "id": "persona-cycle-test"} for c in calls)
    # the next daily cycle of the same ISO week neither re-convenes nor re-requests
    gateway["runs"]["job-1"] = [run(2), *gateway["runs"]["job-1"]]
    controller.reconcile_once()
    assert len(attribution.runs) == 1 and len([c for c in calls if c["meeting_type"] == "MT-3"]) == 1


def test_consult_request_for_a_meeting_opens_it_and_the_harness_loop_does_not_override_the_decision(system):
    controller, gateway, owner, _ = system
    ask = {"orient": "Need a shared view.", "memory_candidates": [], "proposals": [
        {"kind": "consult_request", "reason": "why do exits lag", "evidence_refs": [],
         "none_applicable_reason": "No case-file item bears on this request.",
         "parameters": {"meeting_type": "MT-2", "topic": "exit lag"}}]}
    gateway["answer"] = ask
    _meeting_controller(controller, lambda **kw: {"meeting_id": "m-req", "status": "convened"})
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    controller.reconcile_once()
    packet = next(iter(read_packets(controller.path).values()))
    decision = packet["persona_cycle"]["decisions"][0]
    assert decision["status"] == "meeting_opened" and decision["meeting_id"] == "m-req"
    assert packet["persona_cycle"]["meetings"]["requests"][0]["status"] == "meeting_opened"


def test_meeting_refusal_and_unconfigured_owner_are_recorded_and_never_fail_the_cycle(system):
    controller, gateway, owner, _ = system

    def refuse(**kw):
        err = RuntimeError("refused")
        err.payload = {"reason": "meeting_budget_exhausted"}
        raise err
    _meeting_controller(controller, refuse, weekday=2)
    controller.reconcile_once()
    gateway["runs"]["job-1"] = [run(1)]
    result = controller.reconcile_once()
    packet = next(iter(read_packets(controller.path).values()))
    assert result["failures"] == [] and packet["persona_cycle"]["failure_reason"] is None
    assert packet["persona_cycle"]["meetings"]["refused"][0]["reason"] == "meeting_budget_exhausted"
    controller.meeting_triggers = None  # production default: no consultation owner configured in this env
    assert controller._meeting_step({**owner.list_json()[0]}, {}, {"packet_id": "x"}, {}) == {
        "status": "not_run", "reason": "consultation_owner_unconfigured"}


def test_daily_cycle_declares_market_regime_standing_question_with_active_record_and_retires_when_none_exists(
    system, monkeypatch
):
    from services.memory import hindsight_index as hs
    from services.memory.test_main import FakeMentalModelHindsight, JWT_SECRET
    from services.registry.regime.store import get_regime_store

    class _CycleMentalModelHindsight(FakeMentalModelHindsight):
        def recall(self, bank, body):
            raise hs.HindsightError("hindsight_unconfigured")

    controller, _state, owner, _pool = system
    persona = owner.list_json()[0]
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", controller.owners.env["PANTHEON_MEMORY_API_URL"])
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PERSONA_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv(hs.LLM_LAYERS_ENV, "true")
    monkeypatch.setattr(hs, "_LAYERED_BANKS", set())
    fake = _CycleMentalModelHindsight()
    hs.set_hindsight_client(fake)
    try:
        transport, _calls, _session, _ = _registry_transport(monkeypatch, register_spec=True)
        controller.owners.regime_transport = transport
        first = controller.consume_run(persona, "job-1", run(1))["persona_cycle"]
        assert first["failure_reason"] is None
        stored = get_regime_store().list_regimes(strategy_id="momentum", states=("active",))
        assert len(stored) == 1
        record = stored[0]["record"]
        assert first["standing_questions"]["status"] == "declared"
        assert first["standing_questions"]["keys"] == ["family:momentum", "risk_lessons", "market_regime"]
        assert sorted(first["standing_questions"]["created"]) == ["family:momentum", "market_regime", "risk_lessons"]
        bank = hs.persona_bank(persona["tenant_id"], persona["persona_id"])
        models = {m["name"]: m for m in fake.banks[bank].values()}
        assert sorted(models) == ["family:momentum", "market_regime", "risk_lessons"]
        assert models["market_regime"]["tags"] == [f"anchor:regime:{record['regime_class']}"]
        assert controller.standing_questions(["momentum"], first["regime"]) == [
            {"key": m["name"], "text": m["source_query"],
             **({"anchors": [t.removeprefix("anchor:") for t in m["tags"]]} if m["name"] != "risk_lessons"
                else {"memory_types": [t.removeprefix("type:") for t in m["tags"]]})}
            for m in (models["family:momentum"], models["risk_lessons"], models["market_regime"])
        ]

        # Next daily cycle: when no active regime record exists for the pool strategy, market_regime is retired.
        no_record_transport, _, _, _ = _registry_transport(monkeypatch, register_spec=False)
        controller.owners.regime_transport = no_record_transport
        second = controller.consume_run(persona, "job-1", run(2))["persona_cycle"]
        assert second["failure_reason"] is None
        assert second["regime"]["status"] == "unavailable"
        assert second["regime"]["reason"] == "no_active_record_for_pool_strategies"
        assert second["standing_questions"]["status"] == "declared"
        assert second["standing_questions"]["keys"] == ["family:momentum", "risk_lessons"]
        assert second["standing_questions"]["retired"] == ["market_regime"]
        assert sorted(second["standing_questions"]["unchanged"]) == ["family:momentum", "risk_lessons"]
        assert sorted(m["name"] for m in fake.banks[bank].values()) == ["family:momentum", "risk_lessons"]
    finally:
        hs.set_hindsight_client(None)


def test_daily_cycle_convenes_mt5_once_on_governed_regime_transition_and_skips_repeated_missing_or_proposed(
    system, monkeypatch
):
    controller, state, owner, pool = system
    two = _add_second_persona(state, owner, pool)
    one = next(p for p in owner.list_json() if p["persona_id"] == "persona-cycle-test")
    calls = []
    _meeting_controller(
        controller,
        lambda **kw: calls.append(kw) or {"meeting_id": f"m-{len(calls)}", "status": "convened"},
        weekday=5,
    )

    sessions_cfg = {
        "2026-11-12": {"macro": "expansion", "vol": "low", "trend": "up", "state": "active", "model_status": "approved"},
        "2026-11-13": {"macro": "slowdown", "vol": "high", "trend": "up", "state": "active", "model_status": "approved"},
        "2026-11-16": {"macro": "slowdown", "vol": "high", "trend": "down", "state": "active", "model_status": "approved"},
        "2026-11-17": {"macro": "contraction", "vol": "low", "trend": "up", "state": "proposed", "model_status": "candidate"},
    }
    current_session = {"value": "2026-11-12"}
    monkeypatch.setattr(regime_consumer, "session_for_run", lambda _run: current_session["value"])

    def transport(method, path, body=None):
        sess = current_session["value"]
        cfg = sessions_cfg[sess]
        if method == "POST" and path == "/api/registry/regime/evaluate":
            return 200, {"market": "TW", "session": sess, "sets": [{"model_status": cfg["model_status"]}]}
        if method == "GET" and path.startswith("/api/registry/regime/strategies/"):
            sid = path.split("/")[5]
            axis = "volatility" if sid == "momentum" else "trend"
            horizon = "short" if sid == "momentum" else "medium"
            ax_state = cfg["vol"] if sid == "momentum" else cfg["trend"]
            cls = (
                ("low_volatility" if ax_state == "low" else "high_volatility")
                if sid == "momentum"
                else ("trending_up" if ax_state == "up" else "trending_down")
            )
            return 200, {
                "regime_id": f"regime:TW:{sid}:{sess}:set1:r1",
                "strategy_id": sid,
                "state": cfg["state"],
                "model_status": cfg["model_status"],
                "regime_class": cls,
                "confidence": 0.85,
                "feature_snapshot": {
                    "profile": {"primary_axis": axis, "horizon": horizon},
                    "axes": {
                        axis: {"available": True, "state": ax_state, "horizon": horizon},
                        "macro": {"available": True, "state": cfg["macro"], "as_of_session": sess[:7]},
                    },
                    "macro_environment": cfg["macro"],
                },
            }
        if method == "GET" and path.startswith("/api/registry/regime/market-state/TW/"):
            return 200, {
                "market": "TW",
                "session": sess,
                "market_states": [
                    {
                        "market_state_id": f"TW:{sess}:set1:r1",
                        "market": "TW",
                        "session": sess,
                        "model_set_version": "set1",
                        "model_status": cfg["model_status"],
                        "revision": 1,
                        "state": "proposed" if cfg["state"] == "proposed" else "current",
                        "axes": {
                            "volatility": {"short": {"available": True, "state": cfg["vol"], "horizon": "short"}},
                            "trend": {"medium": {"available": True, "state": cfg["trend"], "horizon": "medium"}},
                            "macro": {"available": True, "state": cfg["macro"], "as_of_session": sess[:7]},
                        },
                    }
                ],
            }
        raise AssertionError((method, path))

    controller.owners.regime_transport = transport

    # Session 1 (2026-11-12): baseline governed observation, no transition yet
    c1 = controller.consume_run(one, "job-1", {**run(1), "runId": "r-s1-one"})["persona_cycle"]
    assert not [c for c in calls if c["meeting_type"] == "MT-5"]
    assert {"meeting_type": "MT-5", "reason": "no_regime_transition"} in c1["meetings"]["not_fired"]

    # Session 2 (2026-11-13): macro expansion->slowdown and momentum volatility low->high -> MT-5 convened once
    current_session["value"] = "2026-11-13"
    c2_one = controller.consume_run(one, "job-1", {**run(2), "runId": "r-s2-one"})["persona_cycle"]
    mt5_calls = [c for c in calls if c["meeting_type"] == "MT-5"]
    assert len(mt5_calls) == 1
    assert any(c["meeting_type"] == "MT-5" for c in c2_one["meetings"]["convened"])
    cf = mt5_calls[0]["case_file"]
    assert set(cf["regime_records"]) == {"momentum", "carry"}
    assert cf["market_state"]["session"] == "2026-11-13"
    assert set(cf["pool_exposures"]) == {"persona-cycle-test", "persona-cycle-two"}
    assert cf["pool_exposures"]["persona-cycle-two"]["gross_exposure"] == 1.0
    assert [p["persona_id"] for p in mt5_calls[0]["participants"]] == [
        "persona-cycle-test",
        "persona-cycle-two",
        "persona-risk-officer",
    ]

    # Repeated read of the same transition in the same session by the second enrolled persona -> already_convened
    c2_two = controller.consume_run(two, "job-2", {**run(2), "jobId": "job-2", "runId": "r-s2-two"})["persona_cycle"]
    assert len([c for c in calls if c["meeting_type"] == "MT-5"]) == 1
    assert any(
        n.get("meeting_type") == "MT-5" and n.get("reason") == "already_convened"
        for n in c2_two["meetings"]["not_fired"]
    )

    # Session 3 (2026-11-16): carry primary axis trend transitions up->down -> MT-5 convened once with rotated chair
    current_session["value"] = "2026-11-16"
    c3_one = controller.consume_run(one, "job-1", {**run(3), "runId": "r-s3-one"})["persona_cycle"]
    mt5_calls = [c for c in calls if c["meeting_type"] == "MT-5"]
    assert len(mt5_calls) == 2
    assert any(c["meeting_type"] == "MT-5" for c in c3_one["meetings"]["convened"])
    assert mt5_calls[1]["metadata"]["chair_persona_id"] == "persona-cycle-two"
    assert mt5_calls[1]["metadata"]["regime_transitions"][0]["strategy_id"] == "carry"

    # Session 4 (2026-11-17): proposed/candidate records only -> never convenes MT-5
    current_session["value"] = "2026-11-17"
    c4_one = controller.consume_run(one, "job-1", {**run(4), "runId": "r-s4-one"})["persona_cycle"]
    assert len([c for c in calls if c["meeting_type"] == "MT-5"]) == 2
    assert {"meeting_type": "MT-5", "reason": "no_governed_regime_record"} in c4_one["meetings"]["not_fired"]




def _hosted_shaped(persona_id):
    return {"persona_id": persona_id, "tenant_id": "tenant-a", "lifecycle_state": "paper_owner",
            "workspace_ref": None, "metadata": {"persona_harness": {"active_version": 1}}}


def test_hosted_null_workspace_ref_derives_workspace_for_materialize_and_ensure(system):
    controller, state, owner, _ = system
    persona = {**next(p for p in owner.list_json() if p["persona_id"] == "persona-cycle-test"), "workspace_ref": None}
    packet = controller.consume_run(persona, "job-1", run(1))
    expected = "/home/node/.openclaw/workspaces/persona-cycle-test"
    assert state["materialize"][-1]["workspace_ref"] == expected
    assert state["ensures"][-1]["workspace_ref"] == expected
    assert packet["persona_cycle"]["agent_ensure"]["status"] == "ready"


def test_ensure_precedes_turn_once_per_persona_and_second_cycle_creates_no_duplicate(system):
    controller, state, owner, pool = system
    base = next(p for p in owner.list_json() if p["persona_id"] == "persona-cycle-test")
    personas = [{**base, "persona_id": pid, "workspace_ref": None}
                for pid in ("persona-cycle-test", "persona-hosted-b", "persona-hosted-c")]
    for cycle_no in (1, 2):
        before = len(state["ensures"])
        for persona in personas:
            packet = controller.consume_run(persona, "job-1", {**run(cycle_no), "runId": f"c{cycle_no}-{persona['persona_id']}"})
            assert not (packet["persona_cycle"]["failure_reason"] or "").startswith("agent_ensure")
        assert [e["persona"]["persona_id"] for e in state["ensures"][before:]] == [p["persona_id"] for p in personas]
    assert sorted(state["agents"]) == sorted(p["persona_id"] for p in personas)  # no duplicate agent
    assert state["paths"].index("/api/openclaw-adapter/agents/persona/ensure") < state["paths"].index("/v1/responses")


def test_failed_ensure_records_named_reason_and_never_attempts_turn(system):
    controller, state, owner, _ = system
    state["ensure_status"] = 503
    persona = next(p for p in owner.list_json() if p["persona_id"] == "persona-cycle-test")
    packet = controller.consume_run(persona, "job-1", run(1))
    assert packet["persona_cycle"]["failure_reason"] == "agent_ensure_unavailable:http_503"
    assert state["turns"] == 0
    assert "persona-cycle-failure:agent_ensure_unavailable:http_503" in packet["audit_refs"]
    from services.control_plane.bff.loop_inventory import project_persona_cycle_health
    assert project_persona_cycle_health(persona, [packet])["status"] != "healthy"


def test_pending_lesson_count_from_governance_result():
    from services.persona.persona_cycle_controller import pending_lesson_count as n
    skipped = {"status": "skipped", "reason": "human_endorsement_required"}
    hosted = {"status": "completed", "results": [{"lesson_candidate_id": str(i), **skipped} for i in range(4)]}
    assert n(hosted) == 4
    mixed = {"status": "completed", "results": [
        {"status": "rejected"}, {"status": "merged"}, {"status": "skipped", "reason": "foreign_candidate"},
        {"status": "deferred", "reason": "review_budget_exhausted"}]}
    assert n(mixed) == 1
    assert n({"status": "completed", "results": []}) == 0
    assert n({"status": "unavailable", "reason": "x", "results": []}) is None
    assert n(None) is None


@pytest.mark.parametrize("body,expected", [
    ({"detail": "Insufficient role"}, "evaluate_refused:403:Insufficient role"),
    ({"detail": {"code": "session_data_incomplete"}}, "evaluate_refused:403:session_data_incomplete"),
    ({"detail": None}, "evaluate_refused:403:unknown"),
    (None, "evaluate_refused:403:unknown"),
    ("plain text", "evaluate_refused:403:unknown"),
])
def test_observe_regime_reports_a_refused_evaluate_for_every_body_shape(body, expected):
    out = regime_consumer.observe_regime(lambda m, p, b: (403, body), session="2026-11-18", strategy_ids=["s"])
    assert out["status"] == "unavailable" and out["reason"] == expected
    assert "AttributeError" not in out["reason"]


@pytest.mark.parametrize("status,body,expected", [
    (
        409,
        {"detail": {"code": "session_data_incomplete", "detail": "missing_datasets:taifex_market_positions"}},
        "evaluate_refused:409:session_data_incomplete:missing_datasets:taifex_market_positions",
    ),
    (
        409,
        {
            "detail": {
                "code": "session_data_incomplete",
                "detail": (
                    "missing_datasets:tw_market_institutional_flows,tw_market_margin_balances,"
                    "taifex_market_positions,taifex_market_put_call,tw_macro_ndc"
                ),
            }
        },
        (
            "evaluate_refused:409:session_data_incomplete:missing_datasets:"
            "tw_market_institutional_flows,tw_market_margin_balances,"
            "taifex_market_positions,taifex_market_put_call,tw_macro_ndc"
        ),
    ),
    (
        409,
        {
            "detail": {
                "code": "session_data_incomplete",
                "detail": "tw_index_daily.close_not_visible:requested=2026-12-24,evaluated=none",
            }
        },
        "evaluate_refused:409:session_data_incomplete:tw_index_daily.close_not_visible:requested=2026-12-24,evaluated=none",
    ),
    (
        409,
        {
            "detail": {
                "code": "session_data_incomplete",
                "detail": "tw_index_daily.close_stale:requested=2026-12-24,evaluated=2026-12-18",
            }
        },
        "evaluate_refused:409:session_data_incomplete:tw_index_daily.close_stale:requested=2026-12-24,evaluated=2026-12-18",
    ),
    (
        409,
        {"detail": {"code": "governed_store_unavailable", "detail": "governed dataset root is not mounted"}},
        "evaluate_refused:409:governed_store_unavailable:governed dataset root is not mounted",
    ),
    (
        409,
        {"detail": {"code": "no_regime_model", "detail": "no approved or candidate regime model artifact"}},
        "evaluate_refused:409:no_regime_model:no approved or candidate regime model artifact",
    ),
    (409, {"detail": {"code": "session_data_incomplete", "detail": ""}}, "evaluate_refused:409:session_data_incomplete"),
    (409, {"detail": {"code": "session_data_incomplete", "detail": "  \n\t "}}, "evaluate_refused:409:session_data_incomplete"),
    (409, {"detail": {"code": "session_data_incomplete", "detail": None}}, "evaluate_refused:409:session_data_incomplete"),
    (
        409,
        {"detail": {"code": "session_data_incomplete", "detail": ["taifex_market_positions"]}},
        "evaluate_refused:409:session_data_incomplete",
    ),
    (
        409,
        {"detail": {"code": "", "detail": "missing_datasets:taifex_market_positions"}},
        "evaluate_refused:409:unknown",
    ),
    (401, {"detail": "Invalid token"}, "evaluate_refused:401:Invalid token"),
    (401, {"detail": "Unauthorized: missing Bearer token"}, "evaluate_refused:401:Unauthorized: missing Bearer token"),
    (401, {"detail": "Bearer token is not a valid JWT"}, "evaluate_refused:401:Bearer token is not a valid JWT"),
    (401, {"detail": "Unauthorized: empty token"}, "evaluate_refused:401:Unauthorized: empty token"),
    (
        401,
        {"detail": "Strict auth mode requires a JWT bearer token"},
        "evaluate_refused:401:Strict auth mode requires a JWT bearer token",
    ),
    (
        403,
        {"detail": "Structured bearer token requires an actor id"},
        "evaluate_refused:403:Structured bearer token requires an actor id",
    ),
    (
        401,
        {"detail": "Invalid token: Signature has expired"},
        "evaluate_refused:401:Invalid token: Signature has expired",
    ),
    (
        401,
        {
            "detail": {
                "code": "auth_failed",
                "detail": "Unauthorized: missing Bearer token; Invalid token: Signature has expired",
            }
        },
        "evaluate_refused:401:auth_failed:Unauthorized: missing Bearer token; Invalid token: Signature has expired",
    ),
])
def test_observe_regime_preserves_structured_detail_for_real_registry_refusal_shapes(status, body, expected):
    out = regime_consumer.observe_regime(lambda m, p, b: (status, body), session="2026-12-24", strategy_ids=["s"])
    assert out["status"] == "unavailable"
    assert out["reason"] == expected
    assert len(out["reason"]) <= 300


def test_observe_regime_refusal_reason_is_single_line_bounded_and_marked_when_truncated():
    multiline = regime_consumer.observe_regime(
        lambda m, p, b: (409, {"detail": {"code": "session_data_incomplete", "detail": "missing_datasets:a\nb\r\nc\u2028d\te"}}),
        session="2026-12-24",
        strategy_ids=["s"],
    )
    assert multiline["reason"] == "evaluate_refused:409:session_data_incomplete:missing_datasets:a b c d e"
    for ch in ("\n", "\r", "\u2028", "\u2029", "\x85", "\t"):
        assert ch not in multiline["reason"]

    prefix = "evaluate_refused:409:session_data_incomplete:missing_datasets:"
    exact_detail = "missing_datasets:" + "d" * (300 - len(prefix))
    exact = regime_consumer.observe_regime(
        lambda m, p, b: (409, {"detail": {"code": "session_data_incomplete", "detail": exact_detail}}),
        session="2026-12-24",
        strategy_ids=["s"],
    )
    assert len(exact["reason"]) == 300
    assert not exact["reason"].endswith("...[truncated]")

    long_detail = "missing_datasets:" + ",".join(f"dataset_name_{i:02d}" for i in range(30))
    truncated = regime_consumer.observe_regime(
        lambda m, p, b: (409, {"detail": {"code": "session_data_incomplete", "detail": long_detail}}),
        session="2026-12-24",
        strategy_ids=["s"],
    )
    assert len(truncated["reason"]) == 300
    assert truncated["reason"].startswith(prefix)
    assert truncated["reason"].endswith("...[truncated]")
    assert "\n" not in truncated["reason"]

    long_plain = "x" * 400
    plain_refusal = regime_consumer.observe_regime(
        lambda m, p, b: (403, {"detail": long_plain}),
        session="2026-12-24",
        strategy_ids=["s"],
    )
    assert plain_refusal["reason"] == f"evaluate_refused:403:{long_plain}"[:160]
    assert len(plain_refusal["reason"]) == 160

    long_code = "c" * 200
    code_only_refusal = regime_consumer.observe_regime(
        lambda m, p, b: (403, {"detail": {"code": long_code}}),
        session="2026-12-24",
        strategy_ids=["s"],
    )
    assert code_only_refusal["reason"] == f"evaluate_refused:403:{long_code}"[:160]
    assert len(code_only_refusal["reason"]) == 160


def test_observe_regime_refusal_never_leaks_url_token_or_secrets():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJwIn0.TOPSECRET_JWT"
    payload = {
        "detail": {
            "code": "session_data_incomplete",
            "detail": "missing_datasets:taifex_market_positions",
            "token": "DETAIL_SIBLING_SECRET",
            "url": "https://internal.example/detail",
        },
        "authorization": "Bearer BODY_SECRET",
        "url": "https://internal.example/root",
    }

    class RefusingHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(409)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), RefusingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        transport = regime_consumer.http_transport(
            f"http://127.0.0.1:{server.server_port}/secret?api_key=TOPSECRET_QUERY",
            jwt,
            "tenant-a",
        )
        out = regime_consumer.observe_regime(transport, session="2026-12-24", strategy_ids=["s"])
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert out["reason"] == "evaluate_refused:409:session_data_incomplete:missing_datasets:taifex_market_positions"
    for secret in ("TOPSECRET_QUERY", "TOPSECRET_JWT", "DETAIL_SIBLING_SECRET", "BODY_SECRET", "internal.example", "http://", "https://"):
        assert secret not in out["reason"]

    embedded = regime_consumer.observe_regime(
        lambda m, p, b: (
            409,
            {
                "detail": {
                    "code": "session_data_incomplete",
                    "detail": (
                        f"url=https://secret.example/path?k=1 Bearer EMBED_BEARER {jwt} "
                        "api_key=EMBED_KEY token=EMBED_TOK token:EMBED_COLON_TOK "
                        "Authorization: Token EMBED_AUTH_TOK"
                    ),
                }
            },
        ),
        session="2026-12-24",
        strategy_ids=["s"],
    )
    assert "[redacted]" in embedded["reason"]
    for secret in (
        "secret.example",
        "https://",
        "EMBED_BEARER",
        "TOPSECRET_JWT",
        "EMBED_KEY",
        "EMBED_TOK",
        "EMBED_COLON_TOK",
        "EMBED_AUTH_TOK",
    ):
        assert secret not in embedded["reason"]

    quoted = regime_consumer.observe_regime(
        lambda m, p, b: (
            409,
            {
                "detail": {
                    "code": "session_data_incomplete",
                    "detail": (
                        '{"token": "JSON_SECRET_TOK", "api_key": "JSON SECRET KEY", "note": "ok"} '
                        "'password': 'SINGLE_QUOTED_PW'"
                    ),
                }
            },
        ),
        session="2026-12-24",
        strategy_ids=["s"],
    )
    assert "[redacted]" in quoted["reason"]
    assert '"note": "ok"' in quoted["reason"]
    for secret in ("JSON_SECRET_TOK", "JSON SECRET KEY", "SINGLE_QUOTED_PW"):
        assert secret not in quoted["reason"]


def test_daily_cycle_distinguishes_missing_datasets_from_invisible_close_over_real_registry_route(
    system, monkeypatch, tmp_path
):
    from services.registry.regime import routes as regime_routes

    real_loader = regime_routes._observations_loader
    transport, calls, session, _ = _registry_transport(monkeypatch, observations="empty")
    store_root = tmp_path / "market_data_store"
    (store_root / "normalized" / "tw_index_daily").mkdir(parents=True)
    (store_root / "keyed" / "tw_market_breadth_daily").mkdir(parents=True)
    monkeypatch.delenv("PANTHEON_KEYED_DATASET_READER", raising=False)
    monkeypatch.setenv("REGISTRY_REGIME_STORE_ROOT", str(store_root))
    monkeypatch.setattr(regime_routes, "_observations_loader", real_loader)

    expected_missing = (
        "evaluate_refused:409:session_data_incomplete:missing_datasets:"
        "tw_market_institutional_flows,tw_market_margin_balances,"
        "taifex_market_positions,taifex_market_put_call,tw_macro_ndc"
    )
    controller, _state, owner, _pool = system
    persona = owner.list_json()[0]
    controller.owners.regime_transport = transport
    packet_missing = controller.consume_run(persona, "job-1", run(1))
    cycle_missing = packet_missing["persona_cycle"]

    assert calls == [("POST", "/api/registry/regime/evaluate")]
    assert packet_missing["status"] == "closed"
    assert cycle_missing["failure_reason"] is None
    assert cycle_missing["regime"]["reason"] == expected_missing
    assert cycle_missing["observe_bundle"]["regime"]["reason"] == expected_missing
    assert cycle_missing["regime_interpretation"]["regime_unavailable_reason"] == expected_missing

    transport_empty, calls_empty, session_empty, _ = _registry_transport(monkeypatch, observations="empty")
    expected_invisible = (
        f"evaluate_refused:409:session_data_incomplete:"
        f"tw_index_daily.close_not_visible:requested={session_empty},evaluated=none"
    )
    controller.owners.regime_transport = transport_empty
    packet_invisible = controller.consume_run(persona, "job-1", run(2))
    cycle_invisible = packet_invisible["persona_cycle"]

    assert calls_empty == [("POST", "/api/registry/regime/evaluate")]
    assert packet_invisible["status"] == "closed"
    assert cycle_invisible["failure_reason"] is None
    assert cycle_invisible["regime"]["reason"] == expected_invisible
    assert cycle_invisible["observe_bundle"]["regime"]["reason"] == expected_invisible
    assert cycle_invisible["regime_interpretation"]["regime_unavailable_reason"] == expected_invisible
    assert cycle_missing["regime"]["reason"] != cycle_invisible["regime"]["reason"]

    code_only_reason = "evaluate_refused:409:session_data_incomplete"
    observe_missing = copy.deepcopy(cycle_missing["observe_bundle"])
    observe_code_only = copy.deepcopy(observe_missing)
    observe_code_only["regime"]["reason"] = code_only_reason
    cycle_case = next(iter(cycle_missing["case_files"].values()))
    prompt_missing = regime_consumer._build_budgeted_case_prompt(persona, observe_missing, cycle_case)
    prompt_code_only = regime_consumer._build_budgeted_case_prompt(persona, observe_code_only, cycle_case)
    assert prompt_missing.count(expected_missing) == 1
    assert prompt_code_only.count(code_only_reason) == 1
    assert (
        len(prompt_missing.encode("utf-8")) - len(prompt_code_only.encode("utf-8"))
        == len(expected_missing.encode("utf-8")) - len(code_only_reason.encode("utf-8"))
        == 133
    )


def test_turn_input_size_is_recorded_and_gateway_overflow_is_a_named_failure(system):
    controller, state, owner, _ = system
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["turn_input_chars"] == len(state["prompts"][owner.list_json()[0]["persona_id"]])
    base = controller.turn_runner

    def overflow(persona_id, prompt, session_user=None):
        return SimpleNamespace(status="error", persona_id=persona_id, model="openclaw/x",
                               error="turn_context_overflow")
    controller.turn_runner = overflow
    refused = controller.consume_run(owner.list_json()[0], "job-1", run(2))
    assert refused["persona_cycle"]["failure_reason"] == "turn_context_overflow"
    assert refused["persona_cycle"]["turn_input_chars"] > 0

    def overflow_text(persona_id, prompt, session_user=None):
        return SimpleNamespace(status="completed", persona_id=persona_id, model="openclaw/x", error=None,
                               blocked_reason="turn_context_overflow", model_used="m", provider="p")
    controller.turn_runner = overflow_text
    refused = controller.consume_run(owner.list_json()[0], "job-1", run(3))
    assert refused["persona_cycle"]["failure_reason"] == "turn_context_overflow"
    controller.turn_runner = base


def test_observe_gives_the_cycle_at_most_the_last_twenty_pool_observation_rows(system):
    controller, state, owner, _ = system
    persona = next(p for p in owner.list_json() if p["persona_id"] == "persona-cycle-test")
    days = [(date(2026, 9, 1) + timedelta(days=i)).isoformat() for i in range(30)]
    state["obs"]["pcb-cycle"] = [{"date": d, "source_ref": "pool_risk_snapshot:pool-cycle:" + d, "gross_notional": 0.5,
                                  "gross_limit": 2.0, "drawdown": 0.0, "drawdown_limit": 0.1} for d in days]
    bundle = controller.owners.observe(persona)
    assert [r["date"] for r in bundle["observations"]] == days[-20:]


@pytest.mark.parametrize("payload", ["mandate", "case_file"])
def test_utf8_budget_refuses_the_complete_prompt_before_broker_or_model(system, monkeypatch, payload):
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    extra = "界" * 23000
    if payload == "mandate":
        persona["mandate"] = extra
    else:
        original = controller.owners.case_file
        def case_file(*args):
            result = original(*args)
            result["uncut_case_file"] = extra
            return result
        monkeypatch.setattr(controller.owners, "case_file", case_file)
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] == "turn_input_budget_exceeded"
    assert cycle["turn_input_bytes"] > TURN_INPUT_BYTES_BUDGET
    assert state["turns"] == 0 and state["broker_runs"] == {}
    assert cycle["turn_input_floor_bytes"] > TURN_INPUT_BYTES_BUDGET
    parts = cycle["turn_input_floor_parts_bytes"]
    assert sum(parts.values()) == cycle["turn_input_floor_bytes"]
    assert parts["case_file"] > 0 and parts["persona"] > 0
    assert parts["case_file" if payload == "case_file" else "persona"] >= len(extra.encode())
    if payload == "case_file":
        assert next(iter(cycle["case_files"].values()))["uncut_case_file"] == extra
    else:
        assert persona["mandate"] == extra
    expected = sorted(({"key": key, "bytes": len(json.dumps(value, ensure_ascii=False).encode())}
                       for key, value in cycle["observe_bundle"].items()), key=lambda x: (-x["bytes"], x["key"]))[:5]
    assert cycle["largest_observe_keys"] == expected
    assert read_packets(controller.path)[packet["packet_id"]]["persona_cycle"]["failure_reason"] == cycle["failure_reason"]


@pytest.mark.parametrize("mode", ["client", "gateway", "raised", "other"])
def test_timeout_packet_keeps_elapsed_and_input_size_and_other_errors_keep_their_reason(system, monkeypatch, mode):
    from integrations.openclaw.persona_ooda_runtime import run_persona_ooda_turn
    controller, state, owner, _ = system
    def runner(pid, prompt, **kwargs):
        if mode == "raised":
            raise TimeoutError("private exception detail")
        def post(*args):
            if mode == "client":
                raise TimeoutError("private exception detail")
            if mode == "other":
                raise OSError("connection refused")
            return b'{"status":"failed","error":{"message":"This operation was aborted"}}'
        return run_persona_ooda_turn(pid, prompt, post=post)
    controller.turn_runner = runner
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] == ("agent_turn_or_schema_unavailable:ValueError" if mode == "other"
                                       else "agent_turn_timeout")
    assert cycle["turn_input_bytes"] >= cycle["turn_input_chars"] > 0
    assert isinstance(cycle["turn_elapsed_ms"], int) and cycle["turn_elapsed_ms"] >= 0
    if mode != "raised":
        assert cycle["turn"]["status"] == "error"
        assert cycle["turn"]["elapsed_ms"] >= 0
    assert "private exception detail" not in json.dumps(packet)
    assert not cycle.get("decisions")


def test_packet_and_model_use_identical_telemetry_projection(system, monkeypatch):
    controller, state, owner, _ = system
    original = controller.owners.observe
    def observe(*args, **kwargs):
        bundle = original(*args, **kwargs)
        bundle["telemetry"][0]["_internal_cache"] = "large internal blob"
        bundle["telemetry"][0]["positions"] = [{"instrument_id": "2330.TW", "quantity": 100,
            "last_known_mark_lineage": {"blob": "x" * 8578}}]
        return bundle
    monkeypatch.setattr(controller.owners, "observe", observe)
    persona = owner.list_json()[0]
    packet = controller.consume_run(persona, "job-1", run(1))
    prompt = state["prompts"][persona["persona_id"]]
    prompt_observe = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
    cycle = packet["persona_cycle"]
    assert cycle["observe_bundle"]["telemetry"] == prompt_observe["telemetry"]
    assert cycle["turn_input_bytes"] == len(prompt.encode())
    assert read_packets(controller.path)[packet["packet_id"]]["persona_cycle"]["observe_bundle"] == cycle["observe_bundle"]


def test_brokered_turn_checks_utf8_bytes_at_the_boundary_before_registration():
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    calls = []
    controller = object.__new__(PersonaCycleController)
    controller.tool_broker = SimpleNamespace(register_run=lambda *args: calls.append(args) or {"run_ref": "r"})
    def runner(*args, **kwargs):
        calls.append("model")
        raise RuntimeError("boundary reached model")
    controller.turn_runner = runner
    persona = {"persona_id": "p"}
    exact = "界" * (TURN_INPUT_BYTES_BUDGET // 3) + "x" * (TURN_INPUT_BYTES_BUDGET % 3)
    with pytest.raises(regime_consumer.ToolRecordError, match="^turn_input_budget_exceeded$"):
        controller._brokered_turn(persona, exact + "x")
    assert calls == []
    with pytest.raises(RuntimeError, match="boundary reached model"):
        controller._brokered_turn(persona, exact)
    assert len(calls) == 2 and calls[-1] == "model"


def _returned_meeting_actions_fixture(persona_id, *, count=4, reason="修" * 2000, prior_count=8,
                                      excerpt_source="前次待修正分析" * 300):
    excerpt = excerpt_source.encode("utf-8")[:800].decode("utf-8", errors="ignore")
    runnable = []
    for n in range(1, count + 1):
        tid = f"rt-action-{n:032d}"
        prior_refs = [
            {
                "kind": "research_note",
                "artifact_id": f"prior-note-{n}-{i}",
                "checksum": f"{n:02x}{i:02x}" * 16,
                "excerpt": excerpt,
            }
            for i in range(prior_count)
        ]
        runnable.append({
            "ticket_id": tid,
            "action_id": tid,
            "revision": 2,
            "state": "returned",
            "review_status": "returned",
            "accepted": False,
            "owner": persona_id,
            "assignee": persona_id,
            "assignee_kind": "persona",
            "accountable_persona_id": persona_id,
            "reviewer_id": "consultation-svc",
            "meeting_id": "meeting-origin",
            "meeting_type": "MT-1",
            "subject_ref": f"pool:{persona_id}",
            "deliverable": "Compare staying flat with the current momentum allocation",
            "acceptance_criterion": "Cite the observed evidence and state the limitation",
            "due_at": "2026-11-24T00:00:00Z",
            "next_review": None,
            "evidence_refs": [],
            "human_input": False,
            "review_decision": {
                "decision": "return",
                "reason": reason,
                "review_source": "mtg-independent-review",
                "reviewed_by": "consultation-svc",
                "reviewed_at": "2026-11-25T00:00:00Z",
                "submission_revision": 1,
            },
            "prior_submission": {
                "status": "returned_prior_work",
                "revision": 1,
                "evidence_refs": prior_refs,
            },
        })
    return {
        "status": "observed",
        "runnable": runnable,
        "verified_results": [],
        "cursors": {"runnable": None, "verified_results": None},
        "page_size": 4,
        "pending_pages": {"runnable": False, "verified_results": False},
        "unavailable": [],
    }, excerpt


def test_full_returned_page_prompt_deduplicates_case_bounds_prior_previews_and_preserves_history(system, monkeypatch):
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    full_reason = "修" * 2000
    actions, full_excerpt = _returned_meeting_actions_fixture(pid, count=4, reason=full_reason, prior_count=8)
    monkeypatch.setattr(controller.owners, "observe_meeting_actions", lambda p, c: copy.deepcopy(actions))
    first_tid = actions["runnable"][0]["ticket_id"]
    state["answer"] = {"proposals": [{"kind": "no_action", "reason": "Review all four returned jobs",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_ticket:{first_tid}"]}]}
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None
    assert state["turns"] == 1
    prompt = state["prompts"][pid]
    prompt_bytes = len(prompt.encode("utf-8"))
    assert cycle["turn_input_bytes"] == prompt_bytes <= TURN_INPUT_BYTES_BUDGET

    prompt_observe = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
    prompt_case = json.loads(prompt.rsplit("\n", 1)[1])
    prompt_runnable = prompt_observe["meeting_actions"]["runnable"]
    assert len(prompt_runnable) == 4
    seen_notes = []
    for orig, sent in zip(actions["runnable"], prompt_runnable):
        for key in ("ticket_id", "revision", "state", "deliverable", "acceptance_criterion", "reviewer_id"):
            assert sent[key] == orig[key]
        assert sent["review_decision"] == orig["review_decision"]
        assert sent["review_decision"]["reason"] == full_reason
        assert sent["prior_submission"]["revision"] == 1
        assert len(sent["prior_submission"]["evidence_refs"]) == 8
        for orig_ref, sent_ref in zip(orig["prior_submission"]["evidence_refs"],
                                      sent["prior_submission"]["evidence_refs"]):
            assert sent_ref["kind"] == orig_ref["kind"]
            assert sent_ref["artifact_id"] == orig_ref["artifact_id"]
            assert sent_ref["checksum"] == orig_ref["checksum"]
            assert sent_ref["excerpt_truncated"] is True
            assert sent_ref["excerpt_original_bytes"] == len(full_excerpt.encode("utf-8"))
            assert sent_ref["excerpt_kept_bytes"] == len(sent_ref["excerpt"].encode("utf-8")) > 0
            assert full_excerpt.startswith(sent_ref["excerpt"])
            seen_notes.append((sent_ref["artifact_id"], sent_ref["checksum"]))
    assert len(seen_notes) == 32

    case_tickets = [i for i in prompt_case["groups"]["facts"]["items"] if i["kind"] == "meeting_action_ticket"]
    assert len(case_tickets) == 4
    for orig, item in zip(actions["runnable"], case_tickets):
        tid = orig["ticket_id"]
        assert item["item_id"] == f"facts:meeting_action_ticket:{tid}"
        sf = item["subject_fields"]
        assert sf["ticket_id"] == tid and sf["revision"] == 2
        assert sf["acceptance_criterion"] == orig["acceptance_criterion"]
        assert sf["review_decision"] == {"observe_ref": f"Observe.meeting_actions.runnable[ticket_id={tid}].review_decision"}
        assert sf["prior_submission"] == {"observe_ref": f"Observe.meeting_actions.runnable[ticket_id={tid}].prior_submission"}

    # Persisted packet keeps full untruncated owner evidence and full case file semantics.
    persisted_runnable = cycle["observe_bundle"]["meeting_actions"]["runnable"]
    assert all(
        ref["excerpt"] == full_excerpt and "excerpt_truncated" not in ref
        for row in persisted_runnable for ref in row["prior_submission"]["evidence_refs"]
    )
    persisted_case = next(iter(cycle["case_files"].values()))
    persisted_tickets = [i for i in persisted_case["groups"]["facts"]["items"] if i["kind"] == "meeting_action_ticket"]
    assert all(
        item["subject_fields"]["review_decision"] == orig["review_decision"]
        and item["subject_fields"]["prior_submission"] == orig["prior_submission"]
        for orig, item in zip(actions["runnable"], persisted_tickets)
    )


def test_small_returned_prompt_preserves_full_original_case_and_prompt_byte_exact(system, monkeypatch):
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    actions, full_excerpt = _returned_meeting_actions_fixture(pid, count=1, reason="修" * 200, prior_count=2)
    monkeypatch.setattr(controller.owners, "observe_meeting_actions", lambda p, c: copy.deepcopy(actions))
    orig_row = actions["runnable"][0]
    tid = orig_row["ticket_id"]
    state["answer"] = {"proposals": [{"kind": "no_action", "reason": "Review returned work",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_ticket:{tid}"]}]}
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None
    prompt = state["prompts"][pid]
    assert len(prompt.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
    persisted_case = next(iter(cycle["case_files"].values()))
    prompt_observe = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
    prompt_case = json.loads(prompt.rsplit("\n", 1)[1])
    assert prompt_case == persisted_case
    assert prompt == regime_consumer._render_case_file_prompt(persona, prompt_observe, persisted_case)
    assert (regime_consumer.build_case_file_prompt(persona, cycle["observe_bundle"], persisted_case)
            == regime_consumer._render_case_file_prompt(persona, cycle["observe_bundle"], persisted_case))
    refs = prompt_observe["meeting_actions"]["runnable"][0]["prior_submission"]["evidence_refs"]
    assert all(r["excerpt"] == full_excerpt and "excerpt_truncated" not in r for r in refs)
    ticket_item = next(i for i in prompt_case["groups"]["facts"]["items"] if i["kind"] == "meeting_action_ticket")
    assert ticket_item["subject_fields"]["review_decision"] == orig_row["review_decision"]
    assert ticket_item["subject_fields"]["prior_submission"] == orig_row["prior_submission"]


def test_over_budget_returned_prompt_deduplicates_before_truncating_prior_excerpts(system, monkeypatch):
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    # 3 tickets with full reasons + 4 prior notes: raw prompt exceeds 65536, deduplication alone fits <= 65536.
    actions, full_excerpt = _returned_meeting_actions_fixture(pid, count=3, reason="修" * 2000, prior_count=4)
    monkeypatch.setattr(controller.owners, "observe_meeting_actions", lambda p, c: copy.deepcopy(actions))
    first_tid = actions["runnable"][0]["ticket_id"]
    state["answer"] = {"proposals": [{"kind": "no_action", "reason": "Review returned work",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_ticket:{first_tid}"]}]}
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None
    persisted_case = next(iter(cycle["case_files"].values()))
    raw_prompt = regime_consumer._render_case_file_prompt(persona, cycle["observe_bundle"], persisted_case)
    assert len(raw_prompt.encode("utf-8")) > TURN_INPUT_BYTES_BUDGET
    prompt = state["prompts"][pid]
    assert len(prompt.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
    prompt_observe = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
    prompt_case = json.loads(prompt.rsplit("\n", 1)[1])
    for row in prompt_observe["meeting_actions"]["runnable"]:
        for ref in row["prior_submission"]["evidence_refs"]:
            assert ref["excerpt"] == full_excerpt and "excerpt_truncated" not in ref
    case_tickets = [i for i in prompt_case["groups"]["facts"]["items"] if i["kind"] == "meeting_action_ticket"]
    for orig, item in zip(actions["runnable"], case_tickets):
        tid = orig["ticket_id"]
        assert item["subject_fields"]["review_decision"] == {
            "observe_ref": f"Observe.meeting_actions.runnable[ticket_id={tid}].review_decision"
        }
        assert item["subject_fields"]["prior_submission"] == {
            "observe_ref": f"Observe.meeting_actions.runnable[ticket_id={tid}].prior_submission"
        }


def test_returned_work_with_oversize_immutable_inputs_still_fails_budget_before_broker(system, monkeypatch):
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    actions, _ = _returned_meeting_actions_fixture(pid, count=4, reason="修" * 2000, prior_count=8)
    monkeypatch.setattr(controller.owners, "observe_meeting_actions", lambda p, c: copy.deepcopy(actions))
    persona["mandate"] = "原" * 8000  # 24,000 UTF-8 bytes of immutable mandate pushes even zero-preview prompt > 65536
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] == "turn_input_budget_exceeded"
    assert cycle["turn_input_bytes"] > TURN_INPUT_BYTES_BUDGET
    assert state["turns"] == 0 and state["broker_runs"] == {}
    assert persona["mandate"] == "原" * 8000


def test_small_revision_prompt_preserves_full_original_case_and_proposal_cases_byte_exact():
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    pid = "persona-cycle-test"
    actions, full_excerpt = _returned_meeting_actions_fixture(pid, count=1, reason="修" * 200, prior_count=2)
    orig_row = actions["runnable"][0]
    observe = {"persona_id": pid, "meeting_actions": actions, "telemetry": []}
    base_case = {"case_file_id": "cf-1", "digest": "d1", "budgets": {},
                 "groups": {"facts": {"status": "ok", "items": []}}}
    cycle_case = regime_consumer._action_case_file(base_case, observe)
    proposal_case = regime_consumer._action_case_file(base_case, observe)
    draft = regime_consumer.CaseFileTurnOutput(proposals=[
        regime_consumer.CaseFileProposal(
            kind="no_action", reason="Inspect returned work", evidence_refs=[],
            case_file_item_ids=[f"facts:meeting_action_ticket:{orig_row['ticket_id']}"],
        )
    ])
    persona = {"persona_id": pid, "mandate": "m"}
    revision_prompt = regime_consumer.build_proposal_case_prompt(persona, observe, cycle_case, draft, {0: proposal_case})
    expected_original = (
        regime_consumer._render_case_file_prompt(persona, observe, cycle_case)
        + regime_consumer._revision_prompt_suffix(draft, {"0": dict(proposal_case)})
    )
    assert len(expected_original.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
    assert revision_prompt == expected_original
    prompt_observe = json.loads(revision_prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
    refs = prompt_observe["meeting_actions"]["runnable"][0]["prior_submission"]["evidence_refs"]
    assert all(r["excerpt"] == full_excerpt and "excerpt_truncated" not in r for r in refs)
    proposal_cases_json = json.loads(revision_prompt.split("ProposalCaseFiles: ", 1)[1])
    item = proposal_cases_json["0"]["groups"]["facts"]["items"][0]
    assert item["subject_fields"]["review_decision"] == orig_row["review_decision"]
    assert item["subject_fields"]["prior_submission"] == orig_row["prior_submission"]


def test_revision_prompt_deduplicates_proposal_case_files_and_fits_budget():
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    pid = "persona-cycle-test"
    actions, _ = _returned_meeting_actions_fixture(pid, count=4, reason="修" * 2000, prior_count=8)
    observe = {"persona_id": pid, "meeting_actions": actions, "telemetry": []}
    base_case = {"case_file_id": "cf-1", "digest": "d1", "budgets": {},
                 "groups": {"facts": {"status": "ok", "items": []}}}
    cycle_case = regime_consumer._action_case_file(base_case, observe)
    proposal_case = regime_consumer._action_case_file(base_case, observe)
    draft = regime_consumer.CaseFileTurnOutput(proposals=[
        regime_consumer.CaseFileProposal(
            kind="no_action", reason="Inspect returned work", evidence_refs=[],
            case_file_item_ids=[f"facts:meeting_action_ticket:{actions['runnable'][0]['ticket_id']}"],
        )
    ])
    revision_prompt = regime_consumer.build_proposal_case_prompt(
        {"persona_id": pid, "mandate": "m"}, observe, cycle_case, draft, {0: proposal_case})
    assert len(revision_prompt.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
    proposal_cases_json = json.loads(revision_prompt.split("ProposalCaseFiles: ", 1)[1])
    cycle_json = json.loads(revision_prompt.split("\nRevision:", 1)[0].rsplit("\n", 1)[1])
    for item in proposal_cases_json["0"]["groups"]["facts"]["items"]:
        if "case_file_ref" in item:
            item = next(i for i in cycle_json["groups"]["facts"]["items"] if i["item_id"] == item["item_id"])
        tid = item["subject_fields"]["ticket_id"]
        assert item["subject_fields"]["review_decision"] == {
            "observe_ref": f"Observe.meeting_actions.runnable[ticket_id={tid}].review_decision"
        }
        assert item["subject_fields"]["prior_submission"] == {
            "observe_ref": f"Observe.meeting_actions.runnable[ticket_id={tid}].prior_submission"
        }


def test_prompt_observe_and_snapshot_compaction_are_lossless_scoped_and_idempotent():
    book = {
        "member_id": "artifact-1",
        "checksum": "sha256:" + "a" * 64,
        "dates": [f"2026-10-{d:02d}" for d in range(1, 21)],
        "returns": [0.001] * 20,
    }
    different_book = {**book, "member_id": "artifact-2", "returns": [0.002] * 20}
    obs_rows = [{"as_of": f"2026-10-{d:02d}", "gross": 0.5} for d in range(1, 11)]
    observe = {
        "books": {"artifact-1": copy.deepcopy(book), "artifact-2": {**different_book, "extra": 1}},
        "observations": copy.deepcopy(obs_rows),
        "telemetry": [{
            "runtime_id": "rt-1",
            "member_virtual_books": [copy.deepcopy(book), copy.deepcopy(different_book)],
            "pool_observations": copy.deepcopy(obs_rows),
        }],
        "meeting_actions": {
            "runnable": [{
                "ticket_id": "t-1",
                "evidence_refs": [
                    {"kind": "research_note", "artifact_id": "human-note", "checksum": "h" * 64, "excerpt": "human"},
                    {"kind": "meeting_case_item", "artifact_id": "facts:a", "checksum": "1" * 64,
                     "meeting_id": "mtg-old", "case_file_id": "cf-old", "excerpt": "證" * 20},
                    {"kind": "meeting_case_item", "artifact_id": "facts:b", "checksum": "1" * 64,
                     "meeting_id": "mtg-old", "case_file_id": "cf-old", "excerpt": "證" * 20},
                    # Same checksum but different meeting identity gets its own distinct snapshot key.
                    {"kind": "meeting_case_item", "artifact_id": "facts:a", "checksum": "1" * 64,
                     "meeting_id": "mtg-new", "case_file_id": "cf-new", "excerpt": "新" * 20},
                    {"kind": "meeting_case_item", "artifact_id": "facts:b", "checksum": "1" * 64,
                     "meeting_id": "mtg-new", "case_file_id": "cf-new", "excerpt": "新" * 20},
                    # Singleton meeting_case_item stays expanded.
                    {"kind": "meeting_case_item", "artifact_id": "facts:solo", "checksum": "2" * 64,
                     "meeting_id": "mtg-solo", "case_file_id": "cf-solo", "excerpt": "獨"},
                ],
            }],
            "verified_results": [],
        },
    }
    orig_copy = copy.deepcopy(observe)
    proj = regime_consumer._project_observe_for_prompt(observe)
    assert observe == orig_copy
    assert proj["telemetry"][0]["member_virtual_books"] == [
        {"observe_ref": "Observe.books[artifact-1]"},
        different_book,
    ]
    assert proj["telemetry"][0]["pool_observations"] == {"observe_ref": "Observe.observations"}

    compact = regime_consumer._compact_action_snapshot_fields(proj)
    assert compact == regime_consumer._compact_action_snapshot_fields(compact)
    row = compact["meeting_actions"]["runnable"][0]
    snaps = row["source_snapshots"]
    assert snaps == {
        "s1": {"kind": "meeting_case_item", "checksum": "1" * 64, "meeting_id": "mtg-old", "case_file_id": "cf-old"},
        "s2": {"kind": "meeting_case_item", "checksum": "1" * 64, "meeting_id": "mtg-new", "case_file_id": "cf-new"},
    }
    assert row["evidence_refs"][0] == orig_copy["meeting_actions"]["runnable"][0]["evidence_refs"][0]
    assert row["evidence_refs"][-1] == orig_copy["meeting_actions"]["runnable"][0]["evidence_refs"][-1]
    reconstructed = [
        {**snaps[r["snapshot"]], **{k: v for k, v in r.items() if k != "snapshot"}} if "snapshot" in r else r
        for r in row["evidence_refs"]
    ]
    assert reconstructed == orig_copy["meeting_actions"]["runnable"][0]["evidence_refs"]

    # Sub-character UTF-8 limit omits excerpt cleanly rather than writing empty excerpt text.
    tiny = regime_consumer._bound_action_source_excerpts(compact, 1)
    tiny_row = tiny["meeting_actions"]["runnable"][0]
    assert tiny_row["source_excerpts_omitted"] is True
    for ref in tiny_row["evidence_refs"]:
        if "excerpt" in ref:
            assert ref["excerpt"] != ""


def _safe_live_telemetry_bundle(persona_id: str, artifact_id: str, *, obs_count: int = 13,
                                extra_book_note: str = "") -> tuple[dict, dict]:
    """Safe synthetic fixture matching live telemetry structure (overlaid net_of_costs book,
    lifecycle identity copy, elided equity tail, positions, pool risk snapshot)."""
    dates = [f"2026-11-{d:02d}" for d in range(1, 15)]
    gross_returns = [round(0.0012 * (i + 1), 6) for i in range(14)]
    net_returns = [round(r - 0.0003, 6) for r in gross_returns]
    fills = [
        {
            "fill_id": f"fill-{artifact_id[-6:]}-{i:02d}",
            "as_of": dates[i],
            "side": "buy" if i % 2 == 0 else "sell",
            "qty": 100,
            "price": round(100.0 + i * 1.5, 2),
            "fee": 14.25,
            "tax": 30.0 if i % 2 else 0.0,
            "source_ref": f"market://twse/2330.TW/{dates[i]}",
            "note": f"成交\"{i}\"\\測試\n{extra_book_note}" + ("數" * 95),
        }
        for i in range(14)
    ]
    net_of_costs = {
        "basis": "net_of_costs_after_tw_fee_and_tax",
        "is_real_order": False,
        "max_drawdown": 0.0842,
        "observation_count": 14,
        "periods_per_year": 252,
        "return_series": list(net_returns),
        "returns": list(net_returns),
        "sharpe_ratio": 1.18,
        "sharpe_undefined_reason": None,
        "total_return": 0.0915,
    }
    raw_book = {
        "member_id": artifact_id,
        "artifact_id": artifact_id,
        "binding_id": f"bind-{artifact_id[-6:]}",
        "checksum": "sha256:" + "c" * 64,
        "envelope_checksum": "sha256:" + "d" * 64,
        "as_of": "2026-12-03",
        "version": 14,
        "basis": "gross_virtual_mark",
        "is_real_order": False,
        "max_drawdown": 0.0791,
        "observation_count": 14,
        "periods_per_year": 252,
        "return_series": list(gross_returns),
        "returns": list(gross_returns),
        "sharpe_ratio": 1.31,
        "sharpe_undefined_reason": None,
        "total_return": 0.0987,
        "dates": dates,
        "fills": fills,
        "fill_gaps": [{"date": "2026-11-19", "reason": "missing_next_open", "detail": "缺價\"補錄\"\\紀錄" + ("錄" * 80)}],
        "admission_fill": {"as_of": "2026-11-16", "status": "replayed", "detail": "x" * 240},
        "baseline": {"status": "no_approved_baseline", "reason": "backtest_run_missing", "key": f"tenant-a/{persona_id}/{artifact_id}"},
        "baseline_comparison": {"status": "unavailable", "reason": "backtest_run_missing", "detail": "b" * 240},
        "net_of_costs": net_of_costs,
        "source_ref": f"telemetry://member-virtual-books/{artifact_id}",
        "underlyings": ["2330.TW"],
        "virtual_only": True,
        "marks_complete": True,
    }
    overlaid_book = {**copy.deepcopy(raw_book), **copy.deepcopy(net_of_costs)}
    observations = [
        {"as_of": f"2026-11-{d:02d}", "equity": 1000000.0 + d * 1200.0, "gross_exposure": 0.15,
         "drawdown": 0.02, "status": "known", "source": f"obs-row-{d:02d}-" + ("v" * 80)}
        for d in range(1, obs_count + 1)
    ]
    shared_identity = {
        "aggregate_id": f"agg-{persona_id[-8:]}",
        "aggregate_type": "paper_runtime",
        "artifact_id": artifact_id,
        "artifact_version": "v14",
        "authority_refs": [f"auth://tenant-a/runtime/{persona_id}", f"auth://tenant-a/pool/{persona_id}"],
        "binding_id": f"bind-{artifact_id[-6:]}",
        "capital_pool_id": f"pool-{persona_id[-8:]}",
        "causal_parent_id": "evt-parent-00000000000000000000000000",
        "correlation_envelope": {
            "journey_id": f"jrn-{persona_id[-8:]}",
            "causation_event_id": "evt-cause-0000000000000000000000000",
            "correlation_id": "corr-000000000000000000000000000000",
            "event_id": "evt-00000000000000000000000000000000",
            "trace_id": "trace-000000000000000000000000000000",
            "event_time": "2026-12-04T09:55:00Z",
            "received_at": "2026-12-04T09:55:01Z",
            "schema_version": "lifecycle.envelope.v2",
        },
        "deployment_stage": "paper",
        "environment": "dev",
        "execution_mode": "paper",
        "journey_id": f"jrn-{persona_id[-8:]}",
        "loop_run_id": f"loop-run-{persona_id[-8:]}-20261204-001",
        "persona_capital_binding_id": f"pcb-{persona_id[-8:]}",
        "plan_id": f"plan-{persona_id[-8:]}-v14",
        "run_id": f"run-{persona_id[-8:]}-20261204-001",
        "runtime_id": f"rt-{persona_id[-8:]}",
        "sequence_no": 42,
        "signal_id": "sig-00000000000000000000000000000000",
        "source_mode": "paper",
        "tenant_id": "tenant-a",
        "trace_id": "trace-000000000000000000000000000000",
    }
    valued_points = [
        {"as_of": f"2026-11-{20 + i:02d}", "equity": 1005000.0 + i * 500.0, "status": "known",
         "cash": 850000.0, "market_value": 155000.0 + i * 500.0, "valuation_note": "點位" + ("值" * 70)}
        for i in range(4)
    ]
    position = {
        "instrument_id": "2330.TW",
        "symbol": "2330",
        "quantity": 1000,
        "average_price": 980.5,
        "mark_price": 1015.0,
        "market_value": 1015000.0,
        "unrealized_pnl": 34500.0,
        "realized_pnl": 0.0,
        "mark_as_of": "2026-12-03",
        "mark_source_ref": "market://twse/2330.TW/2026-12-03",
        "mark_calendar_evidence": {"session": "2026-12-03", "official_close": True, "detail": "c" * 1600},
    }
    telemetry_row = {
        **copy.deepcopy(shared_identity),
        "member_virtual_books": [raw_book],
        "pool_observations": [copy.deepcopy(observations[-1])],
        "pool_observations_elided": {"elided": True, "length": obs_count, "sha256": "e" * 64, "source_ref": f"telemetry://runtime-summaries/rt-{persona_id[-8:]}"},
        "last_lifecycle_identity": {
            **copy.deepcopy(shared_identity),
            "created_at": "2026-12-04T09:55:01Z",
            "event_id": "evt-last-00000000000000000000000000",
            "event_type": "mark_updated",
            "metadata": {"source_ref": "telemetry://events/evt-last", "note": "元資料\"反斜線\"\\\n保留"},
            "target": {"kind": "runtime", "id": f"rt-{persona_id[-8:]}", "detail": "target-snapshot"},
        },
        "positions": [position],
        "pool_risk_snapshots": [{"as_of": "2026-12-03", "equity": 1015000.0, "gross_exposure": 0.15,
                                 "drawdown_pct": 0.02, "detail": "r" * 1700}],
        "quarter_equity_observations_elided": {
            "elided": True, "length": 35, "sha256": "q" * 64,
            "source_ref": f"telemetry://runtime-summaries/rt-{persona_id[-8:]}",
            "first_as_of": "2026-10-01", "last_as_of": "2026-12-03",
            "latest_valued": copy.deepcopy(valued_points[-1]),
            "last_valued": valued_points,
        },
        "fill_rate_details": {"status": "ok", "numerator": 14, "denominator": 14, "detail": "f" * 500},
        "instrument_counterfactuals": [{"instrument_id": "2330.TW", "pnl_cf": 1200.0, "detail": "i" * 350}],
        "projection_diagnostics": {"binding_rollover_rejection_count": 0, "detail": "p" * 350},
        "recent_lifecycle_event_ids": [f"evt-recent-{i:02d}-{'0'*24}" for i in range(9)],
        "pnl": 34500.0,
        "drawdown": 0.02,
        "ledger_cash": 850000.0,
    }
    observe = {
        "persona_id": persona_id,
        "tenant_id": "tenant-a",
        "persona_capital_binding_id": f"pcb-{persona_id[-8:]}",
        "telemetry": [telemetry_row],
        "books": {artifact_id: overlaid_book},
        "observations": observations,
        "pool": {"pool_version": 14, "members": [{"artifact_ref": artifact_id, "weight": 1.0}], "policy": "p" * 3100},
        "pool_exposures": {"self": {"gross": 0.15, "detail": "x" * 1450}},
        "harness": {"version": 7, "rules": "h" * 1500},
        "pool_health": {"status": "degraded", "demand_reasons": ["insufficient_window"], "detail": "k" * 450},
        "retrieved_memory": {"status": "ok", "summary": "m" * 550},
        "cycle_subject": {"shortfall": ["window"], "families": ["close_to_close_momentum"], "underlyings": ["2330"], "member_refs": [artifact_id]},
        "regime": {"status": "unavailable", "reason": "incomplete_data"},
        "unavailable": [],
    }
    base_case = {
        "case_file_id": f"casefile-{persona_id[-8:]}",
        "digest": "9" * 64,
        "budgets": {},
        "groups": {
            "facts": {
                "status": "ok",
                "items": [
                    {"item_id": f"facts:registry_entry:{artifact_id}", "group": "facts", "kind": "registry_entry",
                     "source_owner": "registry", "source_id": artifact_id, "excerpt": "Registry entry " + ("r" * 600),
                     "subject_fields": {"strategy_id": "close_to_close_momentum", "approved_scope": "paper"}},
                    {"item_id": f"facts:strategy_pool:{persona_id}@14", "group": "facts", "kind": "strategy_pool",
                     "source_owner": "persona", "source_id": f"{persona_id}@14", "excerpt": "Strategy pool " + ("p" * 500),
                     "subject_fields": {"pool_version": 14}},
                    {"item_id": f"facts:member_virtual_book:{artifact_id}", "group": "facts", "kind": "member_virtual_book",
                     "source_owner": "telemetry", "source_id": artifact_id, "excerpt": "Member book " + ("b" * 500),
                     "subject_fields": {"member_id": artifact_id, "observation_count": 14}},
                ],
            },
            "similar_history": {"status": "ok", "items": []},
            "lessons": {"status": "ok", "items": []},
            "evidence": {"status": "ok", "items": []},
        },
    }
    return observe, base_case


def test_live_telemetry_projection_preserves_gross_vs_net_versions_scope_and_escaped_unicode():
    observe, base_case = _safe_live_telemetry_bundle(
        "persona-live-shape-unit", "artifact-paper-001", extra_book_note="unicode🚀\"quote\"\\"
    )
    # Add a second book in telemetry with a DIFFERENT version/as_of so it must NOT collapse into Observe.books.
    other_version_book = copy.deepcopy(observe["telemetry"][0]["member_virtual_books"][0])
    other_version_book["version"] = 13
    other_version_book["as_of"] = "2026-12-02"
    observe["telemetry"][0]["member_virtual_books"].append(other_version_book)

    # Add a second telemetry row whose last_lifecycle_identity has a DIFFERENT runtime_id (must NOT collapse)
    # and a different latest_valued (must NOT collapse) and a non-tail pool_observations (must NOT collapse).
    mismatched_row = copy.deepcopy(observe["telemetry"][0])
    mismatched_row["runtime_id"] = "rt-other"
    mismatched_row["member_virtual_books"] = []
    mismatched_row["pool_observations"] = [copy.deepcopy(observe["observations"][0])]
    mismatched_row["quarter_equity_observations_elided"]["latest_valued"] = {
        **copy.deepcopy(mismatched_row["quarter_equity_observations_elided"]["last_valued"][-1]),
        "equity": 999999.0,
    }
    observe["telemetry"].append(mismatched_row)

    # Add a third telemetry row where bool vs int differs on a shared key (must be preserved as diff, never conflated).
    bool_int_row = copy.deepcopy(observe["telemetry"][0])
    bool_int_row["member_virtual_books"] = []
    bool_int_row["sequence_no"] = True  # bool True != int 42
    bool_int_row["last_lifecycle_identity"]["sequence_no"] = 1  # int 1 != bool True
    observe["telemetry"].append(bool_int_row)

    # Add verified_results for same-version vs differing-revision CaseFile test.
    vr_same = {
        "ticket_id": "rt-action-vr-same",
        "revision": 1,
        "state": "submitted",
        "review_status": "submitted",
        "accepted": False,
        "owner": "persona-live-shape-unit",
        "assignee": "persona-live-shape-unit",
        "assignee_kind": "persona",
        "accountable_persona_id": "persona-live-shape-unit",
        "reviewer_id": "consultation-svc",
        "deliverable": "Read-only diagnostic \"quoted\"\\中文",
        "acceptance_criterion": "Verify baseline key and high-water reproducibility. " + ("驗" * 240),
        "meeting_id": "mtg-vr-1",
        "meeting_type": "MT-1",
        "subject_ref": "pool:persona-live-shape-unit",
        "next_review": "Next MT-1 review",
        "human_input": False,
        "evidence_refs": [{"kind": "research_note", "artifact_id": "note-vr-1", "checksum": "1" * 64, "excerpt": "摘要" * 80}],
    }
    vr_diff = {**copy.deepcopy(vr_same), "ticket_id": "rt-action-vr-diff", "revision": 2}
    observe["meeting_actions"] = {"status": "observed", "runnable": [], "verified_results": [vr_same, vr_diff]}
    case = regime_consumer._action_case_file(base_case, observe)
    # Mutate ONLY the CaseFile's vr_diff item revision to simulate a stale/different version in CaseFile.
    for it in case["groups"]["facts"]["items"]:
        if it.get("source_id") == "rt-action-vr-diff":
            it["subject_fields"]["revision"] = 1

    observe_before = copy.deepcopy(observe)
    case_before = copy.deepcopy(case)
    proj_obs = regime_consumer._project_observe_for_prompt(observe)
    proj_case = regime_consumer._project_case_file_for_prompt(case, observe)

    assert observe == observe_before
    assert case == case_before
    assert proj_obs == regime_consumer._project_observe_for_prompt(proj_obs)
    assert proj_case == regime_consumer._project_case_file_for_prompt(proj_case, observe)

    # Row 0: overlaid book collapses identical keys while preserving ALL gross valuation differences losslessly.
    mvb0 = proj_obs["telemetry"][0]["member_virtual_books"]
    assert mvb0[0]["observe_ref"] == "Observe.books[artifact-paper-001]"
    assert mvb0[0]["basis"] == "gross_virtual_mark"
    assert mvb0[0]["total_return"] == 0.0987
    assert proj_obs["books"]["artifact-paper-001"]["basis"] == "net_of_costs_after_tw_fee_and_tax"
    assert proj_obs["books"]["artifact-paper-001"]["total_return"] == 0.0915
    reconstructed_book = {**proj_obs["books"]["artifact-paper-001"], **{k: v for k, v in mvb0[0].items() if k != "observe_ref"}}
    assert regime_consumer._json_equal(reconstructed_book, observe["telemetry"][0]["member_virtual_books"][0])
    # Differing version/as_of book stays completely uncollapsed.
    assert mvb0[1] == other_version_book
    # Pool observations tail & elided latest_valued & last_lifecycle_identity anchored losslessly.
    assert proj_obs["telemetry"][0]["pool_observations"] == {"observe_ref": "Observe.observations[-1:]"}
    assert proj_obs["telemetry"][0]["quarter_equity_observations_elided"]["latest_valued"] == {
        "observe_ref": "Observe.telemetry[0].quarter_equity_observations_elided.last_valued[-1]"
    }
    lli0 = proj_obs["telemetry"][0]["last_lifecycle_identity"]
    assert lli0["observe_ref"] == "Observe.telemetry[0]"
    assert lli0["metadata"] == observe["telemetry"][0]["last_lifecycle_identity"]["metadata"]
    assert lli0["target"] == observe["telemetry"][0]["last_lifecycle_identity"]["target"]
    reconstructed_lli = {
        **{k: proj_obs["telemetry"][0][k] for k in lli0["same_fields"]},
        **{k: v for k, v in lli0.items() if k not in {"observe_ref", "same_fields"}},
    }
    assert regime_consumer._json_equal(reconstructed_lli, observe["telemetry"][0]["last_lifecycle_identity"])
    # Positions preserved verbatim.
    assert proj_obs["telemetry"][0]["positions"] == observe["telemetry"][0]["positions"]

    # Row 1: mismatched scope / non-tail / differing latest_valued stay uncollapsed.
    assert proj_obs["telemetry"][1]["last_lifecycle_identity"] == mismatched_row["last_lifecycle_identity"]
    assert proj_obs["telemetry"][1]["pool_observations"] == mismatched_row["pool_observations"]
    assert proj_obs["telemetry"][1]["quarter_equity_observations_elided"]["latest_valued"] == (
        mismatched_row["quarter_equity_observations_elided"]["latest_valued"]
    )
    # Row 2: bool True vs int 1 preserved as diff (never conflated).
    lli2 = proj_obs["telemetry"][2]["last_lifecycle_identity"]
    assert "sequence_no" not in lli2["same_fields"] and lli2["sequence_no"] == 1 and type(lli2["sequence_no"]) is int

    # CaseFile: same-revision meeting_action_result collapses matching fields while keeping awaiting_chair_review & excerpt;
    # differing-revision meeting_action_result stays uncollapsed.
    items_by_id = {i["item_id"]: i for i in proj_case["groups"]["facts"]["items"]}
    same_item = items_by_id["facts:meeting_action_result:rt-action-vr-same"]
    assert same_item["subject_fields"] == {
        "observe_ref": "Observe.meeting_actions.verified_results[ticket_id=rt-action-vr-same]",
        "awaiting_chair_review": True,
    }
    assert "[awaiting_chair_review; not_adopted]" in same_item["excerpt"]
    diff_item = items_by_id["facts:meeting_action_result:rt-action-vr-diff"]
    assert "observe_ref" not in diff_item["subject_fields"]
    assert diff_item["subject_fields"]["revision"] == 1


@pytest.mark.parametrize("shape", ["verified_heavy_chengchuan", "returned_plus_verified_qinghe"])
def test_live_telemetry_both_observed_shapes_fit_initial_revision_fit_path_and_refuse_oversize(shape):
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    from services.consultation.meeting_outputs import source_identity

    pid = f"persona-{shape[:12]}"
    artifact_id = f"artifact-paper-{shape[:8]}"
    observe, base_case = _safe_live_telemetry_bundle(
        pid, artifact_id, obs_count=13 if shape == "verified_heavy_chengchuan" else 9
    )
    mandate = "遵守台股 Paper 紀律：不以缺值推斷方向，不變更交易狀態，僅依實際證據提案。" + ("紀" * 60)
    persona = {"persona_id": pid, "mandate": mandate}

    if shape == "verified_heavy_chengchuan":
        verified = [
            {
                "ticket_id": f"rt-action-vr-{i}",
                "action_id": f"rt-action-vr-{i}",
                "revision": 1,
                "state": "submitted",
                "review_status": "submitted",
                "accepted": False,
                "owner": pid,
                "assignee": pid,
                "assignee_kind": "persona",
                "accountable_persona_id": pid,
                "reviewer_id": "consultation-svc",
                "deliverable": f"Read-only diagnostic note {i} " + ("d" * 240),
                "acceptance_criterion": f"Record exact baseline key and reproducible health {i}. " + ("a" * 580),
                "meeting_id": f"mtg-vr-{i}",
                "meeting_type": "MT-1" if i != 2 else "MT-2",
                "subject_ref": f"pool:{pid}",
                "next_review": f"Next review {i}",
                "human_input": False,
                "evidence_refs": [{
                    "kind": "research_note",
                    "artifact_id": f"note-vr-{i}",
                    "checksum": f"{i:02x}" * 32,
                    "excerpt": f"診斷摘要{i}：" + ("摘" * 250),
                }],
            }
            for i in range(1, 4)
        ]
        observe["meeting_actions"] = {"status": "observed", "runnable": [], "verified_results": verified}
        waiting_count = 5
    else:
        issuing_refs = [
            {"kind": "meeting_case_item", "artifact_id": f"facts:item:{i}", "checksum": "1" * 64,
             "meeting_id": "mtg-issuing-1", "case_file_id": "cf-issuing-1", "excerpt": f"原證{i}：" + ("原" * 120)}
            for i in range(3)
        ]
        reviewer_refs = [
            {"kind": "meeting_case_item", "artifact_id": f"facts:item:{i}", "checksum": "2" * 64,
             "meeting_id": "mtg-review-2", "case_file_id": "cf-review-2", "excerpt": f"審證{i}：" + ("審" * 120)}
            for i in range(3)
        ]
        returned_row = {
            "ticket_id": "rt-action-ret-1",
            "action_id": "rt-action-ret-1",
            "revision": 2,
            "state": "returned",
            "review_status": "returned",
            "accepted": False,
            "owner": pid,
            "assignee": pid,
            "assignee_kind": "persona",
            "accountable_persona_id": pid,
            "reviewer_id": "consultation-svc",
            "deliverable": "research_note",
            "acceptance_criterion": "Cite verifiable backtest match and observed high-water history. " + ("c" * 600),
            "meeting_id": "mtg-issuing-1",
            "meeting_type": "MT-1",
            "subject_ref": f"pool:{pid}",
            "next_review": "Next MT-1 review",
            "human_input": False,
            "evidence_refs": issuing_refs + reviewer_refs,
            "review_decision": {
                "decision": "return",
                "reason": "修正要求：請區分發行快照與審查快照並補充可重現證據。" + ("修" * 180),
                "review_source": "mtg-review-2",
                "reviewed_by": "consultation-svc",
                "reviewed_at": "2026-12-03T10:08:57Z",
                "submission_revision": 1,
            },
            "reviewer_sources": {"status": "ok", "meeting_id": "mtg-review-2", "case_file_id": "cf-review-2", "unavailable": []},
            "prior_submission": {
                "status": "returned_prior_work",
                "revision": 1,
                "evidence_refs": [{"kind": "research_note", "artifact_id": "note-prior-1", "checksum": "9" * 64, "excerpt": "前稿" * 240}],
            },
        }
        verified_row = {
            "ticket_id": "rt-action-vr-1",
            "action_id": "rt-action-vr-1",
            "revision": 1,
            "state": "submitted",
            "review_status": "submitted",
            "accepted": False,
            "owner": pid,
            "assignee": pid,
            "assignee_kind": "persona",
            "accountable_persona_id": pid,
            "reviewer_id": "consultation-svc",
            "deliverable": "Read-only research note " + ("v" * 340),
            "acceptance_criterion": "Verify baseline key and coverage " + ("w" * 380),
            "meeting_id": "mtg-vr-1",
            "meeting_type": "MT-1",
            "subject_ref": f"pool:{pid}",
            "next_review": "Next MT-1 review",
            "human_input": False,
            "evidence_refs": [{"kind": "research_note", "artifact_id": "note-vr-1", "checksum": "8" * 64, "excerpt": "已交摘要" * 160}],
        }
        observe["meeting_actions"] = {"status": "observed", "runnable": [returned_row], "verified_results": [verified_row]}
        waiting_count = 4

    observe["lesson_endorsement_waiting"] = {
        "source_packet_id": f"ooda-prev-{shape[:8]}",
        "source_recorded_at": "2026-12-03T10:00:00Z",
        "pending_count": waiting_count,
        "candidates": [
            {"lesson_candidate_id": f"lc-{shape[:4]}-{i:04d}-0000-000000000000", "status": "pending", "reason": "human_endorsement_required"}
            for i in range(waiting_count)
        ],
    }
    case = regime_consumer._action_case_file(base_case, observe)
    observe_before = copy.deepcopy(observe)
    case_before = copy.deepcopy(case)

    # Confirm the unprojected prompt exceeds 65,536 bytes (reproducing the live failure shape).
    raw_prompt = regime_consumer._render_case_file_prompt(persona, observe, case)
    assert len(raw_prompt.encode("utf-8")) > TURN_INPUT_BYTES_BUDGET

    # 1. Initial prompt fits <= 65,536 bytes without mutating inputs, preserving citations, valuations, positions, and mandates.
    prompt = regime_consumer.build_case_file_prompt(persona, observe, case)
    assert observe == observe_before and case == case_before
    assert len(prompt.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
    prompt_persona = json.loads(prompt.split("Persona:\n", 1)[1].split("\nObserve:\n", 1)[0])
    assert prompt_persona["mandate"] == mandate
    prompt_obs = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
    prompt_case = json.loads(prompt.rsplit("\n", 1)[1])
    orig_ids = regime_consumer.case_file_item_ids(case)
    assert regime_consumer.case_file_item_ids(prompt_case) == orig_ids
    assert prompt_obs["books"][artifact_id]["basis"] == "net_of_costs_after_tw_fee_and_tax"
    assert prompt_obs["telemetry"][0]["member_virtual_books"][0]["basis"] == "gross_virtual_mark"
    assert prompt_obs["telemetry"][0]["positions"] == observe["telemetry"][0]["positions"]
    for lane in ("runnable", "verified_results"):
        for orig_r, sent_r in zip(observe["meeting_actions"][lane], prompt_obs["meeting_actions"][lane]):
            assert sent_r["acceptance_criterion"] == orig_r["acceptance_criterion"]
            assert sent_r.get("review_decision") == orig_r.get("review_decision")
            snaps = sent_r.get("source_snapshots") or {}
            expanded = [
                {**snaps[r["snapshot"]], "artifact_id": r["artifact_id"]} if "snapshot" in r else source_identity(r)
                for r in sent_r["evidence_refs"]
            ]
            assert expanded == [source_identity(r) for r in orig_r["evidence_refs"]]

    # 2. Revision turn fits <= 65,536 bytes, keeps every item_id, and preserves proposal-specific items verbatim.
    proposal_case = copy.deepcopy(case)
    extra_item = {
        "item_id": "evidence:proposal_specific:001", "group": "evidence", "kind": "backtest_check",
        "source_owner": "research", "source_id": "bt-001", "excerpt": "Proposal-specific evidence retained verbatim.",
        "subject_fields": {"matched": False},
    }
    proposal_case["groups"]["evidence"]["items"].append(extra_item)
    draft = regime_consumer.CaseFileTurnOutput(proposals=[regime_consumer.CaseFileProposal(
        kind="consult_request", reason="Check unresolved health gap", evidence_refs=[],
        parameters={"meeting_type": "MT-1", "question": "Review open evidence"},
        case_file_item_ids=sorted(orig_ids)[:1],
    )])
    rev_prompt = regime_consumer.build_proposal_case_prompt(persona, observe, case, draft, {0: proposal_case})
    assert len(rev_prompt.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
    rev_cases = json.loads(rev_prompt.split("ProposalCaseFiles: ", 1)[1])
    assert regime_consumer.case_file_item_ids(rev_cases["0"]) == orig_ids | {"evidence:proposal_specific:001"}
    assert rev_cases["0"]["groups"]["evidence"]["items"] == [extra_item]
    regime_consumer.check_case_file_citations(draft, proposal_case)

    # 3. Fit-path: small under-cap prompt remains byte-exact (no projection applied).
    small_observe = {"persona_id": pid, "telemetry": [], "books": {}, "observations": []}
    small_case = {"case_file_id": "cf-small", "digest": "1" * 64, "budgets": {}, "groups": {"facts": {"status": "ok", "items": []}}}
    assert (regime_consumer.build_case_file_prompt(persona, small_observe, small_case)
            == regime_consumer._render_case_file_prompt(persona, small_observe, small_case))

    # 4. True hard overage: oversize immutable mandate still exceeds budget so caller refuses fail-closed.
    oversize_persona = {**persona, "mandate": "原" * 6000}
    assert len(regime_consumer.build_case_file_prompt(oversize_persona, observe, case).encode("utf-8")) > TURN_INPUT_BYTES_BUDGET
    assert len(regime_consumer.build_proposal_case_prompt(oversize_persona, observe, case, draft, {0: proposal_case}).encode("utf-8")) > TURN_INPUT_BYTES_BUDGET



def test_daily_brokered_turn_wires_owner_tenant_and_original_snapshot_through_real_client_and_broker(
    system, tmp_path, monkeypatch
):
    """P0-B: actual daily caller wires owner-authenticated tenant & original snapshot_id/profile_revision."""
    from fastapi.testclient import TestClient
    from integrations.openclaw.persona_agent_sync import (
        PERSONA_AGENT_TOOL_PROFILE,
        PERSONA_TOOL_PROFILE_REVISION,
        persona_agent_runtime_policy,
    )
    from integrations.openclaw.persona_ooda_runtime import AdapterToolBrokerClient
    from services.persona.write_owner import (
        PersistentCapabilitySnapshotOwner,
        UpsertCapabilitySnapshotRequest,
        create_app as create_persona_app,
    )

    controller, state, owner, _ = system
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "cap_snapshots.json")
    cap_owner.upsert(
        UpsertCapabilitySnapshotRequest(
            actor_id="operator",
            snapshot_id="snap-daily-v1",
            persona_id="persona-cycle-test",
            capabilities=["research_note"],
            effective_tools=["read", "persona_memory_recall", "persona_capability_snapshot", "persona_proposal_submit"],
            effective_workflows=["persona_daily_cycle"],
            generated_at="2026-12-01T00:00:00Z",
            metadata={
                "tenant_id": TENANT_A,
                "canonical_write_authority": "persona_service",
                "profile_revision": PERSONA_TOOL_PROFILE_REVISION,
            },
        )
    )
    controller.owners._action_capability_owner = cap_owner

    # Wire real Persona write_owner HTTP app + real PersonaToolBroker + real AdapterToolBrokerClient.
    monkeypatch.setenv("PERSONA_SERVICE_TOKEN", "daily-persona-svc-token")
    persona_app = create_persona_app(owner=owner, capability_owner=cap_owner)
    persona_client = TestClient(persona_app)
    owner_reads = []

    def capability_get(persona_id: str, *, tenant_id: str, run_purpose: str, snapshot_id: str | None = None):
        params = {"run_purpose": run_purpose}
        if snapshot_id:
            params["snapshot_id"] = snapshot_id
        owner_reads.append((persona_id, tenant_id, run_purpose, snapshot_id))
        resp = persona_client.get(
            f"/api/personas/{persona_id}/action-capability",
            params=params,
            headers={"Authorization": "Bearer daily-persona-svc-token", "X-Tenant-Id": tenant_id},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def gateway_catalog_get(agent_id: str, *, session_key: str = ""):
        return {
            "status": "ok",
            "runner": "anthropic/claude-sonnet-4-6",
            "deployed_version": "2026.7.1",
            "gateway_digest": "sha256:gw-daily-test",
            "tools": [
                {
                    "name": t,
                    "server_id": "openclaw-gateway-core" if t == "read" else "pantheon-persona-tools",
                    "version": "2026.7.1" if t == "read" else "0.2.0",
                    "schema_digest": f"sha256:{t}",
                }
                for t in PERSONA_AGENT_TOOL_PROFILE["allow"]
            ],
        }

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "openclaw-gateway-adapter"))
    from persona_tool_broker import BrokerConfig, MemoryCallError, PersonaToolBroker

    memory_attempts = []

    def memory_get(*args, **kwargs):
        memory_attempts.append(1)
        if len(memory_attempts) == 1:
            raise MemoryCallError(504, "memory_timeout")
        return {"hits": []}

    broker = PersonaToolBroker(
        BrokerConfig(
            enabled=True,
            token="daily-broker-tok",
            registry_ttl_seconds=0.0,
            state_path=str(tmp_path / "daily_broker.sqlite3"),
        ),
        agent_lookup=lambda aid: (
            {"id": aid, "tools": persona_agent_runtime_policy()["tools"]}
            if aid == "persona-cycle-test"
            else None
        ),
        memory_get=memory_get,
        capability_get=capability_get,
        gateway_catalog_get=gateway_catalog_get,
    )

    registered_payloads = []

    def real_client_post(url: str, body: bytes, headers: dict, timeout: float) -> bytes:
        payload = json.loads(body.decode("utf-8"))
        registered_payloads.append(payload)
        reg = broker.register_run(
            payload["persona_id"],
            payload["purpose"],
            payload["session_user"],
            tenant_id=payload.get("tenant_id"),
            snapshot_id=payload.get("snapshot_id"),
            profile_revision=payload.get("profile_revision"),
        )
        return json.dumps({"status": "ok", "run": reg}).encode("utf-8")

    client = AdapterToolBrokerClient("http://adapter.local", "fixture-adapter-token", post=real_client_post)
    client.run_record = broker.run_record  # type: ignore[method-assign]
    controller.tool_broker = client

    captured_snapshot = {}
    captured_session_key = {}

    def runner(persona_id: str, prompt: str, *, session_user: str):
        # Advance the owner to widened snap-daily-v2 AFTER run registration to prove the session stays
        # bound to snap-daily-v1 and does NOT inherit v2's added persona_mental_model_read capability.
        cap_owner.upsert(
            UpsertCapabilitySnapshotRequest(
                actor_id="operator",
                snapshot_id="snap-daily-v2",
                persona_id="persona-cycle-test",
                capabilities=["research_note"],
                effective_tools=list(PERSONA_AGENT_TOOL_PROFILE["allow"]),
                effective_workflows=["persona_daily_cycle"],
                generated_at="2026-12-02T00:00:00Z",
                metadata={
                    "tenant_id": TENANT_A,
                    "canonical_write_authority": "persona_service",
                    "profile_revision": "persona-tool-profile-v3",
                },
            )
        )
        session_key = f"agent:{persona_id}:openresponses-user:{session_user}"
        captured_session_key["key"] = session_key
        auth_headers = "Bearer daily-broker-tok"
        # Widened tool added only in v2 is refused on the v1-bound session.
        mm_auth = broker.handle(
            authorization=auth_headers,
            body={
                "tool": "persona_mental_model_read",
                "agent_id": persona_id,
                "run_id": "gw-daily-1",
                "session_key": session_key,
                "tool_call_id": "tc-mm-denied",
                "params": {},
            },
            authorize_only=True,
        )
        assert mm_auth.status_code == 403 and mm_auth.body["reason"] == "tool_not_authorized_by_owner"
        # Authorize and call persona_capability_snapshot through the broker.
        auth = broker.handle(
            authorization=auth_headers,
            body={
                "tool": "persona_capability_snapshot",
                "agent_id": persona_id,
                "run_id": "gw-daily-1",
                "session_key": session_key,
                "tool_call_id": "tc-snap-1",
                "params": {},
            },
            authorize_only=True,
        )
        assert auth.status_code == 200
        assert "persona_mental_model_read" not in auth.body["allowed_tools"]
        snap_resp = broker.handle(
            authorization=auth_headers,
            body={
                "tool": "persona_capability_snapshot",
                "agent_id": persona_id,
                "run_id": "gw-daily-1",
                "session_key": session_key,
                "tool_call_id": "tc-snap-1",
                "params": {},
            },
        )
        assert snap_resp.status_code == 200
        captured_snapshot["result"] = snap_resp.body["result"]
        # Record a valid proposal so _brokered_turn completes cleanly.
        for tc_id, tool_name, params in (
            ("tc-timeout", "persona_memory_recall", {"query": "daily", "bank": "own"}),
            ("tc-mem-1", "persona_memory_recall", {"query": "daily", "bank": "own"}),
            (
                "tc-prop-1",
                "persona_proposal_submit",
                {
                    "kind": "no_action",
                    "reason": "Hold",
                    "evidence_refs": [],
                    "none_applicable_reason": "Nothing to change.",
                },
            ),
        ):
            a = broker.handle(
                authorization=auth_headers,
                body={
                    "tool": tool_name,
                    "agent_id": persona_id,
                    "run_id": "gw-daily-1",
                    "session_key": session_key,
                    "tool_call_id": tc_id,
                    "params": params,
                },
                authorize_only=True,
            )
            assert a.status_code == 200
            c = broker.handle(
                authorization=auth_headers,
                body={
                    "tool": tool_name,
                    "agent_id": persona_id,
                    "run_id": "gw-daily-1",
                    "session_key": session_key,
                    "tool_call_id": tc_id,
                    "params": params,
                },
            )
            assert c.status_code == (503 if tc_id == "tc-timeout" else 200)
        return SimpleNamespace(
            status="completed",
            persona_id=persona_id,
            decision="done",
            response_id="gw-daily-1",
            to_dict=lambda: {"status": "completed"},
        )

    controller.turn_runner = runner
    persona = owner.get("persona-cycle-test").model_dump(mode="json")
    use = {}
    _, output, returned = controller._brokered_turn(persona, "daily prompt", use)
    assert len(output.proposals) == 1
    assert captured_snapshot["result"]["canonical_ref"] in returned
    assert output.proposals[0].case_file_item_ids == [] and not use["cited_native_targets"]
    assert use["measurement_delivery"]["added"] == 5, use
    # The HTTP app and production CycleOwners share the persistent Persona owner.
    view = persona_app.state.tool_measurement_owner.get_measurements(
        persona_id=persona["persona_id"], tenant_id=TENANT_A, run_ref=use["run_ref"])
    by_call = {m["tool_call_id"]: m for m in view["receipts"]}
    assert {cid: m["outcome_category"] for cid, m in by_call.items()} == {
        "tc-mm-denied": "refused", "tc-snap-1": "success", "tc-timeout": "timeout",
        "tc-mem-1": "success", "tc-prop-1": "success",
    }
    assert all(m["source_event_id"] == f"broker:{use['run_ref']}:{cid}"
               and m["profile_revision"] == PERSONA_TOOL_PROFILE_REVISION
               and m["tenant_id"] == TENANT_A and m["persona_id"] == persona["persona_id"]
               for cid, m in by_call.items())
    work = view["works"][by_call["tc-timeout"]["work_ref"]]
    assert work["attempt_count"] == 2 and work["retry_count"] == 1
    assert work["outcome_counts"] == {"timeout": 1, "success": 1}
    assert work["cost_summary"]["unknown_cost_attempts"] == 2
    assert registered_payloads == [
        {
            "persona_id": "persona-cycle-test",
            "purpose": "daily_cycle",
            "session_user": registered_payloads[0]["session_user"],
            "tenant_id": TENANT_A,
            "snapshot_id": "snap-daily-v1",
            "profile_revision": PERSONA_TOOL_PROFILE_REVISION,
        }
    ]
    assert all(r == ("persona-cycle-test", TENANT_A, "daily_cycle", "snap-daily-v1") for r in owner_reads)
    assert len(owner_reads) >= 1
    res = captured_snapshot["result"]
    assert res["catalog_status"] == "verified", res
    assert res["snapshot_id"] == "snap-daily-v1"
    assert res["tenant_id"] == TENANT_A
    assert res["profile_revision"] == PERSONA_TOOL_PROFILE_REVISION
    assert res["degraded_reasons"] == []
    assert {e["capability_id"] for e in res["effective"]} == {
        "read",
        "persona_memory_recall",
        "persona_capability_snapshot",
        "persona_proposal_submit",
    }

    # Chronological narrowing: snap-daily-v3 strips proposal_submit -> existing v1 session immediately fails closed.
    cap_owner.upsert(
        UpsertCapabilitySnapshotRequest(
            actor_id="operator",
            snapshot_id="snap-daily-v3-narrowed",
            persona_id="persona-cycle-test",
            capabilities=["research_note"],
            effective_tools=["read"],
            effective_workflows=["persona_daily_cycle"],
            generated_at="2026-12-03T00:00:00Z",
            metadata={
                "tenant_id": TENANT_A,
                "canonical_write_authority": "persona_service",
                "profile_revision": "persona-tool-profile-v4",
            },
        )
    )
    after_narrow = broker.handle(
        authorization="Bearer daily-broker-tok",
        body={
            "tool": "persona_capability_snapshot",
            "agent_id": "persona-cycle-test",
            "run_id": "gw-daily-1",
            "session_key": captured_session_key["key"],
            "tool_call_id": "tc-after-narrow",
            "params": {},
        },
        authorize_only=True,
    )
    assert after_narrow.status_code == 403
    assert after_narrow.body["reason"] == "daily_cycle_not_authorized"
    assert after_narrow.body["message"] == "decision_tool_unavailable"
    assert cap_owner.get("snap-daily-v1").generated_at == "2026-12-01T00:00:00Z"


def test_daily_run_capability_binding_fails_closed_on_mismatched_tenant_or_cross_tenant_snapshot(
    system, tmp_path
):
    """Forged/mismatched tenant or cross-tenant snapshot never binds; missing owner evidence stays unknown."""
    from services.persona.write_owner import (
        PersistentCapabilitySnapshotOwner,
        UpsertCapabilitySnapshotRequest,
    )

    controller, _, owner, _ = system
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "cap_neg.json")
    cap_owner.upsert(
        UpsertCapabilitySnapshotRequest(
            actor_id="operator",
            snapshot_id="snap-other-tenant",
            persona_id="persona-cycle-test",
            capabilities=["research_note"],
            effective_tools=["read"],
            effective_workflows=["persona_daily_cycle"],
            generated_at="2026-12-01T00:00:00Z",
            metadata={
                "tenant_id": "tenant-b",
                "canonical_write_authority": "persona_service",
                "profile_revision": "rev-other",
            },
        )
    )
    controller.owners._action_capability_owner = cap_owner
    persona = owner.get("persona-cycle-test").model_dump(mode="json")

    # 1. Cross-tenant snapshot is rejected while owner-authenticated tenant remains bound.
    assert controller.owners.run_capability_binding(persona) == {"tenant_id": TENANT_A}

    # 2. Forged/mismatched caller tenant_id fails closed completely (returns empty binding).
    forged = {**persona, "tenant_id": "tenant-forged"}
    assert controller.owners.run_capability_binding(forged) == {}

    # 3. Missing/unknown persona fails closed completely.
    assert controller.owners.run_capability_binding({"persona_id": "ghost", "tenant_id": TENANT_A}) == {}


def test_ordinary_case_file_prompt_and_owner_entry_support_snapshot_schema_ref_and_legacy_unavailable(
    system, tmp_path, monkeypatch
):
    """Gen 3 P0-B: normal build_case_file_prompt + real controller/broker/owner entry.

    Proves:
    1. No host-generated persona_capability_snapshot invocation occurs before the model runs.
    2. Normal build_case_file_prompt guides snapshot + include_schema_ref inspection and completes
       cleanly when the session calls snapshot -> include_schema_ref -> own recall -> proposal submit.
    3. Legacy 3-tool sessions (no snapshot offered/called) and degraded/unavailable Gateway sessions
       (unknown_or_degraded, effective=[]) remain operable through the same ordinary entry.
    """
    from integrations.openclaw.persona_agent_sync import (
        LEGACY_PERSONA_BROKERED_TOOLS,
        PERSONA_AGENT_TOOL_PROFILE,
        PERSONA_TOOL_PROFILE_REVISION,
        persona_agent_runtime_policy,
    )
    from integrations.openclaw.persona_ooda_runtime import AdapterToolBrokerClient
    from services.persona.persona_cycle_controller import build_case_file_prompt
    from services.persona.write_owner import (
        PersistentCapabilitySnapshotOwner,
        UpsertCapabilitySnapshotRequest,
        create_app,
    )
    from fastapi.testclient import TestClient

    controller, _, owner, _ = system
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "cap_gen3.json")
    cap_owner.upsert(
        UpsertCapabilitySnapshotRequest(
            actor_id="operator",
            snapshot_id="snap-gen3-v1",
            persona_id="persona-cycle-test",
            capabilities=["daily_cycle", "persona_capability_snapshot", "research_note"],
            effective_tools=list(PERSONA_AGENT_TOOL_PROFILE["allow"]),
            effective_workflows=["persona_daily_cycle"],
            generated_at="2026-12-03T00:00:00Z",
            metadata={
                "tenant_id": TENANT_A,
                "canonical_write_authority": "persona_service",
                "profile_revision": PERSONA_TOOL_PROFILE_REVISION,
                "requestable_capabilities": [
                    {
                        "capability_id": "cap-tenant-alpha-research-query",
                        "name": "tenant_alpha_research_query",
                        "applicable_questions": "Governed research dataset lookup",
                        "disclosable": True,
                        "tenant_ids": [TENANT_A],
                    }
                ],
            },
        )
    )
    controller.owners._action_capability_owner = cap_owner
    monkeypatch.setenv("PERSONA_SERVICE_TOKEN", "gen3-persona-svc-token")
    app = create_app(owner=owner, capability_owner=cap_owner)
    owner_http = TestClient(app)

    def capability_get(persona_id: str, *, tenant_id: str, run_purpose: str, snapshot_id: str | None = None):
        params = {"run_purpose": run_purpose}
        if snapshot_id:
            params["snapshot_id"] = snapshot_id
        resp = owner_http.get(
            f"/api/personas/{persona_id}/action-capability",
            params=params,
            headers={"Authorization": "Bearer gen3-persona-svc-token", "X-Tenant-Id": tenant_id},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    gw_mode = {"state": "verified"}

    def gateway_catalog_get(agent_id: str, *, session_key: str = ""):
        if gw_mode["state"] == "unavailable":
            return {
                "status": "unavailable",
                "reason": "gateway_rpc_unavailable",
                "deployed_version": "unknown",
                "gateway_digest": "unknown",
                "tools": [],
            }
        return {
            "status": "ok",
            "runner": "anthropic/claude-sonnet-4-6",
            "deployed_version": "2026.7.1",
            "gateway_digest": "sha256:gw-gen3",
            "tools": [
                {
                    "name": t,
                    "server_id": "openclaw-gateway-core" if t == "read" else "pantheon-persona-tools",
                    "version": "2026.7.1" if t == "read" else "0.2.0",
                    "schema_digest": f"sha256:{t}",
                    "parameters": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"query": {"type": "string"}},
                    },
                }
                for t in PERSONA_AGENT_TOOL_PROFILE["allow"]
            ],
        }

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "openclaw-gateway-adapter"))
    from persona_tool_broker import BrokerConfig, PersonaToolBroker

    agent_profile_mode = {"legacy": False}

    def agent_lookup(aid: str):
        if aid != "persona-cycle-test":
            return None
        if agent_profile_mode["legacy"]:
            legacy_policy = persona_agent_runtime_policy()["tools"]
            legacy_policy = {**legacy_policy, "allow": ["read", *LEGACY_PERSONA_BROKERED_TOOLS]}
            return {"id": aid, "tools": legacy_policy}
        return {"id": aid, "tools": persona_agent_runtime_policy()["tools"]}

    broker = PersonaToolBroker(
        BrokerConfig(
            enabled=True,
            token="gen3-broker-tok",
            registry_ttl_seconds=0.0,
            state_path=str(tmp_path / "gen3_broker.sqlite3"),
        ),
        agent_lookup=agent_lookup,
        memory_get=lambda *a, **kw: {"hits": []},
        capability_get=capability_get,
        gateway_catalog_get=gateway_catalog_get,
    )

    registered_runs = []

    def real_client_post(url: str, body: bytes, headers: dict, timeout: float) -> bytes:
        payload = json.loads(body.decode("utf-8"))
        reg = broker.register_run(
            payload["persona_id"],
            payload["purpose"],
            payload["session_user"],
            tenant_id=payload.get("tenant_id"),
            snapshot_id=payload.get("snapshot_id"),
            profile_revision=payload.get("profile_revision"),
        )
        registered_runs.append(reg)
        return json.dumps({"status": "ok", "run": reg}).encode("utf-8")

    client = AdapterToolBrokerClient("http://adapter.local", "fixture-adapter-token", post=real_client_post)
    client.run_record = broker.run_record  # type: ignore[method-assign]
    controller.tool_broker = client

    persona = owner.get("persona-cycle-test").model_dump(mode="json")
    open_ticket_id = "rt-action-2bebc64659c5aa1913b5e06bea047e92"
    observe = {
        "pool": {"digest": "d-gen3"},
        "meeting_actions": {
            "runnable": [
                {
                    "ticket_id": open_ticket_id,
                    "meeting_id": "mtg-59471efd53feb455",
                    "state": "open",
                    "deliverable": "Investigate hypothesis with session-available tools",
                    "evidence_refs": [{"ref_id": f"facts:meeting_action_ticket:{open_ticket_id}"}],
                }
            ]
        },
    }
    case_file = {
        "case_file_id": "cf-gen3",
        "groups": {
            "facts": {
                "status": "ok",
                "items": [{"item_id": f"facts:meeting_action_ticket:{open_ticket_id}"}],
            }
        },
    }
    prompt = build_case_file_prompt(persona, observe, case_file)
    assert "persona_capability_snapshot" in prompt and "include_schema_ref" in prompt
    assert open_ticket_id in prompt

    def invoke_broker(persona_id: str, session_key: str, run_id: str, tc_id: str, tool_name: str, params: dict):
        auth = broker.handle(
            authorization="Bearer gen3-broker-tok",
            body={
                "tool": tool_name,
                "agent_id": persona_id,
                "run_id": run_id,
                "session_key": session_key,
                "tool_call_id": tc_id,
                "params": params,
            },
            authorize_only=True,
        )
        assert auth.status_code == 200, auth.body
        resp = broker.handle(
            authorization="Bearer gen3-broker-tok",
            body={
                "tool": tool_name,
                "agent_id": persona_id,
                "run_id": run_id,
                "session_key": session_key,
                "tool_call_id": tc_id,
                "params": params,
            },
        )
        assert resp.status_code == 200, resp.body
        return resp.body["result"]

    # Scenario 1: Verified session uses snapshot + include_schema_ref, then own recall + proposal submit.
    seen_schema_lookup = {}

    def verified_runner(persona_id: str, received_prompt: str, *, session_user: str):
        assert received_prompt == prompt
        session_key = f"agent:{persona_id}:openresponses-user:{session_user}"
        # Prove no host-generated snapshot call happened prior to model turn execution.
        pre_record = broker.run_record(registered_runs[-1]["run_ref"])
        assert pre_record is not None and pre_record["calls"] == []
        snap = invoke_broker(persona_id, session_key, "gw-gen3-1", "tc-snap-1", "persona_capability_snapshot", {})
        assert snap["snapshot_id"] == "snap-gen3-v1" and snap["catalog_status"] == "verified"
        recall_entry = next(e for e in snap["effective"] if e["capability_id"] == "persona_memory_recall")
        assert snap["requestable"] and snap["requestable"][0]["capability_id"] == "cap-tenant-alpha-research-query"
        detail = invoke_broker(
            persona_id,
            session_key,
            "gw-gen3-1",
            "tc-snap-2",
            "persona_capability_snapshot",
            {"include_schema_ref": recall_entry["schema_ref"]},
        )
        seen_schema_lookup.update(detail["schema_lookup"])
        invoke_broker(persona_id, session_key, "gw-gen3-1", "tc-mem-1", "persona_memory_recall", {"query": "open work", "bank": "own"})
        invoke_broker(
            persona_id,
            session_key,
            "gw-gen3-1",
            "tc-prop-1",
            "persona_proposal_submit",
            {
                "kind": "no_action",
                "reason": "Checked session capability snapshot and candidate schema.",
                "evidence_refs": [],
                "case_file_item_ids": [f"facts:meeting_action_ticket:{open_ticket_id}"],
            },
        )
        return SimpleNamespace(
            status="completed", persona_id=persona_id, decision="done", response_id="gw-gen3-1",
            to_dict=lambda: {"status": "completed"},
        )

    controller.turn_runner = verified_runner
    tool_use_verified: dict = {}
    _, out1, _ = controller._brokered_turn(persona, prompt, tool_use_verified)
    assert len(out1.proposals) == 1
    assert seen_schema_lookup["status"] == "found"
    assert seen_schema_lookup["capability_id"] == "persona_memory_recall"
    rec1 = broker.run_record(tool_use_verified["run_ref"])
    assert [c["tool"] for c in rec1["calls"]] == [
        "persona_capability_snapshot",
        "persona_capability_snapshot",
        "persona_memory_recall",
        "persona_proposal_submit",
    ]

    # Scenario 2: Legacy 3-tool session (snapshot not offered / not called) remains completely operable.
    agent_profile_mode["legacy"] = True

    def legacy_runner(persona_id: str, received_prompt: str, *, session_user: str):
        session_key = f"agent:{persona_id}:openresponses-user:{session_user}"
        invoke_broker(persona_id, session_key, "gw-gen3-2", "tc-mem-legacy", "persona_memory_recall", {"query": "legacy", "bank": "own"})
        invoke_broker(
            persona_id,
            session_key,
            "gw-gen3-2",
            "tc-prop-legacy",
            "persona_proposal_submit",
            {
                "kind": "no_action",
                "reason": "Legacy 3-tool session; persona_capability_snapshot not offered.",
                "evidence_refs": [],
                "none_applicable_reason": "Legacy session remains operable without dummy snapshot call.",
            },
        )
        return SimpleNamespace(
            status="completed", persona_id=persona_id, decision="done", response_id="gw-gen3-2",
            to_dict=lambda: {"status": "completed"},
        )

    controller.turn_runner = legacy_runner
    tool_use_legacy: dict = {}
    _, out2, _ = controller._brokered_turn(persona, prompt, tool_use_legacy)
    assert len(out2.proposals) == 1
    rec2 = broker.run_record(tool_use_legacy["run_ref"])
    assert [c["tool"] for c in rec2["calls"]] == ["persona_memory_recall", "persona_proposal_submit"]

    # Scenario 3: Degraded/unavailable Gateway catalog leaves session operable with explicit unknown_or_degraded.
    agent_profile_mode["legacy"] = False
    gw_mode["state"] = "unavailable"
    degraded_seen = {}

    def degraded_runner(persona_id: str, received_prompt: str, *, session_user: str):
        session_key = f"agent:{persona_id}:openresponses-user:{session_user}"
        snap = invoke_broker(persona_id, session_key, "gw-gen3-3", "tc-snap-deg", "persona_capability_snapshot", {})
        degraded_seen.update(snap)
        invoke_broker(persona_id, session_key, "gw-gen3-3", "tc-mem-deg", "persona_memory_recall", {"query": "degraded", "bank": "own"})
        invoke_broker(
            persona_id,
            session_key,
            "gw-gen3-3",
            "tc-prop-deg",
            "persona_proposal_submit",
            {
                "kind": "no_action",
                "reason": "Gateway capability catalog unavailable; reporting unverified capability state.",
                "evidence_refs": [],
                "none_applicable_reason": "Proceeded with offered tools while capability snapshot was degraded.",
            },
        )
        return SimpleNamespace(
            status="completed", persona_id=persona_id, decision="done", response_id="gw-gen3-3",
            to_dict=lambda: {"status": "completed"},
        )

    controller.turn_runner = degraded_runner
    tool_use_deg: dict = {}
    _, out3, _ = controller._brokered_turn(persona, prompt, tool_use_deg)
    assert len(out3.proposals) == 1
    assert degraded_seen["catalog_status"] == "degraded"
    assert degraded_seen["gateway_status"] == "unavailable"
    assert degraded_seen["effective"] == []
    assert degraded_seen["unknown_or_degraded"]


def test_prior_governed_lessons_are_a_bounded_id_only_readback_with_a_human_next_action():
    from services.persona import persona_cycle_controller as c
    results = [{"lesson_candidate_id": f"lc-{i}", "status": "skipped", "reason": "human_endorsement_required"}
               for i in range(12)]
    results.append({"lesson_candidate_id": "lc-x", "status": "skipped", "reason": "foreign_candidate"})
    results.append({"lesson_candidate_id": "lc-done", "status": "merged"})
    waiting = c.lesson_endorsement_waiting({"status": "completed", "results": results}, "p-prior")
    assert waiting["pending_count"] == 12 and waiting["human_endorsement_required_count"] == 12
    assert waiting["non_human_pending_count"] == 0 and waiting["truncated"] is True
    assert len(waiting["candidate_ids"]) == c.MAX_WAITING_LESSON_IDS and "lc-x" not in waiting["candidate_ids"]
    assert len(waiting["candidates"]) == c.MAX_WAITING_LESSON_IDS
    assert all(set(row) == {"lesson_candidate_id", "status", "reason"} for row in waiting["candidates"])
    assert "Trade Journal review" in waiting["next_action"]
    assert "never use meeting_action.request_input" in waiting["next_action"]
    assert waiting["source_packet_id"] == "p-prior"
    assert c.lesson_endorsement_waiting({"status": "unavailable", "results": []}, "p") is None
    assert c.lesson_endorsement_waiting({"status": "completed", "results": [{"lesson_candidate_id": "a", "status": "merged"}]}, "p") is None
    observe = {}
    persona = {"tenant_id": "t1", "persona_id": "persona-a"}
    snaps = {"p-prior": {"packet_id": "p-prior", "tenant_id": "t1", "persona_ids": ["persona-a"], "created_at": "2026-12-02",
                         "persona_cycle": {"lesson_governance": {"status": "completed", "results": results[:2]}}}}
    c.PersonaCycleController._observe_prior_lessons(persona, observe, snaps)
    assert observe["lesson_endorsement_waiting"]["candidate_ids"] == ["lc-0", "lc-1"]
    assert observe["lesson_endorsement_waiting"]["source_recorded_at"] == "2026-12-02"
    other = {}
    c.PersonaCycleController._observe_prior_lessons({"tenant_id": "t2", "persona_id": "persona-a"}, other, snaps)
    assert other == {}


def test_prior_governed_lessons_handles_mixed_identical_absent_and_stale_unavailable_faithfully():
    from services.persona import persona_cycle_controller as c
    persona = {"tenant_id": "t1", "persona_id": "persona-a"}

    # Absent prior governance -> omitted, nothing fabricated.
    obs_absent = {}
    c.PersonaCycleController._observe_prior_lessons(persona, obs_absent, {})
    assert obs_absent == {}

    # Mixed backlog (human-only + researchable/non-human) surfaces both counts, reasons and Trade Journal guidance.
    mixed_results = [
        {"lesson_candidate_id": "lc-h1", "status": "skipped", "reason": "human_endorsement_required"},
        {"lesson_candidate_id": "lc-h2", "status": "skipped", "reason": "human_endorsement_required"},
        {"lesson_candidate_id": "lc-r1", "status": "deferred", "reason": "insufficient_supporting_episodes"},
    ]
    snap1 = {"packet_id": "p-day1", "tenant_id": "t1", "persona_ids": ["persona-a"], "created_at": "2026-12-01T10:00:00Z",
             "persona_cycle": {"phase": "terminal", "lesson_governance": {"status": "completed", "results": mixed_results}}}
    snap2 = {"packet_id": "p-day2", "tenant_id": "t1", "persona_ids": ["persona-a"], "created_at": "2026-12-02T10:00:00Z",
             "persona_cycle": {"phase": "terminal", "lesson_governance": {"status": "completed", "results": mixed_results}}}
    obs_mixed = {}
    c.PersonaCycleController._observe_prior_lessons(persona, obs_mixed, {"p-day1": snap1, "p-day2": snap2})
    w = obs_mixed["lesson_endorsement_waiting"]
    assert w["pending_count"] == 3 and w["human_endorsement_required_count"] == 2 and w["non_human_pending_count"] == 1
    assert w["human_endorsement_candidate_ids"] == ["lc-h1", "lc-h2"]
    assert w["identical_to_previous"] is True and w["source_packet_id"] == "p-day2"
    assert "Trade Journal" in w["next_action"] and "mixed:" in w["next_action"]

    # CaseFile anchors expose IDs/reasons/routes without private content, plus submitted-vs-adopted work fields.
    obs_mixed["meeting_actions"] = {
        "runnable": [],
        "verified_results": [{
            "ticket_id": "rt-action-ac71eba28b4007b1941a4c4adceab910",
            "revision": 1,
            "state": "submitted",
            "review_status": "submitted",
            "accepted": False,
            "owner": "persona-a",
            "assignee": "persona-a",
            "assignee_kind": "persona",
            "meeting_id": "mtg-e585f6a827ede4d4",
            "meeting_type": "MT-2",
            "subject_ref": "persona:persona-a",
            "deliverable": "Baseline lookup note",
            "next_review": "Next MT-2 optimisation review for persona-a",
            "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1", "checksum": "c1", "excerpt": "Measured window"}],
        }],
    }
    case = c._action_case_file({"groups": {"facts": {"items": [], "status": "empty"}}, "budgets": {}}, obs_mixed)
    items = {i["item_id"]: i for i in case["groups"]["facts"]["items"]}
    assert "facts:lesson_candidate_status:lc-h1" in items
    assert items["facts:lesson_candidate_status:lc-h1"]["subject_fields"]["next_owner_route"] == "operator_trade_journal_review"
    assert items["facts:lesson_candidate_status:lc-r1"]["subject_fields"]["next_owner_route"] == "persona_research_or_owner_followup"
    assert "private content not shared" in items["facts:lesson_candidate_status:lc-h1"]["excerpt"]
    work_item = items["facts:meeting_action_result:rt-action-ac71eba28b4007b1941a4c4adceab910"]
    assert work_item["subject_fields"]["meeting_type"] == "MT-2"
    assert work_item["subject_fields"]["subject_ref"] == "persona:persona-a"
    assert work_item["subject_fields"]["awaiting_chair_review"] is True
    assert "[awaiting_chair_review; not_adopted]" in work_item["excerpt"]

    # Latest unavailable governance does NOT silently serve stale older candidates or fabricate IDs.
    snap3_unavail = {"packet_id": "p-day3", "tenant_id": "t1", "persona_ids": ["persona-a"], "created_at": "2026-12-03T10:00:00Z",
                     "persona_cycle": {"phase": "terminal", "lesson_governance": {"status": "unavailable", "reason": "memory_timeout", "results": []}}}
    obs_stale = {}
    c.PersonaCycleController._observe_prior_lessons(persona, obs_stale, {"p-day2": snap2, "p-day3": snap3_unavail})
    assert obs_stale["lesson_endorsement_waiting"]["status"] == "unavailable"
    assert obs_stale["lesson_endorsement_waiting"]["source_packet_id"] == "p-day3"
    assert "candidate_ids" not in obs_stale["lesson_endorsement_waiting"]


def test_lesson_candidate_cannot_use_meeting_action_request_input_and_today_govern_reaches_next_turn(system):
    from services.persona.meeting_triggers import MeetingTriggerConfig, MeetingTriggers
    controller, state, owner, _ = system
    persona = next(p for p in owner.list_json() if p["persona_id"] == "persona-cycle-test")
    opened = []

    class _FourHumanLessons:
        def stage(self, *_a, **_kw):
            return {"status": "completed", "staged": []}

        def convert(self, *_a, **_kw):
            return []

        def govern(self, *_a, **_kw):
            return {
                "status": "completed",
                "results": [
                    {"lesson_candidate_id": f"lc-human-{i}", "status": "skipped", "reason": "human_endorsement_required"}
                    for i in range(4)
                ],
            }

    controller.lesson_cycle = _FourHumanLessons()
    controller.meeting_triggers = MeetingTriggers(
        config=MeetingTriggerConfig(),
        opener=lambda **kw: opened.append(kw) or {"meeting_id": f"m-{len(opened)}", "status": "convened"},
        now=lambda: datetime(2026, 11, 22, 10, tzinfo=timezone.utc),  # Sunday: no MT-1/MT-3
    )
    # Day 1: post-turn govern produces 4 human-only pending lessons -> NO MT-2 auto-opened today.
    p1 = controller.consume_run(persona, "job-1", run(101))
    assert p1["persona_cycle"]["failure_reason"] is None
    assert not [c for c in opened if c.get("meeting_type") == "MT-2"]
    assert any(n.get("meeting_type") == "MT-2" and n.get("reason") == "lesson_backlog_for_persona_prompt"
               for n in p1["persona_cycle"]["meetings"]["not_fired"])

    # Day 2: yesterday's govern result reaches today's Observe/CaseFile prompt before the model turn.
    # Also prove a bogus meeting_action.request_input targeting a lesson candidate ID is REJECTED (Research tickets only).
    state["answer"] = {
        "orient": "Four human-only lesson candidates await review.",
        "proposals": [{
            "kind": "meeting_action",
            "reason": "Ask human to endorse lesson lc-human-0",
            "evidence_refs": [],
            "case_file_item_ids": ["facts:lesson_candidate_status:lc-human-0"],
            "parameters": {"ticket_id": "lc-human-0", "action": "request_input", "missing_requirement": "Endorse lesson"},
        }],
    }
    p2 = controller.consume_run(persona, "job-1", run(102))
    prompt2 = state["prompts"][persona["persona_id"]]
    assert "lesson_endorsement_waiting" in prompt2 and "lc-human-0" in prompt2
    assert "facts:lesson_candidate_status:lc-human-0" in prompt2
    assert p2["persona_cycle"]["decisions"][0]["status"] == "rejected"
    assert p2["persona_cycle"]["decisions"][0]["reason"] == "assigned_ticket_and_citation_required"
    assert not [c for c in opened if c.get("meeting_type") == "MT-2"]


def test_research_readonly_pilot_stays_outside_daily_cycle_cohort_and_fails_closed_on_escalation(
    tmp_path, monkeypatch
):
    """An opted-in research_readonly pilot stays out of daily trading cohorts and schedules, and revokes fail-closed."""
    from fastapi.testclient import TestClient
    from services.persona.persona_cycle_controller import is_daily_cycle_persona
    from services.persona.write_owner import (
        PersistentCapabilitySnapshotOwner,
        PersistentPersonaOwner,
        create_app,
    )

    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", "test-persona-svc-tok")
    monkeypatch.setenv("PANTHEON_PERSONA_READ_AUTH_REQUIRED", "true")
    monkeypatch.setenv("PANTHEON_PERSONA_MUTATION_AUTH_REQUIRED", "true")
    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "caps.json")
    client = TestClient(create_app(persona_owner, capability_owner=cap_owner))
    svc_hdr = {"Authorization": "Bearer test-persona-svc-tok"}

    # 1. Create opted-in research_readonly pilot in separate tenant (draft -> research_only).
    created = client.post(
        "/api/personas",
        headers=svc_hdr,
        json={
            "actor_id": "operator-bff",
            "persona_id": "persona-p0b-ro-pilot",
            "name": "P0-B Research Readonly Pilot",
            "mandate": "Read-only capability snapshot acceptance",
            "lifecycle_state": "draft",
            "tenant_id": "pantheon-dev",
            "metadata": {
                "research_readonly_enabled": True,
                "execution_authority": "none",
            },
        },
    )
    assert created.status_code == 201, created.text
    adv = client.patch(
        "/api/personas/persona-p0b-ro-pilot/lifecycle",
        headers=svc_hdr,
        json={"actor_id": "operator-bff", "target_state": "research_only"},
    )
    assert adv.status_code == 200, adv.text
    pilot = adv.json()

    # Pilot MUST stay outside trading cohorts / daily-cycle schedules.
    assert is_daily_cycle_persona(pilot) is False

    # Advancing a research_readonly persona beyond research_only (e.g. consultable) is refused.
    escalate = client.patch(
        "/api/personas/persona-p0b-ro-pilot/lifecycle",
        headers=svc_hdr,
        json={"actor_id": "operator-bff", "target_state": "consultable"},
    )
    assert escalate.status_code in (403, 422)

    # Upserting a research_readonly snapshot with native read, proposal_submit, or memory_recall is refused 422.
    for bad_snap_id, bad_tools in (
        ("cap-ro-bad-proposal", ["persona_capability_snapshot", "persona_proposal_submit"]),
        ("cap-ro-bad-read", ["read", "persona_capability_snapshot"]),
    ):
        bad_snap = client.put(
            f"/api/personas/persona-p0b-ro-pilot/capability-snapshots/{bad_snap_id}",
            headers=svc_hdr,
            json={
                "actor_id": "operator-bff",
                "snapshot_id": bad_snap_id,
                "persona_id": "persona-p0b-ro-pilot",
                "capabilities": ["research_readonly"],
                "effective_tools": bad_tools,
                "restrictions": ["read_only"],
                "generated_at": "2026-12-04T00:00:00Z",
                "metadata": {"scope": "research_readonly", "tenant_id": "pantheon-dev"},
            },
        )
        assert bad_snap.status_code == 422

    # Valid bounded snapshot-only research_readonly snapshot succeeds.
    good_snap = client.put(
        "/api/personas/persona-p0b-ro-pilot/capability-snapshots/cap-ro-v1",
        headers=svc_hdr,
        json={
            "actor_id": "operator-bff",
            "snapshot_id": "cap-ro-v1",
            "persona_id": "persona-p0b-ro-pilot",
            "capabilities": ["research_readonly"],
            "effective_tools": ["persona_capability_snapshot"],
            "restrictions": ["read_only", "no_trading", "no_proposal_submit"],
            "generated_at": "2026-12-04T00:00:00Z",
            "metadata": {"scope": "research_readonly", "tenant_id": "pantheon-dev"},
        },
    )
    assert good_snap.status_code == 200, good_snap.text

    # daily_cycle action-capability STILL fails closed (advisory_only / not enrolled).
    ac_daily = client.get(
        "/api/personas/persona-p0b-ro-pilot/action-capability",
        params={"run_purpose": "daily_cycle"},
        headers={**svc_hdr, "X-Tenant-Id": "pantheon-dev"},
    )
    assert ac_daily.status_code == 200
    assert ac_daily.json()["status"] == "advisory_only"
    assert ac_daily.json()["executable"] is False
    assert ac_daily.json()["effective_tools"] == []

    # research_readonly action-capability succeeds strictly within bounded snapshot-only scope.
    ac_ro = client.get(
        "/api/personas/persona-p0b-ro-pilot/action-capability",
        params={"run_purpose": "research_readonly", "snapshot_id": "cap-ro-v1"},
        headers={**svc_hdr, "X-Tenant-Id": "pantheon-dev"},
    )
    assert ac_ro.status_code == 200
    body = ac_ro.json()
    assert body["status"] == "allowed"
    assert body["executable"] is True
    assert body["can_mutate_trading_state"] is False
    assert body["can_be_assigned"] is False
    assert body["can_receive_persona_action"] is False
    assert body["effective_tools"] == ["persona_capability_snapshot"]

    # Cross-tenant read returns 404.
    assert client.get(
        "/api/personas/persona-p0b-ro-pilot/action-capability",
        params={"run_purpose": "research_readonly", "snapshot_id": "cap-ro-v1"},
        headers={**svc_hdr, "X-Tenant-Id": "tenant-dev"},
    ).status_code == 404

    # Disabling research_readonly_enabled immediately fails closed.
    disable = client.patch(
        "/api/personas/persona-p0b-ro-pilot",
        headers=svc_hdr,
        json={"actor_id": "operator-bff", "metadata": {"research_readonly_enabled": False}},
    )
    assert disable.status_code == 200
    ac_disabled = client.get(
        "/api/personas/persona-p0b-ro-pilot/action-capability",
        params={"run_purpose": "research_readonly", "snapshot_id": "cap-ro-v1"},
        headers={**svc_hdr, "X-Tenant-Id": "pantheon-dev"},
    )
    assert ac_disabled.status_code == 200
    assert ac_disabled.json()["status"] == "advisory_only"
    assert ac_disabled.json()["reason"] == "research_readonly_not_enabled"
    assert ac_disabled.json()["executable"] is False

    # Re-enabling then suspending the persona immediately revokes research_readonly.
    assert client.patch(
        "/api/personas/persona-p0b-ro-pilot",
        headers=svc_hdr,
        json={"actor_id": "operator-bff", "metadata": {"research_readonly_enabled": True}},
    ).status_code == 200
    suspend = client.patch(
        "/api/personas/persona-p0b-ro-pilot",
        headers=svc_hdr,
        json={"actor_id": "operator-bff", "status": "suspended"},
    )
    assert suspend.status_code == 200
    ac_suspended = client.get(
        "/api/personas/persona-p0b-ro-pilot/action-capability",
        params={"run_purpose": "research_readonly", "snapshot_id": "cap-ro-v1"},
        headers={**svc_hdr, "X-Tenant-Id": "pantheon-dev"},
    )
    assert ac_suspended.status_code == 200
    assert ac_suspended.json()["status"] == "suspended"
    assert ac_suspended.json()["executable"] is False


def test_evaluate_participant_action_capability_consolidates_research_readonly_and_preserves_daily_boundaries():
    """Single shared resolver evaluates research_readonly (including policy/data gates) without duplicate evaluator."""
    from datetime import datetime, timezone
    import services.persona.write_owner as write_owner_mod
    from services.control_plane.persona.persona_policy_resolver import (
        PersonaPolicyResolver,
        ToolProfile,
        evaluate_participant_action_capability,
    )

    assert not hasattr(write_owner_mod, "_evaluate_research_readonly_action_capability")

    gated_source = {
        "dataset": "tw_price_daily",
        "source_class": "live_pull",
        "connector_candidates": ["twse"],
        "policy_gates": [
            "no_live_capital",
            "require_connector_approved",
            "require_schedule_active",
            "require_source_health_ok",
        ],
    }
    ro_persona = {
        "persona_id": "persona-ro-shared-eval",
        "tenant_id": "pantheon-dev",
        "status": "active",
        "lifecycle_state": "research_only",
        "required_data_sources": [gated_source],
        "metadata": {
            "research_readonly_enabled": True,
            "execution_authority": "none",
        },
    }
    ro_snapshot = {
        "snapshot_id": "cap-ro-shared-1",
        "persona_id": "persona-ro-shared-eval",
        "capabilities": ["research_readonly"],
        "allowed_capabilities": ["research_readonly"],
        "effective_tools": ["persona_capability_snapshot"],
        "effective_workflows": [],
        "restrictions": ["read_only", "no_trading"],
        "metadata": {
            "canonical_write_authority": "persona_service",
            "scope": "research_readonly",
            "tenant_id": "pantheon-dev",
            "accessible_data": ["tw_price_daily"],
            "expires_at": "2026-12-05T00:00:00Z",
        },
    }
    now = datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc)

    # 1. Valid snapshot-only research_readonly with healthy gated dataset passes.
    allowed = evaluate_participant_action_capability(
        ro_persona,
        ro_snapshot,
        run_purpose="research_readonly",
        requirements={"required_data": ["tw_price_daily"]},
        now=now,
    )
    assert allowed["status"] == "allowed"
    assert allowed["executable"] is True
    assert allowed["can_execute_in_current_run"] is True
    assert allowed["can_be_assigned"] is False
    assert allowed["can_receive_persona_action"] is False
    assert allowed["can_mutate_trading_state"] is False
    assert allowed["effective_tools"] == ["persona_capability_snapshot"]
    assert allowed["accessible_data"] == ["tw_price_daily"]
    assert allowed["allowed_deliverables"] == []
    assert allowed["scope"] == "research_readonly"

    # 2. Shared owner health, receipt authority, tenant/scope, expiry, revocation, and ceiling gates fail closed.
    unavailable = evaluate_participant_action_capability(
        ro_persona, None, run_purpose="research_readonly", owner_available=False, now=now
    )
    assert unavailable["status"] == "owner_unavailable"
    assert unavailable["run_purpose"] == "research_readonly"

    assert evaluate_participant_action_capability(
        ro_persona,
        {**ro_snapshot, "metadata": {**ro_snapshot["metadata"], "canonical_write_authority": "bff"}},
        run_purpose="research_readonly",
        now=now,
    )["reason"] == "unverified_capability_authority"

    assert evaluate_participant_action_capability(
        ro_persona,
        {**ro_snapshot, "metadata": {**ro_snapshot["metadata"], "scope": "paper_advisory"}},
        run_purpose="research_readonly",
        now=now,
    )["reason"] == "snapshot_scope_not_research_readonly"

    assert evaluate_participant_action_capability(
        ro_persona,
        {**ro_snapshot, "metadata": {**ro_snapshot["metadata"], "tenant_id": "tenant-dev"}},
        run_purpose="research_readonly",
        now=now,
    )["reason"] == "snapshot_tenant_binding_mismatch"

    assert evaluate_participant_action_capability(
        ro_persona,
        {**ro_snapshot, "metadata": {**ro_snapshot["metadata"], "access_status": "revoked"}},
        run_purpose="research_readonly",
        now=now,
    )["reason"] == "capability_access_revoked"

    assert evaluate_participant_action_capability(
        ro_persona,
        {**ro_snapshot, "metadata": {**ro_snapshot["metadata"], "expires_at": "2026-12-04T00:59:59Z"}},
        run_purpose="research_readonly",
        now=now,
    )["reason"] == "capability_expired"

    for extra_tool in ("read", "persona_proposal_submit", "persona_memory_recall"):
        over_ceiling = evaluate_participant_action_capability(
            ro_persona,
            {**ro_snapshot, "effective_tools": ["persona_capability_snapshot", extra_tool]},
            run_purpose="research_readonly",
            now=now,
        )
        assert over_ceiling["status"] == "downgraded_access"
        assert over_ceiling["reason"] == "snapshot_exceeds_research_readonly_ceiling"

    # 3. Shared referenced tool_profile_id resolution fails closed when unknown or excluding snapshot tool.
    unknown_profile = evaluate_participant_action_capability(
        {**ro_persona, "tool_profile_id": "tp-missing"},
        ro_snapshot,
        run_purpose="research_readonly",
        resolver=PersonaPolicyResolver(),
        now=now,
    )
    assert unknown_profile["status"] == "no_workflow"
    assert unknown_profile["executable"] is False

    narrow_profile = evaluate_participant_action_capability(
        {**ro_persona, "tool_profile_id": "tp-empty"},
        ro_snapshot,
        run_purpose="research_readonly",
        resolver=PersonaPolicyResolver(tool_profiles={"tp-empty": ToolProfile("tp-empty", [])}),
        now=now,
    )
    assert narrow_profile["reason"] == "capability_snapshot_tool_unavailable"

    # 4. Shared governed data health and failed_policy_gates fail closed on research_readonly too.
    for bad_meta in (
        {"unhealthy_data": ["tw_price_daily"]},
        {"data_health": {"tw_price_daily": "degraded"}},
        {"inactive_schedules": ["tw_price_daily"]},
        {"unapproved_connectors": ["tw_price_daily"]},
        {"revoked_data": ["tw_price_daily"]},
        {"failed_policy_gates": {"tw_price_daily": ["require_source_health_ok"]}},
    ):
        denied_data = evaluate_participant_action_capability(
            ro_persona,
            {**ro_snapshot, "metadata": {**ro_snapshot["metadata"], **bad_meta}},
            run_purpose="research_readonly",
            requirements={"required_data": ["tw_price_daily"]},
            now=now,
        )
        assert denied_data["status"] == "restricted_data"
        assert denied_data["missing_data"] == ["tw_price_daily"]
        assert denied_data["executable"] is False

    seed_only_persona = {
        **ro_persona,
        "required_data_sources": [{**gated_source, "source_class": "seed_only"}],
    }
    assert evaluate_participant_action_capability(
        seed_only_persona,
        ro_snapshot,
        run_purpose="research_readonly",
        requirements={"required_data": ["tw_price_daily"]},
        now=now,
    )["status"] == "restricted_data"

    # Explicit deliverable request on research_readonly fails closed (allowed_deliverables=[]).
    assert evaluate_participant_action_capability(
        ro_persona,
        ro_snapshot,
        run_purpose="research_readonly",
        requirements={"deliverable_kind": "research_note"},
        now=now,
    )["reason"] == "deliverable_not_granted"

    # 5. Strict purpose boundary: research_readonly persona cannot run daily_cycle/consultation,
    # and ordinary paper_owner daily actor cannot run research_readonly.
    for ordinary_purpose in ("daily_cycle", "consultation"):
        daily_denied = evaluate_participant_action_capability(
            ro_persona, ro_snapshot, run_purpose=ordinary_purpose, now=now
        )
        assert daily_denied["status"] == "advisory_only"
        assert daily_denied["reason"] == "persona_not_enrolled_for_daily_execution"
        assert daily_denied["executable"] is False

    daily_persona = {
        "persona_id": "persona-daily-ordinary",
        "tenant_id": "tenant-dev",
        "status": "active",
        "lifecycle_state": "paper_owner",
        "metadata": {"research_readonly_enabled": False},
    }
    ro_denied_for_daily = evaluate_participant_action_capability(
        daily_persona,
        {**ro_snapshot, "persona_id": "persona-daily-ordinary"},
        run_purpose="research_readonly",
        now=now,
    )
    assert ro_denied_for_daily["status"] == "advisory_only"
    assert ro_denied_for_daily["reason"] == "persona_not_enrolled_for_research_readonly"
    assert ro_denied_for_daily["executable"] is False

    # 6. Bound-history + current-authority intersection:
    #    revoked/expired current revokes historical bound snapshot; newer active never revives revoked bound snapshot.
    revoked_current = {
        **ro_snapshot,
        "snapshot_id": "cap-ro-revoked",
        "effective_tools": [],
        "metadata": {**ro_snapshot["metadata"], "access_status": "revoked"},
    }
    hist_after_rev = evaluate_participant_action_capability(
        ro_persona,
        ro_snapshot,
        run_purpose="research_readonly",
        current_snapshot=revoked_current,
        now=now,
    )
    assert hist_after_rev["status"] == "downgraded_access"
    assert hist_after_rev["reason"] == "capability_access_revoked"
    assert hist_after_rev["executable"] is False
    assert hist_after_rev["effective_tools"] == []
    assert hist_after_rev["snapshot_id"] == "cap-ro-shared-1"
    assert hist_after_rev["current_snapshot_id"] == "cap-ro-revoked"

    revoked_bound_not_revived = evaluate_participant_action_capability(
        ro_persona,
        revoked_current,
        run_purpose="research_readonly",
        current_snapshot=ro_snapshot,
        now=now,
    )
    assert revoked_bound_not_revived["status"] == "downgraded_access"
    assert revoked_bound_not_revived["reason"] == "capability_access_revoked"
    assert revoked_bound_not_revived["executable"] is False
    assert revoked_bound_not_revived["snapshot_id"] == "cap-ro-revoked"
    assert revoked_bound_not_revived["current_snapshot_id"] == "cap-ro-shared-1"


def test_tool_dev_a_controller_gap_classification_scoped_readback_and_boundary(tmp_path):
    """TOOL-DEV-A: controller classifies 7 gaps, reads back scoped receipts after restart,
    rejects cross-tenant/forged receipts, preserves revoked status, and keeps product free of bridge signing."""
    import ast
    from pathlib import Path
    from types import SimpleNamespace
    from services.persona import persona_cycle_controller as pcc

    # 1. Product runtime boundary: persona_cycle_controller MUST NOT import development_bridge or supervisor.
    src_path = Path(pcc.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_names.add(node.module)
    for forbidden in ("development_bridge", "dev_bridge_signer", "dev_bridge_inbox", "supervisor"):
        assert not any(forbidden in mod for mod in imported_names), f"forbidden product import: {forbidden}"

    # 2. _execute_tool_capability_request attaches canonical 7-gap classification without mutating profile.
    captured_records: list[dict] = []

    class _FakeOwners:
        def submit_tool_capability_request(self, persona, payload, *, idempotency_key):
            rec = {
                "request_id": f"tcr-{len(captured_records) + 1}",
                "version": 1,
                "tenant_id": persona["tenant_id"],
                "persona_id": persona["persona_id"],
                "content_digest": "d" * 64,
                "status": "under_review",
                "governance_decision_id": f"toolcap-{len(captured_records) + 1}",
                "governance_decision_state": "proposed",
                "governance_delivery_status": "submitted",
                "profile_revision_at_submit": "rev-base-1",
                "profile_changed": False,
                "request": payload["request"],
            }
            captured_records.append(rec)
            return rec

    controller = pcc.PersonaCycleController(
        registrar=None,  # type: ignore[arg-type]
        owners=_FakeOwners(),
        store_path=tmp_path / "ooda_packets.jsonl",
    )
    ordinary = {
        "persona_id": "persona-alpha",
        "tenant_id": "tenant-alpha",
        "lifecycle_state": "paper_owner",
        "status": "active",
        "metadata": {"profile_revision": "rev-base-1"},
    }

    for gap_type, expected_eligible, expected_owner, expected_ingress in (
        ("existing_tool_permission", False, "governance_persona_profile_owner", "not_applicable"),
        ("worker_activation", False, "oss_worker_activation_owner", "not_applicable"),
        ("source_or_entitlement_gap", False, "source_data_owner", "not_applicable"),
        ("one_off_research_compute", False, "existing_sandbox_oss_adapter", "not_applicable"),
        ("missing_mcp_facade", True, "research_worker_gateway_owner", "pending_governance_approval"),
        ("adapter_gap", True, "existing_adapter_owner", "pending_governance_approval"),
        ("underlying_oss_gap", True, "research_oss_owner", "pending_governance_approval"),
    ):
        proposal = SimpleNamespace(
            kind="tool_capability_request",
            reason="Bounded research tool gap",
            evidence_refs=["casefile:cf-1"],
            case_file_item_ids=["item-1"],
            parameters={
                "capability_gap_type": gap_type,
                "research_question": "Test gap routing",
                "requested_operation": f"research.op_{gap_type}",
                "capability_tags": ["research"],
                "why_existing_insufficient": "Not exposed in session",
                "expected_input": "snapshot_ref",
                "expected_output": "artifact_ref",
                "data_classes": ["market_ohlcv"],
                "min_data_scope": "TWSE 60d read_only",
                "read_write_behavior": "read_only",
                "budget": {"max_calls_per_run": 2, "max_latency_seconds": 30, "cost_cap_note": "bounded"},
                "acceptance_cases": ["positive case", "negative case"],
                "existing_adapter_ref": "services/research/adapters/statsmodels_adapter.py",
                "underlying_oss_candidate": "statsmodels",
                "alternatives": ["checked existing catalog"],
            },
        )
        res = controller._execute_tool_capability_request(
            ordinary,
            {},
            {"packet_id": "pkt-1"},
            proposal,
            0,
            {"case_file_id": "cf-1"},
            {"run_ref": "run-1"},
        )
        assert res["status"] == "capability_request_recorded"
        assert res["engineering_eligible"] is expected_eligible
        assert res["target_owner"] == expected_owner
        assert res["engineering_ingress"] == expected_ingress
        assert res["profile_changed"] is False

    # 3. Scoped readback: rejects forged/cross-tenant receipts, preserves revoked status, and denies Consultation.
    stored_rows = [
        {
            "request_id": "tcr-admitted",
            "version": 1,
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-alpha",
            "content_digest": "a" * 64,
            "status": "approved",
            "case_file_id": "cf-alpha-1",
            "governance_decision_id": "toolcap-1",
            "governance_decision_state": "decided",
            "persona_summary": "Approved thin wrapper",
            "profile_changed": False,
            "request": {"capability_gap_type": "missing_mcp_facade"},
        },
        {
            "request_id": "tcr-revoked",
            "version": 1,
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-alpha",
            "content_digest": "b" * 64,
            "status": "revoked",
            "case_file_id": "cf-alpha-2",
            "governance_decision_id": "toolcap-2",
            "governance_decision_state": "revoked",
            "persona_summary": "Approval revoked",
            "profile_changed": False,
            "request": {"capability_gap_type": "adapter_gap"},
        },
        # Foreign tenant row injected to test defense-in-depth filtering.
        {
            "request_id": "tcr-foreign",
            "version": 1,
            "tenant_id": "tenant-beta",
            "persona_id": "persona-alpha",
            "content_digest": "c" * 64,
            "status": "approved",
            "request": {"capability_gap_type": "missing_mcp_facade"},
        },
    ]

    class _FakeReqOwner:
        def list_for_persona(self, *, persona_id, tenant_id, limit=20):
            return list(stored_rows)

    def _receipt_reader(*, tenant_id, persona_id, request_id, version):
        if request_id == "tcr-admitted":
            return {
                "tenant_id": tenant_id,
                "persona_id": persona_id,
                "request_id": request_id,
                "version": version,
                "content_digest": "a" * 64,
                "routing_outcome": "admitted_engineering_task",
                "target_owner": "research_worker_gateway_owner",
                "engineering_task_id": "PERSONA-TOOL-GAP-1234567890-V1",
                "engineering_task_status": "todo",
                "profile_changed": False,
                "recorded_at": "2026-12-07T12:00:00Z",
            }
        if request_id == "tcr-revoked":
            # Stale admitted receipt MUST NOT downgrade revoked status!
            return {
                "tenant_id": tenant_id,
                "persona_id": persona_id,
                "request_id": request_id,
                "version": version,
                "content_digest": "b" * 64,
                "routing_outcome": "admitted_engineering_task",
                "target_owner": "existing_adapter_owner",
                "engineering_task_id": "PERSONA-TOOL-GAP-9999999999-V1",
                "engineering_task_status": "todo",
                "profile_changed": False,
            }
        return None

    owners = pcc.CycleOwners(
        persona_owner=None,
        pool_store=None,
        tool_capability_request_owner=_FakeReqOwner(),
        tool_gap_receipt_reader=_receipt_reader,
    )
    items = owners.observe_tool_capability_requests(ordinary)
    assert [item["request_id"] for item in items] == ["tcr-admitted", "tcr-revoked"]
    assert items[0]["engineering_receipt"]["routing_outcome"] == "admitted_engineering_task"
    assert items[0]["engineering_receipt"]["engineering_task_id"] == "PERSONA-TOOL-GAP-1234567890-V1"
    # Revoked status preserved even when receipt reader returned stale admitted state!
    assert items[1]["status"] == "revoked"
    assert items[1]["engineering_receipt"]["routing_outcome"] == "revoked"

    # Forged receipt with profile_changed=True or wrong digest is dropped fail-closed.
    owners_forged = pcc.CycleOwners(
        persona_owner=None,
        pool_store=None,
        tool_capability_request_owner=_FakeReqOwner(),
        tool_gap_receipt_reader=lambda *, tenant_id, persona_id, request_id, version: {
            "tenant_id": tenant_id,
            "persona_id": persona_id,
            "request_id": request_id,
            "version": version,
            "content_digest": "wrong" * 16,
            "routing_outcome": "admitted_engineering_task",
            "profile_changed": False,
        },
    )
    forged_items = owners_forged.observe_tool_capability_requests(ordinary)
    assert "engineering_receipt" not in forged_items[0]

    # Consultation persona is strictly deny-all.
    consult_persona = {**ordinary, "lifecycle_state": "consultable"}
    assert owners.observe_tool_capability_requests(consult_persona) == []


def test_r4_cycle_controller_caps_tool_capability_requests_to_two_per_run(system, monkeypatch):
    """AC3 (R4 P1-A): PersonaCycleController enforces MAX_REQUESTS_PER_RUN = 2 inside a single OODA cycle."""
    from services.persona.tool_capability_requests import MAX_REQUESTS_PER_RUN

    assert MAX_REQUESTS_PER_RUN == 2
    controller, state, owner, _ = system
    submitted_ops: list[str] = []

    def _fake_submit(persona, payload, *, idempotency_key):
        submitted_ops.append(payload["request"]["requested_operation"])
        idx = len(submitted_ops)
        return {
            "request_id": f"tcr-run-{idx}",
            "version": 1,
            "tenant_id": persona["tenant_id"],
            "persona_id": persona["persona_id"],
            "content_digest": "d" * 64,
            "status": "under_review",
            "governance_decision_id": f"toolcap-run-{idx}",
            "governance_decision_state": "proposed",
            "governance_delivery_status": "submitted",
            "profile_revision_at_submit": "persona-tool-profile-v3:test",
            "profile_changed": False,
            "request": payload["request"],
        }

    monkeypatch.setattr(controller.owners, "submit_tool_capability_request", _fake_submit)

    def _make_tcr_prop(op: str) -> dict:
        return {
            "kind": "tool_capability_request",
            "reason": f"Need {op}",
            "evidence_refs": ["facts:persona:persona-cycle-test"],
            "case_file_item_ids": [],
            "parameters": {
                "capability_gap_type": "source_or_entitlement_gap",
                "research_question": f"Q for {op}",
                "requested_operation": op,
                "capability_tags": ["research"],
                "why_existing_insufficient": "Not available",
                "expected_input": "symbol",
                "expected_output": "series",
                "data_classes": ["market_ohlcv"],
                "min_data_scope": "TWSE 60d read_only",
                "read_write_behavior": "read_only",
                "budget": {"max_calls_per_run": 2, "max_latency_seconds": 30, "cost_cap_note": "bounded"},
                "acceptance_cases": ["positive", "negative"],
            },
        }

    state["answer"] = {
        "orient": "Testing per-run capability request cap",
        "proposals": [
            {**_make_tcr_prop("broker_branch_net_flow"), "none_applicable_reason": "Testing per-run cap"},
            {**_make_tcr_prop("order_book_imbalance"), "none_applicable_reason": "Testing per-run cap"},
            {**_make_tcr_prop("capital_flows_daily"), "none_applicable_reason": "Testing per-run cap"},
        ],
        "memory_candidates": [],
    }
    persona = owner.get("persona-cycle-test").model_dump(mode="json")
    pkt = controller.consume_run(persona, "job-1", run(901))
    decisions = pkt["persona_cycle"]["decisions"]
    assert len(decisions) == 3, pkt
    assert decisions[0]["status"] == "capability_request_recorded"
    assert decisions[1]["status"] == "capability_request_recorded"
    assert decisions[2]["status"] == "rejected"
    assert decisions[2]["reason"] == "tool_capability_request_run_cap_reached"
    assert len(submitted_ops) == 2




# RC3 December 11: full groups + JSON owner snapshots + cumulative fill history.
# Reconstructed shapes, not a replay of unavailable hosted originals.
def _growing_case_snapshot(fill_count=23):
    observe, case = _safe_live_telemetry_bundle("persona-case-growth", "artifact-case-growth")
    book = observe["books"]["artifact-case-growth"]
    book["fills"] = [
        {"fill_id": f"fill-{i:04d}", "event_id": f"paper-event-{i:04d}",
         "runtime_binding_id": "binding-original", "source_ref": f"source-ingest://snapshot-{i:04d}",
         "as_of": f"2026-12-{i % 28 + 1:02d}", "instrument_id": "2330.TW",
         "side": "buy" if i % 2 else "sell", "quantity": i + 1, "price": 990.25 + i,
         "commission": 1.425, "tax": 3.0, "currency": "TWD"}
        for i in range(fill_count)
    ]
    # Full owner book snapshots in every group: not only meeting-action facts.
    for group_name, group in case["groups"].items():
        group["items"].append({
            "item_id": f"{group_name}:owner_book:original", "kind": "member_virtual_book",
            "source_owner": "telemetry", "source_id": "artifact-case-growth",
            "excerpt": json.dumps(book, ensure_ascii=False),
            "subject_fields": {"revision": 17, "scope": "tenant-a/paper", "basis": book["basis"]},
            "checksum": "original-book-checksum",
        })
    actions, _ = _returned_meeting_actions_fixture("persona-case-growth", count=2,
                                                  reason="原始審查理由不可刪除" * 30, prior_count=2)
    for row in actions["runnable"]:
        row["reviewer_sources"] = {"status": "resolved", "meeting_id": "review-meeting-original",
                                   "revision": row["revision"], "checksum": "review-checksum-original"}
        row["evidence_refs"] = [
            {"kind": "meeting_case_item", "artifact_id": f"facts:book:{row['ticket_id']}",
             "checksum": "issuing-snapshot-checksum", "meeting_id": "meeting-origin",
             "case_file_id": "case-original", "excerpt": "原始證據" * 100},
            {"kind": "research_note", "artifact_id": f"note:{row['ticket_id']}",
             "checksum": "note-original-checksum", "excerpt": "既有研究" * 300},
        ]
    observe["meeting_actions"] = actions
    return observe, regime_consumer._action_case_file(case, observe)


def test_owner_history_projection_preserves_current_state_distinct_revisions_and_originals():
    import hashlib
    observe, case = _growing_case_snapshot(252)
    # A different owner revision must keep its own payload rather than reuse an
    # excerpt with the same artifact ID. Arbitrary review JSON is never parsed.
    different = copy.deepcopy(case["groups"]["lessons"]["items"][-1])
    different["item_id"] = "lessons:owner_book:changed"
    snapshot = json.loads(different["excerpt"])
    snapshot.update(version=18, checksum="new-book-checksum", total_return=0.2)
    different["excerpt"] = json.dumps(snapshot)
    case["groups"]["lessons"]["items"].append(different)
    ambiguous = '{"member_id":"m","revision":1,"revision":2,"fills":[]}'
    review = {"item_id": "facts:review", "kind": "research_note", "excerpt": json.dumps(snapshot)}
    case["groups"]["facts"]["items"].extend([
        review, {"item_id": "facts:ambiguous", "kind": "member_virtual_book", "excerpt": ambiguous}])
    originals = copy.deepcopy((observe, case))
    projected = regime_consumer._project_case_history_for_prompt(case)
    owner_item = next(i for i in projected["groups"]["facts"]["items"] if i["item_id"] == "facts:owner_book:original")
    original_book = observe["books"]["artifact-case-growth"]
    book = json.loads(owner_item["excerpt"])
    for key, value in original_book.items():
        if key not in regime_consumer._BOOK_HISTORY_KEYS and key != "net_of_costs":
            assert book[key] == value
    assert book["net_of_costs"]["basis"] == original_book["net_of_costs"]["basis"]
    assert book["net_of_costs"]["total_return"] == original_book["net_of_costs"]["total_return"]
    assert book["fills"] == original_book["fills"][-5:]
    history = book["fills_elided"]
    assert history["length"] == 252 and history["omitted_count"] == 247 and history["kept_count"] == 5
    assert history["source_ref"] == original_book["source_ref"]
    assert history["first_as_of"] == original_book["fills"][0]["as_of"]
    assert history["last_as_of"] == original_book["fills"][-1]["as_of"]
    original_text = next(i["excerpt"] for i in originals[1]["groups"]["facts"]["items"]
                         if i["item_id"] == "facts:owner_book:original")
    assert owner_item["excerpt_original_utf8_sha256"] == hashlib.sha256(original_text.encode()).hexdigest()
    changed = projected["groups"]["lessons"]["items"][-1]
    assert json.loads(changed["excerpt"])["version"] == 18
    assert json.loads(changed["excerpt"])["checksum"] == "new-book-checksum"
    assert projected["groups"]["facts"]["items"][-2] == review
    assert projected["groups"]["facts"]["items"][-1]["excerpt"] == ambiguous
    assert (observe, case) == originals


@pytest.mark.parametrize("fill_count", [8, 23, 60, 90, 125, 252])
def test_growing_full_case_files_fit_initial_and_revision_with_exact_sources(fill_count):
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    persona = {"persona_id": "persona-case-growth", "mandate": "只研究自己的紙上策略與既有回件"}
    observe, case = _growing_case_snapshot(fill_count)
    originals = copy.deepcopy((observe, case))
    projected_observe = regime_consumer._project_observe_for_prompt(regime_consumer.bound_observe(observe))
    projected_case = regime_consumer._project_case_file_for_prompt(case, regime_consumer.bound_observe(observe))
    # Reproduce the previous irreducible zero-preview floor, not just the raw overage.
    old_floor = regime_consumer._render_case_file_prompt(
        persona, regime_consumer._bound_action_source_excerpts(
            regime_consumer._compact_action_snapshot_fields(
                regime_consumer._bound_prior_submission_excerpts(projected_observe, 0)), 0), projected_case)
    assert len(old_floor.encode("utf-8")) > TURN_INPUT_BYTES_BUDGET
    draft = regime_consumer.CaseFileTurnOutput(proposals=[regime_consumer.CaseFileProposal(
        kind="no_action", reason="Wait for named research", evidence_refs=[],
        case_file_item_ids=["facts:owner_book:original"])])
    for prompt in (regime_consumer.build_case_file_prompt(persona, observe, case),
                   regime_consumer.build_proposal_case_prompt(persona, observe, case, draft, {0: case})):
        assert len(prompt.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
        assert "Prompt projection:" in prompt
        obs = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
        cf = json.loads(prompt.split("\nRevision:", 1)[0].rsplit("\n", 1)[1])
        roots = {"Observe": obs, "CaseFile": cf}
        if "ProposalCaseFiles: " in prompt:
            roots["ProposalCaseFiles"] = json.loads(prompt.split("ProposalCaseFiles: ", 1)[1])
        assert "prompt_encoding" not in prompt and "prompt_ref" not in prompt
        for original, sent in zip(observe["meeting_actions"]["runnable"], obs["meeting_actions"]["runnable"]):
            for field in ("ticket_id", "revision", "review_decision", "acceptance_criterion", "reviewer_sources"):
                assert sent[field] == original[field]
            assert [{k: r[k] for k in ("kind", "artifact_id", "checksum", "meeting_id", "case_file_id") if k in r}
                    for r in sent["evidence_refs"]] == [
                        {k: r[k] for k in ("kind", "artifact_id", "checksum", "meeting_id", "case_file_id") if k in r}
                        for r in original["evidence_refs"]]
        book = obs["books"]["artifact-case-growth"]
        assert book["fills"] == observe["books"]["artifact-case-growth"]["fills"][-5:]
        assert book["fills_elided"]["length"] == fill_count
        owner_item = next(i for i in cf["groups"]["facts"]["items"]
                          if i["item_id"] == "facts:owner_book:original")
        assert json.loads(owner_item["excerpt"])["fills"] == book["fills"]
        assert owner_item["checksum"] == "original-book-checksum"
        for group_name in ("similar_history", "lessons", "evidence"):
            repeated = next(i for i in cf["groups"][group_name]["items"]
                            if i["item_id"] == f"{group_name}:owner_book:original")
            assert repeated["excerpt"] == {"case_file_ref": "CaseFile.groups.facts[item_id=facts:owner_book:original].excerpt"}
        if "ProposalCaseFiles" in roots:
            revised = roots["ProposalCaseFiles"]["0"]
            assert revised["digest"] == case["digest"]
            assert regime_consumer.case_file_item_ids(revised) == regime_consumer.case_file_item_ids(case)
        assert regime_consumer.case_file_item_ids(cf) == regime_consumer.case_file_item_ids(case)
        assert cf["digest"] == case["digest"] and cf["case_file_id"] == case["case_file_id"]
        regime_consumer.check_case_file_citations(draft, case)
        bad = draft.model_copy(deep=True)
        bad.proposals[0].case_file_item_ids = ["facts:invented:source"]
        with pytest.raises(regime_consumer.CaseFileCitationError):
            regime_consumer.check_case_file_citations(bad, case)
    assert (observe, case) == originals


@pytest.mark.parametrize("revised", [False, True])
def test_exact_utf8_boundary_preserves_original_and_irreducible_overage(revised):
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    observe = {"required": "中文字🚀"}
    case = {"groups": {"facts": {"items": []}}, "digest": "original", "case_file_id": "cf"}
    draft = regime_consumer.CaseFileTurnOutput(proposals=[regime_consumer.CaseFileProposal(
        kind="no_action", reason="Wait", evidence_refs=[], none_applicable_reason="No sources")])
    def render(persona):
        base = regime_consumer._render_case_file_prompt(persona, observe, case)
        return base + regime_consumer._revision_prompt_suffix(draft, {"0": case}) if revised else base
    def build(persona):
        return (regime_consumer.build_proposal_case_prompt(persona, observe, case, draft, {0: case})
                if revised else regime_consumer.build_case_file_prompt(persona, observe, case))
    persona = {"persona_id": "p", "mandate": ""}
    padding = TURN_INPUT_BYTES_BUDGET - len(render(persona).encode("utf-8"))
    persona["mandate"] = "x" * padding
    exact = render(persona)
    assert len(exact.encode("utf-8")) == 65536
    assert build(persona) == exact
    persona["mandate"] += "x"
    assert len(build(persona).encode("utf-8")) > 65536
    # An irreducible mandate alone is over the entire ceiling in either representation.
    persona["mandate"] = "必" * 22000
    assert len(build(persona).encode("utf-8")) > 65536


@pytest.mark.parametrize("fill_count", [23, 90, 125, 252])
def test_ordinary_controller_initial_revision_and_later_history_keep_persisted_snapshots(system, memory_service, monkeypatch, fill_count):
    controller, state, owner, _ = system
    persona = _seed_decision_lessons(controller, owner, memory_service, base=990 + fill_count * 10)
    growth, _ = _growing_case_snapshot(fill_count)
    book = growth["books"]["artifact-case-growth"]
    original_case_file = controller.owners.case_file
    def case_file(*args):
        result = original_case_file(*args)
        for gname, group in result["groups"].items():
            group["items"].append({"item_id": f"{gname}:growth:original", "kind": "member_virtual_book",
                                   "source_owner": "telemetry", "source_id": "artifact-case-growth",
                                   "excerpt": json.dumps(book), "subject_fields": {"revision": 17}})
        # Test owner provides a fresh source identity, not a digest of the prompt projection.
        result["digest"] = regime_consumer.case_files._digest(result["groups"])
        result["case_file_id"] = "casefile-" + result["digest"][:24]
        return result
    monkeypatch.setattr(controller.owners, "case_file", case_file)
    prompts = []
    def answer(pid, prompt):
        prompts.append(prompt)
        assert len(prompt.encode("utf-8")) <= 65536
        obs = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
        cf = json.loads(prompt.split("\nRevision:", 1)[0].rsplit("\n", 1)[1])
        roots = {"Observe": obs, "CaseFile": cf}
        revised = "ProposalCaseFiles: " in prompt
        if revised:
            roots["ProposalCaseFiles"] = json.loads(prompt.split("ProposalCaseFiles: ", 1)[1])
        case = roots["ProposalCaseFiles"]["0"] if revised else roots["CaseFile"]
        marker = "REMOVAL-ONLY" if revised else "CYCLE-ONLY"
        ids = [i["item_id"] for g in case["groups"].values() for i in g["items"]
               if isinstance(i.get("excerpt"), str) and marker in i["excerpt"]]
        assert ids
        return {"orient": "Remove.", "proposals": [{"kind": "remove", "reason": "Review.",
                "evidence_refs": [], "parameters": {"artifact_ref": "artifact-cycle"}, "case_file_item_ids": ids[:1]}]}
    state["answer_fn"] = answer
    packet = controller.consume_run(persona, "job-1", run(990))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None and len(prompts) == 2
    assert cycle["turn_input_bytes"] <= 65536 and cycle["revision_turn_input_bytes"] <= 65536
    for stored in cycle["case_files"].values():
        for group in stored["groups"].values():
            growth_item = next(i for i in group["items"] if i["item_id"].endswith(":growth:original"))
            assert isinstance(growth_item["excerpt"], str)
            assert json.loads(growth_item["excerpt"]) == book
    assert read_packets(controller.path)[packet["packet_id"]]["persona_cycle"]["case_files"] == cycle["case_files"]


def test_cycle_tool_use_counts_only_broker_successes_and_matching_citations(system, monkeypatch):
    controller, state, owner, _ = system
    # One of its two children never returns, so the cycle waits out the turn deadline: keep that off real time.
    clock = [0.0]
    monkeypatch.setattr(regime_consumer, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    market = "market_data_get_snapshot"
    segment = "read_action_evidence_segment"
    state["answer"] = {"proposals": [{"kind": "no_action", "reason": "I used every tool",
                                    "case_file_item_ids": ["market_snapshot:s1"], "evidence_refs": []}]}

    def add_calls(record):
        return {**record, "allowed_tools": ["tool_search", "tool_call", segment, market],
                "granted_tools": [market], "native_overflow": {"tool_search": 2, "tool_call:" + market: 3},
                "child_spawn": 2, "child_announce": 1, "child_completion": 1, "child_artifact_readback_ok": 1,
                "calls": [
                    {"tool": "tool_search", "outcome": "ok"},
                    {"tool": "tool_describe", "outcome": "ok"},
                    {"tool": "tool_call", "outcome": "refused", "native_target_id": segment},
                    {"tool": "tool_call", "outcome": "ok", "native_target_id": market},
                    {"tool": market, "outcome": "ok", "canonical_ids": ["market_snapshot:s1"]},
                    {"tool": market, "outcome": "quarantined", "canonical_ids": ["market_snapshot:s2"]},
                    {"tool": segment, "outcome": "ok", "canonical_ids": ["research_artifact:a1"]},
                    {"tool": segment, "outcome": "refused", "canonical_ids": ["market_snapshot:s1"]},
                    *record["calls"]]}

    state["record_override"] = add_calls
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None
    use = cycle["tool_use"]
    assert use["tool_search"] == 3 and use["tool_describe"] == 1
    assert use["tool_call_by_target"] == {market: 4}
    assert use["granted_tool_calls_ok"] == {market: 1}
    assert use["read_action_evidence_segment_ok"] == 1
    assert use["child_spawn"] == 2
    assert use["child_announce"] == use["child_completion"] == use["child_artifact_readback_ok"] == 1
    assert use["cited_tools"] == use["cited_native_targets"] == [market]
    assert "market_snapshot:s1" not in json.dumps(use)
    assert read_packets(controller.path)[packet["packet_id"]]["persona_cycle"]["tool_use"] == use


@pytest.mark.parametrize("tool,prefix", [
    ("market_data_get_snapshot", "market_snapshot:"),
    ("read_action_evidence_segment", "research_note:"),
])
def test_native_citation_consumes_one_ordered_attempt_per_authorization(tool, prefix):
    segment = tool == "read_action_evidence_segment"
    record = {"allowed_tools": ["tool_call", tool], "granted_tools": [] if segment else [tool],
              "native_overflow": {"tool_call:" + tool: 2}}
    auth = {"tool": "tool_call", "outcome": "ok", "native_target_id": tool}

    def result(name, outcome="ok"):
        return {"tool": tool, "outcome": outcome, "canonical_ids": [prefix + name]}

    calls = [
        result("early"), auth, result("native"), result("direct"),
        auth, result("denied", "refused"), result("retry"),
        auth, result("failed", "unavailable"), result("recovered"),
        auth, {"tool": tool, "outcome": "ok", "canonical_ids": []}, result("after_empty"),
        {**auth, "outcome": "refused"}, result("after_refusal"),
        auth, auth, result("first"), result("second"), result("overflow"), auth,
    ]
    use, sources = {}, {}
    regime_consumer._record_tool_use(use, record, calls, sources)
    assert use["tool_call_by_target"] == {tool: 9}
    assert use["granted_tool_calls_ok"] == ({} if segment else {tool: 11})
    assert use["read_action_evidence_segment_ok"] == (11 if segment else 0)
    for name in ("early", "native", "direct", "retry", "recovered", "after_empty",
                 "after_refusal", "first", "second", "overflow"):
        proposal = CaseFileProposal(kind="no_action", reason="used one read", evidence_refs=[],
                                    case_file_item_ids=[prefix + name])
        output = regime_consumer.CaseFileTurnOutput(proposals=[proposal])
        regime_consumer._record_tool_citations(use, output, sources)
        assert use["cited_tools"] == [tool], name
        assert use["cited_native_targets"] == ([tool] if name in {"native", "first", "second"} else []), name


def test_native_citation_follows_proposal_order_and_run_boundaries():
    tool = "market_data_get_snapshot"
    record = {"allowed_tools": ["tool_call", tool], "granted_tools": [tool]}
    auth = {"tool": "tool_call", "outcome": "ok", "native_target_id": tool}
    submit = {"tool": "persona_proposal_submit", "outcome": "recorded"}
    read = {"tool": tool, "outcome": "ok", "canonical_ids": ["market_snapshot:one"]}
    use, sources = {}, {}

    def check(ids, native):
        output = regime_consumer.CaseFileTurnOutput(proposals=[
            CaseFileProposal(kind="no_action", reason="checked", evidence_refs=[], case_file_item_ids=[ref])
            for ref in ids])
        regime_consumer._record_tool_citations(use, output, sources)
        assert use["cited_tools"] == [tool]
        assert use["cited_native_targets"] == ([tool] if native else [])

    # A later native result repeats the direct receipt after the first submission.
    other = {**read, "canonical_ids": ["market_snapshot:two"]}
    regime_consumer._record_tool_use(use, record, [read, other, submit, auth, read, submit, auth], sources)
    check(["market_snapshot:one", "market_snapshot:two"], False)
    check(["market_snapshot:two", "market_snapshot:one"], True)
    # Only actual results carry into a revision. Neither an unmatched draft
    # authorization nor overflow can make the revision's direct read native.
    revision = {**record, "native_overflow": {"tool_call:" + tool: 1}}
    fresh = {**read, "canonical_ids": ["market_snapshot:three"]}
    regime_consumer._record_tool_use(use, revision, [fresh, auth, submit], sources)
    check(["market_snapshot:three"], False)
    check(["market_snapshot:one"], True)
    check(["market_snapshot:two"], False)
    assert use["tool_call_by_target"] == {tool: 4}
    assert use["granted_tool_calls_ok"] == {tool: 4}


def test_revision_replaces_initial_citations_and_keeps_counts():
    use, sources = {}, {}
    segment = "read_action_evidence_segment"
    record = {"allowed_tools": [segment, "tool_call"]}
    calls = [{"tool": "tool_call", "outcome": "ok", "native_target_id": segment},
             {"tool": segment, "outcome": "ok", "canonical_ids": ["research_note:one"]}]
    regime_consumer._record_tool_use(use, record, calls, sources)
    proposal = CaseFileProposal(kind="no_action", reason="test", evidence_refs=[], case_file_item_ids=["research_note:one"])
    output = regime_consumer.CaseFileTurnOutput(proposals=[proposal])
    regime_consumer._record_tool_citations(use, output, sources)
    assert use["cited_native_targets"] == [segment]
    regime_consumer._record_tool_use(use, record, [
        {"tool": segment, "outcome": "ok", "canonical_ids": ["research_note:two"]}], sources)
    output.proposals[0].case_file_item_ids = ["research_note:two"]
    regime_consumer._record_tool_citations(use, output, sources)
    assert use["read_action_evidence_segment_ok"] == 2
    assert use["tool_call_by_target"] == {segment: 1}
    assert use["cited_tools"] == [segment] and use["cited_native_targets"] == []


CHILD_TOOL = "market_data_get_snapshot"


def _child_record(rec, *, spawn=1, completed=0, readback=0, proposed=True):
    """The broker record of one run at one moment: a measured call, child counters, proposals so far."""
    revision = "persona-tool-profile-v3:ae7b25e09afd"
    call = {"tool": CHILD_TOOL, "outcome": "ok", "canonical_ids": [], "measurement": {
        "outcome": "ok", "outcome_category": "success", "work_ref": f"work:{rec['run_ref']}",
        "source_kind": "broker_receipt", "producer": "openclaw-gateway-adapter",
        "source_event_id": f"broker:{rec['run_ref']}:1", "attempt_id": "1", "run_ref": rec["run_ref"],
        "run_id": rec["run_id"], "effective_tool": CHILD_TOOL, "tenant_id": TENANT_A,
        "persona_id": rec["persona_id"], "profile_revision": revision}}
    return {**rec, "tenant_id": TENANT_A, "profile_revision": revision,
            "allowed_tools": [CHILD_TOOL], "granted_tools": [CHILD_TOOL],
            "child_spawn": spawn, "child_announce": completed, "child_completion": completed,
            "child_artifact_readback_ok": readback,
            "calls": [call, *(rec["calls"] if proposed else [])], "proposals": rec["proposals"] if proposed else []}


@pytest.fixture
def child_run(system, monkeypatch):
    """Controllable clock, a scripted sequence of record reads per run, and a count of measurement deliveries."""
    controller, state, owner, _ = system
    child = SimpleNamespace(clock=0.0, turn_seconds=60.0, sleeps=[], reads=[], receipts=[], steps=[])

    def sleep(seconds):
        assert seconds > 0
        child.sleeps.append(seconds)
        child.clock += seconds

    monkeypatch.setattr(regime_consumer, "time", SimpleNamespace(monotonic=lambda: child.clock, sleep=sleep))
    state["before_response"] = lambda: setattr(child, "clock", child.clock + child.turn_seconds)
    broker = controller._broker()
    original = broker.run_record

    def run_record(run_ref):
        step = child.steps[min(child.reads.count(run_ref), len(child.steps) - 1)]
        child.reads.append(run_ref)
        return step(original(run_ref))

    monkeypatch.setattr(broker, "run_record", run_record)
    measurements = controller.owners.tool_measurement_owner
    record_receipts = measurements.record_receipts

    def deliver(**kwargs):
        child.receipts.append([r["source_event_id"] for r in kwargs["receipts"]])
        return record_receipts(**kwargs)

    monkeypatch.setattr(measurements, "record_receipts", deliver)
    child.consume = lambda number=1: controller.consume_run(owner.list_json()[0], "job-1", run(number))
    return child


def _read_fails(rec):
    raise regime_consumer.ToolBrokerUnavailable("broker_unreachable:TimeoutError")


def test_child_yield_before_proposal_waits_for_the_same_run_and_adopts_once(system, child_run):
    controller, state, _, _ = system
    child_run.steps = [lambda rec: _child_record(rec, proposed=False),
                       lambda rec: _child_record(rec, completed=1, proposed=False),  # child back, parent not yet
                       lambda rec: _child_record(rec, completed=1, readback=1)]
    packet = child_run.consume()
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None and packet["status"] == "closed"
    assert state["turns"] == 1 and child_run.reads == ["ptr-1"] * 3
    assert len(cycle["output"]["proposals"]) == len(cycle["decisions"]) == 1
    use = cycle["tool_use"]
    assert (use["child_spawn"], use["child_completion"], use["child_artifact_readback_ok"]) == (1, 1, 1)
    assert use["proposals_recorded"] == 1 and use["granted_tool_calls_ok"] == {CHILD_TOOL: 1}
    assert child_run.receipts == [["broker:ptr-1:1"]]
    assert use["measurement_delivery"]["added"] == 1 and use["measurement_delivery"]["replayed"] == 0
    assert cycle["turn_elapsed_ms"] == 60000
    assert cycle["child_wait_elapsed_ms"] == int(sum(child_run.sleeps) * 1000) > 0
    assert read_packets(controller.path)[packet["packet_id"]]["persona_cycle"] == cycle


def test_child_yield_after_proposal_keeps_the_proposal_and_records_final_child_counts(system, child_run):
    _, state, _, _ = system
    child_run.steps = [_child_record, _child_record, lambda rec: _child_record(rec, completed=1, readback=1)]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] is None
    assert state["turns"] == 1 and len(child_run.reads) == 3
    assert [p["reason"] for p in cycle["output"]["proposals"]] == [OUTPUT["proposals"][0]["reason"]]
    use = cycle["tool_use"]
    assert (use["child_spawn"], use["child_completion"], use["child_artifact_readback_ok"]) == (1, 1, 1)
    assert use["proposals_recorded"] == 1 and len(child_run.receipts) == 1


@pytest.mark.parametrize("proposed", [True, False])
def test_run_without_a_child_reads_its_record_once_and_never_waits(system, child_run, proposed):
    child_run.steps = [lambda rec: _child_record(rec, spawn=0, proposed=proposed)]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] == (None if proposed else "tool_record_unavailable:no_proposal_submitted")
    assert child_run.reads == ["ptr-1"] and child_run.sleeps == [] and child_run.clock == 60.0
    assert "child_wait_elapsed_ms" not in cycle


@pytest.mark.parametrize("completed", [0, 1])
@pytest.mark.parametrize("turn_seconds", [60.0, 179.5, 180.0])
def test_child_wait_ends_at_the_daily_turn_deadline_without_an_empty_success(
        system, child_run, turn_seconds, completed):
    _, state, _, _ = system
    child_run.turn_seconds = turn_seconds
    child_run.steps = [lambda rec: _child_record(rec, completed=completed, proposed=False)]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] == "tool_record_unavailable:no_proposal_submitted"
    assert "decisions" not in cycle and "output" not in cycle
    assert child_run.clock == regime_consumer.DAILY_CYCLE_TURN_SECONDS == 180.0
    assert state["turns"] == 1 and len(child_run.receipts) == 1
    assert cycle["tool_use"]["child_spawn"] == 1


def test_child_wait_deadline_with_a_proposal_already_recorded_keeps_the_proposal(system, child_run):
    child_run.steps = [_child_record]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] is None and len(cycle["decisions"]) == 1
    assert child_run.clock == 180.0
    assert (cycle["tool_use"]["child_spawn"], cycle["tool_use"]["child_completion"]) == (1, 0)


def test_record_read_that_returns_after_the_deadline_is_not_adopted(system, child_run):
    def late(rec):
        child_run.clock = 180.5
        return _child_record(rec, completed=1)
    child_run.steps = [lambda rec: _child_record(rec, proposed=False), late]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] == "tool_record_unavailable:no_proposal_submitted"
    assert len(child_run.reads) == 2 and cycle["tool_use"]["child_completion"] == 0


def test_stalled_record_read_is_abandoned_at_the_deadline(system, child_run):
    release = threading.Event()

    def stalled(rec):
        release.wait(30)
        return _child_record(rec, completed=1)
    child_run.turn_seconds = 177.8  # leaves 0.2 s of real join time after one 2 s poll sleep
    child_run.steps = [lambda rec: _child_record(rec, proposed=False), stalled]
    # The abandoned read does not move the fake clock, so the next loop sleep reaches the deadline.
    try:
        cycle = child_run.consume()["persona_cycle"]
    finally:
        release.set()
    assert cycle["failure_reason"] == "tool_record_unavailable:no_proposal_submitted"
    assert child_run.clock == pytest.approx(180.0) and len(child_run.reads) == 2


@pytest.mark.parametrize("field", ["run_ref", "persona_id", "purpose", "run_id", "tenant_id"])
def test_identity_change_while_waiting_for_a_child_is_rejected_at_once(system, child_run, field):
    _, state, _, _ = system
    child_run.steps = [lambda rec: _child_record(rec, proposed=False),
                       lambda rec: {**_child_record(rec, completed=1), field: "foreign"}]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] == "tool_record_unavailable:tool_record_ambiguous"
    assert len(child_run.reads) == 2 and state["turns"] == 1
    assert child_run.receipts == [] and "decisions" not in cycle


@pytest.mark.parametrize("field", ["run_ref", "persona_id", "run_id"])
def test_first_record_with_a_foreign_identity_never_starts_a_wait(system, child_run, field):
    child_run.steps = [lambda rec: {**_child_record(rec, proposed=False), field: "foreign"}]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] == "tool_record_unavailable:tool_record_ambiguous"
    assert len(child_run.reads) == 1 and child_run.sleeps == []


@pytest.mark.parametrize("recovers", [True, False])
@pytest.mark.parametrize("failed_read", [_read_fails, lambda rec: None])
def test_transient_read_failure_while_waiting_never_repeats_turn_delivery_or_counts(
        system, child_run, failed_read, recovers):
    _, state, _, _ = system
    child_run.steps = [lambda rec: _child_record(rec, proposed=False), failed_read, failed_read,
                       *([lambda rec: _child_record(rec, completed=1)] if recovers else [])]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] == (None if recovers else "tool_record_unavailable:no_proposal_submitted")
    assert state["turns"] == 1 and child_run.receipts == [["broker:ptr-1:1"]]
    use = cycle["tool_use"]
    assert (use["child_spawn"], use["child_completion"]) == (1, int(recovers))
    assert use["granted_tool_calls_ok"] == {CHILD_TOOL: 1}
    assert child_run.clock <= 180.0


def test_first_record_read_failure_keeps_the_existing_failure_without_waiting(system, child_run):
    _, state, _, _ = system
    child_run.steps = [_read_fails]
    cycle = child_run.consume()["persona_cycle"]
    assert cycle["failure_reason"] == "tool_broker_unavailable:broker_unreachable:TimeoutError"
    assert len(child_run.reads) == 1 and child_run.sleeps == [] and state["turns"] == 1


@pytest.mark.parametrize("proposed", [False, True])
def test_initial_and_revision_runs_each_wait_for_their_own_child_and_count_once(
        system, child_run, memory_service, proposed):
    controller, state, owner, _ = system
    persona = _seed_decision_lessons(controller, owner, memory_service, base=1200 + 10 * proposed)
    state["answer_fn"] = lambda pid, prompt: _remove_citing(
        "REMOVAL-ONLY" if "ProposalCaseFiles: " in prompt else "CYCLE-ONLY", [])(pid, prompt)
    child_run.steps = [lambda rec: _child_record(rec, proposed=proposed),
                       lambda rec: _child_record(rec, completed=1, readback=1)]
    cycle = controller.consume_run(persona, "job-1", run(1200))["persona_cycle"]
    assert cycle["failure_reason"] is None and state["turns"] == 2
    assert child_run.reads == ["ptr-1", "ptr-1", "ptr-2", "ptr-2"]
    assert child_run.receipts == [["broker:ptr-1:1"], ["broker:ptr-2:1"]]
    use = cycle["tool_use"]
    assert (use["child_spawn"], use["child_completion"], use["child_artifact_readback_ok"]) == (2, 2, 2)
    assert use["proposals_recorded"] == 2 and use["granted_tool_calls_ok"] == {CHILD_TOOL: 2}
    assert use["measurement_delivery"]["added"] == use["revision_measurement_delivery"]["added"] == 1
    assert cycle["child_wait_elapsed_ms"] > 0 and cycle["revision_child_wait_elapsed_ms"] > 0


def test_20261211_six_refused_native_calls_produce_no_success_or_verdict(system):
    from acceptance.persona_day import evaluate_persona_day

    controller, state, owner, _ = system
    state["answer"] = {"proposals": []}
    state["record_override"] = lambda rec: {
        **rec, "tenant_id": TENANT_A, "profile_revision": "persona-tool-profile-v3:ae7b25e09afd",
        "calls": [{"id": i, "tool": "tool_call", "outcome": "refused", "reason": "tool_call_target_required",
                   "measurement": {"outcome": "refused", "outcome_category": "refused", "work_ref": f"work:{i}",
                                   "source_kind": "broker_receipt", "producer": "openclaw-gateway-adapter",
                                   "source_event_id": f"broker:{rec['run_ref']}:{i}", "attempt_id": str(i),
                                   "run_ref": rec["run_ref"], "run_id": rec["run_id"], "effective_tool": "tool_call",
                                   "tenant_id": TENANT_A, "persona_id": rec["persona_id"],
                                   "profile_revision": "persona-tool-profile-v3:ae7b25e09afd"}}
                  for i in range(172, 178)]}
    now = datetime(2026, 12, 11, 11, 5, tzinfo=timezone.utc)
    job = {**run(1), "runAtMs": int(now.replace(hour=10, minute=4, second=35).timestamp() * 1000)}
    persona = owner.list_json()[0]
    packet = controller.consume_run(persona, "job-1", job)
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] == "tool_record_unavailable:no_proposal_submitted"
    assert cycle["tool_use"]["tool_call_by_target"] == {}
    assert cycle["tool_use"]["tool_measurements_summary"]["outcome_counts"] == {"refused": 6}
    assert cycle["tool_use"]["measurement_delivery"]["added"] == 6
    view = controller.owners.tool_measurement_owner.get_measurements(
        persona_id=persona["persona_id"], tenant_id=TENANT_A)
    assert view["aggregates"]["failed_works"] == 6 and view["aggregates"]["successful_works"] == 0
    day = evaluate_persona_day(persona["persona_id"], lifecycle_state="paper_owner", cron_jobs=None,
                               packets=[packet], now=now)
    assert day["capability_status"] == "cycle_not_run" and day["capabilities"] == {}


# JSON byte widths measured on the two largest initial turns (11 and 14 Dec).
# Use neutral values throughout. Opaque subobjects keep their measured size,
# while every list or field used by the fitter is constructed explicitly.
def _neutral_turn(day):
    from services.consultation.meeting_outputs import source_identity

    later = day == 14
    n = 24 if later else 23

    def text(size, prefix=""):
        return prefix.ljust(size - 2, "x")

    def obj(size):
        return {"data": text(size - 10)} if size > 2 else {}

    def note(size):
        return dict(kind="research_note", artifact_id=text(46), checksum=text(66), excerpt=text(size))

    mid = text(45, "member")
    member = dict(artifact_ref=mid, stage="removed", checksum=text(73), joined_at=text(22), removed_at=text(34),
                  removal_reason=text(25), demand_ref=None, parent_ref=None, risk_weight=0.0, baseline_ref=text(49))
    pool = dict(digest=text(73), members=[member], decision=obj(3178 if later else 3122), tenant_id=text(12),
                created_at=text(34), created_by=text(26), persona_id=text(30), pool_version=10,
                change_reason=text(32), schema_version=text(26), previous_digest=text(73))
    fills = [dict(decided_exposure=0.0, decision_time=text(27), exposure_after=0.0, fill_time=text(27),
                  filled=True, price=10.5, reason=None, symbol=text(11)) for _ in range(n)]
    widths = ([207, 207, 237, 239, 237, 209, 209, 233, 241, 209, 209, 209,
               209, 207, 207, 207, 241, 209, 207, 209, 209, 207, 239, 209] if later else
              [208, 208, 208, 210, 240, 210, 210, 238, 210, 210, 208, 208,
               208, 242, 208, 208, 210, 208, 240, 210, 210, 240, 240])
    for fill, width in zip(fills, widths):
        fill["reason"] = text(4 + width - regime_consumer._prompt_json_bytes(fill))
    series = [text(21)] * 8 + [text(20)] * (n - 8)
    gross_series = [text(21)] * (13 if later else 12) + [text(20)] * 11
    book = dict(member_id=mid, artifact_id=mid, binding_id=text(37), as_of=text(27), checksum=text(73),
                observation_count=n, basis=text(62), total_return=text(20), sharpe_ratio=text(19),
                max_drawdown=text(19), sharpe_undefined_reason=None, since_inception=True,
                since_inception_reason=None, virtual_only=False, is_real_order=False, periods_per_year=252,
                version=text(7), envelope_checksum=text(73), aggregation=text(31), baseline=obj(243),
                baseline_comparison=obj(68), fill_convention=text(44), carried_from=[text(95)],
                source_ref=[text(96)] * 2 + [text(56, str(i)) for i in range(n - 11)],
                admitted_at=text(22), admission_fill=obj(523), official_open=obj(183), marks_complete=True,
                open_mismatch=[], fill_gaps=[], dates=[text(12)] * n, returns=series, return_series=series,
                fills=fills)
    book["net_of_costs"] = {k: book[k] for k in (
        "basis", "is_real_order", "max_drawdown", "observation_count", "periods_per_year", "return_series",
        "returns", "sharpe_ratio", "sharpe_undefined_reason", "total_return")}
    metrics = dict(book["net_of_costs"], basis=text(26), total_return=text(21), sharpe_ratio=text(19 if later else 20),
                   return_series=gross_series, returns=gross_series)
    gross = dict(book, **metrics)
    metrics.pop("returns")
    gross["underlyings"] = book["underlyings"] = [dict(metrics, symbol=text(11), as_of=text(27))]
    points = [obj(452 if later else 457) for _ in range(5)]
    observations = [obj(i) for i in ([207]*7 + [214, 215, 223, 223, 224, 224] + [215]*6 if later
                                     else [216]*8 + [225] + [216]*5)]
    telemetry = dict(
        member_virtual_books=[gross], positions=[], pool_observations=observations[-1:],
        quarter_equity_observations_elided=dict(elided=True, length=115, sha256=text(66), source_ref=text(43),
                                              first_as_of=text(22), last_as_of=text(22),
                                              latest_valued=points[-1], last_valued=points),
        aggregate_id=text(41), aggregate_type=text(15), artifact_id=text(48), artifact_version=text(8),
        authority_refs=obj(185), avg_slippage_bps=text(3), avg_slippage_bps_at=text(22),
        avg_slippage_bps_binding_id=text(37), avg_slippage_bps_event_id=text(38), binding_id=text(37),
        broker_status=text(16), capital_pool_id=text(41), causal_parent_id=text(38), collected_at=text(22),
        connectivity_status=text(11), correlation_envelope=obj(528), deployment_plan_id=text(44),
        deployment_stage=text(7), drawdown=text(20), drawdown_at=text(22), drawdown_binding_id=text(37),
        drawdown_event_id=text(38), environment=text(7), event_delivery_lag_ms=text(6), executed_trade_count=0,
        execution_mode=text(7), fill_rate=text(3), fill_rate_at=text(22), fill_rate_binding_id=text(37),
        fill_rate_details=obj(635) if later else obj(924), health_summary=obj(98), id=text(13),
        initial_cash=text(8), instrument_counterfactuals_elided=obj(167),
        instrument_counterfactuals=[obj(466)] if later else [obj(461)], journey_id=text(41),
        last_event_at=text(22), last_event_id=text(38), last_event_type=text(11) if later else text(24),
        last_fill=obj(168), last_heartbeat_at=text(22), last_heartbeat_event_id=text(38),
        last_lifecycle_identity=obj(2261), ledger_book=obj(838) if later else obj(883),
        ledger_cash=text(13) if later else text(18), ledger_cash_as_of=text(22), ledger_cash_fill_count=0,
        ledger_fill_count=0, loop_run_id=text(69), order_execution_observations_elided=obj(244),
        order_execution_observations=[obj(311)] if later else [obj(310)],
        paper_account_lineage_binding_ids=[text(37)]*3, persona_capital_binding_id=text(40), plan_id=text(44),
        pnl=text(18), pnl_at=text(22), pnl_binding_id=text(37), pnl_event_id=text(38),
        pnl_period_start_at=text(22), pool_observations_elided=obj(167), pool_risk_snapshot_retained_days=10,
        pool_risk_snapshots_elided=obj(224), pool_risk_snapshots=[obj(1757)] if later else [obj(1773)],
        position_count=0, projection_diagnostics=obj(424), projection_source=text(18),
        projection_updated_at=text(22), queue_lag_ms=text(3),
        recent_lifecycle_event_ids=[text(38)]*38 if later else [text(38)]*34, run_id=text(66),
        runtime_binding_id=text(37), runtime_id=text(13), runtime_package=text(25), sequence_no=0,
        signal_id=text(38), source_mode=text(6), state=text(8), tenant_id=text(12), total_trades=0,
        trace_id=text(38), window=text(8),
    )
    if later:
        telemetry["positions_source"] = text(13)
    returned_refs = [(53, 374)] + [(109, 162)] * (3 if later else 4)
    if not later:
        returned_refs = [(66, 451), (52, 405), (71, 431)] + returned_refs
    refs = [dict(kind="meeting_case_item", checksum=text(66, str(int(i < 3 and not later))),
                 meeting_id=text(22), case_file_id=text(35), artifact_id=text(width, str(i)), excerpt=text(length))
            for i, (width, length) in enumerate(returned_refs)]
    tickets = [
        ("returned", 15, 876, 67, 436), ("open", 15, 804, 67, 15),
        ("submitted", 561, 489, 67, 402), ("submitted", 220, 559, 64, 406),
    ] if later else [
        ("open", 207, 761, 116, 207), ("returned", 15, 674, 93, 444), ("submitted", 394, 417, 64, 402),
    ]
    actions = dict(status=text(9), runnable=[], verified_results=[], cursors=obj(44), page_size=4,
                   pending_pages=obj(46), unavailable=[obj(785 if later else 203)], chair_review_readback=obj(82))

    def item(kind, group, index, width, owner, source, excerpt, fields):
        return dict(item_id=text(width, group + str(index)), group=group, kind=kind, source_owner=text(owner),
                    source_id=source, excerpt=text(excerpt), retrieval_score=None, retrieval_mode=text(12),
                    subject_fields=fields)

    facts = [item("strategy_pool", "facts", 0, 53, 9, text(33), 374, obj(264)),
             item("member_virtual_book", "facts", 1, 71, 11, mid, 451, obj(85))]
    for i, (state, deliverable, criterion, review, excerpt) in enumerate(tickets):
        tid = text(44, str(i))
        result = state == "submitted"
        fields = dict(ticket_id=tid, revision=1, state=state, review_status=state, accepted=False,
                      owner=text(30), assignee=text(30), assignee_kind="persona", accountable_persona_id=text(30),
                      meeting_id=text(22), meeting_type=text(6), subject_ref=text(38 if review == 64 else 35),
                      acceptance_criterion=text(criterion), next_review=text(review), reviewer_id=text(18),
                      human_input=False)
        sources = []
        if state == "open":
            fields.update(missing_sources=[obj(152)], source_unavailable=text(37))
        if state == "returned":
            fields.update(review_decision=dict(decision="return", reason=text(515 if later else 1257),
                                               review_source=text(22), reviewed_by=text(18), reviewed_at=text(22),
                                               submission_revision=1),
                          prior_submission=dict(status=text(21), revision=1,
                                                evidence_refs=[note(2278 if later else 2336)]),
                          reviewer_sources=obj(361))
            if later:
                fields.update(missing_sources=[obj(427)], source_unavailable=text(23))
            sources = refs
        if result:
            sources = [note((2560 if i == 2 else 2184) if later else 3919)]
        actions["verified_results" if result else "runnable"].append(
            dict(fields, action_id=tid, due_at=None, deliverable=text(deliverable), evidence_refs=sources))
        if result:
            fields["awaiting_chair_review"] = True
        fact = item("meeting_action_result" if result else "meeting_action_ticket",
                    "facts", len(facts), 72, 14, tid, excerpt, fields)
        fact["evidence_refs"] = [source_identity(ref) for ref in sources]
        facts.append(fact)
    for i in range(len(facts), 11):
        facts.append(item("lesson_candidate_status", "facts", i, 68, 8, text(38), 166, obj(360)))
    history = [item("removed_member", "similar_history", i, 109, 9, text(78), 162, {}) for i in range(6 if later else 5)]
    widths = ([(40, 5, 42, 54), (202, 6, 146, 39), (273, 6, 211, 39), (650, 3, 93, 41),
               (533, 6, 244, 39), (601, 6, 92, 41), (558, 6, 80, 41), (99, 6, 101, 39)] if later else
              [(599, 3, 89, 41), (98, 3, 100, 40), (618, 6, 79, 43), (404, 6, 86, 40),
               (618, 6, 79, 43), (498, 6, 243, 40), (106, 6, 109, 40), (680, 6, 79, 43)])
    evidence = []
    for i, (excerpt, score, citations, page) in enumerate(widths):
        row = item("search_excerpt", "evidence", i, 62, 8, text(38, str(i)), excerpt, obj(73 if later else 76))
        row.update(retrieval_score=text(score), retrieval_mode=text(8), citations=[text(citations - 2)],
                   evidence_bundle_id=text(43), page_ref=text(page))
        evidence.append(row)
    groups = {name: dict(status="ok" if items else "empty", items=items, truncated=False, unavailable=[])
              for name, items in dict(facts=facts, similar_history=history, lessons=[], evidence=evidence).items()}
    groups["evidence"]["question"] = text(232 if later else 238)
    case = dict(case_file_id=text(35), digest=text(66), schema_version=text(23), composed_at=text(27),
                subject=obj(275), caller=obj(68), lesson_query=obj(136), budgets=obj(109), groups=groups,
                execution_may_read=False)
    observe = dict(persona_id=text(30), tenant_id=text(12), harness=obj(1583 if later else 1580), harness_version=1,
                   books={mid: book}, observations=observations, telemetry_refs=[text(67)], incident_refs=[text(39)],
                   human_feedback_refs=[], unavailable=[], human_feedback=obj(199), persona_capital_binding_id=text(40),
                   telemetry=[telemetry], incidents=obj(22), pool=pool, pool_health=obj(551), cycle_subject=obj(338),
                   retrieved_memory=obj(688), meeting_actions=actions, lesson_endorsement_waiting=obj(1611 if later else 1817),
                   tool_capability_requests=[obj(667)] if later else [obj(676), obj(652), obj(667)], research_child_agent_id=text(45),
                   regime=obj(204), pending_lesson_candidates=1, pool_exposures=obj(1226 if later else 1330))
    return {"persona_id": text(30)}, observe, case


@pytest.mark.parametrize("day,raw,case_size", [(11, 116028, 32592), (14, 116243, 32434)])
@pytest.mark.parametrize("revision", [False, True])
def test_neutral_turn_decision_view_and_floor(day, raw, case_size, revision):
    c = regime_consumer
    persona, obs, case = _neutral_turn(day)
    assert len(c._render_case_file_prompt(persona, obs, case).encode()) == raw
    assert c._prompt_json_bytes(case) == case_size
    draft = c.CaseFileTurnOutput(proposals=[CaseFileProposal(
        kind="no_action", reason="Wait for evidence", evidence_refs=[],
        case_file_item_ids=[case["groups"]["facts"]["items"][0]["item_id"]])])
    proposal = copy.deepcopy(case)
    extra = dict(item_id="evidence:revision:1", kind="search_excerpt", source_owner="research",
                 source_id="s"*36, checksum="a"*64, excerpt="界"*200)
    proposal["groups"]["evidence"]["items"].append(extra)
    before = copy.deepcopy((obs, case, proposal))

    def build(persona):
        if revision:
            return c.build_proposal_case_prompt(persona, obs, case, draft, {0: proposal})
        return c.build_case_file_prompt(persona, obs, case)

    prompt = build(persona)
    assert len(prompt.encode()) <= 65536
    assert (obs, case, proposal) == before
    view = json.loads(prompt.split("Observe:\n")[1].split("\nCaseFile")[0])
    mid, book = next(iter(obs["books"].items()))
    summary = view["books"][mid]
    member = obs["pool"]["members"][0]
    assert summary["symbol"] == book["underlyings"][0]["symbol"]
    for k in ("member_id", "artifact_id", "total_return", "max_drawdown", "sharpe_ratio",
              "observation_count", "as_of", "checksum"):
        assert summary[k] == book[k]
    for k in ("removed_at", "removal_reason", "stage"):
        assert summary[k] == member[k]
    assert not {"fills", "dates", "returns", "return_series", "underlyings", "net_of_costs"} & summary.keys()
    telemetry = view["telemetry"][0]
    assert telemetry["member_virtual_books"] == []
    assert "pool_risk_snapshots" not in telemetry
    assert view["telemetry_omitted_fields"].count("pool_risk_snapshots") == 1
    assert view["pool_health"] == obs["pool_health"]
    assert telemetry["pool_observations"] == {"observe_ref": "Observe.observations[-1:]"}
    assert view["observations"][-1:] == obs["telemetry"][0]["pool_observations"]
    for key in ("drawdown", "drawdown_at", "positions", "ledger_book", "last_fill", "fill_rate_details",
                "instrument_counterfactuals"):
        assert telemetry[key] == obs["telemetry"][0][key]
    assert telemetry["quarter_equity_observations_elided"]["latest_valued"] == (
        obs["telemetry"][0]["quarter_equity_observations_elided"]["latest_valued"])
    for row, original in zip(view["meeting_actions"]["runnable"], obs["meeting_actions"]["runnable"]):
        assert row["acceptance_criterion"] == original["acceptance_criterion"]
        assert row.get("review_decision") == original.get("review_decision")
    cycle = json.loads(prompt.split("\nRevision:")[0].rsplit("\n", 1)[1])
    assert c.case_file_item_ids(cycle) == c.case_file_item_ids(case)
    if revision:
        for row, original in zip(view["meeting_actions"]["runnable"], obs["meeting_actions"]["runnable"], strict=True):
            assert [r["excerpt"] for r in row["evidence_refs"]] == [r["excerpt"] for r in original["evidence_refs"]]
            assert "source_excerpts_omitted" not in row
        revised = json.loads(prompt.split("ProposalCaseFiles: ")[1])["0"]
        assert c.case_file_item_ids(revised) == c.case_file_item_ids(proposal)
        sent = revised["groups"]["evidence"]["items"][-1]
        assert sent.get("excerpt_truncated") or sent.get("excerpt_omitted")
        assert extra["excerpt"].startswith(sent["excerpt"])
        for key in ("item_id", "kind", "source_owner", "source_id", "checksum"):
            assert sent[key] == extra[key]
        c.check_case_file_citations(draft, proposal)
    else:
        assert cycle["groups"]["evidence"] == case["groups"]["evidence"]


@pytest.mark.parametrize("revision", [False, True])
@pytest.mark.parametrize("stage", ["removed", "active"])
def test_decision_floor_history_growth_and_unknown_telemetry(monkeypatch, revision, stage):
    from integrations.openclaw.persona_ooda_runtime import _digest
    c = regime_consumer
    persona, obs, case = _neutral_turn(11)
    obs["pool"]["members"][0]["stage"] = stage
    mid, book = next(iter(obs["books"].items()))
    row = obs["telemetry"][0]
    row["future_owner_key"] = "unreviewed"*1000
    row["ledger_book"]["source_ref"] = book["source_ref"]
    row["positions"] = [{"symbol": "A", "quantity": 10, "source_ref": ["a", "b", "c"]}]
    draft = c.CaseFileTurnOutput(proposals=[CaseFileProposal(
        kind="no_action", reason="Wait", evidence_refs=[], none_applicable_reason="No evidence")])
    original_fit = c._fit_prompt_within_budget
    details = {}

    def measure(*args, **kwargs):
        # Run the same builder to its final tier, irrespective of early fits.
        return original_fit(*args, budget=0, failure_details=details)

    monkeypatch.setattr(c, "_fit_prompt_within_budget", measure)
    floors = []
    for sessions in (23, 253):
        if sessions > 23:
            for owner in (book, row["member_virtual_books"][0]):
                for obj in (owner, owner["net_of_costs"], *owner["underlyings"]):
                    for key in ("dates", "returns", "return_series", "fills", "source_ref"):
                        if key in obj:
                            obj[key] = obj[key] + obj[key][-1:] * 230
            row["ledger_book"]["source_ref"] = book["source_ref"]
        prompt = (c.build_proposal_case_prompt(persona, obs, case, draft, {0: case})
                  if revision else c.build_case_file_prompt(persona, obs, case))
        floors.append(details["turn_input_floor_bytes"])
        assert sum(details["turn_input_floor_parts_bytes"].values()) == floors[-1]
        assert details["turn_input_floor_stage"] == ("revision" if revision else "initial")
        assert c._prompt_json_bytes(details) < 1024
        assert prompt.count("future_owner_key") == 1 and "unreviewed" not in prompt
        view = json.loads(prompt.split("Observe:\n")[1].split("\nCaseFile")[0])
        t = view["telemetry"][0]
        assert t["positions"] == row["positions"]
        assert set(view["telemetry_omitted_fields"]) == row.keys() - t.keys()
        for key in ("correlation_envelope", "projection_diagnostics", "paper_account_lineage_binding_ids",
                    "last_lifecycle_identity", "recent_lifecycle_event_ids"):
            assert key not in t
        refs = book["source_ref"]
        expected = {"count": len(refs), "sha256": _digest(refs), "last": refs[-1]}
        assert t["ledger_book"]["source_ref"] == expected
        if stage == "active":
            current = view["books"][mid]
            assert current["source_ref"] == expected
            assert current["fills"] == book["fills"][-5:]
            assert "source_ref" not in current["fills_elided"]
            assert "source_ref" not in current["net_of_costs"]["returns_elided"]
            assert t["member_virtual_books"]
    assert abs(floors[1] - floors[0]) < 256


def test_search_preview_only_cuts_evidence_text_and_marks_omission():
    item = dict(item_id="e1", kind="search_excerpt", source_id="search", source_owner="owner",
                excerpt="界"*80, checksum="original", citations=["citation"])
    other = dict(item, kind="research_note")
    case = {"groups": {"facts": {"items": [item]}, "evidence": {"items": [item, other]}}}
    sent = regime_consumer._bound_search_excerpts(case, 0)["groups"]
    assert sent["facts"]["items"] == [item]
    assert sent["evidence"]["items"] == [dict(item, excerpt="", excerpt_omitted=True), other]
    assert item["excerpt"] == "界"*80


def test_decision_view_requires_explicit_unambiguous_removal_and_lists_every_omission_once():
    c = regime_consumer
    members = [{"artifact_ref": "same", "stage": "removed"}, "same"]
    books = {key: {"member_id": key, "fills": [1]} for key in ("same", "absent")}
    unknown = {f"future_{i}": "private" for i in range(70)}
    obs = {"pool": {"members": members}, "books": books, "telemetry": [unknown, unknown]}
    projected = c._decision_observe(obs, c._removed_members(obs))
    assert projected["books"] == books
    assert projected["telemetry"] == [{}, {}]
    assert projected["telemetry_omitted_fields"] == sorted(unknown)


# Field widths of the 2026-12-23 10:00Z turn that failed the budget (the Dec 14 shape plus what
# differs on the 23rd). Neutral text only.
def _neutral_turn_1223():
    persona, obs, case = _neutral_turn(14)
    j = regime_consumer._prompt_json_bytes

    def sized(value, key, size):
        value[key] = ""
        value[key] = "x" * (size - j(value))
        return value

    def text(size, prefix=""):
        return prefix.ljust(size - 2, "x")

    def experience(i, size):
        row = dict(
            canonical_ref=text(56, f"persona_memory:{i}"), memory_id=text(41, str(i)), source_event_id=text(41),
            written_at=text(20), hypothesis_class=text(29), tool_id=text(27), tool_version=text(5),
            profile_revision=text(36), applicable_data={"market": text(2)},
            observation_window=dict(end_at=text(27), start_at=text(27), cycle_ids=[text(77)]),
            work_count=9, success_count=5, failure_count=4, retry_count=0,
            cost_summary=dict(units=[text(7)], sources=[text(7)], metered_cost_attempts=0, unknown_cost_attempts=9,
                              zero_with_source_attempts=0, owner_metered_totals_by_currency={}),
            latency_summary=dict(max_ms=9000, min_ms=100, p95_ms=8000, mean_ms=1200.5, median_ms=900.5,
                                 measured_attempts=9),
            replay_distribution=dict(pending=0, diverged=0, verified=0, unavailable=9),
            quality_distribution={"fail": 0, "pass": 5, "incomplete": 4, "missing_dimensions": {}},
            confounders=[dict(kind=text(20), detail=text(39))] * 2, outcome=text(6), recommendation=text(19),
            source_refs=[text(102, str(n)) for n in range(5)], reread_capability_snapshot_required=True,
            drift_reasons=[text(31)], guidance_prompt=text(190))
        return sized(row, "summary", size)

    obs["tool_experiences"] = [experience(0, 2767), experience(1, 2976)]
    obs["lesson_endorsement_waiting"] = sized(dict(
        source_packet_id=text(77), pending_count=5, human_endorsement_required_count=5, non_human_pending_count=0,
        candidate_ids=[text(36, str(i)) for i in range(5)],
        candidates=[dict(lesson_candidate_id=text(36, str(i)), status=text(7), reason=text(26)) for i in range(5)],
        source_recorded_at=text(20), human_endorsement_candidate_ids=[text(36, str(i)) for i in range(5)],
        identical_to_previous=True), "next_action", 1611)

    runnable, verified = (obs["meeting_actions"][k] for k in ("runnable", "verified_results"))
    opened = copy.deepcopy(runnable[1])
    opened.update(ticket_id=text(44, "4"), action_id=text(44, "4"), deliverable=text(409))
    runnable.append(opened)
    verified[0].update(state="accepted", review_status="accepted", accepted=True, awaiting_chair_review=False,
                       deliverable=text(559), review_decision=dict(decision="accept", reason=text(760)))
    verified[0]["evidence_refs"][0]["excerpt"] = text(2555)
    verified[1]["evidence_refs"][0]["excerpt"] = text(2163)

    groups = case["groups"]
    facts = groups["facts"]["items"]
    ticket = copy.deepcopy(facts[3])
    ticket.update(item_id=text(72, "facts-ticket-4"), source_id=opened["ticket_id"], excerpt=text(400))
    facts.insert(4, ticket)
    facts[5]["excerpt"], facts[6]["excerpt"] = text(400), text(402)
    fields = facts[5]["subject_fields"]
    fields.update({k: verified[0][k] for k in fields if k in verified[0]})
    history = groups["similar_history"]["items"][0]
    groups["similar_history"]["items"] = [
        dict(history, item_id=text(109, f"history{i}"), excerpt=text(150)) for i in range(8)]
    for row, excerpt, size in zip(groups["evidence"]["items"], (682, 38, 692, 531, 125, 728, 414, 97),
                                  (1262, 591, 1274, 1274, 756, 1329, 1028, 697)):
        row.update(excerpt=text(excerpt + 2), citations=[])
        row["citations"] = [text(max(2, size - j(row) - 2))]

    # Compact widths of the other decision inputs on the 23rd.
    telemetry = obs["telemetry"][0]
    for owner, key, less in ((telemetry, "ledger_book", 838), (obs, "harness", 72), (obs, "pool_health", 63),
                             (obs, "pool_exposures", 80), (obs["pool"]["members"][0], "removal_reason", 0),
                             (obs["pool"], "decision", 162)):
        if less:
            owner[key] = dict(data=text(j(owner[key]) - less - 10))
    obs["observations"][0] = dict(data=text(j(obs["observations"][0]) - 212))
    return persona, obs, case


def _prompt_parts(prompt):
    head, rest = prompt.split("\nObserve:\n", 1)
    observe, _ = json.JSONDecoder().raw_decode(rest)
    tail = rest.split("\nCaseFile", 1)[1]
    cycle, _ = json.JSONDecoder().raw_decode(tail[tail.index("\n{") + 1:])
    return head, observe, cycle


def _advisory_entry(c, revision):
    persona, obs, case = _neutral_turn_1223()
    draft = c.CaseFileTurnOutput(proposals=[CaseFileProposal(
        kind="no_action", reason="Wait for evidence", evidence_refs=[],
        case_file_item_ids=[case["groups"]["facts"]["items"][0]["item_id"]])])
    proposal = copy.deepcopy(case)
    proposal["groups"]["evidence"]["items"].append(dict(
        item_id="evidence:revision:1", kind="search_excerpt", source_owner="research", source_id="s" * 36,
        checksum="a" * 64, excerpt="界" * 200))

    def build(**kwargs):
        args = (draft, {0: proposal}) if revision else ()
        return c._build_budgeted_case_prompt(persona, obs, case, *args, **kwargs)

    return persona, obs, case, build


@pytest.mark.parametrize("remaining,visible", [(0, 0), (225, 1), (365, 1), (690, 3)])
def test_runnable_partial_previews_keep_snapshot_identity_and_segment_position(remaining, visible):
    c = regime_consumer
    persona = {"persona_id": "p"}
    case = {"groups": {}}
    note = dict(kind="research_note", artifact_id="n", checksum="c", excerpt="筆" * 800,
                excerpt_truncated=True, excerpt_offset_bytes=60, excerpt_kept_bytes=2400,
                excerpt_original_bytes=3000, continuation_hint=dict(kind="research_note", ticket_id="t",
                artifact_id="n", checksum="c", next_offset_bytes=2460, remaining_bytes=540))
    refs = [dict(kind="meeting_case_item", meeting_id="m", case_file_id="cf", checksum="d" * 64,
                 artifact_id=f"facts:{i}", excerpt="證據" * 200) for i in range(3)]
    row = dict(ticket_id="t", revision=5, evidence_refs=[note, *refs])
    obs = {"meeting_actions": {"runnable": [row], "verified_results": []}}
    original = copy.deepcopy(obs)
    floor = c._bound_action_source_excerpts(c._compact_action_snapshot_fields(obs), 0)
    size = len(c._render_case_file_prompt(persona, floor, case, projected=True).encode())
    persona["mandate"] = "x" * (65536 - size - remaining + 2)
    prompt = c.build_case_file_prompt(persona, obs, case)
    assert len(prompt.encode()) <= 65536 and obs == original
    assert "Expand snapshot via this ticket's source_snapshots" in prompt
    _, sent, _ = _prompt_parts(prompt)
    ticket, = sent["meeting_actions"]["runnable"]
    assert ticket["source_excerpts_omitted"] is True and ticket["revision"] == 5
    segment, *meetings = ticket["evidence_refs"]
    assert "excerpt" not in segment and segment["excerpt_kept_bytes"] == 0
    assert segment["continuation_hint"] == dict(note["continuation_hint"], next_offset_bytes=60, remaining_bytes=2940)
    assert len(meetings) == 3
    assert sum("excerpt" in ref for ref in meetings) == visible
    for ref, source in zip(meetings, refs):
        assert ref["artifact_id"] == source["artifact_id"]
        assert ticket["source_snapshots"][ref["snapshot"]] == {
            k: source[k] for k in ("kind", "meeting_id", "case_file_id", "checksum")}
        assert "continuation_hint" not in ref
        if "excerpt" in ref:
            assert ref["excerpt_truncated"] and ref["excerpt_original_bytes"] == 1200
            assert len(ref["excerpt"]) >= 20 and source["excerpt"].startswith(ref["excerpt"])
            assert ref["excerpt_kept_bytes"] == len(ref["excerpt"].encode())


def _review_material_turn(widths, revision):
    """Neutral UTF-8 widths from the Dec 30 brief, never a hosted decision replay."""
    from services.consultation.meeting_outputs import source_identity

    c = regime_consumer
    persona, obs, case = _neutral_turn_1223()
    rows = obs["meeting_actions"]["runnable"]
    del rows[len(widths):]
    facts = case["groups"]["facts"]["items"]
    del facts[2 + len(rows):5]
    for ticket, (row, sizes) in enumerate(zip(rows, widths)):
        refs = []
        for i, size in enumerate(sizes):
            version, index = divmod(i, 4)
            label = f"{ticket}/{version}/{index} "
            text = label + "證" * ((size - len(label)) // 3)
            refs.append(dict(kind="meeting_case_item", artifact_id=f"facts:{index}",
                             checksum=str(version) * 64, meeting_id=f"meeting-{version}",
                             case_file_id=f"cf-{version}", excerpt=text + "." * (size - len(text.encode()))))
        row["evidence_refs"] = refs
        facts[2 + ticket]["evidence_refs"] = [source_identity(ref) for ref in refs]
    draft = c.CaseFileTurnOutput(proposals=[CaseFileProposal.model_validate(OUTPUT["proposals"][0])])
    proposal = {"groups": {"evidence": {"items": [dict(item_id="extra", kind="search_excerpt",
                                                       excerpt="搜" * 1300, checksum="z" * 64)]}}}
    args = (draft, {0: proposal}) if revision else ()
    # Match the reconstructed 64,730 / 65,211 byte pressure with zero search on the pre-fix renderer.
    padding = (1589, 432) if len(widths) == 1 else (2127, 1077)
    persona["mandate"] = "x" * (padding[revision] + 2)
    return persona, obs, case, args


# Dec 28–30: fixed mandate padding calibrated on 8eb0120e91 without previews
# or advisory sections. Never recalibrate against the renderer under test.
_P3B_PRESSURE = [
    (1896, (3219, 2314), (1193, 211)),
    (1871, (3511, 2324), (1463, 203)),
    (1877, (3689, 2324), (1643, 203)),
]


def _experience_pressure_turn(pressure, revision):
    from services.persona.tool_experience import _EXPERIENCE_PROMPT_TIP

    widths = [[375, 402, 402, 340, 148, 148, 148], [340, 148], [370]]
    persona, obs, case, args = _review_material_turn(widths, revision)
    padding, sizes, source_sizes = pressure
    persona["mandate"] = "M" * padding

    def size(data):
        return len(regime_consumer._compact_json(data).encode())

    for i, exp in enumerate(obs["tool_experiences"]):
        memory = f"pmem-{i}" + "a" * 35
        refs = [f"work:{i}-{j}-" + "q" * 85 for j in range(source_sizes[i] // 105)]
        refs.append(f"receipt:{i}-")
        refs[-1] += "r" * (source_sizes[i] - size(refs))
        assert size(refs) == source_sizes[i]
        exp.update(memory_id=memory, canonical_ref="persona_memory:" + memory,
                   source_event_id=f"event-{i}" + "b" * 34, source_refs=refs,
                   tool_id=f"research-{i}".ljust(25, "t"), outcome="confounded",
                   drift_reasons=["capability_snapshot_unavailable"],
                   guidance_prompt=_EXPERIENCE_PROMPT_TIP,
                   confounders=[dict(kind="provider_outage", detail="Shared upstream timeout across tools."),
                                dict(kind="market_disruption", detail="Missing quotes in both comparisons.")],
                   summary="同一資料源逾時，無法比較工具品質。 ")
        exp["summary"] += "s" * (sizes[i] - size(exp))
        assert size(exp) == sizes[i]
    return persona, obs, case, args


def _vary_experience_pressure_inputs(persona, obs, case, *, mandate_bytes=1972):
    # Same Dec 30 floor with distinct source IDs, excerpts, bundles and
    # observations. Only the owner packet, query and policy are shared.
    persona["mandate"] = "M" * mandate_bytes
    for group in case["groups"].values():
        for i, row in enumerate(group["items"]):
            if row["kind"] in ("removed_member", "search_excerpt", "lesson_candidate_status"):
                row["source_id"] = str(i) + row["source_id"][1:]
                row["excerpt"] = str(i) + row["excerpt"][1:]
                if row["kind"] == "search_excerpt":
                    row["evidence_bundle_id"] = str(i) + row["evidence_bundle_id"][1:]
                if row["kind"] == "lesson_candidate_status":
                    row["subject_fields"] = dict(
                        lesson_candidate_id=row["source_id"], status="draft", reason="human_endorsement_required",
                        human_endorsement_required=True, next_owner_route="operator_trade_journal_review",
                        source_packet_id="x" * 75, source_recorded_at="x" * 18)
            row["item_id"] = f"{row['group']}:{row['kind']}:{row['source_id']}"
    obs["observations"] = [
        dict(date=f"2026-12-{i+1:02d}", source_ref="pool_risk_snapshot:" + "x" * 45 + f":2026-12-{i+1:02d}:" + "a" * 12,
             gross_notional=0.0, gross_limit=1.0, drawdown=i / 1000, drawdown_limit=0.2) for i in range(19)]
    obs["telemetry"][0]["pool_observations"] = obs["observations"][-1:]


def _expand_case_fields(case, actions=None):
    result = copy.deepcopy(case)
    for group in result["groups"].values():
        shared = group.pop("shared_by_kind", {})
        for item in group["items"]:
            fields = dict(shared.get(item.get("kind"), {}))
            if isinstance(fields.get("source_id"), dict):
                prefix = fields["source_id"]["item_id_without_prefix"]
                assert item["item_id"].startswith(prefix)
                fields["source_id"] = item["item_id"][len(prefix):]
            if "subject_fields" in fields and "subject_fields" in item:
                assert not (fields["subject_fields"].keys() & item["subject_fields"].keys())
                item["subject_fields"].update(fields.pop("subject_fields"))
            assert not (fields.keys() & item.keys())
            item.update(fields)
            for lane in ("runnable", "verified_results"):
                for idx, row in enumerate((actions or {}).get(lane, [])):
                    for key in ("subject_fields", "evidence_refs"):
                        value = item.get(key)
                        if isinstance(value, dict) and "observe_ref" in value:
                            value["observe_ref"] = value["observe_ref"].replace(
                                f".{lane}[{idx}]", f".{lane}[ticket_id={row['ticket_id']}]")
    return result


def _expand_observations(sent):
    cols = sent.pop("observation_columns")
    common = sent.pop("observation_constants", {})
    assert not set(cols).intersection(common)
    sent["observations"] = [dict(zip(cols, values, strict=True), **common) for values in sent["observations"]]


@pytest.mark.parametrize("revision", [False, True])
@pytest.mark.parametrize("pressure,varied", [
    *[(p, False) for p in _P3B_PRESSURE], (_P3B_PRESSURE[-1], True),
], ids=["Dec28", "Dec29", "Dec30", "Dec30-distinct"])
def test_p3b_pressure_preserves_complete_experience_and_meeting_material(pressure, varied, revision):
    from services.persona.tool_experience import evaluate_tool_experience_decisions

    c = regime_consumer
    persona, obs, case, args = _experience_pressure_turn(pressure, revision)
    if varied:
        _vary_experience_pressure_inputs(persona, obs, case)
    before = copy.deepcopy((persona, obs, case, args))
    cuts = {}
    prompt = c._build_budgeted_case_prompt(persona, obs, case, *args, advisory_cuts=cuts)
    assert len(prompt.encode()) <= 65536
    assert (persona, obs, case, args) == before
    _, sent, cycle = _prompt_parts(prompt)
    first, second = obs["tool_experiences"]
    kept = 2 if pressure == _P3B_PRESSURE[0] and not revision else 1
    assert sent["tool_experiences"] == obs["tool_experiences"][:kept]
    if kept == 1:
        assert cuts == {"tool_experiences": dict(before=sum(pressure[1]) + 3, after=pressure[1][0] + 2, removed=1)}
        assert second["canonical_ref"] not in prompt
    else:
        assert not cuts
    assert "only shown Observe.tool_experiences canonical_ref" in prompt
    assert "if version or grant changed" in prompt
    assert ("ProposalCaseFiles: " in prompt) == revision

    removed = c._removed_members(obs)
    bounded = c._decision_observe(obs, removed)
    expected = c._compact_action_snapshot_fields(c._bound_prior_submission_excerpts(bounded, 0))
    expected = c._bound_action_source_excerpts(expected, 0, keep_meeting=True)
    _expand_observations(sent)
    assert sent == {**expected, "tool_experiences": obs["tool_experiences"][:kept]}
    excerpts = [r["excerpt"] for row in sent["meeting_actions"]["runnable"] for r in row["evidence_refs"]]
    assert len(excerpts) == 10 and sum(len(s.encode()) for s in excerpts) == 2821
    projected = c._project_case_file_for_prompt(c._project_case_history_for_prompt(case, removed=removed), bounded)
    expanded = _expand_case_fields(cycle, sent["meeting_actions"])
    for group in ("facts", "similar_history", "lessons"):
        assert expanded["groups"][group] == projected["groups"][group]
    assert c.case_file_item_ids(cycle) == c.case_file_item_ids(case)

    shown = c._shown_tool_experience_refs(obs, cuts.get("tool_experiences", {}).get("removed", 0))
    assert shown == {row["canonical_ref"] for row in sent["tool_experiences"]}
    proposal = CaseFileProposal(kind="no_action", reason="Recheck provider outage", evidence_refs=[],
                                case_file_item_ids=[first["canonical_ref"]],
                                parameters={"tool_experience_ref": first["canonical_ref"],
                                            "tool_experience_disposition": "adopted"})
    c.check_proposal_citations(proposal, case, shown)
    for ref in (*(row["canonical_ref"] for row in obs["tool_experiences"][kept:]),
                first["memory_id"], first["source_event_id"], *first["source_refs"],
                "persona_memory:other-persona", "persona_memory:expired"):
        with pytest.raises(c.CaseFileCitationError):
            c.check_proposal_citations(proposal.model_copy(update={"case_file_item_ids": [ref]}), case, shown)
    decisions = evaluate_tool_experience_decisions(sent["tool_experiences"], c.CaseFileTurnOutput(proposals=[proposal]))
    assert len(decisions) == kept and not any(d["cited_in_proposals"] for d in decisions[1:])
    decision = decisions[0]
    assert decision["disposition"] == "stale_unverified_ignored"
    assert decision["canonical_ref"] == first["canonical_ref"] and decision["confounder_count"] == 2


def _four_ticket_turn(revision):
    """Neutral Dec 31 pressure. Initial unshared floor 67,160 B, shared with first experience 69,442 B."""
    from services.consultation.meeting_outputs import source_identity

    pressure = (3932, (3454, 2324), (1408, 203))
    persona, obs, case, args = _experience_pressure_turn(pressure, revision)
    _vary_experience_pressure_inputs(persona, obs, case, mandate_bytes=pressure[0])
    rows = obs["meeting_actions"]["runnable"]
    facts = case["groups"]["facts"]["items"]
    extra = copy.deepcopy(rows[-1])
    extra.update(ticket_id="5" * 42, action_id="5" * 42)
    extra["evidence_refs"][0].update(artifact_id="facts:5", excerpt="四" * 156 + "!!")
    rows.append(extra)
    facts.insert(5, copy.deepcopy(facts[4]))
    for row, fact in zip(rows[2:], facts[4:6], strict=True):
        tid = row["ticket_id"]
        fact.update(item_id=f"facts:meeting_action_ticket:{tid}", source_id=tid,
                    subject_fields=dict(fact["subject_fields"], ticket_id=tid),
                    evidence_refs=[source_identity(r) for r in row["evidence_refs"]])
    return persona, obs, case, args


@pytest.mark.parametrize("revision", [False, True])
@pytest.mark.parametrize("experiences", [True, False])
def test_four_ticket_prompt_keeps_all_sources_without_a_visible_experience(revision, experiences):
    c = regime_consumer
    persona, obs, case, args = _four_ticket_turn(revision)
    if not experiences:
        del obs["tool_experiences"]
    before = copy.deepcopy((persona, obs, case, args))
    cuts, details = {}, {}
    prompt = c._build_budgeted_case_prompt(persona, obs, case, *args, advisory_cuts=cuts, failure_details=details)
    assert not details, details
    assert len(prompt.encode()) <= c.TURN_INPUT_BYTES_BUDGET == 65536
    assert (persona, obs, case, args) == before
    _, sent, cycle = _prompt_parts(prompt)
    assert "tool_experiences" not in sent and "Observe.tool_experiences canonical_ref" not in prompt
    if experiences:
        assert cuts["tool_experiences"] == dict(before=5781, after=0, removed=2)
        assert not c._shown_tool_experience_refs(obs, cuts["tool_experiences"]["removed"])
        assert all(exp["canonical_ref"] not in prompt for exp in obs["tool_experiences"])
    else:
        assert "tool_experiences" not in cuts
    if revision:
        assert cuts["tool_capability_requests"]["after"] == 0
        assert cuts["lesson_endorsement_waiting"]["removed"] == 1
        proposal = json.loads(prompt.split("ProposalCaseFiles: ")[1])["0"]
        assert c.case_file_item_ids(proposal) == c.case_file_item_ids(args[1][0])
    else:
        assert not cuts.keys() - {"tool_experiences"}

    removed = c._removed_members(obs)
    bounded = c._decision_observe(obs, removed)
    expected = c._compact_action_snapshot_fields(c._bound_prior_submission_excerpts(bounded, 0))
    expected = c._bound_action_source_excerpts(expected, 0, keep_meeting=True)
    _expand_observations(sent)
    assert [len(row["evidence_refs"]) for row in sent["meeting_actions"]["runnable"]] == [7, 2, 1, 1]
    expected.pop("tool_experiences", None)
    if revision:
        del expected["tool_capability_requests"]
        expected["lesson_endorsement_waiting"] = c._keep_advisory_items(expected["lesson_endorsement_waiting"], 4)
    assert sent == expected
    projected = c._project_case_file_for_prompt(c._project_case_history_for_prompt(case, removed=removed), bounded)
    expanded = _expand_case_fields(cycle, sent["meeting_actions"])
    for item, original in zip(expanded["groups"]["evidence"]["items"],
                              projected["groups"]["evidence"]["items"], strict=True):
        assert original["excerpt"].startswith(item["excerpt"])
        item["excerpt"] = original["excerpt"]
        item.pop("excerpt_truncated", None)
        item.pop("excerpt_omitted", None)
    assert expanded == projected


@pytest.mark.parametrize("revision", [False, True])
def test_four_ticket_refusal_reports_shared_floor(revision):
    c = regime_consumer
    persona, obs, case, args = _four_ticket_turn(revision)
    persona["mandate"] += "x" * 10000
    cuts, details = {}, {}
    prompt = c._build_budgeted_case_prompt(persona, obs, case, *args, advisory_cuts=cuts, failure_details=details)
    floor = details["turn_input_floor_bytes"]
    assert len(prompt.encode()) > floor > 65536 and not cuts
    assert details["turn_input_floor_stage"] == ("revision" if revision else "initial")
    assert sum(details["turn_input_floor_parts_bytes"].values()) == floor
    # Remove exactly the excess from immutable text. The reported minimum must now fit exactly.
    persona["mandate"] = persona["mandate"][:-(floor - 65536)]
    details = {}
    fitted = c._build_budgeted_case_prompt(persona, obs, case, *args, failure_details=details)
    assert not details and len(fitted.encode()) == 65536
    _, sent, cycle = _prompt_parts(fitted)
    assert "observation_columns" in sent and "shared_by_kind" in cycle["groups"]["facts"]
    assert all(row["source_excerpts_omitted"] for row in sent["meeting_actions"]["runnable"])


def test_shared_fields_are_local_lossless_and_never_complete_legacy_rows():
    c = regime_consumer
    rows = [dict(item_id=f"facts:lesson:source:{i}", kind="lesson", source_id=f"source:{i}",
                 excerpt="重" * 120, subject_fields=dict(status="waiting", candidate=i),
                 score=score) for i, score in enumerate((True, 1, 1.0))]
    legacy = [dict(item_id=f"legacy-{i}", kind="old", excerpt="old" * 100) for i in range(2)]
    legacy[0].update(source_id="not-a-suffix", subject_fields={"status": None})
    case = {"groups": {"facts": {"items": [*rows, *legacy, {"case_file_ref": "CaseFile", "item_id": "a"}]}}}
    before = copy.deepcopy(case)
    compact = c._share_case_fields(case, {})
    assert compact != case == before and c._share_case_fields(compact, {}) == compact
    assert c._json_equal(_expand_case_fields(compact), before)
    assert "score" not in compact["groups"]["facts"]["shared_by_kind"]["lesson"]
    mixed = {"observations": [{"date": "one"}, {"other": "two"}]}
    assert c._share_observation_keys(mixed) == mixed
    observations = [{"date": str(i), "source_ref": f"ref:{i}", "drawdown": i / 100} for i in range(20)]
    table = c._share_observation_keys({"observations": observations})
    _expand_observations(table)
    assert table["observations"] == observations


@pytest.mark.parametrize("revision", [False, True])
@pytest.mark.parametrize("widths", [
    [[340, 148, 148]],
    [[375, 402, 402, 340, 148, 148, 148], [340, 148], [370]],
])
def test_runnable_meeting_excerpts_survive_search_and_old_results(widths, revision):
    c = regime_consumer
    persona, obs, case, args = _review_material_turn(widths, revision)
    before = copy.deepcopy((obs, case))
    cuts = {}
    prompt = c._build_budgeted_case_prompt(persona, obs, case, *args, advisory_cuts=cuts)
    assert len(prompt.encode()) <= c.TURN_INPUT_BYTES_BUDGET == 65536
    assert (obs, case) == before
    requests = []

    def capture(url, body, headers, timeout):
        requests.append((url, json.loads(body)["input"]))
        return b'{"status":"cancelled"}'  # Only inspect transport, never supply a decision.

    c.run_persona_ooda_turn(persona["persona_id"], prompt, post=capture, whole_turn_timeout=True,
                            gateway_url="http://fixture.invalid", token="fixture")
    assert requests == [("http://fixture.invalid/v1/responses", prompt)]
    instructions, sent, cycle = _prompt_parts(requests[0][1])
    assert "discovery.recheck" in instructions and "never yield via tool_call" in instructions
    assert "blind check of existing excerpts" in instructions and "Never share private memory" in instructions
    assert sent["retrieved_memory"] == obs["retrieved_memory"]
    assert c.case_file_item_ids(cycle) == c.case_file_item_ids(case)
    for row in sent["meeting_actions"]["verified_results"]:
        assert row["source_excerpts_omitted"] is True
        assert all("excerpt" not in ref for ref in row["evidence_refs"])
    assert any(item.get("excerpt") for item in cycle["groups"]["evidence"]["items"]
               if item["kind"] == "search_excerpt")
    assert ("ProposalCaseFiles: " in prompt) == revision
    for row, original in zip(sent["meeting_actions"]["runnable"], obs["meeting_actions"]["runnable"], strict=True):
        assert "source_excerpts_omitted" not in row
        for key in ("ticket_id", "revision", "assignee", "acceptance_criterion", "review_decision", "reviewer_sources"):
            assert row.get(key) == original.get(key)
        expanded = [{**row["source_snapshots"][ref["snapshot"]],
                     **{k: v for k, v in ref.items() if k != "snapshot"}} if "snapshot" in ref else ref
                    for ref in row["evidence_refs"]]
        assert expanded == original["evidence_refs"]
    if len(widths) == 1:
        assert not cuts and sent["tool_experiences"] == obs["tool_experiences"]
    else:
        assert list(cuts) == ["tool_experiences"] and cuts["tool_experiences"]["removed"] == 1
        assert sent["tool_experiences"] == obs["tool_experiences"][:1]


@pytest.mark.parametrize("revision", [False, True])
def test_advisory_tier_fits_the_dec_23_turn_without_touching_decision_inputs(monkeypatch, revision):
    c = regime_consumer
    _, obs, case, build = _advisory_entry(c, revision)
    before = copy.deepcopy((obs, case))
    sections = c._ADVISORY_OBSERVE_SECTIONS

    # Without the new tier this turn is refused, as hosted 13419c8b7 refused it.
    monkeypatch.setattr(c, "_ADVISORY_OBSERVE_SECTIONS", ())
    details = {}
    assert len(build(failure_details=details).encode()) > c.TURN_INPUT_BYTES_BUDGET
    floor = details["turn_input_floor_bytes"]
    assert floor > c.TURN_INPUT_BYTES_BUDGET
    # The same turn with every existing cut applied, rendered by a fitter given just enough room.
    real_fit = c._fit_prompt_within_budget
    with monkeypatch.context() as m:
        m.setattr(c, "_fit_prompt_within_budget", lambda *a, **k: real_fit(*a, budget=floor, **k))
        _, old_observe, old_case = _prompt_parts(build())

    monkeypatch.setattr(c, "_ADVISORY_OBSERVE_SECTIONS", sections)
    cuts, details = {}, {}
    prompt = build(advisory_cuts=cuts, failure_details=details)
    assert len(prompt.encode()) <= c.TURN_INPUT_BYTES_BUDGET and not details
    assert (obs, case) == before
    _, observe, sent_case = _prompt_parts(prompt)
    _expand_observations(observe)
    sent_case = _expand_case_fields(sent_case, observe["meeting_actions"])
    # The zero-preview floor must still match exactly after removing the restored text.
    stripped = c._bound_action_source_excerpts(observe, 0)
    assert {k: v for k, v in stripped.items() if k not in sections} == (
        {k: v for k, v in old_observe.items() if k not in sections})
    returned = observe["meeting_actions"]["runnable"][0]
    original = obs["meeting_actions"]["runnable"][0]["evidence_refs"]
    restored = [r.get("excerpt") for r in returned["evidence_refs"]]
    assert restored == [r["excerpt"] for r in original]
    assert observe["tool_experiences"] == obs["tool_experiences"][:1 if revision else 2]
    for name in ("facts", "similar_history", "lessons"):
        assert sent_case["groups"][name] == old_case["groups"][name]
    assert [i["item_id"] for i in sent_case["groups"]["evidence"]["items"]] == (
        [i["item_id"] for i in case["groups"]["evidence"]["items"]])

    assert list(cuts) == (["tool_experiences"] if revision else [])
    for name, cut in cuts.items():
        assert set(cut) == {"before", "after", "removed"}
        assert cut["before"] == len(c._compact_json(old_observe[name]).encode()) > cut["after"]
        assert cut["after"] == (len(c._compact_json(observe[name]).encode()) if name in observe else 0)
        kept = c._advisory_items(observe.get(name))
        assert kept == c._advisory_items(old_observe[name])[:len(kept)]
        assert cut["removed"] == len(c._advisory_items(old_observe[name])) - len(kept)
    # Declared order: a later section is only touched once every earlier one is gone.
    assert all(cut["after"] == 0 for cut in list(cuts.values())[:-1])


def test_advisory_tier_shortens_in_declared_order_then_fails_on_the_floor_without_them():
    c = regime_consumer
    _, obs, _, _ = _advisory_entry(c, False)
    steps = [{name: len(c._advisory_items(step[name])) for name in c._ADVISORY_OBSERVE_SECTIONS if name in step}
             for step in c._shortened_advisory(obs)]
    te, tcr, lew = c._ADVISORY_OBSERVE_SECTIONS
    assert steps == ([{te: 1, tcr: 1, lew: 5}, {tcr: 1, lew: 5}, {lew: 5}]
                     + [{lew: n} for n in (4, 3, 2, 1)] + [{}])
    short = list(c._shortened_advisory(obs))[3][lew]
    assert short["truncated"] is True and short["pending_count"] == 5
    assert short["candidate_ids"] == [row["lesson_candidate_id"] for row in short["candidates"]]

    persona, obs, case, _ = _advisory_entry(c, False)
    # Even after sharing every duplicate the first complete experience cannot fit.
    obs["tool_experiences"][0]["source_refs"].append("work:" + "x" * 9000)
    bare = {k: v for k, v in obs.items() if k not in c._ADVISORY_OBSERVE_SECTIONS}
    removed = c._removed_members(obs)
    bounded = c._decision_observe(obs, removed)
    projected = c._project_case_file_for_prompt(c._project_case_history_for_prompt(case, removed=removed), bounded)
    floors = {}
    for label, source in (("full", bounded), ("bare", c._decision_observe(bare, removed))):
        details = {}
        c._fit_prompt_within_budget(persona, source, projected, None, {}, failure_details=details, budget=0)
        floors[label] = details["turn_input_floor_bytes"]
    assert floors["full"] == floors["bare"]  # the failure record reports the floor without advisory sections

    cuts, details = {}, {}
    prompt = c._fit_prompt_within_budget(persona, bounded, projected, None, {}, advisory_cuts=cuts,
                                         failure_details=details, budget=floors["bare"])
    assert len(prompt.encode()) <= floors["bare"] and not details
    assert [cut["after"] for cut in cuts.values()] == [0, 0, 0]
    cuts = {}
    c._fit_prompt_within_budget(persona, bounded, projected, None, {}, advisory_cuts=cuts,
                                failure_details=details, budget=floors["bare"] - 1)
    assert not cuts and details["turn_input_floor_bytes"] == floors["bare"]
    # Two turns of one cycle that both cut all three sections stay within the record budget.
    worst = {name: {"before": 6144, "after": 6143, "removed": 20} for name in c._ADVISORY_OBSERVE_SECTIONS}
    record = {"advisory_cuts": worst, "revision_advisory_cuts": worst}
    assert len(json.dumps(record).encode()) < 512


@pytest.mark.parametrize("revision", [False, True])
@pytest.mark.parametrize("day", [11, 14])
def test_advisory_tier_leaves_fitting_prompts_byte_identical(monkeypatch, day, revision):
    c = regime_consumer
    persona, obs, case = _neutral_turn(day)
    draft = c.CaseFileTurnOutput(proposals=[CaseFileProposal(
        kind="no_action", reason="Wait", evidence_refs=[], none_applicable_reason="No evidence")])

    def build(**kwargs):
        args = (draft, {0: case}) if revision else ()
        return c._build_budgeted_case_prompt(persona, obs, case, *args, **kwargs)

    cuts = {}
    prompt = build(advisory_cuts=cuts)
    assert len(prompt.encode()) <= c.TURN_INPUT_BYTES_BUDGET and not cuts
    monkeypatch.setattr(c, "_ADVISORY_OBSERVE_SECTIONS", ())
    assert build() == prompt


def test_cycle_records_advisory_cuts_and_counts_only_shown_tool_experiences(system, monkeypatch):
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    experiences = [dict(memory_id=f"m{i}", canonical_ref=f"persona_memory:m{i}", source_event_id=f"e{i}",
                        tool_id="t", outcome="useful", summary="x" * 30000) for i in range(3)]
    monkeypatch.setattr(controller.owners, "observe_tool_experiences",
                        lambda *a, **k: copy.deepcopy(experiences), raising=False)
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None and state["turns"] >= 1
    cut = cycle["advisory_cuts"]["tool_experiences"]
    assert cut["removed"] == 2 and cut["before"] > 90000 > 40000 > cut["after"] > 30000
    assert "xxx" not in json.dumps(cycle["advisory_cuts"])
    assert [row["memory_id"] for row in cycle["tool_experience_decisions"]] == ["m0"]
    assert cycle["observe_bundle"]["tool_experiences"] == experiences  # stored Observe is whole


def test_same_cycle_verified_tool_citations_accepted_in_draft_and_revision(system, memory_service):
    controller, state, owner, _ = system
    persona = _seed_decision_lessons(controller, owner, memory_service, base=9100)
    segment = "read_action_evidence_segment"
    backtest = "research_backtest_run"
    pricing = "pricing_run_analytics"
    market = "market_data_get_snapshot"
    prompts = []

    def answer(pid, prompt):
        prompts.append(prompt)
        assert len(prompt.encode("utf-8")) <= regime_consumer.TURN_INPUT_BYTES_BUDGET
        for legacy in (
            "Cite only CaseFile item_id or memory canonical_ref values",
            "verified owner canonical_ref/canonical_ids",
            "returned to you by the memory tools",
            "citing only item_id values from that proposal's own case file",
            "from this run's",
            "sessions_yield",
        ):
            assert legacy not in prompt
        assert "from this cycle's" in prompt
        assert "memory/segment canonical_ref/canonical_ids" in prompt
        assert "owner_measurement.artifact_refs result IDs" in prompt
        if "ProposalCaseFiles: " in prompt:
            rev_case = json.loads(prompt.split("ProposalCaseFiles: ", 1)[1])["0"]
            rev_ids = [
                i["item_id"] for g in rev_case["groups"].values() for i in g["items"]
                if isinstance(i.get("excerpt"), str) and "REMOVAL-ONLY" in i["excerpt"]
            ]
            assert rev_ids
            return {
                "orient": "Revision cites draft, revision, and proposal case evidence.",
                "proposals": [{
                    "kind": "remove",
                    "reason": "Evaluated with verified draft and revision outputs",
                    "evidence_refs": [],
                    "parameters": {"artifact_ref": "artifact-cycle"},
                    "case_file_item_ids": [
                        rev_ids[0],
                        "research_note:note-1",
                        "quantlib_artifact:ql-1",
                    ],
                }],
            }
        return {
            "orient": "Draft cites verified segment and backtest outputs.",
            "proposals": [{
                "kind": "remove",
                "reason": "Draft cites verified tool outputs",
                "evidence_refs": [],
                "parameters": {"artifact_ref": "artifact-cycle"},
                "case_file_item_ids": [
                    "research_note:note-1",
                    "vectorbt_run:vb-1",
                ],
            }],
        }

    def record_override(record):
        is_revision = len(prompts) >= 2
        if not is_revision:
            extra_calls = [
                {"tool": "persona_memory_recall", "outcome": "ok", "canonical_ids": ["persona_memory:pm-1"]},
                {"tool": segment, "outcome": "ok", "canonical_ids": ["research_ticket:rt-1", "research_note:note-1"]},
                {"tool": "tool_call", "outcome": "ok", "native_target_id": backtest},
                {"tool": backtest, "outcome": "ok", "canonical_ids": ["vectorbt_run:vb-1", "authority_artifact:art-1"]},
                {"tool": market, "outcome": "ok", "canonical_ids": ["market_snapshot:unused-1"]},
            ]
        else:
            extra_calls = [
                {"tool": pricing, "outcome": "ok", "canonical_ids": ["quantlib_artifact:ql-1"]},
            ]
        return {
            **record,
            "allowed_tools": ["persona_memory_recall", "tool_call", segment, backtest, pricing, market],
            "granted_tools": [backtest, pricing, market],
            "calls": [*extra_calls, *record["calls"]],
        }

    state["answer_fn"] = answer
    state["record_override"] = record_override
    packet = controller.consume_run(persona, "job-1", run(77))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None, cycle["failure_reason"]
    assert len(prompts) == 2
    assert "verified owner canonical_ref/canonical_ids" not in prompts[0]
    assert "memory/segment canonical_ref/canonical_ids" in prompts[0]
    assert "owner_measurement.artifact_refs result IDs" in prompts[0]
    assert "no inputs/approvals/guessed prefixes" in prompts[0]
    assert "from this cycle's" in prompts[0]
    assert prompts[1].count("from this cycle's") >= 3
    assert prompts[1].count("owner_measurement.artifact_refs result IDs") >= 3
    assert "no inputs/approvals/guessed prefixes" in prompts[1]
    assert "from that proposal's case file" in prompts[1]
    assert "this cycle's successful draft/revision calls" in prompts[1]
    # Per-proposal case-file restriction and empty-citation reason mutual exclusion stay enforced.
    prop_0_case = {"case_file_id": "cf-p0", "digest": "d-p0", "groups": {"facts": {"status": "ok", "items": [{"item_id": "facts:p0"}]}}}
    prop_1_only_id = "facts:p1-only"
    with pytest.raises(regime_consumer.CaseFileCitationError):
        regime_consumer.check_proposal_citations(
            CaseFileProposal(kind="no_action", reason="Cross-proposal leak", evidence_refs=[],
                             case_file_item_ids=[prop_1_only_id]),
            prop_0_case, (),
        )
    for bad_ids, bad_reason in (([], ""), (["facts:p0"], "Also gave reason")):
        with pytest.raises(regime_consumer.CaseFileCitationError):
            regime_consumer.check_proposal_citations(
                CaseFileProposal(kind="no_action", reason="Mutual exclusion", evidence_refs=[],
                                 case_file_item_ids=bad_ids, none_applicable_reason=bad_reason),
                prop_0_case, (),
            )
    use = cycle["tool_use"]
    assert sorted(use["cited_tools"]) == [pricing, segment]
    assert market not in use["cited_tools"]
    assert backtest not in use["cited_tools"]
    assert use["cited_native_targets"] == []
    assert cycle["turn_input_bytes"] <= regime_consumer.TURN_INPUT_BYTES_BUDGET
    assert cycle["revision_turn_input_bytes"] <= regime_consumer.TURN_INPUT_BYTES_BUDGET


def test_citation_controls_reject_other_turn_unrelated_ticket_refused_unused_and_tool_names(system):
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    segment = "read_action_evidence_segment"
    backtest = "research_backtest_run"
    market = "market_data_get_snapshot"
    case = {"case_file_id": "cf-neg", "digest": "d-neg", "groups": {"facts": {"status": "ok", "items": []}}}

    # 1. Refused and quarantined calls never admit canonical_ids into returned ids or cited_tools.
    record = {
        "run_ref": "ptr-neg",
        "run_id": "rid-neg",
        "persona_id": persona["persona_id"],
        "purpose": "daily_cycle",
        "allowed_tools": [segment, backtest, market, "tool_call"],
        "granted_tools": [backtest, market],
        "calls": [
            {"tool": segment, "outcome": "refused", "canonical_ids": ["research_note:refused-1"]},
            {"tool": backtest, "outcome": "quarantined", "canonical_ids": ["vectorbt_run:quar-1"]},
            {"tool": market, "outcome": "ok", "canonical_ids": ["market_snapshot:unused-1"]},
            {"tool": "persona_proposal_submit", "outcome": "recorded", "canonical_ids": []},
        ],
        "proposals": [{
            "kind": "no_action",
            "reason": "No direct evidence applies",
            "evidence_refs": [],
            "case_file_item_ids": [],
            "none_applicable_reason": "Verified outputs do not apply to this question.",
            "parameters": {},
        }],
    }
    out, returned = regime_consumer.output_from_tool_record(record, persona["persona_id"], "ptr-neg")
    assert returned == ["market_snapshot:unused-1"]
    regime_consumer.check_case_file_citations(out, case, returned)
    use, sources = {}, {}
    regime_consumer._record_tool_use(use, record, record["calls"], sources)
    regime_consumer._record_tool_citations(use, out, sources)
    assert use["cited_tools"] == []

    # 2. Other-turn, refused, quarantined, tool names, and plain inputs are rejected.
    for bogus_id in (
        "research_note:refused-1",
        "vectorbt_run:quar-1",
        "vectorbt_run:other-cycle-9",
        segment,
        backtest,
        "plain-input-string",
    ):
        bad = CaseFileProposal(kind="no_action", reason="Bad cite", evidence_refs=[], case_file_item_ids=[bogus_id])
        with pytest.raises(regime_consumer.CaseFileCitationError):
            regime_consumer.check_proposal_citations(bad, case, returned)

    # 3. Both empty or both populated fail closed.
    for ids, reason in (([], ""), (["market_snapshot:unused-1"], "Also gave reason")):
        bad = CaseFileProposal(kind="no_action", reason="Invalid", evidence_refs=[],
                               case_file_item_ids=ids, none_applicable_reason=reason)
        with pytest.raises(regime_consumer.CaseFileCitationError):
            regime_consumer.check_proposal_citations(bad, case, returned)

    # 4. Unrelated ticket segment cannot credit a meeting_action for another ticket.
    seg_record = {
        "allowed_tools": [segment],
        "calls": [{"tool": segment, "outcome": "ok", "canonical_ids": ["research_ticket:rt-other", "research_note:other-1"]}],
    }
    use_t, sources_t = {}, {}
    regime_consumer._record_tool_use(use_t, seg_record, seg_record["calls"], sources_t)
    wrong_ticket_prop = CaseFileProposal(
        kind="meeting_action",
        reason="Wrong ticket evidence",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-target"],
        parameters={
            "ticket_id": "rt-target",
            "action": "submit",
            "evidence_refs": [{"kind": "research_note", "artifact_id": "other-1"}],
        },
    )
    regime_consumer._record_tool_citations(
        use_t, regime_consumer.CaseFileTurnOutput(proposals=[wrong_ticket_prop]), sources_t
    )
    assert use_t["cited_tools"] == []

    # 5. Controller rejects a proposal citing a prior/other-cycle ID not returned in this run.
    state["answer"] = {"proposals": [{
        "kind": "no_action",
        "reason": "Stale other-cycle ID",
        "evidence_refs": [],
        "case_file_item_ids": ["vectorbt_run:other-cycle-9"],
    }]}
    packet = controller.consume_run(persona, "job-1", run(78))
    assert packet["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"

    # 6. Controller rejects meeting_action missing its ticket citation anchor.
    missing_anchor = CaseFileProposal(
        kind="meeting_action",
        reason="Missing ticket anchor",
        evidence_refs=[],
        case_file_item_ids=["research_note:other-1"],
        parameters={"ticket_id": "rt-target", "action": "submit"},
    )
    res = controller._execute_meeting_action(
        persona,
        {"meeting_actions": {"runnable": [{"ticket_id": "rt-target"}]}},
        {"persona_cycle": {}},
        missing_anchor,
    )
    assert res == {"status": "rejected", "reason": "assigned_ticket_and_citation_required"}


def test_updated_guidance_preserves_65536_budget_across_draft_preview_and_revision():
    c = regime_consumer
    persona, obs, case = _neutral_turn(14)
    draft = c.CaseFileTurnOutput(proposals=[CaseFileProposal(
        kind="no_action", reason="Wait for verified evidence", evidence_refs=[],
        case_file_item_ids=[case["groups"]["facts"]["items"][0]["item_id"]])])
    proposal = copy.deepcopy(case)
    proposal["groups"]["evidence"]["items"].append(dict(
        item_id="evidence:revision:near-cap", kind="search_excerpt", source_owner="research",
        source_id="s" * 36, checksum="b" * 64, excerpt="證" * 4000,
    ))

    draft_prompt = c.build_case_file_prompt(persona, obs, case)
    removed = c._removed_members(obs)
    bounded = c._decision_observe(obs, removed)
    proj_case = c._project_case_file_for_prompt(c._project_case_history_for_prompt(case, removed=removed), bounded)
    preview_prompt = c._render_case_file_prompt(
        persona,
        c._bound_prior_submission_excerpts(bounded, 0),
        c._bound_search_excerpts(proj_case, 0),
        projected=True,
    )
    rev_prompt = c.build_proposal_case_prompt(persona, obs, case, draft, {0: proposal})

    for label, text in (("draft", draft_prompt), ("preview", preview_prompt), ("revision", rev_prompt)):
        assert len(text.encode("utf-8")) <= c.TURN_INPUT_BYTES_BUDGET, label
        instructions = text.split("Observe:\n", 1)[0]
        assert instructions.count("discovery.recheck") == 1, label
        assert "approved_child_agent_id" in instructions and "no duplicate spawns" in instructions, label
        assert "never evidence" in instructions and "owner readback on the original ticket" in instructions, label
        assert "sessions_yield" not in text, label
        assert "from this run's" not in text, label
        assert "verified owner canonical_ref/canonical_ids" not in text, label
        assert "from this cycle's" in text, label
        assert "memory/segment canonical_ref/canonical_ids" in text, label
        assert "owner_measurement.artifact_refs result IDs" in text, label
        assert "no inputs/approvals/guessed prefixes" in text, label
        assert "from authorized research" in text, label
        view = json.loads(text.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
        for row, original in zip(view["meeting_actions"]["runnable"], obs["meeting_actions"]["runnable"]):
            for field in ("ticket_id", "revision", "acceptance_criterion"):
                assert row[field] == original[field], (label, field)
            assert row.get("review_decision") == original.get("review_decision"), label
            assert len(row["evidence_refs"]) == len(original["evidence_refs"]), label

    assert "ProposalCaseFiles: " in rev_prompt
    assert rev_prompt.count("from this cycle's") >= 3
    assert rev_prompt.count("owner_measurement.artifact_refs result IDs") >= 3
    assert "from that proposal's case file" in rev_prompt
    assert "this cycle's successful draft/revision calls" in rev_prompt
    assert "none_applicable_reason" in rev_prompt
    proj_rev_prompt = (
        c._render_case_file_prompt(persona, bounded, proj_case, projected=True)
        + c._revision_prompt_suffix(draft, {"0": proposal}, projected=True)
    )
    assert "from this run's" not in proj_rev_prompt
    assert "verified owner canonical_ref/canonical_ids" not in proj_rev_prompt
    assert proj_rev_prompt.count("from this cycle's") >= 3
    assert proj_rev_prompt.count("owner_measurement.artifact_refs result IDs") >= 3
    assert "from that proposal's case file" in proj_rev_prompt
    assert "none_applicable_reason" in proj_rev_prompt


def test_meeting_action_segment_citation_requires_per_proposal_ticket_pairing(tmp_path):
    import importlib.util
    import sys
    from pathlib import Path
    from acceptance.persona_day import _tool_capabilities
    from integrations.openclaw.persona_agent_sync import PERSONA_NATIVE_AGENT_TOOL_PROFILE

    mod_name = "_persona_tool_broker_for_cycle_ctrl_test"
    broker_mod = sys.modules.get(mod_name)
    if broker_mod is None:
        broker_path = (
            Path(__file__).resolve().parents[2]
            / "services" / "openclaw-gateway-adapter" / "persona_tool_broker.py"
        )
        spec = importlib.util.spec_from_file_location(mod_name, broker_path)
        assert spec is not None and spec.loader is not None
        broker_mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = broker_mod
        spec.loader.exec_module(broker_mod)

    pid = "persona-pairing-test"
    tenant = "tenant-dev"
    auth = "Bearer tok-pair-test"
    agents = {
        pid: {
            "id": pid,
            "tenant_id": tenant,
            "profile_revision": "ptp-test:rev1",
            "tools": copy.deepcopy(PERSONA_NATIVE_AGENT_TOOL_PROFILE),
        }
    }

    def reader(persona_id, *, tenant_id, ticket_id, kind, artifact_id, checksum=None,
               expected_revision=None, offset_bytes=0, max_bytes=1200):
        return {
            "ticket_id": ticket_id,
            "kind": kind,
            "artifact_id": artifact_id,
            "checksum": checksum or "a" * 64,
            "revision": expected_revision if expected_revision is not None else 1,
            "excerpt": "bounded segment excerpt",
        }

    broker = broker_mod.PersonaToolBroker(
        broker_mod.BrokerConfig(
            enabled=True,
            token="tok-pair-test",
            state_path=str(tmp_path / "broker.sqlite3"),
            registry_ttl_seconds=0.0,
            run_ttl_seconds=3600,
        ),
        agent_lookup=lambda aid: agents.get(aid),
        memory_get=lambda *a, **kw: {"hits": []},
        capability_get=lambda pid_arg, *, tenant_id, run_purpose, snapshot_id=None: {
            "persona_id": pid_arg,
            "tenant_id": tenant_id,
            "run_purpose": run_purpose,
            "status": "allowed",
            "executable": True,
            "access_status": "active",
            "snapshot_id": snapshot_id or "snap-pair-1",
            "effective_tools": list(PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"]),
        },
        action_evidence_get=reader,
    )

    def invoke(session_key, run_id, tool_call_id, tool, params, *, authorize_only=False):
        return broker.handle(
            authorization=auth,
            authorize_only=authorize_only,
            body={
                "tool": tool,
                "agent_id": pid,
                "run_id": run_id,
                "session_key": session_key,
                "tool_call_id": tool_call_id,
                "params": params,
            },
        )

    def replay(tag, proposals, seg_call=None):
        run_info = broker.register_run(pid, broker_mod.PURPOSE_DAILY_CYCLE, tag, tenant_id=tenant)
        sk = f"agent:{pid}:openresponses-user:{tag}"
        gw_run = f"gw-{tag}"
        assert invoke(sk, gw_run, f"{tag}-mem", "persona_memory_recall",
                      {"bank": "own", "query": "check tickets"}, authorize_only=True).status_code == 200
        assert invoke(sk, gw_run, f"{tag}-mem", "persona_memory_recall",
                      {"bank": "own", "query": "check tickets"}).status_code == 200
        if seg_call is not None:
            seg_params = {
                "ticket_id": seg_call[0],
                "kind": "research_note",
                "artifact_id": seg_call[1],
                "checksum": "a" * 64,
            }
            assert invoke(sk, gw_run, f"{tag}-tc", "tool_call",
                          {"id": "read_action_evidence_segment", "args": seg_params},
                          authorize_only=True).status_code == 200
            assert invoke(sk, gw_run, f"{tag}-seg", "read_action_evidence_segment",
                          seg_params, authorize_only=True).status_code == 200
            assert invoke(sk, gw_run, f"{tag}-seg", "read_action_evidence_segment",
                          seg_params).status_code == 200
        for idx, prop in enumerate(proposals):
            assert invoke(sk, gw_run, f"{tag}-sub-{idx}", "persona_proposal_submit",
                          prop, authorize_only=True).status_code == 200
            assert invoke(sk, gw_run, f"{tag}-sub-{idx}", "persona_proposal_submit",
                          prop).status_code == 200
        record = broker.run_record(run_info["run_ref"])
        case = {
            "case_file_id": f"cf-{tag}",
            "digest": f"d-{tag}",
            "groups": {"facts": {"status": "ok", "items": [
                {"item_id": "facts:meeting_action_ticket:target"},
                {"item_id": "facts:meeting_action_ticket:different"},
            ]}},
        }
        output, returned = regime_consumer.output_from_tool_record(record, pid, run_info["run_ref"])
        regime_consumer.check_case_file_citations(output, case, returned)
        use, sources = {}, {}
        regime_consumer._record_tool_use(use, record, record["calls"], sources)
        use["memory_recall_ok"] = sum(
            1 for c in record["calls"] if c.get("tool") == "persona_memory_recall" and c.get("outcome") == "ok"
        )
        use["proposals_recorded"] = sum(
            1 for c in record["calls"] if c.get("tool") == "persona_proposal_submit" and c.get("outcome") == "recorded"
        )
        regime_consumer._record_tool_citations(use, output, sources)
        caps = _tool_capabilities({"tool_use": use, "output": output.model_dump(mode="json")})
        return use, sources, caps

    full_note_a = {
        "kind": "research_note",
        "artifact_id": "a",
        "checksum": "a" * 64,
        "meeting_id": "mtg-target",
        "case_file_id": "cf-target",
    }

    # 1. Four negative cases: read (different, unrelated), submit target with full note a,
    #    append research_note:unrelated or research_ticket:different to case_file_item_ids or evidence_refs.
    for idx, (field, bad_ref) in enumerate((
        ("case_file_item_ids", "research_note:unrelated"),
        ("case_file_item_ids", "research_ticket:different"),
        ("evidence_refs", "research_note:unrelated"),
        ("evidence_refs", "research_ticket:different"),
    )):
        prop = {
            "kind": "meeting_action",
            "reason": f"neg-{idx}",
            "evidence_refs": [bad_ref] if field == "evidence_refs" else [],
            "case_file_item_ids": (
                ["facts:meeting_action_ticket:target", bad_ref]
                if field == "case_file_item_ids"
                else ["facts:meeting_action_ticket:target"]
            ),
            "parameters": {"ticket_id": "target", "action": "submit", "evidence_refs": [full_note_a]},
        }
        use, _, caps = replay(f"neg-{idx}", [prop], seg_call=("different", "unrelated"))
        assert use["cited_tools"] == [], (field, bad_ref)
        assert use["cited_native_targets"] == [], (field, bad_ref)
        assert caps["read_action_evidence_segment"] == {
            "offered": True, "used": True, "effective": False, "verdict": "failed",
        }, (field, bad_ref)
        assert caps["v3_tool_search"] == {
            "offered": True, "used": True, "effective": False, "verdict": "failed",
        }, (field, bad_ref)

    # 2. Cross-proposal non-leakage: target+unrelated paired with an unrelated proposal for different.
    use_cross, _, caps_cross = replay(
        "cross-prop",
        [
            {
                "kind": "meeting_action",
                "reason": "target with unrelated ref",
                "evidence_refs": ["research_note:unrelated"],
                "case_file_item_ids": ["facts:meeting_action_ticket:target"],
                "parameters": {"ticket_id": "target", "action": "submit", "evidence_refs": [full_note_a]},
            },
            {
                "kind": "meeting_action",
                "reason": "different without ref",
                "evidence_refs": [],
                "case_file_item_ids": ["facts:meeting_action_ticket:different"],
                "parameters": {"ticket_id": "different", "action": "submit", "evidence_refs": []},
            },
        ],
        seg_call=("different", "unrelated"),
    )
    assert use_cross["cited_tools"] == [] and use_cross["cited_native_targets"] == []
    assert caps_cross["read_action_evidence_segment"]["verdict"] == "failed"
    assert caps_cross["v3_tool_search"]["verdict"] == "failed"

    # 3. Four matching-ticket positive top-level cases + structured full note a submit.
    pos_cases = [
        ("case_file_item_ids", "research_note:a", []),
        ("case_file_item_ids", "research_ticket:target", []),
        ("evidence_refs", "research_note:a", []),
        ("evidence_refs", "research_ticket:target", []),
        ("structured", "", [full_note_a]),
    ]
    for idx, (field, good_ref, struct_refs) in enumerate(pos_cases):
        prop = {
            "kind": "meeting_action",
            "reason": f"pos-{idx}",
            "evidence_refs": [good_ref] if field == "evidence_refs" else [],
            "case_file_item_ids": (
                ["facts:meeting_action_ticket:target", good_ref]
                if field == "case_file_item_ids"
                else ["facts:meeting_action_ticket:target"]
            ),
            "parameters": {"ticket_id": "target", "action": "submit", "evidence_refs": struct_refs},
        }
        use, _, caps = replay(f"pos-{idx}", [prop], seg_call=("target", "a"))
        assert use["cited_tools"] == ["read_action_evidence_segment"], (field, good_ref)
        assert use["cited_native_targets"] == ["read_action_evidence_segment"], (field, good_ref)
        assert caps["read_action_evidence_segment"] == {
            "offered": True, "used": True, "effective": True, "verdict": "passed",
        }, (field, good_ref)
        assert caps["v3_tool_search"] == {
            "offered": True, "used": True, "effective": True, "verdict": "passed",
        }, (field, good_ref)

    # 4. Non-meeting_action direct citation remains credited, and revision removal clears citation.
    use_dir, sources_dir, caps_dir = replay(
        "direct-no-action",
        [{
            "kind": "no_action",
            "reason": "Direct non-meeting citation",
            "evidence_refs": [],
            "case_file_item_ids": ["research_note:unrelated"],
            "parameters": {},
        }],
        seg_call=("different", "unrelated"),
    )
    assert use_dir["cited_tools"] == ["read_action_evidence_segment"]
    assert caps_dir["read_action_evidence_segment"]["verdict"] == "passed"
    rev_out = regime_consumer.CaseFileTurnOutput(proposals=[CaseFileProposal(
        kind="no_action", reason="Removed in revision", evidence_refs=[],
        case_file_item_ids=[], none_applicable_reason="Not relied on after revision",
    )])
    regime_consumer._record_tool_citations(use_dir, rev_out, sources_dir)
    assert use_dir["read_action_evidence_segment_ok"] == 1
    assert use_dir["cited_tools"] == [] and use_dir["cited_native_targets"] == []
    rev_caps = _tool_capabilities({"tool_use": use_dir, "output": rev_out.model_dump(mode="json")})
    assert rev_caps["read_action_evidence_segment"]["verdict"] == "failed"

    # 5. Autonomous non-invocation stays not_exercised.
    use_none, _, caps_none = replay(
        "no-seg",
        [{
            "kind": "no_action",
            "reason": "No segment needed",
            "evidence_refs": [],
            "case_file_item_ids": [],
            "none_applicable_reason": "No research segment needed this cycle.",
            "parameters": {},
        }],
        seg_call=None,
    )
    assert use_none["cited_tools"] == []
    assert caps_none["read_action_evidence_segment"]["verdict"] == "not_exercised"


def test_model_visible_mixed_research_receipts_citation_positive_and_negative(tmp_path):
    """Verify citations extracted strictly from model-visible broker result payloads.

    Mirrors integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts:1793-1794:
    the model receives only `resp.body["result"]`, never the broker's internal run_record
    `canonical_ids`. Memory and segment receipts expose `canonical_ref`/`canonical_ids`,
    whereas exploratory vectorbt, formal vectorbt, and QuantLib receipts expose mixed
    `owner_measurement.artifact_refs` containing both citable owner result IDs and
    non-result input/approval refs that must not be copied verbatim.
    """
    import importlib.util
    import sys
    from pathlib import Path
    from integrations.openclaw.persona_agent_sync import build_governed_persona_tool_profile

    mod_name = "_persona_tool_broker_for_cycle_ctrl_test"
    broker_mod = sys.modules.get(mod_name)
    if broker_mod is None:
        broker_path = (
            Path(__file__).resolve().parents[2]
            / "services" / "openclaw-gateway-adapter" / "persona_tool_broker.py"
        )
        spec = importlib.util.spec_from_file_location(mod_name, broker_path)
        assert spec is not None and spec.loader is not None
        broker_mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = broker_mod
        spec.loader.exec_module(broker_mod)

    pid = "persona-mixed-receipt-test"
    tenant = "tenant-dev"
    auth = "Bearer tok-mixed-test"
    bt_tool = broker_mod.PERSONA_RESEARCH_BACKTEST_TOOL
    ql_tool = broker_mod.PERSONA_PRICING_ANALYTICS_TOOL
    seg_tool = "read_action_evidence_segment"
    mem_tool = broker_mod.PERSONA_MEMORY_RECALL_TOOL

    exp_digest = "sha256:" + "1" * 64
    formal_digest = "sha256:" + "2" * 64
    ql_digest = "sha256:" + "3" * 64
    exp_bt_id = "vbt-exp-001"
    formal_bt_id = "vbt-formal-002"
    exp_bundle_id = "evb-exp-001"
    exp_seed_id = "seed-exp-001"
    auth_task_id = "etask-formal-002"
    auth_run_id = "erun-formal-002"
    auth_art_id = "eart-formal-002"
    ql_art_id = "ql-art-003"
    exp_input_ref = "daily_bars:snap-exp-1"
    formal_approval_ref = "approval_decision:gov-dec-1"
    ql_input_ref = "daily_bars:snap-ql-1"

    tool_pins = {
        bt_tool: {
            "governance_decision_id": "gov-use-bt-1",
            "read_write_behavior": "draft_write",
            "schema_digest": broker_mod.RESEARCH_BACKTEST_SCHEMA_DIGEST,
            "tool_version": broker_mod.RESEARCH_BACKTEST_TOOL_VERSION,
            "server_id": broker_mod.RESEARCH_BACKTEST_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research", "backtest_research"],
        },
        ql_tool: {
            "governance_decision_id": "gov-use-ql-1",
            "read_write_behavior": "read_only",
            "schema_digest": broker_mod.PRICING_ANALYTICS_SCHEMA_DIGEST,
            "tool_version": broker_mod.PRICING_ANALYTICS_TOOL_VERSION,
            "server_id": broker_mod.PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "derivatives_pricing"],
        },
    }
    profile = build_governed_persona_tool_profile(
        extra_granted_tools=[bt_tool, ql_tool],
        enable_native_search_and_subagent=True,
    )
    agents = {
        pid: {
            "id": pid,
            "persona_id": pid,
            "tenant_id": tenant,
            "profile_scope": "ordinary",
            "profile_revision": "ptp-mixed:rev1",
            "tools": profile,
            "pantheon_tool_grants": tool_pins,
        }
    }

    def research_backtest_call(*, arguments, tenant_id, persona_id, run_ref, session_key,
                               governance_decision_id, trace_id):
        mode = arguments["research_mode"]
        if mode == "exploratory":
            return {
                "status": "completed",
                "research_path": "exploratory_seed_review",
                "research_mode": "exploratory",
                "formal_experiment_created": False,
                "tenant_id": tenant_id,
                "persona_id": persona_id,
                "trace_id": trace_id,
                "backtest": {
                    "backtest_run_id": exp_bt_id,
                    "result_digest": exp_digest,
                    "real_backend": True,
                    "stub": False,
                    "artifact_state": "draft",
                    "deployment_stage": "none",
                },
                "evidence_bundle": {"evidence_bundle_id": exp_bundle_id},
                "strategy_spec_seed": {"seed_id": exp_seed_id},
                "governance": {
                    "artifact_state": "draft",
                    "deployment_stage": "none",
                    "direct_live_influence": False,
                    "mutates_strategy_approval": False,
                    "mutates_paper_pool": False,
                    "mutates_runtime_binding": False,
                    "mutates_orders": False,
                },
                "owner_measurement": {
                    "artifact_refs": [
                        f"vectorbt_run:{exp_bt_id}",
                        f"result_digest:{exp_digest}",
                        f"evidence_bundle:{exp_bundle_id}",
                        f"strategy_spec_seed:{exp_seed_id}",
                        exp_input_ref,
                    ]
                },
            }
        return {
            "status": "completed",
            "research_path": "formal_experiment_authority",
            "research_mode": "formal_experiment",
            "formal_experiment_created": True,
            "tenant_id": tenant_id,
            "persona_id": persona_id,
            "trace_id": trace_id,
            "authority_task_id": auth_task_id,
            "authority_run_id": auth_run_id,
            "authority_artifact_id": auth_art_id,
            "backtest": {
                "backtest_run_id": formal_bt_id,
                "result_digest": formal_digest,
                "real_backend": True,
                "stub": False,
                "artifact_state": "draft",
                "deployment_stage": "none",
            },
            "governance": {
                "artifact_state": "draft",
                "deployment_stage": "none",
                "direct_live_influence": False,
                "mutates_strategy_approval": False,
                "mutates_paper_pool": False,
                "mutates_runtime_binding": False,
                "mutates_orders": False,
            },
            "owner_measurement": {
                "artifact_refs": [
                    f"authority_task:{auth_task_id}",
                    f"authority_run:{auth_run_id}",
                    f"authority_artifact:{auth_art_id}",
                    f"vectorbt_run:{formal_bt_id}",
                    f"result_digest:{formal_digest}",
                    formal_approval_ref,
                ]
            },
        }

    def pricing_analytics_call(*, arguments, tenant_id, persona_id, run_ref, session_key,
                               governance_decision_id, trace_id):
        return {
            "status": "completed",
            "worker": "quantlib",
            "backend": "quantlib_real",
            "real_backend": True,
            "stub": False,
            "artifact_id": ql_art_id,
            "artifact_state": "draft",
            "deployment_stage": "none",
            "result_digest": ql_digest,
            "governance": {
                "direct_live_influence": False,
                "mutates_strategy_approval": False,
                "mutates_paper_pool": False,
                "mutates_runtime_binding": False,
                "mutates_orders": False,
            },
            "owner_measurement": {
                "artifact_refs": [
                    f"quantlib_artifact:{ql_art_id}",
                    f"result_digest:{ql_digest}",
                    ql_input_ref,
                ]
            },
        }

    broker = broker_mod.PersonaToolBroker(
        broker_mod.BrokerConfig(
            enabled=True,
            token="tok-mixed-test",
            state_path=str(tmp_path / "broker-mixed.sqlite3"),
            registry_ttl_seconds=0.0,
            run_ttl_seconds=3600,
            research_backtest_connector_enabled=True,
            quantlib_pricing_connector_enabled=True,
        ),
        agent_lookup=lambda aid: agents.get(aid),
        memory_get=lambda path, params, *, actor_roles=None: {
            "hits": [{
                "type": "persona",
                "relevance_score": 2.0,
                "entry": {
                    "memory_id": "pm-mixed-1",
                    "persona_id": params["persona_id"],
                    "relevance_scope": "persona_and_committee",
                    "content": {"summary": "prior lesson", "tags": []},
                },
            }],
            "retrieval_mode": "hindsight",
        },
        capability_get=lambda pid_arg, *, tenant_id, run_purpose, snapshot_id=None: {
            "persona_id": pid_arg,
            "tenant_id": tenant_id,
            "run_purpose": run_purpose,
            "status": "allowed",
            "executable": True,
            "access_status": "active",
            "snapshot_id": snapshot_id or "snap-mixed-1",
            "profile_revision": "ptp-mixed:rev1",
            "effective_tools": list(profile["allow"]),
            "tool_pins": tool_pins,
        },
        action_evidence_get=lambda persona_id, *, tenant_id, ticket_id, kind, artifact_id, checksum=None,
                                   expected_revision=None, offset_bytes=0, max_bytes=1200: {
            "ticket_id": ticket_id,
            "kind": kind,
            "artifact_id": artifact_id,
            "checksum": checksum or "c" * 64,
            "revision": expected_revision if expected_revision is not None else 1,
            "excerpt": "bounded segment excerpt",
        },
        research_backtest_call=research_backtest_call,
        pricing_analytics_call=pricing_analytics_call,
    )

    run_info = broker.register_run(pid, broker_mod.PURPOSE_DAILY_CYCLE, "mixed-receipts", tenant_id=tenant)
    run_ref = run_info["run_ref"]
    sk = f"agent:{pid}:openresponses-user:mixed-receipts"
    gw_run = "gw-mixed-receipts"

    def call_pair(call_id, tool, params):
        auth_resp = broker.handle(
            authorization=auth,
            authorize_only=True,
            body={"tool": tool, "agent_id": pid, "run_id": gw_run, "session_key": sk,
                  "tool_call_id": call_id, "params": params},
        )
        assert auth_resp.status_code == 200, (tool, auth_resp.body)
        exec_resp = broker.handle(
            authorization=auth,
            authorize_only=False,
            body={"tool": tool, "agent_id": pid, "run_id": gw_run, "session_key": sk,
                  "tool_call_id": call_id, "params": params},
        )
        assert exec_resp.status_code == 200, (tool, exec_resp.body)
        return exec_resp.body["result"]

    mem_res = call_pair("tc-mem", mem_tool, {"bank": "own", "query": "lessons"})
    seg_params = {"ticket_id": "rt-target", "kind": "research_note", "artifact_id": "note-target", "checksum": "c" * 64}
    seg_auth = broker.handle(
        authorization=auth,
        authorize_only=True,
        body={"tool": "tool_call", "agent_id": pid, "run_id": gw_run, "session_key": sk,
              "tool_call_id": "tc-seg-auth", "params": {"id": seg_tool, "args": seg_params}},
    )
    assert seg_auth.status_code == 200, seg_auth.body
    seg_res = call_pair("tc-seg", seg_tool, seg_params)
    exp_res = call_pair("tc-exp", bt_tool, {
        "worker": "vectorbt",
        "research_mode": "exploratory",
        "purpose": "exploratory hypothesis check",
        "hypothesis": "test 5/18 crossover",
        "dataset": {"dataset_id": "ds-exp-1", "source_dataset_refs": [exp_input_ref]},
        "snapshot_id": "snap-exp-1",
    })
    formal_res = call_pair("tc-formal", bt_tool, {
        "worker": "vectorbt",
        "research_mode": "formal_experiment",
        "purpose": "formal approved replay",
        "dataset": {"dataset_id": "ds-formal-1", "source_dataset_refs": ["daily_bars:snap-formal-1"]},
        "strategy_spec": {"strategy_id": "strat-1", "spec_version": "1.0.0"},
        "strategy_spec_id": "strat-spec-formal-1",
        "strategy_spec_checksum": "d" * 64,
        "approval_decision_id": "gov-dec-1",
        "approver": "Human/Ops",
        "approved_at": "2026-12-20T00:00:00Z",
        "snapshot_id": "snap-formal-1",
    })
    ql_res = call_pair("tc-ql", ql_tool, {
        "worker": "quantlib",
        "purpose": "price option and bond",
        "dataset_id": "ds-ql-1",
        "source_dataset_refs": [ql_input_ref],
        "valuation_date": "2026-12-20",
        "snapshot_id": "snap-ql-1",
        "option_specs": [{"option_id": "opt-1", "style": "european", "option_type": "call",
                          "spot": 100.0, "strike": 100.0, "volatility": 0.2,
                          "risk_free_rate": 0.02, "dividend_yield": 0.0, "maturity_days": 30, "quantity": 1}],
        "bond_specs": [{"instrument_id": "bnd-1", "face_value": 100.0, "coupon_rate": 0.02,
                        "market_rate": 0.025, "maturity_years": 5, "payment_frequency": 2}],
    })

    # Memory and segment expose canonical_ref/canonical_ids directly; research receipts do NOT.
    assert mem_res["hits"][0]["canonical_ref"] == "persona_memory:pm-mixed-1"
    assert seg_res["canonical_ref"] == "research_note:note-target"
    assert seg_res["canonical_ids"] == ["research_ticket:rt-target", "research_note:note-target"]
    for res, expected_len in ((exp_res, 5), (formal_res, 6), (ql_res, 3)):
        assert "canonical_ref" not in res
        assert "canonical_ids" not in res
        assert len(res["owner_measurement"]["artifact_refs"]) == expected_len

    baseline_prop = {
        "kind": "no_action",
        "reason": "Baseline recorded proposal",
        "evidence_refs": [],
        "case_file_item_ids": [],
        "none_applicable_reason": "No direct action required.",
        "parameters": {},
    }
    call_pair("tc-sub", "persona_proposal_submit", baseline_prop)
    record = broker.run_record(run_ref)
    _, returned = regime_consumer.output_from_tool_record(record, pid, run_ref)
    use, sources = {}, {}
    regime_consumer._record_tool_use(use, record, record["calls"], sources)
    empty_case = {"case_file_id": "cf-empty", "digest": "d-empty", "groups": {"facts": {"status": "ok", "items": []}}}

    # Positive: memory visible canonical_ref, segment visible canonical_ref/canonical_ids.
    mem_prop = CaseFileProposal(kind="no_action", reason="Memory ref", evidence_refs=[],
                                case_file_item_ids=[mem_res["hits"][0]["canonical_ref"]])
    regime_consumer.check_proposal_citations(mem_prop, empty_case, returned)
    for seg_id in (seg_res["canonical_ref"], *seg_res["canonical_ids"]):
        seg_prop = CaseFileProposal(kind="no_action", reason="Segment ref", evidence_refs=[],
                                    case_file_item_ids=[seg_id])
        regime_consumer.check_proposal_citations(seg_prop, empty_case, returned)
        use_seg = dict(use)
        regime_consumer._record_tool_citations(use_seg, regime_consumer.CaseFileTurnOutput(proposals=[seg_prop]), sources)
        assert seg_tool in use_seg["cited_tools"], seg_id

    # Positive: every individual result ID extracted from model-visible owner_measurement.artifact_refs.
    exp_result_ids = [r for r in exp_res["owner_measurement"]["artifact_refs"] if r != exp_input_ref]
    formal_result_ids = [r for r in formal_res["owner_measurement"]["artifact_refs"] if r != formal_approval_ref]
    ql_result_ids = [r for r in ql_res["owner_measurement"]["artifact_refs"] if r != ql_input_ref]
    assert (len(exp_result_ids), len(formal_result_ids), len(ql_result_ids)) == (4, 5, 2)

    for tool_name, ids in ((bt_tool, [*exp_result_ids, *formal_result_ids]), (ql_tool, ql_result_ids)):
        for rid in ids:
            prop = CaseFileProposal(kind="no_action", reason=f"Cite {rid}", evidence_refs=[], case_file_item_ids=[rid])
            regime_consumer.check_proposal_citations(prop, empty_case, returned)
            use_one = dict(use)
            regime_consumer._record_tool_citations(use_one, regime_consumer.CaseFileTurnOutput(proposals=[prop]), sources)
            assert tool_name in use_one["cited_tools"], (tool_name, rid)

    # Positive: empty citation with none_applicable_reason stays valid and credits no tool.
    empty_prop = CaseFileProposal(kind="no_action", reason="None apply", evidence_refs=[],
                                  case_file_item_ids=[], none_applicable_reason="Outputs do not apply.")
    regime_consumer.check_proposal_citations(empty_prop, empty_case, returned)
    use_empty = dict(use)
    regime_consumer._record_tool_citations(use_empty, regime_consumer.CaseFileTurnOutput(proposals=[empty_prop]), sources)
    assert use_empty["cited_tools"] == []

    # Negative: copying full mixed owner_measurement.artifact_refs lists verbatim fails closed.
    for res in (exp_res, formal_res, ql_res):
        full_list_prop = CaseFileProposal(kind="no_action", reason="Verbatim mixed list", evidence_refs=[],
                                          case_file_item_ids=list(res["owner_measurement"]["artifact_refs"]))
        with pytest.raises(regime_consumer.CaseFileCitationError):
            regime_consumer.check_proposal_citations(full_list_prop, empty_case, returned)

    # Negative: non-result refs, bare unprefixed IDs, and guessed wrong prefixes fail closed.
    for bad_id in (
        exp_input_ref,
        formal_approval_ref,
        ql_input_ref,
        exp_bt_id,
        formal_bt_id,
        auth_art_id,
        ql_art_id,
        exp_digest,
        f"backtest_run:{exp_bt_id}",
        f"quantlib:{ql_art_id}",
        "approval:gov-dec-1",
    ):
        bad_prop = CaseFileProposal(kind="no_action", reason=f"Bad {bad_id}", evidence_refs=[],
                                    case_file_item_ids=[bad_id])
        with pytest.raises(regime_consumer.CaseFileCitationError):
            regime_consumer.check_proposal_citations(bad_prop, empty_case, returned)

    # Negative: unused tool isolation (citing only vectorbt_run does not credit pricing or segment).
    bt_only = CaseFileProposal(kind="no_action", reason="BT only", evidence_refs=[],
                               case_file_item_ids=[f"vectorbt_run:{exp_bt_id}"])
    use_bt = dict(use)
    regime_consumer._record_tool_citations(use_bt, regime_consumer.CaseFileTurnOutput(proposals=[bt_only]), sources)
    assert use_bt["cited_tools"] == [bt_tool]

    # Negative: mutual exclusion and per-proposal CaseFile isolation remain enforced.
    for bad_ids, bad_reason in (([], ""), ([f"vectorbt_run:{exp_bt_id}"], "Also gave reason")):
        with pytest.raises(regime_consumer.CaseFileCitationError):
            regime_consumer.check_proposal_citations(
                CaseFileProposal(kind="no_action", reason="Mutual exclusion", evidence_refs=[],
                                 case_file_item_ids=bad_ids, none_applicable_reason=bad_reason),
                empty_case, returned,
            )
    prop_0_case = {"case_file_id": "cf-p0", "digest": "d-p0", "groups": {"facts": {"status": "ok", "items": [{"item_id": "facts:p0"}]}}}
    with pytest.raises(regime_consumer.CaseFileCitationError):
        regime_consumer.check_proposal_citations(
            CaseFileProposal(kind="no_action", reason="Cross-proposal leak", evidence_refs=[],
                             case_file_item_ids=["facts:p1-only"]),
            prop_0_case, returned,
        )

    # Negative: original ticket boundary (meeting_action for rt-other cannot credit rt-target's segment).
    wrong_ticket = CaseFileProposal(
        kind="meeting_action",
        reason="Cross-ticket segment ref",
        evidence_refs=["research_note:note-target"],
        case_file_item_ids=["facts:meeting_action_ticket:rt-other", "research_ticket:rt-target"],
        parameters={
            "ticket_id": "rt-other",
            "action": "submit",
            "evidence_refs": [{"kind": "research_note", "artifact_id": "note-target"}],
        },
    )
    use_wrong = dict(use)
    regime_consumer._record_tool_citations(use_wrong, regime_consumer.CaseFileTurnOutput(proposals=[wrong_ticket]), sources)
    assert use_wrong["cited_tools"] == []


def test_shown_tool_experience_canonical_ref_helper_admits_only_valid_shown_persona_memory():
    exps = [
        {
            "canonical_ref": "persona_memory:pmem-0",
            "memory_id": "pmem-0",
            "source_event_id": "evt-0",
            "source_refs": ["persona_memory:pmem-nested", "work:w-1"],
        },
        {"canonical_ref": "persona_memory:pmem-1", "memory_id": "pmem-1"},
        {"canonical_ref": "facts:meeting_action_ticket:rt-other"},
        {"canonical_ref": "research_ticket:rt-other"},
        {"canonical_ref": "persona_memory:"},
        {"canonical_ref": "persona_memory:   "},
        {"canonical_ref": " persona_memory:padded "},
        {"canonical_ref": "persona_memory:bad\x00id"},
        {"canonical_ref": None},
        "not-a-mapping",
    ]
    assert regime_consumer._shown_tool_experience_refs({"tool_experiences": exps}, removed=0) == {
        "persona_memory:pmem-0",
        "persona_memory:pmem-1",
    }
    assert regime_consumer._shown_tool_experience_refs({"tool_experiences": exps}, removed=len(exps) - 1) == {
        "persona_memory:pmem-0",
    }
    assert regime_consumer._shown_tool_experience_refs({"tool_experiences": exps}, removed=len(exps)) == set()
    # Over PACKET_LIST_BOUND, bound_observe elides the list to tool_experiences_elided.
    elided = [{"canonical_ref": f"persona_memory:pmem-{i}"} for i in range(regime_consumer.PACKET_LIST_BOUND + 1)]
    assert regime_consumer._shown_tool_experience_refs({"tool_experiences": elided}, removed=0) == set()
    assert regime_consumer._shown_tool_experience_refs({"tool_experiences": "bad"}) == set()
    assert regime_consumer._shown_tool_experience_refs({}) == set()


def test_run_52390880598_shown_tool_experience_canonical_ref_accepted_without_crediting_tools(system, monkeypatch):
    """Reproduces 2026-12-28 Persona Day Run 52390880598: 0-hit memory recall + cited Observe.tool_experiences[0].canonical_ref."""
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    exp_ref_0 = "persona_memory:pmem-28343d61-c975-52a3-92f2-ff81dbfd425a"
    exp_ref_1 = "persona_memory:pmem-423d90d2-558f-55b3-8b22-ce8f0a31be25"
    experiences = [
        {
            "canonical_ref": exp_ref_0,
            "memory_id": "pmem-28343d61-c975-52a3-92f2-ff81dbfd425a",
            "source_event_id": "evt-te-0",
            "tool_id": "persona_memory_recall",
            "outcome": "confounded",
            "source_refs": ["persona_memory:pmem-nested-0", "work:w-0"],
            "summary": "Own memory recall returned 0 hits with unknown cost.",
        },
        {
            "canonical_ref": exp_ref_1,
            "memory_id": "pmem-423d90d2-558f-55b3-8b22-ce8f0a31be25",
            "source_event_id": "evt-te-1",
            "tool_id": "persona_capability_snapshot",
            "outcome": "useful",
            "source_refs": ["work:w-1"],
            "summary": "Snapshot read ok.",
        },
    ]
    monkeypatch.setattr(
        controller.owners, "observe_tool_experiences",
        lambda *a, **k: copy.deepcopy(experiences), raising=False,
    )
    state["memory_ids"] = []  # 0-hit recall, as observed on hosted 2026-12-28.

    # Case 1: CaseFile facts + Observe.tool_experiences[0].canonical_ref.
    def answer_with_pool_fact(pid, prompt):
        case_obj = json.loads(prompt.split("\n")[-1])
        item_ids = [
            it["item_id"]
            for g in case_obj["groups"].values()
            for it in g.get("items") or []
            if it.get("item_id")
        ]
        assert item_ids
        return {"proposals": [{
            "kind": "no_action",
            "reason": f"Retested persona_memory_recall (0 hits); citing {exp_ref_0}.",
            "evidence_refs": [exp_ref_0],
            "case_file_item_ids": [item_ids[0], exp_ref_0],
        }]}

    state["answer_fn"] = answer_with_pool_fact
    pkt1 = controller.consume_run(persona, "job-1", run(1))
    cycle1 = pkt1["persona_cycle"]
    assert cycle1["failure_reason"] is None
    assert pkt1["status"] == "closed"
    assert exp_ref_0 in cycle1["decisions"][0]["cited_case_file_item_ids"]
    assert cycle1["tool_experience_decisions"][0]["cited_in_proposals"] is True
    assert cycle1["tool_use"]["cited_tools"] == []
    assert cycle1["tool_use"]["cited_native_targets"] == []
    assert "only shown Observe.tool_experiences canonical_ref" in state["prompts"][persona["persona_id"]]
    assert "never source_refs or raw memory_id" in state["prompts"][persona["persona_id"]]

    # Case 2: Only Observe.tool_experiences[0].canonical_ref (no CaseFile item id).
    state["answer_fn"] = None
    state["answer"] = {"proposals": [{
        "kind": "no_action",
        "reason": f"Citing only {exp_ref_0}.",
        "evidence_refs": [],
        "case_file_item_ids": [exp_ref_0],
    }]}
    pkt2 = controller.consume_run(persona, "job-1", run(2))
    cycle2 = pkt2["persona_cycle"]
    assert cycle2["failure_reason"] is None
    assert pkt2["status"] == "closed"
    assert cycle2["decisions"][0]["cited_case_file_item_ids"] == [exp_ref_0]
    assert cycle2["tool_experience_decisions"][0]["cited_in_proposals"] is True
    assert cycle2["tool_use"]["cited_tools"] == []
    assert cycle2["tool_use"]["cited_native_targets"] == []


def test_shown_tool_experience_demand_no_spurious_revision_and_survives_revision_cut(system, monkeypatch):
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    exp_ref = "persona_memory:pmem-demand-exp-0"
    small_exp = [{
        "canonical_ref": exp_ref,
        "memory_id": "pmem-demand-exp-0",
        "source_event_id": "evt-demand-0",
        "tool_id": "persona_memory_recall",
        "outcome": "useful",
        "summary": "Compact tool experience.",
    }]
    monkeypatch.setattr(
        controller.owners, "observe_tool_experiences",
        lambda *a, **k: copy.deepcopy(small_exp), raising=False,
    )
    state["memory_ids"] = []

    # Part 1: Same case items -> no spurious revision turn triggered by shown tool_experiences ref.
    orig_case_file = controller.owners.case_file
    same_items_case = None

    def same_case(*args, **kwargs):
        nonlocal same_items_case
        if same_items_case is None:
            same_items_case = orig_case_file(*args, **kwargs)
        return copy.deepcopy(same_items_case)

    monkeypatch.setattr(controller.owners, "case_file", same_case)
    state["answer"] = {"proposals": [{
        "kind": "demand",
        "reason": f"Demand citing {exp_ref}.",
        "evidence_refs": [exp_ref],
        "case_file_item_ids": [exp_ref],
        "parameters": {},
    }]}
    pkt1 = controller.consume_run(persona, "job-1", run(1))
    cycle1 = pkt1["persona_cycle"]
    assert cycle1["failure_reason"] is None
    assert "revision_turn" not in cycle1
    assert pkt1["status"] == "closed"
    assert cycle1["decisions"][0]["cited_case_file_item_ids"] == [exp_ref]

    # Part 2: Unseen proposal case forces revision; budget cut drops tool_experiences on revision,
    # yet draft's shown canonical_ref remains citable on resubmit (union of shown prefixes).
    big_exp = [{
        "canonical_ref": exp_ref,
        "memory_id": "pmem-demand-exp-0",
        "source_event_id": "evt-demand-0",
        "tool_id": "persona_memory_recall",
        "outcome": "useful",
        "summary": "z" * 40000,
    }]
    monkeypatch.setattr(
        controller.owners, "observe_tool_experiences",
        lambda *a, **k: copy.deepcopy(big_exp), raising=False,
    )

    def unseen_demand_case(p, obs, packet_id, decision_type, refs):
        cf = orig_case_file(p, obs, packet_id, decision_type, refs)
        if decision_type == "research_demand":
            cf = copy.deepcopy(cf)
            cf["groups"]["facts"]["items"].append({
                "item_id": "facts:proposal_extra:rev-1",
                "group": "facts",
                "kind": "extra",
                "source_owner": "research-svc",
                "source_id": "rev-1",
                "excerpt": "e" * 20000,
                "retrieval_score": None,
                "retrieval_mode": "owner_read",
                "subject_fields": {},
            })
        return cf

    monkeypatch.setattr(controller.owners, "case_file", unseen_demand_case)
    pkt2 = controller.consume_run(persona, "job-1", run(2))
    cycle2 = pkt2["persona_cycle"]
    assert "revision_turn" in cycle2
    assert not (cycle2.get("advisory_cuts") or {}).get("tool_experiences", {}).get("removed")
    assert cycle2["revision_advisory_cuts"]["tool_experiences"]["removed"] == 1
    assert cycle2["failure_reason"] is None
    assert pkt2["status"] == "closed"
    assert cycle2["decisions"][0]["cited_case_file_item_ids"] == [exp_ref]


def test_tool_experience_advisory_cuts_boundary_positive_and_negative(system, monkeypatch):
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    experiences = [
        {
            "memory_id": f"m{i}",
            "canonical_ref": f"persona_memory:m{i}",
            "source_event_id": f"e{i}",
            "tool_id": "t",
            "outcome": "useful",
            "summary": "x" * 30000,
        }
        for i in range(3)
    ]
    monkeypatch.setattr(
        controller.owners, "observe_tool_experiences",
        lambda *a, **k: copy.deepcopy(experiences), raising=False,
    )
    state["memory_ids"] = []

    # Shown prefix m0 passes.
    state["answer"] = {"proposals": [{
        "kind": "no_action",
        "reason": "Citing shown m0.",
        "evidence_refs": [],
        "case_file_item_ids": ["persona_memory:m0"],
    }]}
    pkt_ok = controller.consume_run(persona, "job-1", run(1))
    assert pkt_ok["persona_cycle"]["advisory_cuts"]["tool_experiences"]["removed"] == 2
    assert pkt_ok["persona_cycle"]["failure_reason"] is None
    assert pkt_ok["status"] == "closed"

    # Omitted m1 fails closed.
    state["answer"] = {"proposals": [{
        "kind": "no_action",
        "reason": "Citing omitted m1.",
        "evidence_refs": [],
        "case_file_item_ids": ["persona_memory:m1"],
    }]}
    pkt_omitted = controller.consume_run(persona, "job-1", run(2))
    assert pkt_omitted["persona_cycle"]["advisory_cuts"]["tool_experiences"]["removed"] == 2
    assert pkt_omitted["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"

    # When all tool_experiences are cut, prompt omits guidance and citing any omitted ref fails.
    huge_experiences = [{**experiences[0], "summary": "y" * 70000}]
    monkeypatch.setattr(
        controller.owners, "observe_tool_experiences",
        lambda *a, **k: copy.deepcopy(huge_experiences), raising=False,
    )
    state["answer"] = {"proposals": [{
        "kind": "no_action",
        "reason": "Citing fully cut m0.",
        "evidence_refs": [],
        "case_file_item_ids": ["persona_memory:m0"],
    }]}
    pkt_all_cut = controller.consume_run(persona, "job-1", run(3))
    assert pkt_all_cut["persona_cycle"]["advisory_cuts"]["tool_experiences"]["removed"] == 1
    assert "Tool experience:" not in state["prompts"][persona["persona_id"]]
    assert pkt_all_cut["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"


@pytest.mark.parametrize("bad_ref", [
    "persona_memory:pmem-nested-0",
    "work:w-0",
    "pmem-28343d61-c975-52a3-92f2-ff81dbfd425a",
    "evt-te-0",
    "persona_memory:pmem-fake-fabricated",
    "facts:meeting_action_ticket:rt-other",
    "research_ticket:rt-other",
    "persona_memory:",
    " persona_memory:pmem-padded ",
    "persona_memory:pmem-nul\x00id",
])
def test_tool_experience_negative_refs_fail_closed(system, monkeypatch, bad_ref):
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    experiences = [
        {
            "canonical_ref": "persona_memory:pmem-28343d61-c975-52a3-92f2-ff81dbfd425a",
            "memory_id": "pmem-28343d61-c975-52a3-92f2-ff81dbfd425a",
            "source_event_id": "evt-te-0",
            "tool_id": "persona_memory_recall",
            "outcome": "confounded",
            "source_refs": ["persona_memory:pmem-nested-0", "work:w-0"],
            "summary": "Own memory recall returned 0 hits.",
        },
        {"canonical_ref": "facts:meeting_action_ticket:rt-other"},
        {"canonical_ref": "research_ticket:rt-other"},
        {"canonical_ref": "persona_memory:"},
        {"canonical_ref": " persona_memory:pmem-padded "},
        {"canonical_ref": "persona_memory:pmem-nul\x00id"},
    ]
    monkeypatch.setattr(
        controller.owners, "observe_tool_experiences",
        lambda *a, **k: copy.deepcopy(experiences), raising=False,
    )
    state["memory_ids"] = []
    state["answer"] = {"proposals": [{
        "kind": "no_action",
        "reason": f"Invalid ref {bad_ref}",
        "evidence_refs": [],
        "case_file_item_ids": [bad_ref],
    }]}
    pkt = controller.consume_run(persona, "job-1", run(1))
    assert pkt["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"


def test_tool_experience_elided_over_bound_mutual_exclusion_and_meeting_action_boundary(system, monkeypatch):
    controller, state, owner, _ = system
    persona = owner.list_json()[0]
    state["memory_ids"] = []

    # 1. > PACKET_LIST_BOUND entries are elided and not citable.
    elided = [
        {"canonical_ref": f"persona_memory:pmem-elide-{i}", "memory_id": f"pmem-elide-{i}", "summary": "s"}
        for i in range(regime_consumer.PACKET_LIST_BOUND + 1)
    ]
    monkeypatch.setattr(
        controller.owners, "observe_tool_experiences",
        lambda *a, **k: copy.deepcopy(elided), raising=False,
    )
    state["answer"] = {"proposals": [{
        "kind": "no_action",
        "reason": "Cite elided item.",
        "evidence_refs": [],
        "case_file_item_ids": ["persona_memory:pmem-elide-0"],
    }]}
    pkt_elided = controller.consume_run(persona, "job-1", run(1))
    assert pkt_elided["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"

    # 2. Mutual exclusion: citing shown tool_experiences canonical_ref + none_applicable_reason fails closed.
    exp_ref = "persona_memory:pmem-valid-te-0"
    shown = [{"canonical_ref": exp_ref, "memory_id": "pmem-valid-te-0", "tool_id": "persona_memory_recall", "summary": "s"}]
    empty_case = {"case_file_id": "cf-empty", "digest": "d-empty", "groups": {"facts": {"status": "ok", "items": []}}}
    with pytest.raises(regime_consumer.CaseFileCitationError):
        regime_consumer.check_proposal_citations(
            CaseFileProposal(
                kind="no_action", reason="Both provided", evidence_refs=[],
                case_file_item_ids=[exp_ref], none_applicable_reason="Should fail",
            ),
            empty_case,
            sorted(regime_consumer._shown_tool_experience_refs({"tool_experiences": shown})),
        )

    # 3. meeting_action without facts:meeting_action_ticket:<tid> still rejects, even with shown tool_experiences ref.
    monkeypatch.setattr(
        controller.owners, "observe_tool_experiences",
        lambda *a, **k: copy.deepcopy(shown), raising=False,
    )
    state["answer"] = {"proposals": [{
        "kind": "meeting_action",
        "reason": "Missing ticket citation.",
        "evidence_refs": [exp_ref],
        "case_file_item_ids": [exp_ref],
        "parameters": {"ticket_id": "rt-other", "action": "decline"},
    }]}
    pkt_ma = controller.consume_run(persona, "job-1", run(2))
    assert pkt_ma["persona_cycle"]["failure_reason"] is None
    assert pkt_ma["persona_cycle"]["decisions"][0]["status"] == "rejected"
    assert pkt_ma["persona_cycle"]["decisions"][0]["reason"] == "assigned_ticket_and_citation_required"
    assert pkt_ma["persona_cycle"]["tool_use"]["cited_tools"] == []
    assert pkt_ma["persona_cycle"]["tool_use"]["cited_native_targets"] == []

    # 4. meeting_action with valid ticket + shown tool_experiences ref never credits read_action_evidence_segment.
    use, sources = {}, {}
    regime_consumer._record_tool_use(use, {}, [
        {"tool": "read_action_evidence_segment", "outcome": "ok", "canonical_ids": [exp_ref]}
    ], sources)
    assert use["read_action_evidence_segment_ok"] == 1
    regime_consumer._record_tool_citations(
        use,
        regime_consumer.CaseFileTurnOutput(proposals=[CaseFileProposal(
            kind="meeting_action",
            reason="Valid ticket plus tool exp ref",
            evidence_refs=[exp_ref],
            case_file_item_ids=["facts:meeting_action_ticket:rt-target", exp_ref],
            parameters={"ticket_id": "rt-target", "action": "decline"},
        )]),
        sources,
    )
    assert use["cited_tools"] == []
    assert use["cited_native_targets"] == []
