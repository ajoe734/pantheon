from __future__ import annotations

import ast
import copy
from datetime import datetime, timezone, timedelta
from functools import partial
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.params import Param as FastAPIParam
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from services.control_plane.bff.command_queue import CommandStore
from services.control_plane.bff.personas import service as personas_service
from services.control_plane.bff.personas.service import PersonaService
from services.control_plane.bff.personas.router import create_personas_router
from services.control_plane.bff.management_read_models.ranking_router import create_performance_attribution_router
from services.control_plane.bff.shared.cross_domain_utils import (
    _management_as_float,
    _management_first_float,
    _management_nested_value,
    _management_telemetry_rollup,
    _resolve_param,
)


from services.control_plane.bff.persona_provisioning import MemoryPersonaProvisioningStore
from services.control_plane.bff.test_persona_provisioning_coordinator import FakeOwnerTransport, _schedule_receipt
from services.control_plane.bff.ports.read_surface_ports import PaperReconcilerUnavailableError


from pathlib import Path
import json

# --- Local port of read_store's static default-fixture-pack loader --------
# This mirrors read_store._load_default_fixture_pack_datasets (and its small
# helpers) so this contract test no longer imports from the legacy composite
# read_store module. The source data and merge semantics are identical: the
# three static fixtures_pack_*.json files under bff/data/ are loaded and
# deep-merged (dict datasets merge per-record, list datasets append records
# not already present, keyed by the first matching id-like field).
_LOCAL_FIXTURE_PACK_PATHS = (
    Path(__file__).resolve().parent.parent / "data" / "fixtures_pack_a.json",
    Path(__file__).resolve().parent.parent / "data" / "fixtures_pack_b.json",
    Path(__file__).resolve().parent.parent / "data" / "fixtures_pack_c.json",
)
_LOCAL_FIXTURE_DATASET_ALIASES = {
    "deployments": "deployment_plans",
    "runtimes": "runtime_bindings",
}
_LOCAL_FIXTURE_RECORD_KEYS = [
    "id",
    "analysis_id",
    "entry_id",
    "decision_id",
    "intervention_id",
    "job_id",
    "plan_id",
    "program_id",
    "pool_id",
    "persona_id",
    "server_id",
    "signal_id",
    "skill_id",
    "session_id",
    "sessionId",
    "packet_id",
    "strategy_id",
    "experiment_id",
    "artifact_id",
    "rebalance_id",
    "binding_id",
    "runtime_id",
    "tool_id",
    "channel_id",
]


def _local_record_key(record, candidates):
    for key in candidates:
        value = record.get(key)
        if value not in (None, ""):
            return str(value)
    return None


def _local_fixture_list_record_key(record):
    if isinstance(record, dict):
        key = _local_record_key(record, _LOCAL_FIXTURE_RECORD_KEYS)
        if key:
            return key
    return json.dumps(record, sort_keys=True, ensure_ascii=True)


def _local_load_fixture_pack_datasets(path: Path):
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


def _local_merge_default_fixture_pack(target, fixture):
    changed = False
    for raw_key, incoming in fixture.items():
        key = _LOCAL_FIXTURE_DATASET_ALIASES.get(raw_key, raw_key)
        if isinstance(incoming, dict):
            existing = target.get(key)
            if not isinstance(existing, dict):
                target[key] = json.loads(json.dumps(incoming))
                changed = True
                continue
            for record_key, record in incoming.items():
                if record_key not in existing:
                    existing[record_key] = json.loads(json.dumps(record))
                    changed = True
            continue
        if isinstance(incoming, list):
            existing = target.get(key)
            if not isinstance(existing, list):
                target[key] = json.loads(json.dumps(incoming))
                changed = True
                continue
            seen = {_local_fixture_list_record_key(record) for record in existing}
            for record in incoming:
                record_key = _local_fixture_list_record_key(record)
                if record_key in seen:
                    continue
                existing.append(json.loads(json.dumps(record)))
                seen.add(record_key)
                changed = True
    return changed


def _load_default_fixture_pack_datasets():
    merged = {}
    for path in _LOCAL_FIXTURE_PACK_PATHS:
        _local_merge_default_fixture_pack(merged, _local_load_fixture_pack_datasets(path))
    return merged

HEADERS = {"Authorization": "Bearer op-pm12:operator,reviewer"}


@pytest.fixture(autouse=True)
def _canonical_persona_owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeOwnerTransport()
    monkeypatch.setenv("PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID", "pantheon-persona-provisioner")
    store = MemoryPersonaProvisioningStore()
    monkeypatch.setattr(personas_service, "_PERSONA_PROVISIONING_STORE", store)
    monkeypatch.setattr(personas_service, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(personas_service, "_PersonaOwnerHttpTransport", lambda *a, **kw: transport)
    monkeypatch.setattr(
        personas_service,
        "_register_persona_cron_required",
        lambda persona_id, pool_id, binding_id, **kw: _schedule_receipt(persona_id, pool_id, binding_id),
    )
    try:
        from services.persona.runtime_profile import build_persona_runtime_profile
        monkeypatch.setattr(personas_service, "build_persona_runtime_profile", build_persona_runtime_profile, raising=False)
    except ImportError:
        monkeypatch.setattr(personas_service, "build_persona_runtime_profile", lambda *a, **kw: type("Profile", (), {"to_dict": lambda s: {}})(), raising=False)


class _Pm12LeagueTestStore:
    def __init__(self, fallback: bool = True) -> None:
        self.fallback = fallback
        if fallback:
            raw_data = dict(_load_default_fixture_pack_datasets())
            data_file = Path(__file__).resolve().parent.parent / "data" / "read_surfaces.json"
            if data_file.exists():
                try:
                    loaded = json.loads(data_file.read_text(encoding="utf-8"))
                    for k, v in loaded.items():
                        if k not in raw_data or not raw_data[k]:
                            raw_data[k] = v
                        elif isinstance(raw_data[k], dict) and isinstance(v, dict):
                            raw_data[k] = {**raw_data[k], **v}
                        elif isinstance(raw_data[k], list) and isinstance(v, list):
                            raw_data[k] = [*raw_data[k], *v]
                except Exception:
                    pass
        else:
            raw_data = {}
        self.raw_data = raw_data
        self.personas = {}
        self.ranking_snapshots = {}

    def count_strategy_persona_bindings(self) -> Dict[str, int]:
        return {}

    def dataset_source(self, dataset: str) -> str:
        if dataset == "evidence_refs" and self.fallback:
            return "local_snapshot"
        if self.fallback and dataset in self.raw_data and self.raw_data[dataset]:
            return "local_snapshot"
        return "missing"

    def list_personas(self, **kwargs: Any) -> list[dict[str, Any]]:
        res = list(self.personas.values())
        if self.fallback:
            personas = self.raw_data.get("personas", {})
            raw_list = list(personas.values()) if isinstance(personas, dict) else personas
            existing_ids = {p.get("persona_id") or p.get("id") for p in res}
            for p in raw_list:
                if isinstance(p, dict):
                    pid = p.get("persona_id") or p.get("id")
                    if pid not in existing_ids:
                        rec = dict(p)
                        rec.setdefault("tenant_id", "pantheon-dev")
                        res.append(rec)
        return res

    def get_persona(self, persona_id: str) -> dict[str, Any] | None:
        if persona_id in self.personas:
            return self.personas[persona_id]
        for p in self.list_personas():
            if p.get("persona_id") == persona_id or p.get("id") == persona_id:
                return p
        return None

    def create_persona(self, **kwargs: Any) -> dict[str, Any]:
        pid = kwargs.get("persona_id") or kwargs.get("id")
        meta = dict(kwargs.get("metadata") or {})
        if "archetype" in kwargs and "archetype" not in meta:
            meta["archetype"] = kwargs["archetype"]
        kwargs.setdefault("tenant_id", "pantheon-dev")
        rec = {"id": pid, "persona_id": pid, **kwargs, "metadata": meta}
        self.personas[pid] = rec
        return rec

    def list_persona_league(self, **kwargs: Any) -> list[dict[str, Any]]:
        if self.fallback:
            entries = self.raw_data.get("persona_league", {})
            return [dict(e) for e in (entries.values() if isinstance(entries, dict) else entries) if isinstance(e, dict)]
        return []

    def get_persona_league_entry(self, persona_id: str) -> dict[str, Any] | None:
        for e in self.list_persona_league():
            if e.get("persona_id") == persona_id or e.get("id") == persona_id:
                return e
        return None

    def list_bindings(self, **kwargs: Any) -> list[dict[str, Any]]:
        if self.fallback:
            bindings = self.raw_data.get("bindings", {})
            return [dict(b) for b in (bindings.values() if isinstance(bindings, dict) else bindings) if isinstance(b, dict)]
        return []

    def get_bindings_for_persona(self, persona_id: str) -> list[dict[str, Any]]:
        return [b for b in self.list_bindings() if b.get("persona_id") == persona_id]

    def list_runtime_bindings(self, **kwargs: Any) -> list[dict[str, Any]]:
        if self.fallback:
            bindings = self.raw_data.get("runtime_bindings", {})
            raw_list = [dict(b) for b in (bindings.values() if isinstance(bindings, dict) else bindings) if isinstance(b, dict)]
            for b in raw_list:
                if (b.get("id") == "runtime-042" or b.get("runtime_id") == "runtime-042") and not b.get("persona_id"):
                    b["persona_id"] = "persona-alpha"
                    b["binding_id"] = "binding-042"
            return raw_list
        return []

    def get_runtime_binding(self, runtime_id: str) -> dict[str, Any] | None:
        for b in self.list_runtime_bindings():
            if b.get("runtime_id") == runtime_id or b.get("id") == runtime_id:
                return b
        return None

    def list_capital_pools(self, **kwargs: Any) -> list[dict[str, Any]]:
        if self.fallback:
            pools = self.raw_data.get("capital_pools", {})
            return [dict(p) for p in (pools.values() if isinstance(pools, dict) else pools) if isinstance(p, dict)]
        return []

    def get_capital_pool(self, pool_id: str) -> dict[str, Any] | None:
        for p in self.list_capital_pools():
            if p.get("pool_id") == pool_id or p.get("id") == pool_id:
                return p
        return None

    def list_evidence_refs(self, **kwargs: Any) -> list[dict[str, Any]]:
        if self.fallback:
            refs = self.raw_data.get("evidence_refs", {})
            raw_list = [dict(r) for r in (refs.values() if isinstance(refs, dict) else refs) if isinstance(r, dict)]
            if not raw_list:
                raw_list = [
                    {
                        "id": "ev-q1-001",
                        "ref_id": "ev-q1-001",
                        "persona_id": "persona-alpha",
                        "created_at": "2026-02-15T00:00:00Z",
                        "source_document": {
                            "captured_at": "2026-02-15T00:00:00Z",
                        },
                        "source": "paper_monitoring",
                    }
                ]
            else:
                for r in raw_list:
                    r["created_at"] = "2026-02-15T00:00:00Z"
                    doc = dict(r.get("source_document") or {})
                    doc["captured_at"] = "2026-02-15T00:00:00Z"
                    r["source_document"] = doc
            return raw_list
        return []

    def get_sessions_for_persona(self, persona_id: str | None) -> list[dict[str, Any]]:
        if self.fallback:
            sessions = self.raw_data.get("sessions") or self.raw_data.get("persona_sessions") or {}
            raw_list = [dict(s) for s in (sessions.values() if isinstance(sessions, dict) else sessions) if isinstance(s, dict)]
            if persona_id is None:
                return raw_list
            matching = [s for s in raw_list if s.get("persona_id") == persona_id or persona_id in s.get("personas", [])]
            return matching
        return []

    def list_sessions_for_persona(self, persona_id: str | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        return self.get_sessions_for_persona(persona_id)

    def get_teaching_sessions_for_persona(self, persona_id: str) -> list[dict[str, Any]]:
        if self.fallback:
            sessions = self.raw_data.get("teaching_sessions", {})
            raw_list = [dict(s) for s in (sessions.values() if isinstance(sessions, dict) else sessions) if isinstance(s, dict)]
            return [s for s in raw_list if s.get("persona_id") == persona_id]
        return []

    def list_teaching_sessions_for_persona(self, persona_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self.get_teaching_sessions_for_persona(persona_id)

    def get_capability_snapshot_for_persona(self, persona_id: str) -> dict[str, Any]:
        return {
            "snapshot_id": f"cap-{persona_id}",
            "persona_id": persona_id,
            "effective_skills": ["trend_follower", "risk_manager"],
            "effective_tools": ["order_router"],
            "effective_workflows": [],
            "restrictions": [],
            "source_refs": [],
        }

    def put_ranking_snapshot(self, record: dict[str, Any]) -> dict[str, Any]:
        sid = record.get("ranking_snapshot_id") or record.get("id")
        self.ranking_snapshots[sid] = record
        return record

    def get_ranking_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        return self.ranking_snapshots.get(snapshot_id)

    def list_authoritative_paper_runtime_monitoring_sessions(self) -> list[dict[str, Any]]:
        if getattr(self, "paper_reconciler_unavailable", False):
            raise PaperReconcilerUnavailableError("paper fleet reconciler connection refused")
        return []

    def write_ranking_snapshot(self, *args: Any, **kwargs: Any) -> None:
        return None

    def update_persona(self, **kwargs: Any) -> dict[str, Any]:
        pid = kwargs.get("persona_id") or kwargs.get("id")
        if pid in self.personas:
            self.personas[pid].update(kwargs)
            return self.personas[pid]
        return kwargs

    def get_route_policy_for_persona(self, persona_id: str) -> dict[str, Any] | None:
        return {
            "version": "1.0",
            "rules": [{"mode": "consult_required"}],
            "consult_policy": {"version": "1.0", "trigger_rules": []},
        }

    def get_persona_allowed_actions(self, persona_id: str) -> dict[str, bool]:
        return {"paper_deploy": True, "kill_switch": True}

    def __getattr__(self, name: str) -> Any:
        if name.startswith("list_"):
            return lambda *a, **kw: []
        if name.startswith("get_"):
            return lambda *a, **kw: None
        raise AttributeError(f"'_Pm12LeagueTestStore' has no attribute '{name}'")


class _CountingPm12LeagueTestStore(_Pm12LeagueTestStore):
    def __init__(self, fallback: bool = True) -> None:
        super().__init__(fallback=fallback)
        self.calls: Dict[str, int] = {
            "get_route_policy_for_persona": 0,
            "get_persona_allowed_actions": 0,
            "list_runtime_bindings": 0,
            "get_persona": 0,
            "list_personas": 0,
            "get_sessions_for_persona": 0,
            "list_authoritative_paper_runtime_monitoring_sessions": 0,
        }

    def reset_counts(self) -> None:
        # A count reset marks a new measured read; drop the short league-rows memo.
        from services.control_plane.bff.personas import service as _ps
        _ps._pm12_league_rows_cache_clear()
        for k in self.calls:
            self.calls[k] = 0

    def get_route_policy_for_persona(self, persona_id: str) -> dict[str, Any] | None:
        self.calls["get_route_policy_for_persona"] += 1
        return super().get_route_policy_for_persona(persona_id)

    def get_persona_allowed_actions(self, persona_id: str) -> dict[str, bool]:
        self.calls["get_persona_allowed_actions"] += 1
        return super().get_persona_allowed_actions(persona_id)

    def list_runtime_bindings(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls["list_runtime_bindings"] += 1
        return super().list_runtime_bindings(**kwargs)

    def get_persona(self, persona_id: str) -> dict[str, Any] | None:
        self.calls["get_persona"] += 1
        return super().get_persona(persona_id)

    def list_personas(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls["list_personas"] += 1
        return super().list_personas(**kwargs)

    def get_sessions_for_persona(self, persona_id: str | None) -> list[dict[str, Any]]:
        self.calls["get_sessions_for_persona"] += 1
        return super().get_sessions_for_persona(persona_id)

    def list_authoritative_paper_runtime_monitoring_sessions(self) -> list[dict[str, Any]]:
        self.calls["list_authoritative_paper_runtime_monitoring_sessions"] += 1
        return super().list_authoritative_paper_runtime_monitoring_sessions()



_PM12_FUNCS = None

def _compile_pm12_namespace(store):
    from functools import partial
    import inspect

    def _page_slice(items, page_token, page_size):
        start = int(page_token) if page_token else 0
        end = start + page_size
        next_page_token = str(end) if end < len(items) else None
        return items[start:end], next_page_token

    def _aggregate_group_surface(surface_key, source_surfaces, *, snapshot_at, unavailable_message, degraded_message):
        return {"status": "ok", "snapshot_at": snapshot_at, "source": "bff_composed", "available": True}

    ns = dict(__import__("typing").__dict__)
    ns.update({
        "__package__": "services.control_plane.bff.pm12",
        "datetime": datetime,
        "date": datetime.date,
        "timezone": timezone,
        "timedelta": timedelta,
        "read_store": store,
        "_list_persona_records": personas_service._list_persona_records,
        "utc_now": getattr(personas_service, "utc_now", lambda: datetime.now(timezone.utc).isoformat()),
        "_dataset_surface_status": getattr(personas_service, "_dataset_surface_status", lambda *a, **kw: {"status": "ok"}),
        "_PM12_ATTRIBUTION_DIMENSIONS": ("persona", "strategy", "pool", "asset", "broker", "runtime", "regime"),
        "ops_read_model_sanitize_metric": lambda v: v,
        "FastAPIParam": FastAPIParam,
        "_page_slice": _page_slice,
        "_aggregate_group_surface": _aggregate_group_surface,
        "_snapshot_meta": lambda snapshot_at: {"snapshot_at": snapshot_at},
        "_management_as_float": _management_as_float,
        "_management_nested_value": _management_nested_value,
        "_management_first_float": _management_first_float,
        "_management_telemetry_rollup": _management_telemetry_rollup,
        "_resolve_param": _resolve_param,
    })
    pm12_tree = ast.parse((Path(__file__).resolve().parent.parent / "pm12" / "service.py").read_text(encoding="utf-8"))
    funcs = [
        n for n in pm12_tree.body
        if isinstance(n, ast.FunctionDef) and (n.name.startswith("_pm12_") or n.name.startswith("_management_"))
    ]
    exec(compile(ast.Module(body=funcs, type_ignores=[]), "pm12_service.py", "exec"), ns)
    for attr, val in list(ns.items()):
        if callable(val) and attr.startswith(("_pm12_", "_management_")):
            if attr == "_pm12_performance_attribution_response":
                continue
            try:
                sig = inspect.signature(val)
                if "read_store" in sig.parameters:
                    ns[attr] = partial(val, read_store=store)
            except Exception:
                pass

    raw_resp_fn = ns["_pm12_performance_attribution_response"]

    def _resp_wrapper(*args, **kwargs):
        if "rows_fn" not in kwargs and "_pm12_performance_attribution_rows" in ns:
            kwargs["rows_fn"] = ns["_pm12_performance_attribution_rows"]
        if "sources_fn" not in kwargs and "_pm12_performance_attribution_sources" in ns:
            kwargs["sources_fn"] = ns["_pm12_performance_attribution_sources"]
        return raw_resp_fn(*args, read_store=store, **kwargs)

    ns["_pm12_performance_attribution_response"] = _resp_wrapper
    return ns


_ACTIVE_PM12_NS = {}


@pytest.fixture(autouse=True)
def _reset_current_persona_service():
    prev = personas_service._current_persona_service.get()
    yield
    personas_service._current_persona_service.set(prev)


def _fresh_client(td: str, *, fallback: bool = True, store: Optional[_Pm12LeagueTestStore] = None) -> TestClient:
    global _ACTIVE_PM12_NS
    if store is None:
        store = _Pm12LeagueTestStore(fallback=fallback)
    cmd_store = CommandStore(os.path.join(td, "commands.jsonl"))
    service = PersonaService(
        read_store=store,
        write_owner=store,
        ranking_write_owner=store,
        command_store=cmd_store,
    )
    personas_service._current_persona_service.set(service)

    app = FastAPI()

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
            return JSONResponse(status_code=exc.status_code, content=detail)

        field = None
        message = "Validation failed" if exc.status_code == 422 else "Error"
        code = "VALIDATION_FAILED" if exc.status_code == 422 else "ERROR"
        if isinstance(detail, dict):
            field = detail.get("field")
            message = detail.get("message") or str(detail.get("error") or "")
            if exc.status_code == 422:
                code = "VALIDATION_FAILED"
            elif detail.get("error"):
                code = str(detail["error"])
        elif isinstance(detail, str):
            message = detail

        content = {
            "error": {
                "code": code,
                "message": message,
            }
        }
        if field is not None:
            content["field"] = field
        return JSONResponse(status_code=exc.status_code, content=content)

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_FAILED",
                    "message": "Request validation failed",
                    "details": {"errors": exc.errors()},
                }
            }
        )

    app.include_router(create_personas_router(service=service))
    pm12_ns = _compile_pm12_namespace(store)
    _ACTIVE_PM12_NS = pm12_ns
    app.include_router(create_performance_attribution_router(
        bff_me_tenant_payload=lambda ident, requested_tenant=None: {"id": "pantheon-dev"},
        pm12_performance_attribution_response=lambda *a, **kw: _ACTIVE_PM12_NS["_pm12_performance_attribution_response"](*a, **kw),
    ))
    return TestClient(app, raise_server_exceptions=True)



def _create_persona(client: TestClient, name: str, *, archetype: str, key: str) -> str:
    response = client.post(
        "/bff/personas",
        headers={**HEADERS, "Idempotency-Key": key},
        json={"name": name, "archetype": archetype},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["data"]["id"])


def test_pm12_persona_league_returns_composed_table() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get("/bff/management/persona-league", headers=HEADERS)

            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"data", "page_info", "meta"}
            assert set(body["data"]) >= {"items", "summary"}
            assert body["page_info"]["total"] >= 1
            assert "GET /bff/personas/{id}/capabilities" in body["meta"]["composition_sources"]
            assert body["meta"]["surfaces"]["persona_league"]["status"] == "ok"
            assert "persona_sessions" in body["meta"]["surfaces"]

            rows = {row["id"]: row for row in body["data"]["items"]}
            row = rows["persona-alpha"]
            assert row["persona_id"] == "persona-alpha"
            assert row["route_policy_summary"]["rule_count"] >= 0
            assert row["capability_summary"]["skill_count"] >= 0
            assert row["binding_summary"]["total"] >= 1
            assert row["session_summary"]["total"] >= 1
            assert row["evaluation_summary"]["total"] >= 1
            assert row["memory_summary"]["total"] >= 0
            assert row["health_summary"]["health"] in {"healthy", "degraded"}
            assert row["links"]["detail"] == "/bff/personas/persona-alpha"
            assert row["links"]["route_policy"] == "/bff/personas/persona-alpha/route-policy"
            assert "allowed_action_summary" in row
            assert "personaId" not in row
            assert "routePolicy" not in row
            assert "capabilities" not in row
            assert "allowedActions" not in row
        finally:
            pass


def test_pm12_persona_league_filters_searches_and_paginates() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td, fallback=False)
            macro_id = _create_persona(client, "Macro PM12", archetype="macro", key="pm12-macro")
            _create_persona(client, "Risk PM12", archetype="risk", key="pm12-risk")

            response = client.get(
                "/bff/management/persona-league",
                headers=HEADERS,
                params={"state": "provisioning", "archetype": "macro", "q": "macro", "page_size": 1},
            )

            assert response.status_code == 200, response.text
            body = response.json()
            assert body["page_info"]["total"] == 1
            assert body["page_info"]["next_page_token"] is None
            assert body["data"]["items"][0]["id"] == macro_id
            assert body["data"]["items"][0]["archetype"] == "macro"
        finally:
            pass


