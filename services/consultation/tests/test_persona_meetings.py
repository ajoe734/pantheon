"""End-to-end integration tests for deliberative persona_meeting (MT-1..MT-6) and gate panels.

Runs through the real consultation service, real ConsultationStore, real
workflow_executor, real memory service (Learn-feedback writeback), and the
real OpenClaw adapter consultation_provider HTTP app with the model provider
doubled at the adapter edge.
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
import json
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Iterator, Mapping
import urllib.error
import urllib.parse

from fastapi import FastAPI
import pytest
import uvicorn

_ADAPTER_DIR = Path(__file__).resolve().parents[2] / "openclaw-gateway-adapter"
if str(_ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(_ADAPTER_DIR))

from consultation_provider import consult_agent_id, create_app as create_adapter_app  # noqa: E402
from services.consultation import main as consultation_main  # noqa: E402
from services.consultation import meetings as meetings_mod  # noqa: E402
from services.consultation.client import ConsultationClientError, ConsultationServiceClient, open_persona_meeting  # noqa: E402
from services.consultation.meeting_outputs import (  # noqa: E402
    configure_output_routing,
    output_routing_context,
)
from services.consultation.provider import HttpContributionProvider  # noqa: E402
from services.consultation.store import ConsultationStore  # noqa: E402
from services.consultation.workflow_executor import ExecutorConfig, run_tick  # noqa: E402
from services.consultation.workflow_state import WorkflowStateStore  # noqa: E402
from services.memory.test_main import JWT_SECRET, _make_jwt  # noqa: E402

TENANT = "tenant-deliberative"
SERVICE_TOKEN = "delib-consult-service-token"
PROVIDER_TOKEN = "delib-provider-token"
ACTOR = "consultation-workflow-executor"

DENY_ALL = {
    "tools": {"allow": [], "deny": ["*"], "exec": {"security": "deny", "ask": "always"}},
    "skills": [],
    "memorySearch": {"enabled": False, "sources": []},
    "contextInjection": "never",
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _serve(app: Any) -> Iterator[str]:
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() >= deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class _AdapterModelDouble:
    """Model provider double injected into the real adapter consultation_provider HTTP app."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.synthesis_mode: str = "normal"  # "normal" | "unreadable" | "mt4_no_hypothesis"
        self.custom_citations_by_persona: dict[str, list[str]] = {}
        self.custom_proposals: list[dict[str, Any]] | None = None
        self.custom_actions: list[dict[str, Any]] | None = None
        self.custom_synthesis: dict[str, Any] | None = None
        self.custom_public_summary: str | None = None

    def _gateway_call(self, method: str, **kwargs: Any) -> Any:
        if method == "config.get":
            personas = (
                "persona-alpha",
                "persona-beta",
                "persona-gamma",
                "persona-2448c7053e33ea48da47",
                "persona-risk-officer",
                "persona-red-team",
                "agora-advisor-macro",
                "agora-servant-u1",
            )
            return {
                "valid": True,
                "config": {
                    "agents": {
                        "list": [
                            {"id": consult_agent_id(TENANT, pid), **DENY_ALL}
                            for pid in personas
                        ]
                    }
                },
            }
        return {"ok": True}

    def gateway_agents_list(self, **kwargs: Any) -> list[dict[str, Any]]:
        personas = (
            "persona-alpha",
            "persona-beta",
            "persona-gamma",
            "persona-2448c7053e33ea48da47",
            "persona-risk-officer",
            "persona-red-team",
            "agora-advisor-macro",
            "agora-servant-u1",
        )
        return [{"id": consult_agent_id(TENANT, pid)} for pid in personas]

    def invoke_structured(self, prompt: str, **kwargs: Any) -> Any:
        raise AssertionError("persona turns must use persona's own consultation agent")

    def invoke(self, prompt: str, **kwargs: Any) -> Any:
        agent_id = str(kwargs.get("agent_id") or "")
        # Extract consultation envelope JSON from prompt
        marker = "Consultation envelope JSON: "
        envelope = json.loads(prompt.split(marker, 1)[1].splitlines()[0])
        req = envelope["request"]
        req_id = envelope["request_id"]
        participant = req["participant"]
        persona_id = str(participant["persona_id"])
        role = str(participant.get("role") or "participant")
        meeting = req.get("meeting") or (req.get("metadata") or {}).get("meeting") or {}
        round_val = meeting.get("round", 1)
        meeting_code = str(meeting.get("meeting_code") or meeting.get("meeting_type") or "MT-1")

        self.calls.append(
            {
                "request_id": req_id,
                "persona_id": persona_id,
                "role": role,
                "round": round_val,
                "meeting": meeting,
                "prompt": prompt,
            }
        )

        case_items = (
            ((req.get("case_file") or {}).get("groups") or {})
            .get("facts", {})
            .get("items")
            or []
        )
        first_case_id = str(case_items[0]["item_id"]) if case_items else f"facts:meeting_topic:{req_id}"
        own_preread_entries = (meeting.get("own_pre_read") or {}).get("entries") or []
        own_preread_id = str(own_preread_entries[0]["item_id"]) if own_preread_entries else first_case_id

        citations = list(
            self.custom_citations_by_persona.get(
                persona_id, [first_case_id, own_preread_id]
            )
        )

        if round_val == "synthesis":
            if self.synthesis_mode == "unreadable":
                return SimpleNamespace(
                    status="completed",
                    output={
                        "agent_id": agent_id,
                        "json_events": [{"item": {"text": "NOT-VALID-JSON"}}],
                    },
                )
            if self.custom_proposals is not None:
                proposals = self.custom_proposals
            elif self.synthesis_mode == "mt4_no_hypothesis":
                proposals = [
                    {
                        "proposal_id": f"prop-{req_id}-bad-lesson",
                        "kind": "lesson_candidate",
                        "sponsor_persona_id": persona_id,
                        "citations": [first_case_id],
                        "payload": {"summary": "Untestable generic lesson"},
                    }
                ]
            elif meeting_code == "MT-4":
                proposals = [
                    {
                        "proposal_id": f"prop-{req_id}-1",
                        "kind": "research_demand",
                        "sponsor_persona_id": persona_id,
                        "citations": [first_case_id],
                        "payload": {
                            "component": "exit",
                            "test": "Out-of-sample bootstrap over 60 high-volatility sessions (n>=30)",
                            "hypothesis": "Early stop-loss on high-vol days reduces tail loss by 31 bps",
                            "summary": "Validate high-vol stop-loss exit timing hypothesis",
                        },
                    }
                ]
            else:
                kind_by_code = {
                    "MT-1": "evolution_proposal",
                    "MT-2": "harness_patch",
                    "MT-3": "research_demand",
                    "MT-5": "pool_decision",
                    "MT-6": "governance_approval",
                }
                proposals = [
                    {
                        "proposal_id": f"prop-{req_id}-1",
                        "kind": kind_by_code.get(meeting_code, "research_demand"),
                        "sponsor_persona_id": persona_id,
                        "citations": [first_case_id],
                        "payload": {"summary": f"{meeting_code} proposal sponsored by {persona_id}"},
                    }
                ]
            event_content = {
                "claims": [{"claim": f"Chair synthesis for {req_id}", "evidence_refs": [first_case_id]}],
                "summary_evidence_refs": [first_case_id],
                "synthesis": {
                    "summary": f"Chair {persona_id} synthesis for {meeting_code} ({req_id})",
                    "proposals": proposals,
                },
            }
            if self.custom_actions is not None:
                event_content["synthesis"].update(
                    outcome="actions_adopted", actions=[
                        {**a, "source_refs": [first_case_id]} for a in self.custom_actions])
            if self.custom_synthesis is not None:
                event_content["synthesis"] = copy.deepcopy(self.custom_synthesis)
        else:
            is_panel_turn = isinstance((req.get("metadata") or {}).get("panel"), dict)
            prior = meeting.get("prior_round_positions") or []
            accepted = [p["label"] for p in prior[:1] if isinstance(p, dict) and p.get("label")]
            disputed = (
                ["argue luck, small sample, or confounder for outlier"]
                if role == "red_team" and meeting_code == "MT-4"
                else (["challenge leading assumption"] if role == "red_team" else [])
            )
            stance = "reject" if role == "red_team" else "approve_with_conditions"
            if is_panel_turn:
                event_content = {
                    "claims": [{"claim": f"{persona_id} panel claim", "evidence_refs": [first_case_id]}],
                    "summary_evidence_refs": [first_case_id],
                }
            else:
                event_content = {
                    "stance": stance,
                    "confidence": 0.65 if role == "red_team" else 0.85,
                    "citations": citations,
                    "claims": [{"claim": f"{persona_id} round {round_val} claim", "evidence_refs": citations}],
                    "summary_evidence_refs": citations,
                    "accepted": accepted,
                    "disputed": disputed,
                    "changed": bool(round_val == 2 and role != "red_team"),
                    "assigned_case": meeting.get("assigned_case"),
                }

        body = {
            "contribution_id": f"contrib-{req_id}-{persona_id}-{round_val}-{len(self.calls)}",
            "tenant_id": TENANT,
            "request_id": req_id,
            "participant_type": "persona",
            "participant_ref": persona_id,
            "author_type": "persona",
            "summary": f"{persona_id} ({role}) round={round_val}",
            "recommendation": "approve_with_conditions",
            "confidence": 0.8,
            "event_type": "persona_contribution",
            "event_content": event_content,
            "evidence": [
                {
                    "id": cid,
                    "evidence_type": "meeting_evidence",
                    "link": f"artifact://{req_id}/{cid}",
                }
                for cid in citations
            ],
            "findings": [],
        }
        if round_val == "synthesis" and self.custom_public_summary is not None:
            body["summary"] = self.custom_public_summary
        return SimpleNamespace(
            status="completed",
            output={
                "agent_id": agent_id,
                "json_events": [{"item": {"text": json.dumps(body)}}],
            },
        )


class _SlowGatewayDouble(_AdapterModelDouble):
    """Stateful gateway whose every call costs ``cost`` seconds (hosted CLI spawn).

    Hosted measures 5-7 s per call against a 30 s executor timeout; the tests
    scale both by 10 (0.6 s vs 3 s) so the ratio, not the wall clock, is what
    decides the outcome.
    """

    cost = 0.6

    def __init__(self, tmp_path: Path) -> None:
        super().__init__()
        self.state_lock = threading.Lock()
        self.entries: list[dict[str, Any]] = [{"id": "main", "default": True}]
        self.revision = 0
        self.log: list[tuple[str, float]] = []

    def _gateway_call(self, method: str, params: Any = None, **kwargs: Any) -> Any:
        self.log.append((method, time.monotonic()))
        time.sleep(self.cost)
        with self.state_lock:
            if method == "config.get":
                return {
                    "valid": True,
                    "hash": str(self.revision),
                    "config": {"agents": {"list": copy.deepcopy(self.entries)}},
                }
            if method == "config.patch":
                assert params["baseHash"] == str(self.revision)
                for desired in json.loads(params["raw"])["agents"]["list"]:
                    current = next((a for a in self.entries if a["id"] == desired["id"]), None)
                    assert current is None or current != {**current, **desired}, (
                        "config.patch sent for an agent that already holds the spec"
                    )
                    if current is None:
                        self.entries.append(desired)
                    else:
                        current.update(desired)
                self.revision += 1
            return {"ok": True}

    def gateway_agents_list(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.log.append(("agents.list", time.monotonic()))
        time.sleep(self.cost)
        with self.state_lock:
            return [{"id": a["id"]} for a in self.entries]

    def spawns(self) -> int:
        return len(self.log)


@pytest.fixture
def stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[dict[str, Any]]:
    real_ensure = getattr(request, "param", None) == "real_ensure"
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_TENANT_ID", TENANT)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)
    monkeypatch.delenv("PANTHEON_MEMORY_AUTHZ_MODE", raising=False)
    monkeypatch.setenv(
        "PANTHEON_MEMORY_AUTH_TOKEN",
        _make_jwt(roles=["memory-writer", "operator"], tenant_id=TENANT),
    )
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", "consultation-svc")
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "operator")
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(tmp_path / "institutional.json"))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(tmp_path / "persona.json"))
    monkeypatch.setenv("PANTHEON_MEMORY_DATA_DIR", str(tmp_path / "memory"))

    consultation_main.store = ConsultationStore(str(tmp_path / "domain"))
    consultation_main.workflow_state = WorkflowStateStore(tmp_path / "wf.sqlite3")

    from services.memory import main as memory_main

    double = _SlowGatewayDouble(tmp_path) if real_ensure else _AdapterModelDouble()
    adapter_app = FastAPI()
    create_adapter_app(
        application=adapter_app,
        provider=double,
        provider_token=PROVIDER_TOKEN,
        expected_service_actor=ACTOR,
        replay_path=tmp_path / "adapter_replay.sqlite3",
        committee_memory_fetcher=lambda tenant_id, persona_id, session_id, query: {
            "hits": [
                {
                    "type": "persona",
                    "relevance_score": 0.95,
                    "entry": {
                        "memory_id": f"preread:{persona_id}:1",
                        "tenant_id": tenant_id,
                        "persona_id": persona_id,
                        "relevance_scope": "persona_and_committee",
                        "memory_type": "consultation_outcome",
                        "content": {"summary": f"{persona_id} committee-visible memory"},
                    },
                }
            ]
        },
    )

    @adapter_app.get("/api/personas")
    def _persona_directory_double():
        # Persona owner stand-in: the directory is readable (and empty for these flows).
        return []

    if not real_ensure:
        @adapter_app.post("/api/openclaw-adapter/consultation/agents/ensure")
        def _ensure_override(payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "status": "ready",
                "tenant_id": payload["tenant_id"],
                "persona_id": payload["persona_id"],
                "agent_id": consult_agent_id(payload["tenant_id"], payload["persona_id"]),
            }

        # Override the ensure route with the fast test double while keeping
        # CONSULTATION_CONTRIBUTION_PATH running through the real consultation_provider!
        adapter_app.router.routes = [
            r for r in adapter_app.router.routes if getattr(r, "path", "") != "/api/openclaw-adapter/consultation/agents/ensure"
        ]

        @adapter_app.post("/api/openclaw-adapter/consultation/agents/ensure")
        def _ensure_fast(payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "status": "ready",
                "tenant_id": payload["tenant_id"],
                "persona_id": payload["persona_id"],
                "agent_id": consult_agent_id(payload["tenant_id"], payload["persona_id"]),
            }

    @adapter_app.post("/api/governance/consultation-handoffs")
    def _handoff_sink(payload: dict[str, Any]) -> dict[str, Any]:
        handoff = payload.get("handoff") or {}
        return {
            "acknowledged": True,
            "handoff_id": handoff.get("handoff_id"),
            "consumer_ref": "governance-handoff-sink",
        }

    @adapter_app.get("/api/registry/entries/{ref}")
    def _registry_entry(ref: str) -> dict[str, Any]:
        return {
            "registry_id": ref,
            "tenant_id": TENANT,
            "strategy_id": "momentum",
            "artifact_type": "strategy_spec",
            "checksum": "sha256:" + "c" * 64,
            "version": "1",
            "artifact_state": "candidate",
            "metadata": {"underlyings": ["2330"], "instrument_class": "equity"},
            "evaluation_summary": {"sharpe": 1.3},
        }

    @adapter_app.get("/api/registry/strategies/{family}/entries")
    def _registry_history(family: str) -> list[Any]:
        return []

    @adapter_app.get("/api/personas/{pid}/strategy-pool")
    def _persona_pool(pid: str) -> dict[str, Any]:
        return {"pool_version": 1, "members": [{"artifact_ref": "reg-member-1", "stage": "active"}]}

    @adapter_app.get("/api/personas/{pid}/strategy-pool/versions")
    def _persona_pool_versions(pid: str) -> dict[str, Any]:
        return {"versions": [], "refusals": []}

    output_calls: list[dict[str, Any]] = []
    recorded_demands: list[dict[str, Any]] = []
    recorded_patches: dict[str, dict[str, Any]] = {}
    output_ledger_path = tmp_path / "meeting_output_dispatches.json"

    def _recording_output_transport(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlsplit(url)
        path_and_query = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        output_calls.append(
            {
                "method": method.upper(),
                "url": url,
                "path": path_and_query,
                "headers": dict(headers),
                "body": copy.deepcopy(body),
            }
        )
        idem_key = str(headers.get("Idempotency-Key") or "")
        proposal_id = (
            idem_key.rsplit(":", 1)[-1]
            if ":" in idem_key
            else f"call-{len(output_calls)}"
        )
        now_ts = "2026-11-16T12:00:00Z"

        if parsed.path.startswith("/api/research/persona-demands"):
            if method.upper() == "POST":
                demand = {
                    "demand_id": f"demand-{proposal_id}",
                    "persona_id": (body or {}).get("persona_id"),
                    "status": "submitted",
                    "created_at": now_ts,
                    "updated_at": now_ts,
                }
                recorded_demands.append(demand)
                return 201, dict(demand)
            return 200, {"demands": list(recorded_demands)}

        if parsed.path.startswith("/api/evolution/proposals"):
            if method.upper() == "POST":
                dec_id = str((body or {}).get("decision_id") or f"evo-{proposal_id}")
                return 201, {
                    "decision_id": dec_id,
                    "decision_state": "submitted",
                    "updated_at": now_ts,
                }
            dec_id = parsed.path.rsplit("/", 1)[-1]
            return 200, {
                "decision_id": dec_id,
                "decision_state": "submitted",
                "updated_at": now_ts,
            }

        if parsed.path.endswith("/harness/patches") or parsed.path.endswith("/harness"):
            if method.upper() == "POST":
                patch_id = str((body or {}).get("patch_id") or f"patch-{proposal_id}")
                recorded_patches[patch_id] = {
                    "patch_id": patch_id,
                    "status": "submitted",
                }
                return 201, {
                    "patch_id": patch_id,
                    "proposal": {"patch_id": patch_id},
                    "status": "submitted",
                    "updated_at": now_ts,
                }
            return 200, {"patches": dict(recorded_patches), "events": []}

        if "/strategy-pool/" in parsed.path:
            return (201 if method.upper() == "POST" else 200), {
                "pool_version": 2,
                "decision": {"status": "recorded", "execution_status": "submitted"},
                "updated_at": now_ts,
            }

        if parsed.path.startswith("/api/governance/approvals"):
            dec_id = (
                str((body or {}).get("decision_id") or f"apv-{proposal_id}")
                if method.upper() == "POST"
                else parsed.path.rsplit("/", 1)[-1]
            )
            return (201 if method.upper() == "POST" else 200), {
                "decision_id": dec_id,
                "decision_state": "submitted",
                "recorded_at": now_ts,
            }

        if parsed.path.startswith("/bff/agora/"):
            cand_id = (
                f"cand-{proposal_id}"
                if method.upper() == "POST"
                else parsed.path.split("/")[4]
            )
            return (201 if method.upper() == "POST" else 200), {
                "data": {
                    "candidate": {
                        "proposal_id": cand_id,
                        "state": "submitted",
                        "updated_at": now_ts,
                    }
                }
            }

        if parsed.path.startswith("/api/memory/trade-lessons"):
            lc_id = (
                str((body or {}).get("lesson_candidate_id") or f"lc-{proposal_id}")
                if method.upper() == "POST"
                else parsed.path.rsplit("/", 1)[-1]
            )
            return (201 if method.upper() == "POST" else 200), {
                "lesson_candidate_id": lc_id,
                "review_state": "submitted",
                "updated_at": now_ts,
            }

        raise AssertionError(f"Unrouted output transport path: {parsed.path}")

    configure_output_routing(transport=None, store_path=None, clear_live_refs=True)
    with _serve(consultation_main.app) as api_url, _serve(memory_main.app) as memory_url, _serve(
        adapter_app
    ) as adapter_url, output_routing_context(
        transport=_recording_output_transport,
        store_path=output_ledger_path,
    ):
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", adapter_url)
        monkeypatch.setenv("PANTHEON_PERSONA_API_URL", adapter_url)
        if real_ensure:
            import consult_agent_provisioning as provisioning

            monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "registry.lock"))
            monkeypatch.setenv("CONSULT_AGENT_ENSURE_WAIT_SECONDS", "2.0")
            monkeypatch.setattr(
                provisioning, "_persona_record",
                lambda tenant, persona: {"tenant_id": tenant, "persona_id": persona},
            )
        cfg = ExecutorConfig(
            api_url=api_url,
            tenant_id=TENANT,
            api_token=SERVICE_TOKEN,
            provider_url=f"{adapter_url}/api/openclaw-adapter/consultation/contributions",
            provider_token=PROVIDER_TOKEN,
            provider_service_actor=ACTOR,
            handoff_sink_url=f"{adapter_url}/api/governance/consultation-handoffs",
            handoff_token=PROVIDER_TOKEN,
            worker_id="meeting-worker",
            state_path=str(tmp_path / "wf.sqlite3"),
            memory_url=memory_url,
            retry_after_seconds=0,
            timeout_seconds=3.0 if real_ensure else 15.0,
            batch_size=10,
        )
        client = ConsultationServiceClient(
            base_url=api_url,
            token=SERVICE_TOKEN,
            tenant_id=TENANT,
            service_actor="meeting-test-client",
        )
        try:
            yield {
                "api_url": api_url,
                "memory_url": memory_url,
                "adapter_url": adapter_url,
                "cfg": cfg,
                "client": client,
                "double": double,
                "memory_main": memory_main,
                "output_calls": output_calls,
                "output_ledger_path": output_ledger_path,
            }
        finally:
            configure_output_routing(transport=None, store_path=None, clear_live_refs=True)


def _tick(stack: dict[str, Any]) -> dict[str, Any]:
    cfg: ExecutorConfig = stack["cfg"]
    provider = HttpContributionProvider(
        endpoint=cfg.provider_url,
        bearer_token=cfg.provider_token,
        service_actor=cfg.provider_service_actor,
        timeout_seconds=cfg.timeout_seconds,
    )
    return run_tick(
        config=cfg,
        state=WorkflowStateStore(cfg.state_path),
        provider=provider,
    )


def test_six_meeting_types_and_mt4_attribution_review_end_to_end(
    stack: dict[str, Any],
) -> None:
    client: ConsultationServiceClient = stack["client"]
    double: _AdapterModelDouble = stack["double"]

    specs = [
        ("MT-1", "Weekly pool evolution review", ["persona-alpha", "persona-beta", "persona-risk-officer"], None, None),
        ("MT-2", "Optimisation review on pending lessons", ["persona-alpha", "persona-beta", "persona-risk-officer"], None, None),
        ("MT-3", "Cross-persona strategy ideation", ["persona-alpha", "persona-beta", "persona-red-team"], None, None),
        (
            "MT-4",
            "Outlier attribution review for trader-u1",
            [
                {"persona_id": "persona-alpha", "role": "chair", "style": "momentum"},
                {
                    "persona_id": "agora-servant-u1",
                    "origin": "private_servant",
                    "agora_user_id": "trader-u1",
                    "role": "subject",
                    "style": "trader_habit_shadow",
                },
                {"persona_id": "persona-risk-officer", "role": "risk_reviewer"},
                {"persona_id": "persona-red-team", "role": "red_team"},
            ],
            "trader:trader-u1",
            "attr-u1-outlier-1",
        ),
        ("MT-5", "Macro regime transition interpretation", ["persona-alpha", "persona-beta", "persona-risk-officer"], None, None),
        ("MT-6", "Q4 quarterly review before allocation", ["persona-alpha", "persona-beta", "persona-risk-officer", "persona-red-team"], None, None),
    ]

    meeting_ids: dict[str, str] = {}
    for idx, (mtype, topic, roster, subj, attr_id) in enumerate(specs):
        created = open_persona_meeting(
            base_url=stack["api_url"],
            token=SERVICE_TOKEN,
            tenant_id=TENANT,
            meeting_type=mtype,
            topic=topic,
            convened_by={"kind": "persona", "id": "persona-alpha"},
            subject_ref=subj,
            participants=roster,
            evidence_refs=[f"facts:{mtype}:1"],
            attribution_record_id=attr_id,
            idempotency_key=f"e2e-{mtype}",
            iso_week=f"2026-W{40 + idx}",
        )
        assert created["status"] == "convened"
        meeting_ids[mtype] = created["meeting_id"]

    tick_res = _tick(stack)
    assert tick_res["errors"] == [], tick_res
    assert tick_res["completed"] == 6, tick_res

    # Verify list route
    listed = client.list_meetings(status="closed")
    assert len(listed["items"]) == 6

    # Verify MT-4 detail, attribution record, red-team assignment, testable hypothesis, and memory writebacks
    mt4_id = meeting_ids["MT-4"]
    mt4 = client.get_meeting(mt4_id)
    assert mt4 is not None
    assert mt4["status"] == "closed"
    assert mt4["round"] == 2
    assert mt4["attribution_record"]["attribution_record_id"] == "attr-u1-001" or (
        mt4["attribution_record"]["attribution_record_id"] == "attr-u1-outlier-1"
    )
    assert any(i["kind"] == "attribution_record" for i in mt4["case_file_items"])

    # Pre-read has committee-visible entries for each participant and no persona_private
    assert len(mt4["pre_read"]) == 4
    assert "persona_private" not in json.dumps(mt4)

    # Round 1 & Round 2 positions and anonymisation check
    assert len(mt4["rounds"]) == 2
    r1_calls = [c for c in double.calls if c["request_id"] == mt4_id and c["round"] == 1]
    r2_calls = [c for c in double.calls if c["request_id"] == mt4_id and c["round"] == 2]
    assert len(r1_calls) == 4
    assert len(r2_calls) == 4
    for call in r1_calls:
        assert not call["meeting"].get("prior_round_positions")
    for call in r2_calls:
        prior = call["meeting"]["prior_round_positions"]
        assert len(prior) == 4
        for p in prior:
            assert "persona_id" not in p
            assert p["role"] and p["style"]
    red_r1 = next(c for c in r1_calls if c["persona_id"] == "persona-red-team")
    assert red_r1["meeting"]["assigned_case"] == "luck_or_small_sample_or_confounder"

    # Synthesis proposals, tally, dissent memo, and C2 output dispatch
    synth = mt4["synthesis"]
    assert synth["voting"] is False
    assert synth["tally"]["voting"] is False
    assert synth["dissent_memo_id"] is not None
    assert len(synth["proposals"]) == 1
    prop = synth["proposals"][0]
    assert prop["kind"] == "research_demand"
    assert prop["sponsor_persona_id"] == "persona-alpha"
    assert prop["payload"]["component"] == "exit"
    assert "bootstrap" in prop["payload"]["test"].lower()
    assert prop["downstream"]["status"] == "submitted"
    assert prop["downstream"]["id"] == f"demand-{prop['proposal_id']}"
    assert prop["downstream"]["target"] == "/api/research/persona-demands"

    mt4_dispatch_calls = [
        c
        for c in stack["output_calls"]
        if c["method"] == "POST"
        and c["headers"].get("Idempotency-Key")
        == f"meeting-output:{mt4_id}:{prop['proposal_id']}"
    ]
    assert len(mt4_dispatch_calls) == 1
    assert mt4_dispatch_calls[0]["method"] == "POST"
    assert mt4_dispatch_calls[0]["path"] == "/api/research/persona-demands"
    assert mt4_dispatch_calls[0]["body"] == {
        "persona_id": "persona-alpha",
        "mandate": "meeting_research_demand",
        "missing_datasets": [],
        "tried_families": ["momentum"],
        "short_measure": "effective_bets",
        "pool_version": 1,
        "evidence_ref": "facts:attribution_record:attr-u1-outlier-1",
    }

    # Memory writebacks: 1 institutional fact + 1 persona memory per participant (4 participants)
    assert len(mt4["writebacks"]) == 4
    mm = stack["memory_main"]
    inst_entries = mm._store().find_by_source_event(
        source_event_type="consultation_closed",
        source_event_id=f"consultation:meeting:{mt4_id}",
        write_authority="consultation-svc",
        active_only=False,
    )
    assert len(inst_entries) == 1
    persona_entries = mm._persona_store().find_by_source_event(
        source_event_type="consultation_closed",
        source_event_id=f"consultation:meeting:{mt4_id}",
        write_authority="consultation-svc",
        active_only=False,
    )
    assert {e.persona_id for e in persona_entries} == {
        "persona-alpha",
        "agora-servant-u1",
        "persona-risk-officer",
        "persona-red-team",
    }

    # Proposals read route and Catalogue schedule route
    proposals_view = client.list_meeting_proposals(meeting_id=mt4_id)
    assert len(proposals_view["items"]) == 1
    assert proposals_view["items"][0]["proposal_id"] == prop["proposal_id"]

    catalogue_view = client.get_meeting_catalogue()
    assert len(catalogue_view["schedule"]) >= 6
    assert all(s["last_run_at"] and s["next_due_at"] for s in catalogue_view["schedule"])


def test_citation_rejection_and_round_3_with_chair_evidence_and_review_outcomes(
    stack: dict[str, Any],
) -> None:
    client: ConsultationServiceClient = stack["client"]
    double: _AdapterModelDouble = stack["double"]

    # 1. Participant citing outside case file and own pre-read is rejected;
    #    chair records new_evidence so Round 3 runs!
    double.custom_citations_by_persona = {
        "persona-beta": ["preread:persona-alpha:1"],  # Another persona's pre-read -> must be rejected!
    }
    created = client.open_persona_meeting(
        meeting_type="MT-1",
        topic="Pool evolution with new chair evidence",
        convened_by={"kind": "persona", "id": "persona-alpha"},
        participants=[
            {"persona_id": "persona-alpha", "role": "chair"},
            {"persona_id": "persona-beta", "role": "trading_peer"},
            {"persona_id": "persona-risk-officer", "role": "risk_reviewer"},
        ],
        evidence_refs=["facts:mt1:base"],
        new_evidence=[{"item_id": "facts:mt1:chair-new-1", "excerpt": "Intraday decay spike"}],
        iso_week="2026-W48",
    )
    mtg_id = created["meeting_id"]
    _tick(stack)
    detail = client.get_meeting(mtg_id)
    assert detail is not None
    assert detail["round"] == 3
    assert len(detail["rounds"]) == 3
    # persona-beta's position citing persona-alpha's pre-read was rejected in every round
    for r in detail["rounds"]:
        pids = [p["persona_id"] for p in r["positions"]]
        assert "persona-beta" not in pids
        assert "persona-alpha" in pids
    assert any(rp["persona_id"] == "persona-beta" for rp in detail["rejected_positions"])
    double.custom_citations_by_persona.clear()

    # 2. MT-4 synthesis with no testable causal hypothesis records no_testable_hypothesis
    double.synthesis_mode = "mt4_no_hypothesis"
    mt4_no_hyp = client.open_persona_meeting(
        meeting_type="MT-4",
        topic="MT-4 where outlier is pure luck",
        convened_by={"kind": "persona", "id": "persona-alpha"},
        attribution_record_id="attr-luck-only",
        participants=["persona-alpha", "persona-risk-officer", "persona-red-team"],
        iso_week="2026-W49",
    )
    _tick(stack)
    mt4_detail = client.get_meeting(mt4_no_hyp["meeting_id"])
    assert mt4_detail is not None
    assert mt4_detail["outcome"] == "no_testable_hypothesis"
    assert mt4_detail["synthesis"]["outcome"] == "no_testable_hypothesis"
    assert mt4_detail["synthesis"]["proposals"] == []

    # 3. Unreadable synthesis is recorded as REVIEW with no proposal; advisor/servant sponsor rejected
    double.synthesis_mode = "unreadable"
    rev_mtg = client.open_persona_meeting(
        meeting_type="MT-2",
        topic="Meeting with unreadable synthesis",
        convened_by={"kind": "persona", "id": "persona-alpha"},
        participants=["persona-alpha", "persona-risk-officer"],
        iso_week="2026-W50",
    )
    _tick(stack)
    rev_detail = client.get_meeting(rev_mtg["meeting_id"])
    assert rev_detail is not None
    assert rev_detail["outcome"] == "REVIEW"
    assert rev_detail["synthesis"]["outcome"] == "REVIEW"
    assert rev_detail["synthesis"]["proposals"] == []
    double.synthesis_mode = "normal"

    # 4. Advisor and servant cannot sponsor proposals
    double.custom_proposals = [
        {
            "proposal_id": "prop-bad-advisor-sponsor",
            "kind": "research_demand",
            "sponsor_persona_id": "agora-advisor-macro",
            "citations": ["facts:mt1:sponsor-test"],
            "payload": {"summary": "Advisor tried to sponsor"},
        },
        {
            "proposal_id": "prop-bad-servant-sponsor",
            "kind": "research_demand",
            "sponsor_persona_id": "agora-servant-u1",
            "citations": ["facts:mt1:sponsor-test"],
            "payload": {"summary": "Servant tried to sponsor"},
        },
        {
            "proposal_id": "prop-valid-agora-unsponsored",
            "kind": "agora_candidate_decision",
            "sponsor_persona_id": None,
            "citations": ["facts:mt1:sponsor-test"],
            "payload": {"summary": "Agora candidate decision without trading sponsor"},
        },
    ]
    sp_mtg = client.open_persona_meeting(
        meeting_type="MT-1",
        topic="Sponsor validation test",
        convened_by={"kind": "agora_user", "id": "trader-u1"},
        participants=[
            {"persona_id": "persona-alpha", "role": "chair"},
            {"persona_id": "agora-advisor-macro", "origin": "agora_advisor", "lifecycle_state": "consultable"},
            {"persona_id": "agora-servant-u1", "origin": "private_servant", "agora_user_id": "trader-u1"},
            {"persona_id": "persona-risk-officer", "role": "risk_reviewer"},
        ],
        evidence_refs=["facts:mt1:sponsor-test"],
        iso_week="2026-W51",
    )
    _tick(stack)
    sp_detail = client.get_meeting(sp_mtg["meeting_id"])
    assert sp_detail is not None
    kept_ids = [p["proposal_id"] for p in sp_detail["synthesis"]["proposals"]]
    assert kept_ids == ["prop-valid-agora-unsponsored"]
    assert len(sp_detail["synthesis"]["rejected_proposals"]) == 2
    double.custom_proposals = None


def test_both_consultation_classes_gate_panel_and_deliberative_with_c2_module(
    stack: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.persona import consult_triggers as triggers

    client: ConsultationServiceClient = stack["client"]
    dispatched_calls: list[dict[str, Any]] = []
    from services.consultation import meeting_outputs as actual_c2

    fake_c2 = SimpleNamespace(
        # Only the proposal seam is doubled here. Retain the actual action
        # contract so this older cross-class test exercises the same module API.
        read_meeting_actions=actual_c2.read_meeting_actions,
        dispatch_meeting_actions=actual_c2.dispatch_meeting_actions,
        review_meeting_actions=actual_c2.review_meeting_actions,
        MeetingOutputRoutingError=actual_c2.MeetingOutputRoutingError,
        dispatch_proposals=lambda meeting: [
            dispatched_calls.append(meeting)
            or {
                "proposal_id": p["proposal_id"],
                "downstream_target": "research_persona_demands",
                "downstream_id": f"demand-{p['proposal_id']}",
                "status": "queued_for_validation",
                "error": None,
            }
            for p in meeting["synthesis"]["proposals"]
        ],
        read_downstream_status=lambda proposal_id: {
            "status": "validated_in_research",
            "downstream_id": f"demand-{proposal_id}",
            "updated_at": "2026-11-16T14:00:00Z",
        },
    )
    monkeypatch.setitem(sys.modules, "services.consultation.meeting_outputs", fake_c2)

    # Class 1: Gate panel (persona_panel)
    req = triggers.required_consultation(
        triggers.DECISION_TRIAL_ADMISSION,
        "trial-admission-x",
        initiator_persona_id="persona-alpha",
        candidate_digest=triggers.candidate_digest("reg-cand-1", "sha256:" + "c" * 64),
    )
    assert req is not None
    panel_created = client.open_persona_panel(
        req,
        persona_id="persona-alpha",
        trace_id="trace-panel-class-1",
        evidence_refs=["ooda://packet-1", "reg-cand-1"],
    )

    # Class 2: Deliberative meeting (persona_meeting, MT-4)
    mt4_created = client.open_persona_meeting(
        meeting_type="MT-4",
        topic="Class 2 deliberative MT-4 alongside gate panel",
        convened_by={"kind": "persona", "id": "persona-alpha"},
        attribution_record_id="attr-class-2",
        participants=["persona-alpha", "persona-risk-officer", "persona-red-team"],
        iso_week="2026-W52",
    )

    res = _tick(stack)
    assert res["errors"] == [], res
    assert res["completed"] == 2, res

    # Gate panel published its memo and kept its protocol
    panel_memos = client.list_memos(request_id=panel_created["request_id"])
    assert len(panel_memos) == 1 and panel_memos[0]["status"] == "published"

    # Deliberative meeting called C2 dispatch_proposals and reflects live read_downstream_status
    assert len(dispatched_calls) == 1
    mt4_detail = client.get_meeting(mt4_created["meeting_id"])
    assert mt4_detail is not None
    prop = mt4_detail["synthesis"]["proposals"][0]
    assert prop["downstream"]["id"] == f"demand-{prop['proposal_id']}"
    assert prop["downstream"]["status"] == "validated_in_research"
    props_list = client.list_meeting_proposals(meeting_id=mt4_created["meeting_id"])
    assert props_list["items"][0]["downstream"]["status"] == "validated_in_research"


def test_mt4_output_transport_connection_error_records_failed_and_meeting_still_closes(
    stack: dict[str, Any],
) -> None:
    client: ConsultationServiceClient = stack["client"]

    def _refused_transport(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    with output_routing_context(
        transport=_refused_transport,
        store_path=stack["output_ledger_path"],
    ):
        created = client.open_persona_meeting(
            meeting_type="MT-4",
            topic="MT-4 with downstream research connection refused",
            convened_by={"kind": "persona", "id": "persona-alpha"},
            attribution_record_id="attr-conn-refused-1",
            participants=["persona-alpha", "persona-risk-officer", "persona-red-team"],
            iso_week="2026-W53",
        )
        res = _tick(stack)
        assert res["errors"] == [], res
        assert res["completed"] == 1, res

        mt4_detail = client.get_meeting(created["meeting_id"])
        assert mt4_detail is not None
        assert mt4_detail["status"] == "closed"
        prop = mt4_detail["synthesis"]["proposals"][0]
        assert prop["downstream"]["status"] == "failed"
        assert prop["downstream"]["id"] is None
        assert prop["downstream"]["target"] == "/api/research/persona-demands"
        assert "Connection refused" in str(prop["downstream"].get("error") or "")
        props_list = client.list_meeting_proposals(meeting_id=created["meeting_id"])
        assert props_list["items"][0]["downstream"]["status"] == "failed"
        assert props_list["items"][0]["downstream"]["id"] is None




@pytest.mark.parametrize("stack", ["real_ensure"], indirect=True)
def test_mt2_meeting_held_with_slow_gateway_and_concurrent_persona_ensure(
    stack: dict[str, Any],
) -> None:
    """Real executor + real adapter ensure; 0.6 s gateway calls vs a 3 s executor timeout.

    A concurrent persona agent ensure holds the shared agent registry lock for
    two gateway calls. Before the fix the first ensure alone needs four calls
    (2.4 s) plus the lock wait, exceeds the executor timeout, and the work item
    dead-letters after three attempts.
    """
    from integrations.openclaw.persona_agent_sync import agent_registry_lock

    double: _SlowGatewayDouble = stack["double"]
    created = open_persona_meeting(
        base_url=stack["api_url"], token=SERVICE_TOKEN, tenant_id=TENANT,
        meeting_type="MT-2", topic="Optimisation review on pending lessons",
        convened_by={"kind": "persona", "id": "persona-alpha"},
        participants=["persona-alpha", "persona-beta", "persona-risk-officer"],
        evidence_refs=["facts:MT-2:1"], idempotency_key="slow-gateway-mt2", iso_week="2026-W47",
    )
    meeting_id = created["meeting_id"]
    holding = threading.Event()

    def _persona_ensure() -> None:
        with agent_registry_lock():
            holding.set()
            double._gateway_call("config.get")
            double._gateway_call("config.get")

    writer = threading.Thread(target=_persona_ensure, daemon=True)
    writer.start()
    assert holding.wait(5)

    state = WorkflowStateStore(stack["cfg"].state_path)
    statuses: list[str] = []
    for _ in range(40):
        _tick(stack)
        item = state.get(tenant_id=TENANT, request_id=meeting_id)
        statuses.append(item["status"])
        assert item["status"] != "dead_letter", (statuses, item)
        if item["status"] == "completed":
            break
    writer.join(10)
    assert statuses[-1] == "completed", statuses
    item = state.get(tenant_id=TENANT, request_id=meeting_id)
    # In-progress holds use the uncapped provisioning-hold rule: never dead_letter.
    meeting = stack["client"].get_meeting(meeting_id)
    assert meeting["status"] == "closed" and meeting["rounds"]
    assert [a["id"] for a in double.entries if a["id"] != "main"]  # provisioned, then reused
    patched = [m for m, _ in double.log if m == "config.patch"]
    assert len(patched) == 3  # one write per persona, none repeated


# --- RC6 WP6.1: execution_state / dead_letter truth (hosted shapes 2026-11-20) ---

class _FakeMeetingStore:
    def __init__(self, rows):
        self._rows = rows

    def list_meetings(self):
        return list(self._rows)

    def get_meeting(self, meeting_id):
        return next((r for r in self._rows if r["meeting_id"] == meeting_id), None)


class _FakeWorkflowState:
    def __init__(self, items):
        self._items = items
        self.list_calls = 0

    def list_items(self, *, tenant_id, status=None):
        self.list_calls += 1
        return [i for i in self._items if i["tenant_id"] == tenant_id]

    def get(self, *, tenant_id, request_id):
        return next(
            (i for i in self._items if i["tenant_id"] == tenant_id and i["request_id"] == request_id),
            None,
        )


def _hosted_meeting(mid, mtype, topic, status="convened", tenant="t1"):
    return {
        "meeting_id": mid, "meeting_type": mtype, "topic": topic, "status": status,
        "round": 0, "tenant_id": tenant, "created_at": f"2026-11-19T00:00:0{mid[-1]}Z",
        "participants": [],
    }


def _hosted_fixture():
    meetings = [
        _hosted_meeting("m-1", "MT-1", "Pool evolution review for persona-alpha (2026-W47)"),
        _hosted_meeting("m-2", "MT-2", "Optimisation review for persona-beta: lessons:4"),
        _hosted_meeting("m-3", "MT-1", "Pool evolution review for persona-gamma (2026-W47)"),
        _hosted_meeting("m-4", "MT-2", "Optimisation review for persona-delta: lessons:2", status="closed"),
    ]
    wf = [
        {"tenant_id": "t1", "request_id": rid, "status": "dead_letter", "attempt_count": 3,
         "blocked_count": 3, "last_error": "provider timeout", "updated_at": 1763510400.0}
        for rid in ("m-1", "m-2")
    ] + [
        {"tenant_id": "other", "request_id": "m-3", "status": "dead_letter", "attempt_count": 3,
         "blocked_count": 3, "last_error": "x", "updated_at": 1763510400.0},
    ]
    return _FakeMeetingStore(meetings), _FakeWorkflowState(wf)


def test_list_hides_dead_letter_from_upcoming_with_count_single_read():
    st, wf = _hosted_fixture()
    out = meetings_mod.list_meetings_view(st, tenant_id="t1", status="upcoming", workflow_state=wf)
    assert [i["meeting_id"] for i in out["items"]] == ["m-3"]
    assert out["summary"]["dead_letter_count"] == 2
    assert wf.list_calls == 1  # no N+1; other-tenant row for m-3 must not leak


def test_list_include_failed_shows_execution_failed_state():
    st, wf = _hosted_fixture()
    out = meetings_mod.list_meetings_view(
        st, tenant_id="t1", status="upcoming", workflow_state=wf, include_failed=True
    )
    by_id = {i["meeting_id"]: i for i in out["items"]}
    assert set(by_id) == {"m-1", "m-2", "m-3"}
    assert by_id["m-1"]["effective_status"] == "execution_failed"
    assert by_id["m-1"]["status"] == "convened"
    es = by_id["m-1"]["execution_state"]
    assert es["status"] == "dead_letter" and es["attempt_count"] == 3
    assert es["max_attempts"] == 3 and es["last_error"] == "provider timeout"
    assert es["updated_at"].startswith("2025-11-1") or es["updated_at"]
    assert by_id["m-3"]["execution_state"] is None
    assert by_id["m-3"]["effective_status"] == "convened"
    assert out["summary"]["dead_letter_count"] == 0


def test_detail_carries_execution_state():
    st, wf = _hosted_fixture()
    d = meetings_mod.get_meeting_detail_view(st, tenant_id="t1", meeting_id="m-2", workflow_state=wf)
    assert d["effective_status"] == "execution_failed"
    assert d["execution_state"]["status"] == "dead_letter"
    d3 = meetings_mod.get_meeting_detail_view(st, tenant_id="t1", meeting_id="m-3", workflow_state=wf)
    assert d3["execution_state"] is None


def test_retry_after_blocked_writeback_reuses_recorded_memos_and_closes_mt1(
    stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hosted sequence: memo 201 + publish 200, writeback 403, retry (memo text differs) -> closed."""
    client: ConsultationServiceClient = stack["client"]
    double: _AdapterModelDouble = stack["double"]
    real_write = meetings_mod._write_meeting_memory
    calls = {"n": 0}

    def _write_once_refused(**kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            double.synthesis_mode = "normal"  # the retry synthesizes different memo text
            raise urllib.error.HTTPError(
                kwargs.get("memory_url") or "http://memory", 403, "Forbidden", {}, None
            )
        return real_write(**kwargs)

    monkeypatch.setattr(meetings_mod, "_write_meeting_memory", _write_once_refused)
    created = client.open_persona_meeting(
        meeting_type="MT-1",
        topic="Retry after blocked memory writeback",
        convened_by={"kind": "persona", "id": "persona-alpha"},
        participants=["persona-alpha", "persona-risk-officer"],
        iso_week="2026-W52",
    )
    mid = created["meeting_id"]
    double.synthesis_mode = "unreadable"  # first attempt's memo text differs from the retry's
    second = _tick(stack)
    assert second["blocked"] == 1 and second["completed"] == 1, second
    assert all("http_error=403" in e for e in second["errors"]), second
    detail = client.get_meeting(mid)
    assert detail["status"] == "closed" and detail["closed_at"]
    assert detail["round"] == 2
    assert detail["writebacks"], detail
    assert calls["n"] == 2
    memos = [
        m for m in _api_memos(stack, mid)
        if m["memo_type"] in {"committee_summary", "dissent"}
    ]
    # Never a second memo of a kind for the same request: the 409 reused the recorded record.
    kinds = [m["memo_type"] for m in memos]
    assert sorted(kinds) == ["committee_summary", "dissent"], kinds
    assert all(m["status"] == "published" for m in memos)


def _api_memos(stack: dict[str, Any], request_id: str) -> list[dict[str, Any]]:
    from services.consultation.workflow_executor import _api_get

    return _api_get(stack["cfg"], f"/api/consult/memos?request_id={request_id}")


def test_chair_declared_review_keeps_its_summary_and_empty_synthesis_keeps_the_unreadable_text() -> None:
    def build(raw: Any) -> dict[str, Any]:
        return meetings_mod.validate_and_build_synthesis(
            meeting_id="mtg-x", meeting_code="MT-1", spec={}, chair_persona_id="persona-alpha",
            convened_by={"kind": "persona", "id": "persona-alpha"},
            participants=[{"persona_id": "persona-alpha", "role": "chair"}],
            rounds=[{"positions": [
                {"persona_id": "persona-alpha", "stance": "request_more_research", "confidence": 0.5},
                {"persona_id": "persona-risk-officer", "stance": "request_more_research", "confidence": 0.5},
            ]}],
            raw_synthesis=raw, allowed_case_ids=set(), chair_preread_ids=set(),
        )

    declared = build({"outcome": "REVIEW", "summary": "Both stances request more research."})
    assert declared["outcome"] == "REVIEW" and declared["summary"] == "Both stances request more research."
    assert declared["proposals"] == [] and declared["tally"]["by_stance"] == {"request_more_research": 2}
    for raw in (None, {}, {"unreadable": True}, {"outcome": "REVIEW"}):
        assert "empty or unreadable" in build(raw)["summary"]


# --- MEETING-OPERATOR-ROSTER-SUBJECT-REF-20261120 ---------------------------

_ROSTER_DIR = {
    "persona-2448c7053e33ea48da47": {"metadata": {"trading": True}},
    "persona-alpha": {"metadata": {"trading": True}},
}


def _roster(subject_ref, *, convened_by=None, participants=None):
    spec = meetings_mod.resolve_meeting_type_spec("MT-1")
    return meetings_mod.resolve_and_validate_roster(
        spec=spec,
        convened_by=convened_by or {"kind": "operator", "id": "op-1"},
        raw_participants=participants,
        subject_ref=subject_ref,
        attribution_record=None,
        persona_directory=_ROSTER_DIR,
    )


@pytest.mark.parametrize(
    "ref",
    ["persona:persona-2448c7053e33ea48da47", "persona-2448c7053e33ea48da47"],
)
def test_operator_default_roster_chair_is_bare_persona_id(ref):
    roster, chair = _roster(ref)
    assert chair == "persona-2448c7053e33ea48da47"
    assert roster[0]["persona_id"] == "persona-2448c7053e33ea48da47"
    assert all(":" not in p["persona_id"] for p in roster)


@pytest.mark.parametrize(
    "ref,reason",
    [
        ("persona:persona-unknown", "subject_persona_not_found"),
        ("persona:bad id:x", "invalid_subject_persona"),
        ("persona:", "invalid_subject_persona"),
    ],
)
def test_operator_default_roster_refuses_unknown_subject_persona(ref, reason):
    with pytest.raises(meetings_mod.MeetingRefusedError) as exc:
        _roster(ref)
    assert exc.value.reason == reason
    assert 400 <= exc.value.status_code < 500


def test_persona_convened_and_explicit_participants_unchanged():
    roster, chair = _roster(
        "persona:persona-unknown",
        convened_by={"kind": "persona", "id": "persona-alpha"},
    )
    assert chair == "persona-alpha"
    roster, chair = _roster(
        "persona:persona-unknown",
        participants=[{"persona_id": "persona-alpha", "role": "chair"}],
    )
    assert chair == "persona-alpha"


@pytest.mark.parametrize("ref", ["trader:t1", "agora_user:u1", "user:u1"])
def test_other_subject_ref_kinds_unchanged(ref):
    roster, chair = _roster(ref)
    # directory-derived default roster (sorted), not the subject_ref path
    assert chair == "persona-2448c7053e33ea48da47"


def test_preread_memory_refusal_is_named_and_does_not_block(monkeypatch):
    import urllib.error
    import integrations.openclaw.persona_memory_bridge as bridge
    from services.consultation.meetings import build_participant_pre_read

    calls = []

    def refuse(url, **kw):
        calls.append(kw)
        raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)

    monkeypatch.setattr(bridge, "fetch_canonical_memory", refuse)
    monkeypatch.delenv("CONSULTATION_MEMORY_READ_TOKEN_FILE", raising=False)
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", "")
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "")
    refusals: dict = {}
    out = build_participant_pre_read(
        refusals=refusals, meeting_id="m1", tenant_id=TENANT, topic="t", memory_url="http://memory.invalid",
        participants=[{"persona_id": "persona-a", "role": "r", "style": "s", "origin": "o"}])
    assert refusals == {"persona-a": "memory_read_refused:HTTPError:http_403"}
    assert out[0]["entries"] and "memory_read_refusal" not in out[0]  # round proceeds; request content stable
    assert calls[0]["actor_id"] and calls[0]["actor_roles"]


def test_preread_runs_concurrently_with_one_slow_participant_and_unchanged_refusals(monkeypatch):
    import threading
    import urllib.error
    import integrations.openclaw.persona_memory_bridge as bridge
    from services.consultation.meetings import build_participant_pre_read

    # Event proof of concurrency: every fetch holds until all four are in flight at once.
    # A sequential pre-read never gets a second fetch in flight, so the event stays unset,
    # the wait below expires (not asserted) and the in-flight peak assertion fails.
    in_flight = {"now": 0, "peak": 0}
    guard = threading.Lock()
    all_in_flight = threading.Event()

    def fetch(url, **kw):
        pid = kw["persona_id"]
        with guard:
            in_flight["now"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
            if in_flight["now"] == 4:
                all_in_flight.set()
        all_in_flight.wait(timeout=3.0)
        with guard:
            in_flight["now"] -= 1
        if pid == "persona-refused":
            raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)
        return {"hits": [{"type": "persona", "relevance_score": 1.0,
                          "entry": {"memory_id": f"canon-{pid}", "persona_id": pid,
                                    "relevance_scope": "persona_and_committee",
                                    "content": {"summary": f"memory {pid}"}}}]}

    monkeypatch.setattr(bridge, "fetch_canonical_memory", fetch)
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", "")
    monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "")
    refusals: dict = {}
    participants = [{"persona_id": pid, "role": "r", "style": "s", "origin": "o"}
                    for pid in ("persona-slow", "persona-a", "persona-refused", "persona-b")]
    out = build_participant_pre_read(
        refusals=refusals, meeting_id="m1", tenant_id=TENANT, topic="t",
        memory_url="http://memory.invalid", participants=participants)
    assert in_flight["peak"] == 4 and all_in_flight.is_set()
    assert [r["persona_id"] for r in out] == [p["persona_id"] for p in participants]
    assert refusals == {"persona-refused": "memory_read_refused:HTTPError:http_403"}
    assert out[1]["entry_ids"] == ["canon-persona-a"]
    assert out[2]["entry_ids"] == ["preread:persona-refused:1"]


# --- CONSULTATION-WRITEBACK-PROBE-AND-PERSONA-DIRECTORY-20261120 ------------

_DIR_SECRET = "directory-read-test-secret"


def _persona_owner_over_urlopen(monkeypatch, tmp_path, *, token_file_roles):
    """Real persona owner (strict auth) behind urllib.request.urlopen."""
    import io
    import urllib.error
    from fastapi.testclient import TestClient
    from services.persona.write_owner import (
        CreatePersonaRequest, PersistentPersonaOwner, create_app)
    from services.runtime_auth_inbound import encode_jwt_hs256

    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", _DIR_SECRET)
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", _DIR_SECRET)
    store = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    store.create(CreatePersonaRequest(
        actor_id="operator-bff", persona_id="persona-2448c7053e33ea48da47", name="Trader",
        mandate="m", strategy_family="f", tenant_id="tenant-dev", metadata={"trading": True}))
    client = TestClient(create_app(store), raise_server_exceptions=False)
    token = encode_jwt_hs256(
        {"sub": "pantheon-dev-consultation-persona-directory-reader", "roles": token_file_roles,
         "tenant_id": "tenant-dev", "allowed_tenants": ["tenant-dev"], "exp": 4102444800},
        secret=_DIR_SECRET)
    token_file = tmp_path / "directory.token"
    token_file.write_text(token + "\n")
    monkeypatch.setenv("PANTHEON_PERSONA_API_URL", "http://persona:8002")
    monkeypatch.setenv("CONSULTATION_PERSONA_DIRECTORY_READ_TOKEN_FILE", str(token_file))
    for name in ("PANTHEON_PERSONA_SERVICE_TOKEN", "PERSONA_SERVICE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    requests = []

    def urlopen(req, timeout=None):
        path = req.full_url.split("persona:8002", 1)[1]
        requests.append(path)
        res = client.get(path, headers={k: v for k, v in req.header_items()})
        if res.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, res.status_code, "err", {}, io.BytesIO(b""))

        class _Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return res.content
        return _Resp()

    monkeypatch.setattr(meetings_mod.urllib.request, "urlopen", urlopen)
    return token, requests


@pytest.mark.parametrize("ref", ["persona-2448c7053e33ea48da47", "persona:persona-2448c7053e33ea48da47"])
def test_operator_subject_ref_resolves_roster_with_issued_directory_credential(
        monkeypatch, tmp_path, ref):
    _, requests = _persona_owner_over_urlopen(monkeypatch, tmp_path, token_file_roles=["viewer"])
    spec = meetings_mod.resolve_meeting_type_spec("MT-1")
    roster, chair = meetings_mod.resolve_and_validate_roster(
        spec=spec, convened_by={"kind": "operator", "id": "op-1"}, raw_participants=None,
        subject_ref=ref, attribution_record=None, tenant_id="tenant-dev")
    assert chair == "persona-2448c7053e33ea48da47" and requests == ["/api/personas"]
    assert roster[0]["persona_id"] == chair


@pytest.mark.parametrize("roles", [["persona_pool_reader"], ["consultation-svc"]])
def test_unreadable_directory_is_refused_by_name_not_empty_or_not_found(monkeypatch, tmp_path, roles):
    token, _ = _persona_owner_over_urlopen(monkeypatch, tmp_path, token_file_roles=roles)
    spec = meetings_mod.resolve_meeting_type_spec("MT-1")
    with pytest.raises(meetings_mod.MeetingRefusedError) as exc:
        meetings_mod.resolve_and_validate_roster(
            spec=spec, convened_by={"kind": "operator", "id": "op-1"}, raw_participants=None,
            subject_ref="persona:persona-2448c7053e33ea48da47", attribution_record=None,
            tenant_id="tenant-dev")
    assert exc.value.reason == "persona_directory_unavailable"
    assert exc.value.reason != "subject_persona_not_found"
    assert token not in exc.value.detail and token not in str(exc.value)


def test_directory_unconfigured_or_unreachable_is_refused_by_name(monkeypatch):
    monkeypatch.delenv("PANTHEON_PERSONA_API_URL", raising=False)
    monkeypatch.delenv("PERSONA_API_URL", raising=False)
    spec = meetings_mod.resolve_meeting_type_spec("MT-1")
    with pytest.raises(meetings_mod.MeetingRefusedError) as exc:
        meetings_mod.resolve_and_validate_roster(
            spec=spec, convened_by={"kind": "operator", "id": "op-1"}, raw_participants=None,
            subject_ref="persona:persona-2448c7053e33ea48da47", attribution_record=None,
            tenant_id="tenant-dev")
    assert exc.value.reason == "persona_directory_unavailable" and exc.value.status_code == 503
    monkeypatch.setenv("PANTHEON_PERSONA_API_URL", "http://persona:8002")
    monkeypatch.setattr(meetings_mod.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    with pytest.raises(meetings_mod.MeetingRefusedError) as exc:
        meetings_mod._fetch_persona_directory("tenant-dev")
    assert exc.value.reason == "persona_directory_unavailable"


# --- MEETING-CASE-FILE-RESOLVES-MEMBER-FACTS-20261120 ------------------------

def test_unresolvable_ref_stays_in_meeting_case_file_with_named_unavailable_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.knowledge import case_file as cf

    ref = "artifact-missing-404"

    def _not_found(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path.startswith("/api/registry/entries/"):
            raise cf.OwnerUnavailable("http_404:not_found")
        if path.endswith("/strategy-pool"):
            return {"pool_version": 4, "members": []}
        return {}

    monkeypatch.setattr(cf, "http_json", _not_found)
    owners = cf.Owners(
        registry=cf.OwnerEndpoint("http://registry"),
        pool=cf.OwnerEndpoint("http://persona"),
    )
    case_file, items, _ = meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-unresolvable-1",
        meeting_code="MT-1",
        topic="Pool evolution review",
        subject_ref="persona:persona-2448c7053e33ea48da47",
        evidence_refs=[ref],
        attribution_record_id=None,
        attribution_record=None,
        supplied_case_file=None,
        tenant_id=TENANT,
        owners=owners,
    )
    reg_items = [i for i in items if i["source_id"] == ref]
    assert len(reg_items) == 1
    item = reg_items[0]
    assert item["status"] == "unavailable"
    assert item["unavailable_reason"] == "http_404:not_found"
    assert item["excerpt"] != ref
    assert f"Evidence {ref}" not in item["excerpt"]
    parsed_excerpt = json.loads(item["excerpt"])
    assert parsed_excerpt["ref"] == ref
    assert parsed_excerpt["status"] == "unavailable"
    assert "http_404:not_found" in parsed_excerpt["unavailable_reason"]
    assert {
        "owner": f"registry:{ref}",
        "reason": "http_404:not_found",
    } in case_file["groups"]["facts"]["unavailable"]


def test_private_persona_memory_never_enters_meeting_case_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.knowledge import case_file as cf

    pid = "persona-2448c7053e33ea48da47"

    def _memory_with_private(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path.startswith("/api/memory/retrieve"):
            return {
                "hits": [
                    {
                        "type": "persona",
                        "relevance_score": 2.0,
                        "entry": {
                            "memory_id": "pmem-secret-1",
                            "persona_id": pid,
                            "relevance_scope": "persona_private",
                            "content": {"summary": "private secret sizing note"},
                        },
                    },
                    {
                        "type": "persona",
                        "relevance_score": 1.0,
                        "entry": {
                            "memory_id": "pmem-committee-1",
                            "persona_id": pid,
                            "relevance_scope": "persona_and_committee",
                            "content": {"summary": "shared committee lesson"},
                        },
                    },
                ]
            }
        if path.endswith("/strategy-pool"):
            return {"pool_version": 4, "members": []}
        return {}

    monkeypatch.setattr(cf, "http_json", _memory_with_private)
    owners = cf.Owners(
        pool=cf.OwnerEndpoint("http://persona"),
        memory=cf.OwnerEndpoint("http://memory", "tok"),
    )
    case_file, items, _ = meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-priv-check",
        meeting_code="MT-1",
        topic="Pool evolution review",
        subject_ref=f"persona:{pid}",
        evidence_refs=[],
        attribution_record_id=None,
        attribution_record=None,
        supplied_case_file=None,
        tenant_id=TENANT,
        owners=owners,
    )
    lesson_ids = {i["source_id"] for i in case_file["groups"]["lessons"]["items"]}
    assert "pmem-committee-1" in lesson_ids
    assert "pmem-secret-1" not in lesson_ids
    assert "private secret sizing note" not in json.dumps(case_file)
    assert all(i.get("relevance_scope") != "persona_private" for i in items)

    for bad_kw in (
        {"evidence_refs": [{"item_id": "p1", "relevance_scope": "persona_private", "excerpt": "secret"}]},
        {"supplied_case_file": {"items": [{"item_id": "p2", "memory_layer": "persona_private", "excerpt": "secret"}]}},
    ):
        with pytest.raises(meetings_mod.MeetingRefusedError) as exc:
            meetings_mod.compose_meeting_case_file(
                meeting_id="mtg-priv-refused",
                meeting_code="MT-1",
                topic="Pool evolution review",
                subject_ref=f"persona:{pid}",
                evidence_refs=bad_kw.get("evidence_refs", []),
                attribution_record_id=None,
                attribution_record=None,
                supplied_case_file=bad_kw.get("supplied_case_file"),
                tenant_id=TENANT,
                owners=owners,
            )
        assert exc.value.reason == "private_memory_forbidden"


def test_hosted_shape_mt1_resolves_member_facts_pool_v4_and_zero_observation_book_into_participant_prompts(
    stack: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.knowledge import case_file as cf

    client: ConsultationServiceClient = stack["client"]
    double: _AdapterModelDouble = stack["double"]
    pid = "persona-2448c7053e33ea48da47"
    ref = "artifact-persona-paper-039ad01f8bcd2b4aa466"
    binding_id = "pcb-persona-paper-039ad01f8bcd2b4aa466"

    hosted_entry = {
        "registry_id": ref,
        "artifact_type": "execution_bundle",
        "strategy_id": "strategy-persona-039ad01f8bcd2b4aa466",
        "version": "1.0.0",
        "artifact_state": "approved",
        "owner_tenant": TENANT,
        "metadata": {
            "market": "TW",
            "tenant_id": TENANT,
            "persona_id": pid,
            "execution_context": "paper",
            "persona_capital_binding_id": binding_id,
            "strategy_artifact": {
                "artifact_id": ref,
                "strategy_id": "strategy-persona-039ad01f8bcd2b4aa466",
                "version": "1.0.0",
                "strategy_logic": {
                    "kind": "close_to_close_momentum",
                    "positive_action": "BUY",
                    "non_positive_action": "SELL",
                    "lookback_parameter": "lookback_bars",
                    "threshold_parameter": "momentum_threshold",
                },
                "parameters": {
                    "market": "TW",
                    "symbols": ["2330.TWSE"],
                    "data_source": "source-ingest:tw_price_daily",
                    "bar_frequency": "1d",
                    "lookback_bars": 2,
                    "momentum_threshold": 0.0,
                    "order_quantity": 1,
                    "quantity_type": "SHARES",
                    "zero_momentum_action": "SELL",
                    "strength_scale_k": 1.0,
                    "strength_floor_momentum": 0.01,
                },
            },
        },
    }
    hosted_pool = {
        "schema_version": "persona_strategy_pool.v1",
        "tenant_id": TENANT,
        "persona_id": pid,
        "pool_version": 4,
        "change_reason": "paper pool reweight: refused; virtual_book_source_missing",
        "members": [
            {
                "artifact_ref": ref,
                "stage": "active",
                "risk_weight": 1.0,
                "baseline_ref": "apv-persona-paper-artifact-039ad01f8bcd2b4aa466",
                "checksum": "sha256:" + "a" * 64,
            }
        ],
        "decision": {
            "action": "reweight",
            "status": "refused",
            "reasons": ["virtual_book_source_missing"],
            "health": {
                "window_trading_days": 20,
                "demand_reasons": ["health_inputs_unknown"],
                "effective_bets": {
                    "status": "unknown",
                    "value": None,
                    "reason": "health_window_missing_or_invalid",
                },
            },
        },
    }
    hosted_telemetry = {
        "summaries": [
            {
                "runtime_id": "rt-persona-paper-039ad01f8bcd2b4aa466",
                "tenant_id": TENANT,
                "deployment_stage": "paper",
                "persona_capital_binding_id": binding_id,
                "member_virtual_books": [
                    {
                        "member_id": ref,
                        "artifact_id": ref,
                        "version": "1.0.0",
                        "observation_count": 0,
                        "total_return": 0.0,
                        "sharpe_ratio": None,
                        "sharpe_undefined_reason": "insufficient_or_constant_returns",
                        "max_drawdown": 0.0,
                        "marks_complete": False,
                        "as_of": None,
                    }
                ],
            }
        ]
    }

    real_http_json = cf.http_json

    def _owner_double(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path == f"/api/registry/entries/{ref}":
            return hosted_entry
        if path == f"/api/personas/{pid}/strategy-pool":
            return hosted_pool
        if path == f"/api/personas/{pid}/strategy-pool/versions":
            return {"versions": [hosted_pool], "refusals": []}
        if path == "/api/telemetry/runtime-summaries":
            return hosted_telemetry
        return real_http_json(endpoint, path, **kwargs)

    monkeypatch.setenv("PANTHEON_TELEMETRY_API_URL", stack["adapter_url"])
    monkeypatch.setattr(cf, "http_json", _owner_double)

    double.calls.clear()
    created = client.open_persona_meeting(
        meeting_type="MT-1",
        topic=f"Pool evolution review for {pid} (2026-W47)",
        convened_by={"kind": "persona", "id": pid},
        subject_ref=f"persona:{pid}",
        participants=[pid, "persona-risk-officer"],
        evidence_refs=[ref],
        iso_week="2026-W47",
    )
    mtg_id = created["meeting_id"]
    tick_res = _tick(stack)
    assert tick_res["errors"] == [], tick_res
    assert tick_res["completed"] == 1, tick_res

    detail = client.get_meeting(mtg_id)
    assert detail is not None and detail["status"] == "closed"
    fact_items = {i["kind"]: i for i in detail["case_file"]["groups"]["facts"]["items"]}
    assert {"registry_entry", "strategy_pool", "member_virtual_book"} <= set(fact_items)

    mtg_calls = [c for c in double.calls if c["request_id"] == mtg_id]
    assert len(mtg_calls) == 5  # 2 participants x 2 rounds + 1 chair synthesis
    for call in mtg_calls:
        prompt = call["prompt"]
        # Registry entry resolved facts: strategy family, approved scope, rule parameters
        assert "close_to_close_momentum" in prompt
        assert '"approved_scope":"paper"' in prompt
        assert '"lookback_bars":2' in prompt
        assert '"2330.TWSE"' in prompt
        # Pool version 4 membership and weights + pool health unavailable reason
        assert '"pool_version":4' in prompt
        assert '"risk_weight":1.0' in prompt
        assert "virtual_book_source_missing" in prompt
        assert "health_window_missing_or_invalid" in prompt
        # Virtual book with zero observations + unavailable reason
        assert '"observation_count":0' in prompt
        assert "zero_observations:insufficient_or_constant_returns" in prompt


def test_chair_synthesis_records_why_empty_or_unreadable_cause_on_meeting(
    tmp_path: Path,
) -> None:
    store = ConsultationStore(str(tmp_path / "synth_causes"))
    wf_state = WorkflowStateStore(tmp_path / "synth_causes.sqlite3")

    def _run_with_synth_behavior(idx: int, synth_fn: Any) -> dict[str, Any]:
        created, _ = meetings_mod.convene_persona_meeting(
            store=store,
            workflow_state=wf_state,
            tenant_id=TENANT,
            payload={
                "meeting_type": "MT-1",
                "topic": f"Synthesis cause test {idx}",
                "convened_by": {"kind": "persona", "id": "persona-alpha"},
                "participants": ["persona-alpha", "persona-risk-officer"],
                "iso_week": f"2026-W{10 + idx}",
            },
        )
        mid = created["meeting_id"]

        class _Prov:
            def obtain(self, *, tenant_id: str, request: Mapping[str, Any], participant_scope: str = "") -> Any:
                if participant_scope.endswith(":synthesis"):
                    return synth_fn(mid)
                cid = request["case_file"]["groups"]["facts"]["items"][0]["item_id"]
                return SimpleNamespace(
                    summary="round position",
                    recommendation="request_more_research",
                    confidence=0.7,
                    event_content={
                        "stance": "request_more_research",
                        "confidence": 0.7,
                        "citations": [cid],
                        "claims": [{"claim": "need facts", "evidence_refs": [cid]}],
                    },
                    evidence=[{"id": cid, "evidence_type": "meeting_evidence", "link": f"artifact://{mid}/{cid}"}],
                )

        return meetings_mod.execute_persona_meeting(
            store=store,
            meeting_id=mid,
            tenant_id=TENANT,
            provider=_Prov(),
        )

    # 1. Model output missing
    m_missing = _run_with_synth_behavior(
        1,
        lambda _mid: (_ for _ in ()).throw(RuntimeError("OpenClaw persona agent did not complete")),
    )
    assert m_missing["outcome"] == "REVIEW"
    assert m_missing["synthesis"]["unreadable_reason"] == "model_output_missing"
    assert m_missing["synthesis_unreadable_reason"] == "model_output_missing"
    assert "model_output_missing" in m_missing["synthesis"]["summary"]

    # 2. Parse failure with raw length
    m_parse = _run_with_synth_behavior(
        2,
        lambda _mid: (_ for _ in ()).throw(json.JSONDecodeError("Expecting value", "NOT-VALID-JSON", 0)),
    )
    assert m_parse["outcome"] == "REVIEW"
    assert m_parse["synthesis"]["unreadable_reason"] == "parse_failure (raw_length=14)"
    assert m_parse["synthesis_unreadable_reason"] == "parse_failure (raw_length=14)"
    assert "parse_failure (raw_length=14)" in m_parse["synthesis"]["summary"]

    # 3. Timeout
    m_timeout = _run_with_synth_behavior(
        3,
        lambda _mid: (_ for _ in ()).throw(TimeoutError("provider transport timed out after 30s")),
    )
    assert m_timeout["outcome"] == "REVIEW"
    assert m_timeout["synthesis"]["unreadable_reason"] == "timeout"
    assert m_timeout["synthesis_unreadable_reason"] == "timeout"
    assert "timeout" in m_timeout["synthesis"]["summary"]

    # 4. Real HttpContributionProvider with 1700-char invalid JSON preserves JSONDecodeError cause & raw_length=1700 (not 36)
    import io

    def _run_with_http_provider(idx: int, urlopen_fn: Any, monkeypatch_obj: Any) -> dict[str, Any]:
        created, _ = meetings_mod.convene_persona_meeting(
            store=store,
            workflow_state=wf_state,
            tenant_id=TENANT,
            payload={
                "meeting_type": "MT-1",
                "topic": f"HTTP provider synthesis cause test {idx}",
                "convened_by": {"kind": "persona", "id": "persona-alpha"},
                "participants": ["persona-alpha", "persona-risk-officer"],
                "iso_week": f"2026-W{20 + idx}",
            },
        )
        mid = created["meeting_id"]
        cid = created["case_file"]["groups"]["facts"]["items"][0]["item_id"]

        def _fake_urlopen(req: urllib.request.Request, timeout: float = 10.0) -> Any:
            if req.full_url.endswith("/agents/ensure"):
                body = json.loads((req.data or b"{}").decode("utf-8"))
                raw_bytes = json.dumps(
                    {
                        "status": "ready",
                        "tenant_id": body.get("tenant_id"),
                        "persona_id": body.get("persona_id"),
                    }
                ).encode("utf-8")
            else:
                envelope = json.loads((req.data or b"{}").decode("utf-8"))
                inner_req = envelope.get("request") or {}
                part = inner_req.get("participant") or {}
                if part.get("round") == "synthesis":
                    raw_bytes = urlopen_fn(mid, cid)
                else:
                    raw_bytes = json.dumps(
                        {
                            "contribution_id": f"c-{mid}-{part.get('persona_id')}-{part.get('round')}",
                            "tenant_id": TENANT,
                            "request_id": mid,
                            "participant_type": "persona",
                            "participant_ref": str(part.get("persona_id") or "persona-alpha"),
                            "summary": "round position",
                            "recommendation": "request_more_research",
                            "confidence": 0.7,
                            "event_type": "persona_contribution",
                            "event_content": {
                                "stance": "request_more_research",
                                "confidence": 0.7,
                                "citations": [cid],
                                "claims": [{"claim": "need facts", "evidence_refs": [cid]}],
                            },
                            "evidence": [{"id": cid, "evidence_type": "meeting_evidence", "link": f"artifact://{mid}/{cid}"}],
                            "findings": [],
                        }
                    ).encode("utf-8")

            class _Resp:
                def __enter__(self) -> "_Resp":
                    return self

                def __exit__(self, *args: Any) -> bool:
                    return False

                def read(self) -> bytes:
                    return raw_bytes

            return _Resp()

        import services.consultation.provider as prov_mod

        monkeypatch_obj.setattr(prov_mod.urllib.request, "urlopen", _fake_urlopen)
        http_prov = HttpContributionProvider(
            endpoint="http://provider.invalid/api/openclaw-adapter/consultation/contributions",
            bearer_token="tok",
            service_actor="consultation-workflow-executor",
            timeout_seconds=5.0,
        )
        return meetings_mod.execute_persona_meeting(
            store=store,
            meeting_id=mid,
            tenant_id=TENANT,
            provider=http_prov,
        )

    mp = pytest.MonkeyPatch()
    try:
        m_http_invalid_json = _run_with_http_provider(
            1,
            lambda _mid, _cid: ("x" * 1700).encode("utf-8"),
            mp,
        )
        assert m_http_invalid_json["outcome"] == "REVIEW"
        assert m_http_invalid_json["synthesis"]["unreadable_reason"] == "parse_failure (raw_length=1700)"
        assert m_http_invalid_json["synthesis_unreadable_reason"] == "parse_failure (raw_length=1700)"
        assert "raw_length=36" not in m_http_invalid_json["synthesis"]["summary"]

        # 5. Real HttpContributionProvider with missing summary is classified as model_output_missing (not parse_failure)
        m_http_missing_summary = _run_with_http_provider(
            2,
            lambda mid, cid: json.dumps(
                {
                    "contribution_id": f"c-{mid}-synth",
                    "tenant_id": TENANT,
                    "request_id": mid,
                    "participant_type": "persona",
                    "participant_ref": "persona-alpha",
                    "summary": "",
                    "recommendation": "request_more_research",
                    "confidence": 0.7,
                    "event_type": "persona_contribution",
                    "event_content": {"synthesis": {"outcome": "completed_no_proposal", "proposals": []}},
                    "evidence": [{"id": cid, "evidence_type": "meeting_evidence", "link": f"artifact://{mid}/{cid}"}],
                    "findings": [],
                }
            ).encode("utf-8"),
            mp,
        )
        assert m_http_missing_summary["outcome"] == "REVIEW"
        assert m_http_missing_summary["synthesis"]["unreadable_reason"] == "model_output_missing"
        assert m_http_missing_summary["synthesis_unreadable_reason"] == "model_output_missing"

        # 6. An envelope summary cannot repair malformed proposals.
        m_http_missing_synth_summary = _run_with_http_provider(
            3,
            lambda mid, cid: json.dumps(
                {
                    "contribution_id": f"c-{mid}-synth",
                    "tenant_id": TENANT,
                    "request_id": mid,
                    "participant_type": "persona",
                    "participant_ref": "persona-alpha",
                    "summary": "top-level turn summary",
                    "recommendation": "request_more_research",
                    "confidence": 0.7,
                    "event_type": "persona_contribution",
                    "event_content": {"synthesis": {"outcome": "completed_no_proposal"}},
                    "evidence": [{"id": cid, "evidence_type": "meeting_evidence", "link": f"artifact://{mid}/{cid}"}],
                    "findings": [],
                }
            ).encode("utf-8"),
            mp,
        )
        assert m_http_missing_synth_summary["outcome"] == "REVIEW"
        assert m_http_missing_synth_summary["synthesis"]["unreadable_reason"] == "parse_failure (raw_length=unknown)"
        assert m_http_missing_synth_summary["synthesis_unreadable_reason"] == "parse_failure (raw_length=unknown)"

        # 7. Real HttpContributionProvider with wrapped URLError(TimeoutError) is classified as timeout
        m_http_timeout = _run_with_http_provider(
            4,
            lambda _mid, _cid: (_ for _ in ()).throw(urllib.error.URLError(TimeoutError("read timed out"))),
            mp,
        )
        assert m_http_timeout["outcome"] == "REVIEW"
        assert m_http_timeout["synthesis"]["unreadable_reason"] == "timeout"
        assert m_http_timeout["synthesis_unreadable_reason"] == "timeout"

        # Untrusted or explicitly failed envelopes never gain authority from a
        # substantive public summary. Exercise the real HTTP provider contract.
        cases = [
            ({'event_content': {'synthesis': {}}}, 'REVIEW'),
            ({'event_content': {'synthesis': 'invalid'}}, 'REVIEW'),
            ({'event_content': {'synthesis': {'proposals': {}, 'outcome': 'completed_no_proposal'}}}, 'REVIEW'),
            ({'event_content': {'synthesis': {'proposals': [], 'summary': 17}}}, 'REVIEW'),
            ({'event_content': {'synthesis': {'proposals': [], 'unreadable': True}}}, 'REVIEW'),
            ({'event_content': {'unreadable': True, 'synthesis': {'proposals': []}}}, 'REVIEW'),
            ({'event_content': {'synthesis': {'proposals': [], 'failure_reason': 'model_output_missing'}}}, 'REVIEW'),
            ({'event_content': {'synthesis': {'proposals': [], 'error': 'failed'}}}, 'REVIEW'),
            ({'event_content': {'outcome': 'REVIEW', 'synthesis': {'proposals': [],
                 'outcome': 'completed_no_proposal', 'actions': [_adopted_action()]}}}, 'REVIEW'),
            ({'event_content': {'synthesis': {'proposals': [], 'outcome': 'REVIEW',
                 'actions': [_adopted_action()]}}}, 'REVIEW'),
            ({'participant_ref': 'persona-other'}, 'REVIEW'),
            ({'participant_type': 'committee'}, 'REVIEW'),
            ({'tenant_id': 'tenant-other'}, 'REVIEW'),
            ({'request_id': 'meeting-other'}, 'REVIEW'),
            ({'event_content': {'synthesis': {'proposals': [], 'outcome': 'completed_no_proposal',
                 'action_reviews': 'malformed'}}}, 'completed_no_proposal'),
        ]
        for idx, (overrides, outcome) in enumerate(cases, 5):
            def payload(mid, cid):
                return json.dumps({
                    'contribution_id': f'c-{mid}-synth', 'tenant_id': TENANT, 'request_id': mid,
                    'participant_type': 'persona', 'participant_ref': 'persona-alpha',
                    'summary': 'Qualified outer public summary', 'recommendation': 'request_more_research',
                    'event_content': {'synthesis': {'proposals': [], 'outcome': 'completed_no_proposal'}},
                    'evidence': [{'id': cid, 'evidence_type': 'meeting_evidence', 'link': f'artifact://{mid}/{cid}'}],
                    **overrides,
                }).encode()
            closed = _run_with_http_provider(idx, payload, mp)
            assert closed['synthesis']['outcome'] == outcome, overrides
            assert not closed['synthesis']['proposals']
            assert not closed['synthesis']['actions'] and not closed['synthesis']['action_reviews']
            if outcome == 'completed_no_proposal':
                assert {'reason': 'action_reviews_must_be_bounded_list'} in closed['synthesis']['rejected_actions']
            nested = overrides.get('event_content', {}).get('synthesis')
            if isinstance(nested, dict) and nested.get('outcome') == 'REVIEW':
                assert closed['synthesis']['summary'] == 'Qualified outer public summary'
    finally:
        mp.undo()


def test_execute_preserves_explicit_evidence_and_supplied_facts_and_migrates_only_legacy_placeholders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.knowledge import case_file as cf

    def _owner_404(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path == "/api/registry/entries/legacy-member-1":
            return {
                "registry_id": "legacy-member-1",
                "strategy_id": "momentum",
                "artifact_type": "execution_bundle",
                "artifact_state": "approved",
                "approved_scope": "paper",
            }
        if path.startswith("/api/registry/entries/"):
            raise cf.OwnerUnavailable("http_404")
        if path.endswith("/strategy-pool"):
            return {"pool_version": 4, "members": []}
        return {}

    monkeypatch.setattr(cf, "http_json", _owner_404)
    monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", "http://registry.invalid")

    store = ConsultationStore(str(tmp_path / "preserve_case"))
    wf_state = WorkflowStateStore(tmp_path / "preserve_case.sqlite3")

    # 1. Convene with explicit evidence_ref with real excerpt + supplied case_file fact, then execute
    created, _ = meetings_mod.convene_persona_meeting(
        store=store,
        workflow_state=wf_state,
        tenant_id=TENANT,
        persona_directory={},
        payload={
            "meeting_type": "MT-1",
            "topic": "Explicit and supplied preservation test",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": ["persona-alpha", "persona-risk-officer"],
            "evidence_refs": [
                {"item_id": "measurement-1", "excerpt": "Observed drawdown is 0.12"},
            ],
            "case_file": {
                "items": [
                    {"item_id": "supplied-fact", "group": "facts", "excerpt": "Approved weight is 0.4"},
                ]
            },
            "iso_week": "2026-W31",
        },
    )
    mid = created["meeting_id"]

    class _SimpleProv:
        def obtain(self, *, tenant_id: str, request: Mapping[str, Any], participant_scope: str = "") -> Any:
            cid = request["case_file"]["groups"]["facts"]["items"][0]["item_id"]
            return SimpleNamespace(
                summary="round position",
                recommendation="approve_with_conditions",
                confidence=0.8,
                event_content={
                    "stance": "approve_with_conditions",
                    "confidence": 0.8,
                    "citations": [cid],
                    "claims": [{"claim": "reviewed facts", "evidence_refs": [cid]}],
                    "synthesis": {"summary": "Chair synthesis complete", "proposals": []},
                },
                evidence=[{"id": cid, "evidence_type": "meeting_evidence", "link": f"artifact://{mid}/{cid}"}],
            )

    completed = meetings_mod.execute_persona_meeting(
        store=store,
        meeting_id=mid,
        tenant_id=TENANT,
        provider=_SimpleProv(),
    )
    by_id = {i["item_id"]: i for i in completed["case_file"]["groups"]["facts"]["items"]}
    assert "measurement-1" in by_id
    assert by_id["measurement-1"]["excerpt"] == "Observed drawdown is 0.12"
    assert by_id["measurement-1"].get("status") != "unavailable"
    assert "supplied-fact" in by_id
    assert by_id["supplied-fact"]["excerpt"] == "Approved weight is 0.4"
    assert "facts:registry_entry:measurement-1" not in by_id

    # 2. Legacy meeting record with a genuinely unresolved placeholder alongside explicit & supplied items
    created_legacy, _ = meetings_mod.convene_persona_meeting(
        store=store,
        workflow_state=wf_state,
        tenant_id=TENANT,
        persona_directory={},
        payload={
            "meeting_type": "MT-1",
            "topic": "Legacy migration topic",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": ["persona-alpha", "persona-risk-officer"],
            "iso_week": "2026-W32",
        },
    )
    legacy_mid = created_legacy["meeting_id"]
    legacy_Items = [
        {
            "item_id": "legacy-member-1",
            "group": "facts",
            "kind": "evidence_ref",
            "source_owner": "consultation",
            "source_id": "legacy-member-1",
            "excerpt": "Evidence legacy-member-1 for Legacy migration topic",
            "subject_fields": {},
        },
        {
            "item_id": "measurement-1",
            "group": "facts",
            "kind": "evidence_ref",
            "source_owner": "consultation",
            "source_id": "measurement-1",
            "excerpt": "Observed drawdown is 0.12",
            "subject_fields": {},
        },
        {
            "item_id": "supplied-fact",
            "group": "facts",
            "kind": "supplied",
            "source_owner": "persona",
            "source_id": "supplied-fact",
            "excerpt": "Approved weight is 0.4",
            "subject_fields": {},
        },
    ]
    created_legacy["case_file_items"] = legacy_Items
    created_legacy["case_file"] = {"items": list(legacy_Items)}
    store.put_meeting(created_legacy)

    migrated = meetings_mod.execute_persona_meeting(
        store=store,
        meeting_id=legacy_mid,
        tenant_id=TENANT,
        provider=_SimpleProv(),
    )
    mig_by_id = {i["item_id"]: i for i in migrated["case_file"]["groups"]["facts"]["items"]}
    assert "facts:registry_entry:legacy-member-1" in mig_by_id
    assert "momentum" in mig_by_id["facts:registry_entry:legacy-member-1"]["excerpt"]
    assert mig_by_id["measurement-1"]["excerpt"] == "Observed drawdown is 0.12"
    assert mig_by_id["supplied-fact"]["excerpt"] == "Approved weight is 0.4"


def test_meeting_case_file_enforces_bounded_owner_reads_and_item_excerpt_and_total_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.knowledge import case_file as cf

    reg_calls: list[str] = []

    def _missing_owners(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if endpoint is None or not getattr(endpoint, "base_url", ""):
            raise cf.OwnerUnavailable("owner_unconfigured")
        if path.startswith("/api/registry/entries/"):
            reg_calls.append(path)
            raise cf.OwnerUnavailable("http_404")
        if path.endswith("/strategy-pool"):
            return {"pool_version": 4, "members": []}
        return {}

    monkeypatch.setattr(cf, "http_json", _missing_owners)
    owners = cf.Owners(
        registry=cf.OwnerEndpoint("http://registry"),
        pool=cf.OwnerEndpoint("http://persona"),
    )

    # 1. 20 missing refs -> capped at 8 registry entry reads and <=8 fact items
    case_20, items_20, _ = meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-budget-20",
        meeting_code="MT-1",
        topic="Budget cap test 20 missing refs",
        subject_ref="persona:persona-2448c7053e33ea48da47",
        evidence_refs=[f"missing-ref-{i}" for i in range(20)],
        attribution_record_id=None,
        attribution_record=None,
        supplied_case_file=None,
        tenant_id=TENANT,
        owners=owners,
    )
    assert len(reg_calls) == 8
    assert len(case_20["groups"]["facts"]["items"]) <= 8
    assert len(items_20) <= 8
    assert case_20["groups"]["facts"]["truncated"] is True

    # 2. Explicit excerpt x*20000 and oversized subject_fields -> clipped to <=400 chars and <=12000 total
    case_huge, items_huge, _ = meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-budget-huge",
        meeting_code="MT-1",
        topic="Budget cap test huge excerpt",
        subject_ref="persona:persona-2448c7053e33ea48da47",
        evidence_refs=[
            {
                "item_id": "huge-explicit-1",
                "excerpt": "x" * 20000,
                "subject_fields": {"huge_field": "y" * 20000},
            }
        ],
        attribution_record_id=None,
        attribution_record=None,
        supplied_case_file={
            "groups": {
                g: {
                    "items": [
                        {
                            "item_id": f"{g}-supplied-{i}",
                            "group": g,
                            "excerpt": f"{g}-{i}-" + ("z" * 1000),
                            "subject_fields": {"note": "w" * 1000},
                        }
                        for i in range(10)
                    ]
                }
                for g in cf.GROUPS
            }
        },
        tenant_id=TENANT,
        owners=owners,
    )
    for g_name, grp in case_huge["groups"].items():
        assert len(grp["items"]) <= 8, g_name
        for it in grp["items"]:
            assert len(it["excerpt"]) <= 400
            assert len(json.dumps(it["subject_fields"])) <= 400
    independent_huge_chars = sum(
        len(it["excerpt"]) + len(json.dumps(it["subject_fields"], sort_keys=True))
        for grp in case_huge["groups"].values()
        for it in grp["items"]
    )
    assert independent_huge_chars <= 12000
    assert len(items_huge) <= 15

    # 3. Reproduction: Owners(), four supplied groups of eight items, excerpt=x*400 and subject_fields={note:y*370}
    case_repro, items_repro, _ = meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-budget-repro",
        meeting_code="MT-1",
        topic="Additive excerpt plus subject_fields budget reproduction",
        subject_ref="persona:persona-2448c7053e33ea48da47",
        evidence_refs=[],
        attribution_record_id=None,
        attribution_record=None,
        supplied_case_file={
            "groups": {
                g: {
                    "items": [
                        {
                            "item_id": f"{g}-item-{i}",
                            "group": g,
                            "excerpt": "x" * 400,
                            "subject_fields": {"note": "y" * 370},
                        }
                        for i in range(8)
                    ]
                }
                for g in cf.GROUPS
            }
        },
        tenant_id=TENANT,
        owners=cf.Owners(),
    )
    independent_repro_chars = sum(
        len(it["excerpt"]) + len(json.dumps(it["subject_fields"], sort_keys=True))
        for grp in case_repro["groups"].values()
        for it in grp["items"]
    )
    assert independent_repro_chars <= 12000
    assert len(items_repro) <= 15
    assert all(case_repro["groups"][g]["truncated"] is True for g in cf.GROUPS)

    # 4. Unicode (20000 Chinese chars) and escaped strings (20000 double quotes / backslashes) fit <=400 serialized chars
    for label, huge_note in (("zh", "中" * 20000), ("quotes", '"' * 20000), ("backslashes", "\\" * 20000)):
        case_ue, items_ue, _ = meetings_mod.compose_meeting_case_file(
            meeting_id=f"mtg-budget-{label}",
            meeting_code="MT-1",
            topic=f"Unicode and escaped subject_fields cap test {label}",
            subject_ref="persona:persona-2448c7053e33ea48da47",
            evidence_refs=[
                {
                    "item_id": f"explicit-{label}",
                    "excerpt": "explicit item with oversized unicode/escaped subject_fields",
                    "subject_fields": {"note": huge_note},
                }
            ],
            attribution_record_id=None,
            attribution_record=None,
            supplied_case_file=None,
            tenant_id=TENANT,
            owners=cf.Owners(),
        )
        by_id_ue = {it["item_id"]: it for it in items_ue}
        explicit_it = by_id_ue[f"explicit-{label}"]
        serialized_sf = json.dumps(explicit_it["subject_fields"], sort_keys=True)
        assert len(serialized_sf) <= 400, (label, len(serialized_sf))
        assert explicit_it["subject_fields"]["note"].startswith(huge_note[0])
        assert explicit_it["subject_fields"]["note"].endswith("…")
        for grp in case_ue["groups"].values():
            for it in grp["items"]:
                assert len(it["excerpt"]) <= 400
                assert len(json.dumps(it["subject_fields"], sort_keys=True)) <= 400


def test_operator_review_disposition_exposes_specific_cause_when_stored_and_unknown_on_legacy(
    tmp_path: Path,
) -> None:
    store = ConsultationStore(str(tmp_path / "review_cause_store"))
    wf_state = WorkflowStateStore(tmp_path / "review_cause_wf.sqlite3")

    # 1. Fresh REVIEW meeting with stored specific cause ('timeout')
    created, _ = meetings_mod.convene_persona_meeting(
        store=store,
        workflow_state=wf_state,
        tenant_id=TENANT,
        payload={
            "meeting_type": "MT-1",
            "topic": "Specific cause review disposition test",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": ["persona-alpha", "persona-risk-officer"],
            "iso_week": "2026-W48",
        },
    )
    fresh_id = created["meeting_id"]

    class _TimeoutSynthProv:
        def obtain(self, *, tenant_id: str, request: Mapping[str, Any], participant_scope: str = "") -> Any:
            if participant_scope.endswith(":synthesis"):
                raise TimeoutError("synthesis provider timed out after 30s")
            cid = request["case_file"]["groups"]["facts"]["items"][0]["item_id"]
            return SimpleNamespace(
                summary="round position",
                recommendation="request_more_research",
                confidence=0.7,
                event_content={
                    "stance": "request_more_research",
                    "confidence": 0.7,
                    "citations": [cid],
                    "claims": [{"claim": "need more research", "evidence_refs": [cid]}],
                },
                evidence=[{"id": cid, "evidence_type": "meeting_evidence", "link": f"artifact://{fresh_id}/{cid}"}],
            )

    meetings_mod.execute_persona_meeting(
        store=store,
        meeting_id=fresh_id,
        tenant_id=TENANT,
        provider=_TimeoutSynthProv(),
    )

    fresh_detail = meetings_mod.get_meeting_detail_view(store, tenant_id=TENANT, meeting_id=fresh_id)
    assert fresh_detail is not None
    assert fresh_detail["outcome"] == "REVIEW"
    assert fresh_detail["synthesis_unreadable_reason"] == "timeout"
    assert fresh_detail["synthesis"]["unreadable_reason"] == "timeout"
    assert fresh_detail["operator_review"] is None
    assert fresh_detail["evidence_refs"]

    updated_fresh, replayed_fresh = meetings_mod.record_meeting_operator_review(
        store=store,
        tenant_id=TENANT,
        meeting_id=fresh_id,
        reviewed_by="op-reviewer",
        note="Confirmed synthesis timeout; closed review with no proposal.",
    )
    assert replayed_fresh is False
    assert updated_fresh["operator_review"]["status"] == "reviewed"
    assert updated_fresh["operator_review"]["cause"] == "timeout"
    assert updated_fresh["operator_review"]["unreadable_reason"] == "timeout"

    # 2. Legacy REVIEW meeting with null unreadable_reason records and exposes cause='unknown'
    legacy_id = "mtg-legacy-null-cause"
    store.put_meeting(
        {
            "meeting_id": legacy_id,
            "tenant_id": TENANT,
            "meeting_type": "MT-1",
            "topic": "Legacy REVIEW meeting without stored unreadable_reason",
            "status": "closed",
            "outcome": "REVIEW",
            "chair_persona_id": "persona-alpha",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": [{"persona_id": "persona-alpha", "role": "chair"}],
            "round": 2,
            "case_file_items": [{"item_id": "facts:legacy:1", "excerpt": "Legacy fact"}],
            "rounds": [],
            "synthesis": {
                "proposals": [],
                "outcome": "REVIEW",
                "unreadable_reason": None,
                "summary": "Synthesis empty or unreadable; recorded as REVIEW with no proposal.",
            },
        }
    )
    legacy_detail = meetings_mod.get_meeting_detail_view(store, tenant_id=TENANT, meeting_id=legacy_id)
    assert legacy_detail is not None
    assert legacy_detail["synthesis_unreadable_reason"] == "unknown"
    assert legacy_detail["synthesis"]["unreadable_reason"] == "unknown"
    assert legacy_detail["evidence_refs"] == ["facts:legacy:1"]

    updated_legacy, replayed_legacy = meetings_mod.record_meeting_operator_review(
        store=store,
        tenant_id=TENANT,
        meeting_id=legacy_id,
        reviewed_by="op-reviewer",
        note="Reviewed legacy REVIEW meeting; cause not stored on legacy record.",
    )
    assert replayed_legacy is False
    assert updated_legacy["operator_review"]["status"] == "reviewed"
    assert updated_legacy["operator_review"]["cause"] == "unknown"
    assert updated_legacy["operator_review"]["unreadable_reason"] == "unknown"


def test_evidence_refs_withholds_all_private_and_unauthorized_trader_refs_across_source_list_detail_inbox(
    tmp_path: Path,
) -> None:
    from services.control_plane.bff.meetings.client import (
        project_human_inbox_meeting_items,
        shape_meeting_detail,
        shape_meeting_list,
    )

    store = ConsultationStore(str(tmp_path / "privacy_evidence_store"))

    # 1. Exact reviewer isolated repro: only private case items & private round positions
    isolated_id = "mtg-isolated-private-repro"
    store.put_meeting(
        {
            "meeting_id": isolated_id,
            "tenant_id": TENANT,
            "meeting_type": "MT-1",
            "topic": "Isolated private evidence repro",
            "status": "closed",
            "outcome": "REVIEW",
            "chair_persona_id": "persona-alpha",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": [{"persona_id": "persona-alpha", "role": "chair"}],
            "round": 1,
            "case_file_items": [
                {"item_id": "secret-private-item", "scope": "private", "excerpt": "private scope item"},
                {"item_id": "secret-private-flag", "is_private": True, "excerpt": "is_private flag item"},
                {"item_id": "secret-private-kind", "kind": "private_memory", "excerpt": "private kind item"},
                {"item_id": "secret-private-vis", "visibility_scope": "user_private", "excerpt": "user_private item"},
                {"item_id": "secret-private-memscope", "memory_scope": "private_user", "excerpt": "private_user item"},
            ],
            "rounds": [
                {
                    "round": 1,
                    "positions": [
                        {
                            "persona_id": "persona-alpha",
                            "role": "chair",
                            "is_private": True,
                            "citations": ["secret-private-position-ref"],
                        },
                        {
                            "persona_id": "persona-beta",
                            "role": "participant",
                            "scope": "private",
                            "citations": ["secret-private-scope-pos-ref"],
                        },
                    ],
                }
            ],
            "synthesis": {"proposals": [], "outcome": "REVIEW", "unreadable_reason": None},
        }
    )

    source_detail = meetings_mod.get_meeting_detail_view(store, tenant_id=TENANT, meeting_id=isolated_id)
    assert source_detail is not None
    assert source_detail["evidence_refs"] == []

    shaped_detail = shape_meeting_detail(
        source_detail,
        is_operator=True,
        caller_user_id="op-alice",
        snapshot_at="2026-11-21T12:00:00Z",
    )
    assert shaped_detail["case_file_items"] == []
    assert shaped_detail["rounds"][0]["positions"] == []
    assert shaped_detail["evidence_refs"] == []

    source_list = meetings_mod.list_meetings_view(store, tenant_id=TENANT)
    assert source_list["items"][0]["evidence_refs"] == []
    shaped_list = shape_meeting_list(
        source_list,
        is_operator=True,
        caller_user_id="op-alice",
        snapshot_at="2026-11-21T12:00:00Z",
    )
    assert shaped_list["items"][0]["evidence_refs"] == []

    inbox_items = project_human_inbox_meeting_items(
        snapshot_at="2026-11-21T12:00:00Z",
        meetings=[source_detail],
    )
    assert inbox_items[0]["evidence_refs"] == []

    # 2. Mixed shared, private, and trader-scoped items across operator, owning trader, and other trader
    mixed_id = "mtg-mixed-visibility"
    store.put_meeting(
        {
            "meeting_id": mixed_id,
            "tenant_id": TENANT,
            "meeting_type": "MT-4",
            "topic": "Trader attribution visibility test",
            "status": "closed",
            "outcome": "REVIEW",
            "chair_persona_id": "persona-alpha",
            "convened_by": {"kind": "agora_user", "id": "trader-alice", "agora_user_id": "trader-alice"},
            "subject_ref": {"kind": "trader", "id": "trader-alice"},
            "participants": [{"persona_id": "persona-alpha", "role": "chair"}],
            "round": 1,
            "case_file_items": [
                {"item_id": "cf-shared-public", "relevance_scope": "committee"},
                {"item_id": "cf-private-hidden", "scope": "private"},
                {
                    "item_id": "cf-trader-alice-only",
                    "source_owner": "agora",
                    "trader_id": "trader-alice",
                    "agora_user_id": "trader-alice",
                },
            ],
            "rounds": [
                {
                    "round": 1,
                    "positions": [
                        {
                            "persona_id": "persona-alpha",
                            "role": "chair",
                            "citations": ["cf-shared-public", "cf-trader-alice-only", "cf-private-hidden"],
                        },
                        {
                            "persona_id": "servant-alice",
                            "origin": "private_servant",
                            "trader_id": "trader-alice",
                            "citations": ["cit-trader-alice-servant"],
                        },
                        {
                            "persona_id": "persona-secret",
                            "is_private": True,
                            "citations": ["cit-private-only"],
                        },
                    ],
                }
            ],
            "synthesis": {"proposals": [], "outcome": "REVIEW", "dissent_memo_id": "memo-dissent-mixed"},
        }
    )

    mixed_source = meetings_mod.get_meeting_detail_view(store, tenant_id=TENANT, meeting_id=mixed_id)
    assert mixed_source is not None
    for forbidden_private in ("cf-private-hidden", "cit-private-only"):
        assert forbidden_private not in mixed_source["evidence_refs"]

    op_shaped = shape_meeting_detail(
        mixed_source,
        is_operator=True,
        caller_user_id="op-alice",
        snapshot_at="2026-11-21T12:00:00Z",
    )
    assert op_shaped["evidence_refs"] == [
        "cf-shared-public",
        "cf-trader-alice-only",
        "cit-trader-alice-servant",
        "memo-dissent-mixed",
    ]

    alice_shaped = shape_meeting_detail(
        mixed_source,
        is_operator=False,
        caller_user_id="trader-alice",
        snapshot_at="2026-11-21T12:00:00Z",
    )
    assert alice_shaped["evidence_refs"] == [
        "cf-shared-public",
        "cf-trader-alice-only",
        "cit-trader-alice-servant",
        "memo-dissent-mixed",
    ]

    bob_shaped = shape_meeting_detail(
        mixed_source,
        is_operator=False,
        caller_user_id="trader-bob",
        snapshot_at="2026-11-21T12:00:00Z",
    )
    assert bob_shaped["evidence_refs"] == ["cf-shared-public", "memo-dissent-mixed"]
    assert "cf-trader-alice-only" not in bob_shaped["rounds"][0]["positions"][0]["citations"]
    assert "cf-private-hidden" not in bob_shaped["rounds"][0]["positions"][0]["citations"]


def test_meeting_memory_writeback_honors_consultation_memory_write_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from scripts.issue_dev_paper_principals import issue_environment
    from scripts.test_issue_dev_paper_principals import KEY, configured
    from services.memory import main as memory_main

    values = issue_environment(configured())
    token_file = tmp_path / "CONSULTATION_MEMORY_WRITE_TOKEN"
    token_file.write_text(values["CONSULTATION_MEMORY_WRITE_TOKEN"], encoding="utf-8")
    token_file.chmod(0o600)

    monkeypatch.delenv("PANTHEON_MEMORY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", raising=False)
    monkeypatch.setenv("CONSULTATION_MEMORY_WRITE_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(tmp_path / "inst.json"))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(tmp_path / "pers.json"))
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", KEY)
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_ISSUER", "isolated-issuer")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_AUDIENCE", "isolated-audience")
    memory_main._STORE = None
    memory_main._PERSONA_STORE = None

    client = TestClient(memory_main.app)

    class _Resp:
        def __init__(self, raw: bytes) -> None:
            self._raw = raw

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self) -> bytes:
            return self._raw

    def fake_urlopen(req, timeout=15.0):
        resp = client.post(
            "/api/memory/writebacks/learn-feedback",
            content=req.data,
            headers=dict(req.header_items()),
        )
        assert resp.status_code in (200, 201), resp.text
        return _Resp(resp.content)

    monkeypatch.setattr(meetings_mod.urllib.request, "urlopen", fake_urlopen)
    meeting = {
        "meeting_id": "mtg-wb-file-1",
        "meeting_type": "MT-1",
        "topic": "Weekly review",
        "chair_persona_id": "persona-alpha",
        "participants": [
            {"persona_id": "persona-alpha", "role": "chair"},
            {"persona_id": "persona-beta", "role": "trading_peer"},
        ],
        "case_file_items": [{"item_id": "facts:item:1"}],
        "rounds": [
            {
                "round": 2,
                "positions": [
                    {"persona_id": "persona-alpha", "stance": "approve", "changed": False},
                    {"persona_id": "persona-beta", "stance": "approve_with_conditions", "changed": True},
                ],
            }
        ],
        "synthesis": {"outcome": "proposals_issued", "proposals": [{"proposal_id": "prop-1", "sponsor_persona_id": "persona-alpha"}]},
    }
    writebacks, inst_id = meetings_mod._write_meeting_memory(
        tenant_id="tenant-dev",
        meeting=meeting,
        summary_memo_id="mem-summary-mtg-wb-file-1",
        memory_url="http://memory",
    )
    assert len(writebacks) == 2
    assert inst_id


@pytest.mark.parametrize("configured, expected", [(None, 15.0), ("22.5", 22.5)])
def test_preread_memory_timeout_default_and_override(monkeypatch, configured, expected):
    import integrations.openclaw.persona_memory_bridge as bridge
    from services.consultation.meetings import build_participant_pre_read

    if configured is None:
        monkeypatch.delenv("CONSULTATION_MEMORY_READ_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("CONSULTATION_MEMORY_READ_TIMEOUT_SECONDS", configured)
    calls = []

    def fetch(url, **kw):
        calls.append(kw)
        return {"hits": []}

    monkeypatch.setattr(bridge, "fetch_canonical_memory", fetch)
    build_participant_pre_read(
        meeting_id="mtg-budget", tenant_id=TENANT, topic="memory latency",
        memory_url="http://memory.invalid", participants=[{
            "persona_id": "persona-a", "role": "chair", "style": "momentum", "origin": "institutional"}])
    assert len(calls) == 1 and calls[0]["timeout_seconds"] == expected
    assert calls[0]["scope"] == "both" and calls[0]["limit"] == 12

# MEETING-ACTION-ADOPTION-AND-REVIEW-20261123 component contract regressions.
class _ActionResearchBoundary:
    """Scripted HTTP owner boundary, not a substitute for the chain's real-owner proof."""
    def __init__(self):
        self.tickets = {}
        self.requests = []
        self.malformed_once = False
        self.notes = {}
        self.more = None

    def __call__(self, method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        self.requests.append((method, parsed, copy.deepcopy(body), dict(headers)))
        tenant = headers['X-Tenant-Id']
        if method == 'POST':
            assert 'ticket_id' not in body
            source = (tenant, body['meeting_action']['meeting_id'], body['meeting_action']['source_action_id'])
            row = next((r for r in self.tickets.values() if r['_source'] == source), None)
            if row is None:
                tid = f'owner-issued-ticket-{len(self.tickets) + 1}'
                row = {**copy.deepcopy(body), 'ticket_id': tid, 'tenant_id': tenant,
                       'action_state': 'open', 'revision': 0, 'evidence_refs': [], '_source': source}
                self.tickets[tid] = row
            if self.malformed_once:
                self.malformed_once = False
                return 200, {}
            return 201, copy.deepcopy(row)
        if '/notes/' in parsed.path:
            return 200, copy.deepcopy(self.notes[parsed.path.rsplit('/', 1)[-1]])
        if parsed.path == '/api/research/tickets':
            q = urllib.parse.parse_qs(parsed.query)
            assert q['meeting_linked'] == ['true'] and q['page_size'] == ['1']
            rows = [copy.deepcopy(r) for r in self.tickets.values()
                    if r['tenant_id'] == tenant
                    and r['meeting_action']['meeting_type'] == q['meeting_type'][0]
                    and r['meeting_action']['subject_ref'] == q['subject_ref'][0]
                    and r['action_state'] in q['action_state'][0].split(',')]
            return 200, {'data': rows[:1], 'page_info': {'next_page_token': self.more}}
        tid = parsed.path.rsplit('/', 1)[-1]
        row = self.tickets.get(tid)
        if row is None or row['tenant_id'] != tenant:
            return 404, {}
        if method == 'PATCH':
            patch = body['patch']
            assert patch['expected_revision'] == row['revision']
            assert patch['action'] in {'accept', 'return'}
            row.update(action_state='accepted' if patch['action'] == 'accept' else 'returned',
                       revision=row['revision'] + 1,
                       review_decision={'decision': patch['action'], 'review_source': patch['review_source'],
                                        'reason': patch['reason']})
        return 200, copy.deepcopy(row)


def _adopted_action(cid='facts:source', source='chair-1'):
    return {'source_action_id': source, 'assignee': 'persona-alpha', 'assignee_kind': 'persona',
            'deliverable': 'Saved comparison of the current pool alternatives',
            'acceptance_criterion': 'Compare measured drawdown and costs with cited source records',
            'due_at': '2026-11-20T00:00:00Z', 'source_refs': [cid]}


@pytest.mark.parametrize('bad_receipt', [{}, {'ticket_id': 'invented'},
    {'ticket_id': 'invented', 'tenant_id': TENANT, 'action_state': 'open', 'revision': 0, 'meeting_action': {}},
    {'ticket_id': 23, 'tenant_id': TENANT, 'action_state': 'open', 'revision': 0, 'meeting_action': {}}])
def test_action_dispatch_malformed_success_does_not_suppress_owner_retry(tmp_path, monkeypatch, bad_receipt):
    from services.consultation.meeting_outputs import dispatch_meeting_actions, list_dispatched_proposals
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    meeting = {'tenant_id': TENANT, 'meeting_id': 'receipt-test',
               'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
               'synthesis': {'actions': [_adopted_action()]}}
    owner = _ActionResearchBoundary()
    attempts = []
    def transport(method, url, headers, body):
        attempts.append(copy.deepcopy(body))
        _, valid = owner(method, url, headers, body)
        return (200, bad_receipt) if len(attempts) == 1 else (200, valid)
    ledger = tmp_path / 'dispatch.json'
    first = dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)[0]
    assert first['state'] == 'dispatch_pending' and first.get('ticket_id') is None
    assert first['dispatch_error']
    second = dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)[0]
    assert second['ticket_id'] == 'owner-issued-ticket-1' and second['dispatch_error'] is None
    dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)
    assert len(attempts) == 2 and attempts[0] == attempts[1] and len(owner.tickets) == 1
    assert list_dispatched_proposals(store_path=ledger) == []


def test_action_http_fault_then_genuine_receipt_and_tenant_isolation(tmp_path, monkeypatch):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    owner = _ActionResearchBoundary()
    calls = 0
    def transport(*args):
        nonlocal calls
        calls += 1
        return (503, {}) if calls == 1 else owner(*args)
    m = {'tenant_id': TENANT, 'meeting_id': 'same-source',
         'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
         'synthesis': {'actions': [_adopted_action()]}}
    ledger = tmp_path / 'dispatch.json'
    assert dispatch_meeting_actions(m, transport=transport, store_path=ledger)[0]['state'] == 'dispatch_pending'
    assert dispatch_meeting_actions(m, transport=transport, store_path=ledger)[0]['ticket_id'] == 'owner-issued-ticket-1'
    foreign = copy.deepcopy(m)
    foreign['tenant_id'] = 'foreign-tenant'
    assert dispatch_meeting_actions(foreign, transport=transport, store_path=ledger)[0]['ticket_id'] == 'owner-issued-ticket-2'
    assert calls == 3


@pytest.mark.parametrize('decision', ['accept', 'return'])
@pytest.mark.parametrize('followup', ['none', 'collision', 'collision_and_independent', 'legacy_frozen'])
def test_two_meetings_adoption_actual_round_inputs_review_same_ticket(tmp_path, monkeypatch, decision, followup):
    import jsonschema
    from consultation_provider import _meeting_event_content_schema
    from services.consultation.meeting_outputs import read_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_participant_action_capability', lambda tenant, pid:
        {'persona_id': pid, 'status': 'allowed' if pid == 'persona-alpha' else 'advisory_only',
         'can_receive_persona_action': pid == 'persona-alpha', 'allowed_deliverables': ['research_note'],
         'consultation_can_mutate_trading_state': False})
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    monkeypatch.setattr(meetings_mod, 'build_participant_pre_read', lambda **kwargs: [])  # zero semantic hits
    store = ConsultationStore(str(tmp_path / 'meetings'))
    owner = _ActionResearchBoundary()
    calls = []
    class Provider:
        def obtain(self, *, tenant_id, request, participant_scope):
            ctx = request['meeting']
            calls.append(copy.deepcopy(request))
            cid = request['case_file']['groups']['facts']['items'][0]['item_id']
            if ctx['round'] == 'synthesis':
                if not ctx['prior_actions']:
                    synth = {'summary': 'Adopt two research deliverables', 'outcome': 'completed_no_proposal',
                             'proposals': [], 'actions': [_adopted_action(cid), _adopted_action(cid, 'chair-2')]}
                else:
                    submitted = next(a for a in ctx['prior_actions'] if a['state'] == 'submitted')
                    synth = {'summary': 'Review the delivered comparison and retain pending work',
                             'outcome': 'completed_no_proposal', 'proposals': [], 'actions': [],
                             'no_action_reason': 'Continue the original outstanding assignment',
                             'action_reviews': [{'action_id': submitted['action_id'], 'decision': decision,
                                 'reason': 'Compared the stated criterion to the measured result: ' + decision,
                                 'acceptance_criterion': submitted['acceptance_criterion'],
                                 'evidence_refs': submitted['evidence_refs']}]}
                if ctx['prior_actions'] and followup != 'none':
                    synth['actions'] = [_adopted_action(cid, submitted['action_id'])]
                    if followup in {'collision_and_independent', 'legacy_frozen'}:
                        synth['actions'].append(_adopted_action(cid, 'independent-work'))
                event = {'claims': [{'claim': 'Review the available evidence', 'evidence_refs': [cid]}], 'summary_evidence_refs': [cid], 'synthesis': synth}
                jsonschema.validate(event, _meeting_event_content_schema(ctx))
                return SimpleNamespace(event_content=event, summary=synth['summary'], evidence=[])
            event = {'stance': 'approve', 'confidence': .8, 'citations': [cid], 'claims': [{'claim': 'Discuss the case', 'evidence_refs': [cid]}],
                     'summary_evidence_refs': [cid], 'accepted': [], 'disputed': [], 'changed': False,
                     'proposals': [{'kind': 'research_demand', 'sponsor_persona_id': 'persona-alpha',
                                    'citations': [cid], 'payload': {'summary': 'Advisory only'}}]}
            jsonschema.validate(event, _meeting_event_content_schema(ctx))
            return SimpleNamespace(event_content=event, summary='Discuss alternatives', evidence=[], confidence=.8, recommendation='approve')
    def convene(week):
        return meetings_mod.convene_persona_meeting(store=store, workflow_state=None, tenant_id=TENANT,
            payload={'meeting_type': 'MT-1', 'topic': 'Review pool alternatives', 'iso_week': week,
                     'convened_by': {'kind': 'persona', 'id': 'persona-alpha'},
                     'participants': ['persona-alpha', 'persona-risk-officer'],
                     'subject_ref': 'persona:persona-alpha'}, idempotency_key=week)[0]
    with output_routing_context(transport=owner, store_path=tmp_path / 'dispatch.json'):
        first = convene('2026-W47')
        owner.malformed_once = True
        monkeypatch.setattr(meetings_mod, 'utc_now', lambda: '2026-11-23T00:00:00Z')
        from services.consultation.meeting_outputs import MeetingOutputRoutingError
        with pytest.raises(MeetingOutputRoutingError, match='frozen decision retained'):
            meetings_mod.execute_persona_meeting(store=store, meeting_id=first['meeting_id'],
                                                tenant_id=TENANT, provider=Provider())
        frozen = store.get_meeting(first['meeting_id'])
        assert frozen['action_decision_frozen'] and frozen['status'] != 'closed'
        assert store.get_request(first['meeting_id']).status.value != 'published'
        before_retry_calls = len(calls)
        monkeypatch.setattr(meetings_mod, 'utc_now', lambda: '2026-11-23T00:00:05Z')
        m1 = meetings_mod.execute_persona_meeting(store=store, meeting_id=first['meeting_id'],
                                               tenant_id=TENANT, provider=Provider())
        assert len(calls) == before_retry_calls  # no second synthesis after a lost owner receipt
        assert store.get_memo(m1['synthesis']['dissent_memo_id']).published_at == '2026-11-23T00:00:00Z'
        assert m1['closed_at'] == '2026-11-23T00:00:05Z'
        assert m1['status'] == 'closed' and m1['synthesis']['proposals'] == []
        assert m1['outcome'] == 'actions_adopted' and len(m1['actions']) == 2
        t1, t2 = owner.tickets.values()
        t1.update(action_state='submitted', revision=2,
                  evidence_refs=[{'kind': 'research_note', 'artifact_id': 'note-1', 'checksum': 'digest-1', 'tenant_id': TENANT}])
        owner.notes['note-1'] = {'_meeting_binding': {'tenant_id': TENANT, 'ticket_id': t1['ticket_id']},
                                '_meeting_digest': 'digest-1', 'body': 'Measured drawdown 4%; costs 12 bps.',
                                'title': 'Actual result', 'source_refs': ['registered-input']}
        owner.more = 'remaining-keyset-token'
        second = convene('2026-W48')
        if followup == 'legacy_frozen':
            close = meetings_mod._close_persona_meeting
            def crash(**kwargs):
                raise RuntimeError('interrupted before dispatch')
            monkeypatch.setattr(meetings_mod, '_close_persona_meeting', crash)
            with pytest.raises(RuntimeError, match='interrupted before dispatch'):
                meetings_mod.execute_persona_meeting(store=store, meeting_id=second['meeting_id'],
                                                    tenant_id=TENANT, provider=Provider())
            frozen = store.get_meeting(second['meeting_id'])
            assert frozen['action_decision_frozen']
            # Restore the exact older writer shape: collision still adopted,
            # independent work plus valid review frozen before any dispatch.
            cid = frozen['synthesis']['actions'][0]['source_refs'][0]
            frozen['synthesis']['actions'].insert(0, _adopted_action(cid, t1['ticket_id']))
            store.put_meeting(frozen)
            monkeypatch.setattr(meetings_mod, '_close_persona_meeting', close)
        if followup == 'collision_and_independent':
            owner.malformed_once = True
            with pytest.raises(MeetingOutputRoutingError, match='frozen decision retained'):
                meetings_mod.execute_persona_meeting(store=store, meeting_id=second['meeting_id'],
                                                    tenant_id=TENANT, provider=Provider())
            frozen = store.get_meeting(second['meeting_id'])
            assert frozen['action_decision_frozen'] and frozen['status'] != 'closed'
            assert frozen['action_review_dispatches'][0]['status'] == 'recorded'
        m2 = meetings_mod.execute_persona_meeting(store=store, meeting_id=second['meeting_id'],
                                               tenant_id=TENANT, provider=Provider())
        assert m2['meeting_id'] != m1['meeting_id']
        assert m2['agenda'][0].startswith('Review previous work')
        assert len(m2['prior_actions']) == 2
        assert len(m2['actions']) == (2 if followup == 'legacy_frozen' else
                                      1 if followup == 'collision_and_independent' else 0)
        if followup == 'legacy_frozen':
            assert m2['actions'][0]['state'] == 'rejected'
            assert m2['actions'][0]['rejection_reason'] == 'source_action_id_is_prior_ticket_use_action_reviews'
            detail = meetings_mod.get_meeting_detail_view(store, tenant_id=TENANT, meeting_id=m2['meeting_id'])
            assert detail['actions'][0]['state'] == 'rejected'
            assert detail['actions'][0]['rejection_reason'] == m2['actions'][0]['rejection_reason']
        if followup != 'none':
            assert m2['synthesis']['rejected_actions'] == [{'index': 0,
                'reason': 'source_action_id_is_prior_ticket_use_action_reviews'}]
        assert len(owner.tickets) == (3 if followup in {'collision_and_independent', 'legacy_frozen'} else 2)
        assert not any(r['meeting_action']['source_action_id'] == t1['ticket_id']
                       for r in owner.tickets.values())
        assert all(p['has_more'] for p in m2['prior_actions_source']['pages'].values())
        for request in [c for c in calls if c['request_id'] == m2['meeting_id']]:
            ctx = request['meeting']
            assert len(ctx['prior_actions']) == 2
            assert ctx['prior_action_evidence'][0]['content']['body'].startswith('Measured drawdown')
            assert ctx['prior_actions_source']['pages']['submitted']['next_page_token']
            assert request['case_file']['groups']['meeting_actions']['items']
            if ctx['round'] != 'synthesis':
                assert 'participant_action_capabilities' not in ctx
        assert t1['action_state'] == ('accepted' if decision == 'accept' else 'returned')
        assert t2['action_state'] == 'open'
        assert m2['action_review_dispatches'][0]['status'] == 'recorded'
        before = len(calls)
        meetings_mod.execute_persona_meeting(store=store, meeting_id=m2['meeting_id'], tenant_id=TENANT, provider=Provider())
        assert len(calls) == before and len([r for r in owner.requests if r[0] == 'PATCH']) == 1
        detail = meetings_mod.get_meeting_detail_view(store, tenant_id=TENANT, meeting_id=m1['meeting_id'])
        assert detail['actions'][0]['state'] == 'open'  # frozen receipt
        assert detail['actions'][0]['live_owner_status']['ticket']['state'] == t1['action_state']
        assert store.get_meeting(m1['meeting_id'])['actions'][0]['state'] == 'open'
        import runpy
        probe = runpy.run_path(str(Path(__file__).resolve().parents[3] /
            'docs/deployment/evidence/MEETING-ACTION-ADOPTION-AND-REVIEW-20261123/probe.py'))['inspect_records']
        assert probe(detail, m2)['passed']
        assert not probe(detail, {**m2, 'meeting_id': m1['meeting_id']})['passed']
        assert not probe(detail, {**m2, 'tenant_id': 'foreign-tenant'})['passed']
        assert not probe(detail, {**m2, 'action_review_dispatches': []})['passed']
        unrelated = copy.deepcopy(m2)
        unrelated['meeting_series']['subject_ref'] = 'other-committee'
        assert read_meeting_actions(unrelated)['items'] == []
        unrelated['tenant_id'] = 'other-tenant'
        unrelated['meeting_series']['subject_ref'] = 'pool:persona-alpha'
        assert read_meeting_actions(unrelated)['items'] == []
    # Measured component envelope, captured for the task runtime budget.
    measurement = {'meetings': [len(json.dumps(m).encode()) for m in (m1, m2)],
                   'max_provider_request_bytes': max(len(json.dumps(c).encode()) for c in calls),
                   'ledger_bytes': (tmp_path / 'dispatch.json').stat().st_size,
                   'lifecycle_bytes': store.lifecycle_log_path.stat().st_size,
                   'lifecycle_events': len(store.lifecycle_log_path.read_text().splitlines()),
                   'owner_requests': len(owner.requests)}
    print('ACTION_ENVELOPE_MEASUREMENT ' + json.dumps(measurement, sort_keys=True))


@pytest.mark.parametrize('ref', [None, 'meeting:mtg-1', 'week:2026-W47', 'iso-week:2026-W47'])
def test_unrelated_committees_do_not_join_by_type_default(ref):
    a = {'meeting_code': 'MT-3', 'subject_ref': ref, 'chair_persona_id': 'persona-alpha',
         'convened_by': {'kind': 'operator', 'id': 'op-1'}}
    assert meetings_mod._meeting_series(a) is None
    a.update(meeting_code='MT-1', convened_by={'kind': 'persona', 'id': 'persona-alpha'})
    if ref is None or str(ref).startswith(('week:', 'meeting:')):
        assert meetings_mod._meeting_series(a)['subject_ref'] == 'pool:persona-alpha'


def test_adoption_declines_forged_capability_review_and_keeps_legacy_minutes(tmp_path):
    action = _adopted_action()
    meeting = {'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
               'participant_action_capabilities': [{'persona_id': 'persona-alpha', 'status': 'advisory_only',
                                                    'can_receive_persona_action': False}], 'prior_actions': []}
    accepted, reviews, rejected = meetings_mod._validate_adopted_actions({'actions': [action]}, meeting, {'facts:source'})
    assert accepted == [] and rejected[0]['reason'] == 'persona_owner_did_not_allow_assignment'
    accepted, reviews, _ = meetings_mod._validate_adopted_actions({'outcome': 'REVIEW', 'actions': [action]}, meeting, {'facts:source'})
    assert accepted == reviews == []
    store = ConsultationStore(str(tmp_path / 'legacy'))
    legacy = {'meeting_id': 'mtg-W47', 'tenant_id': TENANT, 'status': 'closed', 'outcome': 'REVIEW',
              'participants': [], 'rounds': [{'round': 1}, {'round': 2}], 'source_refs': ['original-ref'],
              'synthesis': {'outcome': 'REVIEW', 'proposals': [], 'summary': 'Original no-action minutes'}}
    store.put_meeting(legacy)
    before = copy.deepcopy(store.get_meeting('mtg-W47'))
    detail = meetings_mod.get_meeting_detail_view(store, tenant_id=TENANT, meeting_id='mtg-W47')
    assert detail['actions'] == [] and detail['prior_actions'] == []
    assert store.get_meeting('mtg-W47') == before
    assert detail['synthesis']['summary'] == 'Original no-action minutes'


def test_capability_http_owner_result_is_safe_and_does_not_trust_role_or_inline_fields(monkeypatch):
    from io import BytesIO
    from contextlib import closing
    seen = []
    monkeypatch.setenv('PANTHEON_PERSONA_API_URL', 'http://persona-owner')
    monkeypatch.delenv('CONSULTATION_PERSONA_DIRECTORY_READ_TOKEN_FILE', raising=False)
    monkeypatch.setenv('CONSULTATION_PERSONA_DIRECTORY_READ_TOKEN', 'issued-read-token')
    def urlopen(req, timeout):
        seen.append(req)
        return closing(BytesIO(json.dumps({'persona_id': 'persona-alpha', 'status': 'advisory_only',
            'can_receive_persona_action': False, 'role': 'chair', 'private_memory': 'do-not-share',
            'token': 'do-not-share', 'reason': 'no authorized workflow'}).encode()))
    monkeypatch.setattr(urllib.request, 'urlopen', urlopen)
    result = meetings_mod._participant_action_capability(TENANT, 'persona-alpha')
    assert result['status'] == 'advisory_only' and result['can_receive_persona_action'] is False
    assert 'do-not-share' not in json.dumps(result) and 'role' not in result
    assert seen[0].get_header('Authorization') == 'Bearer issued-read-token'
    assert seen[0].get_header('X-tenant-id') == TENANT
    assert 'run_purpose=daily_cycle' in seen[0].full_url
    def denied(*args, **kwargs):
        raise urllib.error.HTTPError('http://persona-owner', 403, 'private owner details', {}, None)
    monkeypatch.setattr(urllib.request, 'urlopen', denied)
    result = meetings_mod._participant_action_capability(TENANT, 'persona-alpha')
    assert result['status'] == 'denied' and not result['can_receive_persona_action']
    assert 'private owner details' not in json.dumps(result)


def test_action_review_cannot_accept_criterion_mismatch_or_unread_evidence():
    submitted = {'action_id': 'owner-id', 'state': 'submitted', 'revision': 2,
                 'acceptance_criterion': 'Compare drawdown', 'evidence_available': True,
                 'evidence_refs': [{'kind': 'research_note', 'artifact_id': 'result', 'checksum': 'digest',
                                    'tenant_id': TENANT}]}
    review = {'action_id': 'owner-id', 'decision': 'accept', 'reason': 'Measured result meets criterion',
              'acceptance_criterion': 'Compare drawdown', 'evidence_refs': submitted['evidence_refs']}
    meeting = {'tenant_id': TENANT, 'prior_actions': [submitted], 'prior_action_evidence': [
        {'action_id': 'owner-id', 'artifact_id': 'result', 'status': 'ok', 'checksum': 'digest'}]}
    assert len(meetings_mod._validate_adopted_actions({'action_reviews': [review]}, meeting, set())[1]) == 1
    for change in ({'acceptance_criterion': 'Unrelated test'}, {'evidence_refs': []}, {'action_id': ['owner-id']}):
        _, reviews, rejected = meetings_mod._validate_adopted_actions({'action_reviews': [{**review, **change}]}, meeting, set())
        assert not reviews and rejected
    submitted['evidence_available'] = False
    assert not meetings_mod._validate_adopted_actions({'action_reviews': [review]}, meeting, set())[1]


@pytest.mark.parametrize('source', ['owner-id', ' owner-id ', 'meeting_action:owner-id', ['owner-id']])
def test_original_identity_refusal_never_manufactures_or_suppresses_review(source):
    evidence = {'kind': 'research_note', 'artifact_id': 'result', 'checksum': 'digest', 'tenant_id': TENANT}
    snapshot = {'action_id': 'owner-id', 'ticket_id': 'owner-id', 'state': 'submitted', 'revision': 1,
                'acceptance_criterion': 'Compare costs', 'evidence_available': True, 'evidence_refs': [evidence]}
    review = {'action_id': 'owner-id', 'decision': 'return', 'submitted_revision': 1,
              'acceptance_criterion': 'Compare costs', 'reason': 'Supply the missing cost baseline',
              'evidence_refs': [evidence]}
    meeting = {'tenant_id': TENANT, 'prior_actions': [snapshot], 'prior_action_evidence': [
        {'action_id': 'owner-id', 'artifact_id': 'result', 'status': 'ok', 'checksum': 'digest'}]}
    for raw in ([_adopted_action(source=source)], 'malformed', [_adopted_action(source=source)] * 9):
        actions, reviews, rejected = meetings_mod._validate_adopted_actions(
            {'actions': raw, 'action_reviews': [review]}, meeting, {'facts:source'})
        assert not actions and reviews == [review] and rejected
    snapshot['evidence_available'] = False
    actions, reviews, rejected = meetings_mod._validate_adopted_actions(
        {'actions': [_adopted_action(source=source)], 'action_reviews': [review]}, meeting, {'facts:source'})
    assert not actions and not reviews and rejected  # collision never invents a return


@pytest.mark.parametrize('typed', [False, True])
@pytest.mark.parametrize('prior_status', ['ok', 'unavailable', 'denied'])
def test_paged_research_ticket_source_is_unresolved_without_owner_lookup(
        tmp_path, monkeypatch, typed, prior_status):
    import jsonschema
    from consultation_provider import _meeting_event_content_schema
    from services.consultation import meeting_outputs as mo

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    tid = 'rt-action-978778a2e816de5292558b64c31fb79e'
    source = ('meeting_action:' if typed else '') + tid
    owner = _ActionResearchBoundary()
    meeting = {'tenant_id': TENANT, 'meeting_id': 'paged-source',
               'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
               'prior_actions': [], 'prior_actions_source': {'status': prior_status,
                   'pages': {'submitted': {'status': prior_status, 'has_more': True}}},
               'participant_action_capabilities': [{'persona_id': 'persona-alpha', 'status': 'allowed',
                   'can_receive_persona_action': True, 'allowed_deliverables': ['research_note']}]}
    collision = _adopted_action(source=source)
    # A citation of previous work remains valid for discussion/relation tracking,
    # while executable new-action source_refs require independent shared case items.
    citation = 'meeting_action:' + tid
    independent = _adopted_action('facts:source', source='independent-work')
    sole_prior = _adopted_action(citation, source='sole-prior-work')
    mixed_prior = {**independent, 'source_action_id': 'mixed-prior-work',
                   'source_refs': ['facts:source', citation]}
    event = {'claims': [{'claim': 'Distinct work', 'evidence_refs': [citation]}],
             'summary_evidence_refs': [citation], 'synthesis': {'summary': 'Review pending evidence',
                 'outcome': 'actions_adopted', 'proposals': [],
                 'actions': [collision, independent, sole_prior, mixed_prior], 'action_reviews': []}}
    jsonschema.validate(event, _meeting_event_content_schema({'round': 'synthesis'}))
    actions, reviews, rejected = meetings_mod._validate_adopted_actions(
        event['synthesis'], meeting, {'facts:source', citation})
    reason = 'source_action_id_is_unresolved_research_ticket_reference'
    assert actions == [{**independent, 'state': 'dispatch_pending'}] and reviews == []
    assert rejected == [
        {'index': 0, 'reason': reason},
        {
            'index': 2,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'sole-prior-work',
            'valid_source_refs': [],
            'prior_work_refs': [],
            'unscreened_ref_count': 1,
        },
        {
            'index': 3,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'mixed-prior-work',
            'valid_source_refs': [
                {'kind': 'meeting_case_item', 'artifact_id': 'facts:source', 'meeting_id': 'paged-source'}
            ],
            'prior_work_refs': [],
            'unscreened_ref_count': 1,
        },
    ]
    assert owner.requests == []  # No existence oracle or continuation scan.
    # An older frozen response reaches the same guard, then closes/retries using
    # the independent action's ordinary receipt rather than another chair turn.
    meeting.update(action_decision_frozen=True, synthesis=copy.deepcopy(event['synthesis']))
    ledger = tmp_path / 'dispatch.json'
    refused, issued, refused_sole, refused_mixed = mo.dispatch_meeting_actions(
        meeting, transport=owner, store_path=ledger)
    assert refused['state'] == 'rejected' and refused['rejection_reason'] == reason
    assert refused_sole['state'] == 'rejected' and refused_sole['rejection_reason'] == 'prior_submission_not_source_support'
    assert refused_mixed['state'] == 'rejected' and refused_mixed['rejection_reason'] == 'prior_submission_not_source_support'
    assert not refused.get('ticket_id') and not refused.get('dispatch_error')
    assert not refused_sole.get('ticket_id') and not refused_mixed.get('ticket_id')
    assert issued['ticket_id'] and len(owner.tickets) == 1
    assert len(owner.requests) == 1 and owner.requests[0][0] == 'POST'
    assert len(json.loads(ledger.read_text())['proposals']) == 1
    before = len(owner.requests)
    restored = json.loads(json.dumps(meeting))
    assert mo.dispatch_meeting_actions(restored, transport=owner, store_path=ledger) == [
        refused, issued, refused_sole, refused_mixed]
    assert len(owner.requests) == before


@pytest.mark.parametrize('source', [
    'rt-action-' + 'a' * 31, 'rt-action-' + 'a' * 33, 'rt-action-' + 'A' * 32,
    'rt-action-' + 'g' * 32, 'independent:rt-action-' + 'a' * 32,
    'rt-action-' + 'a' * 32 + ':new-work', 'meeting_action:independent-source',
])
def test_only_exact_research_ticket_namespace_is_reserved(source):
    from services.consultation.meeting_outputs import action_source_identity_error
    assert action_source_identity_error(source, {'prior_actions': []}) is None


@pytest.mark.parametrize('source', ['original-ticket', 'rt-action-' + 'a' * 32,
                                    'meeting_action:rt-action-' + 'b' * 32])
@pytest.mark.parametrize('keep_ledger', [True, False])
def test_historical_duplicate_receipt_and_origin_are_retained(tmp_path, monkeypatch, keep_ledger, source):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    owner = _ActionResearchBoundary()
    meeting = {'tenant_id': TENANT, 'meeting_id': 'historical-duplicate',
               'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
               'synthesis': {'actions': [_adopted_action(source=source)]}}
    ledger = tmp_path / 'dispatch.json'
    # Produce a historical receipt under the old writer, then restore the guard.
    with monkeypatch.context() as old_writer:
        old_writer.setattr('services.consultation.meeting_outputs.action_source_identity_error', lambda *_: None)
        delivered = dispatch_meeting_actions(meeting, transport=owner, store_path=ledger)
    meeting.update(prior_actions=[{'action_id': source}], actions=copy.deepcopy(delivered))
    historical = copy.deepcopy(meeting)
    if not keep_ledger:
        ledger = tmp_path / 'fresh-ledger.json'
    def no_call(*args):
        pytest.fail('historical receipt must not issue a new owner call')
    assert dispatch_meeting_actions(meeting, transport=no_call, store_path=ledger) == delivered
    assert meeting == historical and len(owner.tickets) == 1


def test_new_review_dispositions_use_schedule_watermark_without_archival_scan(tmp_path, monkeypatch):
    from services.consultation.meeting_outputs import read_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    store = ConsultationStore(str(tmp_path / 'schedule'))
    schedule = {'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
                'action_review_watermark': '2026-11-22T00:00:00Z',
                'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}}
    store.put_meeting_schedule(schedule)
    assert store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1') == schedule
    assert store.get_meeting_schedule('foreign', 'persona-alpha', 'MT-1') is None
    owner = _ActionResearchBoundary()
    m = {'tenant_id': TENANT, 'meeting_id': 'm2', 'meeting_series': schedule['meeting_series'],
         'previous_action_review_at': schedule['action_review_watermark'],
         'metadata': {'prior_actions_page_tokens': {'reviewed': 'same-scope-keyset'}}}
    result = read_meeting_actions(m, transport=owner)
    assert result['status'] == 'ok'
    queries = [urllib.parse.parse_qs(r[1].query) for r in owner.requests]
    assert all(q.get('updated_after') is None for q in queries[:2])
    assert queries[2]['updated_after'] == ['2026-11-22T00:00:00Z']
    # A legacy cursor without a scan start must restart safely.
    assert 'page_token' not in queries[2]
    assert result['scan']['started_at'] and not result['scan']['page_tokens']
    # A first-page failure can persist an empty cursor map with a scan start.
    # Legacy metadata must not override that authoritative restart position.
    m['action_review_scan'] = result['scan']
    read_meeting_actions(m, transport=owner)
    assert 'page_token' not in urllib.parse.parse_qs(owner.requests[-1][1].query)


def _named_original_owner():
    owner = _ActionResearchBoundary()
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    for tid in ('rt-first', 'rt-second'):
        owner.tickets[tid] = {'ticket_id': tid, 'tenant_id': TENANT, 'action_state': 'submitted', 'revision': 1,
                              'evidence_refs': [], 'owner': 'persona-alpha',
                              'meeting_action': {**series, 'meeting_id': 'older', 'source_action_id': tid}}
    return owner, series


@pytest.mark.parametrize('named', ['rt-first', 'rt-second'])
def test_named_original_is_read_first_not_replaced_by_page_order(monkeypatch, named):
    from services.consultation.meeting_outputs import read_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    owner, series = _named_original_owner()
    m = {'tenant_id': TENANT, 'meeting_id': 'm-new', 'meeting_series': series,
         'continue_ticket_id': named, 'submission_revision': 1}
    result = read_meeting_actions(m, transport=owner)
    assert result['named_original'] == {'ticket_id': named, 'expected_revision': 1, 'revision': 1, 'status': 'ok'}
    assert result['items'][0]['action_id'] == named and result['items'][0]['named_original'] is True
    assert [i['action_id'] for i in result['items']].count(named) == 1
    # A background citation keeps the lane-only behaviour and reports no named original.
    plain = read_meeting_actions({k: v for k, v in m.items() if k not in {'continue_ticket_id', 'submission_revision'}},
                                 transport=owner)
    assert 'named_original' not in plain and not any(i.get('named_original') for i in plain['items'])


@pytest.mark.parametrize('ticket,revision,reason', [
    ('rt-second', 2, 'named_original_revision_changed'),
    ('rt-missing', 1, None),
])
def test_named_original_failure_states_exact_reason_without_substitute(monkeypatch, ticket, revision, reason):
    from services.consultation.meeting_outputs import read_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    owner, series = _named_original_owner()
    m = {'tenant_id': TENANT, 'meeting_id': 'm-new', 'meeting_series': series,
         'continue_ticket_id': ticket, 'submission_revision': revision}
    result = read_meeting_actions(m, transport=owner)
    receipt = result['named_original']
    assert receipt['status'] == 'unavailable' and receipt['ticket_id'] == ticket
    if reason:
        assert receipt['reason'] == reason
    assert result['status'] in {'degraded', 'unavailable'}
    assert not any(i.get('named_original') for i in result['items'])


def test_named_original_budget_strip_marks_named_original_unavailable(monkeypatch):
    from services.consultation import meeting_outputs
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meeting_outputs, "_SHARED_ACTION_CONTEXT_BUDGET_BYTES", 4096)
    owner, series = _named_original_owner()
    owner.tickets["rt-first"]["evidence_refs"] = [
        {"kind": "research_note", "artifact_id": "n-1", "checksum": "c-1"}
    ]
    owner.notes["n-1"] = {
        "note_id": "n-1", "title": "t-1", "body": "x" * 6000, "source_refs": [],
        "_meeting_binding": {"tenant_id": TENANT, "ticket_id": "rt-first"},
        "_meeting_digest": "c-1",
    }
    m = {'tenant_id': TENANT, 'meeting_id': 'm-new', 'meeting_series': series,
         'continue_ticket_id': 'rt-first', 'submission_revision': 1}
    result = meeting_outputs.read_meeting_actions(m, transport=owner)
    assert result['status'] == 'degraded'
    assert result['named_original']['status'] == 'unavailable'
    assert result['named_original']['reason'] == 'shared_action_context_byte_budget'
    assert result['items'][0]['evidence_available'] is False


def test_oversize_shared_case_and_provider_envelope_are_refused_without_truncating_work():
    with pytest.raises(meetings_mod.MeetingRefusedError, match='256 KiB'):
        meetings_mod._attach_meeting_action_case({'groups': {}, 'unexpected_owner_payload': 'x' * 262145}, [])
    with pytest.raises(meetings_mod.MeetingRefusedError, match='2 MiB'):
        meetings_mod._check_meeting_prompt_budget({'meeting': {'prior_actions': [{'deliverable': 'x' * 2097153}]}})


@pytest.fixture(params=['scripted', 'real_owner'])
def action_owner_contract(request, monkeypatch):
    """Run stable component cases and optionally the unmerged real owner contract.

    Supply MEETING_ACTION_RESEARCH_OWNER_SOURCE to compose a frozen Research
    work package before integration; after integration the normal import works.
    Only persistence is isolated, not create/list normalization or cursor logic.
    """
    import importlib.util
    import os
    import sqlite3
    owner = _ActionResearchBoundary()
    if request.param == 'scripted':
        original = owner.__call__
        def send(method, url, headers, body):
            if method != 'GET' or urllib.parse.urlsplit(url).path != '/api/research/tickets':
                return original(method, url, headers, body)
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            rows = sorted((r for r in owner.tickets.values()
                if r['tenant_id'] == headers['X-Tenant-Id']
                and r['meeting_action']['meeting_type'] == q['meeting_type'][0]
                and r['meeting_action']['subject_ref'] == q['subject_ref'][0]
                and r['action_state'] in q['action_state'][0].split(',')
                and r['updated_at'] >= q.get('updated_after', [''])[0]
                and r['ticket_id'] > q.get('page_token', [''])[0]), key=lambda r: r['ticket_id'])
            size = int(q['page_size'][0])
            return 200, {'data': copy.deepcopy(rows[:size]), 'page_info': {
                'next_page_token': rows[size - 1]['ticket_id'] if len(rows) > size else None}}
        owner.send = send
        return owner
    source = os.getenv('MEETING_ACTION_RESEARCH_OWNER_SOURCE')
    if source:
        spec = importlib.util.spec_from_file_location('meeting_contract_research_owner', source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    else:
        from services.research import write_owner as module
    if not hasattr(module.ResearchWriteOwner, '_create_meeting_ticket'):
        pytest.skip('Research owner work package not integrated; supply its frozen source explicitly')
    real = module.ResearchWriteOwner.__new__(module.ResearchWriteOwner)
    ctx = SimpleNamespace(tenant_id=TENANT, actor_id='consultation-svc', roles={'service', 'viewer'})
    class SqlBoundary:
        table = 'tickets'
        _decode_payload = staticmethod(json.loads)
        def get(self, tid):
            return copy.deepcopy(owner.tickets.get(tid))
        @contextmanager
        def _connect(self):
            with sqlite3.connect(':memory:') as conn:
                conn.execute('CREATE TABLE tickets (record_id TEXT PRIMARY KEY, payload TEXT)')
                conn.executemany('INSERT INTO tickets VALUES (?, ?)',
                    [(tid, json.dumps(row)) for tid, row in owner.tickets.items()])
                self.conn = conn
                yield self
        def execute(self, sql, params):
            # Preserve the owner's actual SQL filtering/order/limit. Translate
            # only PostgreSQL placeholders, array syntax and timestamp casts.
            values = []
            for value in params:
                if isinstance(value, list):
                    sql = sql.replace('= ANY(%s)', 'IN (' + ','.join('?' for _ in value) + ')', 1)
                    values.extend(value)
                else:
                    values.append(value)
            return self.conn.execute(sql.replace('::timestamptz', '').replace('%s', '?'), values)
    real._tickets_store = SqlBoundary()
    owner.list_research_tickets = real.list_research_tickets
    owner.get_research_ticket = real.get_research_ticket
    def insert(store, tid, row, **kwargs):
        if tid in owner.tickets:
            return False, owner.tickets[tid]
        owner.tickets[tid] = copy.deepcopy(row)
        return True, owner.tickets[tid]
    real._bounded_action_insert = insert
    def send(method, url, headers, body):
        if '/notes/' in urllib.parse.urlsplit(url).path:
            return owner(method, url, headers, body)
        if method == 'POST':
            return 201, real._create_meeting_ticket(**body, actor_id=ctx.actor_id, context=ctx, ticket_id=None)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        return 200, real.list_research_tickets(context=ctx, meeting_linked=True, statuses=None, owner=None,
            meeting_type=q['meeting_type'], subject_ref=q['subject_ref'], action_states=q['action_state'].split(','),
            due_before=None, submitted_after=None, updated_after=q.get('updated_after'),
            page_size=int(q['page_size']), page_token=q.get('page_token'))
    owner.send = send
    return owner


@pytest.mark.parametrize('use_due', [False, True])
def test_adoption_normalizes_before_freeze_and_real_owner_receipt(tmp_path, monkeypatch, action_owner_contract, use_due):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    raw = {k: (' ' + v + ' ' if isinstance(v, str) else v) for k, v in _adopted_action().items()}
    raw['source_refs'] = [' facts:source ']
    if use_due:
        raw['due_at'] = '2026-11-20T00:00:00+00:00'
    else:
        raw.pop('due_at')
        raw['next_review'] = ' next weekly review '
    meeting = {'tenant_id': TENANT, 'meeting_id': 'normalization',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
        'participant_action_capabilities': [{'persona_id': 'persona-alpha', 'status': 'allowed',
            'can_receive_persona_action': True, 'allowed_deliverables': ['research_note']}]}
    actions, _, rejected = meetings_mod._validate_adopted_actions({'actions': [raw]}, meeting, {'facts:source'})
    assert not rejected and len(actions) == 1
    assert all(v == v.strip() for v in actions[0].values() if isinstance(v, str))
    assert actions[0]['source_refs'] == ['facts:source']
    _, _, rejected = meetings_mod._validate_adopted_actions({'actions': [raw, {**raw, 'source_action_id': 'chair-1'}]}, meeting, {'facts:source'})
    assert rejected == [{'index': 1, 'reason': 'duplicate_source_action_id'}]
    meeting['synthesis'] = {'actions': actions}
    calls = []
    def transport(*args):
        calls.append(copy.deepcopy(args[3]))
        code, reply = action_owner_contract.send(*args)
        return (code, {}) if len(calls) == 1 else (code, reply)  # durable write, lost receipt
    ledger = tmp_path / 'dispatch.json'
    assert dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)[0]['state'] == 'dispatch_pending'
    result = dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)[0]
    assert result['state'] == 'open' and result['dispatch_error'] is None
    dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)
    assert len(calls) == 2 and calls[0] == calls[1] and len(action_owner_contract.tickets) == 1


def test_review_traversal_revisits_concurrent_earlier_keys_for_chair(tmp_path, monkeypatch, action_owner_contract):
    from services.consultation import meeting_outputs as outputs
    from datetime import datetime, timezone
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kw: ([], None))
    monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 11, 21, tzinfo=timezone.utc))
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    for i in range(1, 10):
        tid = 'rt-action-' + f'{i:032x}'
        action_owner_contract.tickets[tid] = {'ticket_id': tid, 'tenant_id': TENANT,
            'owner': 'persona-alpha', 'meeting_action': {**series, 'meeting_id': 'origin',
                'deliverable': 'Compare costs', 'acceptance_criterion': 'Measured costs', 'assignee_kind': 'persona'},
            'action_state': 'accepted', 'revision': 1, 'updated_at': '2026-11-20T12:00:00Z', 'evidence_refs': []}
    participants = [{'persona_id': f'participant-{i}', 'trading': True, 'role': 'chair' if i == 0 else 'participant'} for i in range(5)]
    store = ConsultationStore(str(tmp_path / 'scan'))
    def close_page(number, schedule):
        meeting = {'tenant_id': TENANT, 'meeting_id': f'review-{number}', 'meeting_series': series,
            'created_at': '2026-11-23T00:00:00Z', 'meeting_code': 'MT-1', 'meeting_type': 'MT-1',
            'topic': 'Review results', 'chair_persona_id': 'participant-0', 'trace_id': 'scan',
            'participants': participants, 'rounds': [],
            'previous_action_review_at': schedule.get('action_review_watermark'),
            'action_review_scan': schedule.get('action_review_scan') or {},
            'synthesis': {'summary': 'Read this page', 'outcome': 'completed_no_proposal', 'proposals': []}}
        read = outputs.read_meeting_actions(meeting, transport=action_owner_contract.send)
        assert read['status'] == 'ok' and len(read['items']) <= 3
        assert all(p['returned'] <= 1 for p in read['pages'].values())
        meeting.update(prior_actions=read['items'], prior_action_evidence=read['evidence'],
            prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}})
        meetings_mod._close_persona_meeting(store=store, meeting=meeting, spec={'cadence': 'weekly'}, memory_url='unused')
        saved = store.get_meeting_schedule(TENANT, 'participant-0', 'MT-1')
        for p in participants[1:]:
            peer = store.get_meeting_schedule(TENANT, p['persona_id'], 'MT-1')
            assert peer['last_run_at'] == saved['last_run_at'] and peer['next_due_at'] == saved['next_due_at']
            assert not {'meeting_series', 'action_review_watermark', 'action_review_scan'} & peer.keys()
        return read, saved
    first, schedule = close_page(1, {'action_review_watermark': '2026-11-20T00:00:00Z'})
    assert len(first['items']) == 1 and first['pages']['reviewed']['has_more']
    # Both a new accepted item and a new disposition on a previously seen item
    # sort below the cursor, after page 1 and before the final meeting begins.
    new = copy.deepcopy(next(iter(action_owner_contract.tickets.values())))
    new.update(ticket_id='rt-action-' + '0' * 32, updated_at='2026-11-22T00:00:00Z')
    action_owner_contract.tickets[new['ticket_id']] = new
    changed = action_owner_contract.tickets['rt-action-' + f'{1:032x}']
    changed.update(updated_at='2026-11-22T00:00:00Z', revision=2,
                   review_decision={'decision': 'accept', 'reason': 'New disposition'})
    monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 11, 23, tzinfo=timezone.utc))
    # A failed page leaves its cursor and original scan boundary intact.
    send = action_owner_contract.send
    def failed_page(method, url, headers, body):
        if urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('action_state') == ['accepted']:
            return 503, {}
        return send(method, url, headers, body)
    action_owner_contract.send = failed_page
    failed = outputs.read_meeting_actions({'tenant_id': TENANT, 'meeting_id': 'retry', 'meeting_series': series,
        'action_review_scan': schedule['action_review_scan'],
        'previous_action_review_at': schedule['action_review_watermark']}, transport=failed_page)
    assert failed['status'] == 'unavailable' and failed['scan'] == schedule['action_review_scan']
    action_owner_contract.send = send
    for number in range(2, 9):
        _, schedule = close_page(number, schedule)
        assert schedule['action_review_watermark'] == '2026-11-20T00:00:00Z'
    final, schedule = close_page(9, schedule)
    assert len(final['items']) == 1 and not final['pages']['reviewed']['has_more']
    assert schedule['action_review_watermark'] == '2026-11-21T00:00:00Z'
    assert not schedule['action_review_scan']
    next_scan, schedule = close_page(10, schedule)
    assert [a['action_id'] for a in next_scan['items']] == [new['ticket_id']]
    next_scan, _ = close_page(11, schedule)
    assert [a['action_id'] for a in next_scan['items']] == [changed['ticket_id']]
    assert next_scan['items'][0]['revision'] == 2


@pytest.mark.parametrize('token', ['x' * 129, 17, ''])
def test_owner_continuation_is_bounded_before_schedule_persistence(monkeypatch, token):
    from services.consultation.meeting_outputs import read_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    owner = _ActionResearchBoundary()
    owner.more = token
    read = read_meeting_actions({'tenant_id': TENANT, 'meeting_id': 'invalid-page',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}}, transport=owner)
    assert read['status'] == 'unavailable' and not read['items']
    assert all(p['reason'] == 'research_owner_invalid_continuation_token' for p in read['pages'].values())


@pytest.mark.parametrize('ref_count', [2, 8])
@pytest.mark.parametrize('failure', ['none', 'transient', 'persistent'])
def test_evidence_and_lane_progress_across_distinct_meetings(
        tmp_path, monkeypatch, action_owner_contract, ref_count, failure):
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 11, 21, tzinfo=timezone.utc))
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kw: ([], None))
    owner = action_owner_contract
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    # Unequal lane lengths exercise completed-lane persistence as well as >8
    # tickets with multiple refs. Neither acceptance nor removal drains a lane.
    for lane, state in enumerate(('returned', 'submitted', 'accepted')):
        for i in range(9 + lane):
            tid = 'rt-action-' + f'{lane * 100 + i:032x}'
            refs = []
            for r in range(ref_count):
                aid = f'note-{lane}-{i}-{r}'
                refs.append({'kind': 'research_note', 'artifact_id': aid, 'checksum': aid})
                owner.notes[aid] = {'title': 'Measured deliverable', 'body': 'Actual result',
                    'source_refs': ['facts:source'], '_meeting_digest': aid,
                    '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid}}
            owner.tickets[tid] = {'ticket_id': tid, 'tenant_id': TENANT, 'owner': 'persona-alpha',
                'meeting_action': {**series, 'meeting_id': 'origin', 'assignee_kind': 'persona',
                    'deliverable': 'Measure costs', 'acceptance_criterion': 'Compare measured costs'},
                'action_state': state, 'revision': 1, 'updated_at': '2026-11-20T12:00:00Z',
                'evidence_refs': refs}
    send = owner.send
    requests, failed = [], []
    def transport(method, url, headers, body):
        requests.append(urllib.parse.urlsplit(url))
        if url.endswith('/notes/note-1-0-0') and failure != 'none':
            if failure == 'persistent' or not failed:
                failed.append(url)
                return 503, {}
        return send(method, url, headers, body)
    store = ConsultationStore(str(tmp_path / 'fair-scan'))
    watermark = '2026-11-20T00:00:00Z'
    schedule = {'action_review_watermark': watermark}
    seen = [set(), set()]
    for number in range(22):
        meeting = {'tenant_id': TENANT, 'meeting_id': f'evidence-review-{number}',
            'meeting_series': series, 'meeting_code': 'MT-1', 'meeting_type': 'MT-1',
            'topic': 'Review deliverables',
            'chair_persona_id': 'persona-alpha', 'trace_id': 'fair-review', 'rounds': [],
            'participants': [{'persona_id': 'persona-alpha', 'trading': True, 'role': 'chair'}],
            'previous_action_review_at': schedule.get('action_review_watermark'),
            'action_review_scan': schedule.get('action_review_scan') or {},
            'synthesis': {'summary': 'Read actual results; retain pending work',
                          'outcome': 'completed_no_proposal', 'proposals': []}}
        requests.clear()
        read = outputs.read_meeting_actions(meeting, transport=transport)
        assert read['status'] == 'ok' and len(read['items']) <= 3
        assert len([p for p in requests if '/notes/' in p.path]) <= 24
        assert len([p for p in requests if p.path == '/api/research/tickets']) <= 3
        assert len(json.dumps(read).encode()) <= 524288
        assert len(read['evidence']) == ref_count * len(read['items'])
        assert all(e.get('reason') != 'evidence_read_budget_exhausted' for e in read['evidence'])
        seen[number // 11].update(a['action_id'] for a in read['items'])
        for item in read['items']:
            records = [e for e in read['evidence'] if e['action_id'] == item['action_id']]
            available = all(e['status'] == 'ok' for e in records)
            assert item['evidence_available'] == available
            assert all(e.get('content', {}).get('body') == 'Actual result' for e in records if e['status'] == 'ok')
            if not available and item['state'] == 'submitted':
                review = {'action_id': item['action_id'], 'decision': 'accept', 'reason': 'Meets costs',
                    'acceptance_criterion': item['acceptance_criterion'], 'evidence_refs': item['evidence_refs']}
                assert not meetings_mod._validate_adopted_actions(
                    {'action_reviews': [review]}, {'prior_actions': read['items']}, set())[1]
        meeting.update(prior_actions=read['items'], prior_action_evidence=read['evidence'],
            prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}})
        meetings_mod._close_persona_meeting(store=store, meeting=meeting,
            spec={'cadence': 'weekly'}, memory_url='unused')
        schedule = store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1')
        if schedule.get('action_review_scan'):
            assert schedule['action_review_scan']['completed_lanes'] == []
        if number == 8:
            # outstanding reached its tail; submitted & reviewed keep advancing without skipping outstanding
            assert 'outstanding' not in schedule['action_review_scan']['page_tokens']
            assert set(schedule['action_review_scan']['page_tokens']) == {'submitted', 'reviewed'}
        if number == 9:
            assert 'submitted' not in schedule['action_review_scan']['page_tokens']
            assert set(schedule['action_review_scan']['page_tokens']) == {'outstanding', 'reviewed'}
        if number == 10:
            # reviewed finished: watermark advances only when clean, while active independent cursors stay.
            assert schedule['action_review_scan']['started_at'] is None
            assert schedule['action_review_scan']['evidence_failed'] is False
            assert set(schedule['action_review_scan']['page_tokens']) == {'outstanding', 'submitted'}
            assert schedule['action_review_watermark'] == (watermark if failure != 'none' else '2026-11-21T00:00:00Z')
            # Keep the second clean scan populated as new dispositions; failures
            # instead retry all original obligations with the unchanged watermark.
            for ticket in owner.tickets.values():
                ticket['updated_at'] = '2026-11-22T00:00:00Z'
            monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 11, 23, tzinfo=timezone.utc))
    assert seen == [set(owner.tickets), set(owner.tickets)]
    assert schedule['action_review_scan']['started_at'] is None
    assert schedule['action_review_scan']['completed_lanes'] == []
    assert schedule['action_review_watermark'] == (watermark if failure == 'persistent' else '2026-11-23T00:00:00Z')
    assert len(failed) == (0 if failure == 'none' else 1 if failure == 'transient' else 3)


@pytest.mark.parametrize('backend', ['jsonl', 'postgres'])
def test_series_checkpoints_replay_existing_schedule_events_without_eviction(tmp_path, monkeypatch, backend):
    """Legacy schedule events already contain every subject's last checkpoint."""
    from services.consultation.store import PostgresConsultationStore
    if backend == 'postgres':
        import sys
        from services.consultation.test_postgres_store import _make_fake_psycopg, _reset_fake_connection
        _reset_fake_connection()
        fake, connection = _make_fake_psycopg()
        monkeypatch.setitem(sys.modules, 'psycopg', fake)
        make_store = lambda: PostgresConsultationStore(dsn='postgresql://component/db', bootstrap=False)
        events = lambda: copy.deepcopy(connection.lifecycle_rows)
    else:
        make_store = lambda: ConsultationStore(str(tmp_path / 'legacy-series'))
        events = lambda: (tmp_path / 'legacy-series' / 'consult_lifecycle_events.jsonl').read_bytes()
    store = make_store()
    expected = []
    for number in range(24):
        checkpoint = {'meeting_series': {'meeting_type': 'MT-2', 'subject_ref': f'strategy:cost-{number}'},
            'action_review_watermark': '2026-11-20T00:00:00Z',
            'action_review_scan': {'started_at': '2026-11-21T00:00:00Z',
                'page_tokens': {'outstanding': f'ticket-{number}'},
                'completed_lanes': ['submitted'], 'evidence_failed': bool(number % 2)}}
        expected.append(checkpoint)
        store.put_meeting_schedule({'tenant_id': TENANT, 'persona_id': 'persona-alpha',
            'meeting_type': 'MT-2', **checkpoint})
    # Attendance writes only cadence; neither it nor many newer subjects may
    # erase an unfinished scan. There is still only one cadence slot.
    store.put_meeting_schedule({'tenant_id': TENANT, 'persona_id': 'persona-alpha',
        'meeting_type': 'MT-2', 'next_due_at': '2026-11-24T00:00:00Z'})
    before = events()
    store = make_store()
    assert len(store.list_meeting_schedules()) == 1
    for checkpoint in expected:
        series = checkpoint['meeting_series']
        assert store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-2', meeting_series=series) == checkpoint
        for tenant, chair, code in [('foreign', 'persona-alpha', 'MT-2'),
                                    (TENANT, 'persona-beta', 'MT-2'), (TENANT, 'persona-alpha', 'MT-1')]:
            assert store.get_meeting_schedule(tenant, chair, code, meeting_series=series) is None
    assert store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-2',
        meeting_series={'meeting_type': 'MT-2', 'subject_ref': 'strategy:unknown'}) is None
    assert events() == before  # Replay and exact-key reads perform no migration/write.


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('http_execution', [False, True])
@pytest.mark.parametrize('same_chair', [False, True])
def test_interleaved_series_keep_owned_review_state(
        tmp_path, monkeypatch, action_owner_contract, restart, http_execution, same_chair):
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kw: ([], None))
    monkeypatch.setattr(meetings_mod, 'build_participant_pre_read', lambda **kw: [])
    monkeypatch.setattr(meetings_mod, '_participant_action_capability', lambda tenant, pid:
        {'persona_id': pid, 'status': 'advisory_only', 'can_receive_persona_action': False})
    chairs = ('persona-alpha', 'persona-alpha' if same_chair else 'persona-beta')
    subjects = ('strategy:cost-a', 'strategy:cost-b') if same_chair else tuple(f'pool:{p}' for p in chairs)
    code = 'MT-2' if same_chair else 'MT-1'
    series = {ref: {'meeting_type': code, 'subject_ref': ref} for ref in subjects}
    owner = action_owner_contract
    expected = {ref: set() for ref in subjects}
    for lane, (chair, ref) in enumerate(zip(chairs, subjects)):
        for state in ('open', 'accepted'):
            for i in range(3):
                tid = 'rt-action-' + f'{lane * 100 + (10 if state == "accepted" else 0) + i:032x}'
                owner.tickets[tid] = {'ticket_id': tid, 'tenant_id': TENANT, 'owner': chair,
                    'meeting_action': {**series[ref],
                        'meeting_id': 'origin', 'assignee_kind': 'persona',
                        'deliverable': 'Compare costs', 'acceptance_criterion': 'Measured costs'},
                    'action_state': state, 'revision': 0, 'evidence_refs': [],
                    'updated_at': '2026-11-20T12:00:00Z'}
                expected[ref].add(tid)
    store_dir = str(tmp_path / 'interleaved')
    store = ConsultationStore(store_dir)
    for lane, (chair, ref) in enumerate(zip(chairs, subjects)):
        store.put_meeting_schedule({'tenant_id': TENANT, 'persona_id': chair, 'meeting_type': code,
            'meeting_series': series[ref],
            'action_review_watermark': f'2026-11-{19 + lane}T00:00:00Z', 'action_review_scan': {}})
    seen = {ref: [] for ref in subjects}
    if http_execution:
        from fastapi.testclient import TestClient
        from services.consultation import workflow_executor as executor
        monkeypatch.setenv('CONSULTATION_AUTH_REQUIRED', 'true')
        monkeypatch.setenv('CONSULTATION_SERVICE_TOKEN', SERVICE_TOKEN)
        monkeypatch.setenv('PANTHEON_TENANT_ID', TENANT)
        monkeypatch.setattr(consultation_main, 'workflow_state', None)
        client = TestClient(consultation_main.app)
        headers = {'Authorization': f'Bearer {SERVICE_TOKEN}', 'X-Pantheon-Tenant-Id': TENANT,
                   'X-Pantheon-Service-Actor': ACTOR}
        def api_get(config, path):
            reply = client.get(path, headers=headers)
            assert reply.status_code == 200, reply.text
            return reply.json()
        def api_post(config, path, payload):
            reply = client.post(path, headers=headers, json=payload)
            assert reply.status_code in {200, 201, 202}, reply.text
            return reply.json()
        monkeypatch.setattr(executor, '_api_get', api_get)
        monkeypatch.setattr(executor, '_api_post', api_post)
    class Provider:
        def obtain(self, *, tenant_id, request, participant_scope):
            ctx = request['meeting']
            assert ctx['prior_actions'] and all(a['action_id'] in expected[current_ref] for a in ctx['prior_actions'])
            cid = request['case_file']['groups']['facts']['items'][0]['item_id']
            event = {'claims': [{'claim': 'Review original obligations', 'evidence_refs': [cid]}],
                     'summary_evidence_refs': [cid]}
            if ctx['round'] == 'synthesis':
                event['synthesis'] = {'summary': 'Retain the original work', 'outcome': 'completed_no_proposal',
                    'proposals': [], 'actions': [], 'no_action_reason': 'Original deliverables remain assigned'}
            else:
                event.update(stance='approve', confidence=.8, citations=[cid], accepted=[], disputed=[],
                             changed=False, proposals=[])
            return SimpleNamespace(event_content=event, summary='Review original obligations', evidence=[],
                                   confidence=.8, recommendation='approve')
    with outputs.output_routing_context(transport=owner.send, store_path=tmp_path / 'dispatch.json'):
        for number, (current_chair, current_ref) in enumerate(tuple(zip(chairs, subjects)) * 3):
            if restart:
                store = ConsultationStore(store_dir)
            peer = 'persona-risk-officer' if same_chair else next(p for p in chairs if p != current_chair)
            other_ref = next(ref for ref in subjects if ref != current_ref)
            other_chair = chairs[subjects.index(other_ref)]
            peer_before = store.get_meeting_schedule(TENANT, other_chair, code, meeting_series=series[other_ref])
            monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 11, 21, number, tzinfo=timezone.utc))
            meeting, _ = meetings_mod.convene_persona_meeting(store=store, workflow_state=None, tenant_id=TENANT,
                payload={'meeting_type': code, 'topic': 'Review pool alternatives',
                         'iso_week': f'2026-W{47 + number}',
                         'convened_by': {'kind': 'persona', 'id': current_chair},
                         'participants': [current_chair, peer], 'subject_ref': current_ref},
                idempotency_key=f'interleaved-{number}')
            execution_store = store
            if http_execution:
                monkeypatch.setattr(consultation_main, 'store', store)
                execution_store = executor._HttpMeetingStoreProxy(ExecutorConfig.from_env(), meeting['meeting_id'], 'review')
            closed = meetings_mod.execute_persona_meeting(store=execution_store, meeting_id=meeting['meeting_id'],
                                                          tenant_id=TENANT, provider=Provider())
            assert closed['status'] == 'closed' and len(closed['rounds']) == 2
            assert not closed['rejected_positions']
            seen[current_ref].extend(a['action_id'] for a in closed['prior_actions'])
            peer_after = store.get_meeting_schedule(TENANT, other_chair, code, meeting_series=series[other_ref])
            assert peer_after == peer_before
            assert store.get_meeting_schedule(TENANT, current_chair, code)['last_run_at'] == closed['closed_at']
            if not same_chair:
                assert store.get_meeting_schedule(TENANT, peer, code)['last_run_at'] == closed['closed_at']
    store = ConsultationStore(store_dir)
    for lane, (chair, ref) in enumerate(zip(chairs, subjects)):
        assert set(seen[ref]) == expected[ref] and len(seen[ref]) == 6
        saved = store.get_meeting_schedule(TENANT, chair, code, meeting_series=series[ref])
        assert saved['meeting_series'] == series[ref]
        assert not saved['action_review_scan']
        assert saved['action_review_watermark'] == f'2026-11-21T0{lane}:00:00Z'


@pytest.mark.parametrize('convener', [
    {'kind': 'persona', 'id': 'persona-alpha'},
    {'kind': 'operator', 'id': 'op-1'},
])
@pytest.mark.parametrize('assignee', ['operator', 'invented-human-user'])
def test_human_action_normal_adapter_two_round_close_targets_existing_inbox(
        stack, tmp_path, monkeypatch, convener, assignee):
    """No approval/capital prerequisite: a human must obtain a real document."""
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    monkeypatch.setattr(meetings_mod, 'build_participant_pre_read', lambda **kwargs: [])
    requirement = 'Only a human can obtain the broker-signed historical fee statement.'
    raw = {**_adopted_action(), 'assignee_kind': 'human', 'assignee': assignee,
           'deliverable': 'Provide the broker-signed historical fee statement',
           'acceptance_criterion': 'Statement covers the full prior quarter and lists every fee',
           'human_requirement': requirement}
    stack['double'].custom_proposals = []
    stack['double'].custom_actions = [raw]
    created = open_persona_meeting(
        base_url=stack['api_url'], token=SERVICE_TOKEN, tenant_id=TENANT,
        meeting_type='MT-1', topic='Resolve missing historical fee evidence',
        convened_by=convener, subject_ref='persona:persona-alpha',
        participants=['persona-alpha', 'persona-risk-officer'],
        idempotency_key='human-work', iso_week='2026-W47')
    cfg = stack['cfg']
    provider = HttpContributionProvider(endpoint=cfg.provider_url, bearer_token=cfg.provider_token,
        service_actor=cfg.provider_service_actor, timeout_seconds=cfg.timeout_seconds)
    owner = _ActionResearchBoundary()
    with output_routing_context(transport=owner, store_path=tmp_path / 'human-dispatch.json'):
        meeting = meetings_mod.execute_persona_meeting(store=consultation_main.store,
            meeting_id=created['meeting_id'], tenant_id=TENANT, provider=provider)
        calls_before_retry = len(stack['double'].calls)
        meetings_mod.execute_persona_meeting(store=consultation_main.store,
            meeting_id=created['meeting_id'], tenant_id=TENANT, provider=provider)
    assert meeting['status'] == 'closed' and len(meeting['rounds']) == 2
    assert meeting['synthesis']['proposals'] == []
    assert len(stack['double'].calls) == calls_before_retry == 5
    prompt = stack['double'].calls[-1]['prompt']
    assert 'existing tenant operator inbox' in prompt and 'Do not invent usernames' in prompt
    if assignee != 'operator':
        assert not owner.tickets and meeting['actions'] == []
        assert meeting['synthesis']['rejected_actions'] == [
            {'index': 0, 'reason': 'human_assignee_unresolvable_use_operator_inbox'}]
        return
    ticket, = owner.tickets.values()
    action, = meeting['actions']
    assert action['assignee'] == ticket['owner'] == 'operator'
    assert action['human_requirement'] == ticket['description'] == requirement
    assert ticket['meeting_action']['deliverable'] == raw['deliverable']
    assert ticket['meeting_action']['acceptance_criterion'] == raw['acceptance_criterion']
    assert ticket['meeting_action']['due_at'] == raw['due_at']
    assert ticket['meeting_action']['assignee_kind'] == 'human'
    assert len([r for r in owner.requests if r[0] == 'POST']) == 1


@pytest.mark.parametrize('requirement', [None, '', '   ', ['invented text'], 23, 'x' * 2001])
def test_human_action_requires_bounded_specific_reason_and_never_dispatches(
        tmp_path, requirement):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    raw = {**_adopted_action(), 'assignee_kind': 'human', 'assignee': 'operator',
           'human_requirement': requirement}
    meeting = {'tenant_id': TENANT, 'meeting_id': 'invalid-human',
               'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}}
    actions, _, rejected = meetings_mod._validate_adopted_actions(
        {'actions': [raw]}, meeting, {'facts:source'})
    assert actions == [] and rejected == [
        {'index': 0, 'reason': 'human_requirement_required_or_unbounded'}]
    # Older frozen producers also fail visibly without issuing an owner request.
    meeting['synthesis'] = {'actions': [raw]}
    def no_owner_call(*args):
        pytest.fail('Invalid human assignment must not reach the owner')
    pending, = dispatch_meeting_actions(meeting, transport=no_owner_call,
                                       store_path=tmp_path / 'ledger.json')
    assert pending['state'] == 'dispatch_pending' and 'ticket_id' not in pending
    assert pending['dispatch_error'] == 'human_requirement_required_or_unbounded'


def test_frozen_invented_human_target_is_unresolved_without_dispatch(tmp_path):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    meeting = {'tenant_id': TENANT, 'meeting_id': 'old-producer',
        'synthesis': {'actions': [{**_adopted_action(), 'assignee_kind': 'human',
            'assignee': 'fabricated-user', 'human_requirement': 'Obtain a signed source document'}]}}
    def no_owner_call(*args):
        pytest.fail('Invented human target must not receive a ticket')
    pending, = dispatch_meeting_actions(meeting, transport=no_owner_call,
                                       store_path=tmp_path / 'ledger.json')
    assert pending['state'] == 'dispatch_pending' and 'ticket_id' not in pending
    assert pending['dispatch_error'] == 'human_assignee_unresolvable_use_operator_inbox'


@pytest.mark.parametrize('assignee,requirement,error', [
    ('obsolete-recipient', 'Retrieve the signed statement',
     'human_assignee_unresolvable_use_operator_inbox'),
    *[('operator', requirement, 'human_requirement_required_or_unbounded')
      for requirement in (None, '', '   ', ['invented text'], 23, 'x' * 2001)],
    ('operator', 'Retrieve the signed statement', None),
])
@pytest.mark.parametrize('historical_collision', [False, True])
def test_cached_human_receipt_preserves_validation_and_historical_collision(
        tmp_path, assignee, requirement, error, historical_collision):
    from services.consultation.meeting_outputs import _DispatchLedger, dispatch_meeting_actions

    source = 'rt-action-' + '1' * 32 if historical_collision else 'request-external-statement'
    tid = 'rt-action-' + '2' * 32
    receipt = {'action_id': tid, 'ticket_id': tid, 'state': 'open',
               'downstream': {'target': 'research_tickets', 'id': tid}, 'dispatch_error': None}
    raw = {**_adopted_action(source=source), 'assignee_kind': 'human',
           'assignee': assignee, 'human_requirement': requirement}
    meeting = {'tenant_id': TENANT, 'meeting_id': 'cached-human', 'prior_actions': [],
               'action_decision_frozen': True, 'synthesis': {'actions': [raw]}}
    path = tmp_path / 'ledger.json'
    _DispatchLedger(path).put(f'meeting-action:{TENANT}:cached-human:{source}', {'receipt': receipt})
    original_ledger = path.read_bytes()

    def no_owner_call(*args, **kwargs):
        pytest.fail('Cached human receipt must not cause an owner call')

    for _ in range(2):
        # Restart with the original frozen action, without receipt fields.
        restored = json.loads(json.dumps(meeting))
        result, = dispatch_meeting_actions(restored, transport=no_owner_call, store_path=path)
        if error and not historical_collision:
            assert result['state'] == 'dispatch_pending' and result['dispatch_error'] == error
            assert 'ticket_id' not in result
        else:
            assert result == {**raw, **receipt}
        assert path.read_bytes() == original_ledger  # Preserve history even when not replayed.


def test_human_reason_frozen_across_lost_receipt_real_owner_create(
        tmp_path, monkeypatch, action_owner_contract):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    requirement = 'Only a human can obtain the broker-signed historical fee statement.'
    raw = {**_adopted_action(), 'assignee_kind': 'human', 'assignee': ' operator ',
           'human_requirement': ' ' + requirement + ' '}
    meeting = {'tenant_id': TENANT, 'meeting_id': 'human-receipt-retry',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}}
    actions, _, rejected = meetings_mod._validate_adopted_actions(
        {'actions': [raw]}, meeting, {'facts:source'})
    assert not rejected
    meeting['synthesis'] = {'actions': actions}
    calls = []
    def transport(*args):
        calls.append(copy.deepcopy(args[3]))
        code, reply = action_owner_contract.send(*args)
        return (200, {}) if len(calls) == 1 else (code, reply)
    path = tmp_path / 'ledger.json'
    pending, = dispatch_meeting_actions(meeting, transport=transport, store_path=path)
    assert pending['state'] == 'dispatch_pending' and 'ticket_id' not in pending
    # A process restart reloads both frozen meeting state and its ledger.
    restored = json.loads(json.dumps(meeting))
    delivered, = dispatch_meeting_actions(restored, transport=transport, store_path=path)
    assert delivered['ticket_id'] and delivered['state'] == 'open'
    dispatch_meeting_actions(restored, transport=transport, store_path=path)
    assert len(calls) == 2 and calls[0] == calls[1]
    ticket, = action_owner_contract.tickets.values()
    assert ticket['owner'] == 'operator' and ticket['description'] == requirement
    assert ticket['meeting_action']['deliverable'] == raw['deliverable']
    assert ticket['meeting_action']['acceptance_criterion'] == raw['acceptance_criterion']
    assert 'human_requirement' not in ticket['meeting_action']  # existing RW-01 schema


def test_human_action_owner_receipt_must_preserve_human_requirement(tmp_path, monkeypatch):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    requirement = 'Only a human can obtain the broker-signed historical fee statement.'
    meeting = {'tenant_id': TENANT, 'meeting_id': 'missing-human-reason',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
        'synthesis': {'actions': [{**_adopted_action(), 'assignee': 'operator',
            'assignee_kind': 'human', 'human_requirement': requirement}]}}
    owner = _ActionResearchBoundary()
    def transport(*args):
        status, receipt = owner(*args)
        receipt['description'] = 'Generic task acknowledgement'
        return status, receipt
    pending, = dispatch_meeting_actions(meeting, transport=transport, store_path=tmp_path / 'ledger.json')
    assert pending['state'] == 'dispatch_pending' and 'ticket_id' not in pending
    assert pending['dispatch_error'] == 'research_owner_human_requirement_mismatch'
    delivered, = dispatch_meeting_actions(meeting, transport=owner, store_path=tmp_path / 'ledger.json')
    assert delivered['ticket_id'] and delivered['dispatch_error'] is None
    assert len(owner.tickets) == 1


@pytest.mark.parametrize('action_owner_contract', ['real_owner'], indirect=True)
def test_human_assignment_reaches_authenticated_tenant_operator_at_real_owner(
        tmp_path, monkeypatch, action_owner_contract):
    """The inbox target resolves through existing RW-01 roles, not a directory."""
    from services.consultation.meeting_outputs import dispatch_meeting_actions, action_snapshot
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    requirement = 'Only a human can obtain the signed external statement for the prior quarter.'
    meeting = {'tenant_id': TENANT, 'meeting_id': 'human-role-delivery',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
        'synthesis': {'actions': [{**_adopted_action(), 'assignee': 'operator',
            'assignee_kind': 'human', 'human_requirement': requirement}]}}
    delivered, = dispatch_meeting_actions(meeting, transport=action_owner_contract.send,
                                         store_path=tmp_path / 'dispatch.json')
    assert delivered['state'] == 'open'
    owner = action_owner_contract
    # This actual person differs from both the model target and the convener.
    operator = SimpleNamespace(tenant_id=TENANT, actor_id='signed-in-alice', roles={'operator'})
    page = owner.list_research_tickets(context=operator, meeting_linked=True, action_states=['open'])
    row, = page['data']
    assert row['ticket_id'] == delivered['ticket_id'] and row['required_actor'] == 'operator'
    ticket = owner.get_research_ticket(row['ticket_id'], context=operator)
    assert ticket['description'] == requirement
    assert row['meeting_action']['deliverable'] == ticket['meeting_action']['deliverable']
    assert row['meeting_action']['acceptance_criterion'] == ticket['meeting_action']['acceptance_criterion']
    for ctx in (
        SimpleNamespace(tenant_id=TENANT, actor_id='unrelated-viewer', roles={'viewer'}),
        SimpleNamespace(tenant_id=TENANT, actor_id='invented-human-user', roles={'human'}),
        SimpleNamespace(tenant_id='foreign-tenant', actor_id='signed-in-alice', roles={'operator'}),
    ):
        assert owner.list_research_tickets(context=ctx, meeting_linked=True)['data'] == []
        assert owner.get_research_ticket(row['ticket_id'], context=ctx) is None
    # Simulate the owner's later disposition; exercise its real projection.
    stored = owner.tickets[row['ticket_id']]
    stored.update(action_state='returned', revision=2, review_decision={
        'decision': 'return', 'reason': 'Signed statement omits March fees', 'review_source': 'next-meeting'})
    returned, = owner.list_research_tickets(context=operator, meeting_linked=True,
                                          action_states=['returned'])['data']
    assert returned['review_decision']['reason'] == 'Signed statement omits March fees'
    assert action_snapshot(returned)['review_decision'] == returned['review_decision']
    assert owner.get_research_ticket(row['ticket_id'], context=operator)['description'] == requirement


@pytest.fixture
def persona_action_policy():
    """Compose the real Persona policy from its frozen source until it merges."""
    import importlib.util
    import os
    source = os.getenv('MEETING_ACTION_PERSONA_POLICY_SOURCE')
    if source:
        spec = importlib.util.spec_from_file_location('meeting_contract_persona_policy', source)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    else:
        from services.control_plane.persona import persona_policy_resolver as module
    if not hasattr(module, 'evaluate_participant_action_capability'):
        pytest.skip('Persona policy not integrated; supply its frozen source explicitly')
    return module.evaluate_participant_action_capability


@pytest.mark.parametrize('feed_access', [False, True])
def test_data_aware_chair_three_personas_normal_engine(
        tmp_path, monkeypatch, action_owner_contract, persona_action_policy, feed_access):
    """Real policy/create/list, isolated owner persistence and HTTP transport; no hosted claim."""
    from contextlib import closing
    from io import BytesIO
    import jsonschema
    from consultation_provider import _meeting_event_content_schema
    from services.consultation.meeting_outputs import action_snapshot
    from services.persona.harness import HarnessSurface, HarnessVersion, digest
    pids = ('persona-2448c7053e33ea48da47', 'persona-6507750312870d03a241', 'persona-ee7112a829d38b9135ac')
    surface = HarnessSurface.model_validate({
        'identity_inputs': ['Cite supplied evidence'], 'guardrails': {'allowed_tools': ['read'],
        'forbidden_solo_actions': ['admit', 'harness_patch']}, 'consult_policy': [],
        'tool_guidance': {'read': 'Read governed evidence'}, 'skills': [],
        'workflow': {'cadence_seconds': 86400, 'steps': ['observe', 'orient', 'decide', 'act', 'learn']},
        'cycle_thresholds': {'minimum_evidence_count': 1, 'minimum_confidence': .8},
        'memory_retrieval_policy': {'scopes': ['own_private', 'institutional'], 'max_items': 8, 'minimum_confidence': .8}})
    personas = {}
    for pid in pids:
        version = HarnessVersion(persona_id=pid, version=1, parent_version=None, patch_id=None,
            created_at='2026-11-23T00:00:00Z', created_by='operator', surface=surface,
            content_digest=digest(surface.model_dump(mode='json')))
        personas[pid] = {'persona_id': pid, 'tenant_id': TENANT, 'status': 'active', 'lifecycle_state': 'paper_owner',
            'required_data_sources': [
                {'dataset': 'tw_price_daily', 'market': 'TW', 'cadence': 'daily', 'source_class': 'live_pull',
                 'connector_candidates': ['tw-twse-tpex-official-market'],
                 'policy_gates': ['require_connector_approved', 'require_schedule_active', 'require_source_health_ok', 'no_live_capital']},
                {'dataset': 'tw_broker_top', 'market': 'TW', 'cadence': 'daily', 'source_class': 'live_pull',
                 'connector_candidates': ['tw-finmind-broker-daily-report'],
                 'policy_gates': ['require_connector_approved', 'require_schedule_active', 'require_source_health_ok', 'no_live_capital']}],
            'metadata': {'persona_harness': {'active_version': 1, 'versions': [version.model_dump(mode='json')]}}}
    seen = []
    original_urlopen = urllib.request.urlopen
    def capability_http(req, timeout):
        parsed = urllib.parse.urlsplit(req.full_url)
        if parsed.netloc != 'persona-owner':
            return original_urlopen(req, timeout=timeout)
        assert req.get_header('X-tenant-id') == TENANT
        if parsed.path.endswith('/strategy-pool'):
            return closing(BytesIO(json.dumps({'pool_version': 1, 'members': []}).encode()))
        if not parsed.path.endswith('/action-capability'):
            raise urllib.error.HTTPError(req.full_url, 404, 'not supplied by this owner fixture', {}, None)
        pid = parsed.path.split('/')[3]
        q = urllib.parse.parse_qs(parsed.query)
        seen.append((pid, q.get('required_data', [])))
        snapshot = {'persona_id': pid, 'capabilities': ['persona_opinion'],
            'allowed_capabilities': ['persona_opinion'], 'effective_tools': [], 'effective_workflows': [],
            'metadata': {'canonical_write_authority': 'persona_service', 'scope': 'paper_advisory',
                         'accessible_data': ['tw_price_daily', 'tw_broker_top'] if feed_access else []}}
        receipt = persona_action_policy(personas[pid], snapshot, run_purpose=q['run_purpose'][0],
                                       requirements={'required_data': q.get('required_data', [])})
        return closing(BytesIO(json.dumps(receipt).encode()))
    monkeypatch.setenv('PANTHEON_PERSONA_API_URL', 'http://persona-owner')
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(urllib.request, 'urlopen', capability_http)
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    monkeypatch.setattr(meetings_mod, 'build_participant_pre_read', lambda **kwargs: [])
    calls = []
    class Provider:
        def obtain(self, *, tenant_id, request, participant_scope):
            ctx = request['meeting']
            calls.append(copy.deepcopy(request))
            cid = request['case_file']['groups']['facts']['items'][0]['item_id']
            event = {'claims': [{'claim': 'Use supplied evidence', 'evidence_refs': [cid]}], 'summary_evidence_refs': [cid]}
            if ctx['round'] == 'synthesis':
                actions = []
                for index, pid in enumerate(pids):
                    note = {**_adopted_action(cid, f'note-{index}'), 'assignee': pid}
                    if index == 1:
                        note['required_data'] = []  # distinct from omission; retained in the owner origin
                    actions.extend([note, {**_adopted_action(cid, f'feed-{index}'), 'assignee': pid,
                        'required_data': [' tw_price_daily ', 'tw_broker_top'], 'deliverable': 'Compare licensed market feeds'}])
                # Only an explicitly human-only external document goes to the existing operator inbox.
                actions.append({**_adopted_action(cid, 'signed-statement'), 'assignee': 'operator',
                    'assignee_kind': 'human', 'human_requirement': 'Only the operator can obtain the broker-signed statement',
                    'required_data': ['broker_signed_statement']})
                # Raw model whitespace is normalized by adoption; schema accepts valid bounded IDs.
                event['synthesis'] = {'summary': 'Adopt specific feasible work', 'outcome': 'completed_no_proposal',
                                      'proposals': [], 'actions': actions}
            else:
                event.update(stance='approve', confidence=.8, citations=[cid], accepted=[], disputed=[], changed=False, proposals=[])
            jsonschema.validate(event, _meeting_event_content_schema(ctx))
            return SimpleNamespace(event_content=event, summary='Use supplied evidence', evidence=[], confidence=.8, recommendation='approve')
    store = ConsultationStore(str(tmp_path / 'data-meetings'))
    meeting = meetings_mod.convene_persona_meeting(store=store, workflow_state=None, tenant_id=TENANT,
        persona_directory=personas, payload={'meeting_type': 'MT-1', 'topic': 'Evaluate actual deliverable data needs',
            'convened_by': {'kind': 'persona', 'id': pids[0]}, 'participants': list(pids),
            'subject_ref': 'persona:' + pids[0]}, idempotency_key='data-aware')[0]
    owner = action_owner_contract
    bodies, lost_bodies = [], []
    def lost_receipt_once(method, url, headers, body):
        status, reply = owner.send(method, url, headers, body)
        if method == 'POST':
            bodies.append(copy.deepcopy(body))
            if body['meeting_action'].get('required_data') and not lost_bodies:
                lost_bodies.append(copy.deepcopy(body))
                return 503, {}  # data-aware owner origin committed before the reply was lost
        return status, reply
    with output_routing_context(transport=lost_receipt_once, store_path=tmp_path / 'data-dispatch.json'):
        from services.consultation.meeting_outputs import MeetingOutputRoutingError
        with pytest.raises(MeetingOutputRoutingError, match='frozen decision retained'):
            meetings_mod.execute_persona_meeting(store=store, meeting_id=meeting['meeting_id'], tenant_id=TENANT, provider=Provider())
        requests_at_freeze = (len(calls), len(seen))
        result = meetings_mod.execute_persona_meeting(store=store, meeting_id=meeting['meeting_id'], tenant_id=TENANT, provider=Provider())
        assert (len(calls), len(seen)) == requests_at_freeze
    assert result['status'] == 'closed' and len(result['rounds']) == 2
    assert result['synthesis']['proposals'] == []
    assert lost_bodies and bodies[-1] == lost_bodies[0]  # exact data-aware request on ambiguous retry
    assert len(owner.tickets) == (7 if feed_access else 4)
    for row in owner.tickets.values():
        origin = row['meeting_action']
        if origin['source_action_id'].startswith('feed-'):
            assert origin['required_data'] == ['tw_price_daily', 'tw_broker_top']
        elif origin['source_action_id'] == 'note-1':
            assert origin['required_data'] == []
        elif origin['source_action_id'].startswith('note-'):
            assert 'required_data' not in origin
        else:
            assert row['owner'] == 'operator' and row['description'].startswith('Only the operator')
        projection = action_snapshot(row)
        assert projection.get('required_data') == origin.get('required_data')
    for pid in pids:
        assert seen.count((pid, ['tw_price_daily', 'tw_broker_top'])) == 1
        assert seen.count((pid, [])) == 2  # pre-read and independent evidence-only adoption
    rejected = result['synthesis']['rejected_actions']
    assert len(rejected) == (0 if feed_access else 3)
    for row in rejected:
        assert row['required_data'] == ['tw_price_daily', 'tw_broker_top']
        assert row['capability_status'] == 'restricted_data'
        assert row['capability_reason'] == 'deliverable_data_not_accessible'


@pytest.mark.parametrize('datasets', ['tw_price_daily', None, [''], ['x'] * 9, ['x', ' x '], ['x' * 257], ['研' * 256, '究' * 256, '員' * 256]])
def test_adoption_invalid_data_never_calls_capability_owner(monkeypatch, datasets):
    def unexpected(*args):
        pytest.fail('invalid requirement must not reach capability owner')
    monkeypatch.setattr(meetings_mod, '_participant_action_capability', unexpected)
    meeting = {'tenant_id': TENANT, 'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}}
    actions, _, rejected = meetings_mod._validate_adopted_actions(
        {'actions': [{**_adopted_action(), 'required_data': datasets}]}, meeting, {'facts:source'})
    assert not actions and rejected == [{'index': 0, 'reason': 'invalid_required_data'}]


@pytest.mark.parametrize('bad_requirement', [None, ['other-feed']])
def test_data_aware_dispatch_does_not_freeze_changed_or_missing_requirement(tmp_path, monkeypatch, bad_requirement):
    from services.consultation.meeting_outputs import dispatch_meeting_actions
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    meeting = {'tenant_id': TENANT, 'meeting_id': 'data-receipt',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
        'synthesis': {'actions': [{**_adopted_action(), 'required_data': ['tw_price_daily']}]}}
    owner = _ActionResearchBoundary()
    requests = []
    def transport(method, url, headers, body):
        requests.append(copy.deepcopy(body))
        status, reply = owner(method, url, headers, body)
        if len(requests) == 1:
            if bad_requirement is None:
                reply['meeting_action'].pop('required_data')
            else:
                reply['meeting_action']['required_data'] = bad_requirement
        return status, reply
    ledger = tmp_path / 'data-receipt.json'
    first = dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)[0]
    assert first['state'] == 'dispatch_pending' and not first.get('ticket_id')
    assert first['dispatch_error'] == 'research_owner_missing_or_invalid_ticket_receipt'
    second = dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)[0]
    assert second['ticket_id'] == 'owner-issued-ticket-1' and second['dispatch_error'] is None
    dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)
    assert requests[0] == requests[1] and len(requests) == 2 and len(owner.tickets) == 1


@pytest.mark.parametrize('nested_summary', [None, '', '   ', 'Explicit nested chair conclusion'])
@pytest.mark.parametrize('decision', ['accept', 'return'])
def test_qualified_public_chair_summary_normal_http_close_keeps_original_open(
        stack, tmp_path, monkeypatch, nested_summary, decision):
    """W49 public envelope through real adapter, HTTP executor and saved detail."""
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    monkeypatch.setattr(meetings_mod, 'build_participant_pre_read', lambda **kwargs: [])
    owner = _ActionResearchBoundary()
    reason = ('The original diagnostic is open and unsubmitted. Keep work on that ticket; '
              'pool health is unavailable and baseline is no_approve/backtest_run_missing.')
    original = {
        'ticket_id': 'rt-original', 'tenant_id': TENANT, 'action_state': 'open', 'revision': 0,
        'evidence_refs': [], '_source': (TENANT, 'mtg-original', 'diagnostic'),
        'meeting_action': {'meeting_id': 'mtg-original', 'meeting_type': 'MT-2',
                           'subject_ref': 'pool:persona-alpha', 'source_action_id': 'diagnostic',
                           'acceptance_criterion': 'Reproduce baseline and pool health inputs'},
    }
    owner.tickets['rt-original'] = copy.deepcopy(original)
    synth = {'outcome': 'completed_no_proposal', 'proposals': [], 'actions': [],
             'no_action_reason': reason, 'action_reviews': [{
                 'action_id': 'rt-original', 'decision': decision, 'reason': 'Still unsubmitted',
                 'acceptance_criterion': original['meeting_action']['acceptance_criterion'],
                 'evidence_refs': []}]}
    if nested_summary is not None:
        synth['summary'] = nested_summary
    stack['double'].custom_synthesis = synth
    public_summary = ('Chair synthesis: hold parameters and request more research. '
                      'Pool health is unavailable; original diagnostic remains unsubmitted. '
                      'No proposal or new action is justified.')
    stack['double'].custom_public_summary = public_summary
    created = open_persona_meeting(
        base_url=stack['api_url'], token=SERVICE_TOKEN, tenant_id=TENANT,
        meeting_type='MT-2', topic='Review outstanding diagnostic',
        convened_by={'kind': 'persona', 'id': 'persona-alpha'}, subject_ref='pool:persona-alpha',
        participants=['persona-alpha', 'persona-risk-officer'],
        idempotency_key='qualified-summary', iso_week='2026-W49')
    with output_routing_context(transport=owner, store_path=tmp_path / 'chair-dispatch.json'):
        tick = _tick(stack)
        assert tick['completed'] == 1, tick
        saved = consultation_main.store.get_meeting(created['meeting_id'])
        detail = stack['client'].get_meeting(created['meeting_id'])
        assert _tick(stack)['completed'] == 0
    expected = nested_summary if nested_summary and nested_summary.strip() else public_summary
    assert saved['status'] == 'closed'
    assert saved['synthesis']['summary'] == expected
    assert saved['synthesis']['outcome'] == 'completed_no_proposal'
    assert saved['synthesis']['no_action_reason'] == reason
    assert not saved.get('synthesis_unreadable_reason')
    assert saved['synthesis']['proposals'] == saved['synthesis']['actions'] == saved['synthesis']['action_reviews'] == []
    assert saved['synthesis']['rejected_actions'] == [
        {'action_id': 'rt-original', 'reason': 'invalid_review_criterion_or_evidence',
         'detail': 'not_the_submitted_revision'}]
    assert len(saved['prior_actions']) == 1
    assert saved['prior_actions'][0]['action_id'] == 'rt-original'
    assert saved['prior_actions'][0]['state'] == 'open'
    assert saved['prior_actions'][0]['revision'] == 0
    assert saved['prior_actions'][0]['acceptance_criterion'] == original['meeting_action']['acceptance_criterion']
    assert all(c['meeting']['prior_actions'][0]['action_id'] == 'rt-original'
               for c in stack['double'].calls)
    assert detail['synthesis'] == saved['synthesis']
    reloaded = ConsultationStore(str(tmp_path / 'domain')).get_meeting(created['meeting_id'])
    assert reloaded['synthesis'] == saved['synthesis']
    assert len(stack['double'].calls) == saved['usage']['calls'] == 5
    assert owner.tickets == {'rt-original': original}
    assert not [r for r in owner.requests if r[0] != 'GET']
    assert not stack['output_calls']
    assert consultation_main.store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-2')['next_due_at']
    assert ConsultationServiceClient(base_url=stack['api_url'], token=SERVICE_TOKEN,
        tenant_id='tenant-other', service_actor=ACTOR).get_meeting(created['meeting_id']) is None


# --- CONSULT-MTG-DEAD-LETTER-ANY-ROUND-20261202: recorded hosted shape (mtg-4aa14e1dff8715bf) ---

def _later_round_fixture(rounds_status):
    meetings = []
    wf = []
    for mid, rnd, status, wf_status in rounds_status:
        meetings.append({
            "meeting_id": mid, "meeting_type": "MT-2", "topic": "W49 optimisation review",
            "status": status, "round": rnd, "outcome": None, "tenant_id": "t1",
            "created_at": "2026-11-30T10:00:00Z", "participants": [],
        })
        if wf_status:
            wf.append({
                "tenant_id": "t1", "request_id": mid, "status": wf_status, "attempt_count": 3,
                "blocked_count": 3, "last_error": "persona agent answer is not valid JSON",
                "updated_at": 1764497829.0,
            })
    return _FakeMeetingStore(meetings), _FakeWorkflowState(wf)


def test_dead_letter_at_round_1_and_2_is_execution_failed():
    st, wf = _later_round_fixture([
        ("mtg-4aa14e1dff8715bf", 1, "in_round", "dead_letter"),
        ("mtg-r2", 2, "in_round", "dead_letter"),
        ("mtg-7087ea03a30a391a", 0, "convened", "dead_letter"),
    ])
    up = meetings_mod.list_meetings_view(st, tenant_id="t1", status="upcoming", workflow_state=wf)
    assert up["items"] == []
    assert up["summary"]["dead_letter_count"] == 3
    inc = meetings_mod.list_meetings_view(
        st, tenant_id="t1", status="upcoming", workflow_state=wf, include_failed=True
    )
    by_id = {i["meeting_id"]: i for i in inc["items"]}
    row = by_id["mtg-4aa14e1dff8715bf"]
    assert row["effective_status"] == "execution_failed"
    assert row["status"] == "in_round" and row["round"] == 1
    es = row["execution_state"]
    assert es["status"] == "dead_letter" and es["attempt_count"] == 3 and es["max_attempts"] == 3
    assert by_id["mtg-r2"]["effective_status"] == "execution_failed"
    assert st.get_meeting("mtg-4aa14e1dff8715bf")["status"] == "in_round"  # never rewritten


def test_redriven_or_closed_round_1_meeting_keeps_stored_status():
    st, wf = _later_round_fixture([
        ("m-pending", 1, "in_round", "pending"),
        ("m-leased", 1, "in_round", "leased"),
        ("m-done", 1, "in_round", "completed"),
        ("m-closed", 1, "closed", "dead_letter"),
        ("m-refused", 1, "refused", "dead_letter"),
    ])
    d = lambda mid: meetings_mod.get_meeting_detail_view(st, tenant_id="t1", meeting_id=mid, workflow_state=wf)
    for mid in ("m-pending", "m-leased", "m-done"):
        assert d(mid)["effective_status"] == "in_round"
    assert d("m-closed")["effective_status"] == "closed"
    assert d("m-refused")["effective_status"] == "refused"


# --- CONSULT-MTG-DEAD-LETTER-FILTER-COUNT-20261204: scoped dead_letter_count ---

def _scoped_dead_letter_fixture(*, extra_active: list[dict[str, Any]] | None = None):
    """Recorded hosted shape from 288917a1-scoped-owner-status-rows.json with distinct personas."""
    meetings: list[dict[str, Any]] = [
        {
            "meeting_id": "mtg-7087ea03a30a391a",
            "meeting_type": "MT-1",
            "topic": "Pool evolution review for persona-hengyue (2026-W47)",
            "status": "convened",
            "round": 0,
            "outcome": None,
            "tenant_id": "t1",
            "chair_persona_id": "persona-hengyue",
            "convened_by": {"id": "persona-convenor-mt1", "kind": "persona"},
            "participants": [
                {"persona_id": "persona-hengyue", "role": "chair"},
                {"persona_id": "persona-chengchuan", "role": "peer"},
                {"persona_id": "persona-risk-officer", "role": "risk"},
            ],
            "created_at": "2026-11-19T00:00:01Z",
        },
        {
            "meeting_id": "mtg-4aa14e1dff8715bf",
            "meeting_type": "MT-2",
            "topic": "Optimisation review for persona-qinghe: lessons:4",
            "status": "in_round",
            "round": 1,
            "outcome": None,
            "tenant_id": "t1",
            "chair_persona_id": "persona-qinghe",
            "convened_by": {"id": "persona-convenor-mt2", "kind": "persona"},
            "participants": [
                {"persona_id": "persona-qinghe", "role": "chair"},
                {"persona_id": "persona-risk-officer", "role": "risk"},
            ],
            "created_at": "2026-11-30T10:00:00Z",
        },
        {
            "meeting_id": "mtg-ce73f5966e7f23be",
            "meeting_type": "MT-1",
            "topic": "Pool evolution review for persona-chengchuan (2026-W48)",
            "status": "closed",
            "round": 2,
            "outcome": "proposals_issued",
            "tenant_id": "t1",
            "chair_persona_id": "persona-chengchuan",
            "convened_by": {"id": "persona-chengchuan", "kind": "persona"},
            "participants": [{"persona_id": "persona-chengchuan", "role": "chair"}],
            "created_at": "2026-11-24T09:00:00Z",
            "closed_at": "2026-11-24T09:10:00Z",
        },
        {
            "meeting_id": "mtg-b6daec0bc86b1651",
            "meeting_type": "MT-2",
            "topic": "Optimisation review for persona-qinghe: lessons:4",
            "status": "closed",
            "round": 2,
            "outcome": "completed_no_proposal",
            "tenant_id": "t1",
            "chair_persona_id": "persona-qinghe",
            "convened_by": {"id": "pantheon-dev-admin-test", "kind": "operator"},
            "participants": [{"persona_id": "persona-qinghe", "role": "chair"}],
            "created_at": "2026-12-01T08:00:00Z",
            "closed_at": "2026-12-01T08:10:00Z",
        },
        {
            "meeting_id": "mtg-redriven-mt2",
            "meeting_type": "MT-2",
            "topic": "Optimisation review for persona-qinghe: lessons:2",
            "status": "in_round",
            "round": 1,
            "outcome": None,
            "tenant_id": "t1",
            "chair_persona_id": "persona-qinghe",
            "convened_by": {"id": "persona-qinghe", "kind": "persona"},
            "participants": [{"persona_id": "persona-qinghe", "role": "chair"}],
            "created_at": "2026-12-02T01:00:00Z",
        },
        {
            "meeting_id": "mtg-active-mt1",
            "meeting_type": "MT-1",
            "topic": "Pool evolution review for persona-hengyue (2026-W49)",
            "status": "convened",
            "round": 0,
            "outcome": None,
            "tenant_id": "t1",
            "chair_persona_id": "persona-hengyue",
            "convened_by": {"id": "persona-hengyue", "kind": "persona"},
            "participants": [{"persona_id": "persona-hengyue", "role": "chair"}],
            "created_at": "2026-12-02T02:00:00Z",
        },
        {
            "meeting_id": "mtg-other-tenant-dl",
            "meeting_type": "MT-2",
            "topic": "Other tenant dead letter",
            "status": "in_round",
            "round": 1,
            "outcome": None,
            "tenant_id": "other-tenant",
            "chair_persona_id": "persona-qinghe",
            "convened_by": {"id": "persona-qinghe", "kind": "persona"},
            "participants": [{"persona_id": "persona-qinghe", "role": "chair"}],
            "created_at": "2026-12-02T03:00:00Z",
        },
    ]
    if extra_active:
        meetings.extend(extra_active)

    wf = [
        {
            "tenant_id": "t1",
            "request_id": "mtg-7087ea03a30a391a",
            "status": "dead_letter",
            "attempt_count": 3,
            "blocked_count": 3,
            "last_error": "provider timeout",
            "updated_at": 1763510400.0,
        },
        {
            "tenant_id": "t1",
            "request_id": "mtg-4aa14e1dff8715bf",
            "status": "dead_letter",
            "attempt_count": 3,
            "blocked_count": 3,
            "last_error": "persona agent answer is not valid JSON",
            "updated_at": 1764497829.0,
        },
        {
            "tenant_id": "t1",
            "request_id": "mtg-ce73f5966e7f23be",
            "status": "dead_letter",
            "attempt_count": 3,
            "blocked_count": 3,
            "last_error": "post-close stale workflow row",
            "updated_at": 1764000000.0,
        },
        {
            "tenant_id": "t1",
            "request_id": "mtg-b6daec0bc86b1651",
            "status": "completed",
            "attempt_count": 1,
            "blocked_count": 0,
            "last_error": None,
            "updated_at": 1764576600.0,
        },
        {
            "tenant_id": "t1",
            "request_id": "mtg-redriven-mt2",
            "status": "pending",
            "attempt_count": 1,
            "blocked_count": 0,
            "last_error": None,
            "updated_at": 1764637200.0,
        },
        {
            "tenant_id": "t1",
            "request_id": "mtg-active-mt1",
            "status": "leased",
            "attempt_count": 1,
            "blocked_count": 0,
            "last_error": None,
            "updated_at": 1764640800.0,
        },
        {
            "tenant_id": "other-tenant",
            "request_id": "mtg-other-tenant-dl",
            "status": "dead_letter",
            "attempt_count": 3,
            "blocked_count": 3,
            "last_error": "other tenant error",
            "updated_at": 1764644400.0,
        },
    ]
    return _FakeMeetingStore(meetings), _FakeWorkflowState(wf)


def test_dead_letter_count_respects_type_alias_and_persona_filters():
    st, wf = _scoped_dead_letter_fixture()
    before_snapshot = copy.deepcopy(st.list_meetings())

    def _assert_upcoming_pair(
        *,
        status: str = "upcoming",
        meeting_type: str | None = None,
        persona_id: str | None = None,
        expected_excluded: int,
        expected_hidden_ids: set[str],
        expected_omitted_ids: set[str],
    ) -> None:
        calls_before = wf.list_calls
        hidden = meetings_mod.list_meetings_view(
            st,
            tenant_id="t1",
            status=status,
            meeting_type=meeting_type,
            persona_id=persona_id,
            workflow_state=wf,
            include_failed=False,
        )
        assert wf.list_calls == calls_before + 1
        shown = meetings_mod.list_meetings_view(
            st,
            tenant_id="t1",
            status=status,
            meeting_type=meeting_type,
            persona_id=persona_id,
            workflow_state=wf,
            include_failed=True,
        )
        assert wf.list_calls == calls_before + 2
        hidden_ids = {i["meeting_id"] for i in hidden["items"]}
        shown_ids = {i["meeting_id"] for i in shown["items"]}
        omitted_ids = shown_ids - hidden_ids
        assert hidden_ids == expected_hidden_ids
        assert omitted_ids == expected_omitted_ids
        assert hidden["summary"]["dead_letter_count"] == expected_excluded == len(omitted_ids)
        assert shown["summary"]["dead_letter_count"] == 0
        for row in shown["items"]:
            if row["meeting_id"] in omitted_ids:
                assert row["effective_status"] == "execution_failed"
                assert row["execution_state"]["status"] == "dead_letter"

    # Unfiltered upcoming / open: excludes both active dead letters (MT-1 round 0 + MT-2 round 1).
    # Closed MT-1 with raw dead_letter, redriven MT-2, and other-tenant dead_letter are never counted.
    for st_name in ("upcoming", "open"):
        _assert_upcoming_pair(
            status=st_name,
            expected_excluded=2,
            expected_hidden_ids={"mtg-redriven-mt2", "mtg-active-mt1"},
            expected_omitted_ids={"mtg-4aa14e1dff8715bf", "mtg-7087ea03a30a391a"},
        )

    # Type filter (exact code + catalogue aliases): MT-2 -> 1, MT-1 -> 1, MT-6 -> 0.
    for mt2_alias in ("MT-2", "mt-2", "optimisation_review", "optimization_review"):
        _assert_upcoming_pair(
            meeting_type=mt2_alias,
            expected_excluded=1,
            expected_hidden_ids={"mtg-redriven-mt2"},
            expected_omitted_ids={"mtg-4aa14e1dff8715bf"},
        )
    for mt1_alias in ("MT-1", "pool_evolution_review"):
        _assert_upcoming_pair(
            meeting_type=mt1_alias,
            expected_excluded=1,
            expected_hidden_ids={"mtg-active-mt1"},
            expected_omitted_ids={"mtg-7087ea03a30a391a"},
        )
    _assert_upcoming_pair(
        meeting_type="MT-6",
        expected_excluded=0,
        expected_hidden_ids=set(),
        expected_omitted_ids=set(),
    )

    # Named persona via chair, convenor, participant, shared participant, and non-matching persona.
    _assert_upcoming_pair(
        persona_id="persona-qinghe",
        expected_excluded=1,
        expected_hidden_ids={"mtg-redriven-mt2"},
        expected_omitted_ids={"mtg-4aa14e1dff8715bf"},
    )
    _assert_upcoming_pair(
        persona_id="persona-convenor-mt1",
        expected_excluded=1,
        expected_hidden_ids=set(),
        expected_omitted_ids={"mtg-7087ea03a30a391a"},
    )
    _assert_upcoming_pair(
        persona_id="persona-convenor-mt2",
        expected_excluded=1,
        expected_hidden_ids=set(),
        expected_omitted_ids={"mtg-4aa14e1dff8715bf"},
    )
    _assert_upcoming_pair(
        persona_id="persona-chengchuan",
        expected_excluded=1,
        expected_hidden_ids=set(),
        expected_omitted_ids={"mtg-7087ea03a30a391a"},
    )
    _assert_upcoming_pair(
        persona_id="persona-risk-officer",
        expected_excluded=2,
        expected_hidden_ids=set(),
        expected_omitted_ids={"mtg-4aa14e1dff8715bf", "mtg-7087ea03a30a391a"},
    )
    _assert_upcoming_pair(
        persona_id="persona-unrelated",
        expected_excluded=0,
        expected_hidden_ids=set(),
        expected_omitted_ids=set(),
    )

    # Combined type + persona filters.
    _assert_upcoming_pair(
        meeting_type="MT-2",
        persona_id="persona-qinghe",
        expected_excluded=1,
        expected_hidden_ids={"mtg-redriven-mt2"},
        expected_omitted_ids={"mtg-4aa14e1dff8715bf"},
    )
    _assert_upcoming_pair(
        meeting_type="MT-2",
        persona_id="persona-hengyue",
        expected_excluded=0,
        expected_hidden_ids=set(),
        expected_omitted_ids=set(),
    )
    _assert_upcoming_pair(
        meeting_type="MT-1",
        persona_id="persona-qinghe",
        expected_excluded=0,
        expected_hidden_ids=set(),
        expected_omitted_ids=set(),
    )
    _assert_upcoming_pair(
        meeting_type="MT-1",
        persona_id="persona-chengchuan",
        expected_excluded=1,
        expected_hidden_ids=set(),
        expected_omitted_ids={"mtg-7087ea03a30a391a"},
    )
    _assert_upcoming_pair(
        meeting_type="MT-2",
        persona_id="persona-risk-officer",
        expected_excluded=1,
        expected_hidden_ids=set(),
        expected_omitted_ids={"mtg-4aa14e1dff8715bf"},
    )

    # Closed / completed / history: owner hides none, retains raw dead_letter on completed MT-1.
    for hist_status in ("closed", "completed", "history"):
        hist = meetings_mod.list_meetings_view(
            st, tenant_id="t1", status=hist_status, workflow_state=wf
        )
        assert hist["summary"]["dead_letter_count"] == 0
        by_id = {i["meeting_id"]: i for i in hist["items"]}
        assert set(by_id) == {"mtg-ce73f5966e7f23be", "mtg-b6daec0bc86b1651"}
        closed_dl = by_id["mtg-ce73f5966e7f23be"]
        assert closed_dl["status"] == "closed"
        assert closed_dl["effective_status"] == "closed"
        assert closed_dl["execution_state"]["status"] == "dead_letter"
        assert closed_dl["execution_state"]["last_error"] == "post-close stale workflow row"

    # All-status (status=None): returns full scoped records and reports 0 excluded.
    all_rows = meetings_mod.list_meetings_view(st, tenant_id="t1", workflow_state=wf)
    assert all_rows["summary"]["dead_letter_count"] == 0
    all_by_id = {i["meeting_id"]: i for i in all_rows["items"]}
    assert set(all_by_id) == {
        "mtg-7087ea03a30a391a",
        "mtg-4aa14e1dff8715bf",
        "mtg-ce73f5966e7f23be",
        "mtg-b6daec0bc86b1651",
        "mtg-redriven-mt2",
        "mtg-active-mt1",
    }
    assert all_by_id["mtg-4aa14e1dff8715bf"]["effective_status"] == "execution_failed"
    assert all_by_id["mtg-7087ea03a30a391a"]["effective_status"] == "execution_failed"
    assert all_by_id["mtg-ce73f5966e7f23be"]["effective_status"] == "closed"
    assert all_by_id["mtg-ce73f5966e7f23be"]["execution_state"]["status"] == "dead_letter"

    all_mt2 = meetings_mod.list_meetings_view(
        st, tenant_id="t1", meeting_type="MT-2", workflow_state=wf
    )
    assert all_mt2["summary"]["dead_letter_count"] == 0
    assert {i["meeting_id"] for i in all_mt2["items"]} == {
        "mtg-4aa14e1dff8715bf",
        "mtg-b6daec0bc86b1651",
        "mtg-redriven-mt2",
    }

    # Projection-only: stored records were never mutated.
    assert st.list_meetings() == before_snapshot


def test_dead_letter_count_paginated_request_counts_full_filtered_set():
    extra = [
        {
            "meeting_id": "mtg-active-mt2-b",
            "meeting_type": "MT-2",
            "topic": "Optimisation review for persona-qinghe: lessons:3",
            "status": "convened",
            "round": 0,
            "outcome": None,
            "tenant_id": "t1",
            "chair_persona_id": "persona-qinghe",
            "convened_by": {"id": "persona-qinghe", "kind": "persona"},
            "participants": [{"persona_id": "persona-qinghe", "role": "chair"}],
            "created_at": "2026-12-02T04:00:00Z",
        },
        {
            "meeting_id": "mtg-active-mt1-b",
            "meeting_type": "MT-1",
            "topic": "Pool evolution review for persona-hengyue (2026-W50)",
            "status": "triggered",
            "round": 0,
            "outcome": None,
            "tenant_id": "t1",
            "chair_persona_id": "persona-hengyue",
            "convened_by": {"id": "persona-hengyue", "kind": "persona"},
            "participants": [{"persona_id": "persona-hengyue", "role": "chair"}],
            "created_at": "2026-12-02T05:00:00Z",
        },
    ]
    st, wf = _scoped_dead_letter_fixture(extra_active=extra)

    def _walk_pages(*, meeting_type=None, persona_id=None, include_failed=False, limit=1):
        items = []
        counts = []
        cursor = None
        while True:
            calls_before = wf.list_calls
            page = meetings_mod.list_meetings_view(
                st,
                tenant_id="t1",
                status="upcoming",
                meeting_type=meeting_type,
                persona_id=persona_id,
                cursor=cursor,
                limit=limit,
                workflow_state=wf,
                include_failed=include_failed,
            )
            assert wf.list_calls == calls_before + 1
            items.extend(page["items"])
            counts.append(page["summary"]["dead_letter_count"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        return items, counts

    for mtype, pid, expected_count in (
        (None, None, 2),
        ("MT-2", None, 1),
        ("MT-1", "persona-hengyue", 1),
        ("MT-6", None, 0),
    ):
        hidden_items, hidden_counts = _walk_pages(
            meeting_type=mtype, persona_id=pid, include_failed=False, limit=1
        )
        shown_items, shown_counts = _walk_pages(
            meeting_type=mtype, persona_id=pid, include_failed=True, limit=1
        )
        assert all(c == expected_count for c in hidden_counts)
        assert all(c == 0 for c in shown_counts)
        assert len(shown_items) - len(hidden_items) == expected_count
        # Sort order (created_at, meeting_id) preserved across pages.
        keys = [(i["created_at"], i["meeting_id"]) for i in hidden_items]
        assert keys == sorted(keys)

    # Meeting-id cursor pagination preserves the same scoped count.
    after_first = meetings_mod.list_meetings_view(
        st,
        tenant_id="t1",
        status="upcoming",
        meeting_type="MT-2",
        cursor="mtg-redriven-mt2",
        limit=1,
        workflow_state=wf,
    )
    assert [i["meeting_id"] for i in after_first["items"]] == ["mtg-active-mt2-b"]
    assert after_first["summary"]["dead_letter_count"] == 1


def test_bff_meetings_list_preserves_scoped_dead_letter_count_and_include_failed():
    from fastapi.testclient import TestClient
    from services.control_plane.bff.meetings.router import create_meetings_router

    st, wf = _scoped_dead_letter_fixture()

    class _InProcessMeetingsOwnerClient:
        def __init__(self, tenant_id: str, actor_id: str) -> None:
            self.tenant_id = tenant_id
            self.actor_id = actor_id

        def list_meetings(
            self,
            *,
            status=None,
            meeting_type=None,
            persona_id=None,
            cursor=None,
            limit=50,
            include_failed=False,
        ):
            return meetings_mod.list_meetings_view(
                st,
                tenant_id=self.tenant_id,
                status=status,
                meeting_type=meeting_type,
                persona_id=persona_id,
                cursor=cursor,
                limit=limit,
                workflow_state=wf,
                include_failed=include_failed,
            )

        def list_gate_panels(self):
            return []

    app = FastAPI()
    app.include_router(
        create_meetings_router(
            extract_identity=lambda _req: SimpleNamespace(
                tenant_id="t1",
                operator_id="op-1",
                user_id="op-1",
                roles=("operator",),
            ),
            require_read_role=lambda _id: None,
            require_operator_role=lambda _id: None,
            client_factory=_InProcessMeetingsOwnerClient,
        )
    )
    client = TestClient(app)

    for base_path in ("/bff/meetings", "/bff/management/meetings"):
        for query, expected_excluded, expected_omitted in (
            ("status=upcoming", 2, {"mtg-4aa14e1dff8715bf", "mtg-7087ea03a30a391a"}),
            ("status=upcoming&type=MT-2", 1, {"mtg-4aa14e1dff8715bf"}),
            ("status=upcoming&type=MT-6", 0, set()),
            ("status=upcoming&persona_id=persona-qinghe", 1, {"mtg-4aa14e1dff8715bf"}),
            ("status=upcoming&type=MT-2&persona_id=persona-hengyue", 0, set()),
        ):
            r_hidden = client.get(f"{base_path}?{query}")
            r_shown = client.get(f"{base_path}?{query}&include_failed=true")
            assert r_hidden.status_code == 200 and r_shown.status_code == 200
            b_hidden = r_hidden.json()
            b_shown = r_shown.json()
            hidden_ids = {i["meeting_id"] for i in b_hidden["items"]}
            shown_ids = {i["meeting_id"] for i in b_shown["items"]}
            assert shown_ids - hidden_ids == expected_omitted
            assert b_hidden["data"]["summary"]["dead_letter_count"] == expected_excluded
            assert b_shown["data"]["summary"]["dead_letter_count"] == 0
            # open_count continues to exclude execution_failed rows even when include_failed=true.
            assert b_shown["data"]["summary"]["open_count"] == b_hidden["data"]["summary"]["open_count"]

    # All-status through BFF keeps raw execution_state on closed MT-1 and reports 0 excluded.
    r_all = client.get("/bff/management/meetings?type=MT-1")
    assert r_all.status_code == 200
    body_all = r_all.json()
    assert body_all["data"]["summary"]["dead_letter_count"] == 0
    by_id = {i["meeting_id"]: i for i in body_all["items"]}
    assert by_id["mtg-ce73f5966e7f23be"]["effective_status"] == "closed"
    assert by_id["mtg-ce73f5966e7f23be"]["execution_state"]["status"] == "dead_letter"
    assert by_id["mtg-7087ea03a30a391a"]["effective_status"] == "execution_failed"


def test_compose_meeting_case_file_recognises_case_file_item_ids_pool_shift_and_refuse_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.knowledge import case_file as cf

    pid = "persona-2448c7053e33ea48da47"
    pool_member = "artifact-persona-paper-06d4775a9b6a8f63b311"
    other_member = "artifact-persona-paper-039ad01f8bcd2b4aa466"
    reg_reads: list[str] = []

    def _owner_double(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path.startswith("/api/registry/entries/"):
            aid = path.rsplit("/", 1)[-1]
            reg_reads.append(aid)
            if aid in {pool_member, other_member}:
                return {
                    "registry_id": aid,
                    "artifact_type": "execution_bundle",
                    "strategy_id": f"strategy-{aid}",
                    "version": "1.0.0",
                    "artifact_state": "approved",
                    "approved_scope": "paper",
                }
            raise cf.OwnerUnavailable(f"http_404:Registry entry not found: {aid}")
        if path == f"/api/personas/{pid}/strategy-pool":
            return {
                "pool_version": 12,
                "members": [{"artifact_ref": pool_member, "stage": "active", "risk_weight": 1.0}],
            }
        if path == f"/api/personas/{pid}/strategy-pool/versions":
            return {"versions": [], "refusals": []}
        return {}

    monkeypatch.setattr(cf, "http_json", _owner_double)
    owners = cf.Owners(
        registry=cf.OwnerEndpoint("http://registry"),
        pool=cf.OwnerEndpoint("http://persona"),
    )

    cited_refs = [
        f"facts:strategy_pool:{pid}@11",  # older pool version while current is @12
        f"facts:registry_entry:{pool_member}",
        f"facts:registry_entry:{other_member}",  # non-pool approved entry resolved via bounded owner read
        "meeting_action:rt-action-ac71eba28b4007b1941a4c4adceab910",
        "mem-886f4bff7c8ea0257c1c",
        "pmem-4ff56598-64ee-5ef4-91af-356b70f5d189",
        "harness-patch:hp-42",
    ]
    case_file, items, _ = meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-case-id-resolve",
        meeting_code="MT-2",
        topic=f"Optimisation review for {pid}: lessons:4",
        subject_ref=f"persona:{pid}",
        evidence_refs=cited_refs,
        attribution_record_id=None,
        attribution_record=None,
        supplied_case_file=None,
        tenant_id=TENANT,
        owners=owners,
        refuse_unresolved_refs=True,
    )
    by_id = {it["item_id"]: it for it in items}
    assert f"facts:strategy_pool:{pid}@12" in by_id
    assert f"facts:strategy_pool:{pid}@11" in by_id[f"facts:strategy_pool:{pid}@12"]["cited_refs"]
    assert f"facts:registry_entry:{pool_member}" in by_id
    assert f"facts:registry_entry:{other_member}" in by_id
    assert by_id[f"facts:registry_entry:{other_member}"].get("status") != "unavailable"
    assert reg_reads == [pool_member, other_member]
    assert all(not (it.get("kind") == "registry_entry" and it.get("status") == "unavailable") for it in items)

    collected = meetings_mod._collect_meeting_evidence_refs({"case_file_items": items, "case_file": case_file})
    for ref in cited_refs:
        assert ref in collected

    # With refuse_unresolved_refs=True, an unknown bare ref raises 422 naming each ref
    with pytest.raises(meetings_mod.MeetingRefusedError) as exc_info:
        meetings_mod.compose_meeting_case_file(
            meeting_id="mtg-case-id-refuse",
            meeting_code="MT-2",
            topic=f"Optimisation review for {pid}: lessons:4",
            subject_ref=f"persona:{pid}",
            evidence_refs=["not-a-registry-id", f"facts:registry_entry:facts:strategy_pool:{pid}@11"],
            attribution_record_id=None,
            attribution_record=None,
            supplied_case_file=None,
            tenant_id=TENANT,
            owners=owners,
            refuse_unresolved_refs=True,
        )
    assert exc_info.value.status_code == 422
    assert "not-a-registry-id" in exc_info.value.reason
    assert f"facts:registry_entry:facts:strategy_pool:{pid}@11" in exc_info.value.reason


# --- WP2.3 chair evidence delivered while rounds run (CONSULT-CHAIR-EVIDENCE-DURING-ROUNDS-20261203) ---

_CHAIR_LATE_ITEM = {"item_id": "facts:research:during-round-two", "excerpt": "New research supplied by the chair."}


def _open_chair_timing_meeting(stack: dict[str, Any], *, new_evidence: list[dict[str, Any]]) -> str:
    created = stack["client"].open_persona_meeting(
        meeting_type="MT-1",
        topic="Compare the timing of chair research delivery",
        convened_by={"kind": "persona", "id": "persona-alpha"},
        participants=[
            {"persona_id": "persona-alpha", "role": "chair"},
            {"persona_id": "persona-beta", "role": "trading_peer"},
            {"persona_id": "persona-risk-officer", "role": "risk_reviewer"},
        ],
        evidence_refs=["facts:mt1:base"],
        new_evidence=new_evidence,
        iso_week="2026-W48",
    )
    return created["meeting_id"]


def _post_chair_evidence(stack: dict[str, Any], mid: str, items: list[dict[str, Any]]) -> Any:
    return stack["client"]._request_json(
        "POST", f"/api/consult/meetings/{mid}/evidence",
        {"chair_persona_id": "persona-alpha", "evidence_items": items})


def test_chair_evidence_during_round_two_reaches_round_three(stack, monkeypatch):
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    double = stack["double"]
    invoke = double.invoke
    posted: list[bool] = []
    round3_prompts: list[str] = []

    def observe(prompt, **kwargs):
        request = json.loads(prompt.split("Consultation envelope JSON: ", 1)[1].splitlines()[0])["request"]
        ctx = request.get("meeting") or (request.get("metadata") or {}).get("meeting") or {}
        if ctx.get("round") == 2 and not posted:
            _post_chair_evidence(stack, mid, [_CHAIR_LATE_ITEM])
            # replay of the same identity must not duplicate
            _post_chair_evidence(stack, mid, [_CHAIR_LATE_ITEM])
            posted.append(True)
        if ctx.get("round") == 3:
            round3_prompts.append(prompt)
        return invoke(prompt, **kwargs)

    monkeypatch.setattr(double, "invoke", observe)
    _tick(stack)
    record = consultation_main.store.get_meeting(mid)
    assert posted == [True]
    assert record["status"] == "closed"
    assert [r["round"] for r in record["rounds"]] == [1, 2, 3]
    assert [i["item_id"] for i in record["new_evidence"]] == [_CHAIR_LATE_ITEM["item_id"]]
    assert sum(1 for i in record["case_file_items"] if i["item_id"] == _CHAIR_LATE_ITEM["item_id"]) == 1
    assert record["new_evidence"][0]["recorded_by"] == "persona-alpha"
    assert record["new_evidence"][0]["received_after_round"] == 1
    assert round3_prompts and all(_CHAIR_LATE_ITEM["item_id"] in p for p in round3_prompts)


def test_chair_evidence_after_close_is_refused_and_record_preserved(stack):
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    _tick(stack)
    before = consultation_main.store.get_meeting(mid)
    assert before["status"] == "closed" and [r["round"] for r in before["rounds"]] == [1, 2]
    with pytest.raises(ConsultationClientError) as exc:
        _post_chair_evidence(stack, mid, [_CHAIR_LATE_ITEM])
    assert exc.value.status_code == 409
    assert str(exc.value) == "meeting_closed_evidence_not_usable"
    assert consultation_main.store.get_meeting(mid) == before


def test_chair_evidence_identity_conflict_and_non_chair(stack):
    mid = _open_chair_timing_meeting(stack, new_evidence=[_CHAIR_LATE_ITEM])
    _post_chair_evidence(stack, mid, [_CHAIR_LATE_ITEM])  # replay: no-op
    assert len(consultation_main.store.get_meeting(mid)["new_evidence"]) == 1
    with pytest.raises(ConsultationClientError) as exc:
        _post_chair_evidence(stack, mid, [{**_CHAIR_LATE_ITEM, "excerpt": "changed body"}])
    assert exc.value.status_code == 409
    with pytest.raises(ConsultationClientError) as exc:
        stack["client"]._request_json(
            "POST", f"/api/consult/meetings/{mid}/evidence",
            {"chair_persona_id": "persona-beta", "evidence_items": [_CHAIR_LATE_ITEM]})
    assert exc.value.status_code == 403
    assert consultation_main.store.get_meeting(mid)["new_evidence"][0]["excerpt"] == _CHAIR_LATE_ITEM["excerpt"]


def test_owner_sync_never_overwrites_acknowledged_chair_evidence():
    stored = {"new_evidence": [{"item_id": "e1", "excerpt": "owner"}], "case_file_items": [{"item_id": "c0"}]}
    stale = {"new_evidence": [{"item_id": "e1", "excerpt": "stale"}], "case_file_items": [{"item_id": "c0"}], "round": 2}
    merged = meetings_mod.merge_owner_chair_evidence(stored, stale)
    assert merged["new_evidence"] == [{"item_id": "e1", "excerpt": "owner"}]
    assert [i["item_id"] for i in merged["case_file_items"]] == ["c0", "e1"]
    assert meetings_mod.merge_owner_chair_evidence(None, {"x": 1}) == {"x": 1}


def test_chair_evidence_during_synthesis_is_refused_not_silently_acknowledged(stack, monkeypatch):
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    double = stack["double"]
    invoke = double.invoke
    calls: list[int] = []
    outcomes: list[Any] = []

    def observe(prompt, **kwargs):
        calls.append(1)
        if len(calls) == 7:  # 3 personas x rounds 1-2, then chair synthesis (round 3 was skipped)
            try:
                outcomes.append(_post_chair_evidence(stack, mid, [_CHAIR_LATE_ITEM]))
            except ConsultationClientError as exc:
                outcomes.append(exc)
        return invoke(prompt, **kwargs)

    monkeypatch.setattr(double, "invoke", observe)
    _tick(stack)
    record = consultation_main.store.get_meeting(mid)
    assert len(outcomes) == 1 and isinstance(outcomes[0], ConsultationClientError)
    assert outcomes[0].status_code == 409 and str(outcomes[0]) == "evidence_cutoff_passed"
    assert record["status"] == "closed" and [r["round"] for r in record["rounds"]] == [1, 2]
    assert not record.get("new_evidence")
    assert record["evidence_cutoff"]["item_ids"] == []


class _MemStore:
    def __init__(self, meeting):
        self.meeting = meeting

    def get_meeting(self, _mid):
        return self.meeting

    def put_meeting(self, meeting):
        self.meeting = meeting


def _evidence_meeting(**over):
    base = {"meeting_id": "m", "tenant_id": "t", "chair_persona_id": "chair", "round": 1, "rounds": [],
            "new_evidence": [], "case_file_items": [{"item_id": "orig", "excerpt": "original body", "source_owner": "research"}],
            "case_file": {"groups": {"evidence": {"status": "ok", "truncated": False, "unavailable": [],
                                                  "items": [{"item_id": "orig", "excerpt": "original body"}]}}}}
    base.update(over)
    return base


def _record(store, items):
    return meetings_mod.record_chair_new_evidence(
        store=store, tenant_id="t", meeting_id="m", chair_persona_id="chair", evidence_items=items)


def test_original_evidence_group_survives_chair_return_and_stale_sync():
    store = _MemStore(_evidence_meeting())
    _record(store, [{"item_id": "late", "excerpt": "late body"}])
    ids = [i["item_id"] for i in store.meeting["case_file"]["groups"]["evidence"]["items"]]
    assert ids == ["orig", "late"]
    stale = _evidence_meeting(round=2)
    merged = meetings_mod.merge_owner_chair_evidence(store.meeting, stale)
    assert [i["item_id"] for i in merged["case_file"]["groups"]["evidence"]["items"]] == ["orig", "late"]
    assert merged["case_file"]["groups"]["evidence"]["truncated"] is False
    assert [i["item_id"] for i in merged["case_file_items"]] == ["orig", "late"]


def test_chair_return_cannot_reuse_original_case_item_id_or_conflict_in_batch():
    store = _MemStore(_evidence_meeting())
    before = copy.deepcopy(store.meeting)
    with pytest.raises(meetings_mod.MeetingRefusedError) as exc:
        _record(store, [{"item_id": "orig", "excerpt": "replacement"}])
    assert exc.value.status_code == 409
    with pytest.raises(meetings_mod.MeetingRefusedError) as exc:
        _record(store, [{"item_id": "x", "excerpt": "a"}, {"item_id": "x", "excerpt": "b"}])
    assert exc.value.status_code == 409
    assert store.meeting == before


def test_stale_sync_cannot_drop_or_replace_stored_cutoff():
    stored = {"new_evidence": [], "evidence_cutoff": {"item_ids": ["a"], "frozen_at": "t0"}}
    merged = meetings_mod.merge_owner_chair_evidence(
        stored, {"evidence_cutoff": {"item_ids": [], "frozen_at": "t1"}})
    assert merged["evidence_cutoff"] == stored["evidence_cutoff"]


# --- Independent-review regressions: provenance, privacy, owner body, shared case, budget ---
import copy as _copy
import json as _json
from services.consultation.meetings import merge_owner_chair_evidence as _merge_owner_for_review

def test_review_return_preserves_source_context():
    store = _MemStore(_evidence_meeting())
    item = {'item_id': 'research:result:x', 'excerpt': 'authorized result',
            'source_owner': 'research', 'source_id': 'result-x',
            'ticket_id': 'ticket-x', 'origin_meeting_id': 'origin-m',
            'tenant_id': 't', 'relevance_scope': 'persona_and_committee'}
    _record(store, [item])
    recorded = store.meeting['new_evidence'][0]
    assert all(recorded.get(k) == v for k, v in item.items()), recorded

def test_review_return_rejects_explicit_private_visibility():
    store = _MemStore(_evidence_meeting())
    before = _copy.deepcopy(store.meeting)
    try:
        _record(store, [{'item_id': 'private-x', 'excerpt': 'private body',
                             'visibility_scope': 'persona_private'}])
    except meetings_mod.MeetingRefusedError:
        pass
    assert store.meeting == before, store.meeting['new_evidence']

def test_review_owner_body_wins_in_every_projection():
    item = {'item_id': 'e', 'excerpt': 'owner body'}
    stale = {'item_id': 'e', 'excerpt': 'stale body'}
    stored = {'new_evidence': [item], 'case_file_items': [item],
              'case_file': {'groups': {'evidence': {'items': [item]}}}}
    incoming = {'new_evidence': [stale], 'case_file_items': [stale],
                'case_file': {'groups': {'evidence': {'items': [stale]}}}}
    merged = _merge_owner_for_review(stored, incoming)
    assert merged['new_evidence'][0]['excerpt'] == 'owner body'
    assert merged['case_file_items'][0]['excerpt'] == 'owner body'
    assert merged['case_file']['groups']['evidence']['items'][0]['excerpt'] == 'owner body'

def test_review_in_round_return_reaches_shared_case_file(stack, monkeypatch):
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    invoke = stack['double'].invoke
    posted = []
    round3 = []
    def observe(prompt, **kwargs):
        req = _json.loads(prompt.split('Consultation envelope JSON: ', 1)[1].splitlines()[0])['request']
        ctx = req.get('meeting') or (req.get('metadata') or {}).get('meeting') or {}
        if ctx.get('round') == 2 and not posted:
            _post_chair_evidence(stack, mid, [_CHAIR_LATE_ITEM])
            posted.append(True)
        if ctx.get('round') == 3:
            round3.append(req['case_file'])
        return invoke(prompt, **kwargs)
    monkeypatch.setattr(stack['double'], 'invoke', observe)
    _tick(stack)
    assert round3
    assert all(_CHAIR_LATE_ITEM['item_id'] in _json.dumps(cf) for cf in round3), round3

def test_review_before_execution_return_honors_original_call_budget(stack):
    created = stack['client'].open_persona_meeting(
        meeting_type='MT-1', topic='Budget-preserving chair return',
        convened_by={'kind': 'persona', 'id': 'persona-alpha'},
        participants=[{'persona_id': 'persona-alpha', 'role': 'chair'},
                      {'persona_id': 'persona-beta', 'role': 'trading_peer'},
                      {'persona_id': 'persona-risk-officer', 'role': 'risk_reviewer'}],
        evidence_refs=['facts:mt1:base'], new_evidence=[], iso_week='2026-W48',
        metadata={'budget': {'max_calls_per_meeting': 7}})
    mid = created['meeting_id']
    _post_chair_evidence(stack, mid, [_CHAIR_LATE_ITEM])
    _tick(stack)
    record = consultation_main.store.get_meeting(mid)
    assert record['status'] == 'closed', record
    assert [r['round'] for r in record['rounds']] == [1, 2]
    assert record['evidence_outcome']['status'] == 'not_used'


def test_chair_evidence_round_three_execution_retry_replays_frozen_inputs(stack, monkeypatch):
    """A blocked round-3 call retries with immutable round 1-2 inputs and the frozen round-3 evidence."""
    from services.consultation.provider import ContributionBlocked

    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    double = stack["double"]
    invoke = double.invoke
    state = {"posted": False, "blocked": False}

    def observe(prompt, **kwargs):
        request = json.loads(prompt.split("Consultation envelope JSON: ", 1)[1].splitlines()[0])["request"]
        ctx = request.get("meeting") or (request.get("metadata") or {}).get("meeting") or {}
        if ctx.get("round") == 2 and not state["posted"]:
            _post_chair_evidence(stack, mid, [_CHAIR_LATE_ITEM])
            state["posted"] = True
        if ctx.get("round") == 3 and not state["blocked"]:
            state["blocked"] = True
            raise ContributionBlocked("injected one-time block before first round3 obtain")
        return invoke(prompt, **kwargs)

    monkeypatch.setattr(double, "invoke", observe)
    for _ in range(4):
        _tick(stack)
        if consultation_main.store.get_meeting(mid)["status"] == "closed":
            break
    record = consultation_main.store.get_meeting(mid)
    assert state["blocked"] is True
    assert record["status"] == "closed"
    assert [r["round"] for r in record["rounds"]] == [1, 2, 3]
    assert [i["item_id"] for i in record["new_evidence"]] == [_CHAIR_LATE_ITEM["item_id"]]
    assert sum(1 for i in record["case_file_items"] if i["item_id"] == _CHAIR_LATE_ITEM["item_id"]) == 1


@pytest.mark.parametrize("marker", [
    {"visibility_scope": "private_user"},
    {"is_private": True},
    {"kind": "persona_private_memory"},
    {"memory_layer": "persona_private"},
])
def test_chair_evidence_rejects_private_items_without_writing(stack, marker):
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    before = consultation_main.store.get_meeting(mid)
    with pytest.raises(ConsultationClientError) as exc:
        _post_chair_evidence(stack, mid, [{**_CHAIR_LATE_ITEM, **marker}])
    assert str(exc.value) == "private_memory_forbidden"
    assert consultation_main.store.get_meeting(mid) == before


@pytest.mark.parametrize("mode", ["matched", "empty", "unavailable"])
def test_meeting_case_file_and_operator_readback_keep_the_actual_search_query(monkeypatch, mode) -> None:
    from services.knowledge import case_file as cf

    sent: list[dict] = []

    def _read(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path == "/api/search/v2/query":
            sent.append(kwargs["body"])
            if mode == "unavailable":
                raise cf.OwnerUnavailable("controlled_owner_unavailable")
            return {"retrieval_mode": "hybrid", "results": [] if mode == "empty" else [
                {"result_id": "r1", "relevance_score": 0.8, "citations": ["source:s"],
                 "matched_items": [{"object_id": "r1", "excerpt": "Illustrative reading."}]}]}
        if path.endswith("/strategy-pool"):
            return {"pool_version": 4, "members": []}
        if path.endswith("/instruments"):  # empty pool: the persona record names the watched instrument
            return {"persona_id": "persona-q", "instruments": ["2330.TWSE"]}
        return {}

    monkeypatch.setattr(cf, "http_json", _read)
    question = "Which trading session should the baseline backtest align to?"
    case_file, items, _ = meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-query-1", meeting_code="MT-2", topic=question, subject_ref="persona:persona-q",
        evidence_refs=[], attribution_record_id=None, attribution_record=None, supplied_case_file=None,
        tenant_id=TENANT, owners=cf.Owners(search=cf.OwnerEndpoint("http://search")))
    # The typed question is part of a sentence about the company now (it no longer leads the query).
    assert len(sent) == 1 and question in sent[0]["query"] and "台積電 (2330)" in sent[0]["query"]
    assert sent[0]["keyword_terms"] == ["台積電", "2330"]
    group = case_file["groups"]["evidence"]
    assert group["status"] == {"matched": "ok"}.get(mode, mode)
    assert group["search_query"] == sent[0]["query"] and group["search_request_id"] == sent[0]["request_id"]
    assert case_file["lesson_query"]["query"] != group["search_query"]
    # the operator's meeting-detail readback returns the same stored request
    row = {"meeting_id": "mtg-query-1", "tenant_id": TENANT, "status": "convened", "case_file": case_file,
           "case_file_items": items}
    detail = meetings_mod.get_meeting_detail_view(_FakeMeetingStore([row]), tenant_id=TENANT, meeting_id="mtg-query-1")
    assert detail["case_file"]["groups"]["evidence"]["search_query"] == sent[0]["query"]


def test_trigger_generated_topic_is_not_part_of_the_search_sentence(monkeypatch) -> None:
    from services.knowledge import case_file as cf

    sent: list[dict] = []

    def _read(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path == "/api/search/v2/query":
            sent.append(kwargs["body"])
            return {"retrieval_mode": "hybrid", "results": []}
        if path.endswith("/instruments"):
            return {"persona_id": "persona-q", "instruments": ["2317.TWSE"]}
        return {"pool_version": 4, "members": []} if path.endswith("/strategy-pool") else {}

    monkeypatch.setattr(cf, "http_json", _read)
    meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-gen-1", meeting_code="MT-1", topic="Pool evolution review for persona-q (2026-W50)",
        subject_ref="persona:persona-q", convened_by={"kind": "persona", "id": "persona-q"},
        evidence_refs=[], attribution_record_id=None, attribution_record=None, supplied_case_file=None,
        tenant_id=TENANT, owners=cf.Owners(search=cf.OwnerEndpoint("http://search")))
    assert len(sent) == 1 and "Pool evolution" not in sent[0]["query"] and "2026-W50" not in sent[0]["query"]
    assert "鴻海 (2317)" in sent[0]["query"]


def test_persona_explicit_question_reaches_search_distinctly_and_title_stays_out(monkeypatch) -> None:
    from services.knowledge import case_file as cf

    sent: list[dict] = []

    def _read(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path == "/api/search/v2/query":
            sent.append(kwargs["body"])
            return {"retrieval_mode": "hybrid", "results": []}
        if path.endswith("/instruments"):
            return {"persona_id": "persona-q", "instruments": ["2317.TWSE"]}
        return {"pool_version": 4, "members": []} if path.endswith("/strategy-pool") else {}

    monkeypatch.setattr(cf, "http_json", _read)
    title = "Pool evolution review for persona-q (2026-W50)"
    questions = ["Is post-earnings momentum persisting?", "Which baseline windows should the backtest use?"]
    for n, q in enumerate(questions):
        meta = {"evidence_question": q}
        meetings_mod.compose_meeting_case_file(
            meeting_id=f"mtg-eq-{n}", meeting_code="MT-1", topic=title, subject_ref="persona:persona-q",
            convened_by={"kind": "persona", "id": "persona-q"}, evidence_refs=[], attribution_record_id=None,
            attribution_record=None, supplied_case_file=None, tenant_id=TENANT,
            evidence_question=meetings_mod._explicit_evidence_question(meta),
            owners=cf.Owners(search=cf.OwnerEndpoint("http://search")))
    assert len(sent) == 2 and sent[0]["query"] != sent[1]["query"]
    for body, q in zip(sent, questions):
        assert q in body["query"] and "Pool evolution" not in body["query"] and "2026-W50" not in body["query"]
    assert meetings_mod._explicit_evidence_question({}) == ""
    assert meetings_mod._explicit_evidence_question(None) == ""


def test_meeting_case_file_keeps_no_question_reason_on_empty_evidence(monkeypatch) -> None:
    from services.knowledge import case_file as cf

    sent: list[dict] = []

    def _read(endpoint: Any, path: str, **kwargs: Any) -> Any:
        if path == "/api/search/v2/query":
            sent.append(kwargs["body"])
            return {"retrieval_mode": "hybrid", "results": []}
        return {"pool_version": 4, "members": []} if path.endswith("/strategy-pool") else {}

    monkeypatch.setattr(cf, "http_json", _read)
    case_file, _items, _ = meetings_mod.compose_meeting_case_file(
        meeting_id="mtg-nq-1", meeting_code="MT-1", topic="Pool evolution review for persona-q (2026-W50)",
        subject_ref="persona:persona-q", convened_by={"kind": "persona", "id": "persona-q"},
        evidence_refs=[], attribution_record_id=None, attribution_record=None, supplied_case_file=None,
        tenant_id=TENANT, owners=cf.Owners(search=cf.OwnerEndpoint("http://search")))
    evidence = case_file["groups"]["evidence"]
    assert sent == [] and evidence["status"] == "empty" and evidence["reason"] == "no_question"


def test_named_original_continuation_is_persisted_and_distinguished_on_retry(tmp_path):
    store = ConsultationStore(str(tmp_path / "named"))
    wf_state = WorkflowStateStore(tmp_path / "named.sqlite3")

    def convene(**extra):
        return meetings_mod.convene_persona_meeting(
            store=store, workflow_state=wf_state, tenant_id=TENANT, persona_directory={},
            idempotency_key="named-original-key",
            payload={"meeting_type": "MT-1", "topic": "Review the named original",
                     "convened_by": {"kind": "persona", "id": "persona-alpha"},
                     "participants": ["persona-alpha", "persona-risk-officer"],
                     "iso_week": "2026-W31", **extra},
        )

    created, replayed = convene(continue_ticket_id="rt-a", submission_revision=1)
    assert replayed is False
    assert (created["continue_ticket_id"], created["submission_revision"]) == ("rt-a", 1)
    again, replayed = convene(continue_ticket_id="rt-a", submission_revision=1)
    assert replayed is True and again["meeting_id"] == created["meeting_id"]
    for other in ({"continue_ticket_id": "rt-b", "submission_revision": 1},
                  {"continue_ticket_id": "rt-a", "submission_revision": 2},
                  {}):
        with pytest.raises(meetings_mod.MeetingRefusedError) as exc:
            convene(**other)
        assert exc.value.status_code == 409
    for bad in ({"submission_revision": 1}, {"continue_ticket_id": "rt-a", "submission_revision": 0}):
        with pytest.raises(meetings_mod.MeetingRefusedError):
            convene(**bad)


def test_meeting_without_named_original_keeps_legacy_record_and_fingerprint(tmp_path):
    store = ConsultationStore(str(tmp_path / "legacy"))
    wf_state = WorkflowStateStore(tmp_path / "legacy.sqlite3")
    created, _ = meetings_mod.convene_persona_meeting(
        store=store, workflow_state=wf_state, tenant_id=TENANT, persona_directory={},
        payload={"meeting_type": "MT-1", "topic": "plain",
                 "convened_by": {"kind": "persona", "id": "persona-alpha"},
                 "participants": ["persona-alpha", "persona-risk-officer"], "iso_week": "2026-W31"},
    )
    assert "continue_ticket_id" not in created and "submission_revision" not in created


@pytest.mark.parametrize("revision_change", [False, True])
def test_resumed_round_ignores_display_only_live_owner_status(
    stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch, revision_change: bool,
) -> None:
    """A round interrupted after round 1 resumes with the stored round-1 input.

    The detail projection adds ``live_owner_status`` to prior_actions; the executor
    must not feed it back into round inputs, or the provider rejects the replay as
    different content and the work dead-letters on the third attempt.
    """
    import copy as _c
    from dataclasses import replace
    from services.consultation import meeting_outputs
    from services.consultation.provider import ContributionBlocked

    stack["cfg"] = replace(stack["cfg"], batch_size=1)
    ticket = "rt-action-continuity-local"
    original = {
        "action_id": ticket, "ticket_id": ticket, "meeting_id": "mtg-local-issuing",
        "state": "open", "revision": 0, "assignee": "persona-alpha", "owner": "persona-alpha",
        "assignee_kind": "persona", "deliverable": "Write a baseline note.",
        "acceptance_criterion": "Cite the baseline and the observed evidence.",
    }
    owner_now = {"action_id": ticket, "ticket_id": ticket, "state": "open", "revision": 0}
    monkeypatch.setattr(meeting_outputs, "read_meeting_actions",
                        lambda meeting, **k: {"status": "ok", "items": [_c.deepcopy(original)], "evidence": []})
    monkeypatch.setattr(meeting_outputs, "read_action_status",
                        lambda tenant, t, **k: {"status": "ok", "ticket": _c.deepcopy(owner_now)})
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    frames: list[tuple[int, str, Any]] = []
    tick = {"n": 1, "held": False}
    real = HttpContributionProvider.obtain

    def obtain(self, *, tenant_id, request, participant_scope=""):
        ctx = request.get("meeting") or {}
        if participant_scope.endswith(":round1"):
            frames.append((tick["n"], participant_scope, _c.deepcopy(request)))
        if not tick["held"] and ctx.get("round") == 2:
            tick["held"] = True
            raise ContributionBlocked("controlled interruption before round two")
        return real(self, tenant_id=tenant_id, request=request, participant_scope=participant_scope)

    monkeypatch.setattr(HttpContributionProvider, "obtain", obtain)
    _tick(stack)
    assert tick["held"]
    if revision_change:
        owner_now.update(state="submitted", revision=1)
    tick["n"] = 2
    _tick(stack)
    state = consultation_main.workflow_state.get(tenant_id=TENANT, request_id=mid)
    assert state["status"] == "completed" and state["blocked_count"] == 1
    assert consultation_main.store.get_meeting(mid)["status"] == "closed"
    first = {s: r for n, s, r in frames if n == 1}
    again = {s: r for n, s, r in frames if n == 2}
    assert first and first == {s: again[s] for s in first if s in again}
    assert all("live_owner_status" not in a and "last_failed_chair_review" not in a
               for r in again.values() for a in r["meeting"]["prior_actions"])


def test_http_meeting_store_proxy_strips_detail_injected_failed_chair_review(monkeypatch):
    from services.consultation import workflow_executor as we
    monkeypatch.setattr(we, "_api_get", lambda c, path: {
        "meeting_id": "mtg-strip",
        "prior_actions": [{"action_id": "rt-1", "live_owner_status": {"status": "ok"},
                           "last_failed_chair_review": {"reviewing_meeting_id": "mtg-old", "detail": "criterion_changed"}}],
        "actions": [{"action_id": "rt-2", "live_owner_status": {"status": "ok"},
                     "last_failed_chair_review": {"reviewing_meeting_id": "mtg-old", "detail": "criterion_changed"}}],
        "synthesis": {"actions": [{"action_id": "rt-2",
                                   "last_failed_chair_review": {"reviewing_meeting_id": "mtg-old", "detail": "criterion_changed"}}]},
        "chair_review_readback": {"status": "ok"},
        "prior_action_review_failures": [{"action_id": "rt-1", "detail": "criterion_changed"}],
    })
    proxy = we._HttpMeetingStoreProxy(object(), "mtg-strip", "trace-1")  # type: ignore[arg-type]
    loaded = proxy.get_meeting("mtg-strip")
    assert "chair_review_readback" not in loaded
    assert "prior_action_review_failures" not in loaded
    assert loaded["prior_actions"] == [{"action_id": "rt-1"}]
    assert loaded["actions"] == [{"action_id": "rt-2"}]
    assert loaded["synthesis"]["actions"] == [{"action_id": "rt-2"}]


def test_chair_review_accepts_ticket_and_submitted_revision_without_restating_criterion():
    canonical = "Deliver 20-day baseline comparison with observed checksum."
    env = {"kind": "research_note", "artifact_id": "note-1", "tenant_id": TENANT, "checksum": "a" * 64}
    meeting = {
        "tenant_id": TENANT,
        "prior_actions": [{
            "action_id": "rt-action-1",
            "state": "submitted",
            "revision": 1,
            "acceptance_criterion": canonical,
            "evidence_available": True,
            "evidence_refs": [env],
        }],
        "prior_action_evidence": [{"action_id": "rt-action-1", "artifact_id": "note-1", "status": "ok",
                                   "checksum": "a" * 64, "content": {"body": "verified"}}],
    }
    # New format: omit acceptance_criterion, supply action_id + exact submitted_revision -> retrieves canonical criterion.
    _, reviews, rejected = meetings_mod._validate_adopted_actions(
        {"action_reviews": [{"action_id": "rt-action-1", "submitted_revision": 1, "decision": "accept",
                             "reason": "Meets criterion.", "evidence_refs": [{"artifact_id": "note-1"}]}]},
        meeting,
        set(),
    )
    assert not rejected and len(reviews) == 1
    assert reviews[0]["acceptance_criterion"] == canonical
    assert reviews[0]["submitted_revision"] == 1

    # Omitting BOTH acceptance_criterion and submitted_revision fails closed.
    _, reviews_none, rej_none = meetings_mod._validate_adopted_actions(
        {"action_reviews": [{"action_id": "rt-action-1", "decision": "accept",
                             "reason": "Meets criterion.", "evidence_refs": [{"artifact_id": "note-1"}]}]},
        meeting,
        set(),
    )
    assert reviews_none == [] and rej_none[0]["detail"] == "not_the_submitted_revision"

    # Restating a different criterion still fails with criterion_changed.
    _, reviews_chg, rej_chg = meetings_mod._validate_adopted_actions(
        {"action_reviews": [{"action_id": "rt-action-1", "submitted_revision": 1, "decision": "accept",
                             "reason": "Meets criterion.", "acceptance_criterion": "Paraphrased",
                             "evidence_refs": [{"artifact_id": "note-1"}]}]},
        meeting,
        set(),
    )
    assert reviews_chg == [] and rej_chg[0]["detail"] == "criterion_changed"


def test_chair_in_round_wait_releases_lease_and_resumes_once_on_return_and_timeout(
    stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone
    from services.consultation import meeting_outputs

    stack["cfg"] = replace(stack["cfg"], batch_size=1, retry_after_seconds=0)
    waited_tid = "rt-action-wait-inround-0001"
    waited_chk = "b" * 64
    waited_ready = {"ready": False}

    def fake_read_waited(meeting, ticket_id, **kw):
        if ticket_id != waited_tid or not waited_ready["ready"]:
            return {"status": "pending", "state": "in_progress", "revision": 0, "ticket_id": ticket_id}
        return {
            "status": "ok",
            "ticket_id": waited_tid,
            "revision": 1,
            "snapshot": {
                "action_id": waited_tid,
                "ticket_id": waited_tid,
                "meeting_id": meeting["meeting_id"],
                "state": "submitted",
                "revision": 1,
                "assignee": "persona-alpha",
                "owner": "persona-alpha",
                "assignee_kind": "persona",
                "deliverable": "Diagnose 20-day baseline gap",
                "acceptance_criterion": "Cite 20-day baseline vs 5 observed points.",
                "evidence_available": True,
                "evidence_refs": [{"kind": "research_note", "artifact_id": "note-wait-1",
                                   "tenant_id": TENANT, "checksum": waited_chk}],
            },
            "evidence_records": [{
                "action_id": waited_tid, "artifact_id": "note-wait-1", "status": "ok",
                "checksum": waited_chk, "content": {"title": "Diag", "body": "5 obs vs 20 trading days"},
            }],
            "evidence_items": [{
                "item_id": f"research:{waited_tid}:rev1:note-wait-1",
                "kind": "research_note",
                "source_owner": "research-svc",
                "source_id": "note-wait-1",
                "excerpt": "5 obs vs 20 trading days",
                "ticket_id": waited_tid,
                "revision": 1,
                "artifact_id": "note-wait-1",
                "checksum": waited_chk,
                "tenant_id": TENANT,
            }],
        }

    monkeypatch.setattr(meeting_outputs, "read_same_meeting_waited_ticket", fake_read_waited)
    monkeypatch.setattr(meeting_outputs, "review_meeting_actions", lambda m, **k: [
        {"action_id": r["action_id"], "status": "recorded", "decision": r["decision"]}
        for r in (m.get("synthesis") or {}).get("action_reviews") or []
    ])
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    call_scopes: list[str] = []
    real_obtain = HttpContributionProvider.obtain

    def custom_obtain(self, *, tenant_id, request, participant_scope=""):
        call_scopes.append(participant_scope)
        ctx = request.get("meeting") or {}
        pid = (request.get("participant") or {}).get("persona_id")
        base = real_obtain(self, tenant_id=tenant_id, request=request, participant_scope=participant_scope)
        if ctx.get("round") == 2 and pid == "persona-alpha":
            ev = dict(base.event_content or {})
            ev["chair_decision"] = {
                "decision": "wait_for_evidence",
                "reason": "Need diagnostic note before concluding.",
                "wait_for": {
                    "ticket_id": waited_tid,
                    "question": "Check 20-day baseline gap",
                    "assignee": "persona-alpha",
                    "assignee_kind": "persona",
                    "acceptance_criterion": "Cite 20-day baseline vs 5 observed points.",
                    "wait_seconds": 600,
                },
            }
            return replace(base, event_content=ev)
        if ctx.get("round") == 3:
            ev = dict(base.event_content or {})
            cites = list(ev.get("citations") or [])
            item_id = f"research:{waited_tid}:rev1:note-wait-1"
            if item_id not in cites:
                cites.append(item_id)
            ev["citations"] = cites
            return replace(base, event_content=ev)
        if ctx.get("phase") == "synthesis":
            ev = dict(base.event_content or {})
            synth = dict(ev.get("synthesis") or {})
            synth["action_reviews"] = [{
                "action_id": waited_tid,
                "submitted_revision": 1,
                "decision": "accept",
                "reason": "Verified 20-day baseline diagnostic.",
                "evidence_refs": [{"artifact_id": "note-wait-1"}],
            }]
            ev["synthesis"] = synth
            return replace(base, event_content=ev)
        return base

    monkeypatch.setattr(HttpContributionProvider, "obtain", custom_obtain)

    # Tick 1: Runs Rounds 1-2, chair requests wait -> parks cleanly without publishing or burning retries.
    res1 = _tick(stack)
    assert res1["waiting"] == 1 and res1["blocked"] == 0 and res1["dead_lettered"] == 0
    wf1 = consultation_main.workflow_state.get(tenant_id=TENANT, request_id=mid)
    assert wf1["status"] == "pending" and wf1["phase"] == "waiting_for_evidence"
    assert wf1["blocked_count"] == 0 and wf1["lease_owner"] is None
    m1 = consultation_main.store.get_meeting(mid)
    assert m1["status"] == "waiting_for_evidence" and "evidence_cutoff" not in m1
    assert m1["wait_state"]["ticket_id"] == waited_tid and m1["wait_state"]["resumed_once"] is False
    calls_after_wait = list(call_scopes)

    # 4 ticks while still waiting: never hits dead_letter, 0 extra LLM calls!
    for _ in range(4):
        consultation_main.workflow_state.wake_waiting(tenant_id=TENANT, request_id=mid)
        res_w = _tick(stack)
        assert res_w["waiting"] == 1 and res_w["blocked"] == 0 and res_w["dead_lettered"] == 0
    assert call_scopes == calls_after_wait
    assert consultation_main.workflow_state.get(tenant_id=TENANT, request_id=mid)["blocked_count"] == 0

    # On-time return arrives -> wake & resume ONCE: 0 re-runs of Rounds 1-2, Round 3 + Synthesis complete!
    waited_ready["ready"] = True
    assert consultation_main.workflow_state.wake_waiting(tenant_id=TENANT, request_id=mid) is True
    res2 = _tick(stack)
    assert res2["completed"] == 1 and res2["dead_lettered"] == 0, res2
    resumed_calls = call_scopes[len(calls_after_wait):]
    assert not any(":round1" in s or ":round2" in s for s in resumed_calls)
    assert any(":round3" in s for s in resumed_calls) and any(":synthesis" in s for s in resumed_calls)
    closed = consultation_main.store.get_meeting(mid)
    assert closed["status"] == "closed"
    assert closed["wait_state"]["status"] == "resumed" and closed["wait_state"]["resumed_once"] is True
    assert closed["synthesis"]["action_reviews"][0]["action_id"] == waited_tid
    assert closed["synthesis"]["action_reviews"][0]["acceptance_criterion"] == "Cite 20-day baseline vs 5 observed points."
    # Verify named-ticket in-round acceptance passes on this closed meeting!
    import acceptance.meeting_action_followthrough as maf
    proj = {**closed, "meeting_type": closed["meeting_series"]["meeting_type"],
            "series_subject_ref": closed["meeting_series"]["subject_ref"]}
    chk = maf.check_in_round_evidence(
        lambda p: {"data": proj}, mid,
        expected_scope=(TENANT, proj["meeting_type"], proj["series_subject_ref"]),
        expected_ticket={"ticket_id": waited_tid, "revision": 1, "checksum": waited_chk},
    )
    assert chk["passed"] is True and chk["named_ticket"]["status"] == "used", chk
    # Late arrival after close is refused (409), preserving the ticket for next review.
    with pytest.raises(meetings_mod.MeetingRefusedError) as late_exc:
        meetings_mod.record_chair_new_evidence(
            store=consultation_main.store, tenant_id=TENANT, meeting_id=mid,
            chair_persona_id="persona-alpha",
            evidence_items=[{"item_id": "research:late-after-close", "excerpt": "late"}],
        )
    assert late_exc.value.status_code == 409

    # Scenario 2: Timeout without return -> skips Round 3, concludes cleanly with wait_state.status == "timed_out".
    waited_ready["ready"] = False
    mid2 = _open_chair_timing_meeting(stack, new_evidence=[])
    call_scopes.clear()
    _tick(stack)
    m2 = consultation_main.store.get_meeting(mid2)
    assert m2["status"] == "waiting_for_evidence"
    m2["wait_state"]["deadline_at"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
    consultation_main.store.put_meeting(m2)
    consultation_main.workflow_state.wake_waiting(tenant_id=TENANT, request_id=mid2)
    calls_before_to = len(call_scopes)
    res_to = _tick(stack)
    assert res_to["completed"] == 1
    after_to_calls = call_scopes[calls_before_to:]
    assert not any(":round1" in s or ":round2" in s or ":round3" in s for s in after_to_calls)
    assert any(":synthesis" in s for s in after_to_calls)
    closed2 = consultation_main.store.get_meeting(mid2)
    assert closed2["status"] == "closed" and closed2["wait_state"]["status"] == "timed_out"

    # Scenario 3: Chair /evidence arrives BEFORE executor resume (meeting.new_evidence is already non-empty)
    # and prior_actions has a stale state="open" snapshot -> resuming_wait STILL refreshes waited_tid snapshot
    # and evidence idempotently so synthesis action_reviews accepts waited_tid without rejection.
    waited_ready["ready"] = False
    mid3 = _open_chair_timing_meeting(stack, new_evidence=[])
    call_scopes.clear()
    _tick(stack)
    m3 = consultation_main.store.get_meeting(mid3)
    assert m3["status"] == "waiting_for_evidence"
    m3["prior_actions"] = [{
        "action_id": waited_tid,
        "ticket_id": waited_tid,
        "meeting_id": mid3,
        "state": "open",
        "revision": 0,
        "acceptance_criterion": "Cite 20-day baseline vs 5 observed points.",
        "evidence_available": False,
        "evidence_refs": [],
    }]
    consultation_main.store.put_meeting(m3)
    # Chair records evidence via /evidence before executor resumes.
    meetings_mod.record_chair_new_evidence(
        store=consultation_main.store,
        tenant_id=TENANT,
        meeting_id=mid3,
        chair_persona_id="persona-alpha",
        evidence_items=[{
            "item_id": "facts:chair-pre-resume-notice",
            "excerpt": "Chair confirmed diagnostic return submitted for waited ticket.",
        }],
    )
    waited_ready["ready"] = True
    assert consultation_main.workflow_state.wake_waiting(tenant_id=TENANT, request_id=mid3) is True
    calls_before_s3 = len(call_scopes)
    res3 = _tick(stack)
    assert res3["completed"] == 1 and res3["dead_lettered"] == 0, res3
    s3_resumed_calls = call_scopes[calls_before_s3:]
    assert not any(":round1" in s or ":round2" in s for s in s3_resumed_calls)
    assert any(":round3" in s for s in s3_resumed_calls) and any(":synthesis" in s for s in s3_resumed_calls)
    closed3 = consultation_main.store.get_meeting(mid3)
    assert closed3["status"] == "closed" and closed3["wait_state"]["status"] == "resumed"
    assert not (closed3["synthesis"].get("rejected_actions") or [])
    assert closed3["synthesis"]["action_reviews"][0]["action_id"] == waited_tid
    assert closed3["synthesis"]["action_reviews"][0]["submitted_revision"] == 1
    assert {i["item_id"] for i in closed3["new_evidence"]} >= {
        "facts:chair-pre-resume-notice",
        f"research:{waited_tid}:rev1:note-wait-1",
    }


@pytest.mark.parametrize('legacy_completed_lanes', [False, True])
def test_w51_empty_submitted_then_v5_resubmission_is_read_and_reviewed_in_w52(
        tmp_path, monkeypatch, action_owner_contract, legacy_completed_lanes):
    """Reproduce Qinghe W51 -> v5 resubmit -> W52 read and exact revision-5 review."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kw: ([], None))
    owner = action_owner_contract
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-2448c7053e33ea48da47'}
    t_02c80 = 'rt-action-02c80692d05b699eefcffe7e2a8ee4dc'
    t_9787 = 'rt-action-978778a2e816de5292558b64c31fb79e'
    owner.tickets[t_02c80] = {
        'ticket_id': t_02c80, 'tenant_id': TENANT, 'owner': 'persona-2448c7053e33ea48da47',
        'meeting_action': {**series, 'meeting_id': 'mtg-5d706ca5b906d88f', 'assignee_kind': 'persona',
                           'deliverable': 'Open follow-up', 'acceptance_criterion': 'Crit 02c80'},
        'action_state': 'open', 'revision': 0, 'updated_at': '2026-12-10T10:11:24Z', 'evidence_refs': [],
    }
    owner.tickets[t_9787] = {
        'ticket_id': t_9787, 'tenant_id': TENANT, 'owner': 'persona-2448c7053e33ea48da47',
        'meeting_action': {**series, 'meeting_id': 'mtg-dab680d691cfab61', 'assignee_kind': 'persona',
                           'deliverable': 'Original ticket', 'acceptance_criterion': 'Crit 9787'},
        'action_state': 'returned', 'revision': 4, 'updated_at': '2026-12-10T10:11:25Z', 'evidence_refs': [],
    }
    store = ConsultationStore(str(tmp_path / 'w51-w52'))
    monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 12, 17, 10, 4, 35, tzinfo=timezone.utc))
    w51 = {
        'tenant_id': TENANT, 'meeting_id': 'mtg-af8a300563933a45', 'meeting_series': series,
        'created_at': '2026-12-17T10:03:55Z', 'meeting_code': 'MT-1', 'meeting_type': 'MT-1',
        'topic': 'MT-1 W51', 'chair_persona_id': 'persona-2448c7053e33ea48da47', 'trace_id': 'w51',
        'participants': [{'persona_id': 'persona-2448c7053e33ea48da47', 'trading': True, 'role': 'chair'}],
        'rounds': [], 'previous_action_review_at': '2026-12-10T10:04:30Z', 'action_review_scan': {},
        'synthesis': {'summary': 'W51', 'outcome': 'completed_no_proposal', 'proposals': []},
    }
    r51 = outputs.read_meeting_actions(w51, transport=owner.send)
    assert [i['action_id'] for i in r51['items']] == [t_02c80]
    assert r51['pages']['outstanding']['has_more'] is True
    assert r51['pages']['submitted']['returned'] == 0
    w51.update(prior_actions=r51['items'], prior_action_evidence=r51['evidence'],
               prior_actions_source={k: v for k, v in r51.items() if k not in {'items', 'evidence'}})
    meetings_mod._close_persona_meeting(store=store, meeting=w51, spec={'cadence': 'weekly'}, memory_url='unused')
    sched51 = store.get_meeting_schedule(TENANT, 'persona-2448c7053e33ea48da47', 'MT-1', meeting_series=series)
    if legacy_completed_lanes:
        # Simulate an already-persisted hosted schedule row written before this fix.
        sched51['action_review_scan'] = {
            **sched51['action_review_scan'],
            'completed_lanes': ['reviewed', 'submitted'],
            'started_at': '2026-12-17T10:04:35Z',
        }
    # Resubmit 9787 at revision 5 between W51 and W52.
    note_digest = 'd' * 64
    owner.notes['note-v5'] = {
        'note_id': 'note-v5', 'title': 'v5', 'body': 'Revision 5 baseline comparison', 'source_refs': [],
        '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': t_9787}, '_meeting_digest': note_digest,
    }
    owner.tickets[t_9787].update(
        action_state='submitted', revision=5, updated_at='2026-12-22T10:03:25Z',
        evidence_refs=[{'kind': 'research_note', 'artifact_id': 'note-v5', 'checksum': note_digest, 'tenant_id': TENANT}],
    )
    monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 12, 24, 10, 4, 35, tzinfo=timezone.utc))
    w52 = {
        'tenant_id': TENANT, 'meeting_id': 'mtg-05a365700d8857c0', 'meeting_series': series,
        'previous_action_review_at': sched51.get('action_review_watermark'),
        'action_review_scan': sched51.get('action_review_scan') or {},
    }
    r52 = outputs.read_meeting_actions(w52, transport=owner.send)
    assert r52['status'] == 'ok'
    assert r52['scan']['completed_lanes'] == []
    assert [i['action_id'] for i in r52['items']] == [t_9787]
    assert r52['items'][0]['state'] == 'submitted' and r52['items'][0]['revision'] == 5
    assert r52['items'][0]['evidence_available'] is True
    assert r52['evidence'][0]['status'] == 'ok' and r52['evidence'][0]['content']['body'] == 'Revision 5 baseline comparison'
    w52.update(prior_actions=r52['items'], prior_action_evidence=r52['evidence'],
               prior_actions_source={k: v for k, v in r52.items() if k not in {'items', 'evidence'}})
    _, reviews, rejected = meetings_mod._validate_adopted_actions(
        {'action_reviews': [{
            'action_id': t_9787, 'submitted_revision': 5, 'decision': 'return',
            'reason': 'Provide drawdown window', 'evidence_refs': [{'artifact_id': 'note-v5'}],
        }]}, w52, set(),
    )
    assert not rejected and len(reviews) == 1
    assert reviews[0]['action_id'] == t_9787 and reviews[0]['submitted_revision'] == 5


def test_unfinished_other_lane_does_not_hide_returned_or_starve_peers(tmp_path, monkeypatch, action_owner_contract):
    """Reproduce Chengchuan: unfinished submitted lane must never skip returned/outstanding."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kw: ([], None))
    owner = action_owner_contract
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-6507750312870d03a241'}
    t_s1 = 'rt-action-2062525f1f69efb40a3dee02571203bc'
    t_s2 = 'rt-action-2bebc64659c5aa1913b5e06bea047e92'
    t_n1 = 'rt-action-38669f98db72b8a229f1184019a93b39'
    for tid, state, rev in ((t_s1, 'submitted', 1), (t_s2, 'submitted', 1)):
        owner.tickets[tid] = {
            'ticket_id': tid, 'tenant_id': TENANT, 'owner': 'persona-6507750312870d03a241',
            'meeting_action': {**series, 'meeting_id': 'mtg-origin', 'assignee_kind': 'persona',
                               'deliverable': 'D', 'acceptance_criterion': 'C'},
            'action_state': state, 'revision': rev, 'updated_at': '2026-12-08T10:00:00Z', 'evidence_refs': [],
        }
    store = ConsultationStore(str(tmp_path / 'chengchuan'))
    monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 12, 9, 10, 6, 16, tzinfo=timezone.utc))
    w50 = {
        'tenant_id': TENANT, 'meeting_id': 'mtg-5ba726c9f49cc3a8', 'meeting_series': series,
        'created_at': '2026-12-09T10:05:08Z', 'meeting_code': 'MT-1', 'meeting_type': 'MT-1',
        'topic': 'MT-1 W50', 'chair_persona_id': 'persona-6507750312870d03a241', 'trace_id': 'w50',
        'participants': [{'persona_id': 'persona-6507750312870d03a241', 'trading': True, 'role': 'chair'}],
        'rounds': [], 'previous_action_review_at': '2026-12-02T10:10:33Z', 'action_review_scan': {},
        'synthesis': {'summary': 'W50', 'outcome': 'completed_no_proposal', 'proposals': []},
    }
    r50 = outputs.read_meeting_actions(w50, transport=owner.send)
    assert [i['action_id'] for i in r50['items']] == [t_s1]
    assert r50['pages']['submitted']['has_more'] is True
    w50.update(prior_actions=r50['items'], prior_action_evidence=r50['evidence'],
               prior_actions_source={k: v for k, v in r50.items() if k not in {'items', 'evidence'}})
    meetings_mod._close_persona_meeting(store=store, meeting=w50, spec={'cadence': 'weekly'}, memory_url='unused')
    # W50 returned S1 and opened N1.
    owner.tickets[t_s1].update(action_state='returned', revision=2, updated_at='2026-12-09T10:12:23Z')
    owner.tickets[t_n1] = {
        'ticket_id': t_n1, 'tenant_id': TENANT, 'owner': 'persona-6507750312870d03a241',
        'meeting_action': {**series, 'meeting_id': 'mtg-5ba726c9f49cc3a8', 'assignee_kind': 'persona',
                           'deliverable': 'N1', 'acceptance_criterion': 'C'},
        'action_state': 'open', 'revision': 0, 'updated_at': '2026-12-09T10:12:23Z', 'evidence_refs': [],
    }
    sched50 = store.get_meeting_schedule(TENANT, 'persona-6507750312870d03a241', 'MT-1', meeting_series=series)
    monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 12, 16, 10, 5, 0, tzinfo=timezone.utc))
    w51 = {
        'tenant_id': TENANT, 'meeting_id': 'mtg-859ee9b6ebebe335', 'meeting_series': series,
        'created_at': '2026-12-16T10:04:36Z', 'meeting_code': 'MT-1', 'meeting_type': 'MT-1',
        'topic': 'MT-1 W51', 'chair_persona_id': 'persona-6507750312870d03a241', 'trace_id': 'w51',
        'participants': [{'persona_id': 'persona-6507750312870d03a241', 'trading': True, 'role': 'chair'}],
        'rounds': [], 'previous_action_review_at': sched50.get('action_review_watermark'),
        'action_review_scan': sched50.get('action_review_scan') or {},
        'synthesis': {'summary': 'W51', 'outcome': 'completed_no_proposal', 'proposals': []},
    }
    r51 = outputs.read_meeting_actions(w51, transport=owner.send)
    assert {i['action_id'] for i in r51['items']} == {t_s1, t_s2}
    assert r51['pages']['outstanding']['has_more'] is True
    w51.update(prior_actions=r51['items'], prior_action_evidence=r51['evidence'],
               prior_actions_source={k: v for k, v in r51.items() if k not in {'items', 'evidence'}})
    meetings_mod._close_persona_meeting(store=store, meeting=w51, spec={'cadence': 'weekly'}, memory_url='unused')
    sched51 = store.get_meeting_schedule(TENANT, 'persona-6507750312870d03a241', 'MT-1', meeting_series=series)
    w52 = {
        'tenant_id': TENANT, 'meeting_id': 'mtg-744fcfb897614a91', 'meeting_series': series,
        'previous_action_review_at': sched51.get('action_review_watermark'),
        'action_review_scan': sched51.get('action_review_scan') or {},
    }
    r52 = outputs.read_meeting_actions(w52, transport=owner.send)
    assert [i['action_id'] for i in r52['items'] if i['state'] in {'open', 'returned'}] == [t_n1]
    assert [i['action_id'] for i in r52['items'] if i['state'] == 'submitted'] == [t_s2]


def test_simultaneous_older_pending_submitted_advances_fairly_without_starvation(
        tmp_path, monkeypatch, action_owner_contract):
    from services.consultation import meeting_outputs as outputs
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kw: ([], None))
    owner = action_owner_contract
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    t_old = 'rt-action-' + '1' * 32
    t_v5 = 'rt-action-' + '9' * 32
    for tid, ts in ((t_old, '2026-12-01T00:00:00Z'), (t_v5, '2026-12-22T00:00:00Z')):
        owner.tickets[tid] = {
            'ticket_id': tid, 'tenant_id': TENANT, 'owner': 'persona-alpha',
            'meeting_action': {**series, 'meeting_id': 'mtg-orig', 'assignee_kind': 'persona',
                               'deliverable': 'D', 'acceptance_criterion': 'C'},
            'action_state': 'submitted', 'revision': 1, 'updated_at': ts, 'evidence_refs': [],
        }
    store = ConsultationStore(str(tmp_path / 'fair-submitted'))
    schedule = {}
    seen = []
    for i in range(3):
        m = {
            'tenant_id': TENANT, 'meeting_id': f'm-{i}', 'meeting_series': series,
            'created_at': '2026-12-24T00:00:00Z', 'meeting_code': 'MT-1', 'meeting_type': 'MT-1',
            'topic': 'MT-1', 'chair_persona_id': 'persona-alpha', 'trace_id': f't-{i}',
            'participants': [{'persona_id': 'persona-alpha', 'trading': True, 'role': 'chair'}],
            'rounds': [], 'previous_action_review_at': schedule.get('action_review_watermark'),
            'action_review_scan': schedule.get('action_review_scan') or {},
            'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
        }
        r = outputs.read_meeting_actions(m, transport=owner.send)
        seen.append([x['action_id'] for x in r['items']])
        m.update(prior_actions=r['items'], prior_action_evidence=r['evidence'],
                 prior_actions_source={k: v for k, v in r.items() if k not in {'items', 'evidence'}})
        meetings_mod._close_persona_meeting(store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused')
        schedule = store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)
    assert seen == [[t_old], [t_v5], [t_old]]


def test_deleted_or_moved_cursor_target_drifted_token_denied_read_and_tenant_isolation(
        tmp_path, monkeypatch, action_owner_contract):
    from services.consultation import meeting_outputs as outputs
    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kw: ([], None))
    owner = action_owner_contract
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    t1, t2, t3 = ('rt-action-' + f'{i:032x}' for i in (1, 2, 3))
    for tid in (t1, t2, t3):
        owner.tickets[tid] = {
            'ticket_id': tid, 'tenant_id': TENANT, 'owner': 'persona-alpha',
            'meeting_action': {**series, 'meeting_id': 'mtg-orig', 'assignee_kind': 'persona',
                               'deliverable': 'D', 'acceptance_criterion': 'C'},
            'action_state': 'submitted', 'revision': 1, 'updated_at': '2026-12-10T00:00:00Z', 'evidence_refs': [],
        }
    owner.tickets['rt-action-' + 'f' * 32] = {
        'ticket_id': 'rt-action-' + 'f' * 32, 'tenant_id': 'foreign-tenant', 'owner': 'persona-alpha',
        'meeting_action': {**series, 'meeting_id': 'mtg-f', 'assignee_kind': 'persona',
                           'deliverable': 'Foreign', 'acceptance_criterion': 'C'},
        'action_state': 'submitted', 'revision': 1, 'updated_at': '2026-12-10T00:00:00Z', 'evidence_refs': [],
    }
    store = ConsultationStore(str(tmp_path / 'cursor-edge'))
    wm = '2026-12-01T00:00:00Z'
    def _close(mid, sched, transport=None):
        m = {
            'tenant_id': TENANT, 'meeting_id': mid, 'meeting_series': series,
            'created_at': '2026-12-24T00:00:00Z', 'meeting_code': 'MT-1', 'meeting_type': 'MT-1',
            'topic': 'MT-1', 'chair_persona_id': 'persona-alpha', 'trace_id': mid,
            'participants': [{'persona_id': 'persona-alpha', 'trading': True, 'role': 'chair'}],
            'rounds': [], 'previous_action_review_at': sched.get('action_review_watermark'),
            'action_review_scan': sched.get('action_review_scan') or {},
            'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
        }
        r = outputs.read_meeting_actions(m, transport=transport or owner.send)
        m.update(prior_actions=r['items'], prior_action_evidence=r['evidence'],
                 prior_actions_source={k: v for k, v in r.items() if k not in {'items', 'evidence'}})
        meetings_mod._close_persona_meeting(store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused')
        return r, store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)
    # 1. Read t1; cursor points at t1.
    r1, s1 = _close('m-1', {'action_review_watermark': wm})
    assert [i['action_id'] for i in r1['items']] == [t1]
    # 2. Delete cursor target t1 -> next read advances cleanly to t2 without skipping.
    del owner.tickets[t1]
    r2, s2 = _close('m-2', s1)
    assert [i['action_id'] for i in r2['items']] == [t2]
    # 3. Move remaining item t3 out of lane -> clean empty wrap resets cursor to None.
    owner.tickets[t3]['action_state'] = 'accepted'
    r3, s3 = _close('m-3', s2)
    assert r3['pages']['submitted']['returned'] == 0 and r3['pages']['submitted']['has_more'] is False
    assert 'submitted' not in (s3.get('action_review_scan') or {}).get('page_tokens', {})
    # 4. Next read wraps cleanly back to t2 (never stuck past empty cursor, never leaks foreign tenant).
    r4, s4 = _close('m-4', s3)
    assert [i['action_id'] for i in r4['items'] if i['state'] == 'submitted'] == [t2]
    assert ('rt-action-' + 'f' * 32) not in {i['action_id'] for i in r4['items']}
    foreign_r = outputs.read_meeting_actions(
        {'tenant_id': 'foreign-tenant', 'meeting_id': 'm-foreign', 'meeting_series': series},
        transport=owner.send,
    )
    assert not ({t1, t2, t3} & {i['action_id'] for i in foreign_r['items']})
    if foreign_r['status'] == 'ok':
        assert {i['action_id'] for i in foreign_r['items']} == {'rt-action-' + 'f' * 32}
    # 5. HTTP 403 denied preserves cursor and holds watermark.
    orig_send = owner.send
    def deny_submitted(method, url, hdrs, body):
        if urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('action_state') == ['submitted']:
            return 403, {}
        return orig_send(method, url, hdrs, body)
    saved_tok = 'scope:' + t2
    s4_with_tok = {
        **s4, 'action_review_watermark': wm,
        'action_review_scan': {'started_at': '2026-12-24T00:00:00Z',
                               'page_tokens': {'submitted': saved_tok},
                               'completed_lanes': [], 'evidence_failed': False},
    }
    r5, s5 = _close('m-5', s4_with_tok, transport=deny_submitted)
    assert r5['pages']['submitted']['status'] == 'denied'
    assert s5['action_review_watermark'] == wm
    assert s5['action_review_scan']['page_tokens'].get('submitted') == saved_tok
    # 6. HTTP 400 drifted keyset token resets only that lane's cursor and holds watermark.
    def drift_submitted(method, url, hdrs, body):
        if urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('action_state') == ['submitted']:
            return 400, {'detail': 'invalid page_token'}
        return orig_send(method, url, hdrs, body)
    r6, s6 = _close('m-6', {**s5, 'action_review_scan': {
        **s5['action_review_scan'], 'page_tokens': {**s5['action_review_scan']['page_tokens'], 'submitted': 'stale-tok'}}},
        transport=drift_submitted)
    assert r6['pages']['submitted']['reset_cursor'] is True
    assert s6['action_review_watermark'] == wm
    assert 'submitted' not in s6['action_review_scan']['page_tokens']


def test_new_action_rejects_sole_and_mixed_prior_work_refs_while_preserving_discussion_review_and_siblings():
    """Cover 02c80/b3e25/38669/c8339 mixed facts + meeting_action:* pattern."""
    from services.consultation import meeting_outputs as outputs
    t_9787 = 'rt-action-978778a2e816de5292558b64c31fb79e'
    digest = 'a' * 64
    case_file = {
        'case_file_id': 'cf-mixed', 'digest': digest, 'tenant_id': TENANT,
        'groups': {
            'facts': {'items': [
                {'item_id': 'facts:strategy_pool:pool-1@14', 'excerpt': 'Pool v14 facts'},
                {'item_id': f'facts:meeting_action_ticket:{t_9787}', 'kind': 'meeting_action_ticket', 'excerpt': 'Ticket fact'},
                {'item_id': f'facts:meeting_action_result:{t_9787}', 'kind': 'meeting_action_result', 'excerpt': 'Result fact'},
            ]},
            'meeting_actions': {'items': [{
                'item_id': f'meeting_action:{t_9787}', 'source_id': t_9787,
                'source_kind': 'meeting_action', 'excerpt': 'Prior action context',
            }]},
        },
    }
    meeting = {
        'tenant_id': TENANT, 'meeting_id': 'mtg-mixed',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
        'case_file': case_file,
        'prior_actions': [{
            'action_id': t_9787, 'ticket_id': t_9787, 'state': 'submitted', 'revision': 5,
            'acceptance_criterion': 'Crit 9787', 'evidence_available': True,
            'evidence_refs': [{'kind': 'research_note', 'artifact_id': 'n-5', 'tenant_id': TENANT, 'checksum': 'b' * 64}],
        }],
        'prior_action_evidence': [{
            'action_id': t_9787, 'artifact_id': 'n-5', 'status': 'ok', 'checksum': 'b' * 64,
        }],
        'participant_action_capabilities': [{
            'persona_id': 'persona-alpha', 'status': 'allowed',
            'can_receive_persona_action': True, 'allowed_deliverables': ['research_note'],
        }],
    }
    exec_allowed = meetings_mod._executable_action_source_ids(case_file)
    assert exec_allowed == {'facts:strategy_pool:pool-1@14'}
    raw_actions = [
        _adopted_action(f'meeting_action:{t_9787}', source='sole-prior'),
        {**_adopted_action('facts:strategy_pool:pool-1@14', source='mixed-prior'),
         'source_refs': ['facts:strategy_pool:pool-1@14', f'meeting_action:{t_9787}']},
        _adopted_action(f'facts:meeting_action_ticket:{t_9787}', source='ticket-fact'),
        _adopted_action(f'facts:meeting_action_result:{t_9787}', source='result-fact'),
        _adopted_action('chair-only-preread-id', source='preread-only'),
        _adopted_action('facts:strategy_pool:pool-1@14', source='valid-sibling'),
        {**_adopted_action('facts:strategy_pool:pool-1@14', source='valid-human'),
         'assignee_kind': 'human', 'assignee': 'operator',
         'human_requirement': 'Provide broker-signed fee statement'},
    ]
    review = {
        'action_id': t_9787, 'submitted_revision': 5, 'decision': 'return',
        'reason': 'Compare against baseline',
        'evidence_refs': [{'artifact_id': 'n-5'}, {'item_id': f'meeting_action:{t_9787}'}],
    }
    actions, reviews, rejected = meetings_mod._validate_adopted_actions(
        {'actions': raw_actions, 'action_reviews': [review]}, meeting, exec_allowed)
    assert [a['source_action_id'] for a in actions] == ['valid-sibling', 'valid-human']
    assert len(reviews) == 1 and reviews[0]['action_id'] == t_9787
    prov_pool = {
        'kind': 'meeting_case_item',
        'artifact_id': 'facts:strategy_pool:pool-1@14',
        'meeting_id': 'mtg-mixed',
        'case_file_id': 'cf-mixed',
        'checksum': digest,
    }
    assert rejected == [
        {
            'index': 0,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'sole-prior',
            'valid_source_refs': [],
            'prior_work_refs': [f'meeting_action:{t_9787}'],
        },
        {
            'index': 1,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'mixed-prior',
            'valid_source_refs': [prov_pool],
            'prior_work_refs': [f'meeting_action:{t_9787}'],
        },
        {
            'index': 2,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'ticket-fact',
            'valid_source_refs': [],
            'prior_work_refs': [f'facts:meeting_action_ticket:{t_9787}'],
        },
        {
            'index': 3,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'result-fact',
            'valid_source_refs': [],
            'prior_work_refs': [f'facts:meeting_action_result:{t_9787}'],
        },
        {'index': 4, 'reason': 'invalid_action_source_refs'},
    ]
    for adopted in actions:
        for ref in adopted['source_refs']:
            resolved = outputs.public_meeting_source(meeting, ref, TENANT, persona_reader=True)
            assert resolved['artifact_id'] == ref


def test_round2_wait_for_evidence_rejects_prior_work_source_refs_and_allows_existing_ticket_wait():
    t_9787 = 'rt-action-978778a2e816de5292558b64c31fb79e'
    case_file = {
        'case_file_id': 'cf-wait', 'digest': 'a' * 64, 'tenant_id': TENANT,
        'groups': {
            'facts': {'items': [{'item_id': 'facts:pool@1', 'excerpt': 'Pool facts'}]},
            'meeting_actions': {'items': [{'item_id': f'meeting_action:{t_9787}', 'source_kind': 'meeting_action', 'excerpt': 'Prior'}]},
        },
    }
    meeting = {
        'tenant_id': TENANT, 'meeting_id': 'mtg-wait-src',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
        'case_file': case_file,
        'prior_actions': [{'action_id': t_9787, 'ticket_id': t_9787, 'state': 'open', 'deliverable': 'Orig',
                           'assignee': 'persona-alpha', 'acceptance_criterion': 'Crit'}],
        'participant_action_capabilities': [{
            'persona_id': 'persona-alpha', 'status': 'allowed',
            'can_receive_persona_action': True, 'allowed_deliverables': ['research_note'],
        }],
    }
    exec_allowed = meetings_mod._executable_action_source_ids(case_file)
    # New wait_for with mixed prior-work source_refs is refused without creating a ticket.
    bad_wait = meetings_mod._build_in_round_wait_state(
        meeting=meeting,
        chair_decision={
            'decision': 'wait_for_evidence',
            'reason': 'Need data',
            'wait_for': {
                'question': 'Q', 'assignee': 'persona-alpha', 'assignee_kind': 'persona',
                'acceptance_criterion': 'C', 'source_refs': ['facts:pool@1', f'meeting_action:{t_9787}'],
                'wait_seconds': 300,
            },
        },
        allowed_case_ids=exec_allowed, calls_made=2, max_calls=16,
    )
    assert bad_wait is None
    assert meeting['wait_decision_rejected'][-1] == {
        'reason': 'invalid_wait_action',
        'source_action_id': 'wait-r2-mtg-wait-src',
        'rejected': [{
            'index': 0,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'wait-r2-mtg-wait-src',
            'valid_source_refs': [{
                'kind': 'meeting_case_item',
                'artifact_id': 'facts:pool@1',
                'meeting_id': 'mtg-wait-src',
                'case_file_id': 'cf-wait',
                'checksum': 'a' * 64,
            }],
            'prior_work_refs': [f'meeting_action:{t_9787}'],
        }],
    }
    # Existing ticket_id wait remains intact.
    ok_wait = meetings_mod._build_in_round_wait_state(
        meeting=meeting,
        chair_decision={
            'decision': 'wait_for_evidence',
            'reason': 'Wait for original ticket',
            'wait_for': {'ticket_id': t_9787, 'wait_seconds': 300},
        },
        allowed_case_ids=exec_allowed, calls_made=2, max_calls=16,
    )
    assert ok_wait is not None and ok_wait['ticket_id'] == t_9787


def test_formal_flow_sole_rejected_mixed_action_closes_without_actions_adopted(
        stack, monkeypatch, tmp_path):
    """Formal execute_persona_meeting: sole mixed facts + meeting_action closes completed_no_proposal."""
    from dataclasses import replace

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    monkeypatch.setattr(meetings_mod, 'build_participant_pre_read', lambda **kwargs: [])
    monkeypatch.setattr(meetings_mod, '_participant_action_capability',
                        lambda tenant, pid, datasets=None: {
                            'persona_id': pid, 'status': 'allowed',
                            'can_receive_persona_action': True, 'allowed_deliverables': ['research_note'],
                        })
    t_prior = 'rt-action-978778a2e816de5292558b64c31fb79e'
    unauth_fact = 'facts:private-secret-leak'
    foreign_ticket = 'rt-action-' + 'f' * 32
    owner = _ActionResearchBoundary()
    owner.tickets[t_prior] = {
        'ticket_id': t_prior, 'action_id': t_prior, 'tenant_id': TENANT,
        'owner': 'persona-alpha', 'assignee': 'persona-alpha', 'reviewer_id': 'consultation-svc',
        'action_state': 'submitted', 'revision': 5,
        '_source': (TENANT, 'mtg-prev', 'prev-1'),
        'meeting_action': {
            'meeting_id': 'mtg-prev', 'source_action_id': 'prev-1',
            'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha',
            'assignee_kind': 'persona', 'deliverable': 'Prior deliverable',
            'acceptance_criterion': 'Prior criterion', 'reviewer_id': 'consultation-svc',
        },
        'evidence_refs': [{'kind': 'research_note', 'artifact_id': 'n-prev-5', 'checksum': 'b' * 64, 'tenant_id': TENANT}],
        'lifecycle_history': [],
    }
    owner.notes['n-prev-5'] = {
        'note_id': 'n-prev-5', 'title': 'Prior note', 'body': 'Submitted note body',
        'source_refs': [], '_meeting_digest': 'b' * 64,
        '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': t_prior},
    }
    created = open_persona_meeting(
        base_url=stack['api_url'], token=SERVICE_TOKEN, tenant_id=TENANT,
        meeting_type='MT-1', topic='Mixed sole rejection check',
        convened_by={'kind': 'persona', 'id': 'persona-alpha'}, subject_ref='persona:persona-alpha',
        participants=['persona-alpha', 'persona-risk-officer'],
        idempotency_key='sole-mixed-reject', iso_week='2026-W52')
    cfg = stack['cfg']
    provider = HttpContributionProvider(endpoint=cfg.provider_url, bearer_token=cfg.provider_token,
        service_actor=cfg.provider_service_actor, timeout_seconds=cfg.timeout_seconds)
    real_obtain = HttpContributionProvider.obtain

    def custom_obtain(self, *, tenant_id, request, participant_scope=''):
        base = real_obtain(self, tenant_id=tenant_id, request=request, participant_scope=participant_scope)
        ctx = request.get('meeting') or {}
        if ctx.get('phase') == 'synthesis':
            case = request.get('case_file') or {}
            fact_id = next(
                i['item_id'] for g in (case.get('groups') or {}).values()
                for i in g.get('items') or []
                if i.get('item_id') and not str(i['item_id']).startswith(('meeting_action:', 'facts:meeting_action_'))
            )
            ev = dict(base.event_content or {})
            ev['synthesis'] = {
                'summary': 'Attempted one mixed action plus one valid return review',
                'outcome': 'actions_adopted',
                'proposals': [],
                'actions': [{
                    **_adopted_action(fact_id, source='sole-mixed-op'),
                    'source_refs': [fact_id, f'meeting_action:{t_prior}', unauth_fact, foreign_ticket],
                }],
                'action_reviews': [{
                    'action_id': t_prior, 'submitted_revision': 5, 'decision': 'return',
                    'reason': 'Add missing baseline numbers',
                    'acceptance_criterion': 'Prior criterion',
                    'evidence_refs': [{'artifact_id': 'n-prev-5'}],
                }],
            }
            return replace(base, event_content=ev)
        return base

    monkeypatch.setattr(HttpContributionProvider, 'obtain', custom_obtain)
    with output_routing_context(transport=owner, store_path=tmp_path / 'sole-mixed.json'):
        closed = meetings_mod.execute_persona_meeting(
            store=consultation_main.store, meeting_id=created['meeting_id'],
            tenant_id=TENANT, provider=provider)
    assert closed['status'] == 'closed'
    assert closed['outcome'] == 'completed_no_proposal'
    assert closed['synthesis']['outcome'] == 'completed_no_proposal'
    assert closed['synthesis']['actions'] == []
    assert closed['actions'] == []
    assert len([r for r in owner.requests if r[0] == 'POST']) == 0
    assert owner.tickets[t_prior]['action_state'] == 'returned'
    assert closed['action_review_dispatches'][0]['status'] == 'recorded'
    rej, = closed['synthesis']['rejected_actions']
    assert rej['reason'] == 'prior_submission_not_source_support'
    assert rej['source_action_id'] == 'sole-mixed-op'
    assert rej['prior_work_refs'] == [f'meeting_action:{t_prior}']
    assert rej['unscreened_ref_count'] == 2
    assert len(rej['valid_source_refs']) == 1
    assert rej['valid_source_refs'][0]['kind'] == 'meeting_case_item'
    assert rej['valid_source_refs'][0]['meeting_id'] == created['meeting_id']
    assert rej['valid_source_refs'][0]['case_file_id'] == closed['case_file']['case_file_id']
    assert rej['valid_source_refs'][0]['checksum'] == closed['case_file']['digest']
    serialized = json.dumps(rej)
    assert unauth_fact not in serialized and foreign_ticket not in serialized


def test_formal_flow_distinct_facts_with_same_prior_ticket_stay_distinct_in_adoption_and_round2_wait(
        stack, monkeypatch, tmp_path):
    """Two distinct legal facts paired with the same prior ticket produce distinct rejection records."""
    from dataclasses import replace

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    monkeypatch.setattr(meetings_mod, 'build_participant_pre_read', lambda **kwargs: [])
    monkeypatch.setattr(meetings_mod, '_participant_action_capability',
                        lambda tenant, pid, datasets=None: {
                            'persona_id': pid, 'status': 'allowed',
                            'can_receive_persona_action': True, 'allowed_deliverables': ['research_note'],
                        })
    t_prior = 'rt-action-02c80692d05b699eefcffe7e2a8ee4dc'
    owner = _ActionResearchBoundary()
    owner.tickets[t_prior] = {
        'ticket_id': t_prior, 'action_id': t_prior, 'tenant_id': TENANT,
        'owner': 'persona-alpha', 'assignee': 'persona-alpha', 'reviewer_id': 'consultation-svc',
        'action_state': 'submitted', 'revision': 5,
        '_source': (TENANT, 'mtg-prev', 'prev-1'),
        'meeting_action': {
            'meeting_id': 'mtg-prev', 'source_action_id': 'prev-1',
            'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha',
            'assignee_kind': 'persona', 'deliverable': 'Prior deliverable',
            'acceptance_criterion': 'Prior criterion', 'reviewer_id': 'consultation-svc',
        },
        'evidence_refs': [{'kind': 'research_note', 'artifact_id': 'n-prev-5', 'checksum': 'b' * 64, 'tenant_id': TENANT}],
        'lifecycle_history': [],
    }
    owner.notes['n-prev-5'] = {
        'note_id': 'n-prev-5', 'title': 'Prior note', 'body': 'Submitted note body',
        'source_refs': [], '_meeting_digest': 'b' * 64,
        '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': t_prior},
    }
    fact_a = 'facts:distinct-a'
    fact_b = 'facts:distinct-b'
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    stored = consultation_main.store.get_meeting(mid)
    stored['case_file'].setdefault('groups', {}).setdefault('facts', {'items': []})['items'].extend([
        {'item_id': fact_a, 'excerpt': 'Distinct pool observation A'},
        {'item_id': fact_b, 'excerpt': 'Distinct pool observation B'},
    ])
    stored['case_file']['groups']['facts']['items'].extend([
        {'item_id': 'facts:meeting_action_result:private-hidden', 'kind': 'meeting_action_result', 'visibility': 'private', 'excerpt': 'secret'},
        {'item_id': 'facts:meeting_action_result:foreign-tenant', 'kind': 'meeting_action_result', 'tenant_id': 'other-tenant', 'excerpt': 'foreign'},
        {'item_id': 'facts:meeting_action_result:denied-prior', 'kind': 'meeting_action_result', 'status': 'denied', 'excerpt': 'denied'},
        {'item_id': 'facts:meeting_action_result:public-visible', 'kind': 'meeting_action_result', 'excerpt': 'Public prior summary'},
    ])
    consultation_main.store.put_meeting(stored)

    cfg = stack['cfg']
    provider = HttpContributionProvider(endpoint=cfg.provider_url, bearer_token=cfg.provider_token,
        service_actor=cfg.provider_service_actor, timeout_seconds=cfg.timeout_seconds)
    real_obtain = HttpContributionProvider.obtain
    captured_prompts = []

    def custom_obtain(self, *, tenant_id, request, participant_scope=''):
        ctx = request.get('meeting') or {}
        if ctx.get('phase') == 'synthesis':
            captured_prompts.append(json.dumps(request))
        base = real_obtain(self, tenant_id=tenant_id, request=request, participant_scope=participant_scope)
        if ctx.get('phase') == 'synthesis':
            ev = dict(base.event_content or {})
            ev['synthesis'] = {
                'summary': 'Two distinct mixed facts, one valid sibling, one valid review',
                'outcome': 'actions_adopted',
                'proposals': [],
                'actions': [
                    {**_adopted_action(fact_a, source='mix-a'),
                     'source_refs': [
                         fact_a,
                         f'meeting_action:{t_prior}',
                         'facts:meeting_action_result:public-visible',
                         'facts:meeting_action_result:private-hidden',
                         'facts:meeting_action_result:foreign-tenant',
                         'facts:meeting_action_result:denied-prior',
                     ]},
                    {**_adopted_action(fact_b, source='mix-b'),
                     'source_refs': [fact_b, f'meeting_action:{t_prior}']},
                    _adopted_action(fact_a, source='valid-sibling'),
                ],
                'action_reviews': [{
                    'action_id': t_prior, 'submitted_revision': 5, 'decision': 'return',
                    'reason': 'Return with original note',
                    'acceptance_criterion': 'Prior criterion',
                    'evidence_refs': [{'artifact_id': 'n-prev-5'}],
                }],
            }
            return replace(base, event_content=ev)
        return base

    monkeypatch.setattr(HttpContributionProvider, 'obtain', custom_obtain)
    with output_routing_context(transport=owner, store_path=tmp_path / 'distinct-facts.json'):
        closed = meetings_mod.execute_persona_meeting(
            store=consultation_main.store, meeting_id=mid, tenant_id=TENANT, provider=provider)
    assert captured_prompts
    for secret in ('private-hidden', 'foreign-tenant', 'denied-prior'):
        assert secret not in captured_prompts[-1]
    assert 'facts:meeting_action_result:public-visible' in captured_prompts[-1]
    reloaded = consultation_main.store.get_meeting(mid)
    assert reloaded['status'] == 'closed'
    assert reloaded['outcome'] == 'actions_adopted'
    assert [a['source_action_id'] for a in reloaded['actions']] == ['valid-sibling']
    assert len([r for r in owner.requests if r[0] == 'POST']) == 1
    assert owner.tickets[t_prior]['action_state'] == 'returned'
    assert reloaded['action_review_dispatches'][0]['status'] == 'recorded'
    rej_a, rej_b = reloaded['synthesis']['rejected_actions']
    assert rej_a != rej_b
    assert rej_a['source_action_id'] == 'mix-a' and rej_b['source_action_id'] == 'mix-b'
    assert rej_a['valid_source_refs'][0]['artifact_id'] == fact_a
    assert rej_b['valid_source_refs'][0]['artifact_id'] == fact_b
    assert rej_a['prior_work_refs'] == [f'meeting_action:{t_prior}', 'facts:meeting_action_result:public-visible']
    assert rej_b['prior_work_refs'] == [f'meeting_action:{t_prior}']
    assert rej_a['unscreened_ref_count'] == 3
    for secret in ('private-hidden', 'foreign-tenant', 'denied-prior'):
        assert secret not in json.dumps(reloaded['synthesis']['rejected_actions'])

    # Round-2 wait_for_evidence through execute_persona_meeting AND direct helper.
    mid_wait = _open_chair_timing_meeting(stack, new_evidence=[])
    stored_wait = consultation_main.store.get_meeting(mid_wait)
    stored_wait['case_file'] = copy.deepcopy(stored['case_file'])
    consultation_main.store.put_meeting(stored_wait)

    def wait_obtain(self, *, tenant_id, request, participant_scope=''):
        base = real_obtain(self, tenant_id=tenant_id, request=request, participant_scope=participant_scope)
        ctx = request.get('meeting') or {}
        if ctx.get('phase') == 'round_chair' or ctx.get('round') == 2:
            ev = dict(base.event_content or {})
            ev['chair_decision'] = {
                'decision': 'wait_for_evidence',
                'reason': 'Wait with mixed prior refs including private/foreign/denied',
                'wait_for': {
                    'source_action_id': 'formal-wait-mix',
                    'question': 'Q formal wait',
                    'assignee': 'persona-alpha',
                    'assignee_kind': 'persona',
                    'acceptance_criterion': 'Crit',
                    'source_refs': [
                        fact_a,
                        f'meeting_action:{t_prior}',
                        'facts:meeting_action_result:public-visible',
                        'facts:meeting_action_result:private-hidden',
                        'facts:meeting_action_result:foreign-tenant',
                        'facts:meeting_action_result:denied-prior',
                    ],
                    'wait_seconds': 300,
                },
            }
            return replace(base, event_content=ev)
        return base

    monkeypatch.setattr(HttpContributionProvider, 'obtain', wait_obtain)
    with output_routing_context(transport=owner, store_path=tmp_path / 'distinct-facts-wait.json'):
        meetings_mod.execute_persona_meeting(
            store=consultation_main.store, meeting_id=mid_wait, tenant_id=TENANT, provider=provider)
    reloaded_wait = consultation_main.store.get_meeting(mid_wait)
    assert reloaded_wait.get('wait_decision_rejected')
    formal_w = reloaded_wait['wait_decision_rejected'][0]
    assert formal_w['source_action_id'] == 'formal-wait-mix'
    assert formal_w['rejected'][0]['valid_source_refs'][0]['artifact_id'] == fact_a
    assert formal_w['rejected'][0]['prior_work_refs'] == [
        f'meeting_action:{t_prior}',
        'facts:meeting_action_result:public-visible',
    ]
    assert formal_w['rejected'][0]['unscreened_ref_count'] == 3
    for secret in ('private-hidden', 'foreign-tenant', 'denied-prior'):
        assert secret not in json.dumps(reloaded_wait['wait_decision_rejected'])

    wait_meeting = {
        'tenant_id': TENANT, 'meeting_id': 'mtg-wait-distinct',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
        'case_file': copy.deepcopy(stored['case_file']),
        'prior_actions': [{'action_id': t_prior, 'ticket_id': t_prior, 'state': 'submitted'}],
        'participant_action_capabilities': [{
            'persona_id': 'persona-alpha', 'status': 'allowed',
            'can_receive_persona_action': True, 'allowed_deliverables': ['research_note'],
        }],
    }
    exec_allowed = meetings_mod._executable_action_source_ids(wait_meeting['case_file'], tenant=TENANT)
    for label, fid, extra in (
        (
            'wait-mix-a',
            fact_a,
            [
                'facts:meeting_action_result:public-visible',
                'facts:meeting_action_result:private-hidden',
                'facts:meeting_action_result:foreign-tenant',
                'facts:meeting_action_result:denied-prior',
            ],
        ),
        ('wait-mix-b', fact_b, []),
    ):
        res = meetings_mod._build_in_round_wait_state(
            meeting=wait_meeting,
            chair_decision={
                'decision': 'wait_for_evidence',
                'reason': f'Wait for {label}',
                'wait_for': {
                    'source_action_id': label, 'question': f'Q {label}',
                    'assignee': 'persona-alpha', 'assignee_kind': 'persona',
                    'acceptance_criterion': 'Crit', 'source_refs': [fid, f'meeting_action:{t_prior}', *extra],
                    'wait_seconds': 300,
                },
            },
            allowed_case_ids=exec_allowed, calls_made=2, max_calls=16,
        )
        assert res is None
    w_a, w_b = wait_meeting['wait_decision_rejected']
    assert w_a != w_b
    assert w_a['source_action_id'] == 'wait-mix-a' and w_b['source_action_id'] == 'wait-mix-b'
    assert w_a['rejected'][0]['valid_source_refs'][0]['artifact_id'] == fact_a
    assert w_b['rejected'][0]['valid_source_refs'][0]['artifact_id'] == fact_b
    assert w_a['rejected'][0]['prior_work_refs'] == [
        f'meeting_action:{t_prior}',
        'facts:meeting_action_result:public-visible',
    ]
    assert w_b['rejected'][0]['prior_work_refs'] == [f'meeting_action:{t_prior}']
    assert w_a['rejected'][0]['unscreened_ref_count'] == 3
    for secret in ('private-hidden', 'foreign-tenant', 'denied-prior'):
        assert secret not in json.dumps(wait_meeting['wait_decision_rejected'])


@pytest.mark.parametrize('mode', ['tail_page', 'multi_page'])
def test_source_detail_403_marks_evidence_failed_and_preserves_old_watermark_until_recovery(
        tmp_path, monkeypatch, mode):
    """Note GET 200 + source-verification ticket detail GET 403 must prevent watermark advance."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    monkeypatch.setattr(outputs, '_note_meeting_sources', lambda *args, **kwargs: [{'status': 'ok'}])
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    old_wm = '2026-12-10T00:00:00Z'
    out_tok = 'scope:rt-action-' + 'a' * 32
    rev_tok = 'scope:rt-action-' + 'b' * 32

    def make_accepted(tid: str, updated_at: str) -> dict[str, Any]:
        return {
            'ticket_id': tid, 'action_id': tid, 'tenant_id': TENANT,
            'owner': 'persona-alpha', 'assignee': 'persona-alpha',
            'reviewer_id': 'consultation-svc', 'action_state': 'accepted',
            'revision': 2, 'updated_at': updated_at,
            'meeting_action': {
                'meeting_id': 'mtg-src-1', 'source_action_id': f'src-{tid}',
                'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha',
                'assignee_kind': 'persona', 'deliverable': 'Deliverable',
                'acceptance_criterion': 'Criterion', 'reviewer_id': 'consultation-svc',
            },
            'evidence_refs': [{
                'kind': 'research_note', 'artifact_id': f'note-{tid}',
                'checksum': f'chk-{tid}', 'tenant_id': TENANT,
            }],
            'lifecycle_history': [],
        }

    t_1217 = make_accepted('rt-acc-1217', '2026-12-17T10:00:00Z')
    t_1219 = make_accepted('rt-acc-1219', '2026-12-19T10:00:00Z')
    state = {'detail_status': 403, 'seen_after': [], 'seen_out_tokens': []}

    def transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == '/api/research/tickets':
            action_state = q['action_state'][0]
            if 'returned' in action_state:
                state['seen_out_tokens'].append(q.get('page_token', [None])[0])
                return 200, {'data': [], 'page_info': {'next_page_token': out_tok}}
            if action_state == 'submitted':
                return 200, {'data': [], 'page_info': {'next_page_token': None}}
            state['seen_after'].append(q.get('updated_after', [None])[0])
            tok = q.get('page_token', [None])[0]
            if mode == 'tail_page':
                return 200, {'data': [t_1217], 'page_info': {'next_page_token': None}}
            if tok is None:
                return 200, {'data': [t_1217], 'page_info': {'next_page_token': rev_tok}}
            return 200, {'data': [t_1219], 'page_info': {'next_page_token': None}}
        if parsed.path.startswith('/api/research/tickets/'):
            tid = parsed.path.rsplit('/', 1)[1]
            if state['detail_status'] == 403 and tid == 'rt-acc-1217':
                return 403, {'detail': 'forbidden'}
            return 200, (t_1217 if tid == 'rt-acc-1217' else t_1219)
        if parsed.path.startswith('/api/research/notes/'):
            nid = parsed.path.rsplit('/', 1)[1]
            tid = nid.removeprefix('note-')
            return 200, {
                'note_id': nid, 'title': 'Note title', 'body': 'Preserved note body',
                'source_refs': [{'kind': 'meeting_case_item', 'artifact_id': 'facts:pool@1'}],
                '_meeting_digest': f'chk-{tid}',
                '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid},
            }
        raise AssertionError(f'unexpected GET {url}')

    store = ConsultationStore(str(tmp_path / f'wm-{mode}'))
    store.put_meeting_schedule({
        'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
        'meeting_series': series, 'action_review_watermark': old_wm, 'action_review_scan': {},
    })

    def run_once(mid: str, now_ts: datetime):
        monkeypatch.setattr(outputs, '_utc_now', lambda: now_ts)
        m = {
            'tenant_id': TENANT, 'meeting_id': mid, 'meeting_code': 'MT-1',
            'meeting_type': 'MT-1', 'meeting_series': series,
            'topic': 'Watermark 403 test', 'chair_persona_id': 'persona-alpha',
            'trace_id': f'tr-{mid}', 'participants': [{'persona_id': 'persona-alpha', 'trading': True}],
            'rounds': [], 'usage': {'calls': 0},
            'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
        }
        meetings_mod._restore_action_review_state(store, m)
        read = outputs.read_meeting_actions(m, transport=transport)
        m.update(
            prior_actions=read['items'],
            prior_action_evidence=read['evidence'],
            prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}},
        )
        meetings_mod._close_persona_meeting(
            store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused',
        )
        sched = store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)
        return read, sched

    r1, s1 = run_once('m1', datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc))
    assert r1['status'] == 'ok'
    assert r1['evidence'][0]['status'] == 'ok'
    assert r1['evidence'][0]['content']['body'] == 'Preserved note body'
    assert r1['evidence'][0]['source_status'] == 'unavailable'
    assert r1['items'][0]['evidence_available'] is False
    assert s1['action_review_watermark'] == old_wm
    assert s1['action_review_scan']['page_tokens']['outstanding'] == out_tok

    if mode == 'multi_page':
        assert s1['action_review_scan']['evidence_failed'] is True
        assert s1['action_review_scan']['page_tokens']['reviewed'] == rev_tok
        # Page 2 detail GET is 200 OK, yet sticky evidence_failed MUST still hold old watermark.
        r2, s2 = run_once('m2', datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc))
        assert r2['evidence'][0]['source_status'] == 'ok'
        assert r2['items'][0]['evidence_available'] is True
        assert s2['action_review_watermark'] == old_wm
        assert s2['action_review_scan']['started_at'] is None
        assert s2['action_review_scan']['evidence_failed'] is False
        assert s2['action_review_scan']['page_tokens'] == {'outstanding': out_tok}

    # Recovery pass with detail GET 200 advances watermark cleanly.
    state['detail_status'] = 200
    r_rec1, s_rec1 = run_once('m-rec-1', datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc))
    assert state['seen_after'][-1] == old_wm
    assert state['seen_out_tokens'][-1] == out_tok
    assert r_rec1['evidence'][0]['source_status'] == 'ok'
    assert r_rec1['items'][0]['evidence_available'] is True
    if mode == 'multi_page':
        assert s_rec1['action_review_watermark'] == old_wm
        assert s_rec1['action_review_scan']['evidence_failed'] is False
        _, s_final = run_once('m-rec-2', datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc))
    else:
        s_final = s_rec1
    assert s_final['action_review_watermark'] == '2026-12-28T00:00:00Z'


@pytest.mark.parametrize('mode', ['tail_page', 'multi_page'])
def test_evidence_omitted_prevents_watermark_advance_until_clean_reread(
        tmp_path, monkeypatch, mode):
    """When action_snapshot still drops evidence at 8192 B, watermark stays pinned until a clean pass."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    old_wm = '2026-12-20T00:00:00Z'
    out_tok = 'scope:rt-action-' + 'c' * 32
    rev_tok = 'scope:rt-action-' + 'd' * 32

    def make_accepted(tid: str, updated_at: str, criterion: str, reason: str, refs_count: int = 8) -> dict[str, Any]:
        return {
            'ticket_id': tid, 'action_id': tid, 'tenant_id': TENANT,
            'owner': 'persona-alpha', 'assignee': 'persona-alpha',
            'reviewer_id': 'consultation-svc', 'action_state': 'accepted',
            'revision': 2, 'updated_at': updated_at,
            'meeting_action': {
                'meeting_id': 'mtg-src-1', 'source_action_id': f'src-{tid}',
                'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha',
                'assignee_kind': 'persona', 'deliverable': 'Deliverable',
                'acceptance_criterion': criterion, 'reviewer_id': 'consultation-svc',
            },
            'review_decision': {
                'decision': 'accept', 'reason': reason, 'review_source': 'mtg-prev',
            },
            'evidence_refs': [{
                'kind': 'research_note', 'artifact_id': f'note-{tid}-{i}',
                'checksum': f'chk-{tid}-{i}', 'tenant_id': TENANT,
            } for i in range(refs_count)],
            'lifecycle_history': [],
        }

    t_small = make_accepted('rt-acc-small', '2026-12-27T11:00:00Z', 'Criterion', '驗' * 8, refs_count=1)
    state = {'criterion_text': '條' * 1100, 'seen_after': [], 'seen_out_tokens': []}

    def transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == '/api/research/tickets':
            action_state = q['action_state'][0]
            if 'returned' in action_state:
                state['seen_out_tokens'].append(q.get('page_token', [None])[0])
                return 200, {'data': [], 'page_info': {'next_page_token': out_tok}}
            if action_state == 'submitted':
                return 200, {'data': [], 'page_info': {'next_page_token': None}}
            state['seen_after'].append(q.get('updated_after', [None])[0])
            tok = q.get('page_token', [None])[0]
            first_ticket = make_accepted(
                'rt-acc-big', '2026-12-27T10:00:00Z', state['criterion_text'], '驗' * 8, refs_count=8,
            )
            if mode == 'tail_page':
                return 200, {'data': [first_ticket], 'page_info': {'next_page_token': None}}
            if tok is None:
                return 200, {'data': [first_ticket], 'page_info': {'next_page_token': rev_tok}}
            return 200, {'data': [t_small], 'page_info': {'next_page_token': None}}
        if parsed.path.startswith('/api/research/notes/'):
            nid = parsed.path.rsplit('/', 1)[1]
            suffix = nid.removeprefix('note-')
            tid = suffix.rsplit('-', 1)[0]
            return 200, {
                'note_id': nid, 'title': 'Note title', 'body': 'Clean note body',
                'source_refs': [],
                '_meeting_digest': f'chk-{suffix}',
                '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid},
            }
        raise AssertionError(f'unexpected GET {url}')

    store = ConsultationStore(str(tmp_path / f'wm-omit-{mode}'))
    store.put_meeting_schedule({
        'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
        'meeting_series': series, 'action_review_watermark': old_wm, 'action_review_scan': {},
    })

    def run_once(mid: str, now_ts: datetime):
        monkeypatch.setattr(outputs, '_utc_now', lambda: now_ts)
        m = {
            'tenant_id': TENANT, 'meeting_id': mid, 'meeting_code': 'MT-1',
            'meeting_type': 'MT-1', 'meeting_series': series,
            'topic': 'Watermark omitted test', 'chair_persona_id': 'persona-alpha',
            'trace_id': f'tr-{mid}', 'participants': [{'persona_id': 'persona-alpha', 'trading': True}],
            'rounds': [], 'usage': {'calls': 0},
            'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
        }
        meetings_mod._restore_action_review_state(store, m)
        read = outputs.read_meeting_actions(m, transport=transport)
        m.update(
            prior_actions=read['items'],
            prior_action_evidence=read['evidence'],
            prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}},
        )
        meetings_mod._close_persona_meeting(
            store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused',
        )
        sched = store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)
        return read, sched

    r1, s1 = run_once('m1', datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc))
    assert r1['status'] == 'ok'
    assert r1['items'][0]['evidence_omitted'] is True
    assert r1['items'][0]['evidence_refs'] == []
    assert r1['items'][0]['evidence_available'] is False
    assert r1['evidence'] == []
    assert r1['items'][0]['acceptance_criterion'] == '條' * 1100
    assert len(json.dumps(r1['items'][0], ensure_ascii=True).encode()) <= outputs.ACTION_SNAPSHOT_MAX_BYTES
    assert s1['action_review_watermark'] == old_wm
    assert s1['action_review_scan']['page_tokens']['outstanding'] == out_tok

    if mode == 'multi_page':
        assert s1['action_review_scan']['evidence_failed'] is True
        assert s1['action_review_scan']['page_tokens']['reviewed'] == rev_tok
        # Page 2 has a clean criterion and short reason, yet sticky evidence_failed MUST still hold old_wm.
        r2, s2 = run_once('m2', datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc))
        assert r2['items'][0].get('evidence_omitted') is not True
        assert r2['items'][0]['evidence_available'] is True
        assert len(r2['evidence']) == 1
        assert s2['action_review_watermark'] == old_wm
        assert s2['action_review_scan']['started_at'] is None
        assert s2['action_review_scan']['evidence_failed'] is False
        assert s2['action_review_scan']['page_tokens'] == {'outstanding': out_tok}

    # Clean re-read with normal criterion reads all 8 notes and advances watermark cleanly.
    state['criterion_text'] = 'Criterion'
    r_rec1, s_rec1 = run_once('m-rec-1', datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc))
    assert state['seen_after'][-1] == old_wm
    assert state['seen_out_tokens'][-1] == out_tok
    assert r_rec1['pages']['reviewed']['returned'] == 1
    assert r_rec1['items'][0].get('evidence_omitted') is not True
    assert r_rec1['items'][0]['evidence_available'] is True
    assert len(r_rec1['evidence']) == 8
    if mode == 'multi_page':
        assert s_rec1['action_review_watermark'] == old_wm
        assert s_rec1['action_review_scan']['evidence_failed'] is False
        _, s_final = run_once('m-rec-2', datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc))
    else:
        s_final = s_rec1
    assert s_final['action_review_watermark'] == '2026-12-29T00:00:00Z'


@pytest.mark.parametrize('prose_field', ['review_decision', 'input_request'])
def test_long_prose_accepted_ticket_preserves_evidence_and_advances_watermark(
        tmp_path, monkeypatch, prose_field):
    """Immutable accepted ticket with 1400-char CJK reason keeps full refs and advances watermark."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    old_wm = '2026-12-20T00:00:00Z'
    out_tok = 'scope:rt-action-' + 'e' * 32
    tid = f'rt-acc-{prose_field}'
    note_id = f'note-{tid}'
    ref = {'kind': 'research_note', 'artifact_id': note_id, 'checksum': f'chk-{tid}', 'tenant_id': TENANT}
    ticket = {
        'ticket_id': tid, 'action_id': tid, 'tenant_id': TENANT,
        'owner': 'persona-alpha', 'assignee': 'persona-alpha',
        'reviewer_id': 'consultation-svc', 'action_state': 'accepted',
        'revision': 2, 'updated_at': '2026-12-27T10:00:00Z',
        'meeting_action': {
            'meeting_id': 'mtg-src-1', 'source_action_id': f'src-{tid}',
            'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha',
            'assignee_kind': 'persona', 'deliverable': 'Deliverable',
            'acceptance_criterion': 'Criterion', 'reviewer_id': 'consultation-svc',
        },
        'review_decision': {
            'decision': 'accept',
            'reason': '驗' * 1400 if prose_field == 'review_decision' else 'ok',
            'review_source': 'mtg-prev',
            'submission_revision': 1,
        },
        'input_request': (
            None
            if prose_field != 'input_request'
            else {'reason': '缺' * 1400, 'human_actor_id': 'operator', 'requested_at': '2026-12-26T12:00:00Z'}
        ),
        'evidence_refs': [ref],
        'lifecycle_history': [],
    }
    def transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == '/api/research/tickets':
            action_state = q['action_state'][0]
            if 'returned' in action_state:
                return 200, {'data': [], 'page_info': {'next_page_token': out_tok}}
            if action_state == 'submitted':
                return 200, {'data': [], 'page_info': {'next_page_token': None}}
            updated_after = q.get('updated_after', [None])[0]
            if updated_after and updated_after > ticket['updated_at']:
                return 200, {'data': [], 'page_info': {'next_page_token': None}}
            return 200, {'data': [ticket], 'page_info': {'next_page_token': None}}
        if parsed.path == f'/api/research/notes/{note_id}':
            return 200, {
                'note_id': note_id, 'title': 'Note title', 'body': 'Immutable accepted note body',
                'source_refs': [],
                '_meeting_digest': f'chk-{tid}',
                '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid},
            }
        raise AssertionError(f'unexpected GET {url}')

    store = ConsultationStore(str(tmp_path / f'wm-prose-{prose_field}'))
    store.put_meeting_schedule({
        'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
        'meeting_series': series, 'action_review_watermark': old_wm, 'action_review_scan': {},
    })

    def run_once(mid: str, now_ts: datetime):
        monkeypatch.setattr(outputs, '_utc_now', lambda: now_ts)
        m = {
            'tenant_id': TENANT, 'meeting_id': mid, 'meeting_code': 'MT-1',
            'meeting_type': 'MT-1', 'meeting_series': series,
            'topic': 'Long prose accepted test', 'chair_persona_id': 'persona-alpha',
            'trace_id': f'tr-{mid}', 'participants': [{'persona_id': 'persona-alpha', 'trading': True}],
            'rounds': [], 'usage': {'calls': 0},
            'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
        }
        meetings_mod._restore_action_review_state(store, m)
        read = outputs.read_meeting_actions(m, transport=transport)
        m.update(
            prior_actions=read['items'],
            prior_action_evidence=read['evidence'],
            prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}},
        )
        meetings_mod._close_persona_meeting(
            store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused',
        )
        sched = store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)
        return read, sched

    r1, s1 = run_once('m1', datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc))
    assert r1['status'] == 'ok'
    assert r1['pages']['reviewed']['returned'] == 1
    item = r1['items'][0]
    assert item.get('evidence_omitted') is not True
    assert item['evidence_available'] is True
    assert item['evidence_refs'] == [ref]
    assert len(r1['evidence']) == 1
    assert r1['evidence'][0]['status'] == 'ok'
    assert r1['evidence'][0]['content']['body'] == 'Immutable accepted note body'
    assert 'reason' not in item[prose_field]
    assert item[prose_field]['reason_omitted'] is True
    if prose_field == 'input_request':
        assert item['review_decision']['reason'] == 'ok'
        assert 'reason_omitted' not in item['review_decision']
    assert len(json.dumps(item, ensure_ascii=True).encode()) <= outputs.ACTION_SNAPSHOT_MAX_BYTES
    assert s1['action_review_watermark'] == '2026-12-28T00:00:00Z'
    assert s1['action_review_scan']['page_tokens'] == {'outstanding': out_tok}

    # Repeated subsequent meetings see 0 reviewed items and keep the watermark steady.
    for idx in (2, 3, 4):
        rn, sn = run_once(f'm{idx}', datetime(2026, 12, 28, idx, 0, tzinfo=timezone.utc))
        assert rn['pages']['reviewed']['returned'] == 0
        assert sn['action_review_watermark'] == f'2026-12-28T0{idx}:00:00Z'


def test_padded_chair_new_evidence_item_id_matches_exact_frozen_id(tmp_path):
    """Exact frozen item_id with surrounding whitespace stays resolvable; stripped rewrite is refused."""
    from services.consultation import meeting_outputs as outputs

    padded_id = ' facts:late '
    stripped_id = 'facts:late'
    clean_id = 'facts:clean'
    t_prior = 'rt-action-978778a2e816de5292558b64c31fb79e'
    store = ConsultationStore(str(tmp_path / 'padded-ev'))
    digest = 'e' * 64
    base_meeting = {
        'meeting_id': 'mtg-padded-ev',
        'tenant_id': TENANT,
        'meeting_type': 'MT-1',
        'meeting_code': 'MT-1',
        'meeting_series': {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'},
        'chair_persona_id': 'persona-alpha',
        'status': 'in_round',
        'round': 2,
        'rounds': [{'round': 1, 'positions': []}, {'round': 2, 'positions': []}],
        'case_file': {
            'case_file_id': 'cf-padded',
            'digest': digest,
            'tenant_id': TENANT,
            'groups': {
                'facts': {'items': [{'item_id': clean_id, 'excerpt': 'Clean control excerpt'}]},
                'evidence': {'items': []},
                'meeting_actions': {'items': [{
                    'item_id': f'meeting_action:{t_prior}',
                    'source_id': t_prior,
                    'source_kind': 'meeting_action',
                    'excerpt': 'Prior action context',
                }]},
            },
        },
        'case_file_items': [{'item_id': clean_id, 'excerpt': 'Clean control excerpt'}],
        'prior_actions': [{'action_id': t_prior, 'ticket_id': t_prior, 'state': 'open'}],
        'participant_action_capabilities': [{
            'persona_id': 'persona-alpha', 'status': 'allowed',
            'can_receive_persona_action': True, 'allowed_deliverables': ['research_note'],
        }],
    }
    store.put_meeting(base_meeting)

    updated = meetings_mod.record_chair_new_evidence(
        store=store,
        tenant_id=TENANT,
        meeting_id='mtg-padded-ev',
        chair_persona_id='persona-alpha',
        evidence_items=[{'item_id': padded_id, 'excerpt': 'Late padded evidence excerpt'}],
    )
    (
        screened_case,
        _screened_items,
        _elig,
        _wh_prim,
        _wh_sec,
        blocked,
        _reasons,
    ) = meetings_mod._screen_formal_case_detailed(
        case_file=updated['case_file'],
        case_file_items=updated['case_file_items'],
        meeting=updated,
        tenant_id=TENANT,
        search_cache={},
    )
    exec_allowed = meetings_mod._executable_action_source_ids(screened_case, tenant=TENANT)
    assert padded_id in exec_allowed
    assert clean_id in exec_allowed
    assert stripped_id not in exec_allowed

    # Formal adoption: stripped rewrite is refused; exact padded ID and clean control resolve cleanly.
    raw_actions = [
        _adopted_action(stripped_id, source='rewritten'),
        _adopted_action(padded_id, source='exact-padded'),
        _adopted_action(clean_id, source='clean-control'),
        {**_adopted_action(stripped_id, source='mixed-rewritten'),
         'source_refs': [stripped_id, f'meeting_action:{t_prior}']},
        {**_adopted_action(padded_id, source='mixed-exact-padded'),
         'source_refs': [padded_id, f'meeting_action:{t_prior}']},
    ]
    actions, _reviews, rejected = meetings_mod._validate_adopted_actions(
        {'actions': raw_actions},
        updated,
        exec_allowed,
        screened_case_file=screened_case,
        blocked_aliases=blocked,
    )
    assert [a['source_action_id'] for a in actions] == ['exact-padded', 'clean-control']
    assert actions[0]['source_refs'] == [padded_id]
    assert actions[1]['source_refs'] == [clean_id]
    for adopted in actions:
        for ref in adopted['source_refs']:
            resolved = outputs.public_meeting_source(updated, ref, TENANT, persona_reader=True)
            assert resolved['artifact_id'] == ref
    with pytest.raises(ValueError, match='meeting_source_not_resolved'):
        outputs.public_meeting_source(updated, stripped_id, TENANT, persona_reader=True)

    assert rejected == [
        {'index': 0, 'reason': 'invalid_action_source_refs'},
        {
            'index': 3,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'mixed-rewritten',
            'valid_source_refs': [],
            'prior_work_refs': [f'meeting_action:{t_prior}'],
            'unscreened_ref_count': 1,
        },
        {
            'index': 4,
            'reason': 'prior_submission_not_source_support',
            'source_action_id': 'mixed-exact-padded',
            'valid_source_refs': [{
                'kind': 'meeting_case_item',
                'artifact_id': padded_id,
                'meeting_id': 'mtg-padded-ev',
                'case_file_id': 'cf-padded',
                'checksum': digest,
            }],
            'prior_work_refs': [f'meeting_action:{t_prior}'],
        },
    ]

    # Round-2 wait: rewritten stripped ID rejected; mixed rewritten yields empty valid_source_refs;
    # mixed exact padded yields resolvable provenance; exact padded wait dispatches using exact ID.
    wait_meeting = copy.deepcopy(updated)
    for label, refs, expected_valid, expected_unscreened in (
        ('wait-mixed-rewritten', [stripped_id, f'meeting_action:{t_prior}'], [], 1),
        ('wait-mixed-padded', [padded_id, f'meeting_action:{t_prior}'], [padded_id], None),
    ):
        res = meetings_mod._build_in_round_wait_state(
            meeting=wait_meeting,
            chair_decision={
                'decision': 'wait_for_evidence',
                'reason': f'Wait {label}',
                'wait_for': {
                    'source_action_id': label,
                    'question': f'Q {label}',
                    'assignee': 'persona-alpha',
                    'assignee_kind': 'persona',
                    'acceptance_criterion': 'Crit',
                    'source_refs': refs,
                    'wait_seconds': 300,
                },
            },
            allowed_case_ids=exec_allowed,
            calls_made=2,
            max_calls=16,
            screened_case_file=screened_case,
            blocked_aliases=blocked,
        )
        assert res is None
        entry = wait_meeting['wait_decision_rejected'][-1]['rejected'][0]
        assert [r['artifact_id'] for r in entry['valid_source_refs']] == expected_valid
        if expected_unscreened is not None:
            assert entry['unscreened_ref_count'] == expected_unscreened
        else:
            assert 'unscreened_ref_count' not in entry
            assert outputs.public_meeting_source(updated, entry['valid_source_refs'][0]['artifact_id'], TENANT)['artifact_id'] == padded_id

    res_rewritten = meetings_mod._build_in_round_wait_state(
        meeting=wait_meeting,
        chair_decision={
            'decision': 'wait_for_evidence',
            'reason': 'Wait rewritten',
            'wait_for': {
                'source_action_id': 'wait-rewritten-only',
                'question': 'Q rewritten',
                'assignee': 'persona-alpha',
                'assignee_kind': 'persona',
                'acceptance_criterion': 'Crit',
                'source_refs': [stripped_id],
                'wait_seconds': 300,
            },
        },
        allowed_case_ids=exec_allowed,
        calls_made=2,
        max_calls=16,
        screened_case_file=screened_case,
        blocked_aliases=blocked,
    )
    assert res_rewritten is None
    assert wait_meeting['wait_decision_rejected'][-1]['rejected'] == [
        {'index': 0, 'reason': 'invalid_action_source_refs'}
    ]

    seen_dispatches: list[dict[str, Any]] = []
    with pytest.MonkeyPatch.context() as mp:
        def fake_dispatch(view):
            seen_dispatches.extend(view['synthesis']['actions'])
            return [{**view['synthesis']['actions'][0], 'ticket_id': 'rt-wait-exact-1'}]

        mp.setattr(outputs, 'dispatch_meeting_actions', fake_dispatch)
        res_exact = meetings_mod._build_in_round_wait_state(
            meeting=wait_meeting,
            chair_decision={
                'decision': 'wait_for_evidence',
                'reason': 'Wait exact padded',
                'wait_for': {
                    'source_action_id': 'wait-exact-padded',
                    'question': 'Q exact padded',
                    'assignee': 'persona-alpha',
                    'assignee_kind': 'persona',
                    'acceptance_criterion': 'Crit',
                    'source_refs': [padded_id],
                    'wait_seconds': 300,
                },
            },
            allowed_case_ids=exec_allowed,
            calls_made=2,
            max_calls=16,
            screened_case_file=screened_case,
            blocked_aliases=blocked,
        )
    assert res_exact is not None and res_exact['ticket_id'] == 'rt-wait-exact-1'
    assert seen_dispatches[0]['source_refs'] == [padded_id]
    assert outputs.public_meeting_source(updated, seen_dispatches[0]['source_refs'][0], TENANT)['artifact_id'] == padded_id


@pytest.mark.parametrize('lane,named', [
    ('submitted', False),
    ('submitted', True),
    ('outstanding', False),
    ('reviewed', False),
])
def test_projection_overflow_preserves_continuation_and_holds_watermark(
        tmp_path, monkeypatch, lane, named):
    """Per-ticket 8192 B projection overflow must not starve following tickets or advance watermark."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    old_wm = '2026-12-20T00:00:00Z'
    state_map = {
        'outstanding': 'open',
        'submitted': 'submitted',
        'reviewed': 'accepted',
    }
    ticket_state = state_map[lane]
    tid_big = 'rt-action-' + '1' * 32
    tid_small = 'rt-action-' + '2' * 32
    next_tok = f'scope:{tid_small}'

    def make_ticket(tid: str, criterion: str, note_id: str | None) -> dict[str, Any]:
        refs = [] if note_id is None else [{
            'kind': 'research_note', 'artifact_id': note_id,
            'checksum': f'chk-{note_id}', 'tenant_id': TENANT,
        }]
        return {
            'ticket_id': tid, 'action_id': tid, 'tenant_id': TENANT,
            'owner': 'persona-alpha', 'assignee': 'persona-alpha',
            'reviewer_id': 'consultation-svc', 'action_state': ticket_state,
            'revision': 1 if lane == 'outstanding' else 2,
            'updated_at': '2026-12-27T10:00:00Z',
            'meeting_action': {
                'meeting_id': 'mtg-src-1', 'source_action_id': f'src-{tid}',
                'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha',
                'assignee_kind': 'persona', 'deliverable': 'deliverable',
                'acceptance_criterion': criterion, 'reviewer_id': 'consultation-svc',
            },
            'evidence_refs': refs,
            'lifecycle_history': [],
        }

    t_big = make_ticket(tid_big, '核' * 1280, None if lane == 'outstanding' else 'note-big')
    t_small = make_ticket(tid_small, '核' * 8, None if lane == 'outstanding' else 'note-small')
    lane_states_seen: list[str] = []

    def transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == f'/api/research/tickets/{tid_big}':
            return 200, copy.deepcopy(t_big)
        if parsed.path == '/api/research/tickets':
            action_state = q['action_state'][0]
            lane_states_seen.append(action_state)
            target = (
                'outstanding' if 'returned' in action_state
                else 'submitted' if action_state == 'submitted'
                else 'reviewed'
            )
            if target != lane:
                return 200, {'data': [], 'page_info': {'next_page_token': None}}
            tok = q.get('page_token', [None])[0]
            if tok is None:
                return 200, {'data': [copy.deepcopy(t_big)], 'page_info': {'next_page_token': next_tok}}
            assert tok == next_tok
            return 200, {'data': [copy.deepcopy(t_small)], 'page_info': {'next_page_token': None}}
        if parsed.path == '/api/research/notes/note-small':
            return 200, {
                'note_id': 'note-small', 'title': 'Small', 'body': 'Compact evidence body',
                'source_refs': [], '_meeting_digest': 'chk-note-small',
                '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid_small},
            }
        raise AssertionError(f'unexpected GET {url}')

    store = ConsultationStore(str(tmp_path / f'proj-overflow-{lane}-{named}'))
    store.put_meeting_schedule({
        'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
        'meeting_series': series, 'action_review_watermark': old_wm, 'action_review_scan': {},
    })

    def run_once(mid: str, hour: int):
        monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 12, 28, hour, 0, tzinfo=timezone.utc))
        m: dict[str, Any] = {
            'tenant_id': TENANT, 'meeting_id': mid, 'meeting_code': 'MT-1',
            'meeting_type': 'MT-1', 'meeting_series': series,
            'topic': 'Overflow neighbor test', 'chair_persona_id': 'persona-alpha',
            'trace_id': f'tr-{mid}', 'participants': [{'persona_id': 'persona-alpha', 'trading': True}],
            'rounds': [], 'usage': {'calls': 0},
            'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
        }
        if named:
            m.update(continue_ticket_id=tid_big, submission_revision=t_big['revision'])
        meetings_mod._restore_action_review_state(store, m)
        lane_states_seen.clear()
        read = outputs.read_meeting_actions(m, transport=transport)
        assert len(lane_states_seen) == 3
        m.update(
            prior_actions=read['items'],
            prior_action_evidence=read['evidence'],
            prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}},
        )
        meetings_mod._close_persona_meeting(
            store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused',
        )
        sched = store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)
        return read, sched

    r1, s1 = run_once('m1', 0)
    assert r1['status'] != 'ok'
    assert r1['pages'][lane]['status'] == 'degraded'
    assert r1['pages'][lane]['reason'] == 'research_ticket_projection_exceeds_budget'
    assert r1['pages'][lane]['has_more'] is True
    assert r1['pages'][lane]['next_page_token'] == next_tok
    assert r1['pages'][lane]['returned'] == 0
    assert r1['pages'][lane]['unread_tickets'] == [{
        'ticket_id': tid_big,
        'state': ticket_state,
        'revision': t_big['revision'],
        'reason': 'research_ticket_projection_exceeds_budget',
    }]
    assert '核' not in json.dumps(r1['pages'][lane]['unread_tickets'], ensure_ascii=False)
    assert r1['items'] == []
    assert s1['action_review_scan']['page_tokens'][lane] == next_tok
    if lane == 'reviewed':
        assert s1['action_review_watermark'] == old_wm
        assert s1['action_review_scan']['evidence_failed'] is True
    if named:
        assert r1['named_original'] == {
            'ticket_id': tid_big,
            'expected_revision': t_big['revision'],
            'revision': t_big['revision'],
            'status': 'unavailable',
            'reason': 'research_ticket_projection_exceeds_budget',
        }
    # Chair cannot review or accept the unread oversized ticket.
    if lane == 'submitted':
        _, revs, rej = meetings_mod._validate_adopted_actions(
            {'action_reviews': [{
                'action_id': tid_big, 'decision': 'accept', 'reason': 'Must fail',
                'submitted_revision': t_big['revision'],
                'evidence_refs': t_big['evidence_refs'],
            }]},
            {'prior_actions': r1['items'], 'prior_action_evidence': r1['evidence']},
            set(),
        )
        assert not revs
        assert rej[0]['detail'] == 'not_the_submitted_revision'

    r2, s2 = run_once('m2', 1)
    assert r2['pages'][lane]['status'] == 'ok'
    assert [i['ticket_id'] for i in r2['items']] == [tid_small]
    if lane != 'outstanding':
        assert r2['items'][0]['evidence_available'] is True
    assert len(json.dumps(r2['items'][0], ensure_ascii=True).encode()) <= outputs.ACTION_SNAPSHOT_MAX_BYTES
    assert lane not in (s2.get('action_review_scan', {}).get('page_tokens') or {})
    if lane == 'reviewed':
        assert s2['action_review_watermark'] == old_wm
        assert s2['action_review_scan'] == {}
    if named:
        assert r2['named_original']['status'] == 'unavailable'
        assert r2['named_original']['reason'] == 'research_ticket_projection_exceeds_budget'
        assert r2['named_original']['ticket_id'] == tid_big
        assert not any(i.get('named_original') for i in r2['items'])
        assert r2['status'] == 'degraded'
        assert s2['action_review_watermark'] == old_wm

    r3, s3 = run_once('m3', 2)
    assert r3['pages'][lane]['status'] == 'degraded'
    assert s3['action_review_scan']['page_tokens'][lane] == next_tok
    r4, s4 = run_once('m4', 3)
    assert [i['ticket_id'] for i in r4['items']] == [tid_small]
    if lane == 'reviewed':
        assert s3['action_review_watermark'] == old_wm
        assert s4['action_review_watermark'] == old_wm


@pytest.mark.parametrize('other_lane_error', [False, True])
def test_degraded_reviewed_tail_page_resets_pass_only_when_other_lanes_validated(
        tmp_path, monkeypatch, other_lane_error):
    """Tail-page degraded reviewed holds watermark; resets scan only if other lanes returned valid pages."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    old_wm = '2026-12-20T00:00:00Z'
    out_tok = 'scope:rt-action-' + 'c' * 32
    tid_big = 'rt-action-' + '9' * 32
    t_big = {
        'ticket_id': tid_big, 'action_id': tid_big, 'tenant_id': TENANT,
        'owner': 'persona-alpha', 'assignee': 'persona-alpha',
        'reviewer_id': 'consultation-svc', 'action_state': 'accepted',
        'revision': 2, 'updated_at': '2026-12-27T10:00:00Z',
        'meeting_action': {
            'meeting_id': 'mtg-src-1', 'source_action_id': 'src-big',
            'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha',
            'assignee_kind': 'persona', 'deliverable': 'deliverable',
            'acceptance_criterion': '核' * 1280, 'reviewer_id': 'consultation-svc',
        },
        'evidence_refs': [],
        'lifecycle_history': [],
    }

    def transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        action_state = q['action_state'][0]
        if 'returned' in action_state:
            if other_lane_error:
                return 503, {}
            return 200, {'data': [], 'page_info': {'next_page_token': out_tok}}
        if action_state == 'submitted':
            return 200, {'data': [], 'page_info': {'next_page_token': None}}
        return 200, {'data': [copy.deepcopy(t_big)], 'page_info': {'next_page_token': None}}

    store = ConsultationStore(str(tmp_path / f'tail-deg-{other_lane_error}'))
    store.put_meeting_schedule({
        'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
        'meeting_series': series, 'action_review_watermark': old_wm,
        'action_review_scan': {'started_at': '2026-12-27T00:00:00Z', 'page_tokens': {'outstanding': out_tok},
                               'completed_lanes': [], 'evidence_failed': False},
    })
    monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc))
    m: dict[str, Any] = {
        'tenant_id': TENANT, 'meeting_id': 'm-tail-deg', 'meeting_code': 'MT-1',
        'meeting_type': 'MT-1', 'meeting_series': series,
        'topic': 'Tail degraded', 'chair_persona_id': 'persona-alpha',
        'trace_id': 'tr-tail-deg', 'participants': [{'persona_id': 'persona-alpha', 'trading': True}],
        'rounds': [], 'usage': {'calls': 0},
        'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
    }
    meetings_mod._restore_action_review_state(store, m)
    read = outputs.read_meeting_actions(m, transport=transport)
    m.update(
        prior_actions=read['items'],
        prior_action_evidence=read['evidence'],
        prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}},
    )
    meetings_mod._close_persona_meeting(
        store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused',
    )
    sched = store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)
    assert sched['action_review_watermark'] == old_wm
    if other_lane_error:
        assert sched['action_review_scan']['started_at'] == '2026-12-27T00:00:00Z'
        assert sched['action_review_scan']['evidence_failed'] is True
        assert sched['action_review_scan']['page_tokens'] == {'outstanding': out_tok}
    else:
        assert sched['action_review_scan']['started_at'] is None
        assert sched['action_review_scan']['evidence_failed'] is False
        assert sched['action_review_scan']['page_tokens'] == {'outstanding': out_tok}


@pytest.mark.parametrize('failure_mode', ['http_503', 'foreign_tenant_receipt'])
def test_whole_page_failure_never_advances_cursor_or_emits_unread_tickets(
        tmp_path, monkeypatch, failure_mode):
    """Whole-page transport or tenant receipt failures must not trust next_page_token."""
    from services.consultation import meeting_outputs as outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    old_wm = '2026-12-20T00:00:00Z'
    prev_tok = 'scope:rt-action-' + 'a' * 32
    bad_next_tok = 'scope:rt-action-' + 'b' * 32

    def transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if q['action_state'][0] != 'submitted':
            return 200, {'data': [], 'page_info': {'next_page_token': None}}
        if failure_mode == 'http_503':
            return 503, {}
        return 200, {
            'data': [{
                'ticket_id': 'rt-action-' + 'f' * 32, 'tenant_id': 'foreign-tenant',
                'owner': 'persona-alpha', 'action_state': 'submitted', 'revision': 1,
                'meeting_action': {**series, 'meeting_id': 'mtg-foreign', 'assignee_kind': 'persona'},
            }],
            'page_info': {'next_page_token': bad_next_tok},
        }

    store = ConsultationStore(str(tmp_path / f'whole-fail-{failure_mode}'))
    store.put_meeting_schedule({
        'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
        'meeting_series': series, 'action_review_watermark': old_wm,
        'action_review_scan': {'started_at': '2026-12-27T00:00:00Z',
                               'page_tokens': {'submitted': prev_tok},
                               'completed_lanes': [], 'evidence_failed': False},
    })
    m: dict[str, Any] = {
        'tenant_id': TENANT, 'meeting_id': 'm-whole-fail', 'meeting_code': 'MT-1',
        'meeting_type': 'MT-1', 'meeting_series': series,
        'topic': 'Whole page failure', 'chair_persona_id': 'persona-alpha',
        'trace_id': 'tr-whole-fail', 'participants': [{'persona_id': 'persona-alpha', 'trading': True}],
        'rounds': [], 'usage': {'calls': 0},
        'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
    }
    meetings_mod._restore_action_review_state(store, m)
    read = outputs.read_meeting_actions(m, transport=transport)
    assert read['pages']['submitted']['status'] == 'unavailable'
    assert 'unread_tickets' not in read['pages']['submitted']
    assert 'next_page_token' not in read['pages']['submitted']
    m.update(
        prior_actions=read['items'],
        prior_action_evidence=read['evidence'],
        prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}},
    )
    meetings_mod._close_persona_meeting(
        store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused',
    )
    sched = store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)
    assert sched['action_review_watermark'] == old_wm
    assert sched['action_review_scan']['page_tokens']['submitted'] == prev_tok


@pytest.mark.parametrize('chars', [8, 1280])
def test_waited_ticket_projection_overflow_stays_waiting_then_closes_once_at_deadline(
        stack, monkeypatch, chars):
    """Overflowing waited ticket stays waiting before deadline and closes once as timed_out after deadline."""
    import time
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone
    from services.consultation import meeting_outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-wait-overflow-secret-12345')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    tid = 'rt-action-' + 'e' * 32
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    chk = 'chk-wait-ovf'
    aid = 'note-wait-ovf'
    ticket_ready: dict[str, Any] = {'value': False, 'submitted_at': None}
    patched: list[str] = []

    def fake_action_request(method, path, tenant, body=None, *, transport=None, key=None):
        if method == 'PATCH':
            patched.append(path)
            return {
                'ticket_id': tid, 'tenant_id': TENANT, 'owner': 'persona-alpha',
                'action_state': 'accepted', 'revision': 6,
                'meeting_action': {
                    'meeting_id': 'mtg-earlier', 'source_action_id': 'src-wait',
                    **series, 'assignee_kind': 'persona',
                    'deliverable': 'Compare alternatives',
                    'acceptance_criterion': '核' * chars,
                    'reviewer_id': 'consultation-svc', 'next_review': 'next weekly review',
                    'source_refs': ['facts:source'],
                },
                'review_decision': {
                    'decision': 'accept', 'review_source': body['patch']['review_source'],
                    'submission_revision': 5, 'reason': body['patch']['reason'],
                },
                'evidence_refs': [{'kind': 'research_note', 'artifact_id': aid, 'checksum': chk, 'tenant_id': TENANT}],
            }
        assert method == 'GET'
        if path.startswith('/api/research/tickets?'):
            return {'data': [], 'page_info': {'next_page_token': None}}
        if path.endswith(f'/tickets/{tid}'):
            return {
                'ticket_id': tid, 'tenant_id': TENANT, 'owner': 'persona-alpha',
                'action_state': 'submitted' if ticket_ready['value'] else 'open',
                'revision': 5 if ticket_ready['value'] else 4,
                'submitted_at': ticket_ready['submitted_at'] if ticket_ready['value'] else None,
                'required_actor': 'consultation-svc',
                'evidence_refs': ([{'kind': 'research_note', 'artifact_id': aid, 'checksum': chk, 'tenant_id': TENANT}]
                                  if ticket_ready['value'] else []),
                'meeting_action': {
                    'meeting_id': 'mtg-earlier', 'source_action_id': 'src-wait',
                    **series, 'assignee_kind': 'persona',
                    'deliverable': 'Compare alternatives',
                    'acceptance_criterion': '核' * chars,
                    'reviewer_id': 'consultation-svc', 'next_review': 'next weekly review',
                    'source_refs': ['facts:source'],
                },
            }
        assert path.endswith(f'/notes/{aid}')
        return {
            '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid},
            '_meeting_digest': chk,
            'title': 'Wait evidence',
            'body': 'Independent comparison of both alternatives.',
            'source_refs': [],
        }

    monkeypatch.setattr(meeting_outputs, '_action_request', fake_action_request)
    monkeypatch.setattr(meeting_outputs, 'review_meeting_actions', lambda m, **k: [
        {'action_id': r['action_id'], 'status': 'recorded', 'decision': r['decision']}
        for r in (m.get('synthesis') or {}).get('action_reviews') or []
    ])
    mid = _open_chair_timing_meeting(stack, new_evidence=[])
    called: list[tuple[Any, Any]] = []
    real_obtain = HttpContributionProvider.obtain

    def custom_obtain(self, *, tenant_id, request, participant_scope=''):
        ctx = request.get('meeting') or {}
        called.append((ctx.get('phase'), ctx.get('round')))
        base = real_obtain(self, tenant_id=tenant_id, request=request, participant_scope=participant_scope)
        ev = dict(base.event_content or {})
        if ctx.get('round') == 2 and (request.get('participant') or {}).get('persona_id') == 'persona-alpha':
            ev['chair_decision'] = {
                'decision': 'wait_for_evidence',
                'reason': 'Await submitted original ticket.',
                'wait_for': {
                    'ticket_id': tid,
                    'question': 'Compare alternatives',
                    'assignee': 'persona-alpha',
                    'assignee_kind': 'persona',
                    'acceptance_criterion': '核' * chars,
                    'wait_seconds': 600,
                },
            }
        if ctx.get('round') == 3:
            ev['citations'] = list(dict.fromkeys([*(ev.get('citations') or []), f'research:{tid}:rev5:{aid}']))
        if ctx.get('phase') == 'synthesis' and any(r == 3 for _, r in called):
            synth = dict(ev.get('synthesis') or {})
            synth['action_reviews'] = [{
                'action_id': tid, 'submitted_revision': 5, 'decision': 'accept',
                'reason': 'Verified comparison.', 'evidence_refs': [{'artifact_id': aid}],
            }]
            ev['synthesis'] = synth
        return replace(base, event_content=ev)

    monkeypatch.setattr(HttpContributionProvider, 'obtain', custom_obtain)
    assert _tick(stack)['waiting'] == 1
    calls_before = len(called)
    ticket_ready['submitted_at'] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    ticket_ready['value'] = True
    stored = consultation_main.store.get_meeting(mid)
    if chars > 8:
        report = meeting_outputs.read_same_meeting_waited_ticket(stored, tid, expected_revision=5)
        assert report['status'] == 'unavailable'
        assert report['reason'] == 'research_ticket_projection_exceeds_budget'
        assert report['ticket_id'] == tid and report['revision'] == 5
        # Before deadline: stay waiting, zero extra provider calls, zero blocks.
        consultation_main.workflow_state.wake_waiting(tenant_id=TENANT, request_id=mid)
        wait_res = _tick(stack)
        assert wait_res['waiting'] == 1 and wait_res['blocked'] == 0 and wait_res['completed'] == 0
        assert consultation_main.store.get_meeting(mid)['wait_state']['status'] == 'waiting'
        assert len(called) == calls_before
    # Advance deadline to just past now and wake once.
    deadline = datetime.now(timezone.utc) + timedelta(milliseconds=80)
    stored['wait_state']['deadline_at'] = deadline.isoformat()
    consultation_main.store.put_meeting(stored)
    time.sleep(0.12)
    consultation_main.workflow_state.wake_waiting(tenant_id=TENANT, request_id=mid)
    done_res = _tick(stack)
    assert done_res['completed'] == 1 and done_res['blocked'] == 0
    closed = consultation_main.store.get_meeting(mid)
    wf = consultation_main.workflow_state.get(tenant_id=TENANT, request_id=mid)
    assert wf['status'] == 'completed' and closed['status'] == 'closed'
    assert closed['wait_state']['status'] == ('timed_out' if chars > 8 else 'resumed')
    assert sum(r == 3 for _, r in called[calls_before:]) == (0 if chars > 8 else 3)
    assert not patched
    # Follow-up tick makes zero extra provider calls.
    after_calls = len(called)
    _tick(stack)
    assert len(called) == after_calls


@pytest.mark.parametrize('kind', ['persona', 'human'])
def test_validate_adopted_actions_rejects_assignment_exceeding_16kib_preserves_short_and_human_text(kind):
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-1'}
    cap = {'persona_id': 'persona-1', 'status': 'allowed',
           'can_receive_persona_action': True, 'allowed_deliverables': ['research_note']}
    meeting = {'tenant_id': TENANT, 'meeting_id': 'mtg-16k', 'meeting_series': series,
               'participant_action_capabilities': [cap]}
    oversized = {
        'source_action_id': 'too-big',
        'assignee': 'operator' if kind == 'human' else 'persona-1',
        'assignee_kind': kind,
        'deliverable': 'Deliver analysis',
        'acceptance_criterion': '核' * 1600,
        'source_refs': ['facts:source'],
        'next_review': 'next weekly review',
    }
    if kind == 'human':
        oversized['human_requirement'] = '需' * 1600
    short = {
        'source_action_id': 'ok-short',
        'assignee': 'persona-1',
        'assignee_kind': 'persona',
        'deliverable': 'Deliver short',
        'acceptance_criterion': 'Verify metric',
        'source_refs': ['facts:source'],
        'next_review': 'next weekly review',
    }
    actions, _, rejected = meetings_mod._validate_adopted_actions(
        {'actions': [oversized, short]}, meeting, {'facts:source'},
    )
    assert len(actions) == 1 and actions[0]['source_action_id'] == 'ok-short'
    assert rejected == [{'index': 0, 'reason': 'assignment_exceeds_budget', 'source_action_id': 'too-big'}]

    # Boundary-compliant actions remain accepted verbatim with zero truncation.
    boundary = dict(oversized, source_action_id='ok-boundary')
    if kind == 'persona':
        boundary['acceptance_criterion'] = '核' * 1280
    else:
        boundary['human_requirement'] = 'Verify findings with independent operator.'
    ok_actions, _, ok_rejected = meetings_mod._validate_adopted_actions(
        {'actions': [boundary]}, meeting, {'facts:source'},
    )
    assert not ok_rejected and len(ok_actions) == 1
    assert ok_actions[0]['acceptance_criterion'] == boundary['acceptance_criterion']
    if kind == 'human':
        assert ok_actions[0]['human_requirement'] == boundary['human_requirement']


def test_close_persona_meeting_sole_oversized_action_closes_completed_no_proposal(
        stack, monkeypatch, tmp_path):
    """Formal execute_persona_meeting: sole >16 KiB action closes completed_no_proposal with rejection."""
    from dataclasses import replace

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    monkeypatch.setattr(meetings_mod, 'build_participant_pre_read', lambda **kwargs: [])
    monkeypatch.setattr(meetings_mod, '_participant_action_capability',
                        lambda tenant, pid, datasets=None: {
                            'persona_id': pid, 'status': 'allowed',
                            'can_receive_persona_action': True, 'allowed_deliverables': ['research_note'],
                        })
    owner = _ActionResearchBoundary()
    created = open_persona_meeting(
        base_url=stack['api_url'], token=SERVICE_TOKEN, tenant_id=TENANT,
        meeting_type='MT-1', topic='Sole oversized action check',
        convened_by={'kind': 'persona', 'id': 'persona-alpha'}, subject_ref='persona:persona-alpha',
        participants=['persona-alpha', 'persona-risk-officer'],
        idempotency_key='sole-oversized-16k', iso_week='2026-W52')
    cfg = stack['cfg']
    provider = HttpContributionProvider(endpoint=cfg.provider_url, bearer_token=cfg.provider_token,
        service_actor=cfg.provider_service_actor, timeout_seconds=cfg.timeout_seconds)
    real_obtain = HttpContributionProvider.obtain

    def custom_obtain(self, *, tenant_id, request, participant_scope=''):
        base = real_obtain(self, tenant_id=tenant_id, request=request, participant_scope=participant_scope)
        ctx = request.get('meeting') or {}
        if ctx.get('phase') == 'synthesis':
            case = request.get('case_file') or {}
            fact_id = next(
                i['item_id'] for g in (case.get('groups') or {}).values()
                for i in g.get('items') or []
                if i.get('item_id') and not str(i['item_id']).startswith(('meeting_action:', 'facts:meeting_action_'))
            )
            ev = dict(base.event_content or {})
            ev['synthesis'] = {
                'summary': 'Attempted oversized action',
                'outcome': 'actions_adopted',
                'proposals': [],
                'actions': [{
                    'source_action_id': 'sole-big',
                    'assignee': 'persona-alpha',
                    'assignee_kind': 'persona',
                    'deliverable': 'Deliver analysis',
                    'acceptance_criterion': '核' * 1600,
                    'source_refs': [fact_id],
                    'next_review': 'next weekly review',
                }],
            }
            return replace(base, event_content=ev)
        return base

    monkeypatch.setattr(HttpContributionProvider, 'obtain', custom_obtain)
    with output_routing_context(transport=owner, store_path=tmp_path / 'sole-oversized.json'):
        closed = meetings_mod.execute_persona_meeting(
            store=consultation_main.store, meeting_id=created['meeting_id'],
            tenant_id=TENANT, provider=provider)
    assert closed['status'] == 'closed'
    assert closed['outcome'] == 'completed_no_proposal'
    assert closed['synthesis']['outcome'] == 'completed_no_proposal'
    assert closed['synthesis']['actions'] == []
    assert closed['actions'] == []
    assert not [r for r in owner.requests if r[0] == 'POST']
    assert closed['synthesis']['rejected_actions'] == [
        {'index': 0, 'reason': 'assignment_exceeds_budget', 'source_action_id': 'sole-big'},
    ]


def test_reviewed_exact_8192_403_degrades_pins_watermark_then_recovers(tmp_path, monkeypatch):
    """Exact 8192 B reviewed ticket hitting 403 degrades cleanly, advances cursor, pins watermark, then recovers."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    old_wm = '2026-12-20T00:00:00Z'
    next_tok = 'scope:rt-action-' + 'd' * 32
    tid_edge = 'rt-action-' + '7' * 32
    tid_next = 'rt-action-' + '8' * 32
    ref_edge = {
        'kind': 'research_note', 'artifact_id': 'note-edge',
        'checksum': 'chk-note-edge', 'tenant_id': TENANT,
    }
    ref_next = {
        'kind': 'research_note', 'artifact_id': 'note-next',
        'checksum': 'chk-note-next', 'tenant_id': TENANT,
    }

    def _size(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=True).encode())

    def _make_ticket(tid: str, criterion: str, ref: dict[str, Any]) -> dict[str, Any]:
        return {
            'ticket_id': tid, 'action_id': tid, 'tenant_id': TENANT,
            'owner': 'persona-alpha', 'assignee': 'persona-alpha',
            'reviewer_id': 'consultation-svc', 'action_state': 'accepted',
            'revision': 2, 'updated_at': '2026-12-27T10:00:00Z',
            'meeting_action': {
                'meeting_id': 'mtg-src-1', 'source_action_id': f'src-{tid}',
                'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha',
                'assignee_kind': 'persona', 'deliverable': 'D' * 200,
                'acceptance_criterion': criterion, 'reviewer_id': 'consultation-svc',
            },
            'evidence_refs': [ref],
            'lifecycle_history': [],
        }

    lo, hi = 0, 10000
    while lo < hi:
        mid = (lo + hi + 1) // 2
        try:
            snap = outputs.action_snapshot(_make_ticket(tid_edge, 'x' * mid, ref_edge), evidence_available=True)
        except outputs.MeetingOutputRoutingError:
            hi = mid - 1
            continue
        if not snap.get('evidence_omitted') and _size(snap) <= outputs.ACTION_SNAPSHOT_MAX_BYTES:
            lo = mid
        else:
            hi = mid - 1
    t_edge = _make_ticket(tid_edge, 'x' * lo, ref_edge)
    t_next = _make_ticket(tid_next, 'Short criterion', ref_next)
    assert _size(outputs.action_snapshot(t_edge, evidence_available=True)) == outputs.ACTION_SNAPSHOT_MAX_BYTES

    deny_edge = True

    def transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == '/api/research/tickets':
            if q['action_state'][0] != 'accepted':
                return 200, {'data': [], 'page_info': {'next_page_token': None}}
            tok = q.get('page_token', [None])[0]
            if tok is None:
                return 200, {'data': [copy.deepcopy(t_edge)], 'page_info': {'next_page_token': next_tok}}
            assert tok == next_tok
            return 200, {'data': [copy.deepcopy(t_next)], 'page_info': {'next_page_token': None}}
        if parsed.path == '/api/research/notes/note-edge':
            if deny_edge:
                return 403, {}
            return 200, {
                'note_id': 'note-edge', 'title': 'Edge', 'body': 'Recovered edge body',
                'source_refs': [], '_meeting_digest': 'chk-note-edge',
                '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid_edge},
            }
        if parsed.path == '/api/research/notes/note-next':
            return 200, {
                'note_id': 'note-next', 'title': 'Next', 'body': 'Next body',
                'source_refs': [], '_meeting_digest': 'chk-note-next',
                '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid_next},
            }
        raise AssertionError(f'unexpected GET {url}')

    store = ConsultationStore(str(tmp_path / 'reviewed-8192-403'))
    store.put_meeting_schedule({
        'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
        'meeting_series': series, 'action_review_watermark': old_wm, 'action_review_scan': {},
    })

    def run_once(mid: str, hour: int):
        monkeypatch.setattr(outputs, '_utc_now', lambda: datetime(2026, 12, 28, hour, 0, tzinfo=timezone.utc))
        m: dict[str, Any] = {
            'tenant_id': TENANT, 'meeting_id': mid, 'meeting_code': 'MT-1',
            'meeting_type': 'MT-1', 'meeting_series': series,
            'topic': 'Reviewed 8192 403 boundary', 'chair_persona_id': 'persona-alpha',
            'trace_id': f'tr-{mid}', 'participants': [{'persona_id': 'persona-alpha', 'trading': True}],
            'rounds': [], 'usage': {'calls': 0},
            'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
        }
        meetings_mod._restore_action_review_state(store, m)
        read = outputs.read_meeting_actions(m, transport=transport)
        m.update(
            prior_actions=read['items'],
            prior_action_evidence=read['evidence'],
            prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}},
        )
        meetings_mod._close_persona_meeting(
            store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused',
        )
        return read, store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)

    # Pass 1: edge hits 403 -> degrades <= 8192 B, advances cursor, pins watermark & sticky evidence_failed.
    r1, s1 = run_once('m1', 0)
    assert len(r1['items']) == 1 and r1['items'][0]['ticket_id'] == tid_edge
    assert _size(r1['items'][0]) <= outputs.ACTION_SNAPSHOT_MAX_BYTES
    assert r1['items'][0]['evidence_available'] is False
    assert r1['items'][0]['evidence_omitted'] is True
    assert r1['items'][0]['evidence_refs'] == []
    assert s1['action_review_scan']['page_tokens']['reviewed'] == next_tok
    assert s1['action_review_scan']['evidence_failed'] is True
    assert s1['action_review_watermark'] == old_wm

    # Pass 2: advances to tid_next, still holds watermark because pass had sticky evidence_failed.
    r2, s2 = run_once('m2', 1)
    assert [i['ticket_id'] for i in r2['items']] == [tid_next]
    assert r2['items'][0]['evidence_available'] is True
    assert s2['action_review_watermark'] == old_wm
    assert s2['action_review_scan'] == {}

    # Pass 3 & 4: clean 200 pass restores edge at exact 8192 B with evidence_refs intact and advances watermark.
    deny_edge = False
    r3, s3 = run_once('m3', 2)
    assert len(r3['items']) == 1 and r3['items'][0]['ticket_id'] == tid_edge
    assert _size(r3['items'][0]) == outputs.ACTION_SNAPSHOT_MAX_BYTES
    assert r3['items'][0]['evidence_available'] is True
    assert r3['items'][0].get('evidence_omitted') is not True
    assert r3['items'][0]['evidence_refs'] == [ref_edge]
    assert s3['action_review_scan']['evidence_failed'] is False

    r4, s4 = run_once('m4', 3)
    assert [i['ticket_id'] for i in r4['items']] == [tid_next]
    assert r4['items'][0]['evidence_available'] is True
    assert s4['action_review_watermark'] == '2026-12-28T02:00:00Z'


@pytest.mark.parametrize('mode', ['tail_page', 'multi_page'])
def test_shared_budget_downgrade_pins_watermark_with_sticky_failure_until_clean_pass(
        tmp_path, monkeypatch, mode):
    """Real 524288 B shared-budget downgrade keeps submitted usable, pins watermark, and recovers cleanly."""
    from datetime import datetime, timezone
    from services.consultation import meeting_outputs as outputs

    monkeypatch.setenv('PANTHEON_RESEARCH_JWT_SECRET', 'test-action-secret-with-enough-length')
    monkeypatch.setattr(meetings_mod, '_write_meeting_memory', lambda **kwargs: ([], None))
    series = {'meeting_type': 'MT-1', 'subject_ref': 'pool:persona-alpha'}
    old_wm = '2026-12-10T00:00:00Z'
    out_tok = 'scope:rt-action-' + 'a' * 32
    rev_tok = 'scope:rt-action-' + 'b' * 32
    case_items = [
        {
            'item_id': 'evidence:' + ('核' * 72) + str(i),
            'kind': 'chair_new_evidence',
            'excerpt': ('觀測結果' * 90) + str(i),
        }
        for i in range(8)
    ]
    source_meeting = {
        'meeting_id': 'mtg-week-47', 'tenant_id': TENANT, 'status': 'closed',
        'meeting_series': dict(series),
        'case_file': {
            'case_file_id': 'cf-' + ('4' * 30), 'digest': 'd' * 64,
            'tenant_id': TENANT, 'groups': {'evidence': {'items': case_items}},
        },
    }
    source_refs = [
        outputs.source_identity(outputs.public_meeting_source(source_meeting, it['item_id'], TENANT))
        for it in case_items
    ]
    monkeypatch.setattr(outputs, '_source_meeting', lambda mid, tenant, cache: source_meeting)

    def make_heavy(tid: str, state: str, updated_at: str):
        refs, history, notes = [], [], {}
        for j in range(8):
            nid = f'note-{tid}-{j}'
            chk = f'{tid}-{j}'.ljust(64, '0')[:64]
            refs.append({'kind': 'research_note', 'artifact_id': nid, 'checksum': chk, 'tenant_id': TENANT})
            notes[nid] = {
                'note_id': nid, 'title': f'Title {j}', 'body': f'Body {j}',
                'source_refs': copy.deepcopy(source_refs),
                '_meeting_digest': chk,
                '_meeting_binding': {'tenant_id': TENANT, 'ticket_id': tid},
            }
            history.append({'action': 'submit', 'revision': j + 1,
                            'evidence_refs': [{'artifact_id': nid, 'checksum': chk}]})
        ticket = {
            'ticket_id': tid, 'action_id': tid, 'tenant_id': TENANT,
            'owner': 'persona-alpha', 'assignee': 'persona-alpha',
            'reviewer_id': 'consultation-svc', 'action_state': state,
            'revision': 8, 'updated_at': updated_at,
            'meeting_action': {
                'meeting_id': 'mtg-week-47', 'source_action_id': f'src-{tid}',
                **series, 'assignee_kind': 'persona',
                'deliverable': f'Deliverable {tid}', 'acceptance_criterion': 'Criterion',
                'reviewer_id': 'consultation-svc',
                'source_refs': [it['item_id'] for it in case_items],
            },
            'evidence_refs': refs, 'lifecycle_history': history,
        }
        return ticket, notes

    t_ret, n_ret = make_heavy('rt-ret-1', 'returned', '2026-12-17T09:00:00Z')
    t_sub, n_sub = make_heavy('rt-sub-1', 'submitted', '2026-12-17T09:30:00Z')
    t_acc, n_acc = make_heavy('rt-acc-1', 'accepted', '2026-12-17T10:00:00Z')
    t_clean = {
        'ticket_id': 'rt-acc-2', 'action_id': 'rt-acc-2', 'tenant_id': TENANT,
        'owner': 'persona-alpha', 'assignee': 'persona-alpha',
        'reviewer_id': 'consultation-svc', 'action_state': 'accepted',
        'revision': 2, 'updated_at': '2026-12-19T10:00:00Z',
        'meeting_action': {
            'meeting_id': 'mtg-week-47', 'source_action_id': 'src-clean',
            **series, 'assignee_kind': 'persona',
            'deliverable': 'Clean', 'acceptance_criterion': 'Criterion',
            'reviewer_id': 'consultation-svc',
        },
        'evidence_refs': [], 'lifecycle_history': [],
    }
    all_notes = {**n_ret, **n_sub, **n_acc}
    all_tickets = {'rt-ret-1': t_ret, 'rt-sub-1': t_sub, 'rt-acc-1': t_acc, 'rt-acc-2': t_clean}
    state = {'heavy': True}

    def transport(method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == '/api/research/tickets':
            st = q['action_state'][0]
            if 'returned' in st:
                return 200, {'data': [copy.deepcopy(t_ret)] if state['heavy'] else [],
                             'page_info': {'next_page_token': out_tok}}
            if st == 'submitted':
                return 200, {'data': [copy.deepcopy(t_sub)] if state['heavy'] else [],
                             'page_info': {'next_page_token': None}}
            tok = q.get('page_token', [None])[0]
            if mode == 'tail_page':
                return 200, {'data': [copy.deepcopy(t_acc if state['heavy'] else t_clean)],
                             'page_info': {'next_page_token': None}}
            if tok is None:
                return 200, {'data': [copy.deepcopy(t_acc if state['heavy'] else t_clean)],
                             'page_info': {'next_page_token': rev_tok}}
            return 200, {'data': [copy.deepcopy(t_clean)], 'page_info': {'next_page_token': None}}
        if parsed.path.startswith('/api/research/tickets/'):
            return 200, copy.deepcopy(all_tickets[parsed.path.rsplit('/', 1)[1]])
        if parsed.path.startswith('/api/research/notes/'):
            return 200, copy.deepcopy(all_notes[parsed.path.rsplit('/', 1)[1]])
        raise AssertionError(f'unexpected GET {url}')

    store = ConsultationStore(str(tmp_path / f'shared-wm-{mode}'))
    store.put_meeting_schedule({
        'tenant_id': TENANT, 'persona_id': 'persona-alpha', 'meeting_type': 'MT-1',
        'meeting_series': series, 'action_review_watermark': old_wm, 'action_review_scan': {},
    })

    def run_once(mid: str, now_ts: datetime):
        monkeypatch.setattr(outputs, '_utc_now', lambda: now_ts)
        m = {
            'tenant_id': TENANT, 'meeting_id': mid, 'meeting_code': 'MT-1',
            'meeting_type': 'MT-1', 'meeting_series': series,
            'topic': 'Shared budget watermark test', 'chair_persona_id': 'persona-alpha',
            'trace_id': f'tr-{mid}', 'participants': [{'persona_id': 'persona-alpha', 'trading': True}],
            'rounds': [], 'usage': {'calls': 0},
            'synthesis': {'summary': 'S', 'outcome': 'completed_no_proposal', 'proposals': []},
        }
        meetings_mod._restore_action_review_state(store, m)
        read = outputs.read_meeting_actions(m, transport=transport)
        m.update(
            prior_actions=read['items'],
            prior_action_evidence=read['evidence'],
            prior_actions_source={k: v for k, v in read.items() if k not in {'items', 'evidence'}},
        )
        meetings_mod._close_persona_meeting(
            store=store, meeting=m, spec={'cadence': 'weekly'}, memory_url='unused',
        )
        return read, store.get_meeting_schedule(TENANT, 'persona-alpha', 'MT-1', meeting_series=series)

    r1, s1 = run_once('m1', datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc))
    assert len(json.dumps(r1).encode()) <= outputs._SHARED_ACTION_CONTEXT_BUDGET_BYTES
    assert r1['status'] == 'degraded'
    by_id = {i['ticket_id']: i for i in r1['items']}
    assert by_id['rt-sub-1']['evidence_available'] is True
    assert by_id['rt-acc-1']['evidence_available'] is False
    assert all(e['reason'] == 'shared_action_context_byte_budget'
               for e in r1['evidence'] if e['action_id'] == 'rt-acc-1')
    assert s1['action_review_watermark'] == old_wm
    assert s1['action_review_scan']['page_tokens']['outstanding'] == out_tok

    if mode == 'multi_page':
        assert s1['action_review_scan']['evidence_failed'] is True
        assert s1['action_review_scan']['page_tokens']['reviewed'] == rev_tok
        _, s2 = run_once('m2', datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc))
        assert s2['action_review_watermark'] == old_wm
        assert s2['action_review_scan']['started_at'] is None
        assert s2['action_review_scan']['evidence_failed'] is False
        assert s2['action_review_scan']['page_tokens'] == {'outstanding': out_tok}
    else:
        assert s1['action_review_scan']['started_at'] is None
        assert s1['action_review_scan']['evidence_failed'] is False
        assert s1['action_review_scan']['page_tokens'] == {'outstanding': out_tok}

    state['heavy'] = False
    _, s_rec1 = run_once('m-rec-1', datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc))
    if mode == 'multi_page':
        assert s_rec1['action_review_watermark'] == old_wm
        _, s_final = run_once('m-rec-2', datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc))
    else:
        s_final = s_rec1
    assert s_final['action_review_watermark'] == '2026-12-28T00:00:00Z'
