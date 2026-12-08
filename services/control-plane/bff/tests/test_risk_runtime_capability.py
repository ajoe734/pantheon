"""Risk-center reads against real domain routers, with no composition root."""
from __future__ import annotations

import ast
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from integrations.openclaw.persona_agent_sync import (
    NATIVE_PERSONA_GOVERNED_TOOLS,
    PERSONA_AGENT_TOOL_PROFILE,
    PERSONA_BROKERED_TOOLS,
    PERSONA_NATIVE_AGENT_TOOL_PROFILE,
    PERSONA_PLUGIN_BROKERED_TOOLS,
)
from services.control_plane.bff.auth.policy import extract_identity_stub, require_read_role
from services.control_plane.bff.personas import PersonaService, create_personas_router
from services.control_plane.bff.ports import create_in_memory_read_surface_ports
from services.control_plane.bff.runtime.router import create_runtime_router
from services.control_plane.bff.tools_integrations import capability_catalog as catalog
from services.control_plane.bff.tools_integrations.router import create_integrations_router
from services.control_plane.bff.tools_integrations.service import IntegrationsService, default_bff_error, page_slice

ROOT = Path(__file__).resolve().parents[4]
HEADERS = {"Authorization": "Bearer risk-reader:viewer"}
NOW = "2026-12-01T06:52:00Z"
PERSONAS = [
    {"id": "live", "name": "Ordinary Paper", "persona_class": "trading", "lifecycle_state": "paper_owner"},
    {"id": "test", "name": "Not name classified", "persona_class": "trading", "status": "active",
     "metadata": {"provisioning_idempotency_key": "dev-paper-release-run-1"}},
    {"id": "retired", "persona_class": "trading", "lifecycle_state": "retired"},
    {"id": "research", "persona_class": "trading", "lifecycle_state": "research_only"},
    {"id": "advisor", "persona_class": "agora_servant", "lifecycle_state": "active"},
    {"id": "misleading", "name": "Pantheon Dev Paper Release 123", "persona_class": "trading", "lifecycle_state": "paper_owner"},
    {"id": "unclassified", "name": "Unknown purpose"},
]
ADMISSION = {"reason_code": "market_input_stale", "observed_at": "2026-12-01T05:30:19Z",
             "source_event_time": "2026-11-30T00:00:00Z", "resumed_at": None}
BINDINGS = [
    {"id": "old", "binding_id": "old", "runtime_id": "rt-live", "persona_id": "live", "status": "retired"},
    {"id": "paused", "binding_id": "paused", "runtime_id": "rt-live", "persona_id": "live", "status": "paused",
     "metadata": {"session_admission": ADMISSION, "authoritative_loader_attestation": "x" * 9600}},
    {"id": "failed-test", "runtime_id": "rt-test", "persona_id": "test", "status": "failed", "retired_at": NOW},
    {"id": "active", "runtime_id": "rt-live", "persona_id": "live", "status": "active", "metadata": {"session_admission": ADMISSION}},
    {"id": "failed-retired", "persona_id": "live", "status": "failed", "retired_at": NOW},
    {"id": "unmatched", "persona_id": "no-directory-entry", "status": "active"},
]