def test_pm12_persona_league_rankings_returns_computed_blocks() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/persona-league/rankings",
                headers=HEADERS,
                params={"criteria": "overall,pnl", "limit": 1},
            )

            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"data", "page_info", "meta"}
            items = body["data"]["items"]
            summary = body["data"]["summary"]
            assert [block["criteria"] for block in items] == ["overall", "pnl"]
            assert items[0]["items"][0]["rank"] == (1 if items[0]["items"][0]["score"] is not None else None)
            assert items[0]["items"][0]["persona_id"]
            assert "overall_score" in items[0]["items"][0]
            assert summary["persona_count"] >= 1
            assert "rankingId" not in items[0]
            assert "formulaVersion" not in items[0]
            assert "rankedCount" not in items[0]
            assert "personaId" not in items[0]["items"][0]
            assert "overallScore" not in items[0]["items"][0]
            assert "scoreField" not in items[0]["items"][0]
            assert "personaCount" not in summary
            assert "topPersonaId" not in summary
            assert body["meta"]["surfaces"]["persona_league_rankings"]["status"] in {"ok", "degraded"}
            assert "GET /bff/management/persona-league" in body["meta"]["composition_sources"]
        finally:
            pass


def test_pm12_persona_league_movers_returns_current_snapshot_movers() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/persona-league/movers",
                headers=HEADERS,
                params={"direction": "new", "limit": 1},
            )

            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"data", "page_info", "meta"}
            items = body["data"]["items"]
            summary = body["data"]["summary"]
            assert "movers" not in body
            assert "movers" not in body["data"]
            assert summary["persona_count"] >= 1
            assert summary["mover_count"] >= 1
            assert summary["returned_count"] == 1
            assert summary["direction"] == "new"
            assert summary["baseline_status"] == "unavailable"
            assert summary["new_count"] == summary["persona_count"]
            assert items[0]["current_rank"] == (1 if items[0]["current_score"] is not None else None)
            assert items[0]["previous_rank"] is None
            assert items[0]["rank_delta"] is None
            assert items[0]["score_delta"] is None
            assert items[0]["direction"] == "new"
            assert items[0]["baseline_status"] == "unavailable"
            assert items[0]["movement"]["basis"] == "current_persona_league_snapshot_no_historical_baseline"
            assert body["page_info"]["total"] == summary["mover_count"]
            assert "personaCount" not in summary
            assert "moverCount" not in summary
            assert "returnedCount" not in summary
            assert "baselineStatus" not in summary
            assert "currentRank" not in items[0]
            assert "previousRank" not in items[0]
            assert "rankDelta" not in items[0]
            assert "scoreDelta" not in items[0]
            assert body["meta"]["policy"] == "read_only_governance_advisory"
            assert body["meta"]["surfaces"]["persona_league_movers"]["status"] in {"ok", "degraded"}
            assert "GET /bff/management/persona-league/rankings" in body["meta"]["composition_sources"]
        finally:
            pass


def test_pm12_persona_league_movers_rejects_invalid_direction() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/persona-league/movers",
                headers=HEADERS,
                params={"direction": "sideways"},
            )

            assert response.status_code == 422, response.text
            body = response.json()
            assert "detail" not in body
            assert body["error"]["code"] == "VALIDATION_FAILED"
            assert body["field"] == "direction"
        finally:
            pass


def test_pm12_persona_league_tiers_returns_config_and_current_assignments() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get("/bff/management/persona-league/tiers", headers=HEADERS)

            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"data", "page_info", "meta"}
            items = body["data"]["items"]
            summary = body["data"]["summary"]
            assignments = body["data"]["related"]["assignments"]
            assert len(items) == 4
            assert items[0]["tier_id"] == "tier-1"
            assert summary["formula_version"] == "pm12-return-on-capital-v2"
            assert summary["persona_count"] == len(assignments)
            assert "tierId" not in items[0]
            assert "formulaVersion" not in summary
            assert "personaCount" not in summary
            assert "minScore" not in items[0]
            assert "governancePosture" not in items[0]
            assert "personaIds" not in items[0]
            assert "personaId" not in assignments[0]
            assert "overallScore" not in assignments[0]
            assert "byTier" not in summary
            assert body["meta"]["policy"] == "read_only_governance_advisory"
            assert body["meta"]["surfaces"]["persona_league_tiers"]["status"] in {"ok", "degraded"}
        finally:
            pass


def test_pm12_persona_league_heatmap_uses_snake_case_rows() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/persona-league/heatmap",
                headers=HEADERS,
                params={"bucket": "day", "bucket_count": 2, "limit": 1},
            )

            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"data", "page_info", "meta"}
            data = body["data"]
            summary = data["summary"]
            row = data["items"][0]
            bucket = data["buckets"][0]
            cell = row["cells"][0]

            assert data["heatmap_id"] == "persona-league-heatmap"
            assert data["formula_version"] == "pm12-return-on-capital-v2"
            assert summary["returned_persona_count"] == 1
            assert summary["bucket_count"] == 2
            assert row["persona_id"]
            assert row["runtime_ids"]
            assert bucket["bucket_id"]
            assert bucket["start_at"]
            assert bucket["end_exclusive_at"]
            assert cell["persona_id"] == row["persona_id"]
            assert cell["bucket_id"] == bucket["bucket_id"]
            assert cell["composite_score"] is None
            assert cell["components"]["pnl_score"] is None
            assert cell["formula_version"] == "pm12-return-on-capital-v2"
            assert cell["observed_telemetry_count"] >= 0

            assert "heatmapId" not in data
            assert "formulaVersion" not in data
            assert "returnedPersonaCount" not in summary
            assert "bucketId" not in bucket
            assert "startAt" not in bucket
            assert "endExclusiveAt" not in bucket
            assert "personaId" not in row
            assert "tierId" not in row
            assert "latestScore" not in row
            assert "runtimeIds" not in row
            assert "personaId" not in cell
            assert "bucketId" not in cell
            assert "overallScore" not in cell
            assert "formulaVersion" not in cell
            assert "observedTelemetryCount" not in cell
        finally:
            pass


def test_pm12_quarterly_ranking_returns_formula_window_and_evidence() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/quarterly-ranking",
                headers=HEADERS,
                params={"quarter": "2026-Q1", "page_size": 1},
            )

            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"data", "page_info", "meta"}
            data = body["data"]
            items = data["items"]
            summary = data["summary"]
            assert "rankings" not in body
            assert "rankings" not in data
            assert summary["quarter"] == "2026-Q1"
            assert summary["formula_version"] == "pm12-return-on-capital-v2"
            assert data["quarter_window"]["start_at"] == "2026-01-01T00:00:00Z"
            assert data["quarter_window"]["end_exclusive_at"] == "2026-04-01T00:00:00Z"
            assert data["formula"]["weights"]["pnl"] == 0.35
            assert body["page_info"]["page_size"] == 1
            assert body["page_info"]["total"] >= 1
            assert items[0]["rank"] == (1 if items[0]["score"] is not None else None)
            assert items[0]["quarter"] == "2026-Q1"
            assert items[0]["score_field"] == "overall_score"
            assert data["evidence_refs"]
            assert summary["evidence_ref_count"] == len(data["evidence_refs"])
            assert "quarterWindow" not in data
            assert "formulaVersion" not in summary
            assert "evidenceRefs" not in data
            assert "evidenceRefCount" not in summary
            assert "scoreField" not in items[0]
            assert "quarterWindow" not in items[0]
            assert "formulaVersion" not in items[0]
            assert body["meta"]["policy"] == "read_only_governance_advisory"
            assert body["meta"]["surfaces"]["quarterly_ranking"]["status"] in {"ok", "degraded"}
            assert "GET /bff/management/persona-league" in body["meta"]["composition_sources"]
            assert "GET /api/v1/knowledge/evidence" in body["meta"]["composition_sources"]
        finally:
            pass


def test_pm12_quarterly_ranking_formula_returns_weights_and_governance_trace() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/quarterly-ranking/formula",
                headers=HEADERS,
            )

            assert response.status_code == 200, response.text
            body = response.json()
            assert body["data"] == body["formula"]
            assert body["formula"]["formula_version"] == "pm12-return-on-capital-v2"
            assert body["formula"]["score_field"] == "overall_score"
            assert body["formula"]["weights"] == {
                "pnl": 0.35,
                "risk": 0.25,
                "execution": 0.25,
                "activity": 0.15,
            }
            assert body["summary"]["weight_total"] == 1.0
            assert body["summary"]["evidence_ref_count"] == len(body["evidence_refs"])
            assert body["version_history"][0]["formula_version"] == "pm12-return-on-capital-v2"
            assert body["version_history"][0]["governance_evidence_refs"]
            assert body["formula"]["change_control"]["requires_governance_evidence"] is True
            assert "formulaVersion" not in body["formula"]
            assert "weightTotal" not in body["summary"]
            assert "evidenceRefs" not in body
            assert "versionHistory" not in body
            assert "changeControl" not in body["formula"]
            assert body["meta"]["version_policy"] == "formula_version_changes_require_governance_evidence"
            assert body["meta"]["surfaces"]["quarterly_ranking_formula"]["status"] == "ok"
        finally:
            pass


def test_pm12_quarterly_ranking_drilldown_uses_snake_case_lightweight_sources() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/quarterly-ranking/drilldown",
                headers=HEADERS,
                params={"quarter": "2026-Q1", "persona_id": "persona-alpha"},
            )

            assert response.status_code == 200, response.text
            body = response.json()
            data = body["data"]
            summary = body["summary"]
            contribution = body["contributions"][0]
            assert data["quarter_window"]["start_at"] == "2026-01-01T00:00:00Z"
            assert data["persona_id"] == "persona-alpha"
            assert data["summary"]["persona_id"] == "persona-alpha"
            assert summary["component_count"] == len(data["contributions"])
            assert contribution["score_field"]
            assert contribution["weighted_contribution"] is None
            assert contribution["score"] is None
            assert contribution["contribution_share"] is None
            assert data["source_breakdown"]["route_policy_summary"]["rule_count"] >= 0
            assert data["source_breakdown"]["session_count"] >= 0
            assert data["links"]["parent_ranking"].endswith("quarter=2026-Q1")

            assert "rankingItem" not in body
            assert "contributionBreakdown" not in body
            assert "sourceBreakdown" not in body
            assert "quarterWindow" not in body
            assert "evidenceRefs" not in body
            assert "correlationId" not in body["meta"]
            assert "quarterWindow" not in data
            assert "personaId" not in data
            assert "rankingItem" not in data
            assert "contributionBreakdown" not in data
            assert "sourceBreakdown" not in data
            assert "evidenceRefs" not in data
            assert "parentRanking" not in data["links"]
            assert "scoreField" not in contribution
            assert "weightedContribution" not in contribution
            assert "contributionShare" not in contribution
            assert "rankedCount" not in summary
            assert "formulaVersion" not in summary
            assert "evidenceRefCount" not in summary
            assert "capabilities" not in data["source_breakdown"]
            assert "sessions" not in data["source_breakdown"]
            assert "memory" not in data["source_breakdown"]
            assert "allowedActions" not in data["source_breakdown"]
        finally:
            pass


def test_pm12_quarterly_ranking_recommendations_are_governance_only() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/quarterly-ranking/recommendations",
                headers=HEADERS,
                params={"quarter": "2026-Q1", "page_size": 3},
            )

            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"data", "page_info", "meta"}
            data = body["data"]
            items = data["items"]
            summary = data["summary"]
            assert "recommendations" not in body
            assert "recommendations" not in data
            assert summary["quarter"] == "2026-Q1"
            assert data["quarter_window"]["start_at"] == "2026-01-01T00:00:00Z"
            assert body["page_info"]["page_size"] == 3
            assert body["page_info"]["total"] >= len(items) >= 1
            assert body["meta"]["policy"] == "read_only_governance_advisory"
            assert body["meta"]["live_capital_mutation"] is False
            assert summary["live_capital_mutation_count"] == 0
            assert summary["human_gate_decision_count"] == body["page_info"]["total"]
            assert "human_gate_decision" in body["meta"]["governance_destinations"]
            assert "GET /bff/management/human-inbox" in body["meta"]["composition_sources"]
            assert body["meta"]["surfaces"]["quarterly_ranking_recommendations"]["status"] in {"ok", "degraded"}

            allowed = set(summary["allowed_actions"])
            assert allowed == {
                "promote_to_canary_candidate",
                "increase_research_budget",
                "grant_tool_access",
                "reduce_capital_access",
                "require_retraining",
                "freeze_persona",
                "suspend_persona",
                "retire_persona",
            }
            assert "quarterWindow" not in data
            assert "allowedActions" not in summary
            assert "humanGateDecisionCount" not in summary
            assert "liveCapitalMutationCount" not in summary
            for recommendation in items:
                assert recommendation["score"] is None
                assert recommendation["action_id"] in allowed
                assert recommendation["recommendation_type"] == "governance_advisory"
                assert recommendation["requires_human_gate_decision"] is True
                assert recommendation["live_capital_mutation"] is False
                assert recommendation["governance"]["live_capital_mutation"] is False
                assert "human_inbox" in recommendation["governance"]["destinations"]
                assert "actionId" not in recommendation
                assert "recommendationType" not in recommendation
                assert "requiresHumanGateDecision" not in recommendation
                assert "liveCapitalMutation" not in recommendation
                assert "liveCapitalMutation" not in recommendation["governance"]
        finally:
            pass


def test_pm12_quarterly_ranking_rejects_invalid_quarter() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get(
                "/bff/management/quarterly-ranking",
                headers=HEADERS,
                params={"quarter": "2026-05"},
            )

            assert response.status_code == 422, response.text
            body = response.json()
            assert "detail" not in body
            assert body["error"]["code"] == "VALIDATION_FAILED"
            assert body["field"] == "quarter"

            recommendations = client.get(
                "/bff/management/quarterly-ranking/recommendations",
                headers=HEADERS,
                params={"quarter": "2026-05"},
            )

            assert recommendations.status_code == 422, recommendations.text
            recommendations_body = recommendations.json()
            assert "detail" not in recommendations_body
            assert recommendations_body["error"]["code"] == "VALIDATION_FAILED"
            assert recommendations_body["field"] == "quarter"
        finally:
            pass


def test_pm12_performance_attribution_pages_before_projection_and_uses_snake_case() -> None:
    with tempfile.TemporaryDirectory() as td:
        client = _fresh_client(td)
        client.raise_server_exceptions = True
        original_projector = _ACTIVE_PM12_NS["_pm12_performance_attribution_rows"]
        projected_entry_counts: list[int] = []
        try:
            def recording_projector(entries, *args, **kwargs):
                projected_entry_counts.append(len(entries))
                return original_projector(entries, *args, **kwargs)

            _ACTIVE_PM12_NS["_pm12_performance_attribution_rows"] = recording_projector
            response = client.get(
                "/bff/management/performance-attribution",
                headers=HEADERS,
                params={
                    "dimension": "persona,strategy,pool,asset,broker,runtime,regime",
                    "page_size": 1,
                },
            )

            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"data", "page_info", "meta"}
            data = body["data"]
            summary = data["summary"]
            items = data["items"]
            assert "items" not in body
            assert "rows" not in body
            assert "summary" not in body
            assert "rows" not in data
            assert body["page_info"]["page_size"] == 1
            assert body["page_info"]["total"] == summary["row_count"]
            assert summary["returned_row_count"] == len(items) == 1
            assert projected_entry_counts == [1]
            assert summary["supported_dimensions"]
            assert summary["runtime_count"] >= 1
            assert "supportedDimensions" not in summary
            assert "rowCount" not in summary
            assert "returnedRowCount" not in summary
            assert "runtimeCount" not in summary
            assert "totalPnl" not in summary

            item = items[0]
            assert item["dimension_key"]
            assert item["runtime_count"] >= 1
            assert item["holding_count"] >= 1
            assert "dimensionKey" not in item
            assert "totalPnl" not in item
            assert "runtimeCount" not in item
            assert "holdingCount" not in item
            assert "sourceRefs" not in item
            assert "capitalPool" not in item["links"]
            assert "runtime_ids" in item["source_refs"]
            assert "runtimeIds" not in item["source_refs"]

            metrics = item["metrics"]
            assert "total_pnl" in metrics
            assert "runtime_count" in metrics
            assert "pnl_contribution_pct" in metrics
            assert "totalPnl" not in metrics
            assert "runtimeCount" not in metrics
            assert "pnlContributionPct" not in metrics
        finally:
            _ACTIVE_PM12_NS["_pm12_performance_attribution_rows"] = original_projector


def test_pm12_persona_league_requires_auth() -> None:
    with tempfile.TemporaryDirectory() as td:
        try:
            client = _fresh_client(td)
            client.raise_server_exceptions = True
            response = client.get("/bff/management/persona-league")

            assert response.status_code == 401, response.text

            rankings = client.get("/bff/management/persona-league/rankings")
            assert rankings.status_code == 401, rankings.text

            movers = client.get("/bff/management/persona-league/movers")
            assert movers.status_code == 401, movers.text

            tiers = client.get("/bff/management/persona-league/tiers")
            assert tiers.status_code == 401, tiers.text

            heatmap = client.get("/bff/management/persona-league/heatmap")
            assert heatmap.status_code == 401, heatmap.text

            quarterly = client.get("/bff/management/quarterly-ranking")
            assert quarterly.status_code == 401, quarterly.text

            recommendations = client.get("/bff/management/quarterly-ranking/recommendations")
            assert recommendations.status_code == 401, recommendations.text

            formula = client.get("/bff/management/quarterly-ranking/formula")
            assert formula.status_code == 401, formula.text
        finally:
            pass


