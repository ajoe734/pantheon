"""
BFF-B3-002: contract tests for GET /bff/management/persona-fleet.

The route is a read-only Management aggregate. It composes the existing B2
persona facade with persona-capital bindings, runtime bindings, telemetry,
trainer sessions, and evolution decisions.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from services.control_plane.bff.personas import (
    PersonaService,
    create_personas_router,
)
from services.control_plane.bff.personas import service as personas_service
from services.control_plane.bff.personas.service import (
    _project_persona_fleet_health,
    _persona_fleet_context_overlay,
    _persona_fleet_context_defaults_by_market,
    _project_persona_fleet_list_row,
    _persona_fleet_mutation_projection,
)
from services.control_plane.bff.ports import (
    ReadSurfacePorts,
    create_in_memory_read_surface_ports,
    create_read_surface_ports,
)
from services.control_plane.bff.ports.lifecycle_telemetry_governance import DomainTelemetryPort
from services.control_plane.bff.ports.persona_capital_runtime import RuntimePort
from services.control_plane.bff.ports.persona_training import PersonaTrainingDomainPort

if not hasattr(personas_service, "_PERSONA_FLEET_CONTEXT_METADATA_KEYS"):
    personas_service._PERSONA_FLEET_CONTEXT_METADATA_KEYS = (
        "market_scope",
        "asset_classes",
        "data_source_status",
        "data_sources",
        "data_source_refs",
        "research_status",
        "research_refs",
        "current_research_projects",
    )

# Local re-implementation of read_store._load_default_fixture_pack_datasets:
# merges the same static, committed fixture-pack JSON files directly off
# disk, with no import from / coupling to read_store.py's adapter machinery.
_FIXTURE_PACK_DIR = Path(os.path.dirname(os.path.dirname(__file__))) / "data"
_FIXTURE_PACK_PATHS = (
    _FIXTURE_PACK_DIR / "fixtures_pack_a.json",
    _FIXTURE_PACK_DIR / "fixtures_pack_b.json",
    _FIXTURE_PACK_DIR / "fixtures_pack_c.json",
)
_FIXTURE_DATASET_ALIASES = {
    "deployments": "deployment_plans",
    "runtimes": "runtime_bindings",
}
_FIXTURE_RECORD_KEYS = [
    "id", "analysis_id", "entry_id", "decision_id", "intervention_id", "job_id",
    "plan_id", "program_id", "pool_id", "persona_id", "server_id", "signal_id",
    "skill_id", "session_id", "sessionId", "packet_id", "strategy_id",
    "experiment_id", "artifact_id", "rebalance_id", "binding_id", "runtime_id",
    "tool_id", "channel_id",
]


def _fixture_pack_record_key(record: Any) -> str:
    if isinstance(record, dict):
        for key in _FIXTURE_RECORD_KEYS:
            value = record.get(key)
            if value not in (None, ""):
                return str(value)
    return json.dumps(record, sort_keys=True, ensure_ascii=True)


def _load_fixture_pack_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    datasets = payload.get("datasets") if isinstance(payload, dict) else None
    if not isinstance(datasets, dict):
        return {}
    return json.loads(json.dumps(datasets))


def _merge_fixture_pack(target: dict[str, Any], fixture: dict[str, Any]) -> None:
    for raw_key, incoming in fixture.items():
        key = _FIXTURE_DATASET_ALIASES.get(raw_key, raw_key)
        if isinstance(incoming, dict):
            existing = target.get(key)
            if not isinstance(existing, dict):
                target[key] = json.loads(json.dumps(incoming))
                continue
            for record_key, record in incoming.items():
                if record_key not in existing:
                    existing[record_key] = json.loads(json.dumps(record))
            continue
        if isinstance(incoming, list):
            existing = target.get(key)
            if not isinstance(existing, list):
                target[key] = json.loads(json.dumps(incoming))
                continue
            seen = {_fixture_pack_record_key(record) for record in existing}
            for record in incoming:
                record_key = _fixture_pack_record_key(record)
                if record_key in seen:
                    continue
                existing.append(json.loads(json.dumps(record)))
                seen.add(record_key)


def _load_default_fixture_pack_datasets() -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for path in _FIXTURE_PACK_PATHS:
        _merge_fixture_pack(merged, _load_fixture_pack_file(path))
    return merged


OPERATOR_HEADERS = {"Authorization": "Bearer op-b3:operator"}
B3_ADMITTED_FIXTURE_TENANT_ID = "pantheon-dev"
B3_ADMITTED_FIXTURE_PERSONA_IDS = frozenset(
    {
        "persona-alpha",
        "persona-tw-equity",
        "persona-crypto",
    }
)
B3_EXPLICIT_ADMITTED_PERSONAS = {
    "persona-tw-equity": {
        "id": "persona-tw-equity",
        "persona_id": "persona-tw-equity",
        "name": "TW Equity Research Operator",
        "lifecycle_state": "paper_owner",
        "metadata": {
            "market_scope": ["TW"],
            "data_source_status": {
                "state": "datasource_smoke_ok",
                "provider_statuses": {
                    "shioaji": "read_ok",
                    "twse": "read_ok",
                    "tpex": "read_ok",
                    "mops": "read_ok",
                    "finmind": "read_ok",
                },
            },
            "data_sources": [
                {
                    "provider_key": "shioaji",
                    "provider": "Shioaji quote",
                    "market": "TW",
                    "source_class": "broker_execution",
                    "status": "read_ok",
                    "order_capable_provider": True,
                    "read_only": True,
                    "order_side_effects_allowed": False,
                    "capital_side_effects_allowed": False,
                },
                {"provider_key": "twse", "status": "read_ok"},
                {"provider_key": "tpex", "status": "read_ok"},
                {"provider_key": "mops", "status": "read_ok"},
                {"provider_key": "finmind", "status": "read_ok"},
            ],
            "research_status": {"stage": "management_review_linked"},
            "current_research_projects": [{"project_id": "tw-equity-paper"}],
        },
    },
    "persona-crypto": {
        "id": "persona-crypto",
        "persona_id": "persona-crypto",
        "name": "Crypto Market Research Operator",
        "lifecycle_state": "paper_owner",
        "metadata": {
            "market_scope": ["CRYPTO"],
            "data_source_status": {
                "state": "datasource_smoke_ok",
                "provider_statuses": {
                    "kraken": "datasource_smoke_ok",
                    "coingecko": "read_unavailable",
                },
            },
            "data_sources": [
                {"provider_key": "kraken", "status": "datasource_smoke_ok"},
                {"provider_key": "coingecko", "status": "read_unavailable"},
            ],
            "research_status": {"stage": "research"},
            "current_research_projects": [{"project_id": "crypto-paper"}],
        },
    },
}
PERSONA_FLEET_ROW_HARD_LIMIT_BYTES = 8_000
PERSONA_FLEET_FORBIDDEN_LIST_KEYS = {
    "currentResearchProjects",
    "current_research_projects",
    "dataSourceRefs",
    "data_source_refs",
    "dataSourceStatus",
    "data_source_status",
    "dataSources",
    "requiredDataSources",
    "required_data_sources",
    "researchRefs",
    "research_refs",
    "researchStatus",
    "research_status",
    "sourceHealthBindings",
    "source_health_bindings",
}


class _PersonaFleetTestStore:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        raw_personas = self.data.get("personas", {})
        if isinstance(raw_personas, list):
            self._data = {p.get("persona_id") or p.get("id"): p for p in raw_personas}
        elif isinstance(raw_personas, dict):
            self._data = dict(raw_personas)
        else:
            self._data = {}
        self.evolution_decisions_override = None

        persona_capital_kwargs = {
            "evolution_decisions": list(data.get("evolution_decisions", {}).values()) if isinstance(data.get("evolution_decisions"), dict) else data.get("evolution_decisions", []),
            "personas": list(data.get("personas", {}).values()) if isinstance(data.get("personas"), dict) else data.get("personas", []),
            "candidate_artifacts": list(data.get("candidate_artifacts", {}).values()) if isinstance(data.get("candidate_artifacts"), dict) else data.get("candidate_artifacts", []),
            "evolution_programs": list(data.get("evolution_programs", {}).values()) if isinstance(data.get("evolution_programs"), dict) else data.get("evolution_programs", []),
            "bindings": list(data.get("bindings", {}).values()) if isinstance(data.get("bindings"), dict) else data.get("bindings", []),
            "capital_pools": list(data.get("capital_pools", {}).values()) if isinstance(data.get("capital_pools"), dict) else data.get("capital_pools", []),
        }
        lifecycle_kwargs = {
            "incidents": data.get("incidents", {}),
            "postmortems": data.get("postmortems", {}),
            "kill_switch": data.get("kill_switch", {"enabled": False, "status": "armed"}),
            "governance_audit_events": list(data.get("governance_audit_events", {}).values()) if isinstance(data.get("governance_audit_events"), dict) else data.get("governance_audit_events", []),
            "freeze_orders": data.get("freeze_orders", {}),
            "all_rollbacks": list((data.get("all_rollbacks") or data.get("rollbacks", {})).values()) if isinstance(data.get("all_rollbacks") or data.get("rollbacks"), dict) else (data.get("all_rollbacks") or data.get("rollbacks", [])),
            "telemetry_summaries": list(data.get("telemetry_summaries", {}).values()) if isinstance(data.get("telemetry_summaries"), dict) else data.get("telemetry_summaries", []),
        }
        ooda_kwargs = {
            "approval_decisions": list(data.get("approval_decisions", {}).values()) if isinstance(data.get("approval_decisions"), dict) else data.get("approval_decisions", []),
            "mutation_reviews": list(data.get("mutation_reviews", {}).values()) if isinstance(data.get("mutation_reviews"), dict) else data.get("mutation_reviews", []),
        }

        class _PersonaShim:
            def __init__(outer_self):
                outer_self.outer = self
            def list_personas(outer_self, **kw):
                return outer_self.outer.list_personas(**kw)
            def get_persona(outer_self, pid):
                return outer_self.outer.get_persona(pid)
            def get_bindings_for_persona(outer_self, pid):
                return outer_self.outer.get_bindings_for_persona(pid)
            def list_sessions_for_persona(outer_self, pid, **kw):
                return []
            def list_teaching_sessions_for_persona(outer_self, pid, **kw):
                return []
            def get_persona_capabilities(outer_self, pid):
                return outer_self.outer.get_capability_snapshot_for_persona(pid)
            def get_capability_snapshot_for_persona(outer_self, pid):
                return outer_self.outer.get_capability_snapshot_for_persona(pid)

        from ports.persona_training import PersonaTrainingDomainPort
        training_port = PersonaTrainingDomainPort(persona_port=_PersonaShim())

        self.ports = create_in_memory_read_surface_ports(
            persona_capital_runtime_kwargs=persona_capital_kwargs,
            lifecycle_telemetry_governance_kwargs=lifecycle_kwargs,
            ooda_management_kwargs=ooda_kwargs,
        )
        self.ports.persona_training = training_port

    def create_persona(self, **kwargs: Any) -> dict[str, Any]:
        pid = kwargs.get("persona_id") or kwargs.get("id")
        tenant_id = str(kwargs["tenant_id"]).strip()
        if not tenant_id:
            raise ValueError("admitted Persona fixtures require an explicit tenant_id")
        rec = dict(kwargs)
        rec["id"] = pid
        rec["persona_id"] = pid
        rec["tenant_id"] = tenant_id
        metadata = dict(rec.get("metadata") or {})
        metadata["tenant_id"] = tenant_id
        rec["metadata"] = metadata
        if "created_at" in rec and "updated_at" not in rec:
            rec["updated_at"] = rec["created_at"]
        self._data[pid] = rec
        if "personas" in self.data:
            if isinstance(self.data["personas"], dict):
                self.data["personas"][pid] = rec
            elif isinstance(self.data["personas"], list):
                self.data["personas"].append(rec)
        return rec

    def list_bindings(self, **kwargs: Any) -> list[dict[str, Any]]:
        val = self.data.get("bindings") or self.data.get("persona_bindings") or {}
        return list(val.values()) if isinstance(val, dict) else list(val)

    def list_runtime_bindings(self, **kwargs: Any) -> list[dict[str, Any]]:
        val = self.data.get("runtime_bindings") or {}
        return list(val.values()) if isinstance(val, dict) else list(val)

    def list_personas(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self._data.values())

    def get_persona(self, persona_id: Optional[str]) -> Optional[dict[str, Any]]:
        if not persona_id:
            return None
        return self._data.get(persona_id)

    def get_bindings_for_persona(self, persona_id: Optional[str]) -> list[dict[str, Any]]:
        if not persona_id:
            return []
        bindings = self.list_bindings()
        return [b for b in bindings if b.get("persona_id") == persona_id]

    def list_persona_league(self, **kwargs: Any) -> list[dict[str, Any]]:
        val = self.data.get("persona_league") or []
        if not val:
            personas = self.list_personas()
            return [
                {
                    "id": p.get("persona_id") or p.get("id"),
                    "persona_id": p.get("persona_id") or p.get("id"),
                    "name": p.get("name"),
                    "rank": i + 1,
                    "league_tier": "champion",
                    "score": 90.0,
                }
                for i, p in enumerate(personas)
            ]
        return list(val.values()) if isinstance(val, dict) else list(val)

    def list_evolution_decisions(self, **kwargs: Any) -> list[dict[str, Any]]:
        if self.evolution_decisions_override is not None:
            return self.evolution_decisions_override(**kwargs)
        val = self.data.get("evolution_decisions") or {}
        return list(val.values()) if isinstance(val, dict) else list(val)

    def get_capability_snapshot_for_persona(self, persona_id: Optional[str]) -> Optional[dict[str, Any]]:
        snaps = self.data.get("capability_snapshots") or {}
        if isinstance(snaps, dict) and persona_id in snaps:
            return snaps[persona_id]
        return {"persona_id": persona_id, "capabilities": []}

    def put_ranking_snapshot(self, record: dict[str, Any]) -> dict[str, Any]:
        self.data.setdefault("ranking_snapshots", {})[record.get("ranking_snapshot_id") or record.get("id")] = record
        return record

    def get_ranking_snapshot(self, snapshot_id: str) -> Optional[dict[str, Any]]:
        return (self.data.get("ranking_snapshots") or {}).get(snapshot_id)

    def get_quarterly_ranking_snapshot(self, period: str = "2026Q2", formula_version: str = "v1") -> Optional[dict[str, Any]]:
        items = []
        for i, p in enumerate(self.list_personas()):
            pid = p.get("persona_id") or p.get("id")
            items.append({
                "persona_id": pid,
                "rank": i + 1,
                "quarter": period,
                "score_field": "overall_score",
                "overall_score": 85.0,
            })
        import hashlib
        content_hash = hashlib.sha256(json.dumps(items, sort_keys=True).encode("utf-8")).hexdigest()
        return {
            "id": f"ranking-snapshot-{period}-{formula_version}",
            "period": period,
            "formula_version": formula_version,
            "items": items,
            "content_digest": content_hash,
            "created_at": "2026-06-03T08:00:00Z",
        }

    def dataset_source(self, dataset: str) -> str:
        key = dataset
        if dataset == "persona_bindings" and "persona_bindings" not in self.data:
            key = "bindings"
        if key in self.data:
            return "local_snapshot" if self.data[key] is not None else "missing"
        return self.ports.dataset_source(dataset)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.ports, name, None)
        if attr is not None and callable(attr):
            def _safe_wrapper(*args: Any, **kwargs: Any) -> Any:
                try:
                    return attr(*args, **kwargs)
                except TypeError:
                    return attr(*args)
            return _safe_wrapper
        if attr is not None:
            return attr
        if name.startswith("list_") and name[5:] in self.data:
            val = self.data[name[5:]]
            items = list(val.values()) if isinstance(val, dict) else val
            return lambda **kw: items
        if name.startswith("get_") and name[4:] in self.data:
            val = self.data[name[4:]]
            if isinstance(val, dict):
                return lambda item_id, **kw: val.get(item_id)
        raise AttributeError(f"'_PersonaFleetTestStore' has no attribute '{name}'")


def _admit_b3_fixture_personas(data: dict[str, Any]) -> None:
    """Declare only the B3 contract's known fixtures in its test tenant."""

    personas = data.get("personas")
    if not isinstance(personas, dict):
        return
    for persona_id, fixture in B3_EXPLICIT_ADMITTED_PERSONAS.items():
        personas.setdefault(persona_id, json.loads(json.dumps(fixture)))
    for persona_id in B3_ADMITTED_FIXTURE_PERSONA_IDS:
        record = personas.get(persona_id)
        if not isinstance(record, dict):
            continue
        metadata = record.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
            record["metadata"] = metadata
        record["tenant_id"] = B3_ADMITTED_FIXTURE_TENANT_ID
        metadata["tenant_id"] = B3_ADMITTED_FIXTURE_TENANT_ID