@pytest.mark.parametrize("entrypoint", ["tools_integrations.router", "personas.service"])
def test_capability_catalog_import_order_in_fresh_process(entrypoint):
    # Pytest collection otherwise imports personas first and masks the cycle
    # seen when the standalone OpenClaw operations suite starts integrations.
    result = subprocess.run(
        [sys.executable, "-c", (
            f"import services.control_plane.bff.{entrypoint}; "
            "from services.control_plane.bff.tools_integrations import capability_catalog; "
            "from integrations.openclaw.persona_agent_sync import PERSONA_AGENT_TOOL_PROFILE; "
            "assert capability_catalog.uses_persona_agent_profile("
            "{'persona_class': 'trading', 'lifecycle_state': 'paper_owner'}); "
            "records = capability_catalog.tool_records(); "
            "assert [r['id'] for r in records] == list(PERSONA_AGENT_TOOL_PROFILE['allow'])"
        )],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


class RiskReadStore:
    def __init__(self, *, failure=False, missing=False):
        self.failure, self.missing = failure, missing
        self.directory_reads = 0

    def list_personas(self):
        self.directory_reads += 1
        if self.failure:
            raise ConnectionError("persona owner unavailable")
        return [] if self.missing else deepcopy(PERSONAS)

    def list_runtime_bindings(self):
        return deepcopy(BINDINGS)

    def dataset_source(self, dataset):
        return "missing" if self.missing and dataset == "personas" else "canonical"


def runtime_client(store):
    app = FastAPI()
    app.include_router(create_runtime_router(read_surface=store, dependencies={
        "_extract_identity": extract_identity_stub, "_require_read_role": require_read_role,
        "utc_now": lambda: NOW, "_bff_error": default_bff_error,
        "_dataset_surface_status": lambda *a, **kw: {"status": "ok", "source": "canonical"},
        "_snapshot_meta": lambda timestamp: {"snapshot_at": timestamp},
        "_page_slice": page_slice, "_meta_staleness": lambda: None,
    }))
    return TestClient(app)


def test_runtime_binding_scope_is_per_binding_and_never_name_based():
    store = RiskReadStore()
    body = runtime_client(store).get("/bff/runtimes", headers=HEADERS).json()
    assert [r["list_scope"] for r in body["items"]] == ["retired", "current", "test", "current", "retired", "current"]
    assert body["items"][1]["metadata"]["session_admission"] == ADMISSION
    assert "pause_reason_code" not in body["items"][1]
    assert store.directory_reads == 1  # classification and display names share the read


@pytest.mark.parametrize("scope,ids", [("current", ["paused", "active", "unmatched"]),
                                      ("test", ["failed-test"]), ("retired", ["old", "failed-retired"])])
def test_runtime_scope_filter_precedes_paging(scope, ids):
    client = runtime_client(RiskReadStore())
    rows, token = [], None
    while True:
        response = client.get("/bff/runtimes", params={"list_scope": scope, "page_size": 1,
                              **({"page_token": token} if token else {})}, headers=HEADERS)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["meta"]["total"] == len(ids)
        rows.extend(r["id"] for r in body["items"])
        token = body["page_info"]["next_page_token"]
        if token is None:
            break
    assert rows == ids
    combined = client.get("/bff/runtimes?list_scope=current&status=paused", headers=HEADERS).json()
    assert combined["meta"]["total"] == 1
    assert combined["items"][0]["id"] == "paused"


@pytest.mark.parametrize("kwargs", [{"failure": True}, {"missing": True}])
def test_runtime_unknown_only_on_unreadable_directory(kwargs):
    client = runtime_client(RiskReadStore(**kwargs))
    body = client.get("/bff/runtimes", headers=HEADERS).json()
    assert {r["list_scope"] for r in body["items"]} == {"unknown"}
    assert client.get("/bff/runtimes?list_scope=current", headers=HEADERS).json()["meta"]["total"] == 0


def test_runtime_summary_is_small_and_pause_reason_comes_from_admission():
    client = runtime_client(RiskReadStore())
    full = client.get("/bff/runtimes", headers=HEADERS).json()["items"]
    rows = client.get("/bff/runtimes?view=summary", headers=HEADERS).json()["items"]
    for row, original in zip(rows, full):
        assert "metadata" not in row
        assert {k: v for k, v in row.items() if k not in {"pause_reason_code", "paused_at", "market_input_as_of"}} == {
            k: v for k, v in original.items() if k != "metadata"}
        assert len(json.dumps(row).encode()) < 1024
        assert (row["pause_reason_code"], row["paused_at"], row["market_input_as_of"]) == (
            (ADMISSION["reason_code"], ADMISSION["observed_at"], ADMISSION["source_event_time"])
            if row["status"] == "paused" else (None, None, None))
    assert client.get("/bff/runtimes?view=invalid", headers=HEADERS).status_code == 422
    assert client.get("/bff/runtimes?list_scope=unknown", headers=HEADERS).status_code == 422


def integration_client(store=None):
    app = FastAPI()
    app.include_router(create_integrations_router(service=IntegrationsService(read_store=store)))
    return TestClient(app)


def test_code_catalog_profile_policy_usage_and_detail_records():
    client = integration_client(RiskReadStore())
    body = client.get("/bff/tools", headers=HEADERS).json()
    assert {r["id"] for r in body["data"]} == set(PERSONA_AGENT_TOOL_PROFILE["allow"])
    assert body["meta"]["denied_tools"] == {k: PERSONA_AGENT_TOOL_PROFILE[k] for k in ("deny", "exec")}
    for row in body["data"]:
        assert row["usedBy"] == 2
        assert row["description"]
        assert row["category"] == ("brokered_persona_tool" if row["id"] in PERSONA_BROKERED_TOOLS else "gateway_builtin")
        proposal = row["id"] == "persona_proposal_submit"
        assert row["risk"] == ("medium" if proposal else "low")
        assert row["side_effect"] == ("records_proposal_never_applied" if proposal else "read_only")
    for dataset, surface in (("tools", "tool_list"), ("skills", "skill_list")):
        body = client.get(f"/bff/{dataset}", headers=HEADERS).json()
        assert body["meta"]["surfaces"][surface]["status"] == "ok"
        assert body["meta"]["surfaces"][surface]["source"] == "code_catalog"
        for row in body["data"]:
            assert client.get(f"/bff/{dataset}/{row['id']}", headers=HEADERS).json() == row
        assert client.get(f"/bff/{dataset}/unknown", headers=HEADERS).status_code == 404
    assert all(row["usedBy"] is None for row in catalog.tool_records(RiskReadStore(failure=True)))


def test_gateway_plugin_tools_cannot_drift_from_profile():
    plugin = json.loads((ROOT / "integrations/openclaw/plugins/pantheon-persona-tools/openclaw.plugin.json").read_text())
    assert plugin["contracts"]["tools"] == list(PERSONA_PLUGIN_BROKERED_TOOLS)
    assert set(PERSONA_AGENT_TOOL_PROFILE["allow"]) == {"read", *PERSONA_BROKERED_TOOLS}
    assert set(PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"]) == {
        "read",
        *PERSONA_PLUGIN_BROKERED_TOOLS,
        *NATIVE_PERSONA_GOVERNED_TOOLS,
    }


def test_agora_packages_and_production_callers_cannot_drift():
    skills_dir = ROOT / "integrations/openclaw/skills/agora"
    packages = {p.name for p in skills_dir.iterdir() if (p / "skill.py").is_file()}
    assert packages == set(catalog.AGORA_SKILLS)
    callers = {skill: set() for skill in packages}
    prefix = "integrations.openclaw.skills.agora."
    for root in (ROOT / "services", ROOT / "integrations"):
        for path in root.rglob("*.py"):
            if skills_dir in path.parents or any(p.startswith("test") or p in {"__pycache__", "fixtures"} for p in path.relative_to(root).parts):
                continue
            for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
                modules = [node.module or ""] if isinstance(node, ast.ImportFrom) else [n.name for n in node.names] if isinstance(node, ast.Import) else []
                for module in modules:
                    if module.startswith(prefix):
                        skill = module[len(prefix):].split(".")[0]
                        assert skill in callers
                        callers[skill].add(path.relative_to(ROOT).as_posix())
    assert callers == {skill: {caller} if caller else set() for skill, (_, caller) in catalog.AGORA_SKILLS.items()}
    rows = {r["id"]: r for r in catalog.skill_records()}
    assert {s for s, r in rows.items() if r["status"] == "active"} == {"trading_room_workspace"}
    for skill, row in rows.items():
        assert row["description"]
        assert row["caller"] == catalog.AGORA_SKILLS[skill][1]


@pytest.fixture
def persona_client(monkeypatch):
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    snapshot = {"snapshot_id": "snap-1", "effective_tools": ["stored-tool"], "effective_skills": ["stored-skill"],
                "effective_workflows": ["workflow"], "restrictions": ["restricted"], "source_refs": ["owner"]}
    store = create_in_memory_read_surface_ports(persona_capital_runtime_kwargs={"personas": PERSONAS})
    store.list_tools = lambda: [{"id": "stored-tool", "name": "Snapshot tool", "description": "Owner metadata"}]
    store.list_skills = lambda: [{"id": "stored-skill", "name": "Snapshot skill", "description": "Owner metadata"}]
    store.get_capability_snapshot_for_persona = lambda pid: deepcopy(snapshot) if pid == "test" else None
    service = PersonaService(read_store=store, write_owner=SimpleNamespace(), ranking_write_owner=SimpleNamespace(),
                             command_store=SimpleNamespace(get_all=lambda: []))
    app = FastAPI()
    app.include_router(create_personas_router(service=service))
    return TestClient(app)


def test_every_existing_persona_has_200_capability_reads_and_profile_is_scoped(persona_client):
    for persona in PERSONAS:
        pid = persona["id"]
        responses = {kind: persona_client.get(f"/bff/personas/{pid}/{kind}", headers=HEADERS)
                     for kind in ("tools", "skills", "capabilities")}
        assert all(r.status_code == 200 for r in responses.values()), {k: r.text for k, r in responses.items()}
        tools = responses["tools"].json()["data"]
        skills = responses["skills"].json()["data"]
        capabilities = responses["capabilities"].json()["data"]
        if pid == "test":
            assert [t["id"] for t in tools] == ["stored-tool"]
            assert [s["id"] for s in skills] == ["stored-skill"]
            assert tools[0]["description"] == skills[0]["description"] == "Owner metadata"
            assert capabilities["snapshotId"] == "snap-1"
            assert capabilities["effectiveWorkflows"] == ["workflow"]
            assert capabilities["restrictions"] == ["restricted"]
        elif pid in {"live", "misleading"}:
            assert {t["id"] for t in tools} == set(PERSONA_AGENT_TOOL_PROFILE["allow"])
            assert skills == []
            assert set(capabilities["effectiveTools"]) == set(PERSONA_AGENT_TOOL_PROFILE["allow"])
            assert capabilities["snapshotId"] is None
            for response in responses.values():
                assert response.json()["meta"]["source"] == "persona_agent_tool_profile"
        else:
            assert tools == skills == capabilities["effectiveTools"] == []
    for kind in ("tools", "skills", "capabilities"):
        assert persona_client.get(f"/bff/personas/unknown/{kind}", headers=HEADERS).status_code == 404
        assert persona_client.get(f"/bff/personas/live/{kind}").status_code == 401