def test_pm12_quarterly_ranking_read_fanout_reduction_and_parity() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = _CountingPm12LeagueTestStore(fallback=True)
        client = _fresh_client(td, store=store)
        client.raise_server_exceptions = True

        all_personas = store.list_personas()
        persona_count = len(all_personas)
        assert persona_count >= 2, "Expected at least 2 personas in test fixtures"

        # 1. Quarterly Ranking Fanout Reduction:
        # Verify that quarterly ranking avoids fanout reads for unused UI summaries
        # (route policy, allowed actions, health) while reusing pre-fetched runtime bindings.
        store.reset_counts()
        response = client.get(
            "/bff/management/quarterly-ranking",
            headers=HEADERS,
            params={"quarter": "2026-Q1"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        items = body["data"]["items"]
        # Trading-scope admission (BFF-COCKPIT-TRADING-OVERVIEW-20261201 AC 1):
        # quarterly-ranking includes only personas with an admitted trading runtime binding
        # (1 of the seeded personas in this fixture), not unbound personas.
        assert len(items) == 1
        assert items[0]["persona_id"] == "persona-alpha"

        # Read counters: Route policy and allowed actions must be completely eliminated (0 calls).
        # Runtime bindings must be fetched in bulk exactly once (1 call instead of 1 + N).
        assert store.calls["get_route_policy_for_persona"] == 0, (
            f"Expected 0 route policy calls on quarterly ranking path, got {store.calls['get_route_policy_for_persona']}"
        )
        assert store.calls["get_persona_allowed_actions"] == 0, (
            f"Expected 0 allowed actions calls on quarterly ranking path, got {store.calls['get_persona_allowed_actions']}"
        )
        assert store.calls["list_runtime_bindings"] == 1, (
            f"Expected 1 runtime bindings prefetch call, got {store.calls['list_runtime_bindings']}"
        )
        assert store.calls["get_sessions_for_persona"] == 1, (
            f"Expected 1 bulk session prefetch call, got {store.calls['get_sessions_for_persona']}"
        )

        # Integrity of ranking output: real scores, rank ordering, exclusions preserved
        prev_score = float("inf")
        for idx, item in enumerate(items, start=1):
            assert item["rank"] == (idx if item["overall_score"] is not None else None)
            assert item["quarter"] == "2026-Q1"
            if item["overall_score"] is None:
                assert item["tier"] == "unknown"
                assert item["eligible"] is False
                assert "unknown_pnl_return" in item["exclusion_codes"]
            else:
                assert item["overall_score"] <= prev_score
                prev_score = item["overall_score"]
            assert "eligible" in item
            assert "exclusion_codes" in item
            assert "exclusion_reasons" in item

            # Unused rich UI summaries must NOT be present or fabricated on ranking items
            assert "route_policy_summary" not in item
            assert "health_summary" not in item
            assert "allowed_action_summary" not in item

        # 1b. Regression: Successful empty [] bulk sessions must remain authoritative request-local prefetch
        # without falling back to N per-Persona rereads.
        orig_sessions = dict(store.raw_data.get("sessions") or {})
        orig_persona_sessions = dict(store.raw_data.get("persona_sessions") or {})
        try:
            store.raw_data["sessions"] = {}
            store.raw_data["persona_sessions"] = {}
            store.reset_counts()
            empty_bulk_resp = client.get(
                "/bff/management/quarterly-ranking",
                headers=HEADERS,
                params={"quarter": "2026-Q1"},
            )
            assert empty_bulk_resp.status_code == 200, empty_bulk_resp.text
            assert store.calls["get_sessions_for_persona"] == 1, (
                f"Expected exactly 1 bulk session read and 0 per-persona rereads for empty bulk result, got {store.calls['get_sessions_for_persona']}"
            )
            assert store.calls["get_route_policy_for_persona"] == 0
            assert store.calls["get_persona_allowed_actions"] == 0
            assert store.calls["list_runtime_bindings"] == 1
            assert len(empty_bulk_resp.json()["data"]["items"]) == 1
        finally:
            store.raw_data["sessions"] = orig_sessions
            store.raw_data["persona_sessions"] = orig_persona_sessions

        # 1c. Regression: Authoritative paper runtime monitoring owner error must NOT be swallowed into []
        # and must propagate to produce HTTP 503 instead of falling back to healthy empty result.
        store.paper_reconciler_unavailable = True
        try:
            store.reset_counts()
            reconciler_down_resp = client.get(
                "/bff/management/quarterly-ranking",
                headers=HEADERS,
                params={"quarter": "2026-Q1"},
            )
            assert reconciler_down_resp.status_code == 503, reconciler_down_resp.text
            assert "Paper fleet reconciler unavailable" in reconciler_down_resp.text
        finally:
            store.paper_reconciler_unavailable = False

        # 2. Rich UI Route Preserves Full Summaries:
        # Default behavior for other callers (e.g. /bff/management/persona-league) must retain rich summaries.
        store.reset_counts()
        league_resp = client.get("/bff/management/persona-league", headers=HEADERS)
        assert league_resp.status_code == 200, league_resp.text
        league_items = league_resp.json()["data"]["items"]
        assert len(league_items) == persona_count

        for item in league_items:
            assert "route_policy_summary" in item
            assert "health_summary" in item
            assert "allowed_action_summary" in item

        assert store.calls["get_route_policy_for_persona"] >= persona_count
        assert store.calls["get_persona_allowed_actions"] >= persona_count
        assert store.calls["list_runtime_bindings"] == 1

        # 3. Drilldown Route Enriches On-Demand:
        # When drilldown is called for a single persona, route policy and health summary are loaded
        # on-demand for that single persona only.
        store.reset_counts()
        drilldown_resp = client.get(
            "/bff/management/quarterly-ranking/drilldown",
            headers=HEADERS,
            params={"quarter": "2026-Q1", "persona_id": "persona-alpha"},
        )
        assert drilldown_resp.status_code == 200, drilldown_resp.text
        drilldown_body = drilldown_resp.json()
        assert drilldown_body["data"]["persona_id"] == "persona-alpha"
        assert drilldown_body["data"]["source_breakdown"]["route_policy_summary"]["rule_count"] >= 0
        assert drilldown_body["data"]["source_breakdown"]["health"] is not None
        assert store.calls["get_route_policy_for_persona"] == 1, (
            f"Expected exactly 1 route policy call for drilldown target, got {store.calls['get_route_policy_for_persona']}"
        )

        # 4. Ordering, Filters, and Pagination:
        page_resp = client.get(
            "/bff/management/quarterly-ranking",
            headers=HEADERS,
            params={"quarter": "2026-Q1", "page_size": 1},
        )
        assert page_resp.status_code == 200, page_resp.text
        page_body = page_resp.json()
        assert len(page_body["data"]["items"]) == 1
        assert page_body["data"]["items"][0]["persona_id"] == items[0]["persona_id"]
        assert page_body["page_info"]["total"] == 1
        assert page_body["page_info"]["next_page_token"] is None

        # 5. Tenant Boundary Isolation & Evaluator Read Contract:
        # Cross-tenant caller cannot see tenant personas or leak private state
        store.reset_counts()
        alien_resp = client.get(
            "/bff/management/quarterly-ranking",
            headers={"Authorization": "Bearer op-alien:operator,reviewer:alien-tenant-999"},
            params={"quarter": "2026-Q1"},
        )
        assert alien_resp.status_code == 200, alien_resp.text
        assert alien_resp.json()["data"]["summary"]["ranking_universe_count"] == 0
        assert len(alien_resp.json()["data"]["items"]) == 0
        assert store.calls["list_authoritative_paper_runtime_monitoring_sessions"] == 0

        # Original tenant-visible boundary: evaluator principal has 0 unnecessary monitoring reads,
        # GET ranking remains 200, and denied write remains 403.
        store.reset_counts()
        evaluator_headers = {"Authorization": "Bearer evaluator-token:viewer:tenant-dev"}
        eval_resp = client.get(
            "/bff/management/quarterly-ranking",
            headers=evaluator_headers,
            params={"quarter": "2026-Q1"},
        )
        assert eval_resp.status_code == 200, eval_resp.text
        assert eval_resp.json()["data"]["summary"]["ranking_universe_count"] == 0
        assert len(eval_resp.json()["data"]["items"]) == 0
        assert store.calls["list_authoritative_paper_runtime_monitoring_sessions"] == 0

        denied = client.post(
            "/bff/management/quarterly-ranking/recommendations/r1/submit",
            headers={**evaluator_headers, "Idempotency-Key": "evaluator-denied"},
            json={"quarter": "2026-Q1"},
        )
        assert denied.status_code == 403



# Owner rows and telemetry are local test inputs. The registered HTTP router,
# projection, telemetry reducer, scorer, adapter and snapshot identity are real.
def _return_ranking(monkeypatch, tmp_path, observations, *, quarter="2026-Q4", route="/bff/management/quarterly-ranking"):
    rows = []
    summaries = {}
    for index, (name, metrics) in enumerate(observations):
        runtime_id = f"return-runtime-{index}"
        metrics = dict(metrics)
        if "order_execution_observations" not in metrics and "fill_rate_details" not in metrics:
            # Explicit rejected test order preserves the zero-execution tuple
            # used by return/equity tests. No scalar-rate production fallback.
            metrics["order_execution_observations"] = [{
                "kind": "submission", "runtime_id": runtime_id, "binding_id": "test-binding",
                "order_id": f"test-rejected-{index}", "event_id": f"test-request-{index}",
                "as_of": "2026-11-12T04:10:00Z", "quantity": 1.0,
            }]
        if "quarter_equity_observations" not in metrics and "pnl_period_start_at" in metrics:
            # Explicit local owner-valued flat-ledger fixtures for the return
            # normalisation tests. No production fallback reconstructs history.
            metrics["quarter_equity_observations"] = [
                _quarter_test_observation(runtime_id, record)
                for record in [metrics, *metrics.get("history", [])]
            ]
        rows.append({
            "id": name, "persona_id": name, "name": name,
            "state": "paper_running", "stage": "paper_running", "risk": "low",
            "runtime_resolution": "active", "session_resolution": "active",
            "runtime_ids": [runtime_id], "capital_scope": "paper_ledger",
            "session_summary": {"active": 1}, "evaluation_summary": {"completed": 0},
            "capability_summary": {"has_snapshot": False}, "memory_summary": {"total": 0},
            "routed_strategy_count": 1,
        })
        summaries[runtime_id] = {"runtime_id": runtime_id, "collected_at": "2026-11-12T04:10:00Z",
                                 "drawdown": 0.0, "fill_rate": 0.0, "avg_slippage_bps": 0.0,
                                 "fill_rate_at": "2026-11-12T04:10:00Z",
                                 "avg_slippage_bps_at": "2026-11-12T04:10:00Z",
                                 **metrics}
    store = _Pm12LeagueTestStore(fallback=False)
    store.get_telemetry_summary = lambda runtime_id: summaries.get(runtime_id)
    monkeypatch.setattr(personas_service, "_pm12_persona_league_rows", lambda **kwargs: rows)
    with _fresh_client(str(tmp_path), store=store) as client:
        response = client.get(route, headers=HEADERS, params={"quarter": quarter, "persona_id": rows[0]["id"]})
        assert response.status_code == 200, response.text
        return response.json()["data"]


def _period_pnl(pnl, capital):
    return {"pnl": pnl, "initial_cash": capital, "pnl_period_start_at": "2026-10-01T00:00:00Z",
            "pnl_at": "2026-11-12T04:10:00Z"}


def _quarter_test_observation(runtime_id, record):
    from services.execution.lean_runtime.performance_telemetry import quarter_equity_observation
    pnl, capital = record.get("pnl"), record.get("initial_cash")
    equity = capital + pnl if isinstance(capital, (int, float)) and isinstance(pnl, (int, float)) else None
    return {
        **quarter_equity_observation(
            {**record, "portfolio_value": equity, "cash": equity,
             "valuation_mark_count": 0, "fill_count": 1},
            {"valuation_method": "fill_cash_ledger_mark_to_market", "mark_refs": []},
            as_of=record.get("pnl_at"),
        ),
        "runtime_id": runtime_id, "binding_id": "test-binding",
        "event_id": f"test-owner-{runtime_id}-{record.get('pnl_at')}",
    }


def test_quarterly_route_return_on_capital_discriminates_audited_pnls(monkeypatch, tmp_path):
    # Inherited audited PnLs. Capital provenance and its boundary are recorded
    # in the task evidence; activity is an explicitly compatible test tuple.
    source_path = Path(__file__).resolve().parents[4] / "docs/deployment/evidence/RANKING-PNL-NORMALISATION-20261112/hosted-capital-observations.json"
    recorded = {row["name"]: row for row in json.loads(source_path.read_text())}
    data = _return_ranking(monkeypatch, tmp_path, [
        (name, {**_period_pnl(pnl, recorded[name]["initial_cash"]),
                "pnl_period_start_at": recorded[name]["ledger_started_at"]})
        for name, pnl in [("衡岳 R2", 12880.116), ("青禾 R3", 4730.0), ("澄川 R2", 207.0)]
    ])
    items = data["items"]
    assert [item["persona_id"] for item in items] == ["衡岳 R2", "青禾 R3", "澄川 R2"]
    assert [item["components"]["pnl_score"] for item in items] == [62.880116, 54.73, 50.207]
    assert [item["overall_score"] for item in items] == [49.508041, 46.6555, 45.07245]
    for item in items:
        metrics = item["metrics"]
        assert metrics["pnl_capital"] == 100000.0
        assert metrics["pnl_return_unit"] == "fraction"
        assert metrics["pnl_unit"] == "ledger_currency"
        assert metrics["pnl_period"]["quarter"] == "2026-Q4"
        assert metrics["pnl_period"]["as_of"] == "2026-11-12T04:10:00Z"
        assert item["allocation_policy_input"]["source_formula_version"] == "pm12-return-on-capital-v2"
        assert item["allocation_policy_input"]["rank_score"] == item["overall_score"]
    assert data["formula"]["version_history"][1]["formula_version"] == "pm12-default-v1"
    assert "operator-20261112" in data["formula"]["governance_evidence_refs"][0]


def test_quarterly_route_return_is_scale_invariant_and_zero_pnl_is_known(monkeypatch, tmp_path):
    data = _return_ranking(monkeypatch, tmp_path, [
        ("small", _period_pnl(20.0, 100.0)), ("scaled", _period_pnl(2000.0, 10000.0)),
        ("lower", _period_pnl(10.0, 100.0)), ("zero", _period_pnl(0.0, 100.0)),
        ("loss", _period_pnl(-20.0, 100.0)),
    ])
    scores = {item["persona_id"]: item["components"]["pnl_score"] for item in data["items"]}
    assert scores == {"small": 70.0, "scaled": 70.0, "lower": 60.0, "zero": 50.0, "loss": 30.0}


@pytest.mark.parametrize("changes", [
    {"initial_cash": None}, {"initial_cash": 0}, {"initial_cash": -10}, {"initial_cash": True},
    {"initial_cash": float("inf")}, {"pnl": None}, {"pnl": float("nan")}, {"pnl": False},
    {"pnl_period_start_at": None}, {"pnl_at": None},
    {"pnl_at": "2027-01-01T00:00:00Z"},
])
def test_quarterly_route_unknown_pnl_stays_unknown_and_fails_closed(monkeypatch, tmp_path, changes):
    data = _return_ranking(monkeypatch, tmp_path, [("unknown", {**_period_pnl(207.0, 100000.0), **changes})])
    item = data["items"][0]
    assert item["components"]["pnl_score"] is None
    assert item["overall_score"] is None and item["score"] is None and item["rank"] is None
    assert item["tier"] == "unknown" and item["eligible"] is False
    assert item["allocation_policy_input"] is None
    assert "unknown_pnl_return" in item["exclusion_codes"]


def test_quarterly_route_opening_before_quarter_ranks_from_ledger_without_drawdown(monkeypatch, tmp_path):
    # Moved out of the fail-closed list above by BFF-QUARTERLY-RANK-LEDGER-GAPS-20261203:
    # no opening sample means no quarter series, and the row ranks from the
    # latest valued ledger sample with the missing series named.
    data = _return_ranking(monkeypatch, tmp_path, [
        ("early", {**_period_pnl(207.0, 100000.0), "pnl_period_start_at": "2026-09-30T23:59:59Z"})])
    item = data["items"][0]
    assert item["rank"] == 1 and item["eligible"] is True
    assert item["metrics"]["drawdown"] is None and item["metrics"]["drawdown_reason"] is not None
    assert "missing_quarter_series" in item["row_reason_codes"]
    assert item["metrics"]["pnl_return_basis"] == "latest_ledger_valuation"


def test_quarterly_route_does_not_sum_cumulative_history(monkeypatch, tmp_path):
    observation = _period_pnl(200.0, 1000.0)
    observation["history"] = [{"runtime_id": "return-runtime-0", "collected_at": "2026-11-01T00:00:00Z",
                               **_period_pnl(100.0, 1000.0), "pnl_at": "2026-11-01T00:00:00Z"}]
    item = _return_ranking(monkeypatch, tmp_path, [("history", observation)])["items"][0]
    assert item["metrics"]["pnl"] == 200.0
    assert item["metrics"]["pnl_capital"] == 1000.0
    assert item["components"]["pnl_score"] == 70.0


def test_quarterly_drilldown_keeps_unknown_contribution(monkeypatch, tmp_path):
    data = _return_ranking(monkeypatch, tmp_path, [("unknown", _period_pnl(None, 1000.0))],
                           route="/bff/management/quarterly-ranking/drilldown")
    pnl = next(row for row in data["contributions"] if row["key"] == "pnl")
    assert pnl["score"] is None and pnl["weighted_contribution"] is None
    assert data["score"] is None and data["summary"]["total_weighted_contribution"] is None


def test_pm12_v1_snapshot_digest_stays_readable_and_v2_is_versioned():
    import hashlib
    from services.rankings.snapshots import snapshot_record, _pm12_ranking_snapshot_payload_items
    legacy = [{"persona_id": "legacy", "formula_version": "pm12-default-v1", "overall_score": 62.5}]
    original_content = {"surface": "quarterly", "period": "2026-Q4", "formula_version": "pm12-default-v1",
                        "items": _pm12_ranking_snapshot_payload_items(legacy)}
    original_digest = hashlib.sha256(json.dumps(original_content, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
    record = snapshot_record(legacy, surface="quarterly", period="2026-Q4")
    assert record.content_digest == original_digest and record.formula_version == "pm12-default-v1"
    current = [{**legacy[0], "formula_version": "pm12-return-on-capital-v2"}]
    updated = snapshot_record(current, surface="quarterly", period="2026-Q4")
    assert updated.formula_version == "pm12-return-on-capital-v2"
    assert updated.content_digest != record.content_digest
    with pytest.raises(ValueError, match="mixed"):
        snapshot_record(legacy + current, surface="quarterly", period="2026-Q4")


def test_pnl_projection_reaches_quarterly_http_route(monkeypatch, tmp_path):
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_projection import _event
    projection = RuntimeSummaryProjectionStore(path=str(tmp_path / "projection.json"))
    event = _event("pnl_snapshot", created_at="2026-11-12T04:10:00Z")
    event["runtime_id"] = "return-runtime-0"
    event["metrics"] = {**_period_pnl(4730.0, 100000.0), "portfolio_value": 104730.0,
                        "cash": 104730.0, "valuation_mark_count": 0, "fill_count": 1}
    event["metadata"].update(valuation_method="fill_cash_ledger_mark_to_market", mark_refs=[])
    event["pnl_as_of"] = event["created_at"]
    summary = projection.project_event(event)
    item = _return_ranking(monkeypatch, tmp_path, [("projected", summary)])["items"][0]
    assert item["components"]["pnl_score"] == 54.73
    assert item["metrics"]["pnl_sources"][0]["event_id"] == event["event_id"]


@pytest.mark.parametrize("version", ["pm12-default-v1", "pm12-return-on-capital-v2"])
def test_bff_allocation_reader_accepts_both_snapshot_versions(version):
    from services.rankings.snapshots import snapshot_record
    from services.rankings.snapshots import SUPPORTED_FORMULA_VERSIONS, _stable_json_hash
    snapshot = snapshot_record([{"persona_id": "p", "formula_version": version}],
                               surface="quarterly", period="2026-Q4").to_canonical_dict()
    store = SimpleNamespace(get_ranking_snapshot=lambda snapshot_id: snapshot)
    # Reuse this suite's established PM-12 source namespace, supplying its
    # explicit read port. The legacy service's optional main fallback is never
    # imported or exercised by an application-layer test.
    namespace = _compile_pm12_namespace(store)
    namespace.update(SUPPORTED_FORMULA_VERSIONS=SUPPORTED_FORMULA_VERSIONS, _stable_json_hash=_stable_json_hash)
    assert namespace["_pm12_allocation_snapshot_record"](
        snapshot["ranking_snapshot_id"], bff_error_fn=lambda *a, **kw: HTTPException(status_code=422)
    ) == snapshot


def test_pnl_return_requires_all_runtime_denominators_and_compatible_windows():
    records = [{"runtime_id": runtime_id, **_period_pnl(pnl, 1000.0), "pnl_currency": "TWD"}
               for runtime_id, pnl in [("r1", 100.0), ("r2", 200.0)]]
    metrics = personas_service._pm12_telemetry_metrics_from_records(["r1", "r2"], records)
    assert metrics["pnl_return"] == 0.15 and metrics["pnl_capital"] == 2000.0
    assert personas_service._pm12_telemetry_metrics_from_records(["r1", "r2", "missing"], records)["pnl_return"] is None
    records[1]["pnl_currency"] = "USD"
    assert personas_service._pm12_telemetry_metrics_from_records(["r1", "r2"], records)["pnl_return"] is None
    records[1]["pnl_currency"] = "TWD"
    records[1]["pnl_period_start_at"] = "2026-10-02T00:00:00Z"
    assert personas_service._pm12_telemetry_metrics_from_records(["r1", "r2"], records)["pnl_return"] is None


def _project_quarter_series(tmp_path, events):
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    path = str(tmp_path / "quarter-owner-projection.json")
    for event in events:
        # Read from a new store each time to prove the retained series is durable.
        RuntimeSummaryProjectionStore(path=path).project_event(event)
    return RuntimeSummaryProjectionStore(path=path).get("return-runtime-0")


def test_quarterly_http_route_retains_maximum_decline_after_recovery(monkeypatch, tmp_path):
    from services.telemetry.test_runtime_summary_projection import _quarter_valuation_event
    events = [
        _quarter_valuation_event("2026-09-30T23:59:59Z", 10.0, started_at="2026-09-01T00:00:00Z"),
        _quarter_valuation_event("2026-10-01T00:00:00Z", 1000.0, started_at="2026-09-01T00:00:00Z"),
        _quarter_valuation_event("2026-11-01T00:00:00Z", 800.0, started_at="2026-09-01T00:00:00Z", fills=2),
        _quarter_valuation_event("2026-12-15T00:00:00Z", 1200.0, started_at="2026-09-01T00:00:00Z", fills=3),
        _quarter_valuation_event("2027-01-01T00:00:00Z", 1.0, started_at="2026-09-01T00:00:00Z", fills=4),
    ]
    summary = _project_quarter_series(tmp_path, events)
    # Current rolling drawdown and cumulative latest PnL are outside the quarter.
    summary["drawdown"] = 0.0
    data = _return_ranking(monkeypatch, tmp_path, [("recovered", summary)])
    item = data["items"][0]
    metrics = item["metrics"]
    assert metrics["pnl"] == 200.0 and metrics["pnl_return"] == 0.2
    assert metrics["drawdown"] == pytest.approx(0.2)
    assert metrics["pnl_period"]["as_of"] == "2026-12-15T00:00:00Z"
    assert metrics["total_trades"] == 2
    assert item["components"]["risk_score"] == 55.0
    assert item["quarter_window"]["timezone"] == "UTC"
    assert metrics["runtime_coverage"] == {"observed": 1, "expected": 1, "ratio": 1.0}
    assert metrics["temporal_observation_coverage"]["observed_utc_days"] == 3
    assert metrics["temporal_observation_coverage"]["ratio"] == pytest.approx(3 / 92)
    assert metrics["trading_sample_sufficiency"]["status"] == "unknown"
    assert all(ref["observed_at"].startswith("2026-") for ref in metrics["telemetry_evidence_refs"])


def test_quarterly_route_deduplicates_cumulative_observations(monkeypatch, tmp_path):
    sample = _quarter_test_observation("return-runtime-0", _period_pnl(200.0, 1000.0))
    only_final = _return_ranking(monkeypatch, tmp_path, [("single", {"quarter_equity_observations": [sample]})])["items"][0]
    repeated = _return_ranking(monkeypatch, tmp_path, [("repeated", {"quarter_equity_observations": [
        sample, {**sample, "event_id": "retried-owner-event"}, sample,
    ]})])["items"][0]
    assert only_final["metrics"]["pnl"] == repeated["metrics"]["pnl"] == 200.0
    assert only_final["metrics"]["drawdown"] == repeated["metrics"]["drawdown"] == 0.0
    assert repeated["metrics"]["telemetry_coverage_count"] == 1
    assert repeated["metrics"]["total_trades"] == 1


@pytest.mark.parametrize("defect,expected", [
    ("missing_marks", "missing_marks"),
    ("conflict", "ambiguous_quarter_observation"),
    ("cash_flow", "incompatible_ledger_funding_or_binding"),
    ("timezone", "invalid_observation_timezone"),
])
def test_quarterly_http_route_unknown_series_fails_closed(monkeypatch, tmp_path, defect, expected):
    from services.telemetry.test_runtime_summary_projection import _quarter_valuation_event
    first = _quarter_valuation_event("2026-10-01T00:00:00Z", 1000.0)
    last = _quarter_valuation_event("2026-12-15T00:00:00Z", 1200.0, fills=2)
    events = [first, last]
    if defect == "missing_marks":
        last["metadata"]["mark_refs"] = []
    elif defect == "missing_open":
        last["metrics"]["pnl_period_start_at"] = "2026-09-01T00:00:00Z"
        events = [last]
    elif defect == "conflict":
        events.append(_quarter_valuation_event("2026-12-15T00:00:00Z", 1300.0, fills=2))
    elif defect == "cash_flow":
        last["metrics"].update(initial_cash=1100.0, pnl=100.0)
    summary = _project_quarter_series(tmp_path, events)
    if defect == "missing_series":
        summary["quarter_equity_observations"] = []
    elif defect == "timezone":
        summary["quarter_equity_observations"][0]["as_of"] = "2026-10-01T00:00:00"
    item = _return_ranking(monkeypatch, tmp_path, [("unknown", summary)])["items"][0]
    assert item["score"] is None and item["rank"] is None and item["eligible"] is False
    assert item["metrics"]["drawdown"] is None and item["metrics"]["pnl"] is None
    assert expected in item["metrics"]["drawdown_reason"]
    assert item["allocation_policy_input"] is None


@pytest.mark.parametrize("defect,expected", [
    ("missing_series", "missing_quarter_series"),
    ("missing_open", "missing_quarter_opening_equity"),
])
def test_quarterly_http_route_absent_series_ranks_from_ledger_with_unknown_drawdown(monkeypatch, tmp_path, defect, expected):
    # Moved from the fail-closed list by BFF-QUARTERLY-RANK-LEDGER-GAPS-20261203
    # (acceptance 4): absent series ranks from the ledger, drawdown never 0.
    from services.telemetry.test_runtime_summary_projection import _quarter_valuation_event
    first = _quarter_valuation_event("2026-10-01T00:00:00Z", 1000.0)
    last = _quarter_valuation_event("2026-12-15T00:00:00Z", 1200.0, fills=2)
    events = [first, last]
    if defect == "missing_open":
        last["metrics"]["pnl_period_start_at"] = "2026-09-01T00:00:00Z"
        events = [last]
    summary = _project_quarter_series(tmp_path, events)
    if defect == "missing_series":
        summary["quarter_equity_observations"] = []
    item = _return_ranking(monkeypatch, tmp_path, [("unknown", summary)])["items"][0]
    assert item["metrics"]["drawdown"] is None
    assert expected in item["metrics"]["drawdown_reason"]
    assert "missing_quarter_series" in item["row_reason_codes"]
    assert item["allocation_policy_input"] is None


def test_quarterly_route_uses_offset_instant_and_per_metric_quarter_time(monkeypatch, tmp_path):
    sample = _quarter_test_observation("return-runtime-0", _period_pnl(100.0, 1000.0))
    sample["as_of"] = "2027-01-01T07:59:59+08:00"
    item = _return_ranking(monkeypatch, tmp_path, [("offset", {
        "quarter_equity_observations": [sample], "fill_rate": 0.0, "avg_slippage_bps": 99,
        "order_execution_observations": [],
        "fill_rate_at": "2027-01-01T00:00:00Z", "avg_slippage_bps_at": "2026-09-30T23:59:59Z",
    })])["items"][0]
    assert item["metrics"]["pnl"] == 100.0
    assert item["metrics"]["pnl_period"]["as_of"] == "2026-12-31T23:59:59Z"
    assert item["metrics"]["fill_rate"] is None and item["metrics"]["avg_slippage_bps"] is None


def test_quarterly_runtime_aggregation_requires_synchronized_currency_series():
    window = personas_service._pm12_quarter_window("2026-Q4", "2026-12-31T23:59:59Z")
    records = []
    for runtime_id in ("r1", "r2"):
        observations = []
        for at, pnl in [("2026-11-01T00:00:00Z", -200.0), ("2026-12-15T00:00:00Z", 200.0)]:
            sample = _quarter_test_observation(runtime_id, {**_period_pnl(pnl, 1000.0), "pnl_at": at, "pnl_currency": "TWD"})
            observations.append(sample)
        records.append({"runtime_id": runtime_id, "quarter_equity_observations": observations})
    reduce = lambda: personas_service._pm12_telemetry_metrics_from_records(["r1", "r2"], records, quarter_window=window)
    metrics = reduce()
    assert metrics["pnl"] == 400.0 and metrics["pnl_capital"] == 2000.0
    assert metrics["drawdown"] == 0.2 and metrics["runtime_coverage"]["ratio"] == 1.0
    records[1]["quarter_equity_observations"][0]["as_of"] = "2026-11-02T00:00:00Z"
    assert "incompatible_runtime_quarter_series" in reduce()["pnl_return_reason"]
    records[1]["quarter_equity_observations"][0]["as_of"] = "2026-11-01T00:00:00Z"
    for sample in records[1]["quarter_equity_observations"]:
        sample["currency"] = "USD"
    assert reduce()["pnl"] is None


def test_quarterly_route_legacy_summary_never_supplies_quarter_equity(monkeypatch, tmp_path):
    item = _return_ranking(monkeypatch, tmp_path, [("legacy", {"pnl": 200, "drawdown": 0,
                          "initial_cash": 1000, "total_trades": 10})])["items"][0]
    # The legacy scalar still never becomes a quarter series or a drawdown.
    assert item["metrics"]["drawdown"] is None
    assert item["metrics"]["drawdown_reason"] == "missing_quarter_series"
    assert item["metrics"]["quarter_series_reason"] == "missing_quarter_series"
    assert "missing_quarter_series" in item["row_reason_codes"]


def test_fill_rate_runtime_restart_reaches_real_quarterly_ranking_route(monkeypatch, tmp_path):
    from services.execution.lean_runtime.test_paper_runtime import _fill_rate_runtime_scenario

    summary, partial, events, runtime = _fill_rate_runtime_scenario(tmp_path, monkeypatch)
    # Local equity-owner fixture isolates execution input from mark availability.
    # Orders, partial quantities, rejection, no-op and restart all came through
    # the real runtime consumer, emitter, outbox and persistent projection above.
    sample = _quarter_test_observation("return-runtime-0", _period_pnl(0.0, 100000.0))
    sample["binding_id"] = summary["binding_id"]
    summary["quarter_equity_observations"] = [sample]
    item = _return_ranking(monkeypatch, tmp_path, [("runtime-fill-reject", summary)])["items"][0]
    assert partial["fill_rate"] == 0.4
    assert item["metrics"]["fill_rate"] == 0.25
    details = item["metrics"]["fill_rate_details"]
    assert details["numerator"] == 4 and details["denominator"] == 16
    assert details["window"]["quarter"] == "2026-Q4"
    assert details["window"]["start_at"] == "2026-10-01T00:00:00Z"
    assert details["window"]["end_exclusive_at"] == "2027-01-01T00:00:00Z"
    assert item["components"]["execution_score"] == 25.0
    assert "unknown_fill_rate" not in item["exclusion_codes"]
    assert len(details["sources"]) == 2
    source_events = {eid for source in details["sources"] for eid in source["event_ids"]}
    assert {e["event_id"] for e in events if e["event_type"] in {"paper_fill_simulated", "order_rejection"}} <= source_events


@pytest.mark.parametrize("case,expected", [("reject_only", 0.0), ("noop", None), ("legacy_rate", None), ("missing_quantity", None), ("out_of_quarter", None)])
def test_quarterly_fill_rate_zero_and_unknown_admission(monkeypatch, tmp_path, case, expected):
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_projection import _order_fact_event

    projection = RuntimeSummaryProjectionStore(path=str(tmp_path / "fill-rate.json"))
    event = _order_fact_event("order_rejection", "reject", "2026-11-12T04:10:00Z", 10)
    if case in {"noop", "legacy_rate"}:
        event["event_type"] = "paper_order_simulated" if case == "noop" else "heartbeat"
        event["metrics"] = {"fill_rate": 0.0}
    elif case == "missing_quantity":
        event["metrics"] = {"fill_rate": 0.0}
    elif case == "out_of_quarter":
        event["created_at"] = "2027-01-01T00:00:00Z"
    summary = projection.project_event(event)
    sample = _quarter_test_observation("return-runtime-0", _period_pnl(0.0, 1000.0))
    summary["quarter_equity_observations"] = [sample]
    item = _return_ranking(monkeypatch, tmp_path, [(case, summary)])["items"][0]
    assert item["metrics"]["fill_rate"] == expected
    if expected is None:
        assert item["components"]["execution_score"] is None
        # BFF-QUARTERLY-RANK-LEDGER-GAPS-20261203: unknown fill rate stays
        # visible as a reason code, but a valued paper ledger still ranks.
        assert item["overall_score"] is None and item["allocation_policy_input"] is None
        assert item["rank"] == 1 and item["eligible"] is True
        assert "unknown_fill_rate" not in item["exclusion_codes"]
        assert "unknown_fill_rate" in item["row_reason_codes"]
    else:
        assert item["components"]["execution_score"] == 0.0
        assert item["metrics"]["fill_rate_details"]["denominator"] == 10


def test_fill_rate_aggregates_quantities_across_runtimes_not_average_rates(tmp_path):
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_projection import _order_fact_event
    records = []
    for rid, submitted, filled in [("r1", 100, 50), ("r2", 10, 10)]:
        store = RuntimeSummaryProjectionStore(path=str(tmp_path / f"{rid}.json"))
        store.project_event(_order_fact_event("order_submitted", rid, "2026-11-01T00:00:00Z", submitted, runtime_id=rid))
        records.append(store.project_event(_order_fact_event("paper_fill_simulated", rid, "2026-11-02T00:00:00Z", filled=filled, runtime_id=rid)))
    window = personas_service._pm12_quarter_window("2026-Q4", "2026-11-12T00:00:00Z")
    result = personas_service._pm12_telemetry_metrics_from_records(["r1", "r2"], records, quarter_window=window)
    assert result["fill_rate"] == 60 / 110
    assert result["fill_rate"] != (0.5 + 1.0) / 2
    assert result["fill_rate_details"]["numerator"] == 60
    assert result["fill_rate_details"]["denominator"] == 110


def test_pm12_persona_league_rankings_skip_per_persona_summary_reads_with_parity() -> None:
    """BFF-PERSONA-HEALTH-AND-LEAGUE-READS-20261114: ranking blocks never read
    route-policy / allowed-action summaries, so the read path must not issue
    those per-persona store reads, and the output must equal the full-row path."""
    with tempfile.TemporaryDirectory() as td:
        store = _CountingPm12LeagueTestStore()
        client = _fresh_client(td, store=store)
        for index in range(6):
            _create_persona(client, f"Rank Parity {index}", archetype="momentum", key=f"rank-parity-{index}")
        service = personas_service._current_persona_service.get()
        kwargs = dict(caller_tenant_id="pantheon-dev", snapshot_at="2026-11-14T00:00:00Z")

        store.reset_counts()
        new = json.dumps(service.get_persona_league_rankings(**kwargs), sort_keys=True, default=str)
        assert store.calls["get_route_policy_for_persona"] == 0
        assert store.calls["get_persona_allowed_actions"] == 0

        original = personas_service._pm12_persona_league_rows

        def _full_rows(*args: Any, **kw: Any) -> Any:
            for key in ("include_route_policy", "include_health", "include_allowed_actions"):
                kw.pop(key, None)
            return original(*args, **kw)

        personas_service._pm12_persona_league_rows = _full_rows
        try:
            store.reset_counts()
            old = json.dumps(service.get_persona_league_rankings(**kwargs), sort_keys=True, default=str)
        finally:
            personas_service._pm12_persona_league_rows = original
        assert store.calls["get_persona_allowed_actions"] > 0
        assert new == old


def test_pm12_attach_ranking_snapshot_id_matches_snapshot_record_identity() -> None:
    """BFF-PERSONA-HEALTH-AND-LEAGUE-READS-20261114: the read path derives the
    snapshot id from the digest only; it must equal the full record's id."""
    from services.rankings.snapshots import snapshot_record

    items = [
        {"persona_id": f"p-{i}", "overall_score": 90 - i, "rank": i + 1, "evidence_refs": [{"ref": f"e{i}"}]}
        for i in range(5)
    ]
    for period in ("current", "2026-Q4", "  Weird Period/ 1 ", ""):
        _, snapshot_id = personas_service._pm12_attach_ranking_snapshot(
            items, surface="league", period=period
        )
        assert snapshot_id == snapshot_record(items, surface="league", period=period).ranking_snapshot_id


# --- BFF-MGMT-PAPER-PAUSED-READBACK-20261229 ---------------------------------
# Scheduled close: every paper binding paused on market_input_stale, telemetry
# stale, books flat. Summaries come from the real Telemetry projection.
_CLOSE_SNAP = "2026-12-29T06:13:00Z"
_CLOSE_PNL = {"close-a": 16661.592196249985, "close-b": 1905.277125, "close-c": -588.754687}


_CLOSE_MARK = 2200.0
# Each book's own buy and closing sell: a flat book is valued as of its last fill.
_CLOSE_FILLS = {"close-a": ("2026-12-29T04:00:00Z", "2026-12-29T05:00:00Z"),
                "close-b": ("2026-12-29T02:00:00Z", "2026-12-29T03:00:00Z"),
                "close-c": ("2026-12-28T02:00:00Z", "2026-12-28T03:00:00Z")}
def _close_calendar():
    """The governed TWSE calendar covering 2026-12-29, as a mark carries it."""
    from services.execution.market_snapshot_admission import TW_GOVERNED_CALENDAR_PINS
    from services.source_ingestion.connectors import taiwan_official as tw

    payload = tw._TWSE_2026_2027_YEAR_BOUNDARY_CALENDAR_PAYLOAD
    return {**payload, "checksum": TW_GOVERNED_CALENDAR_PINS[payload["version"]],
            "fetched_at": tw.TWSE_2026_2027_YEAR_BOUNDARY_CALENDAR_FETCHED_AT}


def _close_mark(symbol, day):
    """An official TWSE close; it stays current until the next session closes."""
    return {"symbol": symbol, "price": _CLOSE_MARK, "as_of": f"{day}T05:30:00Z", "observed_at": f"{day}T05:30:00Z",
            "source_ref": f"quote:{symbol}", "calendar_evidence": _close_calendar(),
            "lineage": {"source_ids": [f"tw-official:tw_price_daily:TWSE:2330:{day}"],
                        "connector_ids": ["tw-twse-tpex-official-market"],
                        "content_refs": [f"tw-official://tw_price_daily/TWSE/2330/{day}/9691b8ad1b066a80"],
                        "ingest_run_ids": ["ingest-e53a86463995"]}}


def _close_valuation(pnl, positions=(), *, mark_day="2026-12-29"):
    """A valuation whose equity is cash plus every holding at its quoted mark."""
    # A future adds its gain over entry to equity and is quoted by contract.
    cash = 1_000_000.0 + pnl - sum(
        row["quantity"] * row["multiplier"]
        * (_CLOSE_MARK - (row["average_entry_price"] if row["kind"] == "stock_future" else 0))
        for row in positions)
    refs = [_close_mark(row["instrument_id"] if row["kind"] == "stock_future" else row["symbol"], mark_day)
            for row in positions]
    return cash, {
        "metrics": {"pnl": pnl, "portfolio_value": 1_000_000.0 + pnl, "cash": cash,
                    "initial_cash": 1_000_000.0, "pnl_period_start_at": "2026-11-01T01:00:00Z",
                    "valuation_mark_count": len(refs), "fill_count": 2},
        "metadata": {"valuation_method": "fill_cash_ledger_mark_to_market", "mark_refs": refs},
    }


def _close_fills(name, currencies=("TWD", "TWD")):
    """The fill events behind a book: the only place its currency is recorded."""
    return [{
        "event_type": "paper_fill_simulated", "created_at": at,
        "metadata": {"symbol": "2330.TW", "ledger_fill_count": number,
                     **({"currency": currency} if currency else {})},
        "metrics": {"fill_quantity": 1000.0, "fill_price": 100.0, "action": action},
    } for number, (at, action, currency) in enumerate(
        zip(_CLOSE_FILLS[name], ("buy", "sell"), currencies), 1)]


def _close_emitted_valuation(name, pnl):
    """The flat-book pnl_snapshot exactly as the paper runtime builds it."""
    from unittest.mock import Mock

    from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm, PaperRuntimeService
    from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
    from services.execution.lean_runtime.runtime_identity import RuntimeIdentity
    from services.execution.lean_runtime.test_paper_runtime import TEST_POOL_RECORD, _FakeTelemetryEmitter

    bought, sold = _CLOSE_FILLS[name]
    algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, risk_policy=TEST_POOL_RECORD["risk_policy"])
    algo.BindPerformanceBinding(f"rb-{name}")
    algo._ledger_started_at = f"2026-11-0{list(_CLOSE_FILLS).index(name) + 1}T01:00:00Z"
    for quantity, cash, at in ((1000, 900_000.0, bought), (0, 1_000_000.0 + pnl, sold)):
        price = 100.0 if quantity else (cash - 900_000.0) / 1000
        algo._commit_fill("2330.TW", next_quantity=quantity, next_cash=cash, execution_price=price,
                          price_as_of=at, filled_at=at)
    emitter, marks = _FakeTelemetryEmitter(), Mock()
    marks.resolve.return_value = ({}, {})
    marks.snapshot.return_value = {}
    with tempfile.TemporaryDirectory() as directory:
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]), identity=RuntimeIdentity.from_env({}),
            runtime_manager_client=Mock(), telemetry_emitter=emitter, mark_provider=marks,
            futures_mark_provider=Mock(), lifecycle_outbox_path=Path(directory) / "outbox.json")
        service._algo = algo
        service._maybe_emit_performance_snapshots()
    event, = [e for e in emitter.events if e["event_type"] == "pnl_snapshot"]
    assert "pnl_currency" not in event["metrics"] and event["pnl_as_of"] == sold, event
    return event