class _FakeOwner:
    def put_ranking_snapshot(self, snapshot: Any) -> Any:
        return snapshot
    def record_action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}
    def create_persona(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}
    def update_persona(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

class _FakeCommandStore:
    def _get_all_commands(self) -> list[Any]:
        return []
    def record_action(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}
    def get_all(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

def _create_app(store: Any) -> FastAPI:
    os.environ["PANTHEON_BFF_AUTH_STUB"] = "true"
    os.environ["PANTHEON_BFF_AUTH_MODE"] = "permissive"

    class _StoreProxy:
        def __init__(self, target_getter: Any) -> None:
            self._target_getter = target_getter
        def __getattr__(self, name: str) -> Any:
            return getattr(self._target_getter(), name)
        def __setattr__(self, name: str, value: Any) -> None:
            if name == "_target_getter":
                super().__setattr__(name, value)
            else:
                setattr(self._target_getter(), name, value)

    app = FastAPI()
    app.state.store = store
    proxy = _StoreProxy(lambda: app.state.store)

    service = PersonaService(
        read_store=proxy,
        write_owner=_FakeOwner(),
        ranking_write_owner=_FakeOwner(),
        command_store=_FakeCommandStore(),
    )
    app.state.service = service

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and "error" in detail:
            return JSONResponse(status_code=exc.status_code, content=detail)
        return JSONResponse(status_code=exc.status_code, content={"error": detail})

    app.include_router(create_personas_router(service=service, get_read_store=lambda: app.state.store))
    return app


def _fresh_client(td: str) -> TestClient:
    snapshot_path = os.path.join(td, "read_surfaces.json")
    if os.path.exists(snapshot_path):
        try:
            with open(snapshot_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = dict(_load_default_fixture_pack_datasets())
    else:
        default_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "read_surfaces.json")
        if os.path.exists(default_path):
            try:
                with open(default_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = dict(_load_default_fixture_pack_datasets())
        else:
            data = dict(_load_default_fixture_pack_datasets())

    raw_fixture = _load_default_fixture_pack_datasets()
    for k, v in raw_fixture.items():
        if k not in data or not data[k]:
            data[k] = v
        elif isinstance(data[k], dict) and isinstance(v, dict):
            data[k] = {**data[k], **v}
        elif isinstance(data[k], list) and isinstance(v, list):
            data[k] = [*data[k], *v]

    _admit_b3_fixture_personas(data)
    store = _PersonaFleetTestStore(data)
    app = _create_app(store)
    return TestClient(app)


def test_persona_fleet_treats_deployed_lifecycle_as_operational() -> None:
    health = _project_persona_fleet_health(
        persona={"persona_id": "persona-deployed", "lifecycle_state": "deployed"},
        runtime_bindings=[{"runtime_id": "runtime-deployed", "status": "active"}],
        telemetry_summaries=[{"runtime_id": "runtime-deployed", "collected_at": "2026-06-03T08:00:00Z"}],
        active_incidents=[],
    )

    assert health["status"] == "healthy"
    assert "persona_lifecycle_not_active" not in health["reasons"]


def test_persona_fleet_composes_persona_bindings_telemetry_training_and_evolution() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        resp = client.get("/bff/management/persona-fleet", headers=OPERATOR_HEADERS)

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(json.dumps(body).encode("utf-8")) < 250_000
        assert set(body) == {"data", "page_info", "meta"}
        assert set(body["data"]) == {"items", "summary"}
        assert "items" not in body
        assert "summary" not in body
        assert "persona_fleet" not in body["data"]
        assert "persona_league" not in body["data"]
        assert "capital_pools" not in body["data"]
        assert "runtime_bindings" not in body["data"]
        assert "human_inbox" not in body["data"]
        assert body["data"]["summary"]["total_personas"] >= 1
        assert body["meta"]["surfaces"]["persona_fleet"]["source"] in {
            "bff_composed_slim_list",
            "service_store",
            "local_snapshot",
        }

        alpha = next(item for item in body["data"]["items"] if item["id"] == "persona-alpha")
        assert alpha["name"] == "Alpha Persona"
        assert alpha["capital_pool_id"] is None
        assert alpha["legacy_paper_capital_pool_id"] == "pool-main"
        assert alpha["health"] in {"healthy", "degraded", "critical"}
        assert alpha["governance_required"] is True
        assert "data_source_summary" in alpha
        assert "data_sources" in alpha
        assert "research_summary" in alpha
        assert "performance_summary" in alpha
        assert not PERSONA_FLEET_FORBIDDEN_LIST_KEYS.intersection(alpha)
        assert len(json.dumps(alpha).encode("utf-8")) < PERSONA_FLEET_ROW_HARD_LIMIT_BYTES

        tw = next(item for item in body["data"]["items"] if item["id"] == "persona-tw-equity")
        assert tw["data_source_summary"]["provider_count"] == 5
        assert tw["data_source_summary"]["provider_status_counts"]["read_ok"] >= 1
        assert [source["provider_key"] for source in tw["data_sources"]] == [
            "shioaji",
            "twse",
            "tpex",
            "mops",
            "finmind",
        ]
        assert tw["data_sources"][0] == {
            "provider_key": "shioaji",
            "provider": "Shioaji quote",
            "market": "TW",
            "source_class": "broker_execution",
            "status": "read_ok",
            "order_capable_provider": True,
            "read_only": True,
            "order_side_effects_allowed": False,
            "capital_side_effects_allowed": False,
        }
        assert "evidence_ref" not in tw["data_sources"][0]
        assert not PERSONA_FLEET_FORBIDDEN_LIST_KEYS.intersection(tw)
        assert tw["research_summary"]["current_project_count"] == 1
        assert tw["research_summary"]["stage"] == "management_review_linked"
        assert len(json.dumps(tw).encode("utf-8")) < PERSONA_FLEET_ROW_HARD_LIMIT_BYTES
        assert body["data"]["summary"]["execution_boundary"] == {
            "approved_artifacts_only": True,
            "live_capital_side_effects": False,
            "human_gate_required_for_capital_changes": True,
        }
        assert body["meta"]["related"]["human_inbox"]["href"] == "/bff/management/human-inbox"


def test_persona_fleet_supports_health_filter_and_pagination() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        all_resp = client.get(
            "/bff/management/persona-fleet?page_size=50",
            headers=OPERATOR_HEADERS,
        )
        assert all_resp.status_code == 200, all_resp.text
        existing_health = all_resp.json()["data"]["items"][0]["health"]
        resp = client.get(
            f"/bff/management/persona-fleet?health={existing_health}&page_size=1",
            headers=OPERATOR_HEADERS,
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["page_info"]["page_size"] == 1
        assert len(body["data"]["items"]) == 1
        assert body["data"]["items"][0]["health"] == existing_health
        assert body["data"]["summary"]["total_personas"] >= 1
        assert "page_info" not in body["data"]

        existing_stage = all_resp.json()["data"]["items"][0]["deployment_stage"]
        stage_resp = client.get(
            f"/bff/management/persona-fleet?deployment_stage={existing_stage}&page_size=50",
            headers=OPERATOR_HEADERS,
        )
        assert stage_resp.status_code == 200, stage_resp.text
        stage_items = stage_resp.json()["data"]["items"]
        assert stage_items
        assert {item["deployment_stage"] for item in stage_items} == {existing_stage}


def test_persona_fleet_compact_sources_use_market_defaults_for_custom_crypto_rows() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        token = personas_service._current_persona_service.set(client.app.state.service)
        try:
            persona = {
                "id": "persona-custom-crypto",
                "persona_id": "persona-custom-crypto",
                "name": "Crypto-Alt-Hunter",
                "lifecycle_state": "paper_owner",
                "metadata": {},
            }
            context_metadata, context_persona = _persona_fleet_context_overlay(
                persona,
                {},
                _persona_fleet_context_defaults_by_market(),
            )
            row = _project_persona_fleet_list_row(
                persona=persona,
                league_entry={},
                binding={},
                runtime={},
                active_incidents=[],
                telemetry_summaries=[],
                context_metadata=context_metadata,
                context_persona=context_persona,
                snapshot_at="2026-07-03T00:00:00Z",
            )

            assert row is not None
            assert row["data_source_summary"]["provider_count"] == 2
            assert [source["provider_key"] for source in row["data_sources"]] == ["kraken", "coingecko"]
            assert [source["status"] for source in row["data_sources"]] == [
                "datasource_smoke_ok",
                "read_unavailable",
            ]
        finally:
            personas_service._current_persona_service.reset(token)


def test_persona_fleet_requires_authentication() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        resp = client.get("/bff/management/persona-fleet")

        assert resp.status_code == 401, resp.text
        body = resp.json()
        error = body.get("error") or (body.get("detail") or {}).get("error") or {}
        assert error["code"] in {"AUTH_REQUIRED", "AUTH_REQUIRED"}


def test_legacy_management_fleet_alias_is_not_registered() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        resp = client.get("/bff/management/fleet", headers=OPERATOR_HEADERS)

        assert resp.status_code == 404, resp.text


def test_persona_fleet_mutation_evolution_contract() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        persona_id = "persona-20260528-04688755"
        client.app.state.store.create_persona(
            persona_id=persona_id,
            tenant_id="pantheon-dev",
            name="Crypto-Alt-Hunter",
            actor_id="pantheon-dev-browser",
            created_at="2026-06-03T08:00:00Z",
            lifecycle_state="active",
            metadata={
                "deployment_stage": "paper",
                "capital_mode": "paper",
            },
        )

        decisions = []
        decision_reads = 0

        def list_decisions(**_kwargs):
            nonlocal decision_reads
            decision_reads += 1
            return decisions

        client.app.state.store.list_evolution_decisions = list_decisions

        resp = client.get("/bff/management/persona-fleet?page_size=50", headers=OPERATOR_HEADERS)
        assert resp.status_code == 200, resp.text
        fallback = next(item for item in resp.json()["data"]["items"] if item["id"] == persona_id)
        assert decision_reads == 1
        assert fallback["last_mutation_kind"] == "fleet_summary"
        assert fallback["mutation_entry_id"] is None
        assert fallback["evolution_entry_id"] is None
        assert fallback["mutation_confidence"] == "fallback"
        assert fallback["last_mutation_at"] == "2026-06-03T08:00:00Z"
        assert any("No formal mutation entry id declared" in diag for diag in fallback["mutation_diagnostics"])
        assert fallback["evolution_href"] == (
            f"/management/evolution-journal?persona={persona_id}&source=fleet_summary"
        )

        personas_service._persona_fleet_shared_cache_clear()
        decisions[:] = [
            {
                "id": "evo-dec-focus",
                "decision_id": "evo-dec-focus",
                "target_id": persona_id,
                "action_type": "retrain",
                "risk_level": "medium",
                "status": "approved",
                "created_at": "2026-06-05T12:00:00Z",
                "updated_at": "2026-06-05T12:00:00Z",
            }
        ]

        resp = client.get("/bff/management/persona-fleet?page_size=50", headers=OPERATOR_HEADERS)
        assert resp.status_code == 200, resp.text
        formal = next(item for item in resp.json()["data"]["items"] if item["id"] == persona_id)
        assert formal["last_mutation_kind"] == "formal_mutation"
        assert formal["mutation_entry_id"] == "evo-dec-focus"
        assert formal["evolution_entry_id"] == "evo-dec-focus"
        assert formal["mutation_confidence"] == "formal"
        assert formal["last_mutation_label"] == "2026-06-05"
        assert formal["last_mutation_at"] == "2026-06-05T12:00:00Z"
        assert formal["evolution_href"] == (
            f"/management/evolution-journal?persona={persona_id}&mutation_review=evo-dec-focus"
        )

        decisions[:] = [
            {
                "id": "NaN",
                "decision_id": "NaN",
                "target_id": persona_id,
                "action_type": "retrain",
                "risk_level": "medium",
                "status": "approved",
                "created_at": "2026-06-06T12:00:00Z",
                "updated_at": "2026-06-06T12:00:00Z",
            },
            {
                "id": "2026-06-06",
                "decision_id": "2026-06-06",
                "target_id": persona_id,
                "action_type": "retrain",
                "risk_level": "medium",
                "status": "approved",
                "created_at": "2026-06-06T11:00:00Z",
                "updated_at": "2026-06-06T11:00:00Z",
            }
        ]

        personas_service._persona_fleet_shared_cache_clear()
        resp = client.get("/bff/management/persona-fleet?page_size=50", headers=OPERATOR_HEADERS)
        invalid = next(item for item in resp.json()["data"]["items"] if item["id"] == persona_id)
        assert invalid["last_mutation_kind"] == "fleet_summary"
        assert invalid["mutation_entry_id"] is None
        assert invalid["evolution_entry_id"] is None
        assert "NaN" not in invalid["evolution_href"]
        assert "2026-06-06" not in invalid["evolution_href"]

        unavailable = _persona_fleet_mutation_projection(
            persona_id=persona_id,
            updated_at=None,
            evolution_decisions=[],
            artifact_ids=set(),
            incident_ids=set(),
        )
        assert unavailable["last_mutation_kind"] == "unavailable"
        assert unavailable["evolution_href"] is None


def _seed_paper_trading_binding_and_ledger(
    store: _PersonaFleetTestStore,
    *,
    persona_id: str,
    tenant_id: str = B3_ADMITTED_FIXTURE_TENANT_ID,
) -> None:
    """Seed an authoritative tenant/persona paper binding and ledger telemetry for a test persona."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    quarter_number = ((now.month - 1) // 3) + 1
    start_month = ((quarter_number - 1) * 3) + 1
    q_start = datetime(now.year, start_month, 1, tzinfo=timezone.utc)
    q_end = (
        datetime(now.year + 1, 1, 1, tzinfo=timezone.utc)
        if quarter_number == 4
        else datetime(now.year, start_month + 3, 1, tzinfo=timezone.utc)
    )
    sample_1_at = (q_start + timedelta(days=1)).strftime("%Y-%m-%dT05:30:00Z")
    sample_2_at = (q_start + timedelta(days=2)).strftime("%Y-%m-%dT05:30:00Z")
    fill_at = (q_start + timedelta(days=1, hours=2)).strftime("%Y-%m-%dT02:00:05Z")
    order_at = (q_start + timedelta(days=1, hours=2)).strftime("%Y-%m-%dT02:00:00Z")
    q_start_iso = q_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    q_end_iso = q_end.strftime("%Y-%m-%dT%H:%M:%SZ")

    binding_id = f"rb-{persona_id}"
    runtime_id = f"rt-{persona_id}"
    capital_binding_id = f"cb-{persona_id}"
    pool_id = f"pool-{persona_id}"
    paper_ledger_id = f"paper-ledger-{persona_id}"

    bindings = store.data.setdefault("bindings", {})
    if isinstance(bindings, dict):
        bindings[capital_binding_id] = {
            "id": capital_binding_id,
            "binding_id": capital_binding_id,
            "persona_id": persona_id,
            "capital_pool_id": pool_id,
            "role": "paper_owner",
            "status": "active",
            "validity": "active",
            "allowed_deployment_scope": "paper",
        }
    elif isinstance(bindings, list):
        bindings.append(
            {
                "id": capital_binding_id,
                "binding_id": capital_binding_id,
                "persona_id": persona_id,
                "capital_pool_id": pool_id,
                "role": "paper_owner",
                "status": "active",
                "validity": "active",
                "allowed_deployment_scope": "paper",
            }
        )

    runtime_binding = {
        "id": binding_id,
        "binding_id": binding_id,
        "runtime_binding_id": binding_id,
        "runtime_id": runtime_id,
        "persona_id": persona_id,
        "persona_capital_binding_id": capital_binding_id,
        "capital_pool_id": pool_id,
        "tenant_id": tenant_id,
        "deployment_stage": "paper",
        "deployment_mode": "paper",
        "status": "active",
        "state": "active",
        "activated_at": q_start_iso,
        "created_at": q_start_iso,
        "metadata": {
            "tenant_id": tenant_id,
            "paper_ledger_id": paper_ledger_id,
        },
    }
    runtime_bindings = store.data.setdefault("runtime_bindings", {})
    if isinstance(runtime_bindings, dict):
        runtime_bindings[binding_id] = runtime_binding
    elif isinstance(runtime_bindings, list):
        runtime_bindings.append(runtime_binding)

    telemetry_summary = {
        "runtime_id": runtime_id,
        "binding_id": binding_id,
        "runtime_binding_id": binding_id,
        "tenant_id": tenant_id,
        "deployment_stage": "paper",
        "collected_at": sample_2_at,
        "last_event_at": sample_2_at,
        "pnl": 500.0,
        "pnl_at": sample_2_at,
        "pnl_binding_id": binding_id,
        "pnl_period_start_at": q_start_iso,
        "pnl_currency": "TWD",
        "pnl_definition": "fill_cash_ledger_mark_to_market",
        "initial_cash": 100000.0,
        "portfolio_value": 100500.0,
        "ledger_cash": 80000.0,
        "ledger_cash_fill_count": 2,
        "ledger_fill_count": 2,
        "executed_trade_count": 2,
        "total_trades": 2,
        "drawdown": 0.0,
        "drawdown_at": sample_2_at,
        "avg_slippage_bps": 0.0,
        "avg_slippage_bps_at": sample_2_at,
        "quarter_equity_observations": [
            {
                "schema_version": "quarter_equity.v1",
                "status": "known",
                "reason": None,
                "runtime_id": runtime_id,
                "binding_id": binding_id,
                "event_id": f"ev-{runtime_id}-1",
                "as_of": sample_1_at,
                "period_start_at": q_start_iso,
                "pnl": 250.0,
                "equity": 100250.0,
                "initial_cash": 100000.0,
                "cash": 80000.0,
                "currency": "TWD",
                "fill_count": 1,
                "valuation_method": "fill_cash_ledger_mark_to_market",
            },
            {
                "schema_version": "quarter_equity.v1",
                "status": "known",
                "reason": None,
                "runtime_id": runtime_id,
                "binding_id": binding_id,
                "event_id": f"ev-{runtime_id}-2",
                "as_of": sample_2_at,
                "period_start_at": q_start_iso,
                "pnl": 500.0,
                "equity": 100500.0,
                "initial_cash": 100000.0,
                "cash": 80000.0,
                "currency": "TWD",
                "fill_count": 2,
                "valuation_method": "fill_cash_ledger_mark_to_market",
            },
        ],
        "order_execution_observations": [
            {
                "kind": "submission",
                "runtime_id": runtime_id,
                "binding_id": binding_id,
                "order_id": f"ord-{runtime_id}-1",
                "event_id": f"ev-ord-{runtime_id}-1",
                "as_of": order_at,
                "quantity": 10.0,
            },
            {
                "kind": "fill",
                "fill_id": f"fill-{runtime_id}-1",
                "runtime_id": runtime_id,
                "binding_id": binding_id,
                "order_id": f"ord-{runtime_id}-1",
                "event_id": f"ev-fill-{runtime_id}-1",
                "as_of": fill_at,
                "quantity": 10.0,
            },
        ],
        "fill_rate_details": {
            "status": "known",
            "numerator": 10.0,
            "denominator": 10.0,
            "basis": "filled_over_submitted_quantity",
            "unit": "shares",
            "window": {
                "start_at": q_start_iso,
                "end_exclusive_at": q_end_iso,
                "as_of": fill_at,
            },
        },
        "fill_rate": 1.0,
        "position_count": 1,
        "positions": [
            {
                "symbol": "0050.TWSE",
                "quantity": 10,
                "average_price": 2000.0,
                "realized_pnl": 0.0,
                "currency": "TWD",
            }
        ],
        "last_fill": {
            "symbol": "0050.TWSE",
            "currency": "TWD",
            "occurred_at": fill_at,
        },
    }
    summaries = store.data.setdefault("telemetry_summaries", {})
    if isinstance(summaries, dict):
        summaries[runtime_id] = telemetry_summary
    elif isinstance(summaries, list):
        summaries.append(telemetry_summary)

    def _list_telemetry_summaries(**_kwargs: Any) -> list[dict[str, Any]]:
        val = store.data.get("telemetry_summaries") or {}
        return list(val.values()) if isinstance(val, dict) else list(val)

    def _get_telemetry_summary(target_runtime_id: str, **_kwargs: Any) -> Optional[dict[str, Any]]:
        val = store.data.get("telemetry_summaries") or {}
        if isinstance(val, dict) and target_runtime_id in val:
            return val[target_runtime_id]
        return store.ports.get_telemetry_summary(target_runtime_id)

    store.list_telemetry_summaries = _list_telemetry_summaries
    store.get_telemetry_summary = _get_telemetry_summary


def test_paper_persona_fleet_rank_matches_quarterly_ranking_target() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        persona_id = "persona-20260528-04688755"
        client.app.state.store.create_persona(
            persona_id=persona_id,
            tenant_id="pantheon-dev",
            name="Crypto-Alt-Hunter",
            actor_id="pantheon-dev-browser",
            created_at="2026-06-03T08:00:00Z",
            lifecycle_state="active",
            metadata={
                "deployment_stage": "paper",
                "capital_mode": "paper",
            },
        )
        _seed_paper_trading_binding_and_ledger(
            client.app.state.store,
            persona_id=persona_id,
            tenant_id="pantheon-dev",
        )

        fleet_resp = client.get(
            "/bff/management/persona-fleet?page_size=100",
            headers=OPERATOR_HEADERS,
        )
        ranking_resp = client.get(
            "/bff/management/quarterly-ranking?page_size=200",
            headers=OPERATOR_HEADERS,
        )
        assert fleet_resp.status_code == 200, fleet_resp.text
        assert ranking_resp.status_code == 200, ranking_resp.text

        fleet_row = next(
            item for item in fleet_resp.json()["data"]["items"]
            if item["id"] == persona_id
        )
        ranking_row = next(
            item for item in ranking_resp.json()["data"]["items"]
            if item["persona_id"] == persona_id
        )
        assert fleet_row["capital_mode"] == "paper"
        assert ranking_row["rank"] == 1
        assert ranking_row["score"] is not None
        assert fleet_row["league_rank"] == ranking_row["rank"]
        assert fleet_row["league_score"] == ranking_row["score"]
        assert fleet_row["rank"]["basis"] == "quarterly_ranking"
        assert fleet_row["rank"]["period"] == "quarter"


def test_paper_rank_snapshot_is_captured_before_broader_fleet_reads() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        persona_id = "persona-20260528-04688755"
        client.app.state.store.create_persona(
            persona_id=persona_id,
            tenant_id="pantheon-dev",
            name="Crypto-Alt-Hunter",
            actor_id="pantheon-dev-browser",
            created_at="2026-06-03T08:00:00Z",
            lifecycle_state="active",
            metadata={
                "deployment_stage": "paper",
                "capital_mode": "paper",
            },
        )
        _seed_paper_trading_binding_and_ledger(
            client.app.state.store,
            persona_id=persona_id,
            tenant_id="pantheon-dev",
        )
        expected_resp = client.get(
            "/bff/management/quarterly-ranking?page_size=200",
            headers=OPERATOR_HEADERS,
        )
        assert expected_resp.status_code == 200, expected_resp.text
        expected = next(
            item for item in expected_resp.json()["data"]["items"]
            if item["persona_id"] == persona_id
        )
        assert expected["rank"] == 1
        assert expected["score"] is not None

        list_personas = client.app.state.store.list_personas
        broader_fleet_read_seen = False

        def order_sensitive_list_personas(*args, **kwargs):
            nonlocal broader_fleet_read_seen
            include_defaults = bool(kwargs.get("include_market_persona_defaults"))
            if include_defaults:
                broader_fleet_read_seen = True
            elif broader_fleet_read_seen:
                return []
            return list_personas(*args, **kwargs)

        client.app.state.store.list_personas = order_sensitive_list_personas
        fleet_resp = client.get(
            "/bff/management/persona-fleet?page_size=100",
            headers=OPERATOR_HEADERS,
        )
        assert fleet_resp.status_code == 200, fleet_resp.text
        fleet_row = next(
            item for item in fleet_resp.json()["data"]["items"]
            if item["id"] == persona_id
        )
        assert broader_fleet_read_seen is True
        assert fleet_row["league_rank"] == expected["rank"]
        assert fleet_row["league_score"] == expected["score"]
        assert fleet_row["rank"]["basis"] == "quarterly_ranking"


def test_sd_agc_03_persona_list_fleet_detail_admitted_identity_symmetry() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        list_resp = client.get("/bff/personas?page_size=100", headers=OPERATOR_HEADERS)
        fleet_resp = client.get("/bff/management/persona-fleet?page_size=100", headers=OPERATOR_HEADERS)

        assert list_resp.status_code == 200, list_resp.text
        assert fleet_resp.status_code == 200, fleet_resp.text

        list_items = list_resp.json()["data"]
        fleet_items = fleet_resp.json()["data"]["items"]

        list_ids = [item["id"] for item in list_items]
        fleet_ids = [item["id"] for item in fleet_items]

        # Invariant 1: Persona list and fleet share identical admitted identity set
        assert set(list_ids) == set(fleet_ids)
        assert len(list_ids) == len(fleet_ids)
        assert len(list_ids) >= 1

        # Invariant 2: Page info and summary totals are consistent
        list_page_info = list_resp.json()["page_info"]
        fleet_summary = fleet_resp.json()["data"]["summary"]
        assert list_page_info["canonical_total"] == len(list_ids)
        assert fleet_summary["canonical_total"] == len(fleet_ids)

        # Invariant 3: Every fleet detail link resolves with 200 and the same ID
        for item in fleet_items:
            persona_id = item["id"]
            detail_resp = client.get(f"/bff/personas/{persona_id}", headers=OPERATOR_HEADERS)
            assert detail_resp.status_code == 200, f"Detail lookup for {persona_id} failed: {detail_resp.text}"
            detail_data = detail_resp.json()["data"]
            assert detail_data["id"] == persona_id
            assert detail_data["name"]


def test_sd_agc_03_foreign_identities_and_unadmitted_catalog_defaults_return_404() -> None:
    with tempfile.TemporaryDirectory() as td:
        # Store without fallback - only dev-probe is admitted
        store = _PersonaFleetTestStore(
            {
                "personas": [
                    {
                        "id": "persona-dev-probe",
                        "persona_id": "persona-dev-probe",
                        "name": "dev-probe",
                        "lifecycle_state": "paper",
                        "status": "healthy",
                        "created_at": "2026-06-03T08:27:44Z",
                        "updated_at": "2026-06-03T08:27:44Z",
                        "metadata": {"owner": "pantheon-dev-browser", "tenant_id": "pantheon-dev"},
                        "canonicalWriteAuthority": "persona_registry_service",
                        "persistenceMode": "bff_local_dev_store",
                    },
                    {
                        "id": "persona-other-tenant",
                        "persona_id": "persona-other-tenant",
                        "name": "other-tenant-persona",
                        "lifecycle_state": "paper",
                        "status": "healthy",
                        "created_at": "2026-06-03T08:27:44Z",
                        "updated_at": "2026-06-03T08:27:44Z",
                        "metadata": {"owner": "pantheon-dev-browser", "tenant_id": "tenant-other"},
                        "canonicalWriteAuthority": "persona_registry_service",
                        "persistenceMode": "bff_local_dev_store",
                    },
                ]
            }
        )
        store._data = {
            "persona-dev-probe": {
                "id": "persona-dev-probe",
                "persona_id": "persona-dev-probe",
                "name": "dev-probe",
                "lifecycle_state": "paper",
                "status": "healthy",
                "created_at": "2026-06-03T08:27:44Z",
                "updated_at": "2026-06-03T08:27:44Z",
                "metadata": {"owner": "pantheon-dev-browser", "tenant_id": "pantheon-dev"},
                "canonicalWriteAuthority": "persona_registry_service",
                "persistenceMode": "bff_local_dev_store",
            },
            "persona-other-tenant": {
                "id": "persona-other-tenant",
                "persona_id": "persona-other-tenant",
                "name": "other-tenant-persona",
                "lifecycle_state": "paper",
                "status": "healthy",
                "created_at": "2026-06-03T08:27:44Z",
                "updated_at": "2026-06-03T08:27:44Z",
                "metadata": {"owner": "pantheon-dev-browser", "tenant_id": "tenant-other"},
                "canonicalWriteAuthority": "persona_registry_service",
                "persistenceMode": "bff_local_dev_store",
            },
        }

        app = _create_app(store)
        client = TestClient(app)

        # 1. Admitted persona resolves
        admitted_resp = client.get("/bff/personas/persona-dev-probe", headers=OPERATOR_HEADERS)
        assert admitted_resp.status_code == 200, admitted_resp.text
        assert admitted_resp.json()["data"]["id"] == "persona-dev-probe"

        # 2. Foreign-tenant persona returns 404
        foreign_resp = client.get("/bff/personas/persona-other-tenant", headers=OPERATOR_HEADERS)
        assert foreign_resp.status_code == 404, foreign_resp.text
        assert foreign_resp.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

        # 3. Unadmitted catalog default returns 404 (not ghost navigable)
        catalog_default_resp = client.get("/bff/personas/persona-crypto", headers=OPERATOR_HEADERS)
        assert catalog_default_resp.status_code == 404, catalog_default_resp.text
        assert catalog_default_resp.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

        # 4. Unknown random identity returns 404
        unknown_resp = client.get("/bff/personas/persona-nonexistent-999", headers=OPERATOR_HEADERS)
        assert unknown_resp.status_code == 404, unknown_resp.text
        assert unknown_resp.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

        # 5. List and Fleet contain only persona-dev-probe
        fleet_resp = client.get("/bff/management/persona-fleet", headers=OPERATOR_HEADERS)
        assert fleet_resp.status_code == 200
        fleet_items = fleet_resp.json()["data"]["items"]
        assert len(fleet_items) == 1
        assert fleet_items[0]["id"] == "persona-dev-probe"
        assert fleet_resp.json()["data"]["summary"]["catalog_default_total"] > 0


def test_persona_fleet_returns_200_for_operator_and_viewer_with_read_surface_ports() -> None:
    """Acceptance criterion 4: GET management persona-fleet returns 200 for authenticated operator and viewer cases used by the hosted journey."""
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        backing_store = client.app.state.store
        ports = create_read_surface_ports(persona_registry_store=backing_store)
        assert isinstance(ports, ReadSurfacePorts)

        app = _create_app(ports)
        port_client = TestClient(app)

        op_resp = port_client.get("/bff/management/persona-fleet", headers=OPERATOR_HEADERS)
        assert op_resp.status_code == 200, op_resp.text
        assert "items" in op_resp.json()["data"]

        viewer_headers = {"Authorization": "Bearer viewer-b3:viewer"}
        viewer_resp = port_client.get("/bff/management/persona-fleet", headers=viewer_headers)
        assert viewer_resp.status_code == 200, viewer_resp.text
        assert "items" in viewer_resp.json()["data"]


def test_persona_fleet_returns_top_level_owner_and_filters_by_q_when_metadata_lacks_owner() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        persona_id = "persona-chain-4923-research"
        top_level_owner = "operator-chain-4923-owner"
        client.app.state.store.create_persona(
            persona_id=persona_id,
            tenant_id="pantheon-dev",
            name="Chain 4923 Research Persona",
            owner=top_level_owner,
            created_at="2026-11-07T00:00:00Z",
            lifecycle_state="active",
            metadata={
                "data_scope": "regular",
                "persona_class": "research",
                "requested_by": top_level_owner,
            },
        )

        resp = client.get("/bff/management/persona-fleet?page_size=100", headers=OPERATOR_HEADERS)
        assert resp.status_code == 200, resp.text
        row = next(item for item in resp.json()["data"]["items"] if item["id"] == persona_id)
        assert row["owner"] == top_level_owner

        q_owner_resp = client.get(
            f"/bff/management/persona-fleet?q={top_level_owner}&page_size=100",
            headers=OPERATOR_HEADERS,
        )
        assert q_owner_resp.status_code == 200, q_owner_resp.text
        q_owner_ids = {item["id"] for item in q_owner_resp.json()["data"]["items"]}
        assert persona_id in q_owner_ids

        q_default_resp = client.get(
            "/bff/management/persona-fleet?q=pathreon-management&page_size=100",
            headers=OPERATOR_HEADERS,
        )
        assert q_default_resp.status_code == 200, q_default_resp.text
        q_default_ids = {item["id"] for item in q_default_resp.json()["data"]["items"]}
        assert persona_id not in q_default_ids


def test_persona_fleet_owner_precedence_and_default_fallback() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        store.create_persona(
            persona_id="persona-owner-meta-owner",
            tenant_id="pantheon-dev",
            name="Meta Owner Precedence",
            owner="top-level-owner-ignored",
            created_at="2026-11-07T00:00:00Z",
            lifecycle_state="active",
            metadata={
                "owner": "metadata-owner-wins",
                "owner_id": "metadata-owner-id-second",
            },
        )
        store.create_persona(
            persona_id="persona-owner-meta-owner-id",
            tenant_id="pantheon-dev",
            name="Meta Owner ID Precedence",
            owner="top-level-owner-ignored",
            created_at="2026-11-07T00:00:00Z",
            lifecycle_state="active",
            metadata={
                "owner_id": "metadata-owner-id-wins",
            },
        )
        store.create_persona(
            persona_id="persona-owner-default-fallback",
            tenant_id="pantheon-dev",
            name="Default Owner Fallback",
            created_at="2026-11-07T00:00:00Z",
            lifecycle_state="active",
            metadata={"data_scope": "regular"},
        )

        resp = client.get("/bff/management/persona-fleet?page_size=100", headers=OPERATOR_HEADERS)
        assert resp.status_code == 200, resp.text
        by_id = {item["id"]: item for item in resp.json()["data"]["items"]}
        assert by_id["persona-owner-meta-owner"]["owner"] == "metadata-owner-wins"
        assert by_id["persona-owner-meta-owner-id"]["owner"] == "metadata-owner-id-wins"
        assert by_id["persona-owner-default-fallback"]["owner"] == "pathreon-management"



def test_persona_fleet_rows_identical_with_digest_only_snapshot_identity() -> None:
    """BFF-PERSONA-HEALTH-AND-LEAGUE-READS-20261114: fleet rows and summary for
    identical inputs must not change when the ranking snapshot identity is derived
    from the digest only (new) versus a fully built snapshot record (previous)."""
    from services.rankings.snapshots import snapshot_record

    def _previous(items: Any, *, surface: str, period: str) -> Any:
        snapshot_id = snapshot_record(items, surface=surface, period=period).ranking_snapshot_id
        return (
            [
                {**{k: v for k, v in item.items() if k != "_snapshot_evidence_ref_ids"}, "ranking_snapshot_id": snapshot_id}
                for item in items
            ],
            snapshot_id,
        )

    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        new = client.get("/bff/management/persona-fleet", headers=OPERATOR_HEADERS)
        assert new.status_code == 200, new.text
        current = personas_service._pm12_attach_ranking_snapshot
        personas_service._pm12_attach_ranking_snapshot = _previous
        try:
            old = client.get("/bff/management/persona-fleet", headers=OPERATOR_HEADERS)
        finally:
            personas_service._pm12_attach_ranking_snapshot = current
        assert old.status_code == 200, old.text
        new_data, old_data = new.json()["data"], old.json()["data"]
        assert new_data["items"], "fixture must yield fleet rows"
        assert json.dumps(new_data["items"], sort_keys=True, default=str) == json.dumps(old_data["items"], sort_keys=True, default=str)
        assert json.dumps(new_data["summary"], sort_keys=True, default=str) == json.dumps(old_data["summary"], sort_keys=True, default=str)


def test_persona_fleet_prefers_active_binding_over_preceding_retired_binding() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: an older retired/degraded
    binding listed before a newer active/healthy binding for the same
    capital_pool_id (both same runtime_id lineage and pool-only distinct
    runtime_ids) must never leak into persona-fleet status or runtime_binding."""
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        personas_service._persona_fleet_shared_cache_clear()

        lineage_pid = "persona-lineage-active-binding"
        lineage_pool_id = "pool-lineage-shared"
        lineage_runtime_id = "rt-lineage-shared"
        store.create_persona(
            persona_id=lineage_pid,
            tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
            name="Lineage Trading Persona",
            actor_id="pantheon-dev-browser",
            created_at="2026-12-01T00:00:00Z",
            lifecycle_state="paper_running",
            status="active",
            metadata={
                "persona_class": "trading",
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "capital_pool_id": lineage_pool_id,
            },
        )

        pool_only_pid = "persona-pool-only-active-binding"
        pool_only_id = "pool-only-shared"
        store.create_persona(
            persona_id=pool_only_pid,
            tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
            name="Pool Only Trading Persona",
            actor_id="pantheon-dev-browser",
            created_at="2026-12-01T00:00:00Z",
            lifecycle_state="paper_running",
            status="active",
            metadata={
                "persona_class": "trading",
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "capital_pool_id": pool_only_id,
            },
        )

        # Preserve insertion order with retired bindings preceding active ones.
        runtime_bindings = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {
            "rb-3823397e": {
                "id": "rb-3823397e",
                "binding_id": "rb-3823397e",
                "runtime_binding_id": "rb-3823397e",
                "runtime_id": lineage_runtime_id,
                "persona_id": lineage_pid,
                "capital_pool_id": lineage_pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "retired",
                "effective_at": "2026-12-01T00:00:00Z",
                "retired_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
            "rb-202ac7f5": {
                "id": "rb-202ac7f5",
                "binding_id": "rb-202ac7f5",
                "runtime_binding_id": "rb-202ac7f5",
                "runtime_id": lineage_runtime_id,
                "persona_id": lineage_pid,
                "capital_pool_id": lineage_pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            "rb-pool-old-retired": {
                "id": "rb-pool-old-retired",
                "binding_id": "rb-pool-old-retired",
                "runtime_binding_id": "rb-pool-old-retired",
                "runtime_id": "rt-old-retired",
                "capital_pool_id": pool_only_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "degraded",
                "effective_at": "2026-12-01T00:00:00Z",
                "retired_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
            "rb-pool-new-active": {
                "id": "rb-pool-new-active",
                "binding_id": "rb-pool-new-active",
                "runtime_binding_id": "rb-pool-new-active",
                "runtime_id": "rt-new-active",
                "capital_pool_id": pool_only_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            **runtime_bindings,
        }

        telemetry_map = dict(store.data.get("telemetry_summaries") or {})
        telemetry_map["rt-old-retired"] = {
            "runtime_id": "rt-old-retired",
            "binding_id": "rb-pool-old-retired",
            "runtime_binding_id": "rb-pool-old-retired",
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-10T00:00:00Z",
            "pnl": -500.0,
            "drawdown": 0.25,
        }
        telemetry_map["rt-new-active"] = {
            "runtime_id": "rt-new-active",
            "binding_id": "rb-pool-new-active",
            "runtime_binding_id": "rb-pool-new-active",
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-29T00:00:00Z",
            "pnl": 500.0,
            "drawdown": 0.0,
        }
        store.data["telemetry_summaries"] = telemetry_map
        store.list_telemetry_summaries = lambda **_kw: list(store.data["telemetry_summaries"].values())
        store.get_telemetry_summary = lambda rid, **_kw: store.data["telemetry_summaries"].get(rid)

        resp = client.get(
            "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=100",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        by_id = {item["id"]: item for item in resp.json()["data"]["items"]}

        lineage_row = by_id[lineage_pid]
        assert lineage_row["runtime_binding"]["id"] == "rb-202ac7f5"
        assert lineage_row["runtime_binding"]["runtime_id"] == lineage_runtime_id
        assert lineage_row["runtime_binding"]["state"] == "active"
        assert lineage_row["status"] == "healthy"
        assert lineage_row["health"] == "healthy"
        assert "runtime_status_attention" not in lineage_row["runtime_health"]["reasons"]

        pool_only_row = by_id[pool_only_pid]
        assert pool_only_row["runtime_binding"]["id"] == "rb-pool-new-active"
        assert pool_only_row["runtime_binding"]["runtime_id"] == "rt-new-active"
        assert pool_only_row["runtime_binding"]["state"] == "active"
        assert pool_only_row["status"] == "healthy"
        assert pool_only_row["health"] == "healthy"
        assert "runtime_status_attention" not in pool_only_row["runtime_health"]["reasons"]
        assert "drawdown_threshold" not in pool_only_row["runtime_health"]["reasons"]


def test_runtime_binding_selector_helpers_and_health_items_prefer_active_latest() -> None:
    """Shared selector helpers, _runtime_for_pool, and _build_persona_health_items_impl
    prefer active/running/bound/ready non-retired bindings, break ties by latest
    effective_at/updated_at/created_at, prefer paused over retired, and fall back
    to the latest retired binding only when no non-retired binding exists."""
    retired_old = {
        "id": "rb-retired-old",
        "runtime_id": "rt-retired-old",
        "capital_pool_id": "pool-selector",
        "status": "retired",
        "state": "retired",
        "effective_at": "2026-12-01T00:00:00Z",
        "retired_at": "2026-12-05T00:00:00Z",
    }
    retired_new = {
        "id": "rb-retired-new",
        "runtime_id": "rt-retired-new",
        "capital_pool_id": "pool-only-retired",
        "status": "retired",
        "state": "retired",
        "updated_at": "2026-12-12T00:00:00Z",
    }
    retired_earlier = {
        "id": "rb-retired-earlier",
        "runtime_id": "rt-retired-earlier",
        "capital_pool_id": "pool-only-retired",
        "status": "retired",
        "state": "retired",
        "updated_at": "2026-12-02T00:00:00Z",
    }
    active_older = {
        "id": "rb-active-older",
        "runtime_id": "rt-active-older",
        "capital_pool_id": "pool-selector",
        "status": "running",
        "state": "running",
        "updated_at": "2026-12-20T00:00:00Z",
    }
    active_newer = {
        "id": "rb-active-newer",
        "runtime_id": "rt-active-newer",
        "capital_pool_id": "pool-selector",
        "status": "ready",
        "state": "ready",
        "effective_at": "2026-12-29T00:00:00Z",
        "created_at": "2026-12-01T00:00:00Z",
    }
    paused_binding = {
        "id": "rb-paused",
        "runtime_id": "rt-paused",
        "capital_pool_id": "pool-paused",
        "status": "paused",
        "state": "paused",
        "created_at": "2026-12-10T00:00:00Z",
    }
    retired_for_paused_pool = {
        "id": "rb-paused-pool-retired",
        "runtime_id": "rt-paused-pool-retired",
        "capital_pool_id": "pool-paused",
        "status": "retired",
        "state": "retired",
        "effective_at": "2026-12-29T00:00:00Z",
    }

    assert personas_service._select_preferred_runtime_binding([]) is None
    assert (
        personas_service._select_preferred_runtime_binding(
            [retired_old, active_older, active_newer]
        )["id"]
        == "rb-active-newer"
    )
    assert (
        personas_service._select_preferred_runtime_binding(
            [retired_for_paused_pool, paused_binding]
        )["id"]
        == "rb-paused"
    )
    assert (
        personas_service._select_preferred_runtime_binding(
            [retired_earlier, retired_new]
        )["id"]
        == "rb-retired-new"
    )

    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        store.data["runtime_bindings"] = {
            retired_old["id"]: retired_old,
            active_older["id"]: active_older,
            active_newer["id"]: active_newer,
            retired_earlier["id"]: retired_earlier,
            retired_new["id"]: retired_new,
        }
        store.create_persona(
            persona_id="persona-health-selector",
            tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
            name="Health Selector Persona",
            actor_id="pantheon-dev-browser",
            created_at="2026-12-01T00:00:00Z",
            lifecycle_state="paper_running",
            status="active",
            metadata={
                "persona_class": "trading",
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "capital_pool_id": "pool-selector",
            },
        )
        token = personas_service._current_persona_service.set(client.app.state.service)
        try:
            assert personas_service._runtime_for_pool("pool-selector")["id"] == "rb-active-newer"
            assert personas_service._runtime_for_pool("pool-only-retired")["id"] == "rb-retired-new"
            health_items = personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
        finally:
            personas_service._current_persona_service.reset(token)

        health_row = next(
            item for item in health_items if item["persona_id"] == "persona-health-selector"
        )
        assert health_row["runtime_id"] == "rt-active-newer"


def test_cross_page_probe_rejects_retired_fleet_runtime_binding_for_active_cockpit_persona() -> None:
    from scripts import probe_management_cross_page_invariants as probe
    from scripts.test_probe_management_cross_page_invariants import sample

    pages = sample()
    for row in pages["cockpit"]["data"]["today"]["items"]:
        row["runtime_status"] = "active"
    for row in pages["fleet"]["data"]["items"]:
        row["runtime_binding"] = {"id": "rb-202ac7f5", "state": "active"}
    assert probe.validate(pages) == []

    pages["fleet"]["data"]["items"][0]["runtime_binding"] = {
        "id": "rb-3823397e",
        "state": "retired",
    }
    assert "fleet_runtime_bindings" in probe.validate(pages)

    # No false failure when cockpit itself marks the runtime retired.
    pages["cockpit"]["data"]["today"]["items"][0]["runtime_status"] = "retired"
    assert "fleet_runtime_bindings" not in probe.validate(pages)


def _seed_shared_pool_persona(
    store: Any,
    *,
    persona_id: str,
    name: str,
    pool_id: str,
    capital_binding_id: str,
) -> None:
    store.create_persona(
        persona_id=persona_id,
        tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
        name=name,
        actor_id="pantheon-dev-browser",
        created_at="2026-12-01T00:00:00Z",
        lifecycle_state="paper_running",
        status="active",
        metadata={
            "persona_class": "trading",
            "deployment_stage": "paper",
            "capital_mode": "paper",
            "capital_pool_id": pool_id,
        },
    )
    bindings = store.data.setdefault("bindings", {})
    record = {
        "id": capital_binding_id,
        "binding_id": capital_binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "role": "paper_owner",
        "status": "active",
        "validity": "active",
        "allowed_deployment_scope": "paper",
    }
    if isinstance(bindings, dict):
        bindings[capital_binding_id] = record
    elif isinstance(bindings, list):
        bindings.append(record)


def _seed_telemetry_summary(store: Any, runtime_id: str, summary: dict[str, Any]) -> None:
    summaries = store.data.setdefault("telemetry_summaries", {})
    if isinstance(summaries, dict):
        summaries[runtime_id] = summary
    elif isinstance(summaries, list):
        summaries.append(summary)

    def _list_telemetry_summaries(**_kwargs: Any) -> list[dict[str, Any]]:
        val = store.data.get("telemetry_summaries") or {}
        return list(val.values()) if isinstance(val, dict) else list(val)

    def _get_telemetry_summary(target_runtime_id: str, **_kwargs: Any) -> Optional[dict[str, Any]]:
        val = store.data.get("telemetry_summaries") or {}
        if isinstance(val, dict) and target_runtime_id in val:
            return val[target_runtime_id]
        return store.ports.get_telemetry_summary(target_runtime_id)

    store.list_telemetry_summaries = _list_telemetry_summaries
    store.get_telemetry_summary = _get_telemetry_summary


def test_persona_fleet_shared_pool_active_binding_ownership_isolation() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: on a shared pool, a newer
    binding missing persona_id but carrying persona_capital_binding_id=cb-B
    belongs solely to persona B and must not override persona A's rb-A."""
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        personas_service._persona_fleet_shared_cache_clear()

        shared_pool = "pool-shared-ownership"
        _seed_shared_pool_persona(
            store,
            persona_id="persona-shared-a",
            name="Shared Pool Persona A",
            pool_id=shared_pool,
            capital_binding_id="cb-A",
        )
        _seed_shared_pool_persona(
            store,
            persona_id="persona-shared-b",
            name="Shared Pool Persona B",
            pool_id=shared_pool,
            capital_binding_id="cb-B",
        )

        existing = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {
            "rb-A": {
                "id": "rb-A",
                "binding_id": "rb-A",
                "runtime_binding_id": "rb-A",
                "runtime_id": "rt-A",
                "persona_id": "persona-shared-a",
                "persona_capital_binding_id": "cb-A",
                "capital_pool_id": shared_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-10T00:00:00Z",
            },
            "rb-B": {
                "id": "rb-B",
                "binding_id": "rb-B",
                "runtime_binding_id": "rb-B",
                "runtime_id": "rt-B",
                "persona_capital_binding_id": "cb-B",
                "capital_pool_id": shared_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            **existing,
        }

        resp = client.get(
            "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}
        assert rows["persona-shared-a"]["runtime_binding_id"] == "rb-A"
        assert rows["persona-shared-a"]["runtime_id"] == "rt-A"
        assert rows["persona-shared-a"]["runtime_binding"]["id"] == "rb-A"
        assert rows["persona-shared-b"]["runtime_binding_id"] == "rb-B"
        assert rows["persona-shared-b"]["runtime_id"] == "rt-B"
        assert rows["persona-shared-b"]["runtime_binding"]["id"] == "rb-B"

        token = personas_service._current_persona_service.set(client.app.state.service)
        try:
            health_items = {
                item["persona_id"]: item
                for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
            }
        finally:
            personas_service._current_persona_service.reset(token)
        assert health_items["persona-shared-a"]["runtime_id"] == "rt-A"
        assert health_items["persona-shared-b"]["runtime_id"] == "rt-B"


def test_persona_fleet_shared_pool_isolates_retired_owner_from_other_persona_telemetry() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: with A's retired binding
    listed first and B-only critical telemetry (pnl=-500, drawdown=0.25) on a
    shared pool, B's binding and telemetry must never leak into A."""
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        personas_service._persona_fleet_shared_cache_clear()

        shared_pool = "pool-shared-telemetry"
        _seed_shared_pool_persona(
            store,
            persona_id="persona-retired-a",
            name="Shared Pool Retired A",
            pool_id=shared_pool,
            capital_binding_id="cb-ret-A",
        )
        _seed_shared_pool_persona(
            store,
            persona_id="persona-crit-b",
            name="Shared Pool Critical B",
            pool_id=shared_pool,
            capital_binding_id="cb-crit-B",
        )

        existing = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {
            "rb-A-retired": {
                "id": "rb-A-retired",
                "binding_id": "rb-A-retired",
                "runtime_binding_id": "rb-A-retired",
                "runtime_id": "rt-A-retired",
                "persona_id": "persona-retired-a",
                "persona_capital_binding_id": "cb-ret-A",
                "capital_pool_id": shared_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "retired",
                "effective_at": "2026-12-01T00:00:00Z",
                "retired_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
            "rb-B-active": {
                "id": "rb-B-active",
                "binding_id": "rb-B-active",
                "runtime_binding_id": "rb-B-active",
                "runtime_id": "rt-B-critical",
                "persona_capital_binding_id": "cb-crit-B",
                "capital_pool_id": shared_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            **existing,
        }
        _seed_telemetry_summary(
            store,
            "rt-B-critical",
            {
                "runtime_id": "rt-B-critical",
                "binding_id": "rb-B-active",
                "runtime_binding_id": "rb-B-active",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-29T10:00:00Z",
                "last_event_at": "2026-12-29T10:00:00Z",
                "pnl": -500.0,
                "drawdown": 0.25,
                "max_drawdown": 0.25,
                "total_trades": 3,
            },
        )

        resp = client.get(
            "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}

        row_a = rows["persona-retired-a"]
        assert row_a["runtime_binding_id"] == "rb-A-retired"
        assert row_a["runtime_id"] is None
        assert row_a["health"] != "critical"
        reasons_a = set(row_a["runtime_health"].get("reasons") or [])
        assert "drawdown_threshold" not in reasons_a
        assert "negative_pnl" not in reasons_a

        row_b = rows["persona-crit-b"]
        assert row_b["runtime_binding_id"] == "rb-B-active"
        assert row_b["runtime_id"] == "rt-B-critical"
        assert row_b["health"] == "critical"
        reasons_b = set(row_b["runtime_health"].get("reasons") or [])
        assert "drawdown_threshold" in reasons_b
        assert "negative_pnl" in reasons_b


def test_persona_fleet_shared_pool_unowned_ambiguous_vs_unambiguous_fallback() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: ambiguous unowned bindings
    on shared pools and unresolved foreign persona_capital_binding_id bindings
    must not leak, while an unambiguous unowned pool-only active binding still
    beats an older retired owned binding on a single-persona pool."""
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        personas_service._persona_fleet_shared_cache_clear()

        ambiguous_pool = "pool-shared-unowned"
        _seed_shared_pool_persona(
            store,
            persona_id="persona-amb-a",
            name="Ambiguous Pool Persona A",
            pool_id=ambiguous_pool,
            capital_binding_id="cb-amb-A",
        )
        _seed_shared_pool_persona(
            store,
            persona_id="persona-amb-b",
            name="Ambiguous Pool Persona B",
            pool_id=ambiguous_pool,
            capital_binding_id="cb-amb-B",
        )

        solo_pool = "pool-solo-fallback"
        _seed_shared_pool_persona(
            store,
            persona_id="persona-solo",
            name="Solo Pool Persona",
            pool_id=solo_pool,
            capital_binding_id="cb-solo",
        )

        existing = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {
            "rb-amb-A": {
                "id": "rb-amb-A",
                "binding_id": "rb-amb-A",
                "runtime_binding_id": "rb-amb-A",
                "runtime_id": "rt-amb-A",
                "persona_id": "persona-amb-a",
                "persona_capital_binding_id": "cb-amb-A",
                "capital_pool_id": ambiguous_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-10T00:00:00Z",
            },
            "rb-amb-unowned": {
                "id": "rb-amb-unowned",
                "binding_id": "rb-amb-unowned",
                "runtime_binding_id": "rb-amb-unowned",
                "runtime_id": "rt-amb-unowned",
                "capital_pool_id": ambiguous_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            "rb-solo-retired": {
                "id": "rb-solo-retired",
                "binding_id": "rb-solo-retired",
                "runtime_binding_id": "rb-solo-retired",
                "runtime_id": "rt-solo-retired",
                "persona_id": "persona-solo",
                "persona_capital_binding_id": "cb-solo",
                "capital_pool_id": solo_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "retired",
                "effective_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-05T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
            "rb-solo-foreign-unresolved": {
                "id": "rb-solo-foreign-unresolved",
                "binding_id": "rb-solo-foreign-unresolved",
                "runtime_binding_id": "rb-solo-foreign-unresolved",
                "runtime_id": "rt-solo-foreign-unresolved",
                "persona_capital_binding_id": "cb-other-unknown",
                "capital_pool_id": solo_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-30T00:00:00Z",
                "updated_at": "2026-12-30T00:00:00Z",
                "created_at": "2026-12-30T00:00:00Z",
            },
            "rb-solo-unowned-active": {
                "id": "rb-solo-unowned-active",
                "binding_id": "rb-solo-unowned-active",
                "runtime_binding_id": "rb-solo-unowned-active",
                "runtime_id": "rt-solo-unowned-active",
                "capital_pool_id": solo_pool,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-20T00:00:00Z",
                "updated_at": "2026-12-20T00:00:00Z",
                "created_at": "2026-12-20T00:00:00Z",
            },
            **existing,
        }
        _seed_telemetry_summary(
            store,
            "rt-amb-unowned",
            {
                "runtime_id": "rt-amb-unowned",
                "binding_id": "rb-amb-unowned",
                "runtime_binding_id": "rb-amb-unowned",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-29T10:00:00Z",
                "last_event_at": "2026-12-29T10:00:00Z",
                "pnl": -500.0,
                "drawdown": 0.25,
                "max_drawdown": 0.25,
                "total_trades": 3,
            },
        )
        assert store.get_telemetry_summary("rt-amb-unowned")["drawdown"] == 0.25

        resp = client.get(
            "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}

        amb_a = rows["persona-amb-a"]
        assert amb_a["runtime_binding_id"] == "rb-amb-A"
        assert amb_a["runtime_id"] == "rt-amb-A"
        assert amb_a["health"] != "critical"
        reasons_amb_a = set(amb_a["runtime_health"].get("reasons") or [])
        assert "drawdown_threshold" not in reasons_amb_a
        assert "negative_pnl" not in reasons_amb_a

        amb_b = rows["persona-amb-b"]
        assert amb_b["runtime_binding_id"] != "rb-amb-unowned"
        assert amb_b["runtime_id"] != "rt-amb-unowned"
        assert amb_b["health"] != "critical"

        solo = rows["persona-solo"]
        assert solo["runtime_binding_id"] == "rb-solo-unowned-active"
        assert solo["runtime_id"] == "rt-solo-unowned-active"
        assert solo["runtime_binding"]["state"] == "active"


def test_persona_fleet_and_health_scope_owned_candidates_to_resolved_pool() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: owned candidates from a
    different capital pool must not compete with the resolved pool before
    runtime_id deduplication, ranking, or telemetry collection."""
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        personas_service._persona_fleet_shared_cache_clear()

        persona_id = "persona-multi-pool"
        _seed_shared_pool_persona(
            store,
            persona_id=persona_id,
            name="Multi Pool Trading Persona",
            pool_id="pool-A",
            capital_binding_id="cb-A",
        )
        store.data["bindings"]["cb-B"] = {
            "id": "cb-B",
            "binding_id": "cb-B",
            "persona_id": persona_id,
            "capital_pool_id": "pool-B",
            "role": "paper_owner",
            "status": "active",
            "validity": "active",
            "allowed_deployment_scope": "paper",
        }

        existing = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {
            "rb-A-old": {
                "id": "rb-A-old",
                "binding_id": "rb-A-old",
                "runtime_binding_id": "rb-A-old",
                "runtime_id": "rt-A-old",
                "persona_id": persona_id,
                "persona_capital_binding_id": "cb-A",
                "capital_pool_id": "pool-A",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "retired",
                "effective_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-01T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
            "rb-A": {
                "id": "rb-A",
                "binding_id": "rb-A",
                "runtime_binding_id": "rb-A",
                "runtime_id": "rt-A",
                "persona_id": persona_id,
                "persona_capital_binding_id": "cb-A",
                "capital_pool_id": "pool-A",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-10T00:00:00Z",
            },
            "rb-B": {
                "id": "rb-B",
                "binding_id": "rb-B",
                "runtime_binding_id": "rb-B",
                "runtime_id": "rt-B",
                "persona_id": persona_id,
                "persona_capital_binding_id": "cb-B",
                "capital_pool_id": "pool-B",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            **existing,
        }
        _seed_telemetry_summary(
            store,
            "rt-B",
            {
                "runtime_id": "rt-B",
                "binding_id": "rb-B",
                "runtime_binding_id": "rb-B",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-29T10:00:00Z",
                "last_event_at": "2026-12-29T10:00:00Z",
                "pnl": -500.0,
                "drawdown": 0.25,
                "max_drawdown": 0.25,
                "total_trades": 3,
            },
        )

        token = personas_service._current_persona_service.set(client.app.state.service)
        try:
            pool_a_runtime = personas_service._runtime_for_pool("pool-A")
            health_items = {
                item["persona_id"]: item
                for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
            }
        finally:
            personas_service._current_persona_service.reset(token)

        assert pool_a_runtime is not None
        assert pool_a_runtime["id"] == "rb-A"
        assert pool_a_runtime["runtime_id"] == "rt-A"

        resp = client.get(
            "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}
        row = rows[persona_id]
        assert row["legacy_paper_capital_pool_id"] == "pool-A"
        assert row["runtime_binding_id"] == "rb-A"
        assert row["runtime_id"] == "rt-A"
        assert row["runtime_binding"]["id"] == "rb-A"
        assert row["runtime_binding"]["state"] == "active"
        assert row["health"] == "healthy"
        reasons = set(row["runtime_health"].get("reasons") or [])
        assert "drawdown_threshold" not in reasons
        assert "negative_pnl" not in reasons

        health_row = health_items[persona_id]
        assert health_row["legacy_paper_capital_pool_id"] == "pool-A"
        assert health_row["runtime_id"] == "rt-A"
        assert health_row["has_trading_telemetry"] is False


def test_persona_fleet_pool_scoping_pre_dedup_unresolved_cb_and_missing_pool_fallback() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: verify pool scoping
    happens before runtime_id dedup, unresolved-CB foreign-pool bindings are
    excluded, retired-only pool-A does not cross into active pool-B, and
    legitimate missing-pool fallbacks still resolve owned bindings."""
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        personas_service._persona_fleet_shared_cache_clear()

        # 1. Same runtime_id collision across pool-A (Dec 10) and pool-B (Dec 29)
        _seed_shared_pool_persona(
            store,
            persona_id="persona-rid-collision",
            name="Runtime ID Collision Persona",
            pool_id="pool-coll-A",
            capital_binding_id="cb-coll-A",
        )
        # 2. Unresolved CB metadata key matching a binding explicitly on pool-B
        _seed_shared_pool_persona(
            store,
            persona_id="persona-unresolved-cb",
            name="Unresolved CB Persona",
            pool_id="pool-unres-A",
            capital_binding_id="cb-unres-A",
        )
        store.data["personas"]["persona-unresolved-cb"]["metadata"][
            "persona_capital_binding_id"
        ] = "cb-unres-foreign-B"
        # 3. Pool-A has only a retired binding while pool-B has an active binding
        _seed_shared_pool_persona(
            store,
            persona_id="persona-pool-a-retired-only",
            name="Pool A Retired Only Persona",
            pool_id="pool-ret-A",
            capital_binding_id="cb-ret-A-only",
        )
        # 4a. Missing-pool fallback: persona has no resolved pool_id
        store.create_persona(
            persona_id="persona-no-pool",
            tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
            name="No Pool Persona",
            actor_id="pantheon-dev-browser",
            created_at="2026-12-01T00:00:00Z",
            lifecycle_state="paper_running",
            status="active",
            metadata={
                "persona_class": "trading",
                "deployment_stage": "paper",
                "capital_mode": "paper",
            },
        )
        # 4b. Missing-pool fallback: persona has pool_id, owned runtime omits pool_id
        _seed_shared_pool_persona(
            store,
            persona_id="persona-rt-omits-pool",
            name="Runtime Omits Pool Persona",
            pool_id="pool-omit-A",
            capital_binding_id="cb-omit-A",
        )

        existing = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {
            "rb-coll-B-newer": {
                "id": "rb-coll-B-newer",
                "binding_id": "rb-coll-B-newer",
                "runtime_binding_id": "rb-coll-B-newer",
                "runtime_id": "rt-coll-shared",
                "persona_id": "persona-rid-collision",
                "capital_pool_id": "pool-coll-B",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            "rb-coll-A-older": {
                "id": "rb-coll-A-older",
                "binding_id": "rb-coll-A-older",
                "runtime_binding_id": "rb-coll-A-older",
                "runtime_id": "rt-coll-shared",
                "persona_id": "persona-rid-collision",
                "persona_capital_binding_id": "cb-coll-A",
                "capital_pool_id": "pool-coll-A",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-10T00:00:00Z",
            },
            "rb-unres-B": {
                "id": "rb-unres-B",
                "binding_id": "rb-unres-B",
                "runtime_binding_id": "rb-unres-B",
                "runtime_id": "rt-unres-B",
                "persona_capital_binding_id": "cb-unres-foreign-B",
                "capital_pool_id": "pool-unres-B",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            "rb-unres-A": {
                "id": "rb-unres-A",
                "binding_id": "rb-unres-A",
                "runtime_binding_id": "rb-unres-A",
                "runtime_id": "rt-unres-A",
                "persona_id": "persona-unresolved-cb",
                "persona_capital_binding_id": "cb-unres-A",
                "capital_pool_id": "pool-unres-A",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-10T00:00:00Z",
            },
            "rb-A-only-retired": {
                "id": "rb-A-only-retired",
                "binding_id": "rb-A-only-retired",
                "runtime_binding_id": "rb-A-only-retired",
                "runtime_id": "rt-A-only-retired",
                "persona_id": "persona-pool-a-retired-only",
                "persona_capital_binding_id": "cb-ret-A-only",
                "capital_pool_id": "pool-ret-A",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "retired",
                "effective_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-05T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
            "rb-ret-pool-B-active": {
                "id": "rb-ret-pool-B-active",
                "binding_id": "rb-ret-pool-B-active",
                "runtime_binding_id": "rb-ret-pool-B-active",
                "runtime_id": "rt-ret-pool-B-active",
                "persona_id": "persona-pool-a-retired-only",
                "capital_pool_id": "pool-ret-B",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            "rb-no-pool-active": {
                "id": "rb-no-pool-active",
                "binding_id": "rb-no-pool-active",
                "runtime_binding_id": "rb-no-pool-active",
                "runtime_id": "rt-no-pool-active",
                "persona_id": "persona-no-pool",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-20T00:00:00Z",
                "updated_at": "2026-12-20T00:00:00Z",
                "created_at": "2026-12-20T00:00:00Z",
            },
            "rb-rt-omits-pool": {
                "id": "rb-rt-omits-pool",
                "binding_id": "rb-rt-omits-pool",
                "runtime_binding_id": "rb-rt-omits-pool",
                "runtime_id": "rt-rt-omits-pool",
                "persona_id": "persona-rt-omits-pool",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-21T00:00:00Z",
                "updated_at": "2026-12-21T00:00:00Z",
                "created_at": "2026-12-21T00:00:00Z",
            },
            **existing,
        }

        token = personas_service._current_persona_service.set(client.app.state.service)
        try:
            pool_ret_a = personas_service._runtime_for_pool("pool-ret-A")
            health_items = {
                item["persona_id"]: item
                for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
            }
        finally:
            personas_service._current_persona_service.reset(token)

        assert pool_ret_a is not None
        assert pool_ret_a["id"] == "rb-A-only-retired"

        resp = client.get(
            "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}

        assert rows["persona-rid-collision"]["runtime_binding_id"] == "rb-coll-A-older"
        assert rows["persona-rid-collision"]["runtime_id"] == "rt-coll-shared"
        assert rows["persona-unresolved-cb"]["runtime_binding_id"] == "rb-unres-A"
        assert rows["persona-unresolved-cb"]["runtime_id"] == "rt-unres-A"
        assert rows["persona-pool-a-retired-only"]["runtime_binding_id"] == "rb-A-only-retired"
        assert rows["persona-pool-a-retired-only"]["runtime_id"] is None
        assert health_items["persona-pool-a-retired-only"]["runtime_id"] is None
        assert rows["persona-no-pool"]["runtime_binding_id"] == "rb-no-pool-active"
        assert rows["persona-no-pool"]["runtime_id"] == "rt-no-pool-active"
        assert health_items["persona-no-pool"]["runtime_id"] == "rt-no-pool-active"
        assert rows["persona-rt-omits-pool"]["runtime_binding_id"] == "rb-rt-omits-pool"
        assert rows["persona-rt-omits-pool"]["runtime_id"] == "rt-rt-omits-pool"
        assert health_items["persona-rt-omits-pool"]["runtime_id"] == "rt-rt-omits-pool"


def test_runtime_candidate_dedup_key_preserves_and_namespaces_binding_identities() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: candidate dedup keys
    mirror RuntimePort._runtime_id while namespacing runtime_id, binding-only
    identities, and id-only records so binding IDs are never confused with
    runtime IDs."""
    dedup_key = personas_service._persona_fleet_runtime_candidate_dedup_key
    keys = {
        dedup_key({"runtime_id": "tok"}),
        dedup_key({"runtime_binding_id": "tok"}),
        dedup_key({"binding_id": "tok"}),
        dedup_key({"id": "tok"}),
    }
    assert keys == {
        ("runtime_id", "tok"),
        ("binding_id", "tok"),
        ("id", "tok"),
    }
    assert dedup_key({"runtime_binding_id": "rb-dup"}) == dedup_key({"binding_id": "rb-dup"})
    assert dedup_key({"runtime_binding_id": "rb-dup"}) == ("binding_id", "rb-dup")
    assert dedup_key({}) is None

    selected = personas_service._dedup_persona_candidate_runtime_bindings(
        [
        {
            "runtime_binding_id": "rb-dup",
            "persona_id": "persona-dup",
            "capital_pool_id": "pool-dup",
            "status": "retired",
            "state": "retired",
            "effective_at": "2026-12-01T00:00:00Z",
        },
        {
            "binding_id": "rb-dup",
            "persona_id": "persona-dup",
            "capital_pool_id": "pool-dup",
            "status": "active",
            "state": "active",
            "effective_at": "2026-12-29T00:00:00Z",
        },
        ]
    )
    assert len(selected) == 1
    assert selected[0]["status"] == "active"
    assert selected[0]["binding_id"] == "rb-dup"


def test_persona_fleet_and_health_preserve_binding_only_active_identities() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: active Dec 29 runtime
    bindings identified solely by runtime_binding_id or binding_id (both
    accepted by RuntimePort.list_runtime_bindings) win over older Dec 1 retired
    bindings with runtime_id, without confusing binding IDs with runtime_id or
    inventing/leaking telemetry in persona-fleet or persona health items."""
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        store = client.app.state.store
        personas_service._persona_fleet_shared_cache_clear()

        cases = [
            {
                "persona_id": "persona-rbid-only",
                "name": "Runtime Binding ID Only Persona",
                "pool_id": "pool-rbid-only",
                "cb_id": "cb-rbid-only",
                "old_rb": "rb-old-rbid",
                "old_rt": "rt-old-rbid",
                "new_key": "runtime_binding_id",
                "new_bid": "rb-new-rbid-only",
            },
            {
                "persona_id": "persona-bid-only",
                "name": "Binding ID Only Persona",
                "pool_id": "pool-bid-only",
                "cb_id": "cb-bid-only",
                "old_rb": "rb-old-bid",
                "old_rt": "rt-old-bid",
                "new_key": "binding_id",
                "new_bid": "rb-new-bid-only",
            },
        ]

        raw_rows: list[dict[str, Any]] = []
        for case in cases:
            _seed_shared_pool_persona(
                store,
                persona_id=case["persona_id"],
                name=case["name"],
                pool_id=case["pool_id"],
                capital_binding_id=case["cb_id"],
            )
            raw_rows.append({
                "id": case["old_rb"],
                "binding_id": case["old_rb"],
                "runtime_binding_id": case["old_rb"],
                "runtime_id": case["old_rt"],
                "persona_id": case["persona_id"],
                "capital_pool_id": case["pool_id"],
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "retired",
                "effective_at": "2026-12-01T00:00:00Z",
                "retired_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            })
            raw_rows.append({
                case["new_key"]: case["new_bid"],
                "persona_id": case["persona_id"],
                "capital_pool_id": case["pool_id"],
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            })

        accepted = RuntimePort(runtime_bindings_provider=lambda: raw_rows).list_runtime_bindings()
        assert len(accepted) == 4
        existing = list((store.data.get("runtime_bindings") or {}).values())
        store.data["runtime_bindings"] = [*accepted, *existing]

        for case in cases:
            _seed_telemetry_summary(
                store,
                case["old_rt"],
                {
                    "runtime_id": case["old_rt"],
                    "binding_id": case["old_rb"],
                    "runtime_binding_id": case["old_rb"],
                    "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                    "deployment_stage": "paper",
                    "collected_at": "2026-12-10T00:00:00Z",
                    "pnl": -500.0,
                    "drawdown": 0.25,
                },
            )
            _seed_telemetry_summary(
                store,
                case["new_bid"],
                {
                    "runtime_id": case["new_bid"],
                    "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                    "deployment_stage": "paper",
                    "collected_at": "2026-12-29T00:00:00Z",
                    "pnl": 999.0,
                    "drawdown": 0.0,
                },
            )
        _seed_telemetry_summary(
            store,
            "none-runtime-trap",
            {
                "persona_id": "persona-unrelated-none-rt",
                "runtime_id": None,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-29T00:00:00Z",
                "pnl": -777.0,
                "drawdown": 0.35,
            },
        )

        token = personas_service._current_persona_service.set(client.app.state.service)
        try:
            selected_by_pool = {
                case["pool_id"]: personas_service._runtime_for_pool(case["pool_id"])
                for case in cases
            }
            health_items = {
                item["persona_id"]: item
                for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
            }
        finally:
            personas_service._current_persona_service.reset(token)

        resp = client.get(
            "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}

        for case in cases:
            pool_rt = selected_by_pool[case["pool_id"]]
            assert pool_rt is not None
            assert pool_rt["status"] == "active"
            assert pool_rt[case["new_key"]] == case["new_bid"]

            row = rows[case["persona_id"]]
            assert row["runtime_binding_id"] == case["new_bid"]
            assert row["runtime_binding"]["id"] == case["new_bid"]
            assert row["runtime_binding"]["state"] == "active"
            assert row["runtime_id"] is None
            assert row["runtime_binding"]["runtime_id"] is None
            assert row["status"] == "healthy"
            assert row["health"] == "healthy"
            assert row["has_trading_telemetry"] is False
            assert row["performance_summary"]["telemetry_runtime_count"] == 0
            assert row["performance_summary"]["pnl"] is None
            assert "runtime_status_attention" not in row["runtime_health"]["reasons"]
            assert "drawdown_threshold" not in row["runtime_health"]["reasons"]

            health_item = health_items[case["persona_id"]]
            assert health_item["runtime_id"] is None
            assert health_item["has_trading_telemetry"] is False
            assert health_item["metrics"]["pnl"] == 0.0
            assert health_item["drill_down"]["kind"] == "persona"


def test_persona_fleet_and_health_exclude_retired_predecessor_telemetry_on_same_runtime_rollover() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: AC2 regression using
    _fresh_client + DomainTelemetryPort. On a same-pool, same-runtime_id
    rollover (rb-old retired Dec 1..10 preceding rb-new active Dec 29) for both
    explicit persona owner and sole pool-only owner, telemetry explicitly
    belonging to rb-old must never degrade/criticalize the active fleet row or
    health item, while rb-new telemetry, untagged legacy summaries, and the
    get_telemetry_summary fallback behave accurately regardless of list order."""

    def _seed_rollover(
        store: Any,
        *,
        persona_id: str,
        pool_id: str,
        runtime_id: str,
        explicit_owner: bool,
    ) -> None:
        store.create_persona(
            persona_id=persona_id,
            tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
            name=f"Rollover {persona_id}",
            actor_id="pantheon-dev-browser",
            created_at="2026-12-01T00:00:00Z",
            lifecycle_state="paper_running",
            status="active",
            metadata={
                "persona_class": "trading",
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "capital_pool_id": pool_id,
            },
        )
        old_rb: dict[str, Any] = {
            "id": f"rb-old-{persona_id}",
            "binding_id": f"rb-old-{persona_id}",
            "runtime_binding_id": f"rb-old-{persona_id}",
            "runtime_id": runtime_id,
            "capital_pool_id": pool_id,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": "retired",
            "state": "retired",
            "effective_at": "2026-12-01T00:00:00Z",
            "retired_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
            "created_at": "2026-12-01T00:00:00Z",
        }
        new_rb: dict[str, Any] = {
            "id": f"rb-new-{persona_id}",
            "binding_id": f"rb-new-{persona_id}",
            "runtime_binding_id": f"rb-new-{persona_id}",
            "runtime_id": runtime_id,
            "capital_pool_id": pool_id,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": "active",
            "state": "active",
            "effective_at": "2026-12-29T00:00:00Z",
            "updated_at": "2026-12-29T00:00:00Z",
            "created_at": "2026-12-29T00:00:00Z",
        }
        if explicit_owner:
            old_rb["persona_id"] = persona_id
            new_rb["persona_id"] = persona_id
        existing = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {
            old_rb["id"]: old_rb,
            new_rb["id"]: new_rb,
            **existing,
        }

    def _run_case(summaries: list[dict[str, Any]], *, fail_list: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        with tempfile.TemporaryDirectory() as td:
            client = _fresh_client(td)
            store = client.app.state.store
            personas_service._persona_fleet_shared_cache_clear()
            _seed_rollover(
                store,
                persona_id="persona-rollover-explicit",
                pool_id="pool-rollover-explicit",
                runtime_id="rt-rollover-explicit",
                explicit_owner=True,
            )
            _seed_rollover(
                store,
                persona_id="persona-rollover-pool",
                pool_id="pool-rollover-pool",
                runtime_id="rt-rollover-pool",
                explicit_owner=False,
            )
            telemetry_port = DomainTelemetryPort(telemetry_summaries=summaries)
            if fail_list:
                def _boom() -> list[dict[str, Any]]:
                    raise RuntimeError("list unavailable")
                telemetry_port.list_telemetry_summaries = _boom  # type: ignore[method-assign]
            store.ports.lifecycle_telemetry_governance.telemetry = telemetry_port

            resp = client.get(
                "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
                headers=OPERATOR_HEADERS,
            )
            assert resp.status_code == 200, resp.text
            rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}
            if fail_list:
                return rows, {}

            token = personas_service._current_persona_service.set(client.app.state.service)
            try:
                health_items = {
                    item["persona_id"]: item
                    for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
                }
            finally:
                personas_service._current_persona_service.reset(token)
            return rows, health_items

    owners = [
        ("persona-rollover-explicit", "rt-rollover-explicit"),
        ("persona-rollover-pool", "rt-rollover-pool"),
    ]

    def _old_summary(pid: str, rid: str, *, drawdown: float, with_persona_id: bool = False) -> dict[str, Any]:
        item: dict[str, Any] = {
            "runtime_id": rid,
            "binding_id": f"rb-old-{pid}",
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-09T12:00:00Z",
            "pnl": -500.0,
            "drawdown": drawdown,
        }
        if with_persona_id:
            item["persona_id"] = pid
        return item

    def _new_summary(pid: str, rid: str, *, pnl: float = 500.0, drawdown: float = 0.0) -> dict[str, Any]:
        return {
            "runtime_id": rid,
            "binding_id": f"rb-new-{pid}",
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-29T12:00:00Z",
            "pnl": pnl,
            "drawdown": drawdown,
        }

    # 1. Retired Dec 9 summary with pnl=-500, drawdown=0.0 (incl. persona_id tag)
    rows, health = _run_case([
        _old_summary(pid, rid, drawdown=0.0, with_persona_id=True)
        for pid, rid in owners
    ])
    for pid, rid in owners:
        row = rows[pid]
        assert row["runtime_binding_id"] == f"rb-new-{pid}"
        assert row["runtime_binding"]["id"] == f"rb-new-{pid}"
        assert row["runtime_binding"]["state"] == "active"
        assert row["runtime_binding"]["health"] == "healthy"
        assert row["status"] == "healthy"
        assert row["health"] == "healthy"
        assert "negative_pnl" not in row["runtime_health"]["reasons"]
        assert "drawdown_threshold" not in row["runtime_health"]["reasons"]
        assert row["has_trading_telemetry"] is False
        assert row["performance_summary"]["pnl"] is None
        assert row["performance_summary"]["telemetry_runtime_count"] == 0
        assert health[pid]["runtime_id"] == rid
        assert health[pid]["has_trading_telemetry"] is False

    # 2. Retired Dec 9 summary with drawdown=0.25 must not report critical
    rows, health = _run_case([
        _old_summary(pid, rid, drawdown=0.25)
        for pid, rid in owners
    ])
    for pid, _rid in owners:
        row = rows[pid]
        assert row["runtime_binding"]["state"] == "active"
        assert row["runtime_binding"]["health"] == "healthy"
        assert row["status"] == "healthy"
        assert row["health"] == "healthy"
        assert "negative_pnl" not in row["runtime_health"]["reasons"]
        assert "drawdown_threshold" not in row["runtime_health"]["reasons"]
        assert row["has_trading_telemetry"] is False
        assert row["performance_summary"]["pnl"] is None
        assert health[pid]["has_trading_telemetry"] is False

    # 3. Control: active rb-new summary pnl=500 -> healthy with telemetry preserved
    rows, health = _run_case([
        _new_summary(pid, rid, pnl=500.0, drawdown=0.0)
        for pid, rid in owners
    ])
    for pid, _rid in owners:
        row = rows[pid]
        assert row["runtime_binding"]["state"] == "active"
        assert row["runtime_binding"]["health"] == "healthy"
        assert row["status"] == "healthy"
        assert row["health"] == "healthy"
        assert row["has_trading_telemetry"] is True
        assert row["performance_summary"]["pnl"] == 500.0
        assert row["performance_summary"]["telemetry_runtime_count"] == 1
        assert health[pid]["has_trading_telemetry"] is True

    # 4. Both summaries present in both orders (retired after active, and active after retired)
    for retired_last in (True, False):
        combined: list[dict[str, Any]] = []
        for pid, rid in owners:
            pair = (
                [_new_summary(pid, rid, pnl=500.0, drawdown=0.0), _old_summary(pid, rid, drawdown=0.25)]
                if retired_last
                else [_old_summary(pid, rid, drawdown=0.25), _new_summary(pid, rid, pnl=500.0, drawdown=0.0)]
            )
            combined.extend(pair)
        rows, health = _run_case(combined)
        for pid, _rid in owners:
            row = rows[pid]
            assert row["runtime_binding"]["id"] == f"rb-new-{pid}"
            assert row["status"] == "healthy"
            assert row["health"] == "healthy"
            assert row["runtime_binding"]["health"] == "healthy"
            assert row["has_trading_telemetry"] is True
            assert row["performance_summary"]["pnl"] == 500.0
            assert row["performance_summary"]["telemetry_runtime_count"] == 1
            assert health[pid]["has_trading_telemetry"] is True

    # 5. Valid active critical telemetry on rb-new IS preserved
    rows, health = _run_case([
        _new_summary(pid, rid, pnl=-500.0, drawdown=0.25)
        for pid, rid in owners
    ])
    for pid, _rid in owners:
        row = rows[pid]
        assert row["runtime_binding"]["id"] == f"rb-new-{pid}"
        assert row["status"] == "critical"
        assert row["health"] == "critical"
        assert row["runtime_binding"]["health"] == "critical"
        assert row["performance_summary"]["pnl"] == -500.0
        assert "drawdown_threshold" in row["runtime_health"]["reasons"]
        assert "negative_pnl" in row["runtime_health"]["reasons"]
        assert health[pid]["has_trading_telemetry"] is True

    # 6. Untagged legacy summary matching runtime_id is preserved
    rows, health = _run_case([
        {
            "runtime_id": rid,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-29T12:00:00Z",
            "pnl": 125.0,
            "drawdown": 0.01,
        }
        for _pid, rid in owners
    ])
    for pid, _rid in owners:
        row = rows[pid]
        assert row["status"] == "healthy"
        assert row["has_trading_telemetry"] is True
        assert row["performance_summary"]["pnl"] == 125.0
        assert row["performance_summary"]["telemetry_runtime_count"] == 1
        assert health[pid]["has_trading_telemetry"] is True

    # 7. Fallback get_telemetry_summary path (list raises) still excludes rb-old
    rows, _health = _run_case(
        [_old_summary(pid, rid, drawdown=0.25) for pid, rid in owners],
        fail_list=True,
    )
    for pid, _rid in owners:
        row = rows[pid]
        assert row["runtime_binding"]["id"] == f"rb-new-{pid}"
        assert row["runtime_binding"]["state"] == "active"
        assert row["status"] == "healthy"
        assert row["health"] == "healthy"
        assert row["runtime_binding"]["health"] == "healthy"
        assert row["has_trading_telemetry"] is False
        assert row["performance_summary"]["pnl"] is None
        assert row["performance_summary"]["telemetry_runtime_count"] == 0

    def _nested_summary_item(
        pid: str,
        rid: str,
        *,
        tag_key: str,
        binding_id: str,
        collected_at: str,
        pnl: float,
        drawdown: float,
        with_inner_meta: bool = False,
    ) -> dict[str, Any]:
        nested: dict[str, Any] = (
            {"metadata": {tag_key: binding_id}}
            if with_inner_meta
            else {tag_key: binding_id}
        )
        return {
            "runtime_id": rid,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": collected_at,
            "pnl": pnl,
            "drawdown": drawdown,
            "summary": nested,
        }

    # 8. Retired Dec 9 summary tagged only via nested summary.binding_id / summary.runtime_binding_id
    #    (and nested summary.metadata) must never degrade/criticalize rb-new or leak telemetry.
    for tag_key in ("binding_id", "runtime_binding_id"):
        for with_inner_meta in (False, True):
            rows, health = _run_case([
                _nested_summary_item(
                    pid,
                    rid,
                    tag_key=tag_key,
                    binding_id=f"rb-old-{pid}",
                    collected_at="2026-12-09T12:00:00Z",
                    pnl=-500.0,
                    drawdown=0.25,
                    with_inner_meta=with_inner_meta,
                )
                for pid, rid in owners
            ])
            for pid, rid in owners:
                row = rows[pid]
                assert row["runtime_binding_id"] == f"rb-new-{pid}"
                assert row["runtime_binding"]["id"] == f"rb-new-{pid}"
                assert row["runtime_binding"]["state"] == "active"
                assert row["runtime_binding"]["health"] == "healthy"
                assert row["status"] == "healthy"
                assert row["health"] == "healthy"
                assert "negative_pnl" not in row["runtime_health"]["reasons"]
                assert "drawdown_threshold" not in row["runtime_health"]["reasons"]
                assert row["has_trading_telemetry"] is False
                assert row["performance_summary"]["pnl"] is None
                assert row["performance_summary"]["telemetry_runtime_count"] == 0
                assert health[pid]["runtime_id"] == rid
                assert health[pid]["has_trading_telemetry"] is False

    # 9. Fallback get_telemetry_summary path (list raises) with nested summary binding tags
    for tag_key in ("binding_id", "runtime_binding_id"):
        rows, _health = _run_case(
            [
                _nested_summary_item(
                    pid,
                    rid,
                    tag_key=tag_key,
                    binding_id=f"rb-old-{pid}",
                    collected_at="2026-12-09T12:00:00Z",
                    pnl=-500.0,
                    drawdown=0.0,
                )
                for pid, rid in owners
            ],
            fail_list=True,
        )
        for pid, _rid in owners:
            row = rows[pid]
            assert row["runtime_binding"]["id"] == f"rb-new-{pid}"
            assert row["runtime_binding"]["state"] == "active"
            assert row["status"] == "healthy"
            assert row["health"] == "healthy"
            assert row["runtime_binding"]["health"] == "healthy"
            assert "negative_pnl" not in row["runtime_health"]["reasons"]
            assert row["has_trading_telemetry"] is False
            assert row["performance_summary"]["pnl"] is None
            assert row["performance_summary"]["telemetry_runtime_count"] == 0

    # 10. Active rb-new telemetry tagged via nested summary.binding_id / summary.runtime_binding_id
    #     is preserved (solo and paired in both orders with nested-tagged retired rb-old).
    for tag_key in ("binding_id", "runtime_binding_id"):
        active_nested = [
            _nested_summary_item(
                pid,
                rid,
                tag_key=tag_key,
                binding_id=f"rb-new-{pid}",
                collected_at="2026-12-29T12:00:00Z",
                pnl=500.0,
                drawdown=0.0,
            )
            for pid, rid in owners
        ]
        rows, health = _run_case(active_nested)
        for pid, _rid in owners:
            row = rows[pid]
            assert row["runtime_binding"]["id"] == f"rb-new-{pid}"
            assert row["status"] == "healthy"
            assert row["health"] == "healthy"
            assert row["has_trading_telemetry"] is True
            assert row["performance_summary"]["pnl"] == 500.0
            assert row["performance_summary"]["telemetry_runtime_count"] == 1
            assert health[pid]["has_trading_telemetry"] is True

        for retired_last in (True, False):
            combined: list[dict[str, Any]] = []
            for pid, rid in owners:
                new_item = _nested_summary_item(
                    pid,
                    rid,
                    tag_key=tag_key,
                    binding_id=f"rb-new-{pid}",
                    collected_at="2026-12-29T12:00:00Z",
                    pnl=500.0,
                    drawdown=0.0,
                )
                old_item = _nested_summary_item(
                    pid,
                    rid,
                    tag_key=tag_key,
                    binding_id=f"rb-old-{pid}",
                    collected_at="2026-12-09T12:00:00Z",
                    pnl=-500.0,
                    drawdown=0.25,
                )
                combined.extend([new_item, old_item] if retired_last else [old_item, new_item])
            rows, health = _run_case(combined)
            for pid, _rid in owners:
                row = rows[pid]
                assert row["runtime_binding"]["id"] == f"rb-new-{pid}"
                assert row["status"] == "healthy"
                assert row["health"] == "healthy"
                assert row["has_trading_telemetry"] is True
                assert row["performance_summary"]["pnl"] == 500.0
                assert row["performance_summary"]["telemetry_runtime_count"] == 1
                assert health[pid]["has_trading_telemetry"] is True

    # 11. Genuinely untagged summary with a nested summary mapping is preserved.
    rows, health = _run_case([
        {
            "runtime_id": rid,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-29T12:00:00Z",
            "pnl": 125.0,
            "drawdown": 0.01,
            "summary": {"total_pnl": 125.0, "binding_id": ""},
        }
        for _pid, rid in owners
    ])
    for pid, _rid in owners:
        row = rows[pid]
        assert row["status"] == "healthy"
        assert row["has_trading_telemetry"] is True
        assert row["performance_summary"]["pnl"] == 125.0
        assert row["performance_summary"]["telemetry_runtime_count"] == 1
        assert health[pid]["has_trading_telemetry"] is True


def test_persona_fleet_and_health_filter_telemetry_by_capital_binding_and_persona_on_same_runtime() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: AC2 regression for
    summaries lacking binding_id/runtime_binding_id on same-runtime_id rollovers
    and shared-pool persona handovers."""

    def _seed_single_persona_rollover(store: Any) -> None:
        persona_id = "persona-cb-rollover"
        pool_id = "pool-cb-rollover"
        runtime_id = "rt-same"
        store.create_persona(
            persona_id=persona_id,
            tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
            name="CB Rollover Persona",
            actor_id="pantheon-dev-browser",
            created_at="2026-12-01T00:00:00Z",
            lifecycle_state="paper_running",
            status="active",
            metadata={
                "persona_class": "trading",
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "capital_pool_id": pool_id,
            },
        )
        cb_map = dict(store.data.get("bindings") or {})
        cb_old = {
            "id": "cb-old",
            "binding_id": "cb-old",
            "persona_capital_binding_id": "cb-old",
            "persona_id": persona_id,
            "capital_pool_id": pool_id,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "status": "revoked",
            "validity": "revoked",
            "revoked_at": "2026-12-10T00:00:00Z",
            "created_at": "2026-12-01T00:00:00Z",
        }
        cb_new = {
            "id": "cb-new",
            "binding_id": "cb-new",
            "persona_capital_binding_id": "cb-new",
            "persona_id": persona_id,
            "capital_pool_id": pool_id,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "status": "active",
            "validity": "active",
            "created_at": "2026-12-29T00:00:00Z",
        }
        store.data["bindings"] = {"cb-old": cb_old, "cb-new": cb_new, **cb_map}

        rb_old = {
            "id": "rb-old",
            "binding_id": "rb-old",
            "runtime_binding_id": "rb-old",
            "runtime_id": runtime_id,
            "persona_id": persona_id,
            "persona_capital_binding_id": "cb-old",
            "capital_pool_id": pool_id,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": "retired",
            "state": "retired",
            "effective_at": "2026-12-01T00:00:00Z",
            "retired_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
            "created_at": "2026-12-01T00:00:00Z",
        }
        rb_new = {
            "id": "rb-new",
            "binding_id": "rb-new",
            "runtime_binding_id": "rb-new",
            "runtime_id": runtime_id,
            "persona_id": persona_id,
            "persona_capital_binding_id": "cb-new",
            "capital_pool_id": pool_id,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": "active",
            "state": "active",
            "effective_at": "2026-12-29T00:00:00Z",
            "updated_at": "2026-12-29T00:00:00Z",
            "created_at": "2026-12-29T00:00:00Z",
        }
        rb_map = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {"rb-old": rb_old, "rb-new": rb_new, **rb_map}

    def _seed_shared_pool_two_personas(store: Any) -> None:
        pool_id = "pool-shared-rt"
        runtime_id = "rt-shared"
        for pid, name, created in (
            ("persona-old", "Old Shared Persona", "2026-12-01T00:00:00Z"),
            ("persona-new", "New Shared Persona", "2026-12-29T00:00:00Z"),
        ):
            store.create_persona(
                persona_id=pid,
                tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
                name=name,
                actor_id="pantheon-dev-browser",
                created_at=created,
                lifecycle_state="paper_running",
                status="active",
                metadata={
                    "persona_class": "trading",
                    "deployment_stage": "paper",
                    "capital_mode": "paper",
                    "capital_pool_id": pool_id,
                },
            )
        cb_map = dict(store.data.get("bindings") or {})
        store.data["bindings"] = {
            "cb-old": {
                "id": "cb-old",
                "binding_id": "cb-old",
                "persona_capital_binding_id": "cb-old",
                "persona_id": "persona-old",
                "capital_pool_id": pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "status": "revoked",
                "validity": "revoked",
                "revoked_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
            "cb-new": {
                "id": "cb-new",
                "binding_id": "cb-new",
                "persona_capital_binding_id": "cb-new",
                "persona_id": "persona-new",
                "capital_pool_id": pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "status": "active",
                "validity": "active",
                "created_at": "2026-12-29T00:00:00Z",
            },
            **cb_map,
        }
        rb_map = dict(store.data.get("runtime_bindings") or {})
        store.data["runtime_bindings"] = {
            "rb-old": {
                "id": "rb-old",
                "binding_id": "rb-old",
                "runtime_binding_id": "rb-old",
                "runtime_id": runtime_id,
                "persona_id": "persona-old",
                "persona_capital_binding_id": "cb-old",
                "capital_pool_id": pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "retired",
                "effective_at": "2026-12-01T00:00:00Z",
                "retired_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
            "rb-new": {
                "id": "rb-new",
                "binding_id": "rb-new",
                "runtime_binding_id": "rb-new",
                "runtime_id": runtime_id,
                "persona_id": "persona-new",
                "persona_capital_binding_id": "cb-new",
                "capital_pool_id": pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            },
            **rb_map,
        }

    def _run_scenario(
        seed_fn: Any,
        summaries: list[dict[str, Any]],
        *,
        fail_list: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with tempfile.TemporaryDirectory() as td:
            client = _fresh_client(td)
            store = client.app.state.store
            personas_service._persona_fleet_shared_cache_clear()
            seed_fn(store)
            telemetry_port = DomainTelemetryPort(telemetry_summaries=summaries)
            if fail_list:
                def _boom() -> list[dict[str, Any]]:
                    raise RuntimeError("list unavailable")
                telemetry_port.list_telemetry_summaries = _boom  # type: ignore[method-assign]
            store.ports.lifecycle_telemetry_governance.telemetry = telemetry_port

            resp = client.get(
                "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
                headers=OPERATOR_HEADERS,
            )
            assert resp.status_code == 200, resp.text
            rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}
            if fail_list:
                return rows, {}

            token = personas_service._current_persona_service.set(client.app.state.service)
            try:
                health_items = {
                    item["persona_id"]: item
                    for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
                }
            finally:
                personas_service._current_persona_service.reset(token)
            return rows, health_items

    # --- Scenario A: Single trading persona, same pool & runtime_id=rt-same ---
    pid = "persona-cb-rollover"

    # A1. Old Dec 9 summary tagged only by persona_capital_binding_id=cb-old (top-level, nested, fallback)
    for nested in (False, True):
        for fail_list in (False, True):
            old_cb_summary: dict[str, Any] = {
                "runtime_id": "rt-same",
                "persona_id": pid,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-09T12:00:00Z",
                "pnl": -500.0,
                "drawdown": 0.25,
            }
            if nested:
                old_cb_summary["summary"] = {"persona_capital_binding_id": "cb-old"}
            else:
                old_cb_summary["persona_capital_binding_id"] = "cb-old"
            rows, health = _run_scenario(
                _seed_single_persona_rollover,
                [old_cb_summary],
                fail_list=fail_list,
            )
            row = rows[pid]
            assert row["runtime_binding_id"] == "rb-new"
            assert row["runtime_binding"]["id"] == "rb-new"
            assert row["runtime_binding"]["state"] == "active"
            assert row["runtime_binding"]["health"] == "healthy"
            assert row["status"] == "healthy"
            assert row["health"] == "healthy"
            assert "drawdown_threshold" not in row["runtime_health"]["reasons"]
            assert "negative_pnl" not in row["runtime_health"]["reasons"]
            assert row["has_trading_telemetry"] is False
            assert row["performance_summary"]["pnl"] is None
            assert row["performance_summary"]["telemetry_runtime_count"] == 0
            if not fail_list:
                assert health[pid]["has_trading_telemetry"] is False

    # A2. Active cb-new summary (no binding_id/runtime_binding_id) preserves critical status
    rows, health = _run_scenario(
        _seed_single_persona_rollover,
        [
            {
                "runtime_id": "rt-same",
                "persona_id": pid,
                "persona_capital_binding_id": "cb-new",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-29T12:00:00Z",
                "pnl": -500.0,
                "drawdown": 0.25,
            }
        ],
    )
    row = rows[pid]
    assert row["runtime_binding"]["id"] == "rb-new"
    assert row["status"] == "critical"
    assert row["health"] == "critical"
    assert row["runtime_binding"]["health"] == "critical"
    assert row["performance_summary"]["pnl"] == -500.0
    assert row["has_trading_telemetry"] is True
    assert health[pid]["has_trading_telemetry"] is True

    # A3. Paired cb-old critical + cb-new healthy in both orders selects cb-new
    cb_old_crit = {
        "runtime_id": "rt-same",
        "persona_id": pid,
        "persona_capital_binding_id": "cb-old",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-09T12:00:00Z",
        "pnl": -500.0,
        "drawdown": 0.25,
    }
    cb_new_ok = {
        "runtime_id": "rt-same",
        "persona_id": pid,
        "persona_capital_binding_id": "cb-new",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-29T12:00:00Z",
        "pnl": 500.0,
        "drawdown": 0.0,
    }
    for pair in ([cb_old_crit, cb_new_ok], [cb_new_ok, cb_old_crit]):
        rows, health = _run_scenario(_seed_single_persona_rollover, pair)
        row = rows[pid]
        assert row["status"] == "healthy"
        assert row["health"] == "healthy"
        assert row["performance_summary"]["pnl"] == 500.0
        assert row["has_trading_telemetry"] is True
        assert health[pid]["has_trading_telemetry"] is True

    # A4. Genuinely untagged legacy summary matching runtime_id is preserved
    rows, health = _run_scenario(
        _seed_single_persona_rollover,
        [
            {
                "runtime_id": "rt-same",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-29T12:00:00Z",
                "pnl": 125.0,
                "drawdown": 0.01,
            }
        ],
    )
    row = rows[pid]
    assert row["status"] == "healthy"
    assert row["performance_summary"]["pnl"] == 125.0
    assert row["has_trading_telemetry"] is True
    assert health[pid]["has_trading_telemetry"] is True

    # --- Scenario B: Shared-pool two personas reusing runtime_id=rt-shared ---

    # B1. Old summary tagged only by persona_id=persona-old (top-level, nested, fallback)
    for nested in (False, True):
        for fail_list in (False, True):
            old_persona_summary: dict[str, Any] = {
                "runtime_id": "rt-shared",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-09T12:00:00Z",
                "pnl": -500.0,
                "drawdown": 0.25,
            }
            if nested:
                old_persona_summary["summary"] = {"persona_id": "persona-old"}
            else:
                old_persona_summary["persona_id"] = "persona-old"
            rows, health = _run_scenario(
                _seed_shared_pool_two_personas,
                [old_persona_summary],
                fail_list=fail_list,
            )
            new_row = rows["persona-new"]
            assert new_row["runtime_binding"]["id"] == "rb-new"
            assert new_row["runtime_binding"]["state"] == "active"
            assert new_row["status"] == "healthy"
            assert new_row["health"] == "healthy"
            assert new_row["runtime_binding"]["health"] == "healthy"
            assert new_row["performance_summary"]["pnl"] is None
            assert new_row["has_trading_telemetry"] is False
            if not fail_list:
                assert health["persona-new"]["has_trading_telemetry"] is False

    # B2. Old summary tagged only by persona_capital_binding_id=cb-old (no persona_id/binding_id)
    for fail_list in (False, True):
        rows, health = _run_scenario(
            _seed_shared_pool_two_personas,
            [
                {
                    "runtime_id": "rt-shared",
                    "persona_capital_binding_id": "cb-old",
                    "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                    "deployment_stage": "paper",
                    "collected_at": "2026-12-09T12:00:00Z",
                    "pnl": -500.0,
                    "drawdown": 0.25,
                }
            ],
            fail_list=fail_list,
        )
        new_row = rows["persona-new"]
        assert new_row["status"] == "healthy"
        assert new_row["health"] == "healthy"
        assert new_row["performance_summary"]["pnl"] is None
        assert new_row["has_trading_telemetry"] is False
        if not fail_list:
            assert health["persona-new"]["has_trading_telemetry"] is False

    # B3. Active summary for persona-new (by persona_id or cb-new) stays critical for persona-new
    #     and does not leak onto persona-old
    for extra in ({"persona_id": "persona-new"}, {"persona_capital_binding_id": "cb-new"}):
        rows, health = _run_scenario(
            _seed_shared_pool_two_personas,
            [
                {
                    "runtime_id": "rt-shared",
                    "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                    "deployment_stage": "paper",
                    "collected_at": "2026-12-29T12:00:00Z",
                    "pnl": -500.0,
                    "drawdown": 0.25,
                    **extra,
                }
            ],
        )
        assert rows["persona-new"]["status"] == "critical"
        assert rows["persona-new"]["performance_summary"]["pnl"] == -500.0
        assert rows["persona-new"]["has_trading_telemetry"] is True
        assert health["persona-new"]["has_trading_telemetry"] is True
        assert rows["persona-old"]["status"] != "critical"
        assert rows["persona-old"]["has_trading_telemetry"] is False
        assert health["persona-old"]["has_trading_telemetry"] is False

    # B4. Paired persona-old critical + persona-new healthy in both orders selects persona-new
    old_p_crit = {
        "runtime_id": "rt-shared",
        "persona_id": "persona-old",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-09T12:00:00Z",
        "pnl": -500.0,
        "drawdown": 0.25,
    }
    new_p_ok = {
        "runtime_id": "rt-shared",
        "persona_id": "persona-new",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-29T12:00:00Z",
        "pnl": 500.0,
        "drawdown": 0.0,
    }
    for pair in ([old_p_crit, new_p_ok], [new_p_ok, old_p_crit]):
        rows, health = _run_scenario(_seed_shared_pool_two_personas, pair)
        new_row = rows["persona-new"]
        assert new_row["status"] == "healthy"
        assert new_row["health"] == "healthy"
        assert new_row["performance_summary"]["pnl"] == 500.0
        assert new_row["has_trading_telemetry"] is True
        assert health["persona-new"]["has_trading_telemetry"] is True


def test_persona_fleet_and_health_reject_conflicting_pool_tagged_telemetry_on_same_runtime() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: AC2 regression for
    conflicting explicit capital_pool_id / pool_id tags on same-runtime_id
    cross-pool rollovers (pool-old -> pool-new) without binding tags."""

    def _seed_cross_pool_rollover(store: Any) -> None:
        persona_id = "persona-pool-rollover"
        runtime_id = "rt-cross-pool"
        store.create_persona(
            persona_id=persona_id,
            tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
            name="Cross Pool Rollover Persona",
            actor_id="pantheon-dev-browser",
            created_at="2026-12-01T00:00:00Z",
            lifecycle_state="paper_running",
            status="active",
            metadata={
                "persona_class": "trading",
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "capital_pool_id": "pool-new",
            },
        )
        rb_map = dict(store.data.get("runtime_bindings") or {})
        rb_old = {
            "id": "rb-old",
            "binding_id": "rb-old",
            "runtime_binding_id": "rb-old",
            "runtime_id": runtime_id,
            "persona_id": persona_id,
            "capital_pool_id": "pool-old",
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": "retired",
            "state": "retired",
            "effective_at": "2026-12-01T00:00:00Z",
            "retired_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
            "created_at": "2026-12-01T00:00:00Z",
        }
        rb_new = {
            "id": "rb-new",
            "binding_id": "rb-new",
            "runtime_binding_id": "rb-new",
            "runtime_id": runtime_id,
            "persona_id": persona_id,
            "capital_pool_id": "pool-new",
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": "active",
            "state": "active",
            "effective_at": "2026-12-29T00:00:00Z",
            "updated_at": "2026-12-29T00:00:00Z",
            "created_at": "2026-12-29T00:00:00Z",
        }
        store.data["runtime_bindings"] = {"rb-old": rb_old, "rb-new": rb_new, **rb_map}

    def _run(
        summaries: list[dict[str, Any]],
        *,
        fail_list: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with tempfile.TemporaryDirectory() as td:
            client = _fresh_client(td)
            store = client.app.state.store
            personas_service._persona_fleet_shared_cache_clear()
            _seed_cross_pool_rollover(store)
            telemetry_port = DomainTelemetryPort(telemetry_summaries=summaries)
            if fail_list:
                def _boom() -> list[dict[str, Any]]:
                    raise RuntimeError("list unavailable")
                telemetry_port.list_telemetry_summaries = _boom  # type: ignore[method-assign]
            store.ports.lifecycle_telemetry_governance.telemetry = telemetry_port

            resp = client.get(
                "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
                headers=OPERATOR_HEADERS,
            )
            assert resp.status_code == 200, resp.text
            rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}
            if fail_list:
                return rows, {}

            token = personas_service._current_persona_service.set(client.app.state.service)
            try:
                health_items = {
                    item["persona_id"]: item
                    for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
                }
            finally:
                personas_service._current_persona_service.reset(token)
            return rows, health_items

    pid = "persona-pool-rollover"

    # 1. Explicit pool-old tag (top-level capital_pool_id, nested summary.capital_pool_id,
    #    and top-level pool_id) rejected for both degraded (pnl=-500) and critical (drawdown=0.25)
    #    on both list and get_telemetry_summary fallback paths.
    tag_variants = (
        {"capital_pool_id": "pool-old"},
        {"summary": {"capital_pool_id": "pool-old"}},
        {"pool_id": "pool-old"},
        {"capital_pool_id": "pool-new", "summary": {"capital_pool_id": "pool-old"}},
    )
    metric_variants = (
        {"pnl": -500.0, "drawdown": 0.0},
        {"pnl": -500.0, "drawdown": 0.25},
    )
    for tag_fields in tag_variants:
        for metrics in metric_variants:
            for fail_list in (False, True):
                old_summary: dict[str, Any] = {
                    "runtime_id": "rt-cross-pool",
                    "persona_id": pid,
                    "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                    "deployment_stage": "paper",
                    "collected_at": "2026-12-09T12:00:00Z",
                    **metrics,
                    **tag_fields,
                }
                rows, health = _run([old_summary], fail_list=fail_list)
                row = rows[pid]
                assert row["runtime_binding_id"] == "rb-new"
                assert row["runtime_binding"]["id"] == "rb-new"
                assert row["runtime_binding"]["state"] == "active"
                assert row["runtime_binding"]["health"] == "healthy"
                assert row["status"] == "healthy"
                assert row["health"] == "healthy"
                assert "negative_pnl" not in row["runtime_health"]["reasons"]
                assert "drawdown_threshold" not in row["runtime_health"]["reasons"]
                assert row["has_trading_telemetry"] is False
                assert row["performance_summary"]["pnl"] is None
                assert row["performance_summary"]["telemetry_runtime_count"] == 0
                if not fail_list:
                    assert health[pid]["has_trading_telemetry"] is False

    # 2. Valid active pool-new critical summary is retained.
    rows, health = _run([
        {
            "runtime_id": "rt-cross-pool",
            "persona_id": pid,
            "capital_pool_id": "pool-new",
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-29T12:00:00Z",
            "pnl": -500.0,
            "drawdown": 0.25,
        }
    ])
    row = rows[pid]
    assert row["runtime_binding"]["id"] == "rb-new"
    assert row["status"] == "critical"
    assert row["health"] == "critical"
    assert row["runtime_binding"]["health"] == "critical"
    assert row["performance_summary"]["pnl"] == -500.0
    assert row["has_trading_telemetry"] is True
    assert health[pid]["has_trading_telemetry"] is True

    # 3. Paired pool-old critical + pool-new healthy in both orders selects pool-new.
    pool_old_crit = {
        "runtime_id": "rt-cross-pool",
        "persona_id": pid,
        "capital_pool_id": "pool-old",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-09T12:00:00Z",
        "pnl": -500.0,
        "drawdown": 0.25,
    }
    pool_new_ok = {
        "runtime_id": "rt-cross-pool",
        "persona_id": pid,
        "capital_pool_id": "pool-new",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-29T12:00:00Z",
        "pnl": 500.0,
        "drawdown": 0.0,
    }
    for pair in ([pool_old_crit, pool_new_ok], [pool_new_ok, pool_old_crit]):
        rows, health = _run(pair)
        row = rows[pid]
        assert row["status"] == "healthy"
        assert row["health"] == "healthy"
        assert row["performance_summary"]["pnl"] == 500.0
        assert row["has_trading_telemetry"] is True
        assert health[pid]["has_trading_telemetry"] is True

    # 4. Genuinely untagged legacy summary (no pool or binding tags) is retained.
    rows, health = _run([
        {
            "runtime_id": "rt-cross-pool",
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-29T12:00:00Z",
            "pnl": 125.0,
            "drawdown": 0.01,
        }
    ])
    row = rows[pid]
    assert row["status"] == "healthy"
    assert row["performance_summary"]["pnl"] == 125.0
    assert row["has_trading_telemetry"] is True
    assert health[pid]["has_trading_telemetry"] is True


def test_persona_health_rejects_retired_runtime_id_persona_match_and_preserves_multi_active() -> None:
    """BFF-MGMT-PERSONA-FLEET-ACTIVE-BINDING-20261229: AC2 regression ensuring
    persona_id matching in persona-health cannot override a known retired
    runtime_id (rt-old retired -> rt-new active on same pool), while preserving
    legitimate multiple active runtimes."""

    def _seed_distinct_rt(store: Any, *, multi_active: bool) -> None:
        persona_id = "persona-distinct-rt"
        pool_id = "pool-distinct-rt"
        store.create_persona(
            persona_id=persona_id,
            tenant_id=B3_ADMITTED_FIXTURE_TENANT_ID,
            name="Distinct RT Persona",
            actor_id="pantheon-dev-browser",
            created_at="2026-12-01T00:00:00Z",
            lifecycle_state="paper_running",
            status="active",
            metadata={
                "persona_class": "trading",
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "capital_pool_id": pool_id,
            },
        )
        rb_map = dict(store.data.get("runtime_bindings") or {})
        rbs: dict[str, dict[str, Any]] = {
            "rb-old": {
                "id": "rb-old",
                "binding_id": "rb-old",
                "runtime_binding_id": "rb-old",
                "runtime_id": "rt-old",
                "persona_id": persona_id,
                "capital_pool_id": pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "retired",
                "state": "retired",
                "effective_at": "2026-12-01T00:00:00Z",
                "retired_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "created_at": "2026-12-01T00:00:00Z",
            },
        }
        if multi_active:
            rbs["rb-active-1"] = {
                "id": "rb-active-1",
                "binding_id": "rb-active-1",
                "runtime_binding_id": "rb-active-1",
                "runtime_id": "rt-active-1",
                "persona_id": persona_id,
                "capital_pool_id": pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            }
            rbs["rb-active-2"] = {
                "id": "rb-active-2",
                "binding_id": "rb-active-2",
                "runtime_binding_id": "rb-active-2",
                "runtime_id": "rt-active-2",
                "persona_id": persona_id,
                "capital_pool_id": pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-28T00:00:00Z",
                "updated_at": "2026-12-28T00:00:00Z",
                "created_at": "2026-12-28T00:00:00Z",
            }
        else:
            rbs["rb-new"] = {
                "id": "rb-new",
                "binding_id": "rb-new",
                "runtime_binding_id": "rb-new",
                "runtime_id": "rt-new",
                "persona_id": persona_id,
                "capital_pool_id": pool_id,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "deployment_mode": "paper",
                "status": "active",
                "state": "active",
                "effective_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T00:00:00Z",
                "created_at": "2026-12-29T00:00:00Z",
            }
        store.data["runtime_bindings"] = {**rbs, **rb_map}

    def _run(
        summaries: list[dict[str, Any]],
        *,
        multi_active: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with tempfile.TemporaryDirectory() as td:
            client = _fresh_client(td)
            store = client.app.state.store
            personas_service._persona_fleet_shared_cache_clear()
            _seed_distinct_rt(store, multi_active=multi_active)
            store.ports.lifecycle_telemetry_governance.telemetry = DomainTelemetryPort(
                telemetry_summaries=summaries
            )
            resp = client.get(
                "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=20",
                headers=OPERATOR_HEADERS,
            )
            assert resp.status_code == 200, resp.text
            rows = {item["persona_id"]: item for item in resp.json()["data"]["items"]}
            token = personas_service._current_persona_service.set(client.app.state.service)
            try:
                health_items = {
                    item["persona_id"]: item
                    for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
                }
            finally:
                personas_service._current_persona_service.reset(token)
            return rows, health_items

    pid = "persona-distinct-rt"

    # 1. Single active rt-new after retired rt-old: old summary tagged persona_id + rt-old
    #    (top-level or nested summary.runtime_id) must be rejected by both fleet and health.
    for old_summary in (
        {
            "runtime_id": "rt-old",
            "persona_id": pid,
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-09T12:00:00Z",
            "pnl": -500.0,
            "drawdown": 0.25,
        },
        {
            "persona_id": pid,
            "summary": {"runtime_id": "rt-old"},
            "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": "2026-12-09T12:00:00Z",
            "pnl": -500.0,
            "drawdown": 0.25,
        },
    ):
        rows, health = _run([old_summary], multi_active=False)
        row = rows[pid]
        assert row["runtime_binding_id"] == "rb-new"
        assert row["runtime_binding"]["id"] == "rb-new"
        assert row["runtime_binding"]["state"] == "active"
        assert row["status"] == "healthy"
        assert row["health"] == "healthy"
        assert row["has_trading_telemetry"] is False
        assert health[pid]["has_trading_telemetry"] is False

    # 2. Multi-active runtimes (rt-active-1 + rt-active-2) alongside retired rt-old:
    #    a) Only rt-old summary tagged persona_id -> both fleet and health False.
    rows, health = _run(
        [
            {
                "runtime_id": "rt-old",
                "persona_id": pid,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-09T12:00:00Z",
                "pnl": -500.0,
                "drawdown": 0.25,
            }
        ],
        multi_active=True,
    )
    assert rows[pid]["status"] == "healthy"
    assert rows[pid]["has_trading_telemetry"] is False
    assert health[pid]["has_trading_telemetry"] is False

    #    b) Retired rt-old critical + second active rt-active-2 healthy (with and without persona_id)
    #       -> rt-old excluded, rt-active-2 preserved in both fleet and health.
    for extra in ({"persona_id": pid}, {}):
        rows, health = _run(
            [
                {
                    "runtime_id": "rt-old",
                    "persona_id": pid,
                    "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                    "deployment_stage": "paper",
                    "collected_at": "2026-12-09T12:00:00Z",
                    "pnl": -500.0,
                    "drawdown": 0.25,
                },
                {
                    "runtime_id": "rt-active-2",
                    "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                    "deployment_stage": "paper",
                    "collected_at": "2026-12-28T12:00:00Z",
                    "pnl": 250.0,
                    "drawdown": 0.0,
                    **extra,
                },
            ],
            multi_active=True,
        )
        row = rows[pid]
        assert row["status"] == "healthy"
        assert row["health"] == "healthy"
        assert row["has_trading_telemetry"] is True
        assert row["performance_summary"]["pnl"] == 250.0
        assert health[pid]["has_trading_telemetry"] is True

    #    c) Only second active rt-active-2 tagged persona_id (no rt-active-1 summary)
    #       is preserved in health.
    rows, health = _run(
        [
            {
                "runtime_id": "rt-active-2",
                "persona_id": pid,
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-28T12:00:00Z",
                "pnl": 250.0,
                "drawdown": 0.0,
            }
        ],
        multi_active=True,
    )
    assert rows[pid]["status"] == "healthy"
    assert rows[pid]["has_trading_telemetry"] is True
    assert rows[pid]["performance_summary"]["pnl"] == 250.0
    assert health[pid]["has_trading_telemetry"] is True


_MATRIX_IDENTITY_FIELDS = ("runtime_id", "id", "runtime_binding_id", "binding_id")
_MATRIX_SUMMARY_TAGS = ("persona", "binding", "runtime", "conflicting_pool", "untagged")
_MATRIX_RETIRED_PNL = -500.0
_MATRIX_RETIRED_DRAWDOWN = 0.25


def _matrix_runtime_record(
    identity_field: str, identity: str, *, state: str, day: str, runtime_id: str | None
) -> dict[str, Any]:
    record: dict[str, Any] = {
        identity_field: identity,
        "persona_id": "persona-matrix",
        "capital_pool_id": "pool-matrix",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "deployment_mode": "paper",
        "status": state,
        "state": state,
        "effective_at": f"2026-12-{day}T00:00:00Z",
    }
    if runtime_id is not None:
        record["runtime_id"] = runtime_id
    return record


def _matrix_entry_points(
    td: str,
    *,
    records: list[dict[str, Any]],
    summary: dict[str, Any],
    league_runtime_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    client = _fresh_client(td)
    store = client.app.state.store
    personas_service._persona_fleet_shared_cache_clear()
    _seed_shared_pool_persona(
        store,
        persona_id="persona-matrix",
        name="Matrix",
        pool_id="pool-matrix",
        capital_binding_id="cb-matrix",
    )
    existing = dict(store.data.get("runtime_bindings") or {})
    store.data["runtime_bindings"] = {
        **{f"matrix-{index}": record for index, record in enumerate(records)},
        **existing,
    }
    _seed_telemetry_summary(store, summary.get("runtime_id") or "matrix-summary", summary)
    if league_runtime_id is not None:
        store.data["persona_league"] = [
            {
                "persona_id": "persona-matrix",
                "runtime_id": league_runtime_id,
                "capital_pool_id": "pool-matrix",
                "metrics": {
                    "pnl": _MATRIX_RETIRED_PNL,
                    "max_drawdown": _MATRIX_RETIRED_DRAWDOWN,
                },
            }
        ]
    response = client.get(
        "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=50",
        headers=OPERATOR_HEADERS,
    )
    assert response.status_code == 200, response.text
    fleet = {item["persona_id"]: item for item in response.json()["data"]["items"]}
    personas_service._persona_fleet_shared_cache_clear()
    token = personas_service._current_persona_service.set(client.app.state.service)
    try:
        health = {
            item["persona_id"]: item
            for item in personas_service._build_persona_health_items_impl("2026-12-29T12:00:00Z")
        }
    finally:
        personas_service._current_persona_service.reset(token)
    return fleet["persona-matrix"], health["persona-matrix"]


@pytest.mark.parametrize("retired_first", (True, False))
@pytest.mark.parametrize("same_runtime_id", (False, True))
@pytest.mark.parametrize("summary_tag", _MATRIX_SUMMARY_TAGS)
@pytest.mark.parametrize("with_league", (False, True))
@pytest.mark.parametrize("identity_field", _MATRIX_IDENTITY_FIELDS)
def test_persona_fleet_and_health_share_one_runtime_decision(
    identity_field: str,
    with_league: bool,
    summary_tag: str,
    same_runtime_id: bool,
    retired_first: bool,
) -> None:
    """A retired binding never supplies the runtime ID or performance, and both
    entry points make the same decision whatever identity field names the
    active binding."""
    if identity_field in ("runtime_id", "id"):
        new_runtime = "rt-old" if same_runtime_id else "rt-new"
        active = _matrix_runtime_record(
            identity_field, new_runtime, state="active", day="29", runtime_id=None
        )
    else:
        new_runtime = "rt-old" if same_runtime_id else None
        active = _matrix_runtime_record(
            identity_field, "rb-new", state="active", day="29", runtime_id=new_runtime
        )
    retired = _matrix_runtime_record(
        "runtime_binding_id", "rb-old", state="retired", day="01", runtime_id="rt-old"
    )
    # The sole summary is the retired runtime's unless the IDs coincide and it
    # is meant to describe the live runtime.
    summary: dict[str, Any] = {
        "runtime_id": "rt-old",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-29T10:00:00Z",
        "pnl": _MATRIX_RETIRED_PNL,
        "max_drawdown": _MATRIX_RETIRED_DRAWDOWN,
    }
    summary.update(
        {
            "persona": {"persona_id": "persona-matrix"},
            "binding": {"runtime_binding_id": "rb-old"},
            "runtime": {},
            "conflicting_pool": {"capital_pool_id": "pool-other"},
            "untagged": {},
        }[summary_tag]
    )
    if summary_tag == "runtime":
        summary["execution_runtime_id"] = "rt-old"
    records = [retired, active] if retired_first else [active, retired]

    with tempfile.TemporaryDirectory() as td:
        fleet, health = _matrix_entry_points(
            td,
            records=records,
            summary=summary,
            league_runtime_id="rt-old" if with_league else None,
        )

    # Untagged telemetry keyed by a runtime ID the live binding also carries is
    # legitimate legacy telemetry; anything naming the retired binding or a
    # foreign pool is not.
    owns_summary = same_runtime_id and summary_tag in ("persona", "runtime", "untagged")
    assert fleet["runtime_id"] == new_runtime
    assert health["runtime_id"] == new_runtime
    assert fleet["runtime_binding"]["state"] == "active"
    assert health["has_trading_telemetry"] is owns_summary
    assert fleet["has_trading_telemetry"] is owns_summary
    # A league row naming the live runtime ID is that runtime's own data; only
    # a row left naming a retired ID must lose its performance.
    if not owns_summary and not (with_league and same_runtime_id):
        for row in (fleet, health):
            rendered = json.dumps(row, sort_keys=True)
            assert str(_MATRIX_RETIRED_PNL) not in rendered
            assert str(_MATRIX_RETIRED_DRAWDOWN) not in rendered
            if not same_runtime_id:
                assert "rt-old" not in rendered


@pytest.mark.parametrize("retired_first", (True, False))
@pytest.mark.parametrize("with_league", (False, True))
@pytest.mark.parametrize(
    ("summary_id", "owned"),
    (("rt-old", False), ("rt-new", True), ("matrix-summary", True)),
)
def test_persona_fleet_and_health_attribute_id_only_persona_summary(
    summary_id: str,
    owned: bool,
    with_league: bool,
    retired_first: bool,
) -> None:
    """``id`` naming a recorded runtime is attributed to that runtime, so the
    persona tag cannot carry a retired runtime's telemetry onto the live one.
    A live ``id``, or one naming no runtime, stays valid persona telemetry."""
    retired = _matrix_runtime_record(
        "runtime_binding_id", "rb-old", state="retired", day="01", runtime_id="rt-old"
    )
    del retired["persona_id"]
    active = _matrix_runtime_record(
        "runtime_binding_id", "rb-new", state="active", day="29", runtime_id="rt-new"
    )
    summary = {
        "id": summary_id,
        "persona_id": "persona-matrix",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-29T10:00:00Z",
        "pnl": _MATRIX_RETIRED_PNL,
        "drawdown": _MATRIX_RETIRED_DRAWDOWN,
    }

    with tempfile.TemporaryDirectory() as td:
        fleet, health = _matrix_entry_points(
            td,
            records=[retired, active] if retired_first else [active, retired],
            summary=summary,
            league_runtime_id="rt-old" if with_league else None,
        )

    assert fleet["runtime_id"] == health["runtime_id"] == "rt-new"
    assert fleet["has_trading_telemetry"] is owned
    assert health["has_trading_telemetry"] is owned
    if not owned:
        assert fleet["status"] == "healthy"
        assert fleet["health"] != "critical"
        assert fleet["runtime_binding"]["health"] != "critical"


@pytest.mark.parametrize("with_league", (False, True))
def test_persona_fleet_and_health_return_null_runtime_for_retired_only_binding(
    with_league: bool,
) -> None:
    retired = _matrix_runtime_record(
        "runtime_binding_id", "rb-old", state="retired", day="01", runtime_id="rt-old"
    )
    with tempfile.TemporaryDirectory() as td:
        fleet, health = _matrix_entry_points(
            td,
            records=[retired],
            summary={
                "runtime_id": "rt-old",
                "persona_id": "persona-matrix",
                "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
                "deployment_stage": "paper",
                "collected_at": "2026-12-29T10:00:00Z",
                "pnl": _MATRIX_RETIRED_PNL,
                "max_drawdown": _MATRIX_RETIRED_DRAWDOWN,
            },
            league_runtime_id="rt-old" if with_league else None,
        )
    assert fleet["runtime_id"] is None
    assert health["runtime_id"] is None
    assert health["has_trading_telemetry"] is False
    for row in (fleet, health):
        rendered = json.dumps(row, sort_keys=True)
        assert "rt-old" not in rendered
        assert str(_MATRIX_RETIRED_PNL) not in rendered
        assert str(_MATRIX_RETIRED_DRAWDOWN) not in rendered


@pytest.mark.parametrize(
    ("metric_owners", "tags", "pnl", "drawdown", "status"),
    (
        # Both observations belong to the retired binding.
        (("rb-old", "rb-old"), {}, None, None, "healthy"),
        # Only PnL is stale on a summary that names the live binding.
        (("rb-old", "rb-new"), {"runtime_id": "rt-same", "binding_id": "rb-new"}, None, 0.01, "healthy"),
        # The live binding's own metrics still count.
        (("rb-new", "rb-new"), {}, -500.0, 0.01, "degraded"),
        # Legacy summaries without per-metric owners are unchanged.
        ((None, None), {}, -500.0, 0.01, "degraded"),
    ),
)
def test_persona_fleet_and_health_attribute_each_metric_to_its_binding(
    metric_owners: tuple[str | None, str | None],
    tags: dict[str, Any],
    pnl: float | None,
    drawdown: float | None,
    status: str,
) -> None:
    retired = _matrix_runtime_record(
        "runtime_binding_id", "rb-old", state="retired", day="01", runtime_id="rt-same"
    )
    del retired["persona_id"]
    retired["retired_at"] = "2026-12-10T00:00:00Z"
    active = _matrix_runtime_record(
        "runtime_binding_id", "rb-new", state="active", day="29", runtime_id="rt-same"
    )
    pnl_owner, drawdown_owner = metric_owners
    summary: dict[str, Any] = {
        "id": "summary-1",
        "persona_id": "persona-matrix",
        "tenant_id": B3_ADMITTED_FIXTURE_TENANT_ID,
        "deployment_stage": "paper",
        "collected_at": "2026-12-29T12:00:00Z",
        "pnl": -500.0,
        "drawdown": 0.25 if drawdown_owner == "rb-old" else 0.01,
        **tags,
    }
    if pnl_owner:
        summary["pnl_binding_id"] = pnl_owner
        summary["drawdown_binding_id"] = drawdown_owner

    with tempfile.TemporaryDirectory() as td:
        fleet, health = _matrix_entry_points(
            td, records=[retired, active], summary=summary, league_runtime_id=None
        )

    has_metrics = pnl is not None or drawdown is not None
    assert fleet["has_trading_telemetry"] is has_metrics
    assert health["has_trading_telemetry"] is has_metrics
    assert fleet["status"] == fleet["runtime_binding"]["health"] == status
    assert fleet["performance_summary"].get("pnl") == pnl
    for row in (fleet, health):
        rendered = json.dumps(row, sort_keys=True)
        if pnl is None:
            assert "-500" not in rendered
        if drawdown is None:
            assert "0.25" not in rendered