def _close_summary(name, pnl, *, positions=(), book_initial_cash=1_000_000.0, alive_at="2026-12-29T05:30:00Z",
                   prior_at=None, tenant_id="pantheon-dev"):
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import facts, heartbeat

    binding_id = f"rb-{name}"
    cash, sample = _close_valuation(pnl, positions)
    published = facts(5, cash=cash, rows=positions, binding_lineage=(binding_id,))
    published.update(fill_count=2, initial_cash=book_initial_cash, total_costs=0.0,
                     realized_pnl=0.0 if positions else cash - (book_initial_cash or 1_000_000.0))
    beat = heartbeat(published, binding=binding_id, at="2026-12-29T05:30:00Z")
    beat.update(runtime_id=f"rt-{name}", capital_pool_id=f"pool-{name}", tenant_id=tenant_id)
    if not positions:
        sample = {key: value for key, value in _close_emitted_valuation(name, pnl).items()
                  if key in ("pnl_as_of", "metrics", "metadata")}
    valuation = {
        **beat, "event_id": f"valuation-{name}", "event_type": "pnl_snapshot", "pnl_as_of": beat["created_at"],
        **sample,
    }
    projection = RuntimeSummaryProjectionStore(None)
    for fill in _close_fills(name):
        projection.project_event({**beat, "event_id": f"fill-{name}-{fill['metadata']['ledger_fill_count']}", **fill})
    if prior_at:  # the book's own carrier then arrives after an older one, out of order with the last beat
        projection.project_event({**beat, "event_id": f"prior-{name}", "created_at": prior_at})
    projection.project_event(beat)
    projection.project_event(valuation)
    projection.project_event({**beat, "event_id": f"alive-{name}", "event_type": "heartbeat",
                              "created_at": alive_at, "metrics": {"heartbeat": 1}, "metadata": {}})
    served = projection.get(f"rt-{name}", now=datetime.fromisoformat("2026-12-29T06:13:00+00:00"))
    assert (served["state"] == "degraded") is (alive_at <= "2026-12-29T05:30:00Z")
    return served


class _ClosePauseStore(_Pm12LeagueTestStore):
    def __init__(self, *, tenant_id="pantheon-dev", alive_at="2026-12-29T05:30:00Z"):
        super().__init__(fallback=False)
        self.tenant_id = tenant_id
        self.summaries = {
            f"rt-{n}": _close_summary(n, pnl, tenant_id=tenant_id, alive_at=alive_at)
            for n, pnl in _CLOSE_PNL.items()
        }
        admission = {"reason_code": "market_input_stale", "resumed_at": None}
        self.runtime_bindings = [
            {"id": f"rb-{n}", "binding_id": f"rb-{n}", "runtime_id": f"rt-{n}", "persona_id": n,
             "tenant_id": self.tenant_id, "capital_pool_id": f"pool-{n}", "strategy_id": f"s-{n}",
             "persona_capital_binding_id": f"pcb-{n}",
             "deployment_stage": "paper", "deployment_mode": "paper", "status": "paused",
             "metadata": {"session_admission": dict(admission)}}
            for n in _CLOSE_PNL
        ]
        for n in _CLOSE_PNL:
            self.create_persona(persona_id=n, name=n, tenant_id=tenant_id,
                                state="paper_running", lifecycle_state="paper_running")

    def list_runtime_bindings(self, **kwargs):
        return json.loads(json.dumps(self.runtime_bindings))

    def list_bindings(self, **kwargs):
        return [{"id": f"pcb-{n}", "binding_id": f"pcb-{n}", "persona_id": n, "capital_pool_id": f"pool-{n}",
                 "status": "active", "validity": "active", "role": "primary", "tenant_id": self.tenant_id}
                for n in _CLOSE_PNL]

    def list_capital_pools(self, **kwargs):
        return [{"id": f"pool-{n}", "pool_id": f"pool-{n}", "status": "active", "mode": "paper",
                 "tenant_id": self.tenant_id} for n in _CLOSE_PNL]

    def get_telemetry_summary(self, runtime_id):
        return json.loads(json.dumps(self.summaries.get(runtime_id)))

    def list_telemetry_summaries(self):
        return [self.get_telemetry_summary(runtime_id) for runtime_id in self.summaries]

    def list_authoritative_paper_runtime_monitoring_sessions(self):
        return [{"session_id": f"session-{b['id']}", "runtime_id": b["runtime_id"],
                 "runtime_binding_id": b["id"], "binding_id": b["id"], "persona_id": b["persona_id"],
                 "tenant_id": self.tenant_id, "status": "ended", "ended_at": "2026-12-29T05:30:03Z",
                 "session_type": "paper_runtime_monitoring", "deployment_stage": "paper"}
                for b in self.runtime_bindings]

    list_paper_runtime_monitoring_sessions = list_authoritative_paper_runtime_monitoring_sessions


def _close_pulse(store):
    from services.control_plane.bff.core.owner_reads import selected_tenant
    from services.control_plane.bff.management_read_models.service import ManagementService

    token = selected_tenant.set("pantheon-dev")
    try:
        return ManagementService(read_store=store).get_trading_pulse(snapshot_at=_CLOSE_SNAP)["data"]
    finally:
        selected_tenant.reset(token)


def _close_ranking(store, tmp_path, headers=None):
    from services.control_plane.bff.core.owner_reads import OwnerReadContextMiddleware

    personas_service._pm12_league_rows_cache_clear()
    if headers is None:
        headers = {"Authorization": f"Bearer op-pm12:operator,reviewer:{store.tenant_id}"}
    client = _fresh_client(str(tmp_path), store=store)
    client.app.add_middleware(OwnerReadContextMiddleware)
    with client:
        response = client.get("/bff/management/quarterly-ranking", headers=headers,
                              params={"quarter": "2026-Q4", "page_size": 200})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_close_pause_ranking_with_and_without_tenant_header(tmp_path):
    from scripts.probe_management_cross_page_invariants import ranking_evidence

    beat = "2026-12-29T05:29:46Z"
    store = _ClosePauseStore(tenant_id="tenant-dev", alive_at=beat)
    for summary in store.summaries.values():
        assert summary["staleness"]["last_known_at"] == beat
        assert summary["staleness"]["threshold_seconds"] == 90
    auth = {"Authorization": "Bearer op-pm12:operator:tenant-dev"}
    explicit = _close_ranking(store, tmp_path, {**auth, "X-Tenant-Id": "tenant-dev"})
    implicit = _close_ranking(store, tmp_path, auth)
    for ranking in (explicit, implicit):
        ranking_evidence({"ranking": {"data": ranking}})
        assert {item["persona_id"] for item in ranking["items"]} == set(_CLOSE_PNL)
        for item in ranking["items"]:
            persona = item["persona_id"]
            assert item["pnl"] == pytest.approx(_CLOSE_PNL[persona], abs=1e-6)
            ref, = item["evidence_refs"]
            assert ref["ref_id"] == f"telemetry-summary:rt-{persona}"
            assert {"ended_session", "degraded_telemetry"} <= set(item["exclusion_codes"])
    assert implicit["items"] == explicit["items"]


def test_close_pause_ranking_rejects_unverified_tenant(tmp_path):
    store = _ClosePauseStore()
    other = {"Authorization": "Bearer op-pm12:operator:other"}
    assert _close_ranking(store, tmp_path, other)["items"] == []
    for headers in (
        {"Authorization": "Bearer op-pm12:operator:pantheon-dev", "X-Tenant-Id": "other"},
        # Stub authentication accepts the role, but the token proves no tenant.
        {**HEADERS, "X-Tenant-Id": "pantheon-dev"},
    ):
        items = _close_ranking(store, tmp_path, headers)["items"]
        assert {item["persona_id"] for item in items} == set(_CLOSE_PNL)
        for item in items:
            assert item["pnl"] is None and item["evidence_refs"] == []


def _close_history_only(store, *names):
    """Owner shape where only the valuation history carries the ledger sample."""
    for name in names:
        summary = store.summaries[f"rt-{name}"]
        for key in ("pnl", "pnl_at", "pnl_period_start_at", "pnl_currency", "pnl_definition",
                    "cash", "portfolio_value"):
            summary.pop(key, None)
        assert summary["quarter_equity_observations"] and summary["ledger_book"]


@pytest.mark.parametrize("history_only", [(), ("close-b", "close-c")], ids=["scalars", "history_only"])
def test_close_pause_satisfies_unchanged_pnl_and_ranking_evidence_checks(tmp_path, history_only):
    from scripts import probe_management_cross_page_invariants as probe
    from services.control_plane.bff.test_bff_pm12_portfolio_book_contract import _build_pm12_app

    store = _ClosePauseStore()
    _close_history_only(store, *history_only)
    pulse = _close_pulse(store)
    ranking = _close_ranking(store, tmp_path)
    routes = TestClient(_build_pm12_app(store))
    pages = {"pulse": {"data": pulse}, "ranking": {"data": ranking}}
    for name, path in (("cockpit", "cockpit?view=overview"), ("exposure", "portfolio-book/exposure")):
        response = routes.get(f"/bff/management/{path}",
                              headers={"Authorization": "Bearer op-pm12:operator:pantheon-dev"})
        assert response.status_code == 200, response.text
        pages[name] = response.json()
    pages = json.loads(json.dumps(pages), parse_float=probe.Decimal)

    probe.pnl_currency(pages)
    probe.pnl(pages)
    probe.ranking_evidence(pages)

    group, = pulse["summary"]["pnl_groups"]
    assert group["source_status"] == "stale" and group["stale_runtime_count"] == group["covered_runtime_count"] == 3
    assert group["as_of"] == _CLOSE_FILLS["close-a"][1]
    assert {r["performance_context"]["pnl_at"] for r in pulse["runtime_rows"]} == {
        sold for _, sold in _CLOSE_FILLS.values()}
    assert not any(summary.get("pnl_currency") for summary in store.summaries.values())
    assert {r["performance_context"]["source_status"] for r in pulse["runtime_rows"]} == {"stale"}
    assert not any(r.get("ranking_eligible") for r in pulse["rankings"])
    items = ranking["items"]
    assert {i["persona_id"] for i in items} == set(_CLOSE_PNL)
    for item in items:
        assert item["eligible"] is False and item["rank"] is None
        assert {"ended_session", "degraded_telemetry"} <= set(item["exclusion_codes"])
        ref, = item["evidence_refs"]
        assert ref["ref_id"] == f"telemetry-summary:rt-{item['persona_id']}"
        assert ref["resolution"] == "degraded" and ref["observed_at"] == "2026-12-29T05:30:00Z"


def _close_open_book(store, **changes):
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330

    store.summaries["rt-close-a"] = _close_summary(
        "close-a", _CLOSE_PNL["close-a"], positions=({**ROW_2330, **changes},))


_CLOSE_FUTURE = {"instrument_id": "ssf:QFF:202701", "kind": "stock_future", "contract_month": "202701",
                 "multiplier": 100.0, "quantity": 1.0}


def _close_set(key, value):
    def apply(store):
        store.summaries["rt-close-a"][key] = value
    return apply


def _close_refused_history_only(store):
    _close_history_only(store, "close-a")
    store.summaries["rt-close-a"]["ledger_book"]["refusal"] = "ledger_book_revision_mismatch"


def _close_set_book(key, value):
    def apply(store):
        store.summaries["rt-close-a"]["ledger_book"][key] = value
    return apply


def _close_book_capital(initial_cash, *, history_only=False):
    """A self-consistent book whose capital contradicts the valuation's."""
    def apply(store):
        store.summaries["rt-close-a"] = _close_summary(
            "close-a", _CLOSE_PNL["close-a"], book_initial_cash=initial_cash)
        if history_only:
            _close_history_only(store, "close-a")
    return apply


def _close_fill_after_book(at, *, ledger_fill_count=3):
    """A buy the flat book does not count, then a heartbeat with no replacement book."""
    def apply(store):
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        projection = RuntimeSummaryProjectionStore(None)
        base = {"runtime_id": "rt-close-a", "binding_id": "rb-close-a", "capital_pool_id": "pool-close-a",
                "tenant_id": "pantheon-dev", "deployment_stage": "paper", "environment": "paper"}
        summary = store.summaries["rt-close-a"]
        book = summary["ledger_book"]
        projection.project_event({**base, "event_id": "book", "event_type": "runtime_state_snapshot",
                                  "created_at": "2026-12-29T05:29:00Z", "metrics": {"state_snapshot": 1},
                                  "metadata": {"account_facts": book["account_facts"]}})
        metadata = {"symbol": "2330"}
        if ledger_fill_count is not None:
            metadata["ledger_fill_count"] = ledger_fill_count
        projection.project_event({**base, "event_id": "late-fill", "event_type": "paper_fill_simulated",
                                  "created_at": at, "metadata": metadata,
                                  "metrics": {"fill_quantity": 100.0, "fill_price": 100.0, "action": "buy"}})
        projection.project_event({**base, "event_id": "alive", "event_type": "heartbeat",
                                  "created_at": "2026-12-29T05:30:00Z", "metrics": {"heartbeat": 1}, "metadata": {}})
        served, = projection.list(now=datetime.fromisoformat("2026-12-29T06:13:00+00:00"))
        for key in ("ledger_book", "last_fill", "ledger_fill_count", "_fills_since_book"):
            if key in served:
                summary[key] = served[key]
        assert served["last_fill"]["at"] == at and served["position_count"] == 0
    return apply


def _close_projected(late_fill_at=None, alive_at="2026-12-29T06:12:58Z"):
    """Replace close-a with one whole projection: book, valuation, optional fill, heartbeat."""
    def apply(store):
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        pnl = _CLOSE_PNL["close-a"]
        cash = 1_000_000.0 + pnl
        base = {"runtime_id": "rt-close-a", "binding_id": "rb-close-a", "capital_pool_id": "pool-close-a",
                "tenant_id": "pantheon-dev", "deployment_stage": "paper", "environment": "paper"}
        book = store.summaries["rt-close-a"]["ledger_book"]
        valued = {**base, "created_at": "2026-12-29T05:29:00Z"}
        projection = RuntimeSummaryProjectionStore(None)
        for number, fill in enumerate(_close_fills("close-a")):
            projection.project_event({**base, "event_id": f"fill-{number}", **fill})
        projection.project_event({**valued, "event_id": "book", "event_type": "runtime_state_snapshot",
                                  "metrics": {"state_snapshot": 1},
                                  "metadata": {"account_facts": book["account_facts"]}})
        projection.project_event({
            **valued, "event_id": "valuation", "event_type": "pnl_snapshot", "pnl_as_of": valued["created_at"],
            "metrics": {"pnl": pnl, "portfolio_value": cash, "cash": cash,
                        "initial_cash": 1_000_000.0, "pnl_period_start_at": "2026-11-01T01:00:00Z",
                        "valuation_mark_count": 0, "fill_count": 2},
            "metadata": {"valuation_method": "fill_cash_ledger_mark_to_market", "mark_refs": []}})
        if late_fill_at:
            projection.project_event({
                **base, "event_id": "late-fill", "event_type": "paper_fill_simulated", "created_at": late_fill_at,
                "metadata": {"symbol": "2330.TW", "ledger_fill_count": 3},
                "metrics": {"fill_quantity": 100.0, "fill_price": 100.0, "action": "buy"}})
        projection.project_event({**base, "event_id": "alive", "event_type": "heartbeat", "created_at": alive_at,
                                  "metrics": {"heartbeat": 1}, "metadata": {}})
        served = projection.get("rt-close-a", now=datetime.fromisoformat("2026-12-29T06:13:00+00:00"))
        assert bool(served.get("_fills_since_book")) == bool(late_fill_at)
        store.summaries["rt-close-a"] = served
    return apply


@pytest.mark.parametrize("late_fill_at, alive_at, status, covered", [
    ("2026-12-29T05:29:50Z", "2026-12-29T06:12:58Z", "available", 2),
    ("2026-12-29T05:29:00Z", "2026-12-29T06:12:58Z", "available", 2),
    ("2026-12-29T05:29:50Z", "2026-12-29T05:30:00Z", "stale", 2),
    (None, "2026-12-29T06:12:58Z", "available", 3),
], ids=["fresh_newer_fill", "fresh_same_time_fill", "stale_newer_fill", "fresh_no_new_fill"])
def test_close_pause_fresh_heartbeat_cannot_total_an_unbooked_fill(late_fill_at, alive_at, status, covered):
    store = _ClosePauseStore()
    _close_projected(late_fill_at, alive_at)(store)
    pulse = _close_pulse(store)
    row = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")
    assert row["performance_context"]["source_status"] == status
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == covered
    expected = sum(_CLOSE_PNL.values()) - (_CLOSE_PNL["close-a"] if covered == 2 else 0)
    assert group["value"] == pytest.approx(expected)
    assert pulse["summary"]["total_pnl"] == (None if covered == 2 else pytest.approx(expected))


_HEARTBEATS = ["2026-12-29T05:30:00Z", "2026-12-29T06:12:58Z"]


def _close_projected_events(alive_at, *events, positions=(), fills=None, closed=None, read=None, booked=None):
    """close-a as one whole projection: ``fills``, book, valuation, ``events`` and a heartbeat."""
    def apply(store):
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        if positions:
            _close_open_book(store, **(booked or {}))
        held = store.summaries["rt-close-a"]["ledger_book"]["account_facts"]["positions"]
        # With nothing after it, an open book is valued at today's close; otherwise
        # during the session at 05:29, on the previous close.
        at_close = bool(held) and not events if closed is None else closed
        _, sample = _close_valuation(_CLOSE_PNL["close-a"], held, mark_day="2026-12-29" if at_close else "2026-12-28")
        base = {"runtime_id": "rt-close-a", "binding_id": "rb-close-a", "capital_pool_id": "pool-close-a",
                "tenant_id": "pantheon-dev", "deployment_stage": "paper", "environment": "paper"}
        valued = {**base, "created_at": "2026-12-29T05:29:00Z"}
        projection = RuntimeSummaryProjectionStore(None)
        for number, event in enumerate(_close_fills("close-a") if fills is None else fills):
            projection.project_event({**base, "event_id": f"fill-{number}", **event})
        projection.project_event({
            **valued, "event_id": "book", "event_type": "runtime_state_snapshot", "metrics": {"state_snapshot": 1},
            "metadata": {"account_facts": store.summaries["rt-close-a"]["ledger_book"]["account_facts"]}})
        projection.project_event({
            **valued, **({"created_at": "2026-12-29T05:30:00Z"} if at_close else {}), "event_id": "valuation",
            "event_type": "pnl_snapshot", "pnl_as_of": "2026-12-29T05:30:00Z" if at_close else valued["created_at"],
            **sample})
        for number, event in enumerate(events):
            projection.project_event({**base, "event_id": f"extra-{number}", **event})
        projection.project_event({**base, "event_id": "alive", "event_type": "heartbeat", "created_at": alive_at,
                                  "metrics": {"heartbeat": 1}, "metadata": {}})
        store.summaries["rt-close-a"] = read(projection) if read else projection.get(
            "rt-close-a", now=datetime.fromisoformat("2026-12-29T06:13:00+00:00"))
    return apply


def _close_listed(tmp_path, monkeypatch):
    """The production list read: no ``now``, so holdings are not rebuilt at read time."""
    from services.telemetry import runtime_summary
    from services.telemetry.ingest_svc import TelemetryIngestService

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(_CLOSE_SNAP.replace("Z", "+00:00"))

    def read(projection):
        service = TelemetryIngestService(
            storage_dir=str(tmp_path), buffer_backend="memory", runtime_summary_store=projection)
        with monkeypatch.context() as patch:
            patch.setattr(runtime_summary, "datetime", _Clock)
            summary, = service.list_runtime_summaries(tenant_id="pantheon-dev")
        return summary
    return read


@pytest.mark.parametrize("closed, covered", [(False, 2), (True, 3)], ids=["previous_close", "today_close"])
def test_close_pause_listed_open_book_is_summed_only_on_a_current_mark(closed, covered, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    _close_projected_events(_HEARTBEATS[1], positions=("2330",), closed=closed,
                            read=_close_listed(tmp_path, monkeypatch))(store)
    holding, = store.summaries["rt-close-a"]["positions"]
    # The served row keeps its amount either way; only the mark's age tells them apart.
    assert holding["market_value"] == pytest.approx(10 * _CLOSE_MARK)
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == covered
    expected = sum(_CLOSE_PNL.values()) - (_CLOSE_PNL["close-a"] if covered == 2 else 0)
    assert group["value"] == pytest.approx(expected)
    assert pulse["summary"]["total_pnl"] == (None if covered == 2 else pytest.approx(expected))


@pytest.mark.parametrize("alive_at, expired", [
    ("2026-12-29T06:11:30.000Z", False),
    ("2026-12-29T06:11:29.500Z", True),
    ("2026-12-29T06:11:29.000Z", True),
], ids=["90s", "90.5s", "91s"])
@pytest.mark.parametrize("positions", [(), ("2330",)], ids=["flat", "open"])
def test_close_pause_keeps_the_owner_heartbeat_expiry(positions, alive_at, expired, tmp_path, monkeypatch):
    """Through the listed summary: a truncated age must not turn an expired heartbeat current."""
    store = _ClosePauseStore()
    _close_projected_events(alive_at, positions=positions, read=_close_listed(tmp_path, monkeypatch))(store)
    served = store.summaries["rt-close-a"]
    assert (served["state"] == "degraded", "staleness" in served) == (expired, expired)
    pulse = _close_pulse(store)
    row = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")
    assert row["performance_context"]["source_status"] == ("stale" if expired else "available")
    assert row["performance_context"]["valuation_status"] == ("stale" if expired else "current")
    covered = 2 if expired and positions else 3
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == covered
    assert group["stale_runtime_count"] == (3 if expired and not positions else 2)
    expected = sum(_CLOSE_PNL.values()) - (_CLOSE_PNL["close-a"] if covered == 2 else 0)
    assert group["value"] == pytest.approx(expected)
    assert pulse["summary"]["total_pnl"] == (None if covered == 2 else pytest.approx(expected))


_CLOSE_VIEWER = {"Authorization": "Bearer viewer-pm12:viewer:pantheon-dev"}


def _close_without_heartbeat(monkeypatch, apply, store):
    """The same projection with its closing heartbeat never delivered."""
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

    project = RuntimeSummaryProjectionStore.project_event
    with monkeypatch.context() as patch:
        patch.setattr(RuntimeSummaryProjectionStore, "project_event",
                      lambda self, event, *a, **k: None if event.get("event_id") == "alive"
                      else project(self, event, *a, **k))
        apply(store)
    served = store.summaries["rt-close-a"]
    assert not served.get("last_heartbeat_at") and "staleness" not in served
    assert served["health_summary"]["telemetry"] == "degraded"


def _close_activate(store):
    """Running bindings with fresh monitoring sessions."""
    for binding in store.runtime_bindings:
        binding.update(status="active", metadata={})
    ended = store.list_authoritative_paper_runtime_monitoring_sessions

    def sessions():
        return [{**x, "status": "active", "ended_at": None, "last_heartbeat_at": "2026-12-29T06:12:59Z"}
                for x in ended()]
    store.list_authoritative_paper_runtime_monitoring_sessions = sessions
    store.list_paper_runtime_monitoring_sessions = sessions


@pytest.mark.parametrize("positions", [(), ("2330",)], ids=["flat", "open"])
def test_close_pause_without_a_heartbeat_is_never_current(positions, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    _close_without_heartbeat(monkeypatch, _close_projected_events(
        _HEARTBEATS[1], positions=positions, closed=bool(positions),
        read=_close_listed(tmp_path, monkeypatch)), store)
    pulse = _close_pulse(store)
    ctx = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")["performance_context"]
    assert (ctx["source_status"], ctx["valuation_status"]) == ("stale", "stale")
    group, = pulse["summary"]["pnl_groups"]
    assert group["source_status"] == "stale"
    assert group["covered_runtime_count"] == (2 if positions else 3)
    assert group["value"] == pytest.approx(1316.522438 if positions else sum(_CLOSE_PNL.values()))
    assert pulse["summary"]["total_pnl"] == (None if positions else pytest.approx(sum(_CLOSE_PNL.values())))
    items = _close_ranking(store, tmp_path, _CLOSE_VIEWER)["items"]
    item = next(i for i in items if i["persona_id"] == "close-a")
    assert item["rank"] is None and item["evidence_refs"]
    assert {"ended_session", "degraded_telemetry"} <= set(item["exclusion_codes"])


@pytest.mark.parametrize("alive_at, expired", [
    ("2026-12-29T06:11:30.000Z", False),
    ("2026-12-29T06:11:29.500Z", True),
    ("2026-12-29T06:11:29.000Z", True),
], ids=["90s", "90.5s", "91s"])
@pytest.mark.parametrize("positions", [(), ("2330",)], ids=["flat", "open"])
@pytest.mark.parametrize("active", [False, True], ids=["ended", "active"])
def test_close_pause_viewer_ranking_keeps_the_owner_heartbeat_expiry(
        active, positions, alive_at, expired, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    _close_projected_events(alive_at, positions=positions, closed=bool(positions),
                            read=_close_listed(tmp_path, monkeypatch))(store)
    if active:
        _close_activate(store)

    def close_a():
        items = _close_ranking(store, tmp_path, _CLOSE_VIEWER)["items"]
        return next(i for i in items if i["persona_id"] == "close-a")

    item = close_a()
    assert item["telemetry_resolution"] == ("degraded" if expired else "fresh")
    assert ("degraded_telemetry" in item["exclusion_codes"]) is expired
    assert ("ended_session" in item["exclusion_codes"]) is not active
    assert (item["rank"] is None) is (expired or not active)
    if not expired:
        return
    ref, = item["evidence_refs"]
    assert ref["ref_id"] == "telemetry-summary:rt-close-a" and ref["resolution"] == "degraded"
    assert ref["observed_at"].startswith(alive_at[:19])
    for key in ("binding_id", "runtime_binding_id"):
        store.summaries["rt-close-a"].pop(key, None)
    item = close_a()
    assert "degraded_telemetry" in item["exclusion_codes"]
    assert not [r for r in item["evidence_refs"] if r["source_type"] == "telemetry_summary"]


@pytest.mark.parametrize("closed, field, value", [
    (False, "symbol", None), (False, "symbol", "  "), (False, "symbol", 2330), (False, "symbol", "2317.TW"),
    (False, "symbol", "2330"), (True, "mark_source_ref", "  "), (True, "mark_source_ref", 2330),
], ids=["no_symbol", "blank_symbol", "numeric_symbol", "unbooked_symbol", "bare_symbol",
        "blank_source", "numeric_source"])
def test_close_pause_listed_open_book_requires_a_textual_mark_identity(
        closed, field, value, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    _close_projected_events(_HEARTBEATS[1], positions=("2330",), closed=closed,
                            read=_close_listed(tmp_path, monkeypatch))(store)
    store.summaries["rt-close-a"]["positions"][0][field] = value
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 2
    assert group["value"] == pytest.approx(1316.522438)
    assert pulse["summary"]["total_pnl"] is None


def _close_refusal(alive_at):
    from services.telemetry.test_runtime_summary_ledger_book import REFUSED

    return _close_projected_events(alive_at, {
        "event_type": "runtime_state_snapshot", "created_at": "2026-12-29T05:29:50Z",
        "metrics": {"state_snapshot": 1}, "metadata": {"account_facts": REFUSED}})


def _close_unnumbered_fill_at_book_time(alive_at):
    return _close_projected_events(alive_at, {
        "event_type": "paper_fill_simulated", "created_at": "2026-12-29T05:29:00Z",
        "metadata": {"symbol": "2330.TW"},
        "metrics": {"fill_quantity": 100.0, "fill_price": 100.0, "action": "buy"}})


def _close_then(prepare, alive_at, change):
    def apply(store):
        prepare(alive_at)(store)
        change(store.summaries["rt-close-a"])
    return apply


_UNPROVEN = {
    "refused": _close_refusal,
    "unnumbered_fill_at_book_time": _close_unnumbered_fill_at_book_time,
    **{name: (lambda alive_at, change=change: _close_then(_close_projected_events, alive_at, change))
       for name, change in {
           "undated_book": lambda s: s["ledger_book"].update(event_time=None),
           "future_book": lambda s: s["ledger_book"].update(event_time="2027-03-01T00:00:00Z"),
           "initial_cash": lambda s: s["ledger_book"]["account_facts"].update(initial_cash=1_010_000.0),
           "cash": lambda s: s["ledger_book"]["account_facts"].update(cash=1.0),
           "live_book": lambda s: s["ledger_book"].update(paper_account={"deployment_mode": "live"}),
           "binding": lambda s: s["ledger_book"].update(binding_id="x") or s.update(binding_id="rb-elsewhere"),
       }.items()},
}


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("name", list(_UNPROVEN))
def test_close_pause_excludes_an_unproven_book_whatever_the_heartbeat_age(name, alive_at):
    store = _ClosePauseStore()
    _UNPROVEN[name](alive_at)(store)
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 2
    assert group["value"] == pytest.approx(_CLOSE_PNL["close-b"] + _CLOSE_PNL["close-c"])
    assert pulse["summary"]["total_pnl"] is None


@pytest.mark.parametrize("alive_at, positions, covered", [
    (_HEARTBEATS[0], (), 3), (_HEARTBEATS[1], (), 3), (_HEARTBEATS[1], ("2330",), 3),
    (_HEARTBEATS[0], ("2330",), 2),
], ids=["stale_flat", "fresh_flat", "fresh_open", "stale_open"])
def test_close_pause_sums_a_proven_book(alive_at, positions, covered):
    store = _ClosePauseStore()
    _close_projected_events(alive_at, positions=positions)(store)
    assert bool(store.summaries["rt-close-a"]["position_count"]) == bool(positions)
    pulse = _close_pulse(store)
    assert sum(g["covered_runtime_count"] for g in pulse["summary"]["pnl_groups"]) == covered
    assert pulse["summary"]["total_pnl"] == (pytest.approx(sum(_CLOSE_PNL.values())) if covered == 3 else None)


def _close_attempt(status, at="2026-12-29T05:29:50Z", **details):
    """A state snapshot reporting the runtime's latest valuation attempt."""
    return {"event_type": "runtime_state_snapshot", "created_at": at, "metrics": {"state_snapshot": 1},
            "metadata": {"performance_telemetry": {"status": status, "attempted_at": at, **details}}}


_FAILED_ATTEMPTS = {
    "flat_invalid_ledger": ((), _close_attempt("invalid_ledger", code="performance_ledger_load_failed")),
    "flat_invalid_drawdown": ((), _close_attempt("invalid_drawdown_series")),
    "open_marks_unavailable": (("2330",), _close_attempt(
        "marks_unavailable", code="missing_market_marks", missing_symbols=["2330.TW"], fill_count=2)),
}


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("name", list(_FAILED_ATTEMPTS))
def test_close_pause_keeps_an_unresolved_valuation_failure_out_of_the_total(name, alive_at):
    positions, failed = _FAILED_ATTEMPTS[name]
    store = _ClosePauseStore()
    _close_projected_events(alive_at, failed, positions=positions)(store)
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 2
    assert group["value"] == pytest.approx(1316.522438)
    assert pulse["summary"]["total_pnl"] is None
    row = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")
    # The last valued sample stays readable with its own time; it is just not current proof.
    assert row["telemetry_summary"]["metrics"]["pnl"] == pytest.approx(_CLOSE_PNL["close-a"])
    assert row["performance_context"]["pnl_at"] == "2026-12-29T05:29:00Z"
    assert "pnl_carry_basis" not in row["performance_context"]


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
def test_close_pause_sums_a_book_valued_after_a_failed_attempt(alive_at):
    store = _ClosePauseStore()
    _close_projected_events(
        alive_at, _FAILED_ATTEMPTS["flat_invalid_ledger"][1],
        _close_attempt("emitted", at="2026-12-29T05:29:55Z"))(store)
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


def _close_edit_holding(**changes):
    def change(summary):
        summary["positions"][0].update(changes)
    return change


@pytest.mark.parametrize("change, covered", [
    (_close_edit_holding(market_value=None), 2),
    (_close_edit_holding(market_value=1.0), 2),
    (lambda s: s.update(positions=[]), 2),
    (_close_edit_holding(mark_source_ref=None), 2),
    (_close_edit_holding(mark_as_of=None), 2),
    (_close_edit_holding(mark_lineage=None), 2),
    (_close_edit_holding(mark_observed_at=None), 2),
    (_close_edit_holding(kind="stock_future"), 2),
    (_close_edit_holding(multiplier=100.0), 2),
    (_close_edit_holding(multiplier=None), 2),
], ids=["unmarked", "mark_disagrees_with_equity", "holding_not_listed", "no_mark_source", "undated_mark",
        "no_mark_lineage", "no_mark_receipt", "kind_not_booked", "multiplier_not_booked", "no_multiplier"])
def test_close_pause_sums_an_open_book_only_with_every_holding_valued(change, covered):
    store = _ClosePauseStore()
    _close_then(partial(_close_projected_events, positions=("2330",)), _HEARTBEATS[1], change)(store)
    group, = _close_pulse(store)["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == covered


def test_close_pause_newer_quote_cannot_vouch_for_an_older_valuation(tmp_path, monkeypatch):
    quote = {"event_type": "drawdown_snapshot", "created_at": "2026-12-29T05:30:00Z", "metrics": {"drawdown": 0.0},
             "metadata": {"mark_refs": [_close_mark("2330.TW", "2026-12-29")]}}
    store = _ClosePauseStore()
    _close_projected_events(_HEARTBEATS[1], quote, positions=("2330",), closed=False,
                            read=_close_listed(tmp_path, monkeypatch))(store)
    holding, = store.summaries["rt-close-a"]["positions"]
    assert holding["mark_as_of"] == "2026-12-29T05:30:00Z"
    _close_assert_only_flat_books_summed(store)


def test_close_pause_market_value_must_be_quantity_times_multiplier_times_quote():
    def requoted(summary):
        summary["positions"][0]["mark_price"] = 2100.0
        _close_sample_refs(lambda refs: refs[0].update(price=2100.0))(summary)

    store = _ClosePauseStore()
    _close_then(partial(_close_projected_events, positions=("2330",)), _HEARTBEATS[1], requoted)(store)
    holding, = store.summaries["rt-close-a"]["positions"]
    assert (holding["quantity"], holding["mark_price"], holding["market_value"]) == (10.0, 2100.0, 22000.0)
    _close_assert_only_flat_books_summed(store)


@pytest.mark.parametrize("change, covered", [
    (lambda s: None, 3),
    (_close_edit_holding(average_price=None), 2),
    (_close_edit_holding(market_value=2200.0), 2),
    (_close_edit_holding(multiplier=1.0, market_value=2200.0), 2),
], ids=["consistent", "no_entry", "value_without_multiplier", "multiplier_not_booked"])
def test_close_pause_sums_an_open_future_by_its_gain_over_entry(change, covered):
    store = _ClosePauseStore()
    _close_then(partial(_close_projected_events, positions=("2330",), booked=_CLOSE_FUTURE),
                _HEARTBEATS[1], change)(store)
    group, = _close_pulse(store)["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == covered


def _close_assert_only_flat_books_summed(store):
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 2
    assert group["value"] == pytest.approx(1316.522438)
    assert pulse["summary"]["total_pnl"] is None


def _close_booked(change):
    def apply(summary):
        change(summary["ledger_book"]["account_facts"]["positions"])
    return apply


def _close_sample_refs(change):
    def apply(summary):
        change(max(summary["quarter_equity_observations"], key=lambda o: o["as_of"])["mark_refs"])
    return apply


@pytest.mark.parametrize("change", [
    _close_booked(lambda rows: rows.append(dict(rows[0], instrument_id="eq:2317", symbol="2317.TW"))),
    _close_booked(lambda rows: rows[0].update(quantity=100.0)),
    _close_booked(lambda rows: rows[0].update(quantity=None)),
    _close_booked(lambda rows: rows.append(dict(rows[0]))),
    _close_sample_refs(lambda refs: refs[0].update(source_ref="quote:other")),
    _close_sample_refs(lambda refs: refs[0].update(price=2100.0)),
    _close_sample_refs(lambda refs: refs[0].update(as_of="2026-12-28T05:30:00Z")),
    _close_sample_refs(lambda refs: refs[0].update(symbol="2317.TW")),
    _close_sample_refs(lambda refs: refs.clear()),
], ids=["extra_booked_position", "booked_quantity", "unknown_quantity", "duplicate_booked_row",
        "valued_source", "valued_price", "valued_time", "valued_symbol", "valued_without_marks"])
def test_close_pause_open_book_must_match_holdings_and_valuation_one_to_one(change):
    store = _ClosePauseStore()
    _close_then(partial(_close_projected_events, positions=("2330",)), _HEARTBEATS[1], change)(store)
    _close_assert_only_flat_books_summed(store)


@pytest.mark.parametrize("carried", [False, True], ids=["pure_active", "beside_carried_books"])
def test_active_binding_uses_the_book_proof_only_beside_a_carried_book(carried):
    store = _ClosePauseStore()
    _close_refusal(_HEARTBEATS[1])(store)
    for binding in store.runtime_bindings[:1 if carried else 3]:
        binding["status"] = "active"
    row = next(r for r in _close_pulse(store)["runtime_rows"] if r["persona_id"] == "close-a")
    assert ("pnl_comparison" in row["performance_context"]["metric_reasons"]) is carried


def _close_admission(**changes):
    def apply(store):
        store.runtime_bindings[0]["metadata"]["session_admission"].update(changes)
    return apply


def _close_book_binding(booked_by, lineage):
    def apply(store):
        summary = store.summaries["rt-close-a"]
        summary["ledger_book"]["binding_id"] = booked_by
        summary["ledger_book"]["account_facts"]["binding_lineage"] = lineage
        summary["paper_account_lineage_binding_ids"] = lineage
    return apply


def _close_rollback_keeps_predecessor_book(store):
    """rb-old publishes revision 5; its replacement's revision 4 never displaces that book."""
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import facts, heartbeat

    pnl = _CLOSE_PNL["close-a"]
    cash, sample = _close_valuation(pnl)
    projection = RuntimeSummaryProjectionStore(None)
    for number, (binding, revision, lineage) in enumerate(
            [("rb-old", 5, ("rb-old",)), ("rb-close-a", 4, ("rb-old", "rb-close-a"))]):
        at = f"2026-12-29T05:{28 + number}:00Z"
        published = facts(revision, cash=cash, rows=(), binding_lineage=lineage)
        published.update(fill_count=2, total_costs=0.0, realized_pnl=pnl)
        beat = heartbeat(published, n=number, binding=binding, at=at)
        beat.update(runtime_id="rt-close-a", capital_pool_id="pool-close-a", tenant_id="pantheon-dev",
                    rollback_parent="rb-old" if number else None, binding_effective_at=at)
        projection.project_event(beat)
        projection.project_event({**beat, "event_id": f"valuation-{number}", "event_type": "pnl_snapshot",
                                  "pnl_as_of": at, **sample})
    served = projection.get("rt-close-a", now=datetime.fromisoformat("2026-12-29T06:13:00+00:00"))
    assert served["binding_id"] == "rb-close-a" and served["ledger_book"]["binding_id"] == "rb-old"
    store.summaries["rt-close-a"] = served


@pytest.mark.parametrize("break_one", [
    _close_open_book,
    _close_book_binding("rb-old", ["rb-old"]),
    _close_book_binding("rb-old", None),
    _close_book_binding("rb-close-a", ["rb-old"]),
    _close_book_binding("rb-old", ["rb-close-a"]),
    _close_book_binding(None, ["rb-close-a"]),
    _close_book_binding("rb-close-a", "rb-close-a"),
    _close_rollback_keeps_predecessor_book,
    lambda store: store.runtime_bindings[0].update(status="pending_pause"),
    _close_set("_counted_fill_ahead", "unknown"),
    _close_set("_counted_fill_ahead", 1),
    _close_set("_counted_fill_ahead", "-1"),
    _close_set("_counted_fill_through", "unknown"),
    _close_set("_counted_fill_through", -1),
    _close_set("executed_trade_count", "unknown"),
    _close_set("ledger_fill_count", 2.5),
    _close_set("_fills_since_book", [[]]),
    _close_set("_fills_since_book", [["3", "2330", 1.0]]),
    _close_set("_fills_since_book", {}),
    _close_set("_fills_since_book", [None]),
    _close_set("last_fill", "unknown"),
    _close_set("ledger_book", None),
    _close_set("position_count", None),
    _close_set("positions_source", "heartbeat"),
    _close_set("pnl", 1.0),
    _close_set("pnl_definition", "net_ledger_pnl"),
    _close_admission(reason_code="operator_request"),
    _close_admission(resumed_at="2026-12-29T06:00:00Z"),
    lambda store: store.runtime_bindings[0].update(status="active"),
    _close_set("tenant_id", "other"),
    lambda store: store.summaries["rt-close-a"].update(binding_id="rb-elsewhere", runtime_binding_id="rb-elsewhere"),
    lambda store: store.summaries.pop("rt-close-a"),
    _close_set("pnl_currency", "USD"),
    _close_refused_history_only,
    _close_book_capital(1_010_000.0),
    _close_book_capital(None),
    _close_book_capital(1_010_000.0, history_only=True),
    _close_set_book("paper_account", {"tenant_id": "pantheon-dev", "deployment_mode": "live"}),
    _close_fill_after_book("2026-12-29T05:29:50Z"),
    _close_fill_after_book("2026-12-29T05:29:00Z"),
    _close_fill_after_book("2026-12-29T05:29:50Z", ledger_fill_count=None),
    _close_set("binding_id", "rb-elsewhere"),
    _close_set_book("binding_id", "rb-elsewhere"),
], ids=["open_book", "predecessor_book", "predecessor_book_no_lineage", "lineage_without_current",
        "lineage_without_book_binding", "unbound_book", "malformed_lineage", "rollback_predecessor_book",
        "pending_pause", "ahead_not_hex", "ahead_not_text", "ahead_negative", "through_not_count",
        "through_negative", "executed_not_count", "ledger_fills_fraction", "empty_fill_row",
        "fill_count_not_number", "fill_rows_not_list", "fill_row_not_list", "last_fill_not_record", "no_book", "unknown_positions", "unpublished_book", "unreconciled_pnl",
        "other_definition", "operator_pause", "resumed", "active_but_stale",
        "wrong_tenant", "wrong_binding", "no_telemetry", "other_currency", "refused_history_only",
        "book_capital_mismatch", "book_capital_missing", "book_capital_mismatch_history_only",
        "non_paper_book", "uncovered_newer_fill", "uncovered_same_time_fill", "unnumbered_newer_fill",
        "contradictory_binding_fields", "book_outside_binding"])
def test_close_pause_keeps_an_unproven_book_out_of_the_total(break_one):
    store = _ClosePauseStore()
    break_one(store)
    pulse = _close_pulse(store)
    row = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")
    assert pulse["summary"]["total_pnl"] is None
    twd = [g for g in pulse["summary"]["pnl_groups"] if g["currency"] == "TWD"]
    assert sum(g["covered_runtime_count"] for g in twd) == 2
    if row["performance_context"].get("pnl_currency") != "USD":
        assert "pnl_carry_basis" not in row["performance_context"]
        group, = twd
        assert group["value"] == pytest.approx(1316.522438)


def _close_b_binding(store):
    return next(b for b in store.runtime_bindings if b["persona_id"] == "close-b")


def _close_b_sample(store):
    return store.summaries["rt-close-b"]["quarter_equity_observations"][-1]


def _tie_close_b_sample(store, index, **change):
    samples = store.summaries["rt-close-b"]["quarter_equity_observations"]
    samples.insert(len(samples) if index is None else index, {**samples[-1], **change})


def _close_b_account(store):
    return store.summaries["rt-close-b"]["ledger_book"]["paper_account"]


def _close_b_stand_in_trades(total, *, nested=False):
    """No ledger_fill_count: the supplied total_trades is the count readers show."""
    def apply(store):
        summary = store.summaries["rt-close-b"]
        summary.pop("ledger_fill_count")
        (summary.setdefault("metrics", {}) if nested else summary)["total_trades"] = total
    return apply


def _close_b_book_facts(store):
    return store.summaries["rt-close-b"]["ledger_book"]["account_facts"]


def _close_b_start_after_last_fill(store):
    summary = store.summaries["rt-close-b"]
    summary["last_fill"]["at"] = "2026-12-29T02:00:00Z"
    summary["pnl_period_start_at"] = _close_b_sample(store)["period_start_at"] = "2026-12-29T02:00:01Z"


@pytest.mark.parametrize("contradict", [
    lambda store: store.summaries["rt-close-b"].update(ledger_cash_fill_count=3),
    lambda store: _close_b_binding(store).update(deployment_mode="live"),
    lambda store: store.summaries["rt-close-b"].update(currency="TWD", ledger_currency="USD"),
    lambda store: store.summaries["rt-close-b"].pop("ledger_cash_fill_count"),
    lambda store: store.summaries["rt-close-b"].pop("ledger_cash"),
    lambda store: store.summaries["rt-close-b"].update(ledger_cash_fill_count=2.0),
    lambda store: store.summaries["rt-close-b"].update(deployment_mode="live"),
    lambda store: store.summaries["rt-close-b"]["last_fill"].update(at="2026-12-29T03:01:00Z"),
    lambda store: store.summaries["rt-close-b"].update(ledger_cash=1),
    lambda store: store.summaries["rt-close-b"].update(cash=1),
    lambda store: store.summaries["rt-close-b"].update(account_facts={"cash": 1}),
    lambda store: store.summaries["rt-close-b"].update(metrics={"cash": 1}),
    lambda store: _close_b_sample(store).update(cash="unknown"),
    lambda store: _close_b_sample(store).update(ledger_cash=1),
    lambda store: _close_b_sample(store).update(portfolio_value=1),
    lambda store: _close_b_sample(store).update(currency="TWD", pnl_currency="USD"),
    lambda store: store.summaries["rt-close-b"]["ledger_book"]["account_facts"].update(currency="USD"),
    lambda store: _tie_close_b_sample(store, 0, cash=1),
    lambda store: _tie_close_b_sample(store, None, cash=1),
    lambda store: store.summaries["rt-close-b"].update(ledger_cash_as_of="2099-01-01T00:00:00Z"),
    lambda store: store.summaries["rt-close-b"].update(ledger_cash_as_of="invalid"),
    _close_b_start_after_last_fill,
    lambda store: store.summaries["rt-close-b"].update(_counted_fill_total=9),
    lambda store: store.summaries["rt-close-b"].update(executed_trade_count=1),
    lambda store: store.summaries["rt-close-b"]["ledger_book"]["account_facts"].update(total_costs="invalid"),
    lambda store: store.summaries["rt-close-b"]["ledger_book"]["account_facts"].update(realized_pnl="invalid"),
    lambda store: _close_b_binding(store).update(deploymentStage="live"),
    lambda store: store.summaries["rt-close-b"].update(deploymentStage="live"),
    lambda store: _close_b_binding(store).update(deployment_mode=False),
    lambda store: store.summaries["rt-close-b"].update(deployment_mode=False),
    lambda store: store.summaries["rt-close-b"].update(ledger_fill_count=1),
    lambda store: store.summaries["rt-close-b"].update(ledger_fill_count=0),
    _close_b_stand_in_trades(3),
    _close_b_stand_in_trades(1),
    _close_b_stand_in_trades(3, nested=True),
    _close_b_stand_in_trades(2.0),
    _close_b_stand_in_trades(2.0, nested=True),
    lambda store: _close_b_book_facts(store).update(total_costs=1),
    lambda store: _close_b_book_facts(store).update(realized_pnl=0),
    lambda store: _close_b_sample(store).update(deployment_mode="live"),
    lambda store: _close_b_sample(store).update(deployment_stage="live"),
    lambda store: _close_b_account(store).update(deployment_stage="live"),
    lambda store: _tie_close_b_sample(store, 0, deploymentStage="live"),
    lambda store: _tie_close_b_sample(store, None, deploymentStage="live"),
    lambda store: _close_b_account(store).update(currency="USD"),
    lambda store: _close_b_account(store).update(base_currency="USD"),
    lambda store: store.summaries["rt-close-b"].update(equity=1),
], ids=["cash_fill_count", "deployment_mode", "currency", "cash_without_count", "count_without_cash",
        "float_cash_count", "raw_mode", "fill_after_valuation", "ledger_cash", "raw_cash",
        "raw_facts_cash", "raw_metrics_cash", "sample_cash", "sample_ledger_cash", "sample_value",
        "sample_currency", "book_currency", "tied_sample_first", "tied_sample_last",
        "cash_seen_after_book", "cash_seen_invalid", "start_after_last_fill", "counted_total_above_book",
        "executed_below_book", "invalid_total_costs", "invalid_realized_pnl",
        "binding_camel_stage", "raw_camel_stage", "binding_mode_false", "raw_mode_false",
        "served_count_below_book", "served_count_zero", "stand_in_trades_above_book",
        "stand_in_trades_below_book", "stand_in_metric_trades_above_book", "stand_in_trades_float",
        "stand_in_metric_trades_float", "flat_costs_not_in_pnl", "flat_realized_not_in_pnl",
        "sample_mode_live", "sample_stage_live", "account_stage_live", "tied_stage_first",
        "tied_stage_last", "account_currency", "account_base_currency", "raw_equity"])
@pytest.mark.parametrize("alive_at", ["2026-12-29T05:30:00Z", "2026-12-29T06:12:30Z"], ids=["expired", "fresh"])
def test_close_pause_excludes_a_self_contradicting_book(contradict, alive_at, tmp_path):
    store = _ClosePauseStore()
    store.summaries = {f"rt-{n}": _close_summary(n, pnl, alive_at=alive_at) for n, pnl in _CLOSE_PNL.items()}
    contradict(store)
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert pulse["summary"]["total_pnl"] is None
    assert group["covered_runtime_count"] == 2
    assert group["value"] == pytest.approx(16072.837509)
    assert not any(r.get("ranking_eligible") for r in pulse["rankings"] if r["persona_id"] == "close-b")
    ranked = {i["persona_id"]: i for i in _close_ranking(store, tmp_path)["items"]}
    assert ranked["close-b"]["eligible"] is False and ranked["close-b"]["rank"] is None


_CLOSE_STAGE_FIELDS = ("deployment_stage", "deployment_mode", "deploymentStage")


def _claim_close_b_stage(alive_at, claims):
    store = _ClosePauseStore()
    store.summaries = {f"rt-{n}": _close_summary(n, pnl, alive_at=alive_at) for n, pnl in _CLOSE_PNL.items()}
    for target, field, value in claims:
        record = _close_b_binding(store) if target == "binding" else store.summaries["rt-close-b"]
        record.pop(field, None) if value is _OMITTED else record.update({field: value})
    return _close_pulse(store)["summary"]


_OMITTED = object()


def _paper_subtotal(summary):
    return sum(g["value"] or 0 for g in summary["pnl_groups"] if g["stage"] == "paper")


# A binding's deployment_stage is read by scope admission, ahead of the paused proof:
# it decides which stage (if any) the binding belongs to, and so what total_pnl covers.


@pytest.mark.parametrize("value", ["live", False, 0, " ", "unknown"], ids=["live", "false", "zero", "blank", "unknown"])
@pytest.mark.parametrize("field", _CLOSE_STAGE_FIELDS)
@pytest.mark.parametrize("target", ["binding", "raw"])
@pytest.mark.parametrize("alive_at", ["2026-12-29T05:30:00Z", "2026-12-29T06:12:30Z"], ids=["expired", "fresh"])
def test_close_pause_refuses_a_stage_claim_other_than_paper(alive_at, target, field, value):
    summary = _claim_close_b_stage(alive_at, [(target, field, value)])
    assert _paper_subtotal(summary) == pytest.approx(16072.837509)
    if (target, field) != ("binding", "deployment_stage"):
        assert summary["total_pnl"] is None


@pytest.mark.parametrize("field,value", [
    (field, value) for field in _CLOSE_STAGE_FIELDS
    for value in ("paper", " Paper ", "paper_running", None, "", _OMITTED)
    # Admission and record matching compare deployment_stage literally (see the evidence residuals).
    if not (field == "deployment_stage" and value in (" Paper ", "paper_running"))
], ids=lambda v: "omitted" if v is _OMITTED else repr(v))
@pytest.mark.parametrize("target", ["binding", "raw"])
@pytest.mark.parametrize("alive_at", ["2026-12-29T05:30:00Z", "2026-12-29T06:12:30Z"], ids=["expired", "fresh"])
def test_close_pause_sums_a_book_whose_stage_claim_is_paper_or_omitted(alive_at, target, field, value):
    summary = _claim_close_b_stage(alive_at, [(target, field, value)])
    assert summary["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("other", ["live", False], ids=["live", "false"])
@pytest.mark.parametrize("raw_field", _CLOSE_STAGE_FIELDS)
@pytest.mark.parametrize("binding_field", _CLOSE_STAGE_FIELDS)
@pytest.mark.parametrize("alive_at", ["2026-12-29T05:30:00Z", "2026-12-29T06:12:30Z"], ids=["expired", "fresh"])
def test_close_pause_checks_every_stage_claim_of_binding_and_summary(alive_at, binding_field, raw_field, other):
    for binding_value, raw_value in (("paper", other), (other, "paper")):
        summary = _claim_close_b_stage(
            alive_at, [("binding", binding_field, binding_value), ("raw", raw_field, raw_value)])
        assert _paper_subtotal(summary) == pytest.approx(16072.837509)
        if (binding_field, binding_value) != ("deployment_stage", other):
            assert summary["total_pnl"] is None


@pytest.mark.parametrize("field", ["pnl_currency", "currency", "ledger_currency"])
def test_close_pause_sums_a_book_naming_one_currency(field):
    store = _ClosePauseStore()
    store.summaries["rt-close-b"][field] = "TWD"
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


def test_close_pause_sums_a_book_whose_supplied_claims_all_agree():
    store = _ClosePauseStore()
    summary, sample = store.summaries["rt-close-b"], _close_b_sample(store)
    cash, currency = summary["ledger_book"]["account_facts"]["cash"], "TWD"
    seen_at = datetime.fromisoformat(summary["ledger_book"]["event_time"].replace("Z", "+00:00"))
    summary.update(deployment_mode="paper", cash=cash, metrics={"cash": cash, "currency": currency},
                   account_facts={"cash": cash, "currency": currency},
                   ledger_cash_as_of=(seen_at - timedelta(seconds=1)).isoformat())
    sample.update(cash=cash, ledger_cash=cash, portfolio_value=sample["equity"], pnl_currency=currency,
                  deployment_mode="paper", deployment_stage="paper_running")
    _close_b_account(store).update(deployment_stage="paper", currency=currency, base_currency=currency)
    summary["equity"] = sample["equity"]
    _tie_close_b_sample(store, None)
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("change", [
    lambda s: s.pop("ledger_fill_count"),
    lambda s: (s.pop("ledger_fill_count"), s.pop("total_trades", None), s.pop("executed_trade_count", None)),
    lambda s: s.update(_counted_fill_total=1, _counted_fill_through=0, _counted_fill_ahead="1"),
], ids=["stand_in_trades_match", "no_served_count", "fewer_counted_events"])
@pytest.mark.parametrize("alive_at", ["2026-12-29T05:30:00Z", "2026-12-29T06:12:30Z"], ids=["expired", "fresh"])
def test_close_pause_sums_a_book_whose_served_counts_do_not_contradict_it(alive_at, change):
    store = _ClosePauseStore()
    store.summaries = {f"rt-{n}": _close_summary(n, pnl, alive_at=alive_at) for n, pnl in _CLOSE_PNL.items()}
    change(store.summaries["rt-close-b"])
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("nested", [False, True], ids=["raw", "metrics"])
@pytest.mark.parametrize("total,covered", [(1, 1), (True, 0), (1.0, 0)], ids=["int", "bool", "float"])
def test_close_pause_stand_in_trade_count_must_be_an_integer(total, covered, nested):
    """A one-fill book, where True == 1 would pass an equality check alone."""
    store = _ClosePauseStore()
    summary = store.summaries["rt-close-b"]
    summary["ledger_book"]["account_facts"]["fill_count"] = summary["ledger_cash_fill_count"] = 1
    for sample in summary["quarter_equity_observations"]:
        sample["fill_count"] = 1
    for key in ("ledger_fill_count", "executed_trade_count", "total_trades",
                "_counted_fill_through", "_counted_fill_total", "_counted_fill_ahead", "_fills_since_book"):
        summary.pop(key, None)
    (summary.setdefault("metrics", {}) if nested else summary)["total_trades"] = total
    group, = _close_pulse(store)["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 2 + covered


@pytest.mark.parametrize("change", [
    lambda facts: facts.update(total_costs=1, realized_pnl=facts["realized_pnl"] + 1),
    lambda facts: facts.update(total_costs=0, realized_pnl=facts["realized_pnl"] + 4e-6),
    lambda facts: facts.pop("total_costs"),
    lambda facts: facts.pop("realized_pnl"),
], ids=["costs_netted", "within_precision", "no_total_costs", "no_realized_pnl"])
def test_close_pause_sums_a_flat_book_whose_realized_and_costs_do_not_contradict_it(change):
    store = _ClosePauseStore()
    change(_close_b_book_facts(store))
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


def test_close_pause_sums_a_book_publishing_no_ledger_cash_pair():
    store = _ClosePauseStore()
    summary = store.summaries["rt-close-b"]
    summary["cash"] = summary.pop("ledger_cash")
    summary.pop("ledger_cash_fill_count")
    summary.pop("ledger_cash_as_of", None)
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("booked_by", ["rb-close-a", "rb-old"], ids=["current_book", "covered_predecessor"])
def test_close_pause_sums_a_book_whose_lineage_covers_both_bindings(booked_by):
    store = _ClosePauseStore()
    _close_book_binding(booked_by, ["rb-old", "rb-close-a"])(store)
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


def _close_bare_record(store):
    store.summaries["rt-close-a"] = {
        "runtime_id": "rt-close-a", "state": "degraded", "collected_at": "2026-12-29T05:30:00Z"}


def _close_record(**changes):
    def apply(store):
        store.summaries["rt-close-a"].update(changes)
    return apply


def _close_dated(at):
    return _close_record(**dict.fromkeys(
        ("collected_at", "bucket_start", "timestamp", "updated_at", "created_at"), at))


_OTHER_BINDING = {"binding_id": "different", "runtime_binding_id": "different"}


@pytest.mark.parametrize("break_one", [
    _close_bare_record,
    _close_record(tenant_id=None),
    _close_record(tenant_id="other"),
    _close_record(runtime_id="rt-elsewhere"),
    _close_record(binding_id=None, runtime_binding_id=None),
    _close_record(**_OTHER_BINDING, paper_account_lineage_binding_ids=["rb-close-a"]),
    _close_record(**_OTHER_BINDING, paper_account_lineage_binding_ids=["different"]),
    _close_record(binding_id="rb-elsewhere"),
    _close_dated(None),
    _close_dated("2027-03-01T00:00:00Z"),
    lambda store: store.summaries.pop("rt-close-a"),
], ids=["bare", "no_tenant", "wrong_tenant", "wrong_runtime", "no_binding", "outside_lineage",
        "lineage_without_row_binding", "contradictory_binding_fields", "undated", "future", "no_telemetry"])
def test_ranking_cites_no_unverifiable_exclusion_evidence(break_one, tmp_path):
    store = _ClosePauseStore()
    break_one(store)
    items = {i["persona_id"]: i for i in _close_ranking(store, tmp_path)["items"]}
    assert set(items) == set(_CLOSE_PNL)
    assert not items["close-a"]["evidence_refs"]
    assert items["close-a"]["eligible"] is False and items["close-a"]["rank"] is None
    assert [r["ref_id"] for r in items["close-b"]["evidence_refs"]] == ["telemetry-summary:rt-close-b"]


def test_close_pause_carries_a_book_that_covers_the_last_fill():
    """Hosted shape: every fill counted, an earlier last_fill and no fills since the book."""
    store = _ClosePauseStore()
    for name in _CLOSE_PNL:
        summary = store.summaries[f"rt-{name}"]
        assert summary["ledger_fill_count"] == summary["ledger_book"]["account_facts"]["fill_count"]
        summary.update(runtime_binding_id=f"rb-{name}", _fills_since_book=[],
                       last_fill={"symbol": "2330", "at": summary["pnl_at"]})
        summary["ledger_book"]["paper_account"] = {"tenant_id": "pantheon-dev", "deployment_mode": "paper"}
    assert _close_pulse(store)["summary"]["total_pnl"] is not None


def test_ranking_cites_a_summary_from_the_same_binding_lineage(tmp_path):
    store = _ClosePauseStore()
    _close_record(**_OTHER_BINDING, paper_account_lineage_binding_ids=["rb-close-a", "different"])(store)
    items = {i["persona_id"]: i for i in _close_ranking(store, tmp_path)["items"]}
    assert [r["ref_id"] for r in items["close-a"]["evidence_refs"]] == ["telemetry-summary:rt-close-a"]


def _close_fill(sequence):
    return {"event_type": "paper_fill_simulated", "created_at": f"2026-12-29T05:{19 + sequence}:00Z",
            "metadata": {"symbol": "2330.TW", "currency": "TWD", "ledger_fill_count": sequence},
            "metrics": {"fill_quantity": 100.0, "fill_price": 100.0, "action": "sell" if sequence == 2 else "buy"}}


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("sequences, covered", [
    ((1, 2), 3), ((1, 2, 3), 2), ((3,), 2),
], ids=["all_covered", "more_fills_than_book", "later_sequence_than_book"])
def test_close_pause_requires_the_first_book_to_cover_earlier_fills(alive_at, sequences, covered):
    """Fills delivered before the first book leave no ``_fills_since_book`` to compare."""
    store = _ClosePauseStore()
    _close_projected_events(alive_at, fills=[_close_fill(n) for n in sequences])(store)
    summary = store.summaries["rt-close-a"]
    assert summary["executed_trade_count"] == max(len(sequences), 2) and summary["ledger_fill_count"] == 2
    assert not summary.get("_fills_since_book") and summary["last_fill"]["at"] < summary["ledger_book"]["event_time"]
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == covered
    expected = sum(_CLOSE_PNL.values()) if covered == 3 else 1316.522438
    assert group["value"] == pytest.approx(expected)
    assert pulse["summary"]["total_pnl"] == (pytest.approx(expected) if covered == 3 else None)


@pytest.mark.parametrize("break_one", [
    lambda store: store.summaries.pop("rt-close-a"),
    _close_record(tenant_id="other"),
    _close_record(binding_id="rb-elsewhere", runtime_binding_id="rb-elsewhere"),
], ids=["no_telemetry", "wrong_tenant", "wrong_binding"])
def test_close_pause_fresh_peers_are_not_a_total_without_a_usable_summary(break_one):
    store = _ClosePauseStore()
    for name in ("close-b", "close-c"):
        store.summaries[f"rt-{name}"] = _close_summary(name, _CLOSE_PNL[name], alive_at=_HEARTBEATS[1])
    break_one(store)
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 2
    assert group["value"] == pytest.approx(1316.522438)
    assert pulse["summary"]["total_pnl"] is None


def _close_later_valuation(at, *, metrics=None, metadata=None):
    """A further owner valuation reporting close-a's numbers, altered as given."""
    _, sample = _close_valuation(_CLOSE_PNL["close-a"])
    return {"event_type": "pnl_snapshot", "created_at": at, "pnl_as_of": at,
            "metrics": {**sample["metrics"], **(metrics or {})},
            "metadata": {**sample["metadata"], **(metadata or {})}}


_USD_VALUATION = _close_later_valuation("2026-12-29T05:29:20Z", metrics={"pnl_currency": "USD"})


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("events", [
    (_USD_VALUATION, _close_later_valuation(
        "2026-12-29T05:29:50Z", metadata={"valuation_method": "net_ledger_pnl"})),
    (_close_later_valuation("2026-12-29T05:29:50Z", metadata={"valuation_method": "net_ledger_pnl"}),),
    (_close_later_valuation("2026-12-29T05:29:50Z", metrics={"portfolio_value": 999.0}),),
], ids=["usd_then_other_method", "other_method", "rejected_equity"])
def test_close_pause_refuses_a_row_mixed_from_different_valuations(alive_at, events):
    store = _ClosePauseStore()
    _close_projected_events(alive_at, *events)(store)
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert (group["currency"], group["covered_runtime_count"]) == ("TWD", 2)
    assert group["value"] == pytest.approx(1316.522438)
    assert pulse["summary"]["total_pnl"] is None


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
def test_close_pause_sums_a_newer_valuation_that_is_wholly_accepted(alive_at):
    store = _ClosePauseStore()
    _close_projected_events(alive_at, _close_later_valuation("2026-12-29T05:29:50Z"))(store)
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("counts, covered", [
    ((1, 2), 2), ((2, 1), 2), ((None, 2), 2), ((2, None), 2), ((2, 2), 3),
])
def test_close_pause_checks_every_latest_valuation_fill_count(alive_at, counts, covered):
    """Valuations sharing the latest time cannot be settled by their arrival order."""
    store = _ClosePauseStore()
    _close_projected_events(alive_at, *[
        _close_later_valuation("2026-12-29T05:29:50Z", metrics={"fill_count": n}) for n in counts])(store)
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == covered
    if covered == 2:
        assert group["value"] == pytest.approx(1316.522438)
        assert pulse["summary"]["total_pnl"] is None
    else:
        assert pulse["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


def _close_edit_sample(**changes):
    def apply(store):
        _close_history_only(store, "close-a")
        summary = store.summaries["rt-close-a"]
        sample, = summary["quarter_equity_observations"]
        sample.update(changes)
        summary["paper_account_lineage_binding_ids"] = [sample["binding_id"]]
    return apply


@pytest.mark.parametrize("change", [
    _close_edit_sample(binding_id="rb-old"),
    _close_edit_sample(binding_id=None),
    _close_edit_sample(runtime_id="rt-elsewhere"),
], ids=["predecessor_outside_book_lineage", "unbound", "other_runtime"])
def test_close_pause_requires_the_valuation_to_belong_to_the_book(change):
    store = _ClosePauseStore()
    change(store)
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 2
    assert pulse["summary"]["total_pnl"] is None


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("flag", ["is_stale", "stale"])
@pytest.mark.parametrize("positions", [(), ("2330",)], ids=["flat", "open"])
def test_close_pause_honours_an_explicit_stale_flag(alive_at, flag, positions):
    """A flagged flat book carries as stale; a flagged open book is not summed."""
    store = _ClosePauseStore()
    _close_projected_events(alive_at, positions=positions)(store)
    store.summaries["rt-close-a"][flag] = True
    pulse = _close_pulse(store)
    row = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")
    assert row["performance_context"]["source_status"] == "stale"
    assert sum(g["covered_runtime_count"] for g in pulse["summary"]["pnl_groups"]) == (2 if positions else 3)
    assert (pulse["summary"]["total_pnl"] is None) is bool(positions)


def _close_sample_currency(value):
    """The retained valuation itself names ``value`` as its currency."""
    def change(summary):
        for sample in summary["quarter_equity_observations"]:
            sample["currency"] = value
    return change


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("currencies, change, covered", [
    (("TWD", "TWD"), None, 3),
    ((None, "TWD"), None, 3),
    ((None, None), None, 2),
    (("TWD", "USD"), None, 2),
    (("TWD", "TWD"), _close_sample_currency("TWD"), 3),
    (("TWD", "TWD"), _close_sample_currency("USD"), 2),
    (("TWD", "TWD"), _close_sample_currency(""), 2),
    (("TWD", "TWD"), _close_sample_currency("XXX"), 2),
    ((None, None), _close_sample_currency("TWD"), 3),
], ids=["ledger_only", "one_fill_names_it", "no_evidence", "mixed_ledger", "sample_agrees",
        "sample_conflicts", "sample_blank", "sample_placeholder", "sample_names_it"])
def test_close_pause_takes_an_unnamed_valuation_currency_only_from_its_ledger(alive_at, currencies, change, covered):
    store = _ClosePauseStore()
    _close_projected_events(alive_at, fills=_close_fills("close-a", currencies))(store)
    if change:
        change(store.summaries["rt-close-a"])
    pulse = _close_pulse(store)
    twd = [g for g in pulse["summary"]["pnl_groups"] if g["currency"] == "TWD"]
    assert sum(g["covered_runtime_count"] for g in twd) == covered
    assert pulse["summary"]["total_pnl"] == (pytest.approx(sum(_CLOSE_PNL.values())) if covered == 3 else None)


# A valuation of the now empty book that still priced the sold holding.
_CLOSE_QUOTED = _close_later_valuation("2026-12-29T05:29:50Z",
                                       metrics={"valuation_mark_count": 1, "cash": 994_661.59219625},
                                       metadata={"mark_refs": [_close_mark("2330.TW", "2026-12-28")]})
_CLOSE_UNQUOTED = _close_later_valuation("2026-12-29T05:29:50Z")


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("events", [
    (_CLOSE_QUOTED,),
    (_CLOSE_QUOTED, _CLOSE_UNQUOTED),
    (_CLOSE_UNQUOTED, _CLOSE_QUOTED),
    (_close_later_valuation("2026-12-29T05:29:50Z", metadata={"mark_refs": None}),),
], ids=["quoted", "quoted_then_unquoted", "unquoted_then_quoted", "marks_missing"])
def test_close_pause_flat_book_needs_a_valuation_without_quotes(events, alive_at):
    store = _ClosePauseStore()
    _close_projected_events(alive_at, *events)(store)
    assert store.summaries["rt-close-a"]["position_count"] == 0
    _close_assert_only_flat_books_summed(store)


def _close_no_sessions(store):
    store.list_authoritative_paper_runtime_monitoring_sessions = lambda: []
    store.list_paper_runtime_monitoring_sessions = lambda: []


def _close_item(store, tmp_path):
    items = _close_ranking(store, tmp_path, _CLOSE_VIEWER)["items"]
    return next(i for i in items if i["persona_id"] == "close-a")


def _close_degraded_connectivity(monkeypatch, apply, store):
    """The same projection whose closing heartbeat reports a worker error."""
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

    project = RuntimeSummaryProjectionStore.project_event

    def degraded(self, event, *args, **kwargs):
        if event.get("event_id") == "alive":
            event = {**event, "metadata": {"runtime_heartbeat": {"connectivity_status": "degraded"}}}
        return project(self, event, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(RuntimeSummaryProjectionStore, "project_event", degraded)
        apply(store)
    served = store.summaries["rt-close-a"]
    assert served["last_heartbeat_at"] and "staleness" not in served
    assert (served["state"], served["health_summary"]["telemetry"]) == ("degraded", "degraded")


@pytest.mark.parametrize("positions", [(), ("2330",)], ids=["flat", "open"])
def test_close_pause_running_row_without_a_session_keeps_its_rank(positions, tmp_path, monkeypatch):
    """A running binding with no monitoring session ranks from its paper ledger, heartbeat or not."""
    store = _ClosePauseStore()
    _close_without_heartbeat(monkeypatch, _close_projected_events(
        _HEARTBEATS[1], positions=positions, closed=bool(positions),
        read=_close_listed(tmp_path, monkeypatch)), store)
    _close_activate(store)
    _close_no_sessions(store)
    item = _close_item(store, tmp_path)
    assert item["session_resolution"] == "missing" and item["rank"] is not None
    assert "degraded_telemetry" not in item["exclusion_codes"]


@pytest.mark.parametrize("positions", [(), ("2330",)], ids=["flat", "open"])
def test_close_pause_paused_row_without_a_session_is_not_ranked(positions, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    _close_without_heartbeat(monkeypatch, _close_projected_events(
        _HEARTBEATS[1], positions=positions, closed=bool(positions),
        read=_close_listed(tmp_path, monkeypatch)), store)
    _close_no_sessions(store)
    item = _close_item(store, tmp_path)
    assert item["session_resolution"] == "missing" and item["rank"] is None
    assert "degraded_telemetry" in item["exclusion_codes"]


@pytest.mark.parametrize("positions", [(), ("2330",)], ids=["flat", "open"])
def test_close_pause_degraded_heartbeat_is_never_current(positions, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    _close_degraded_connectivity(monkeypatch, _close_projected_events(
        _HEARTBEATS[1], positions=positions, closed=bool(positions),
        read=_close_listed(tmp_path, monkeypatch)), store)
    pulse = _close_pulse(store)
    ctx = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")["performance_context"]
    assert (ctx["source_status"], ctx["valuation_status"]) == ("stale", "stale")
    group, = pulse["summary"]["pnl_groups"]
    assert group["source_status"] == "stale"
    assert group["covered_runtime_count"] == (2 if positions else 3)
    assert group["value"] == pytest.approx(1316.522438 if positions else sum(_CLOSE_PNL.values()))
    assert pulse["summary"]["total_pnl"] == (None if positions else pytest.approx(sum(_CLOSE_PNL.values())))

    item = _close_item(store, tmp_path)
    assert item["rank"] is None and item["telemetry_resolution"] == "degraded"
    assert {"ended_session", "degraded_telemetry"} <= set(item["exclusion_codes"])
    ref, = item["evidence_refs"]
    assert ref["ref_id"] == "telemetry-summary:rt-close-a" and ref["resolution"] == "degraded"
    for key in ("binding_id", "runtime_binding_id"):
        store.summaries["rt-close-a"].pop(key, None)
    item = _close_item(store, tmp_path)
    assert "degraded_telemetry" in item["exclusion_codes"]
    assert not [r for r in item["evidence_refs"] if r["source_type"] == "telemetry_summary"]


def _close_other_tenant(summary):
    summary["tenant_id"] = "other"


def _close_other_binding(summary):
    """The whole summary, observations included, consistently belongs elsewhere."""
    moved = json.loads(json.dumps(summary).replace("rb-close-a", "rb-elsewhere"))
    summary.clear()
    summary.update(moved)


@pytest.mark.parametrize("disown", [_close_other_tenant, _close_other_binding], ids=["tenant", "binding"])
@pytest.mark.parametrize("degrade", [_close_without_heartbeat, _close_degraded_connectivity],
                         ids=["no_heartbeat", "degraded_heartbeat"])
def test_close_pause_viewer_ranking_adopts_nothing_from_an_unowned_summary(
        degrade, disown, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    degrade(monkeypatch, _close_projected_events(
        _HEARTBEATS[1], read=_close_listed(tmp_path, monkeypatch)), store)
    owned = _close_item(store, tmp_path)
    assert owned["pnl"] is not None and owned["evidence_refs"]
    disown(store.summaries["rt-close-a"])
    item = _close_item(store, tmp_path)
    assert item["pnl"] is None and item["return_on_capital"] is None and item["evidence_refs"] == []
    assert item["rank"] is None and "ended_session" in item["exclusion_codes"]


def _close_other_runtime(summary):
    summary["runtime_id"] = "rt-elsewhere"


def _close_session_active(store):
    """The monitoring session alone reads active; the binding stays paused on market input."""
    ended = store.list_authoritative_paper_runtime_monitoring_sessions

    def sessions():
        return [{**x, "status": "active", "ended_at": None, "last_heartbeat_at": "2026-12-29T06:12:59Z"}
                for x in ended()]
    store.list_authoritative_paper_runtime_monitoring_sessions = sessions
    store.list_paper_runtime_monitoring_sessions = sessions


_CLOSE_SESSIONS = {"ended": lambda store: None, "active": _close_session_active, "missing": _close_no_sessions}


@pytest.mark.parametrize("session", _CLOSE_SESSIONS)
@pytest.mark.parametrize("degrade", [None, _close_degraded_connectivity], ids=["healthy", "degraded_heartbeat"])
def test_close_pause_unresumed_row_is_never_ranked(degrade, session, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    apply = _close_projected_events(_HEARTBEATS[1], read=_close_listed(tmp_path, monkeypatch))
    degrade(monkeypatch, apply, store) if degrade else apply(store)
    _CLOSE_SESSIONS[session](store)
    item = _close_item(store, tmp_path)
    assert item["session_resolution"] == session
    assert item["eligible"] is False and item["rank"] is None
    assert "inactive_runtime" in item["exclusion_codes"]
    assert item["telemetry_resolution"] == ("degraded" if degrade else "fresh")
    assert item["pnl"] == pytest.approx(_CLOSE_PNL["close-a"]) and item["evidence_refs"]

    # The same book and summary under a resumed binding and session ranks as before.
    _close_activate(store)
    item = _close_item(store, tmp_path)
    assert "inactive_runtime" not in item["exclusion_codes"]
    assert item["rank"] is not None


@pytest.mark.parametrize("disown", [_close_other_tenant, _close_other_binding, _close_other_runtime],
                         ids=["tenant", "binding", "runtime"])
@pytest.mark.parametrize("session", _CLOSE_SESSIONS)
def test_close_pause_healthy_unowned_summary_supplies_nothing(session, disown, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    _close_projected_events(_HEARTBEATS[1], read=_close_listed(tmp_path, monkeypatch))(store)
    _CLOSE_SESSIONS[session](store)
    disown(store.summaries["rt-close-a"])
    item = _close_item(store, tmp_path)
    assert item["pnl"] is None and item["return_on_capital"] is None and item["evidence_refs"] == []
    assert item["eligible"] is False and item["rank"] is None


def _close_rankings(store):
    from services.control_plane.bff.core.owner_reads import selected_tenant
    from services.control_plane.bff.management_read_models.service import ManagementService

    token = selected_tenant.set("pantheon-dev")
    try:
        return ManagementService(read_store=store).get_trading_pulse_rankings(snapshot_at=_CLOSE_SNAP)["data"]
    finally:
        selected_tenant.reset(token)


@pytest.mark.parametrize("case, valuation", [
    ("previous_close_quote", "stale"), ("fill_after_book", "stale"), ("verified_flat", "current"),
])
def test_close_pause_fresh_heartbeat_row_is_never_ranked(case, valuation, tmp_path, monkeypatch):
    store = _ClosePauseStore()
    apply = {
        "previous_close_quote": lambda: _close_projected_events(
            _HEARTBEATS[1], positions=("2330",), closed=False, read=_close_listed(tmp_path, monkeypatch)),
        "fill_after_book": lambda: _close_projected("2026-12-29T05:29:50Z"),
        "verified_flat": _close_projected,
    }[case]()
    apply(store)
    pulse = _close_pulse(store)
    row = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")
    assert row["performance_context"]["source_status"] == "available"
    assert row["performance_context"]["valuation_status"] == valuation
    item = next(r for r in pulse["rankings"] if r["persona_id"] == "close-a")
    assert (item["rank"], item["ranking_eligible"]) == (None, False)
    rankings = _close_rankings(store)
    assert not [i for block in rankings["items"] for i in block["items"]]
    assert rankings["summary"]["top_runtime_id"] is None


def test_close_pause_ranking_exclusion_leaves_an_active_row_ranked():
    store = _ClosePauseStore()
    _close_projected()(store)
    _close_activate(store)
    pulse = _close_pulse(store)
    item = next(r for r in pulse["rankings"] if r["persona_id"] == "close-a")
    assert item["ranking_eligible"] and item["rank"] is not None
    leaders = next(b for b in _close_rankings(store)["items"] if b["block_id"] == "pnl-leaders")
    assert "rt-close-a" in [i["runtime_id"] for i in leaders["items"]]


@pytest.mark.parametrize("reason, withheld", [
    ("market_input_session_closed", False), ("market_input_non_official_lineage", True),
])
def test_close_pause_rank_is_withheld_for_data_pauses_only(reason, withheld, tmp_path, monkeypatch):
    """The expected after-close pause keeps its rank; a pause on bad market data does not."""
    store = _ClosePauseStore()
    _close_projected_events(_HEARTBEATS[1], read=_close_listed(tmp_path, monkeypatch))(store)
    _close_admission(reason_code=reason)(store)
    _close_no_sessions(store)
    item = _close_item(store, tmp_path)
    assert (item["rank"] is None) is withheld
    assert ("inactive_runtime" in item["exclusion_codes"]) is withheld


_UNVERIFIED_MIXES = {
    "previous_close_quote": lambda tmp_path, monkeypatch: _close_projected_events(
        _HEARTBEATS[1], positions=("2330",), closed=False, read=_close_listed(tmp_path, monkeypatch)),
    "fill_after_book": lambda tmp_path, monkeypatch: _close_projected("2026-12-29T05:29:50Z"),
}


@pytest.mark.parametrize("reason", [
    "market_input_stale_refresh", "market_input_non_official_lineage", "market_input_invalid",
    "market_input_session_closed", None,
], ids=["stale_refresh", "non_official", "invalid", "session_closed", "active"])
@pytest.mark.parametrize("name", list(_UNVERIFIED_MIXES))
def test_close_pause_carried_sum_admits_only_proven_books(name, reason, tmp_path, monkeypatch):
    """close-b and close-c are carried; close-a has another pause reason, or runs."""
    store = _ClosePauseStore()
    _UNVERIFIED_MIXES[name](tmp_path, monkeypatch)(store)
    binding = store.runtime_bindings[0]
    if reason:
        _close_admission(reason_code=reason)(store)
    else:
        binding.update(status="active", metadata={})
    _close_assert_only_flat_books_summed(store)


@pytest.mark.parametrize("reason", ["market_input_stale_refresh", None], ids=["stale_refresh", "active"])
@pytest.mark.parametrize("positions", [(), ("2330",)], ids=["flat", "today_quote"])
def test_close_pause_carried_sum_keeps_a_proven_book_of_any_reason(positions, reason):
    store = _ClosePauseStore()
    _close_projected_events(_HEARTBEATS[1], positions=positions)(store)
    if reason:
        _close_admission(reason_code=reason)(store)
    else:
        store.runtime_bindings[0].update(status="active", metadata={})
    group, = _close_pulse(store)["summary"]["pnl_groups"]
    assert (group["covered_runtime_count"], group["stale_runtime_count"]) == (3, 2)
    assert group["value"] == pytest.approx(sum(_CLOSE_PNL.values()))


def test_close_pause_sum_without_a_carried_book_is_unchanged(tmp_path, monkeypatch):
    store = _ClosePauseStore()
    _UNVERIFIED_MIXES["previous_close_quote"](tmp_path, monkeypatch)(store)
    for binding in store.runtime_bindings:
        binding.update(status="active", metadata={})
    for name in ("close-b", "close-c"):
        store.summaries[f"rt-{name}"] = _close_summary(name, _CLOSE_PNL[name], alive_at=_HEARTBEATS[1])
    pulse = _close_pulse(store)
    group, = pulse["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == 3 and "stale_runtime_count" not in group
    assert pulse["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))
    assert not [r for r in pulse["runtime_rows"]
                if r["performance_context"]["metric_reasons"].get("pnl_comparison")]


@pytest.mark.parametrize("reason", [
    "market_input_stale", "market_input_stale_refresh", "market_input_invalid",
    "market_input_session_closed", None,
], ids=["stale", "stale_refresh", "invalid", "session_closed", "active"])
@pytest.mark.parametrize("degrade", [None, _close_without_heartbeat, _close_degraded_connectivity],
                         ids=["healthy", "no_heartbeat", "degraded_heartbeat"])
def test_close_pause_carried_sum_excludes_a_degraded_open_book(degrade, reason, tmp_path, monkeypatch):
    """close-b and close-c are carried; close-a holds a proven book on today's quote."""
    store = _ClosePauseStore()
    apply = _close_projected_events(_HEARTBEATS[1], positions=("2330",), closed=True,
                                    read=_close_listed(tmp_path, monkeypatch))
    degrade(monkeypatch, apply, store) if degrade else apply(store)
    if reason:
        _close_admission(reason_code=reason)(store)
    else:
        store.runtime_bindings[0].update(status="active", metadata={})
    pulse = _close_pulse(store)
    ctx = next(r for r in pulse["runtime_rows"] if r["persona_id"] == "close-a")["performance_context"]
    expected = ("stale", "stale") if degrade else ("available", "current")
    assert (ctx["source_status"], ctx["valuation_status"]) == expected
    group, = pulse["summary"]["pnl_groups"]
    assert (group["covered_runtime_count"], group["stale_runtime_count"]) == (2 if degrade else 3, 2)
    total = sum(_CLOSE_PNL.values())
    assert group["value"] == pytest.approx(1316.522438 if degrade else total)
    assert pulse["summary"]["total_pnl"] == (None if degrade else pytest.approx(total))


_LATE_BEAT = "2026-12-29T05:29:59Z"  # sent before the book's carrier, delivered after it


def _close_reordered_pulse(change=lambda summary: None, alive_at=_LATE_BEAT):
    store = _ClosePauseStore()
    store.summaries["rt-close-b"] = summary = _close_summary(
        "close-b", _CLOSE_PNL["close-b"], alive_at=alive_at, prior_at="2026-12-29T05:29:58Z")
    change(summary)
    return _close_pulse(store)["summary"]


def _close_assert_uncovered(summary):
    group, = summary["pnl_groups"]
    assert summary["total_pnl"] is None and group["covered_runtime_count"] == 2
    assert group["value"] == pytest.approx(_CLOSE_PNL["close-a"] + _CLOSE_PNL["close-c"])


def test_close_pause_sums_a_book_behind_a_heartbeat_delivered_late():
    def check(summary):
        assert summary["collected_at"] == summary["last_event_at"] == _LATE_BEAT
        assert summary["_binding_latest_event_at"] == summary["ledger_book"]["event_time"] == _HEARTBEATS[0]

    assert _close_reordered_pulse(check)["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


def _close_book_dated(at):
    return lambda summary: summary["ledger_book"].update(event_time=at)


def _close_valuation_dated(at):
    def apply(summary):
        summary["pnl_at"] = at
        for sample in summary["quarter_equity_observations"]:
            sample["as_of"] = at
    return apply


@pytest.mark.parametrize("alive_at", [_LATE_BEAT, _HEARTBEATS[0]], ids=["reordered", "in_order"])
@pytest.mark.parametrize("dated", [_close_book_dated, _close_valuation_dated], ids=["book", "valuation"])
@pytest.mark.parametrize("at", ["2026-12-29T05:30:01Z", "2026-12-29T05:35:00Z", _CLOSE_SNAP])
def test_close_pause_read_clock_cannot_vouch_past_the_source_events(at, dated, alive_at):
    _close_assert_uncovered(_close_reordered_pulse(dated(at), alive_at))


@pytest.mark.parametrize("latest", [None, "not-a-time", "2027-03-01T00:00:00Z"])
def test_close_pause_late_heartbeat_needs_a_usable_latest_event_time(latest):
    def apply(summary):
        summary["_binding_latest_event_at"] = latest

    _close_assert_uncovered(_close_reordered_pulse(apply))


def test_close_pause_a_forged_latest_event_cannot_date_a_book_past_the_read_clock():
    def apply(summary):
        summary["_binding_latest_event_at"] = summary["ledger_book"]["event_time"] = "2027-03-01T00:00:00Z"

    _close_assert_uncovered(_close_reordered_pulse(apply))


def test_close_pause_another_bindings_latest_event_proves_nothing():
    _close_assert_uncovered(_close_reordered_pulse(
        lambda summary: summary.update(_OTHER_BINDING)))


@pytest.mark.parametrize("kept", [(), ("last_event_at",)], ids=["no_times", "last_event_only"])
@pytest.mark.parametrize("start", ["activated_at", "created_at"])
def test_close_pause_latest_event_cannot_stand_in_for_times_before_the_binding_start(start, kept):
    store = _ClosePauseStore()
    store.runtime_bindings[1][start] = "2026-12-29T05:30:01Z"
    summary = store.summaries["rt-close-b"]
    for key in {"collected_at", "last_event_at"} - set(kept):
        del summary[key]
    summary["_binding_latest_event_at"] = summary["staleness"]["last_known_at"] = _HEARTBEATS[0]
    _close_assert_uncovered(_close_pulse(store)["summary"])


@pytest.mark.parametrize("last_event_at", [None, "2026-12-29T05:30:01Z"], ids=["missing", "disagrees"])
def test_close_pause_latest_event_past_collection_needs_agreeing_times(last_event_at):
    def apply(summary):
        _close_valuation_dated("2026-12-29T05:30:01Z")(summary)
        summary.update(_binding_latest_event_at="2026-12-29T05:30:01Z", last_event_at=last_event_at)
        assert summary["collected_at"] == summary["ledger_book"]["event_time"] == _HEARTBEATS[0]

    _close_assert_uncovered(_close_reordered_pulse(apply, _HEARTBEATS[0]))


@pytest.mark.parametrize("dated", [_close_book_dated, _close_valuation_dated], ids=["book", "valuation"])
def test_close_pause_last_event_alone_does_not_extend_to_the_latest_event(dated):
    def apply(summary):
        dated("2026-12-29T05:30:01Z")(summary)
        del summary["collected_at"]
        summary["_binding_latest_event_at"] = "2026-12-29T05:30:01Z"
        assert summary["last_event_at"] == _HEARTBEATS[0]

    _close_assert_uncovered(_close_reordered_pulse(apply, _HEARTBEATS[0]))


def test_close_pause_last_event_alone_proves_its_own_book():
    def apply(summary):
        del summary["collected_at"]

    total = _close_reordered_pulse(apply, _HEARTBEATS[0])["total_pnl"]
    assert total == pytest.approx(sum(_CLOSE_PNL.values()))


def _close_heartbeat_only(change=lambda summary: None, **binding):
    """rt-close-b keeps no collected_at, last_event_at or latest event time, only its heartbeat."""
    store = _ClosePauseStore()
    store.runtime_bindings[1].update(binding)
    summary = store.summaries["rt-close-b"]
    for key in ("collected_at", "last_event_at", "_binding_latest_event_at"):
        summary.pop(key, None)
    assert summary["last_heartbeat_at"] == summary["staleness"]["last_known_at"] == _HEARTBEATS[0]
    change(summary)
    return _close_pulse(store)["summary"]


@pytest.mark.parametrize("at", ["2026-12-29T05:29:59Z", _HEARTBEATS[0]])
@pytest.mark.parametrize("start", ["activated_at", "created_at"])
def test_close_pause_sums_a_book_dated_by_its_bindings_heartbeat(start, at):
    assert _close_heartbeat_only(**{start: at})["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("change", [
    _close_book_dated("2026-12-29T05:30:01Z"),
    _close_valuation_dated("2026-12-29T05:30:01Z"),
    lambda summary: summary.pop("last_heartbeat_at"),
    lambda summary: summary.update(last_heartbeat_at="2027-03-01T00:00:00Z"),
    lambda summary: summary.update(_OTHER_BINDING),
], ids=["later_book", "later_valuation", "no_heartbeat", "future_heartbeat", "other_binding"])
def test_close_pause_heartbeat_proves_no_more_than_its_own_time(change):
    _close_assert_uncovered(_close_heartbeat_only(change))


_BEAT_47 = "2026-12-29T05:30:47Z"


def _close_beat_and_known(beat, known):
    def apply(summary):
        summary["last_heartbeat_at"] = beat
        summary["staleness"]["last_known_at"] = known
        if known is None:
            del summary["staleness"]["last_known_at"]
    return apply


@pytest.mark.parametrize("beat,known", [
    (_HEARTBEATS[0], None), (_BEAT_47, _HEARTBEATS[0]), (_HEARTBEATS[0], _BEAT_47),
    (_HEARTBEATS[0], "2026-12-29T06:13:01Z"), (_HEARTBEATS[0], "not-a-time"), ("not-a-time", "not-a-time"),
    ("2027-03-01T00:00:00Z", "2027-03-01T00:00:00Z"), ("2026-12-29T05:29:59Z", "2026-12-29T05:29:59Z"),
], ids=["no_known", "later_beat", "later_known", "future_known", "bad_known", "bad_both", "future_both",
        "before_binding"])
@pytest.mark.parametrize("start", ["activated_at", "created_at"])
def test_close_pause_stale_heartbeat_needs_an_agreeing_last_known_time(start, beat, known):
    _close_assert_uncovered(_close_heartbeat_only(_close_beat_and_known(beat, known), **{start: _HEARTBEATS[0]}))


@pytest.mark.parametrize("dated", [_close_book_dated, _close_valuation_dated], ids=["book", "valuation"])
def test_close_pause_contradicting_heartbeat_cannot_extend_the_source_time(dated):
    def apply(summary):
        dated(_BEAT_47)(summary)
        summary["last_heartbeat_at"] = _BEAT_47

    _close_assert_uncovered(_close_heartbeat_only(apply))


def _close_fresh_beat(beat=_HEARTBEATS[0], health={"telemetry": "ok"}):
    def apply(summary):
        del summary["staleness"]
        summary.update(last_heartbeat_at=beat, health_summary=health)
    return apply


@pytest.mark.parametrize("change", [
    _close_beat_and_known(_HEARTBEATS[0], "2026-12-29T05:30:00+00:00"),
    _close_beat_and_known("2026-12-29T13:30:00+08:00", _HEARTBEATS[0]),
    _close_fresh_beat(),
    _close_fresh_beat("2026-12-29T13:30:00+08:00", None),
], ids=["same_instant", "other_offset", "fresh_without_staleness", "fresh_without_health"])
def test_close_pause_sums_a_book_dated_by_an_uncontradicted_heartbeat(change):
    total = _close_heartbeat_only(change, activated_at=_HEARTBEATS[0])["total_pnl"]
    assert total == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("beat", [_HEARTBEATS[0], _CLOSE_SNAP])
@pytest.mark.parametrize("marked", [
    {"health_summary": {"telemetry": "degraded"}},
    {"health_summary": {"telemetry": "ok"}, "is_stale": True},
], ids=["degraded", "is_stale"])
def test_close_pause_degraded_beat_without_staleness_proves_nothing(marked, beat):
    def apply(summary):
        _close_fresh_beat(beat)(summary)
        summary.update(marked)

    _close_assert_uncovered(_close_heartbeat_only(apply, activated_at=_HEARTBEATS[0]))


_UNZONED = "2026-12-29T05:30:00"


@pytest.mark.parametrize("change", [
    _close_beat_and_known(_UNZONED, _UNZONED),
    _close_beat_and_known(_HEARTBEATS[0], _UNZONED),
    _close_fresh_beat(_UNZONED),
], ids=["unzoned_pair", "unzoned_known", "unzoned_fresh"])
def test_close_pause_unzoned_heartbeat_time_proves_nothing(change):
    _close_assert_uncovered(_close_heartbeat_only(change, activated_at=_HEARTBEATS[0]))


def test_close_pause_sums_a_valuation_delivered_before_an_older_heartbeat():
    store = _ClosePauseStore()
    _close_projected_events(_HEARTBEATS[0], _close_later_valuation("2026-12-29T05:30:01Z"))(store)
    summary = store.summaries["rt-close-a"]
    assert summary["collected_at"] == summary["last_event_at"] == _HEARTBEATS[0] < summary["pnl_at"]
    assert _close_pulse(store)["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("alive_at", _HEARTBEATS, ids=["stale", "fresh"])
@pytest.mark.parametrize("metrics", [None, {"pnl_currency": "TWD"}], ids=["unnamed", "twd"])
def test_close_pause_refuses_a_ledger_whose_earlier_valuation_names_another_currency(
    metrics, alive_at, tmp_path, monkeypatch
):
    store = _ClosePauseStore()
    _close_projected_events(alive_at, _USD_VALUATION,
                            _close_later_valuation("2026-12-29T05:29:50Z", metrics=metrics),
                            read=_close_listed(tmp_path, monkeypatch))(store)
    pulse = _close_pulse(store)["summary"]
    group, = pulse["pnl_groups"]
    assert (group["currency"], group["covered_runtime_count"]) == ("TWD", 2)
    assert group["value"] == pytest.approx(1316.522438) and pulse["total_pnl"] is None


_EXPIRED_BEAT = "2026-12-29T06:11:29.500000Z"
_AT_THRESHOLD = {"age_seconds": 90, "threshold_seconds": 90}
# rt-close-b's blocks that cannot show freshness; only the agreeing one dates the book.
_UNFRESH_BLOCKS = {
    "block_age_at_threshold": _AT_THRESHOLD,
    "block_null_known": {**_AT_THRESHOLD, "last_known_at": None},
    "block_empty": {},
    "block_known_only": {"last_known_at": _EXPIRED_BEAT},
    "block_not_an_object": "expired",
}


def _close_ranking_blocks(store):
    from services.control_plane.bff.core.owner_reads import selected_tenant
    from services.control_plane.bff.management_read_models.service import ManagementService

    token = selected_tenant.set("pantheon-dev")
    try:
        return ManagementService(read_store=store).get_trading_pulse_rankings(snapshot_at=_CLOSE_SNAP)["data"]["items"]
    finally:
        selected_tenant.reset(token)


@pytest.mark.parametrize("history_only", [(), ("close-b",)], ids=["scalar", "history_only"])
@pytest.mark.parametrize("start", ["activated_at", "created_at"])
@pytest.mark.parametrize("case", sorted(_UNFRESH_BLOCKS))
def test_close_pause_never_calls_an_unfresh_block_current(case, start, history_only):
    def apply(summary):
        summary.pop("health_summary", None)
        summary.update(last_heartbeat_at=_EXPIRED_BEAT, staleness=copy.deepcopy(_UNFRESH_BLOCKS[case]))

    store = _ClosePauseStore()
    _close_history_only(store, *history_only)
    store.runtime_bindings[1][start] = _HEARTBEATS[0]
    summary = store.summaries["rt-close-b"]
    for key in ("collected_at", "last_event_at", "_binding_latest_event_at"):
        summary.pop(key, None)
    apply(summary)
    data = _close_pulse(store)
    row = next(r for r in data["runtime_rows"] if r["runtime_id"] == "rt-close-b")
    assert row["performance_context"]["source_status"] == "stale"
    assert row["performance_context"]["valuation_status"] != "current"
    assert all(item["runtime_id"] != "rt-close-b"
               for block in _close_ranking_blocks(store) for item in block["items"])
    if case != "block_known_only":
        _close_assert_uncovered(data["summary"])
        return
    group, = data["summary"]["pnl_groups"]
    assert group["covered_runtime_count"] == group["stale_runtime_count"] == 3
    assert data["summary"]["total_pnl"] == pytest.approx(sum(_CLOSE_PNL.values()))


@pytest.mark.parametrize("block,expired", [
    ({"age_seconds": 89, "threshold_seconds": 90}, False),
    ({"is_stale": False, "age_seconds": 0, "threshold_seconds": 60}, False),
    ({"age_seconds": 301, "threshold_seconds": 300, "last_known_at": _HEARTBEATS[0]}, True),
], ids=["under_threshold", "explicitly_fresh", "expired_complete"])
def test_close_pause_complete_block_keeps_its_verdict(block, expired):
    store = _ClosePauseStore()
    # A current beat and healthy owner, so only the block can mark the row.
    store.summaries["rt-close-b"].update(
        staleness=block, last_heartbeat_at=_HEARTBEATS[1], health_summary={"telemetry": "ok"})
    row = next(r for r in _close_pulse(store)["runtime_rows"] if r["runtime_id"] == "rt-close-b")
    assert (row["performance_context"]["source_status"] == "stale") is expired


@pytest.mark.parametrize("newest_first", [False, True])
def test_close_pages_read_a_superseded_marks_gap_as_history(tmp_path, newest_first):
    from services.control_plane.bff.test_bff_pm12_portfolio_book_contract import _build_pm12_app

    def pages(gap):
        store = _ClosePauseStore()
        for binding in store.runtime_bindings:
            binding.update(status="active", metadata={})
        for name, summary in ((n, store.summaries[f"rt-{n}"]) for n in _CLOSE_PNL):
            del summary["staleness"]
            summary.update(last_heartbeat_at=_HEARTBEATS[1], health_summary={"telemetry": "ok"})
            if gap:
                history = summary["quarter_equity_observations"]
                history.append({"runtime_id": f"rt-{name}", "binding_id": f"rb-{name}", "status": "unknown",
                                "reason": "marks_unavailable", "as_of": "2026-12-28T01:00:00Z"})
                history.sort(key=lambda o: o["as_of"], reverse=newest_first)
        pulse = _close_pulse(store)
        response = TestClient(_build_pm12_app(store)).get(
            "/bff/management/portfolio-book/exposure",
            headers={"Authorization": "Bearer op-pm12:operator:pantheon-dev"})
        assert response.status_code == 200, response.text
        return (
            [(r["runtime_id"], r["performance_context"]["valuation_status"],
              r["performance_context"]["valuation_failure_reason"], r["performance_context"]["as_of"],
              r["return_on_capital"]) for r in pulse["runtime_rows"]],
            pulse["summary"]["total_pnl"],
            [(i["persona_id"], i["eligible"], i["rank"], i["exclusion_codes"])
             for i in _close_ranking(store, tmp_path)["items"]],
            response.json()["data"],
        )

    clean, gapped = pages(False), pages(True)
    assert {row[1:3] for row in clean[0]} == {("current", None)}
    assert gapped[:3] == clean[:3]
    assert gapped[3] == clean[3]


@pytest.mark.parametrize("later_sample", [False, True])
@pytest.mark.parametrize("failed_at,failure", [
    ("2026-12-29T06:13:01Z", None),
    ("2026-12-29T06:13:00Z", "marks_unavailable"),
    ("2026-12-29T14:13:00+08:00", "marks_unavailable"),
], ids=["after_snapshot", "at_snapshot", "at_snapshot_offset"])
def test_close_pulse_reads_only_marks_gaps_inside_its_snapshot(failed_at, failure, later_sample):
    store = _ClosePauseStore()
    # A running book: the paused-book proof judges post-snapshot samples on its own.
    store.runtime_bindings[1].update(status="active", metadata={})
    summary = store.summaries["rt-close-b"]
    del summary["staleness"]
    summary.update(last_heartbeat_at=_HEARTBEATS[1], health_summary={"telemetry": "ok"})
    history = summary["quarter_equity_observations"]
    sample = next(o for o in reversed(history) if o.get("status") == "known")
    history.append({"runtime_id": "rt-close-b", "binding_id": "rb-close-b", "status": "unknown",
                    "reason": "marks_unavailable", "as_of": failed_at})
    if later_sample:
        history.append({**sample, "as_of": "2026-12-29T06:13:02Z"})
    row = next(r for r in _close_pulse(store)["runtime_rows"] if r["runtime_id"] == "rt-close-b")
    context = row["performance_context"]
    assert context["valuation_failure_reason"] == failure
    assert context["valuation_status"] == ("last_valued_sample" if failure else "current")
